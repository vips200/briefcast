"""Free episodes, and paid subscriptions with Stripe ("Briefcast Monthly").

During free early access BILLING_ENABLED is off: callers get FREE_EPISODES
episodes, then a friendly message, and no checkout links are ever made.

How it fits together:
- A "user" is an API key, stored as its sha256 hash (the "owner", as in
  jobs). Nothing here ever sees or stores the key itself, so self-serve
  sign-up can later hand out keys without changing billing.
- Episodes used are counted from the jobs table (db.episode_count).
- POST /v1/billing/checkout makes a Stripe Checkout page for one owner,
  tagged with the owner hash (client_reference_id and metadata).
- Stripe tells us about payments through the webhook (POST /stripe/webhook).
  We check its signature, then fetch the subscription's current state from
  Stripe (events can arrive out of order) and save its status in `accounts`.

Test mode and live mode use the same code: only STRIPE_SECRET_KEY,
STRIPE_WEBHOOK_SECRET and STRIPE_PRICE_ID change. Never log those values.
"""

import logging

import stripe

from briefcast import db
from briefcast.config import settings

log = logging.getLogger("briefcast.billing")

# Subscription statuses that count as paid. "past_due" means a payment
# failed and Stripe is still retrying the card: we keep the user going
# during those retries. When Stripe gives up, the status becomes "canceled"
# or "unpaid" (depending on the Stripe settings) and the limit applies again.
PAID_STATUSES = {"active", "trialing", "past_due"}

PRICE_TEXT = "Briefcast Monthly ($7/month)"


class BillingNotConfigured(Exception):
    """Stripe settings are missing, so we can't take payments."""


def stripe_mode() -> str:
    """'test', 'live' or 'off', from the key's prefix. Safe to log; the key isn't."""
    key = settings.stripe_secret_key
    if not key:
        return "off"
    return "live" if "_live_" in key[:8] else "test"


# --- Who may make episodes ---------------------------------------------------


def is_exempt(owner: str) -> bool:
    return owner in settings.billing_exempt_owners


def is_paid(owner: str) -> bool:
    account = db.get_account(owner)
    return bool(account) and account["subscription_status"] in PAID_STATUSES


def account_view(owner: str) -> dict:
    """What GET /v1/account returns: plan, episodes used and left."""
    used = db.episode_count(owner)
    free = settings.free_episodes
    account = db.get_account(owner) or {}
    # Self-hosted: it's your own Gemini key, so there's nothing to limit.
    if free <= 0 or is_exempt(owner) or settings.self_hosted:
        plan = "unlimited"
    elif is_paid(owner):
        plan = "monthly"
    else:
        plan = "free"
    return {
        "plan": plan,
        "subscription_status": account.get("subscription_status"),
        "episodes_used": used,
        "free_episodes": free,
        "free_episodes_left": max(0, free - used) if plan == "free" else None,
        "can_create": plan != "free" or used < free,
    }


def limit_message() -> str:
    if not settings.billing_enabled:
        return (
            f"You've used your {settings.free_episodes} free early-access episodes. "
            "Paid plans are coming soon, and we'll email you."
        )
    return (
        f"You've used your {settings.free_episodes} free episodes. Subscribe to "
        f"{PRICE_TEXT} to keep going: POST /v1/billing/checkout gives you a payment link."
    )


# --- Stripe calls ------------------------------------------------------------
# The only functions that talk to Stripe. Tests replace them with fakes, so
# tests never touch the network. Each returns a plain dict.


def _client() -> stripe.StripeClient:
    if not (settings.stripe_secret_key and settings.stripe_price_id):
        raise BillingNotConfigured("Payments aren't set up on this server yet.")
    return stripe.StripeClient(settings.stripe_secret_key)


def _create_checkout_session(params: dict) -> dict:
    return _client().v1.checkout.sessions.create(params).to_dict()


def _create_portal_session(params: dict) -> dict:
    return _client().v1.billing_portal.sessions.create(params).to_dict()


def _get_subscription(subscription_id: str) -> dict:
    return _client().v1.subscriptions.retrieve(subscription_id).to_dict()


# --- Subscribing -------------------------------------------------------------


def _base() -> str:
    return settings.public_base_url.rstrip("/")


