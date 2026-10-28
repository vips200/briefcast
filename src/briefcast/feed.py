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
    <job id>.episode.json     the episode's title, summary, duration, size...
    feeds/<owner>.json        the rotation counter, once a key has rotated

The feed is built from the .episode.json files, never from SQLite, so it
survives restarts. Episodes record their owner (the sha256 of the API key
that's also used in SQLite), not the feed token, so rotating keeps them.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime
from email.utils import format_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from briefcast import db
from briefcast.config import settings

MAX_EPISODES = 100
EPISODE_SUFFIX = ".episode.json"
# Job ids are uuid4().hex. Checking the shape also stops path tricks like "../".
JOB_ID = re.compile(r"[0-9a-f]{32}")

COVER_PATH = Path(__file__).parent / "static" / "cover.png"

ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM = "http://www.w3.org/2005/Atom"
# So the XML says <itunes:author> instead of <ns0:author>.
ET.register_namespace("itunes", ITUNES)
ET.register_namespace("atom", ATOM)


# --- Feed tokens -------------------------------------------------------------


def _generation_path(owner: str) -> Path:
    return settings.output_dir / "feeds" / f"{owner}.json"


def _generation(owner: str) -> int:
    """How many times this owner has rotated their feed token (0 = never)."""
    try:
        return json.loads(_generation_path(owner).read_text())["generation"]
    except FileNotFoundError:
        return 0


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


def feed_url(api_key: str) -> str:
    return f"{settings.public_base_url.rstrip('/')}/feed/{token_for(api_key)}.xml"


def rotate(api_key: str) -> str:
    """Give this API key a new feed token. The old feed URL stops working."""
    owner = db.owner_id(api_key)
    path = _generation_path(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"generation": _generation(owner) + 1}))
    return feed_url(api_key)


def owner_for_token(token: str) -> str | None:
    """Which owner a feed token belongs to, or None if it's unknown or rotated away.

    Checks every configured API key without stopping early, using
    compare_digest, so timing doesn't hint at how close a guess was.
    """
    found = None
    for api_key in settings.api_keys:
        if secrets.compare_digest(token.encode(), token_for(api_key).encode()):
            found = db.owner_id(api_key)
    return found


# --- Episodes ----------------------------------------------------------------


def episode_path(job_id: str) -> Path:
    return settings.output_dir / f"{job_id}{EPISODE_SUFFIX}"


def write_episode(job: dict, title: str, summary: str, duration: float, mp3_path: Path) -> None:
    """Save a finished job's episode info next to its mp3."""
    data = {
        "id": job["id"],
        "owner": job["owner"],
        "title": title,
        "summary": summary,
        "duration_seconds": duration,
        "created_at": job["created_at"],
        "size": mp3_path.stat().st_size,  # the enclosure length podcast apps check
    }
    episode_path(job["id"]).write_text(json.dumps(data, ensure_ascii=False, indent=2))


# Episode files never change once written, so each one is read only once per
# server process. On Cloud Run every read goes to the bucket, which is slow.
_episode_cache: dict[Path, dict] = {}


def episodes(owner: str) -> list[dict]:
    """This owner's episodes, newest first, at most MAX_EPISODES."""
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
    found.sort(key=lambda e: e["created_at"], reverse=True)
    return found[:MAX_EPISODES]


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
    base = settings.public_base_url.rstrip("/")
    title = f"Briefcast for {owner[:8]}"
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
    _add(channel, f"{{{ITUNES}}}summary", description)
    _add(channel, f"{{{ITUNES}}}image", href=cover)
    _add(channel, f"{{{ITUNES}}}category", text="Technology")
    _add(channel, f"{{{ITUNES}}}explicit", "false")
    _add(channel, f"{{{ITUNES}}}type", "episodic")
    # Asks Apple (and directories that follow it) never to list this feed publicly.
    _add(channel, f"{{{ITUNES}}}block", "Yes")

    for episode in episodes(owner):
        item = _add(channel, "item")
        _add(item, "title", episode["title"])
        _add(item, "description", episode["summary"])
        _add(item, f"{{{ITUNES}}}summary", episode["summary"])
        published = datetime.fromisoformat(episode["created_at"])
        _add(item, "pubDate", format_datetime(published, usegmt=True))
        _add(item, "guid", episode["id"], isPermaLink="false")
        _add(item, "enclosure", url=f"{base}/feed/{token}/{episode['id']}.mp3",
             length=str(episode["size"]), type="audio/mpeg")  # fmt: skip
        _add(item, f"{{{ITUNES}}}duration", _duration(episode["duration_seconds"]))
        _add(item, f"{{{ITUNES}}}explicit", "false")

    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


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
