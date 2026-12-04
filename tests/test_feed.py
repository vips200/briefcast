"""Offline tests for the private podcast feed (Stage 7).

They reuse the API test setup: a temporary database and output folder, fake
Gemini steps that write an 8-byte "fake mp3", and test API keys.
"""

# The `calls` and `client` fixtures are imported from test_api; pytest finds
# them by parameter name, which ruff reads as a redefinition (F811).
# ruff: noqa: F811

import json
import logging
import struct
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient
from test_api import AUTH, BODY, KEY, OTHER_KEY, calls, client, wait_for  # noqa: F401

from briefcast import db, feed, jobs, sources
from briefcast.config import settings
from briefcast.main import _HideFeedTokens, app

ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
OTHER_AUTH = {"Authorization": f"Bearer {OTHER_KEY}"}


@pytest.fixture(autouse=True)
def fresh_feed_state():
    """The rate-limit counts and episode cache live in memory; start each test clean."""
    feed._hits.clear()
    feed._episode_cache.clear()


def feed_path(client, headers=AUTH) -> str:
    """The feed URL's path (the test server is http://testserver)."""
    url = client.get("/v1/feed", headers=headers).json()["feed_url"]
    assert url.startswith("http://testserver/feed/")
    return url.removeprefix("http://testserver")


def make_episode(client, headers=AUTH) -> str:
    job_id = client.post("/v1/briefings", json=BODY, headers=headers).json()["id"]
    assert wait_for(client, job_id, headers=headers)["status"] == "done"
    return job_id


def parse(response) -> ET.Element:
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/rss+xml")
    return ET.fromstring(response.content)  # raises if the XML is broken


# --- Feed URL ----------------------------------------------------------------


def test_feed_url_needs_auth(client):
    assert client.get("/v1/feed").status_code == 401
    assert client.post("/v1/feed/rotate").status_code == 401


def test_feed_url_has_a_long_token_and_never_the_api_key(client):
    path = feed_path(client)
    token = path.removeprefix("/feed/").removesuffix(".xml")
    assert len(token) >= 32
    assert all(c.isalnum() or c in "-_" for c in token)  # URL-safe
    assert KEY not in path and db.owner_id(KEY) not in path
    assert feed_path(client) == path  # stable between calls
    assert feed_path(client, OTHER_AUTH) != path  # each key has its own


# --- The RSS -----------------------------------------------------------------


def test_feed_is_valid_rss_with_itunes_tags(client):
    job_id = make_episode(client)
    path = feed_path(client)

    rss = parse(client.get(path))
    assert rss.tag == "rss" and rss.get("version") == "2.0"
    channel = rss.find("channel")
    assert channel.findtext("title") == "My Briefcast"  # until PATCH /v1/feed renames it
    assert channel.findtext("description")
    assert channel.findtext(f"{ITUNES}author") == "Briefcast"
    assert channel.findtext(f"{ITUNES}explicit") == "false"
    assert channel.find(f"{ITUNES}category").get("text") == "Technology"
    assert channel.find(f"{ITUNES}image").get("href") == "http://testserver/static/cover.png"

    [item] = channel.findall("item")
    assert item.findtext("title") == "Heat Pumps in a Minute"
    # FAKE_SCRIPT has no summary, so it falls back to the first citation.
    assert item.findtext(f"{ITUNES}summary") == "Heat pumps move heat."
    assert item.findtext("description").startswith("<p>Heat pumps move heat.</p>")
    assert item.findtext(f"{CONTENT}encoded") == item.findtext("description")
    assert parsedate_to_datetime(item.findtext("pubDate")).tzinfo is not None
    assert item.findtext("guid") == job_id
    assert item.find("guid").get("isPermaLink") == "false"
    assert item.findtext(f"{ITUNES}duration") == "0:00:02"  # 1.5s, rounded
    enclosure = item.find("enclosure")
    assert enclosure.get("type") == "audio/mpeg"
    assert enclosure.get("length") == str(len(b"fake mp3"))
    assert enclosure.get("url") == f"http://testserver{path.removesuffix('.xml')}/{job_id}.mp3"


