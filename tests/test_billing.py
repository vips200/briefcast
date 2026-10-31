"""Offline tests for billing: the free episode limit, Stripe Checkout, and the webhook.

Stripe is never called: billing's three Stripe functions are replaced with
fakes, and webhook payloads are signed here with a made-up secret, exactly
the way Stripe signs them.
"""

import hashlib
import hmac
import json
import logging
import time

import pytest
import stripe
from fastapi.testclient import TestClient

from briefcast import billing, db, jobs
from briefcast.config import settings
from briefcast.main import app

KEY = "billing-test-key"
OWNER = db.owner_id(KEY)
AUTH = {"Authorization": f"Bearer {KEY}"}
BODY = {"inputs": ["Heat pumps move heat instead of making it."], "minutes": 1}
SECRET_KEY = "sk_test_fake_never_logged_123"
WEBHOOK_SECRET = "whsec_fake_never_logged_456"

client = TestClient(app)
# The real function, kept before the fixture replaces it with a fake.
REAL_CHECKOUT = billing._create_checkout_session


@pytest.fixture
def stripe_fake(monkeypatch, tmp_path):
    """Billing set up in test mode, with Stripe replaced by fakes.

    Returns a dict: the subscriptions Stripe "has", and the calls it got.
    """
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "briefcast_api_keys", f"{KEY},other-key")
    monkeypatch.setattr(settings, "public_base_url", "https://briefcast.test")
    monkeypatch.setattr(settings, "free_episodes", 5)
    monkeypatch.setattr(settings, "billing_enabled", True)
    monkeypatch.setattr(settings, "daily_episode_limit", 0)
    monkeypatch.setattr(settings, "billing_exempt_keys", "")
    monkeypatch.setattr(settings, "rate_limit_per_hour", 0)
    monkeypatch.setattr(settings, "stripe_secret_key", SECRET_KEY)
    monkeypatch.setattr(settings, "stripe_webhook_secret", WEBHOOK_SECRET)
    monkeypatch.setattr(settings, "stripe_price_id", "price_monthly")
    monkeypatch.setattr(jobs, "enqueue", lambda job_id: None)  # jobs stay queued
    db.init()
    fake = {"subscriptions": {}, "checkouts": [], "portals": [], "fetched": []}

    def checkout(params):
        fake["checkouts"].append(params)
        return {"url": "https://checkout.stripe.test/c/pay_123"}

    def portal(params):
        fake["portals"].append(params)
        return {"url": "https://billing.stripe.test/p/session_123"}

    def subscription(subscription_id):
        fake["fetched"].append(subscription_id)
        return fake["subscriptions"][subscription_id]

    monkeypatch.setattr(billing, "_create_checkout_session", checkout)
    monkeypatch.setattr(billing, "_create_portal_session", portal)
    monkeypatch.setattr(billing, "_get_subscription", subscription)
    return fake


def make_jobs(count: int, status: str = "done", owner: str = OWNER) -> None:
    for _ in range(count):
        job, _ = db.create_job(owner, {"inputs": ["x"], "mode": "two_host", "minutes": 1})
        db.update_job(job["id"], status=status)


def create():
    return client.post("/v1/briefings", json=BODY, headers=AUTH)


def send_webhook(event: dict, secret: str = WEBHOOK_SECRET, signature: str | None = None):
    """POST an event to the webhook, signed like Stripe does (t=..., v1=HMAC)."""
    payload = json.dumps(event)
    if signature is None:
        t = int(time.time())
        mac = hmac.new(secret.encode(), f"{t}.{payload}".encode(), hashlib.sha256).hexdigest()
        signature = f"t={t},v1={mac}"
    return client.post(
        "/stripe/webhook",
        content=payload,
        headers={"Stripe-Signature": signature, "Content-Type": "application/json"},
    )


def event(kind: str, obj: dict, event_id: str = "evt_1") -> dict:
    return {"id": event_id, "object": "event", "type": kind, "data": {"object": obj}}


