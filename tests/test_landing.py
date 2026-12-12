"""Offline tests for the public landing page, its sample episode, and the waitlist."""

import re
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from briefcast import db
from briefcast.config import settings
from briefcast.main import app

client = TestClient(app)
JSON = {"Accept": "application/json"}


@pytest.fixture(autouse=True)
def tmp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    db.init()


def waitlist_emails() -> list[str]:
    with closing(db.connect()) as conn:
        return [r["email"] for r in conn.execute("SELECT email FROM waitlist")]


def test_landing_page():
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    page = response.text
    assert "Your AI agent's work, as a podcast on your iPhone." in page
    # The sample player sits in the hero, before the sign-up form.
    assert page.index('src="/static/sample.mp3"') < page.index('action="/signup"')
    assert page.index('action="/signup"') < page.index('action="/waitlist"')
    assert 'src="/static/sample.mp3"' in page
    assert 'action="/waitlist"' in page
    # Locked down: nothing loads from other sites.
    csp = response.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "form-action 'self'" in csp


def test_landing_page_talks_about_free_trial_and_pricing():
    page = " ".join(client.get("/").text.split())
    assert "Start with 10 free episodes" in page and "$7/month" in page
    assert "5 free" not in page


def test_landing_page_points_to_the_open_source_code():
    page = " ".join(client.get("/").text.split())
    assert "Prefer to run it yourself? Briefcast is open source." in page
    assert '<a href="https://github.com/vips200/briefcast">View the code on GitHub</a>' in page
    # Under "How it works", before the questions.
    assert page.index("How it works") < page.index("open source") < page.index("Questions")


def test_cost_answer_mentions_self_hosting_and_pricing():
    page = " ".join(client.get("/").text.split())
    assert (
        "Self-hosting is free, using your own Gemini API key. The hosted version at "
        "briefcast.dev includes 10 free episodes, then $7/month." in page
    )


def test_landing_page_links_the_legal_pages():
    page = " ".join(client.get("/").text.split())
    footer = page[page.index("<footer>") :]
    assert 'href="/privacy"' in footer and 'href="/terms"' in footer
    assert page.index('action="/signup"') < page.index("By signing up you agree to the")
    assert page.index("By signing up you agree to the") < page.index('action="/waitlist"')


@pytest.mark.parametrize(
    ("path", "title"), [("/privacy", "Privacy Policy"), ("/terms", "Terms of Service")]
)
def test_legal_pages(path, title):
    response = client.get(path)
    assert response.status_code == 200
    assert f"<h1>{title}</h1>" in response.text
    assert "Last updated December 12, 2026" in response.text
    assert "hello@briefcast.dev" in response.text
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert client.head(path).status_code == 200


def test_privacy_policy_matches_what_the_code_does():
    page = " ".join(client.get("/privacy").text.split())
    assert f"deleted automatically {settings.input_retention_days} days" in page
    assert settings.input_retention_days == 30
    assert "We never sell your data" in page
    assert "Gemini" in page and "Google Cloud" in page


@pytest.mark.parametrize("path", ["/privacy", "/terms"])
def test_legal_pages_say_who_runs_it_and_for_whom(path):
    page = " ".join(client.get(path).text.split())
    assert "Terry Rossi, a sole proprietor" in page
    assert "intended for users in the United States" in page


def test_terms_name_florida_law_and_privacy_promises_unsubscribe():
    assert "laws of the State of Florida, USA" in client.get("/terms").text
    privacy = " ".join(client.get("/privacy").text.split())
    assert "Every email will include an unsubscribe line" in privacy


def test_terms_match_the_free_limits():
    page = " ".join(client.get("/terms").text.split())
    assert f"{type(settings)(_env_file=None).free_episodes} free episodes" in page
    assert "up to 5 minutes each" in page and "18 or older" in page


def test_terms_match_live_billing():
    page = " ".join(client.get("/terms").text.split())
    assert "Briefcast Monthly for $7/month" in page and "Stripe" in page
    assert "cancel anytime" in page and "/v1/billing/portal" in page
    assert "up to 15 minutes" in page
    assert "Paid plans are coming" not in page and "early access" not in page.lower()