def test_feed_lists_newest_first_and_at_most_100(client, calls):
    owner = db.owner_id(KEY)
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    for i in range(105):
        job_id = f"{i:032x}"
        (settings.output_dir / f"{job_id}.mp3").write_bytes(b"x")
        feed.episode_path(job_id).write_text(json.dumps({
            "id": job_id, "owner": owner, "title": f"Episode {i}", "summary": "s",
            "duration_seconds": 60, "created_at": f"2026-10-{1 + i // 10:02d}T{i % 10:02d}:00:00+00:00",
            "size": 1,
        }))  # fmt: skip

    items = parse(client.get(feed_path(client))).findall("channel/item")
    assert len(items) == 100
    assert items[0].findtext("title") == "Episode 104"  # the newest
    assert items[-1].findtext("title") == "Episode 5"


def test_other_users_episodes_are_never_included(client):
    mine = make_episode(client)
    theirs = make_episode(client, OTHER_AUTH)

    my_path = feed_path(client)
    guids = [g.text for g in parse(client.get(my_path)).iter("guid")]
    assert guids == [mine]
    # Their job id under my token is the same 404 as a made-up one.
    base = my_path.removesuffix(".xml")
    assert client.get(f"{base}/{theirs}.mp3").status_code == 404
    assert client.get(f"{base}/{mine}.mp3").status_code == 200


def test_failed_jobs_are_not_episodes(client, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("TTS exploded")

    monkeypatch.setattr(jobs, "render_audio", broken)
    job_id = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    assert wait_for(client, job_id)["status"] == "failed"
    assert parse(client.get(feed_path(client))).findall("channel/item") == []


# --- Wrong tokens ------------------------------------------------------------


@pytest.mark.parametrize("token", ["nope", "x" * 43, KEY, db.owner_id(KEY)])
def test_wrong_feed_token_is_404_not_401(client, token):
    job_id = make_episode(client)
    assert client.get(f"/feed/{token}.xml").status_code == 404
    assert client.head(f"/feed/{token}.xml").status_code == 404
    assert client.get(f"/feed/{token}/{job_id}.mp3").status_code == 404


def test_odd_job_ids_are_404(client):
    base = feed_path(client).removesuffix(".xml")
    for job_id in ["..", "..%2Ftest", "ABC", "0" * 31]:
        assert client.get(f"{base}/{job_id}.mp3").status_code == 404
    assert feed.episode_for(db.owner_id(KEY), "../../etc/passwd") is None


# --- Audio for podcast apps --------------------------------------------------


def test_episode_audio_needs_no_header_and_supports_range_and_head(client):
    job_id = make_episode(client)
    url = f"{feed_path(client).removesuffix('.xml')}/{job_id}.mp3"

    full = client.get(url)  # note: no Authorization header
    assert full.status_code == 200
    assert full.content == b"fake mp3"
    assert full.headers["content-type"] == "audio/mpeg"
    assert full.headers["accept-ranges"] == "bytes"

    part = client.get(url, headers={"Range": "bytes=0-3"})
    assert part.status_code == 206
    assert part.content == b"fake"
    assert part.headers["content-range"] == "bytes 0-3/8"

    head = client.head(url)
    assert head.status_code == 200
    assert head.headers["content-length"] == "8"
    assert head.content == b""

    assert client.head(feed_path(client)).status_code == 200


def test_cover_is_a_public_square_png_of_at_least_1400px(client):
    response = client.get("/static/cover.png")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    png = response.content
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])  # from the IHDR header
    assert width == height >= 1400


def test_every_url_in_the_feed_answers_head_and_get_without_auth(client):
    # Apple Podcasts checks the feed, the cover and each episode with HEAD
    # before using them; a 405 on any of them can make it refuse the show.
    make_episode(client)
    path = feed_path(client)
    channel = parse(client.get(path)).find("channel")
    urls = [
        path,
        channel.find(f"{ITUNES}image").get("href"),
        channel.findtext("image/url"),
        *[e.get("url") for e in channel.iter("enclosure")],
    ]
    for url in urls:
        url = url.removeprefix("http://testserver")
        assert client.head(url).status_code == 200, url
        assert client.get(url).status_code == 200, url
    assert client.head("/static/cover.png").headers["content-type"] == "image/png"