def checkout_url(owner: str) -> str:
    """A Stripe Checkout page where this owner subscribes."""
    if not settings.billing_enabled:
        raise BillingNotConfigured("Paid plans are coming soon, and we'll email you.")
    params = {
        "mode": "subscription",
        "line_items": [{"price": settings.stripe_price_id, "quantity": 1}],
        # The owner hash (never the API key) ties the payment to the caller.
        # It's also put on the subscription, so subscription events can find
        # the owner even if they arrive before checkout.session.completed.
        "client_reference_id": owner,
        "metadata": {"owner": owner},
        "subscription_data": {"metadata": {"owner": owner}},
        "success_url": f"{_base()}/billing/success",
        "cancel_url": f"{_base()}/billing/cancelled",
    }
    account = db.get_account(owner)
    if account and account["stripe_customer"]:
        params["customer"] = account["stripe_customer"]  # same customer when resubscribing
    return _create_checkout_session(params)["url"]


def portal_url(owner: str) -> str | None:
    """Stripe's Customer Portal (cancel, change card), or None if never subscribed."""
    account = db.get_account(owner)
    if not account or not account["stripe_customer"]:
        return None
    params = {"customer": account["stripe_customer"], "return_url": f"{_base()}/"}
    return _create_portal_session(params)["url"]


# --- Webhook -----------------------------------------------------------------


def parse_webhook(payload: bytes, signature: str | None) -> dict:
    """Check that Stripe sent this (signed with STRIPE_WEBHOOK_SECRET) and parse it.

    Raises ValueError if the signature or the JSON is wrong.
    """
    if not settings.stripe_webhook_secret:
        raise BillingNotConfigured("STRIPE_WEBHOOK_SECRET isn't set.")
    try:
        event = stripe.Webhook.construct_event(payload, signature, settings.stripe_webhook_secret)
    except (stripe.StripeError, ValueError):
        raise ValueError("Invalid Stripe webhook.") from None
    return event.to_dict()


def handle_event(event: dict) -> None:
    """Update a caller's plan from one Stripe event. Safe to run twice."""
    if db.stripe_event_seen(event["id"]):
        return  # Stripe sent it again; we already handled it
    kind = event["type"]
    obj = event["data"]["object"]

    if kind == "checkout.session.completed":
        owner = obj.get("client_reference_id")
        if owner and obj.get("mode") == "subscription" and obj.get("subscription"):
            db.save_account(owner, stripe_customer=obj["customer"])
            _sync(owner, obj["subscription"])
    elif kind.startswith("customer.subscription."):
        owner = _owner_of(obj)
        if owner:
            _sync(owner, obj["id"])
    elif kind in ("invoice.paid", "invoice.payment_failed"):
        subscription = _invoice_subscription(obj)
        owner = db.owner_for_customer(obj.get("customer") or "")
        if owner and subscription:
            _sync(owner, subscription)

    # Only now, so if anything above failed, Stripe's retry gets handled.
    db.remember_stripe_event(event["id"])


def _owner_of(subscription: dict) -> str | None:
    return db.owner_for_customer(subscription.get("customer") or "") or (
        subscription.get("metadata") or {}
    ).get("owner")


def _invoice_subscription(invoice: dict) -> str | None:
    # Newer Stripe API versions moved this under parent.subscription_details.
    parent = (invoice.get("parent") or {}).get("subscription_details") or {}
    return invoice.get("subscription") or parent.get("subscription")


def _sync(owner: str, subscription_id: str) -> None:
    """Save the subscription's current status, as Stripe has it right now."""
    sub = _get_subscription(subscription_id)
    status = sub["status"]
    current = (db.get_account(owner) or {}).get("stripe_subscription")
    # Someone who cancelled and subscribed again has two subscriptions. An
    # update about the old, ended one must not take away the new one.
    if status not in PAID_STATUSES and current and current != sub["id"] and is_paid(owner):
        return
    db.save_account(
        owner,
        stripe_customer=sub["customer"],
        stripe_subscription=sub["id"],
        subscription_status=status,
    )
    # The first 8 characters of the owner hash are enough to find it; no keys.
    log.info("Billing: owner %s... subscription is now %s", owner[:8], status)
