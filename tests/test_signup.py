"""Offline tests for self-serve sign-up, free early access and the free caps."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from briefcast import billing, db, feed, jobs, signup
from briefcast.config import settings
from briefcast.main import app

JSON = {"Accept": "application/json"}
BODY = {"inputs": ["some text"], "minutes": 3}
OWNER_KEY = "the-owners-key"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "output_dir", tmp_path / "output")
    monkeypatch.setattr(settings, "briefcast_api_keys", OWNER_KEY)
    monkeypatch.setattr(settings, "billing_exempt_keys", db.owner_id(OWNER_KEY))
    monkeypatch.setattr(settings, "public_base_url", "https://briefcast.test")
    monkeypatch.setattr(settings, "free_episodes", 10)
    monkeypatch.setattr(settings, "billing_enabled", False)
    monkeypatch.setattr(settings, "stripe_secret_key", "")
    monkeypatch.setattr(settings, "stripe_price_id", "")
    monkeypatch.setattr(settings, "signups_open", True)
    monkeypatch.setattr(settings, "signup_limit_per_hour", 30)
    monkeypatch.setattr(settings, "signup_limit_per_ip_per_day", 1000)
    monkeypatch.setattr(settings, "daily_episode_limit", 0)
    monkeypatch.setattr(settings, "free_max_minutes", 5)
    monkeypatch.setattr(settings, "rate_limit_per_hour", 0)
    monkeypatch.setattr(jobs, "enqueue", lambda job_id: None)  # jobs stay queued
    signup._attempts.clear()
    db.init()
    return TestClient(app)


def sign_up(client, email="ada@example.com", **headers):
    return client.post("/signup", data={"email": email}, headers={**JSON, **headers})


def key_of(client, email="ada@example.com") -> str:
    return sign_up(client, email).json()["api_key"]


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def table_text() -> str:
    with closing(db.connect()) as conn:
        return " ".join(str(v) for r in conn.execute("SELECT * FROM api_keys") for v in tuple(r))


# --- Getting a key -----------------------------------------------------------


def test_sign_up_gives_a_key_that_works_at_once(client):
    response = sign_up(client, "  Ada@Example.com ")
    assert response.status_code == 200
    data = response.json()
    assert data["api_key"].startswith("bc_")
    assert data["api_key"] in data["setup_command"]
    assert "--scope user" in data["setup_command"]
    assert "--scope project" not in data["setup_command"]
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/v1/account", headers=bearer(data["api_key"])).json()["free_episodes"] == 10


def test_only_hashes_are_stored(client):
    key = key_of(client)
    stored = table_text()
    assert key not in stored
    assert db.owner_id(key) in stored
    assert feed.token_for(key) not in stored


def test_plain_form_post_gets_a_page_with_the_key(client):
    response = client.post("/signup", data={"email": "ada@example.com"})
    assert response.status_code == 200
    assert "bc_" in response.text and "text/html" in response.headers["content-type"]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("email", ["", "nope", "a@b", "a b@c.de", "x" * 250 + "@c.de"])
def test_bad_emails_are_refused(client, email):
    assert sign_up(client, email).status_code == 422
    assert table_text() == ""


def test_honeypot_gets_no_key(client):
    data = {"email": "bot@example.com", "website": "spam"}
    response = client.post("/signup", data=data, headers=JSON)
    assert response.status_code == 200 and "api_key" not in response.json()
    assert table_text() == ""


def test_sign_ups_can_be_paused(client, monkeypatch):
    monkeypatch.setattr(settings, "signups_open", False)
    assert sign_up(client).status_code == 503


def test_waitlist_still_works_next_to_sign_up(client):
    response = client.post("/waitlist", data={"email": "ada@example.com"}, headers=JSON)
    assert response.json()["ok"] is True
    assert sign_up(client).status_code == 200


# --- One key per inbox, and the limits ---------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("ada@example.com", "ADA@example.com"),
        ("ada@example.com", "ada+more@example.com"),
        ("ada.b@gmail.com", "adab@gmail.com"),
        ("adab@gmail.com", "a.d.a.b+x@googlemail.com"),
    ],
)
def test_one_key_per_inbox(client, first, second):
    assert sign_up(client, first).status_code == 200
    repeat = sign_up(client, second)
    assert repeat.status_code == 409
    assert "api_key" not in repeat.json()
    assert settings.contact_email in repeat.json()["message"]


def test_dots_still_count_outside_gmail():
    assert signup.email_key("a.b@example.com") == "a.b@example.com"


def test_per_ip_limit_uses_the_address_our_proxy_added(client, monkeypatch):
    monkeypatch.setattr(settings, "signup_limit_per_ip_per_day", 2)
    # The caller can fake the first entry; only the last one counts.
    for i in range(2):
        headers = {"X-Forwarded-For": f"10.0.0.{i}, 8.8.8.8"}
        assert sign_up(client, f"u{i}@example.com", **headers).status_code == 200
    headers = {"X-Forwarded-For": "10.9.9.9, 8.8.8.8"}
    assert sign_up(client, "u3@example.com", **headers).status_code == 429
    headers = {"X-Forwarded-For": "8.8.4.4"}
    assert sign_up(client, "u4@example.com", **headers).status_code == 200


def test_ipv6_is_limited_per_64(client, monkeypatch):
    monkeypatch.setattr(settings, "signup_limit_per_ip_per_day", 1)
    headers = {"X-Forwarded-For": "2001:db8:1:1::1"}
    assert sign_up(client, "a@example.com", **headers).status_code == 200
    headers = {"X-Forwarded-For": "2001:db8:1:1::2"}
    assert sign_up(client, "b@example.com", **headers).status_code == 429


def test_hourly_limit_for_everyone(client, monkeypatch):
    monkeypatch.setattr(settings, "signup_limit_per_hour", 2)
    assert sign_up(client, "a@example.com").status_code == 200
    assert sign_up(client, "b@example.com").status_code == 200
    assert sign_up(client, "c@example.com").status_code == 429


# --- Feeds -------------------------------------------------------------------


def test_sign_up_key_gets_a_working_feed_and_rotation(client):
    key = key_of(client)
    token = feed.token_for(key)
    assert client.get(f"/feed/{token}.xml").status_code == 200
    assert client.get("/v1/feed", headers=bearer(key)).json()["setup_url"].endswith("/setup")

    new_url = client.post("/v1/feed/rotate", headers=bearer(key)).json()["feed_url"]
    new_token = new_url.rsplit("/", 1)[-1].removesuffix(".xml")
    assert new_token != token
    assert client.get(f"/feed/{new_token}.xml").status_code == 200
    assert client.get(f"/feed/{token}.xml").status_code == 404


def test_env_keys_keep_their_feeds(client):
    assert client.get(f"/feed/{feed.token_for(OWNER_KEY)}.xml").status_code == 200


# --- Revoking ----------------------------------------------------------------


def test_owner_can_revoke_a_key_and_free_the_email(client):
    key = key_of(client)
    token = feed.token_for(key)
    answer = client.post(
        "/v1/admin/keys/revoke", json={"email": "ADA+x@example.com"}, headers=bearer(OWNER_KEY)
    )
    assert answer.json() == {"revoked": True}
    assert client.get("/v1/account", headers=bearer(key)).status_code == 401
    assert client.get(f"/feed/{token}.xml").status_code == 404
    assert sign_up(client).status_code == 200


def test_only_exempt_keys_can_revoke(client):
    key = key_of(client)
    other = key_of(client, "bob@example.com")
    answer = client.post(
        "/v1/admin/keys/revoke", json={"email": "ada@example.com"}, headers=bearer(other)
    )
    assert answer.status_code == 404
    assert client.get("/v1/account", headers=bearer(key)).status_code == 200


# --- The 10 free episodes ----------------------------------------------------


def test_default_settings_for_early_access():
    fresh = type(settings)(_env_file=None)
    assert fresh.free_episodes == 10
    assert fresh.billing_enabled is False
    assert fresh.free_max_minutes == 5
    assert fresh.contact_email.endswith("@briefcast.dev")


def test_ten_episodes_then_the_friendly_message(client):
    key = key_of(client)
    for _ in range(10):
        assert client.post("/v1/briefings", json=BODY, headers=bearer(key)).status_code == 202
    refused = client.post("/v1/briefings", json=BODY, headers=bearer(key))
    assert refused.status_code == 402
    assert refused.json()["detail"] == (
        "You've used your 10 free early-access episodes. "
        "Paid plans are coming soon, and we'll email you."
    )


def test_exempt_key_stays_unlimited(client):
    for _ in range(11):
        assert client.post("/v1/briefings", json=BODY, headers=bearer(OWNER_KEY)).status_code == 202
    assert client.get("/v1/account", headers=bearer(OWNER_KEY)).json()["plan"] == "unlimited"


def test_no_checkout_link_with_billing_off_even_with_stripe_settings(client, monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_x")
    monkeypatch.setattr(settings, "stripe_price_id", "price_x")

    def must_not_run(params):
        raise AssertionError("Stripe was called")

    monkeypatch.setattr(billing, "_create_checkout_session", must_not_run)
    answer = client.post("/v1/billing/checkout", headers=bearer(key_of(client)))
    assert answer.status_code == 503
    assert "coming soon" in answer.json()["detail"]
    assert "stripe" not in answer.text.lower() and "$" not in answer.text


# --- Free caps ---------------------------------------------------------------


def test_free_keys_are_capped_at_five_minutes(client):
    key = key_of(client)
    long = {**BODY, "minutes": 6}
    refused = client.post("/v1/briefings", json=long, headers=bearer(key))
    assert refused.status_code == 422
    assert "up to 5 minutes" in refused.json()["detail"]
    assert client.post("/v1/briefings", json={**BODY, "minutes": 5}, headers=bearer(key)).is_success
    assert client.post("/v1/briefings", json=long, headers=bearer(OWNER_KEY)).status_code == 202


def test_daily_limit_is_shared_and_skips_exempt_keys(client, monkeypatch):
    monkeypatch.setattr(settings, "daily_episode_limit", 2)
    first, second = key_of(client), key_of(client, "bob@example.com")
    # The owner's own episodes don't use up the public allowance.
    client.post("/v1/briefings", json=BODY, headers=bearer(OWNER_KEY))
    assert client.post("/v1/briefings", json=BODY, headers=bearer(first)).status_code == 202
    assert client.post("/v1/briefings", json=BODY, headers=bearer(second)).status_code == 202
    refused = client.post("/v1/briefings", json=BODY, headers=bearer(first))
    assert refused.status_code == 429
    assert "try again tomorrow" in refused.json()["detail"]
    assert client.post("/v1/briefings", json=BODY, headers=bearer(OWNER_KEY)).status_code == 202


def test_failed_jobs_still_count_toward_the_daily_limit(client, monkeypatch):
    monkeypatch.setattr(settings, "daily_episode_limit", 1)
    key = key_of(client)
    job = client.post("/v1/briefings", json=BODY, headers=bearer(key)).json()
    db.update_job(job["id"], status="failed", error="boom")
    assert client.post("/v1/briefings", json=BODY, headers=bearer(key)).status_code == 429