def subscribe(fake, status="active", sub_id="sub_1", customer="cus_1", event_id="evt_checkout"):
    """Play a finished Stripe Checkout for OWNER."""
    fake["subscriptions"][sub_id] = {"id": sub_id, "customer": customer, "status": status}
    session = {
        "id": "cs_1",
        "mode": "subscription",
        "client_reference_id": OWNER,
        "customer": customer,
        "subscription": sub_id,
    }
    return send_webhook(event("checkout.session.completed", session, event_id))


def subscription_event(fake, kind, status, sub_id="sub_1", customer="cus_1", event_id="evt_2"):
    fake["subscriptions"][sub_id] = {"id": sub_id, "customer": customer, "status": status}
    obj = {"id": sub_id, "customer": customer, "status": status}
    return send_webhook(event(kind, obj, event_id))


# --- The free episode limit --------------------------------------------------


def test_five_free_episodes_then_402(stripe_fake):
    for _ in range(5):
        assert create().status_code == 202
    response = create()
    assert response.status_code == 402
    assert "5 free episodes" in response.json()["detail"]
    assert "POST /v1/billing/checkout" in response.json()["detail"]


def test_failed_jobs_dont_count(stripe_fake):
    make_jobs(4)
    make_jobs(3, status="failed")
    assert create().status_code == 202  # 4 done + this one = 5


def test_queued_and_running_jobs_count(stripe_fake):
    make_jobs(3, status="queued")
    make_jobs(2, status="running")
    assert create().status_code == 402


def test_idempotent_repeat_is_not_blocked(stripe_fake):
    make_jobs(4)
    headers = AUTH | {"Idempotency-Key": "retry-me"}
    assert client.post("/v1/briefings", json=BODY, headers=headers).status_code == 202
    # At the limit now, but repeating the same request returns the same job.
    assert client.post("/v1/briefings", json=BODY, headers=headers).status_code == 200
    assert create().status_code == 402


def test_other_callers_episodes_dont_count(stripe_fake):
    make_jobs(10, owner=db.owner_id("other-key"))
    assert create().status_code == 202


def test_exempt_keys_are_unlimited(stripe_fake, monkeypatch):
    # Stored as hashes; upper case and spaces are fine.
    monkeypatch.setattr(settings, "billing_exempt_keys", f" {OWNER.upper()} , abc")
    make_jobs(50)
    assert create().status_code == 202
    assert client.get("/v1/account", headers=AUTH).json()["plan"] == "unlimited"


def test_zero_free_episodes_turns_the_limit_off(stripe_fake, monkeypatch):
    monkeypatch.setattr(settings, "free_episodes", 0)
    make_jobs(50)
    assert create().status_code == 202


def test_account_view(stripe_fake):
    make_jobs(2)
    assert client.get("/v1/account", headers=AUTH).json() == {
        "plan": "free",
        "subscription_status": None,
        "episodes_used": 2,
        "free_episodes": 5,
        "free_episodes_left": 3,
        "can_create": True,
    }
    assert client.get("/v1/account").status_code == 401


# --- Checkout and portal -----------------------------------------------------


def test_checkout_sends_the_owner_hash_never_the_key(stripe_fake):
    response = client.post("/v1/billing/checkout", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"checkout_url": "https://checkout.stripe.test/c/pay_123"}
    params = stripe_fake["checkouts"][0]
    assert params["mode"] == "subscription"
    assert params["line_items"] == [{"price": "price_monthly", "quantity": 1}]
    assert params["client_reference_id"] == OWNER
    assert params["subscription_data"]["metadata"]["owner"] == OWNER
    assert params["success_url"] == "https://briefcast.test/billing/success"
    assert params["cancel_url"] == "https://briefcast.test/billing/cancelled"
    assert KEY not in json.dumps(params)
    assert "customer" not in params  # a first-time subscriber


def test_checkout_reuses_the_stripe_customer(stripe_fake):
    subscribe(stripe_fake, status="canceled")
    client.post("/v1/billing/checkout", headers=AUTH)
    assert stripe_fake["checkouts"][0]["customer"] == "cus_1"


