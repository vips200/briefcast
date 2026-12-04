"""Stage 7: a private podcast feed for each API key.

Every finished API briefing shows up in the caller's podcast app (Apple
Podcasts, Overcast, Pocket Casts) through a secret feed URL:

    /feed/<feed token>.xml              the RSS feed (newest 100 episodes)
    /feed/<feed token>/<job id>.mp3     each episode's audio

Podcast apps can't send a bearer header, so the secret is in the URL. That's
why the feed token is NOT the API key: it's derived from it with HMAC, which
can't be reversed, so a leaked feed URL never reveals the API key. Rotating
the token (POST /v1/feed/rotate) bumps a counter that's mixed into the HMAC,
so the old URL stops working and the API key stays the same.

What's stored, all in the output folder (on Cloud Run that's the Cloud
Storage bucket, which survives restarts, unlike SQLite):

    <job id>.mp3              the audio (already there before Stage 7)
    <job id>.episode.json     the episode's title, show notes, duration, size...
    feeds/<owner>.json        per-key feed settings: rotation counter and title

The feed is built from the .episode.json files, never from SQLite, so it
survives restarts. Episodes record their owner (the sha256 of the API key
that's also used in SQLite), not the feed token, so rotating keeps them.
"""

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime
from email.utils import format_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from briefcast import db
from briefcast.config import settings
from briefcast.script import key_points_of, summary_of

MAX_EPISODES = 100
DEFAULT_TITLE = "My Briefcast"
MAX_TITLE_CHARS = 60
EPISODE_SUFFIX = ".episode.json"
# Job ids are uuid4().hex. Checking the shape also stops path tricks like "../".
JOB_ID = re.compile(r"[0-9a-f]{32}")

COVER_PATH = Path(__file__).parent / "static" / "cover.png"

ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM = "http://www.w3.org/2005/Atom"
CONTENT = "http://purl.org/rss/1.0/modules/content/"  # for <content:encoded>
# So the XML says <itunes:author> instead of <ns0:author>.
ET.register_namespace("itunes", ITUNES)
ET.register_namespace("atom", ATOM)
ET.register_namespace("content", CONTENT)


# --- Per-key feed settings ----------------------------------------------------
# feeds/<owner>.json holds {"generation": <rotations so far>, "title": "..."}.
# Missing file or missing keys mean the defaults (0 and DEFAULT_TITLE).


def _settings_path(owner: str) -> Path:
    return settings.output_dir / "feeds" / f"{owner}.json"


def _load_settings(owner: str) -> dict:
    try:
        return json.loads(_settings_path(owner).read_text())
    except FileNotFoundError:
        return {}


def _save_settings(owner: str, **changes) -> None:
    path = _settings_path(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**_load_settings(owner), **changes}, ensure_ascii=False))


def _generation(owner: str) -> int:
    """How many times this owner has rotated their feed token (0 = never)."""
    return _load_settings(owner).get("generation", 0)


def feed_title(owner: str) -> str:
    return _load_settings(owner).get("title") or DEFAULT_TITLE


def clean_title(raw: str) -> str:
    """Make a feed title safe and tidy, or raise ValueError.

    Drops control and other invisible characters (they can confuse podcast
    apps), squeezes runs of spaces, and enforces 1-60 characters. Characters
    like < & ' are fine: the XML and HTML writers escape them.
    """
    visible = "".join(c for c in raw if not unicodedata.category(c).startswith("C"))
    title = " ".join(visible.split())
    if not title:
        raise ValueError("The title can't be empty.")
    if len(title) > MAX_TITLE_CHARS:
        raise ValueError(f"The title can be at most {MAX_TITLE_CHARS} characters.")
    return title


def set_title(api_key: str, raw: str) -> str:
    title = clean_title(raw)
    _save_settings(db.owner_id(api_key), title=title)
    return title


# --- Feed tokens -------------------------------------------------------------