# --- Rotation ----------------------------------------------------------------


def test_rotating_gives_a_new_url_and_kills_the_old_one(client):
    job_id = make_episode(client)
    old = feed_path(client)

    new_url = client.post("/v1/feed/rotate", headers=AUTH).json()["feed_url"]
    new = new_url.removeprefix("http://testserver")

    assert new != old
    assert feed_path(client) == new  # GET /v1/feed now returns the new one
    assert client.get(old).status_code == 404
    assert client.get(f"{old.removesuffix('.xml')}/{job_id}.mp3").status_code == 404
    # The episodes come along to the new URL.
    assert [g.text for g in parse(client.get(new)).iter("guid")] == [job_id]
    # Other keys are untouched.
    other = feed_path(client, OTHER_AUTH)
    assert client.get(other).status_code == 200


# --- Restarts ----------------------------------------------------------------


def test_feed_survives_a_restart_that_wipes_sqlite(calls):
    with TestClient(app) as c:
        job_id = make_episode(c)
        c.post("/v1/feed/rotate", headers=AUTH)  # the rotation must survive too
        path = feed_path(c)

    # Like a Cloud Run restart: the database is gone, the bucket isn't, and
    # nothing is cached in memory.
    settings.database_path.unlink()
    feed._episode_cache.clear()

    with TestClient(app) as c:
        assert c.get(f"/v1/briefings/{job_id}", headers=AUTH).status_code == 404  # SQLite is empty
        assert feed_path(c) == path
        assert [g.text for g in parse(c.get(path)).iter("guid")] == [job_id]
        assert c.get(f"{path.removesuffix('.xml')}/{job_id}.mp3").content == b"fake mp3"


# --- Rate limit and logs -----------------------------------------------------


def test_feed_requests_are_rate_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "feed_rate_limit_per_minute", 3)
    path = feed_path(client)
    assert [client.get(path).status_code for _ in range(4)] == [200, 200, 200, 429]


def test_guessing_tokens_does_not_slow_down_real_feeds(client, monkeypatch):
    monkeypatch.setattr(settings, "feed_rate_limit_per_minute", 3)
    path = feed_path(client)
    codes = [client.get(f"/feed/guess{i}.xml").status_code for i in range(5)]
    assert codes == [404, 404, 404, 429, 429]
    assert client.get(path).status_code == 200


def test_access_log_hides_feed_tokens():
    # The shape of uvicorn's access log: client, method, path, version, status.
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/feed/SECRETTOKEN123/abc.mp3?x=1", "1.1", 206), None,
    )  # fmt: skip
    assert _HideFeedTokens().filter(record)
    message = record.getMessage()
    assert "SECRETTOKEN123" not in message
    assert "/feed/[token]/abc.mp3" in message


# --- Feed title and owner ----------------------------------------------------


def channel_of(client) -> ET.Element:
    return parse(client.get(feed_path(client))).find("channel")