def test_checkout_needs_a_key(stripe_fake):
    assert client.post("/v1/billing/checkout").status_code == 401


def test_checkout_without_stripe_settings_is_503(stripe_fake, monkeypatch):
    # The real function checks the settings before it would call Stripe.
    monkeypatch.setattr(billing, "_create_checkout_session", REAL_CHECKOUT)
    monkeypatch.setattr(settings, "stripe_secret_key", "")
    response = client.post("/v1/billing/checkout", headers=AUTH)
    assert response.status_code == 503
    assert "aren't set up" in response.json()["detail"]


def test_stripe_errors_become_a_502_without_details(stripe_fake, monkeypatch, caplog):
    def broken(params):
        raise stripe.APIConnectionError(f"failed with key {SECRET_KEY}")

    monkeypatch.setattr(billing, "_create_checkout_session", broken)
    with caplog.at_level(logging.INFO, logger="briefcast"):
        response = client.post("/v1/billing/checkout", headers=AUTH)
    assert response.status_code == 502
    assert SECRET_KEY not in response.text
    assert SECRET_KEY not in caplog.text


def test_portal_before_and_after_subscribing(stripe_fake):
    assert client.post("/v1/billing/portal", headers=AUTH).status_code == 404
    subscribe(stripe_fake)
    response = client.post("/v1/billing/portal", headers=AUTH)
    assert response.json() == {"portal_url": "https://billing.stripe.test/p/session_123"}
    assert stripe_fake["portals"][0] == {
        "customer": "cus_1",
        "return_url": "https://briefcast.test/",
    }


# --- Webhook -----------------------------------------------------------------


def test_webhook_rejects_bad_or_missing_signatures(stripe_fake):
    session = event("checkout.session.completed", {"client_reference_id": OWNER})
    assert send_webhook(session, secret="whsec_wrong").status_code == 400
    assert send_webhook(session, signature="t=1,v1=nope").status_code == 400
    response = client.post("/stripe/webhook", content=json.dumps(session))
    assert response.status_code == 400
    assert db.get_account(OWNER) is None


def test_webhook_without_a_secret_is_503(stripe_fake, monkeypatch):
    monkeypatch.setattr(settings, "stripe_webhook_secret", "")
    assert send_webhook(event("invoice.paid", {})).status_code == 503


def test_subscribing_lifts_the_limit(stripe_fake):
    make_jobs(5)
    assert create().status_code == 402
    assert subscribe(stripe_fake).status_code == 200
    assert create().status_code == 202
    view = client.get("/v1/account", headers=AUTH).json()
    assert view["plan"] == "monthly" and view["subscription_status"] == "active"


def test_cancelling_brings_the_limit_back(stripe_fake):
    make_jobs(5)
    subscribe(stripe_fake)
    subscription_event(stripe_fake, "customer.subscription.deleted", "canceled")
    assert create().status_code == 402


def test_past_due_keeps_working_while_stripe_retries(stripe_fake):
    make_jobs(5)
    subscribe(stripe_fake)
    stripe_fake["subscriptions"]["sub_1"]["status"] = "past_due"
    invoice = {"id": "in_1", "customer": "cus_1", "subscription": "sub_1"}
    send_webhook(event("invoice.payment_failed", invoice, "evt_failed"))
    assert db.get_account(OWNER)["subscription_status"] == "past_due"
    assert create().status_code == 202
    # Stripe gives up on the card: the subscription ends up unpaid.
    subscription_event(stripe_fake, "customer.subscription.updated", "unpaid", event_id="evt_3")
    assert create().status_code == 402


def test_invoice_subscription_under_parent_is_found(stripe_fake):
    # Newer Stripe API versions put the subscription id here instead.
    subscribe(stripe_fake)
    stripe_fake["subscriptions"]["sub_1"]["status"] = "past_due"
    invoice = {
        "id": "in_1",
        "customer": "cus_1",
        "parent": {"subscription_details": {"subscription": "sub_1"}},
    }
    send_webhook(event("invoice.payment_failed", invoice, "evt_failed"))
    assert db.get_account(OWNER)["subscription_status"] == "past_due"


