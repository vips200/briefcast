"""Self-hosted mode (SELF_HOSTED=true): your own Gemini key, your own server.

The hosted-only parts (sign-up, waitlist, billing, briefcast.dev's pages)
are gone, and the free-episode limits don't apply. The API and the private
feed work as usual. Jobs are never run here (enqueue is faked), so no test
calls Gemini.
"""

import logging

import pytest
from fastapi.testclient import TestClient

from briefcast import db, jobs, main
from briefcast.config import settings
from briefcast.main import app

KEY = "self-hosted-test-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
BODY = {"inputs": ["Heat pumps move heat instead of making it."], "minutes": 1}

client = TestClient(app)

HOSTED_ONLY = [
    ("GET", "/privacy"),
    ("GET", "/terms"),
    ("GET", "/static/sample.mp3"),
    ("GET", "/static/demo.mp4"),
    ("GET", "/static/demo-poster.jpg"),
    ("POST", "/waitlist"),
    ("POST", "/signup"),
    ("POST", "/v1/billing/checkout"),
    ("POST", "/v1/billing/portal"),
    ("POST", "/stripe/webhook"),
    ("GET", "/billing/success"),
    ("GET", "/billing/cancelled"),
]


@pytest.fixture
def self_hosted(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "self_hosted", True)
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "output_dir", tmp_path / "output")
    monkeypatch.setattr(settings, "briefcast_api_keys", KEY)
    monkeypatch.setattr(settings, "billing_exempt_keys", "")
    # The hosted defaults, which self-hosting must ignore.
    monkeypatch.setattr(settings, "free_episodes", 2)
    monkeypatch.setattr(settings, "free_max_minutes", 5)
    monkeypatch.setattr(settings, "daily_episode_limit", 1)
    monkeypatch.setattr(settings, "rate_limit_per_hour", 0)
    monkeypatch.setattr(jobs, "enqueue", lambda job_id: None)  # jobs stay queued
    db.init()


@pytest.mark.parametrize(("method", "path"), HOSTED_ONLY)
def test_hosted_only_routes_are_gone(self_hosted, method, path):
    assert client.request(method, path, headers=AUTH).status_code == 404


# The billing portal answers 404 on the hosted service too, before subscribing.
@pytest.mark.parametrize(("method", "path"), [r for r in HOSTED_ONLY if "portal" not in r[1]])
def test_hosted_routes_still_exist_on_the_hosted_service(monkeypatch, tmp_path, method, path):
    assert not settings.self_hosted  # the default
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "briefcast_api_keys", KEY)
    db.init()
    assert client.request(method, path, headers=AUTH).status_code != 404


def test_home_page_is_plain_and_has_no_sign_up(self_hosted):
    page = client.get("/")
    assert page.status_code == 200
    assert "self-hosted Briefcast server" in page.text
    assert "/signup" not in page.text and "briefcast.dev" not in page.text
    assert "/feed/" not in page.text


def test_no_episode_limits_with_your_own_key(self_hosted):
    # More episodes than FREE_EPISODES and DAILY_EPISODE_LIMIT, longer than
    # FREE_MAX_MINUTES: all fine.
    for _ in range(4):
        response = client.post("/v1/briefings", json={**BODY, "minutes": 15}, headers=AUTH)
        assert response.status_code == 202
    assert client.get("/v1/account", headers=AUTH).json()["plan"] == "unlimited"


def test_the_feed_works(self_hosted):
    info = client.get("/v1/feed", headers=AUTH).json()
    assert info["feed_url"].startswith(settings.public_base_url.rstrip("/") + "/feed/")
    path = info["feed_url"].removeprefix(settings.public_base_url.rstrip("/"))
    assert client.get(path).status_code == 200


def test_keys_are_still_required(self_hosted):
    assert client.post("/v1/briefings", json=BODY).status_code == 401


def test_startup_warns_about_missing_settings_without_values(monkeypatch, caplog):
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "briefcast_api_keys", "")
    monkeypatch.setattr(settings, "contact_email", "hello@briefcast.dev")
    with caplog.at_level(logging.INFO, logger="briefcast"):
        main._check_self_hosted_setup()
    text = caplog.text
    assert "GEMINI_API_KEY is empty" in text
    assert "BRIEFCAST_API_KEYS is empty" in text
    assert "CONTACT_EMAIL" in text

    caplog.clear()
    monkeypatch.setattr(settings, "gemini_api_key", "AIza-secret-value")
    monkeypatch.setattr(settings, "briefcast_api_keys", "my-secret-key")
    monkeypatch.setattr(settings, "contact_email", "me@example.com")
    with caplog.at_level(logging.INFO, logger="briefcast"):
        main._check_self_hosted_setup()
    assert "WARNING" not in caplog.text
    assert "AIza-secret-value" not in caplog.text and "my-secret-key" not in caplog.text