def test_feed_title_defaults_and_can_be_renamed(client):
    assert client.get("/v1/feed", headers=AUTH).json()["title"] == "My Briefcast"

    r = client.patch("/v1/feed", json={"title": "Chris's Briefcast"}, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["title"] == "Chris's Briefcast"
    assert r.json()["feed_url"].endswith(".xml")  # same URL as before
    channel = channel_of(client)
    assert channel.findtext("title") == "Chris's Briefcast"
    assert channel.findtext("image/title") == "Chris's Briefcast"
    # Each key has its own title.
    assert client.get("/v1/feed", headers=OTHER_AUTH).json()["title"] == "My Briefcast"


def test_feed_title_is_cleaned_and_limited(client):
    def patch(title):
        return client.patch("/v1/feed", json={"title": title}, headers=AUTH)

    assert patch("  Chris's\t\n  Briefcast \u200b\x07 ").json()["title"] == "Chris's Briefcast"
    assert patch("x" * 60).status_code == 200
    assert patch("x" * 61).status_code == 422
    assert patch("   \n ").status_code == 422
    assert patch("\x00\x1b").status_code == 422
    assert client.patch("/v1/feed", json={"title": "x"}).status_code == 401


def test_feed_title_with_markup_is_escaped_not_injected(client):
    title = 'Tom & Jerry <script>alert("x")</script>'
    assert client.patch("/v1/feed", json={"title": title}, headers=AUTH).status_code == 200
    assert channel_of(client).findtext("title") == title  # survives the XML intact
    setup = client.get(
        client.get("/v1/feed/setup", headers=AUTH)
        .json()["setup_url"]
        .removeprefix("http://testserver")
    )
    assert "<script>alert" not in setup.text
    assert "Tom &amp; Jerry &lt;script&gt;" in setup.text


def test_feed_title_survives_a_restart(calls):
    with TestClient(app) as c:
        c.patch("/v1/feed", json={"title": "Chris's Briefcast"}, headers=AUTH)
        c.post("/v1/feed/rotate", headers=AUTH)  # rotating keeps the title too
    settings.database_path.unlink()
    with TestClient(app) as c:
        assert channel_of(c).findtext("title") == "Chris's Briefcast"


def test_feed_lists_an_owner_with_the_contact_email(client, monkeypatch):
    monkeypatch.setattr(settings, "contact_email", "me@example.com")
    owner = channel_of(client).find(f"{ITUNES}owner")
    assert owner.findtext(f"{ITUNES}email") == "me@example.com"
    assert owner.findtext(f"{ITUNES}name") == "Briefcast"
    assert channel_of(client).findtext(f"{ITUNES}author") == "Briefcast"

    monkeypatch.setattr(settings, "contact_email", "")
    assert channel_of(client).find(f"{ITUNES}owner") is None


# --- Show notes --------------------------------------------------------------

SCRIPT_WITH_NOTES = {
    "title": "Robots That Swim",
    "summary": "Tiny robots swim with vibrating tails. Thicker liquids are next.",
    "key_points": ["They are the size of a grain of rice.", "Top speed is two body lengths a second.",
                   "Tests ran for six weeks."],
    "turns": [{"speaker": "Host A", "text": "Hi."}, {"speaker": "Host B", "text": "Bye."}],
    "citations": [{"claim": "They swim.", "source_index": 1}],
}  # fmt: skip


def test_show_notes_have_summary_key_points_and_linked_sources(client, calls, monkeypatch):
    monkeypatch.setattr(jobs, "write_script", lambda *a, **k: SCRIPT_WITH_NOTES)

    def fake_get(url):
        import httpx

        return httpx.Response(
            200, text="<html><head><title>Tiny Robots & Co</title></head><body><article>"
            + "<p>Robots the size of rice swim using tails. " * 20 + "</p></article></body></html>",
            headers={"content-type": "text/html"}, request=httpx.Request("GET", url),
        )  # fmt: skip

    monkeypatch.setattr(sources, "_http_get", fake_get)
    body = {
        "inputs": ["https://news.example.com/robots?id=1&x=2", "Some pasted notes."],
        "minutes": 1,
    }
    job_id = client.post("/v1/briefings", json=body, headers=AUTH).json()["id"]
    assert wait_for(client, job_id)["status"] == "done"

    saved = json.loads(feed.episode_path(job_id).read_text())
    assert saved["key_points"] == SCRIPT_WITH_NOTES["key_points"]
    assert saved["sources"] == [
        {"url": "https://news.example.com/robots?id=1&x=2", "title": "Tiny Robots & Co"}
    ]  # the pasted text has no link

    item = channel_of(client).find("item")
    notes = item.findtext("description")
    assert notes.startswith(f"<p>{SCRIPT_WITH_NOTES['summary']}</p>")
    assert "<li>Top speed is two body lengths a second.</li>" in notes
    assert (
        '<a href="https://news.example.com/robots?id=1&amp;x=2">Tiny Robots &amp; Co</a>' in notes
    )
    assert item.findtext(f"{CONTENT}encoded") == notes
    assert item.findtext(f"{ITUNES}summary") == SCRIPT_WITH_NOTES["summary"]


def test_old_episodes_without_notes_still_work(client):
    owner = db.owner_id(KEY)
    job_id = "a" * 32
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    (settings.output_dir / f"{job_id}.mp3").write_bytes(b"old mp3")
    feed.episode_path(job_id).write_text(json.dumps({  # the Stage 7 format
        "id": job_id, "owner": owner, "title": "Old One", "summary": "From before notes.",
        "duration_seconds": 30, "created_at": "2026-10-28T16:00:00+00:00", "size": 7,
    }))  # fmt: skip

    item = channel_of(client).find("item")
    assert item.findtext("description") == "<p>From before notes.</p>"
    url = item.find("enclosure").get("url").removeprefix("http://testserver")
    assert client.get(url).content == b"old mp3"


def test_project_is_in_the_episode_and_show_notes(client, calls):
    body = {**BODY, "project": "Rocket & App"}
    job_id = client.post("/v1/briefings", json=body, headers=AUTH).json()["id"]
    assert wait_for(client, job_id)["status"] == "done"

    assert json.loads(feed.episode_path(job_id).read_text())["project"] == "Rocket & App"
    item = channel_of(client).find("item")
    assert item.findtext("title").startswith("Rocket & App — ")
    notes = item.findtext("description")
    assert notes.startswith("<p><strong>Project:</strong> Rocket &amp; App</p>")


def test_show_notes_escape_markup_and_skip_non_web_links():
    notes = feed.show_notes_html({
        "summary": "A <b>bold</b> claim & more.",
        "key_points": ['<img src=x onerror="alert(1)">'],
        "sources": [{"url": "javascript:alert(1)", "title": "bad"},
                    {"url": "https://ok.example.com/a", "title": None}],
    })  # fmt: skip
    assert "<b>" not in notes and "&lt;b&gt;bold&lt;/b&gt; claim &amp; more." in notes
    assert "<img" not in notes
    assert "javascript:" not in notes
    assert '<a href="https://ok.example.com/a">https://ok.example.com/a</a>' in notes


def test_show_notes_start_with_what_needs_you():
    notes = feed.show_notes_html({
        "summary": "A recap.",
        "needs_you": "One thing needs you: the <login> test failed.",
        "project": "shop",
    })  # fmt: skip
    assert notes.startswith(
        "<p><strong>One thing needs you: the &lt;login&gt; test failed.</strong></p>"
    )
    assert "needs you" not in feed.show_notes_html({"summary": "Not a recap.", "needs_you": ""})


# --- Setup page --------------------------------------------------------------


def setup_path(client, headers=AUTH) -> str:
    url = client.get("/v1/feed/setup", headers=headers).json()["setup_url"]
    return url.removeprefix("http://testserver")


def test_setup_url_needs_auth_and_matches_the_feed(client):
    assert client.get("/v1/feed/setup").status_code == 401
    path = setup_path(client)
    assert path == feed_path(client).removesuffix(".xml") + "/setup"
    assert client.get("/v1/feed", headers=AUTH).json()["setup_url"].endswith(path)


def test_setup_page_has_the_apple_button_and_copy_link(client):
    path = setup_path(client)
    feed_url = "http://testserver" + feed_path(client)
    r = client.get(path)  # no Authorization header: the token in the path is enough

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    page = r.text
    assert 'name="viewport"' in page  # mobile friendly
    assert f'href="podcast://testserver{feed_path(client)}"' in page
    assert "Add to Apple Podcasts" in page and "Copy feed link" in page
    assert json.dumps(feed_url) in page  # what the copy button copies
    assert "My Briefcast" in page
    # The URL holds the token: keep it out of caches, search and Referer headers.
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in r.headers["x-robots-tag"]
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert client.head(path).status_code == 200


def test_setup_page_follows_the_feed_rules(client, monkeypatch):
    assert client.get("/feed/wrong-token/setup").status_code == 404
    old = setup_path(client)
    client.post("/v1/feed/rotate", headers=AUTH)
    assert client.get(old).status_code == 404  # rotated away
    assert client.get(setup_path(client)).status_code == 200

    feed._hits.clear()
    monkeypatch.setattr(settings, "feed_rate_limit_per_minute", 2)
    path = setup_path(client)
    assert [client.get(path).status_code for _ in range(3)] == [200, 200, 429]