def _derive_token(api_key: str, generation: int) -> str:
    """The feed token for an API key: 43 URL-safe characters (256 bits).

    HMAC-SHA256 with the API key as the secret. Anyone without the API key
    can't compute or guess it, and the token can't be turned back into the key.
    """
    digest = hmac.new(
        api_key.encode(), f"briefcast-feed:{generation}".encode(), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def token_for(api_key: str) -> str:
    return _derive_token(api_key, _generation(db.owner_id(api_key)))


def _base() -> str:
    return settings.public_base_url.rstrip("/")


def feed_url(api_key: str) -> str:
    return f"{_base()}/feed/{token_for(api_key)}.xml"


def setup_url(api_key: str) -> str:
    """The phone-friendly page with the "Add to Apple Podcasts" button."""
    return f"{_base()}/feed/{token_for(api_key)}/setup"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def rotate(api_key: str) -> str:
    """Give this API key a new feed token. The old feed URL stops working."""
    owner = db.owner_id(api_key)
    _save_settings(owner, generation=_generation(owner) + 1)
    db.set_feed_token_hash(owner, token_hash(token_for(api_key)))
    return feed_url(api_key)


def owner_for_token(token: str) -> str | None:
    """Which owner a feed token belongs to, or None if it's unknown or rotated away.

    Sign-up keys are found by the token's hash: we don't have those keys, so
    their tokens can't be recomputed. The few keys in BRIEFCAST_API_KEYS are
    each checked without stopping early, using compare_digest, so timing
    doesn't hint at how close a guess was.
    """
    found = db.owner_for_feed_token_hash(token_hash(token))
    for api_key in settings.api_keys:
        if secrets.compare_digest(token.encode(), token_for(api_key).encode()):
            found = db.owner_id(api_key)
    return found


# --- Episodes ----------------------------------------------------------------


def episode_path(job_id: str) -> Path:
    return settings.output_dir / f"{job_id}{EPISODE_SUFFIX}"


def write_episode(
    job: dict, script: dict, duration: float, mp3_path: Path, links: list[dict] = ()
) -> None:
    """Save a finished job's episode info (with show notes) next to its mp3.

    links are the fetched web pages, as {"url", "title"} (see sources.source_link).
    """
    summary = summary_of(script)
    data = {
        "id": job["id"],
        "owner": job["owner"],
        "title": script["title"],
        "project": script.get("project"),  # set for Claude Code briefings, else None
        "summary": summary,
        # The recap's "what needs you" line, shown first (empty for others).
        "needs_you": script.get("needs_you", ""),
        # A key point that just repeats the summary adds nothing to the notes.
        "key_points": [p for p in key_points_of(script) if p != summary],
        "sources": list(links),
        "duration_seconds": duration,
        "created_at": job["created_at"],
        "size": mp3_path.stat().st_size,  # the enclosure length podcast apps check
    }
    episode_path(job["id"]).write_text(json.dumps(data, ensure_ascii=False, indent=2))


# Episode files never change once written, so each one is read only once per
# server process. On Cloud Run every read goes to the bucket, which is slow.
_episode_cache: dict[Path, dict] = {}


def _owner_episodes(owner: str) -> list[dict]:
    found = []
    for path in settings.output_dir.glob(f"*{EPISODE_SUFFIX}"):
        if path not in _episode_cache:
            try:
                _episode_cache[path] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue  # half-written or broken file: skip it, don't break the feed
        episode = _episode_cache[path]
        if episode.get("owner") == owner:
            found.append(episode)
    return found


def episodes(owner: str) -> list[dict]:
    """This owner's episodes, newest first, at most MAX_EPISODES."""
    return sorted(_owner_episodes(owner), key=lambda e: e["created_at"], reverse=True)[
        :MAX_EPISODES
    ]


def delete_owner_files(owner: str, job_ids: list[str]) -> int:
    """Delete this owner's audio, episode files and feed settings. Returns the file count.

    job_ids come from SQLite. The episode files are searched too, in case a
    database restore lost some jobs: the feed is built from those files alone.
    """
    ids = {*job_ids, *(e["id"] for e in _owner_episodes(owner))}
    paths = [_settings_path(owner)]
    for job_id in ids:
        paths += [mp3_path(job_id), episode_path(job_id)]
    deleted = 0
    for path in paths:
        _episode_cache.pop(path, None)
        if path.exists():
            path.unlink()
            deleted += 1
    return deleted


def episode_for(owner: str, job_id: str) -> dict | None:
    """One episode, only if it belongs to owner and its mp3 is still there."""
    if not JOB_ID.fullmatch(job_id):
        return None
    try:
        episode = json.loads(episode_path(job_id).read_text())
    except (OSError, ValueError):
        return None
    if episode.get("owner") != owner or not mp3_path(job_id).is_file():
        return None
    return episode


def mp3_path(job_id: str) -> Path:
    return settings.output_dir / f"{job_id}.mp3"


# --- Show notes --------------------------------------------------------------


def show_notes_html(episode: dict) -> str:
    """Show notes as simple HTML: what needs you, project, summary, key points, sources.

    Episodes saved before show notes existed only have a summary; they get
    just that. Every piece of text is HTML-escaped, and links are only ever
    the http(s) URLs we fetched.
    """
    parts = []
    if episode.get("needs_you"):
        # First, so it's what a phone shows before "more".
        parts.append(f"<p><strong>{html.escape(episode['needs_you'])}</strong></p>")
    if episode.get("project"):
        parts.append(f"<p><strong>Project:</strong> {html.escape(episode['project'])}</p>")
    parts.append(f"<p>{html.escape(episode['summary'])}</p>")
    points = episode.get("key_points") or []
    if points:
        items = "".join(f"<li>{html.escape(p)}</li>" for p in points)
        parts.append(f"<p><strong>Key points</strong></p><ul>{items}</ul>")
    links = [
        s
        for s in episode.get("sources") or []
        if s.get("url", "").startswith(("https://", "http://"))
    ]
    if links:
        anchors = ", ".join(
            f'<a href="{html.escape(s["url"], quote=True)}">{html.escape(s.get("title") or s["url"])}</a>'
            for s in links
        )
        parts.append(f"<p>Source{'s' if len(links) > 1 else ''}: {anchors}</p>")
    return "".join(parts)


# --- RSS ---------------------------------------------------------------------


def _duration(seconds: float) -> str:
    """itunes:duration as H:MM:SS, the format every app understands."""
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def _add(parent: ET.Element, tag: str, value: str | None = None, **attrs) -> ET.Element:
    """Add <tag attrs...>value</tag>. (Not called `text`: <itunes:category>
    needs an attribute named text, which would clash.)"""
    element = ET.SubElement(parent, tag, attrs)
    if value is not None:
        element.text = value
    return element


def build_rss(owner: str, token: str) -> bytes:
    """The RSS 2.0 feed (with Apple's iTunes tags) for one owner."""
    base = _base()
    title = feed_title(owner)
    description = (
        "Your private Briefcast feed: every briefing you make with your API key "
        "shows up here. Keep this feed's URL secret."
    )
    cover = f"{base}/static/cover.png"

    rss = ET.Element("rss", {"version": "2.0"})
    channel = _add(rss, "channel")
    _add(channel, "title", title)
    _add(channel, "link", base)
    _add(channel, "description", description)
    _add(channel, "language", "en")
    _add(channel, f"{{{ATOM}}}link", href=f"{base}/feed/{token}.xml", rel="self",
         type="application/rss+xml")  # fmt: skip
    image = _add(channel, "image")
    _add(image, "url", cover)
    _add(image, "title", title)
    _add(image, "link", base)
    _add(channel, f"{{{ITUNES}}}author", "Briefcast")
    if settings.contact_email:
        # Apple shows the owner to the feed's listener (only you, here).
        owner_tag = _add(channel, f"{{{ITUNES}}}owner")
        _add(owner_tag, f"{{{ITUNES}}}name", "Briefcast")
        _add(owner_tag, f"{{{ITUNES}}}email", settings.contact_email)
    _add(channel, f"{{{ITUNES}}}summary", description)
    _add(channel, f"{{{ITUNES}}}image", href=cover)
    _add(channel, f"{{{ITUNES}}}category", text="Technology")
    _add(channel, f"{{{ITUNES}}}explicit", "false")
    _add(channel, f"{{{ITUNES}}}type", "episodic")
    # Asks Apple (and directories that follow it) never to list this feed publicly.
    _add(channel, f"{{{ITUNES}}}block", "Yes")

    for episode in episodes(owner):
        item = _add(channel, "item")
        notes = show_notes_html(episode)
        _add(item, "title", episode["title"])
        # Podcast apps render HTML in both; ElementTree escapes it for the XML.
        _add(item, "description", notes)
        _add(item, f"{{{CONTENT}}}encoded", notes)
        _add(item, f"{{{ITUNES}}}summary", episode["summary"])
        published = datetime.fromisoformat(episode["created_at"])
        _add(item, "pubDate", format_datetime(published, usegmt=True))
        _add(item, "guid", episode["id"], isPermaLink="false")
        _add(item, "enclosure", url=f"{base}/feed/{token}/{episode['id']}.mp3",
             length=str(episode["size"]), type="audio/mpeg")  # fmt: skip
        _add(item, f"{{{ITUNES}}}duration", _duration(episode["duration_seconds"]))
        _add(item, f"{{{ITUNES}}}explicit", "false")

    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


# --- Setup page --------------------------------------------------------------

SETUP_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Add {title} to your podcast app</title>
<style>
  :root {{ color-scheme: light dark; --bg: #f6f5fb; --card: #fff; --text: #1d1b2e;
          --muted: #5d5a73; --accent: #5b3fd1; --accent-text: #fff; --border: #e2dff0; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg: #14132a; --card: #1f1d3a; --text: #f1effa; --muted: #b9b5d6;
            --accent: #9b85ff; --accent-text: #14132a; --border: #34315a; }} }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--text);
         font: 17px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
  main {{ max-width: 440px; margin: 0 auto; padding: 32px 16px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 18px;
          padding: 24px; text-align: center; }}
  img {{ width: 140px; height: 140px; border-radius: 22px; }}
  h1 {{ font-size: 1.4rem; margin: 16px 0 4px; }}
  p {{ color: var(--muted); margin: 0 0 20px; }}
  .button {{ display: block; width: 100%; padding: 14px; border-radius: 12px; border: 0;
            font: inherit; font-weight: 600; text-decoration: none; cursor: pointer; }}
  .primary {{ background: var(--accent); color: var(--accent-text); margin-bottom: 12px; }}
  .secondary {{ background: transparent; color: var(--accent); border: 1.5px solid var(--accent); }}
  ol {{ text-align: left; color: var(--muted); padding-left: 20px; margin: 24px 0 0; }}
  .note {{ font-size: 0.85rem; margin-top: 20px; }}
</style>
</head>
<body>
<main>
  <div class="card">
    <img src="{cover}" alt="">
    <h1>{title}</h1>
    <p>Your private Briefcast feed. New briefings appear here on their own.</p>
    <a class="button primary" href="{podcast_url}">Add to Apple Podcasts</a>
    <button class="button secondary" id="copy" type="button">Copy feed link</button>
    <ol>
      <li>On your iPhone, tap <strong>Add to Apple Podcasts</strong>, then <strong>Follow</strong>.</li>
      <li>Using Overcast or Pocket Casts? Tap <strong>Copy feed link</strong> and add the show
        "by URL" (Overcast: + then Add URL; Pocket Casts: paste it into Search).</li>
    </ol>
    <p class="note">This link is private. Anyone who has it can listen, so don't share it.</p>
  </div>
</main>
<script>
  const feed = {feed_json};
  const button = document.getElementById("copy");
  button.addEventListener("click", async () => {{
    try {{
      await navigator.clipboard.writeText(feed);
      button.textContent = "Copied!";
    }} catch (e) {{
      // Older browsers: show the link so it can be copied by hand.
      window.prompt("Copy this feed link:", feed);
    }}
  }});
</script>
</body>
</html>
"""


def setup_page(owner: str, token: str) -> str:
    """The setup page: one tap to follow the feed in Apple Podcasts."""
    feed = f"{_base()}/feed/{token}.xml"
    # podcast://host/path makes iOS open Apple Podcasts and offer to follow
    # the show. It only works for https feeds (Apple ignores http ones).
    podcast = "podcast://" + feed.split("://", 1)[1]
    return SETUP_PAGE.format(
        title=html.escape(feed_title(owner)),
        cover=html.escape(f"{_base()}/static/cover.png", quote=True),
        podcast_url=html.escape(podcast, quote=True),
        # json.dumps makes a safe JavaScript string; "</" can't end the script.
        feed_json=json.dumps(feed).replace("</", "<\\/"),
    )


# --- Rate limit --------------------------------------------------------------
# Podcast apps check a feed every so often and fetch audio in pieces (Range
# requests), so the limit is generous. It's per feed owner for known tokens,
# plus one shared bucket for unknown tokens, so guessing gets throttled
# without ever slowing down real feeds. It lives in memory, which is fine
# with one Cloud Run instance; a restart just resets the counts.

RATE_WINDOW_SECONDS = 60
_hits: dict[str, deque] = {}
_hits_lock = threading.Lock()


def allow_request(bucket: str) -> bool:
    """Record a feed request; False if this bucket is over its per-minute limit."""
    now = time.monotonic()
    with _hits_lock:
        hits = _hits.setdefault(bucket, deque())
        while hits and now - hits[0] > RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= settings.feed_rate_limit_per_minute:
            return False
        hits.append(now)
        return True