def test_status_comes_from_stripe_not_the_event(stripe_fake):
    # Events can arrive out of order: an old "active" update arriving after
    # the cancellation must not turn the subscription back on.
    subscribe(stripe_fake)
    stripe_fake["subscriptions"]["sub_1"]["status"] = "canceled"
    stale = {"id": "sub_1", "customer": "cus_1", "status": "active"}
    send_webhook(event("customer.subscription.updated", stale, "evt_old"))
    assert db.get_account(OWNER)["subscription_status"] == "canceled"


def test_an_old_subscription_ending_doesnt_cancel_a_new_one(stripe_fake):
    subscribe(stripe_fake, sub_id="sub_new", event_id="evt_new")
    subscription_event(stripe_fake, "customer.subscription.deleted", "canceled", sub_id="sub_old")
    assert db.get_account(OWNER)["subscription_status"] == "active"
    assert db.get_account(OWNER)["stripe_subscription"] == "sub_new"


def test_subscription_event_before_checkout_finds_the_owner_in_metadata(stripe_fake):
    stripe_fake["subscriptions"]["sub_1"] = {"id": "sub_1", "customer": "cus_9", "status": "active"}
    obj = {"id": "sub_1", "customer": "cus_9", "metadata": {"owner": OWNER}}
    send_webhook(event("customer.subscription.created", obj))
    assert billing.is_paid(OWNER)


def test_repeated_events_are_handled_once(stripe_fake):
    subscribe(stripe_fake)
    subscribe(stripe_fake)  # same event id again
    assert stripe_fake["fetched"] == ["sub_1"]


def test_unknown_customers_and_other_events_are_ignored(stripe_fake):
    obj = {"id": "sub_x", "customer": "cus_unknown", "status": "active"}
    assert send_webhook(event("customer.subscription.updated", obj)).status_code == 200
    assert send_webhook(event("payment_intent.created", {}, "evt_x")).status_code == 200
    one_time = {"client_reference_id": OWNER, "mode": "payment", "customer": "cus_1"}
    assert send_webhook(event("checkout.session.completed", one_time, "evt_y")).status_code == 200
    assert stripe_fake["fetched"] == []
    assert not billing.is_paid(OWNER)


def test_a_failed_stripe_call_lets_stripe_retry(stripe_fake, monkeypatch):
    def down(subscription_id):
        raise stripe.APIConnectionError("Stripe unreachable")

    monkeypatch.setattr(billing, "_get_subscription", down)
    assert subscribe(stripe_fake).status_code == 500  # Stripe will send it again
    monkeypatch.setattr(billing, "_get_subscription", lambda s: stripe_fake["subscriptions"][s])
    assert subscribe(stripe_fake).status_code == 200  # the retry isn't skipped
    assert billing.is_paid(OWNER)


# --- Secrets and modes -------------------------------------------------------


def test_stripe_secrets_never_reach_the_logs(stripe_fake, caplog):
    with caplog.at_level(logging.DEBUG):
        subscribe(stripe_fake)
        client.post("/v1/billing/checkout", headers=AUTH)
        client.post("/v1/billing/portal", headers=AUTH)
        send_webhook(event("invoice.paid", {}), secret="whsec_wrong")
    assert "subscription is now active" in caplog.text  # something was logged
    for secret in (SECRET_KEY, WEBHOOK_SECRET, KEY):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("key", "mode"),
    [("", "off"), ("sk_test_abc", "test"), ("rk_test_abc", "test"), ("sk_live_abc", "live"),
     ("rk_live_abc", "live")],
)  # fmt: skip
def test_stripe_mode_comes_from_the_key_prefix(monkeypatch, key, mode):
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    assert billing.stripe_mode() == mode