def test_privacy_names_stripe_and_what_we_keep():
    page = " ".join(client.get("/privacy").text.split())
    assert "Stripe" in page and "never see or store your card number" in page
    assert "Stripe customer ID, subscription ID and subscription status" in page
    assert "we cancel it before deleting your data" in page
    assert "paid plans open" not in page and "early access" not in page.lower()


def test_landing_page_never_links_a_feed():
    # The page is public, so it must not contain any feed URL or token.
    page = client.get("/").text
    assert "/feed/" not in page
    assert not re.search(r"[A-Za-z0-9_-]{43}", page)  # the length of a feed token


def test_landing_page_answers_head():
    assert client.head("/").status_code == 200


def test_sample_mp3_is_public_and_supports_range():
    response = client.get("/static/sample.mp3")
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert len(response.content) > 100_000
    # The audio player asks for pieces of the file.
    part = client.get("/static/sample.mp3", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206
    assert len(part.content) == 100


def test_demo_video_section():
    page = client.get("/").text
    # Near the top: after the hero's sample, before everything else.
    assert page.index('src="/static/sample.mp3"') < page.index("Hear a real episode")
    assert page.index("Hear a real episode") < page.index("Made for builders")
    video = re.search(r"<video[^>]*>", page).group()
    assert "controls" in video and 'preload="metadata"' in video
    assert 'poster="/static/demo-poster.jpg"' in video
    assert "autoplay" not in video
    # The line is wrapped in the HTML, so compare it with spaces squeezed.
    text = " ".join(page.split())
    assert (
        "Made from a real Claude Code session. Two hosts recap what changed, "
        "whether the tests passed and how it deployed." in text
    )


def test_demo_video_is_public_and_supports_range():
    response = client.head("/static/demo.mp4")
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    part = client.get("/static/demo.mp4", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206
    assert len(part.content) == 100


def test_demo_poster_is_public():
    response = client.get("/static/demo-poster.jpg")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"


def test_waitlist_json_signup():
    response = client.post("/waitlist", data={"email": "  Ada@Example.com "}, headers=JSON)
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert waitlist_emails() == ["ada@example.com"]


def test_waitlist_plain_form_gets_a_thank_you_page():
    # Browsers without JavaScript post the form normally.
    response = client.post("/waitlist", data={"email": "grace@example.com"})
    assert response.status_code == 200
    assert "You're on the list" in response.text


def test_waitlist_repeat_is_stored_once_with_the_same_answer():
    first = client.post("/waitlist", data={"email": "ada@example.com"}, headers=JSON)
    again = client.post("/waitlist", data={"email": "ADA@example.com"}, headers=JSON)
    # Same reply, so the form can't reveal who already signed up.
    assert first.json() == again.json()
    assert waitlist_emails() == ["ada@example.com"]


@pytest.mark.parametrize(
    "email", ["", "not-an-email", "a@b", "two@@example.com", "x" * 250 + "@a.co"]
)
def test_waitlist_rejects_bad_emails(email):
    response = client.post("/waitlist", data={"email": email}, headers=JSON)
    assert response.status_code == 422
    assert response.json()["ok"] is False
    assert waitlist_emails() == []


def test_waitlist_honeypot_is_not_stored():
    response = client.post(
        "/waitlist", data={"email": "bot@example.com", "website": "spam"}, headers=JSON
    )
    assert response.status_code == 200  # the bot thinks it worked
    assert waitlist_emails() == []


def test_waitlist_rate_limit(monkeypatch):
    monkeypatch.setattr(settings, "waitlist_limit_per_hour", 2)
    for name in ("a", "b"):
        client.post("/waitlist", data={"email": f"{name}@example.com"}, headers=JSON)
    response = client.post("/waitlist", data={"email": "c@example.com"}, headers=JSON)
    assert response.status_code == 429
    assert waitlist_emails() == ["a@example.com", "b@example.com"]


def test_waitlist_refuses_huge_bodies():
    response = client.post("/waitlist", content=b"email=" + b"a" * 5000, headers=JSON)
    assert response.status_code == 413
