"""FastAPI app: create briefing jobs, check on them, and download the mp3.

Endpoints:
    POST /v1/briefings          queue a new briefing (202, returns its id)
    GET  /v1/briefings/{id}     status, script, and audio_url when done
    GET  /files/{id}.mp3        the finished audio
    GET  /v1/feed               your private podcast feed URL, setup page and title
    PATCH /v1/feed              change the feed's title
    GET  /v1/feed/setup         the URL of the phone setup page
    POST /v1/feed/rotate        replace that URL (the old one stops working)
    GET  /feed/{token}.xml      the podcast feed itself (secret URL, no header)
    GET  /feed/{token}/{id}.mp3 an episode's audio (secret URL, no header)
    GET  /feed/{token}/setup    phone page with an "Add to Apple Podcasts" button
    GET  /static/cover.png      the podcast cover art
    GET  /                      the public landing page
    GET  /static/sample.mp3     the landing page's sample episode
    GET  /static/demo.mp4       the landing page's demo video (and demo-poster.jpg)
    GET  /privacy, /terms       the Privacy Policy and Terms of Service
    POST /waitlist              the landing page's "get updates" form
    POST /signup                the landing page's form that hands out an API key
    POST /v1/admin/keys/revoke  turn off a sign-up key (exempt keys only)
    POST /v1/admin/users/delete delete everything about a user (exempt keys only)
    GET  /v1/account            your plan and how many free episodes are left
    POST /v1/billing/checkout   a Stripe payment link for Briefcast Monthly
    POST /v1/billing/portal     Stripe's page to cancel or change your card
    POST /stripe/webhook        Stripe tells us about payments (signed, no key)
    GET  /billing/success       where Stripe sends people after paying
    GET  /health                no auth, for checking the server is up

With SELF_HOSTED=true, the routes marked hosted-only below (sign-up,
waitlist, billing, Stripe, and briefcast.dev's landing, sample and legal
pages) answer 404, and / is a short plain page instead (see hosted_only).

/v1 and /files need "Authorization: Bearer <key>", where <key> is one of
BRIEFCAST_API_KEYS in .env or a key from POST /signup. Podcast apps can't send that header, so the
/feed routes are protected by the secret token in their URL instead (see feed.py).
"""

import html
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import parse_qs

import stripe
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, HttpUrl, field_validator

from briefcast import __version__, billing, db, feed, jobs, signup
from briefcast.config import DEFAULT_CONTACT_EMAIL, settings
from briefcast.script import clean_project

# Show our own INFO messages (job started/done/failed) in the server output.
# We set up only the "briefcast" logger, never the root logger: turning on
# INFO or DEBUG for every library would make httpx and the Gemini SDK log
# request details, and the SDK's DEBUG output includes the API key.
_log = logging.getLogger("briefcast")
if not _log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    _log.addHandler(_handler)
    _log.setLevel(logging.INFO)


class _HideFeedTokens(logging.Filter):
    """Blank out feed tokens in uvicorn's access log ("GET /feed/<token>.xml").

    A feed URL works without any other secret, so it must never land in logs.
    """

    pattern = re.compile(r"/feed/[^/?\s]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                self.pattern.sub("/feed/[token]", a) if isinstance(a, str) else a
                for a in record.args
            )
        return True


# uvicorn sets up its loggers before it imports this file, so this sticks.
logging.getLogger("uvicorn.access").addFilter(_HideFeedTokens())


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup: set up the database, clean up after a restart,
    # and start the background worker.
    jobs.start()
    if settings.self_hosted:
        _check_self_hosted_setup()
    else:
        # "test", "live" or "off", from the key's prefix. Never the key itself.
        _log.info("Stripe mode: %s", billing.stripe_mode())
    yield


def _check_self_hosted_setup() -> None:
    """Warn about settings a self-hosted server needs. Names only, never values."""
    _log.info("Mode: self-hosted (sign-up, waitlist, billing and episode limits are off)")
    if not settings.gemini_api_key:
        _log.warning("GEMINI_API_KEY is empty: every briefing will fail until you set it.")
    if not settings.api_keys:
        _log.warning("BRIEFCAST_API_KEYS is empty: no one can call the API until you set it.")
    if settings.contact_email == DEFAULT_CONTACT_EMAIL:
        _log.warning(
            "CONTACT_EMAIL is still briefcast.dev's address. Set it to yours: it's sent "
            "to the websites you fetch and listed as your podcast feed's owner."
        )


app = FastAPI(title="Briefcast", version=__version__, lifespan=lifespan)


def hosted_only() -> None:
    """For routes only the hosted briefcast.dev service has: 404 when self-hosted.

    Add it as dependencies=[HostedOnly]. A self-hosted server has no
    sign-up, waitlist or billing, and briefcast.dev's legal pages and sample
    episodes describe someone else's service.
    """
    if settings.self_hosted:
        raise HTTPException(status_code=404, detail="Not Found")


HostedOnly = Depends(hosted_only)


# --- Auth --------------------------------------------------------------------

# auto_error=False lets us send our own 401 (FastAPI's default is a 403).
_bearer = HTTPBearer(auto_error=False)


def require_valid_key(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    """Check the bearer token and return it (only the feed endpoints need it)."""
    token = credentials.credentials if credentials else ""
    # compare_digest takes the same time whether the first or last character
    # differs, so an attacker can't guess a key one character at a time.
    # We check every key (no early exit) for the same reason.
    valid = False
    for key in settings.api_keys:
        valid |= secrets.compare_digest(token.encode(), key.encode())
    # Sign-up keys are looked up by their hash, which is safe to compare in SQL.
    if not token or not (valid or db.api_key_is_active(db.owner_id(token))):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid API key.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token


def require_api_key(api_key: Annotated[str, Depends(require_valid_key)]) -> str:
    """Check the bearer token and return the caller's owner id (a hash of it)."""
    return db.owner_id(api_key)


# Add `owner: Owner` to an endpoint to require a valid API key. Use
# `api_key: ApiKey` instead when the endpoint needs the key itself.
Owner = Annotated[str, Depends(require_api_key)]
ApiKey = Annotated[str, Depends(require_valid_key)]


# --- Rate limit --------------------------------------------------------------

RATE_WINDOW = timedelta(hours=1)


def check_rate_limit(owner: str) -> None:
    """Refuse with 429 if this caller already made rate_limit_per_hour briefings
    in the last hour.

    The jobs table already records who made each job and when, so counting
    rows is all we need: no extra storage, and it survives restarts. (Two
    requests at the exact same moment could both squeeze in; that's fine.)
    """
    limit = settings.rate_limit_per_hour
    if limit <= 0:
        return  # turned off
    now = datetime.now(UTC)
    since = (now - RATE_WINDOW).isoformat(timespec="seconds")
    times = db.job_times_since(owner, since)
    if len(times) >= limit:
        # The window frees up a slot when the oldest job in it turns an hour old.
        frees_up = datetime.fromisoformat(times[0]) + RATE_WINDOW
        retry_after = max(1, int((frees_up - now).total_seconds()) + 1)
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit: at most {limit} briefings per hour. Try again in "
            f"about {-(-retry_after // 60)} minute(s).",
            headers={"Retry-After": str(retry_after)},
        )


# --- Free episode limit ------------------------------------------------------


def check_episode_limit(owner: str) -> None:
    """Refuse with 402 Payment Required once a free caller has used their
    free episodes (see billing.py)."""
    if not billing.account_view(owner)["can_create"]:
        raise HTTPException(status_code=402, detail=billing.limit_message())


def check_free_caps(owner: str, minutes: int) -> None:
    """The extra limits on free keys: episode length, and a shared daily total."""
    if billing.account_view(owner)["plan"] != "free":
        return
    if minutes > settings.free_max_minutes:
        raise HTTPException(
            status_code=422,
            detail=f"Free early-access episodes can be up to {settings.free_max_minutes} "
            "minutes long.",
        )
    limit = settings.daily_episode_limit
    if limit <= 0:
        return  # turned off
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
    if db.jobs_since(since, settings.billing_exempt_owners) >= limit:
        raise HTTPException(
            status_code=429,
            detail="Briefcast has reached today's early-access limit. Please try again tomorrow.",
            headers={"Retry-After": "3600"},
        )


# --- Endpoints ---------------------------------------------------------------


class BriefingRequest(BaseModel):
    inputs: list[str] = Field(min_length=1, description="Plain text and/or http(s) URLs.")
    # Must match script.MODES (a test checks this).
    mode: Literal["two_host", "agent_recap"] = "two_host"
    # Capped so one request can't burn through the day's TTS quota.
    minutes: int = Field(default=5, ge=1, le=15)
    focus: str | None = None
    webhook_url: HttpUrl | None = None
    # The project the briefing is about (the MCP server sends it for Claude
    # Code briefings). Named in the first sentence, title and show notes.
    project: str | None = Field(default=None, max_length=200)
    # 2 = two hosts talking, 1 = a single narrator. Left out = DEFAULT_VOICES.
    voices: Literal[1, 2] | None = None

    @field_validator("project")
    @classmethod
    def _tidy_project(cls, value: str | None) -> str | None:
        return clean_project(value)  # blank becomes None, long ones are cut to 60


@app.get("/health")
def health() -> dict:
    """Lets you (or a load balancer) check the server is up."""
    return {"ok": True}


@app.post("/v1/briefings", status_code=202)
def create_briefing(
    body: BriefingRequest,
    response: Response,
    owner: Owner,
    # FastAPI reads this from the "Idempotency-Key" header.
    idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
) -> dict:
    """Queue a briefing. Send an Idempotency-Key header to make retries safe:
    the same key (from the same API key) returns the existing job instead of
    paying for a second run."""
    size = sum(len(i) for i in body.inputs) + len(body.focus or "")
    if size > settings.max_input_chars:
        raise HTTPException(
            status_code=413,
            detail=f"Inputs are {size:,} characters; the limit is {settings.max_input_chars:,}.",
        )

    # A repeat of an earlier request is answered before the rate limit, since
    # it costs nothing: we just return the job that already exists.
    if idempotency_key and (job := db.find_by_idempotency_key(owner, idempotency_key)):
        response.status_code = 200
        return jobs.job_view(job)
    check_episode_limit(owner)
    check_free_caps(owner, body.minutes)
    check_rate_limit(owner)

    request = body.model_dump(mode="json")  # mode="json" turns HttpUrl into a plain string
    # Store the voice count the job will really use, so GET shows it.
    request["voices"] = request["voices"] or settings.default_voices
    job, created = db.create_job(owner, request, idempotency_key)
    if not created:
        response.status_code = 200  # nothing new was created
        return jobs.job_view(job)
    jobs.enqueue(job["id"])
    return {"id": job["id"], "status": job["status"]}


@app.get("/v1/briefings/{job_id}")
def get_briefing(job_id: str, owner: Owner) -> dict:
    # Filtering by owner means you can only see your own jobs. Someone else's
    # job id gives the same 404 as a made-up one.
    job = db.get_job(job_id, owner=owner)
    if job is None:
        raise HTTPException(status_code=404, detail="Briefing not found.")
    return jobs.job_view(job)


@app.get("/files/{job_id}.mp3", response_class=FileResponse)
def get_audio(job_id: str, owner: Owner) -> FileResponse:
    job = db.get_job(job_id, owner=owner)
    if job is None or job["status"] != "done" or not Path(job["audio_path"]).is_file():
        raise HTTPException(status_code=404, detail="Audio not found (or not ready yet).")
    return FileResponse(job["audio_path"], media_type="audio/mpeg")


# --- Podcast feed (Stage 7) --------------------------------------------------


def _feed_info(api_key: str) -> dict:
    return {
        "feed_url": feed.feed_url(api_key),
        "setup_url": feed.setup_url(api_key),
        "title": feed.feed_title(db.owner_id(api_key)),
    }


@app.get("/v1/feed")
def get_feed_url(api_key: ApiKey) -> dict:
    """Your private feed URL (paste it into a podcast app; keep it secret),
    the phone setup page that adds it in one tap, and the feed's title."""
    return _feed_info(api_key)


class FeedUpdate(BaseModel):
    # A generous raw limit; feed.clean_title enforces the real 60-character one.
    title: str = Field(max_length=500, description="The feed's name in podcast apps.")


@app.patch("/v1/feed")
def update_feed(body: FeedUpdate, api_key: ApiKey) -> dict:
    """Rename your feed. Podcast apps pick up the new name on their next refresh."""
    try:
        feed.set_title(api_key, body.title)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return _feed_info(api_key)


@app.get("/v1/feed/setup")
def get_setup_url(api_key: ApiKey) -> dict:
    """The setup page's URL. Open it on your phone: it has no other secret."""
    return {"setup_url": feed.setup_url(api_key)}


@app.post("/v1/feed/rotate")
def rotate_feed(api_key: ApiKey) -> dict:
    """Replace your feed URL, e.g. if it leaked. The old URL starts giving 404."""
    return {"feed_url": feed.rotate(api_key)}


def _feed_owner(feed_token: str) -> str:
    """The owner of a feed token, after the rate limit. Unknown tokens get 404.

    404 (not 401) because there's nothing to log in to here: to anyone
    without the right URL, the feed simply doesn't exist.
    """
    owner = feed.owner_for_token(feed_token)
    if not feed.allow_request(owner or "unknown-token"):
        raise HTTPException(status_code=429, detail="Too many feed requests; slow down.",
                            headers={"Retry-After": str(feed.RATE_WINDOW_SECONDS)})  # fmt: skip
    if owner is None:
        raise HTTPException(status_code=404, detail="Not found.")
    return owner


# Podcast apps send HEAD requests to check a file before downloading it, so
# these routes answer HEAD as well as GET.
@app.api_route("/feed/{feed_token}.xml", methods=["GET", "HEAD"])
def get_feed(feed_token: str) -> Response:
    owner = _feed_owner(feed_token)
    return Response(feed.build_rss(owner, feed_token), media_type="application/rss+xml")


@app.api_route("/feed/{feed_token}/{job_id}.mp3", methods=["GET", "HEAD"])
def get_feed_audio(feed_token: str, job_id: str) -> FileResponse:
    owner = _feed_owner(feed_token)
    # Only the owner's own episodes: another user's job id gives the same 404.
    if feed.episode_for(owner, job_id) is None:
        raise HTTPException(status_code=404, detail="Not found.")
    # FileResponse handles Range requests (206 Partial Content), which podcast
    # apps use to stream and to resume downloads.
    return FileResponse(feed.mp3_path(job_id), media_type="audio/mpeg")


@app.api_route("/feed/{feed_token}/setup", methods=["GET", "HEAD"], response_class=HTMLResponse)
def get_setup_page(feed_token: str) -> HTMLResponse:
    owner = _feed_owner(feed_token)  # same 404 and rate limit as the feed
    return HTMLResponse(
        feed.setup_page(owner, feed_token),
        headers={
            # The page's URL holds the token: don't cache it, index it, or
            # leak it to other sites in a Referer header.
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; "
            "style-src 'unsafe-inline'; script-src 'unsafe-inline'",
        },
    )


@app.api_route("/static/cover.png", methods=["GET", "HEAD"], response_class=FileResponse)
def get_cover() -> FileResponse:
    # Public on purpose: podcast apps fetch the cover without any secret.
    # HEAD too: Apple checks the artwork with a HEAD request first.
    return FileResponse(feed.COVER_PATH, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})  # fmt: skip


# --- Landing page and waitlist -----------------------------------------------

STATIC_DIR = Path(__file__).parent / "static"
LANDING_PAGE = (STATIC_DIR / "index.html").read_text()
PRIVACY_PAGE = (STATIC_DIR / "privacy.html").read_text()
TERMS_PAGE = (STATIC_DIR / "terms.html").read_text()
# The sample episode was made by Briefcast from samples/agent_run.log, a
# made-up agent run. It's public on purpose and has nothing to do with any
# real feed, so the page never needs a feed URL or token.
SAMPLE_MP3 = STATIC_DIR / "sample.mp3"
# The demo video is a real episode with a waveform, public on purpose. Its
# poster is a frame taken from the video with ffmpeg.
DEMO_VIDEO = STATIC_DIR / "demo.mp4"
DEMO_POSTER = STATIC_DIR / "demo-poster.jpg"

# Everything the page uses is inline or from this server; nothing else may load.
LANDING_CSP = (
    "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
    "frame-ancestors 'none'"
)


# What / shows on a self-hosted server: no sign-up form, no briefcast.dev
# links, no feed links (those are secret).
SELF_HOSTED_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Briefcast (self-hosted)</title>
<style>:root { color-scheme: light dark; }
body { font: 17px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       max-width: 520px; margin: 0 auto; padding: 48px 16px; }</style></head>
<body><h1>Briefcast</h1>
<p>This is a self-hosted Briefcast server. It turns text, web pages and agent
logs into short audio briefings, using its owner's own Gemini API key.</p>
<p>API documentation: <a href="/docs">/docs</a></p></body></html>
"""


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def landing_page() -> HTMLResponse:
    if settings.self_hosted:
        return _public_page(SELF_HOSTED_PAGE)
    return _public_page(LANDING_PAGE)


def _public_page(page: str) -> HTMLResponse:
    return HTMLResponse(
        page,
        headers={"Cache-Control": "public, max-age=300", "Content-Security-Policy": LANDING_CSP},
    )


@app.api_route(
    "/privacy", methods=["GET", "HEAD"], response_class=HTMLResponse, dependencies=[HostedOnly]
)
def privacy_page() -> HTMLResponse:
    return _public_page(PRIVACY_PAGE)


@app.api_route(
    "/terms", methods=["GET", "HEAD"], response_class=HTMLResponse, dependencies=[HostedOnly]
)
def terms_page() -> HTMLResponse:
    return _public_page(TERMS_PAGE)


@app.api_route(
    "/static/sample.mp3",
    methods=["GET", "HEAD"],
    response_class=FileResponse,
    dependencies=[HostedOnly],
)
def get_sample() -> FileResponse:
    # FileResponse handles Range requests, which the browser's audio player
    # uses to start playing before the whole file has arrived.
    return FileResponse(SAMPLE_MP3, media_type="audio/mpeg",
                        headers={"Cache-Control": "public, max-age=86400"})  # fmt: skip


@app.api_route(
    "/static/demo.mp4",
    methods=["GET", "HEAD"],
    response_class=FileResponse,
    dependencies=[HostedOnly],
)
def get_demo_video() -> FileResponse:
    # Range requests again: phones refuse to play video without them.
    return FileResponse(DEMO_VIDEO, media_type="video/mp4",
                        headers={"Cache-Control": "public, max-age=86400"})  # fmt: skip


@app.api_route(
    "/static/demo-poster.jpg",
    methods=["GET", "HEAD"],
    response_class=FileResponse,
    dependencies=[HostedOnly],
)
def get_demo_poster() -> FileResponse:
    return FileResponse(DEMO_POSTER, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})  # fmt: skip


# Good enough to catch typos; the only real test of an address is mailing it.
EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MAX_FORM_BYTES = 2_000

THANKS_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Briefcast waitlist</title>
<style>:root {{ color-scheme: light dark; }}
body {{ font: 17px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       max-width: 440px; margin: 0 auto; padding: 48px 16px; }}</style></head>
<body><h1>{heading}</h1><p>{message}</p><p><a href="/">Back to Briefcast</a></p></body></html>
"""


def _waitlist_reply(request: Request, status: int, message: str) -> Response:
    """JSON for the page's own script, a small HTML page for a plain form post."""
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": status == 200, "message": message}, status_code=status)
    heading = "You're on the list" if status == 200 else "That didn't work"
    return HTMLResponse(THANKS_PAGE.format(heading=heading, message=message), status_code=status)


@app.post("/waitlist", dependencies=[HostedOnly])
async def join_waitlist(request: Request) -> Response:
    """Save an email from the landing page's form (sent as a normal form post).

    We read the form ourselves with parse_qs instead of FastAPI's Form(),
    which would need an extra package (python-multipart) for one field.
    """
    body = await request.body()
    if len(body) > MAX_FORM_BYTES:
        return _waitlist_reply(request, 413, "That form was too large.")
    form = parse_qs(body.decode("utf-8", errors="replace"))
    email = form.get("email", [""])[0].strip().lower()

    # "website" is a hidden field people never see or fill in, but form-filling
    # bots usually do. Pretend it worked so they don't learn to skip it.
    if form.get("website", [""])[0]:
        return _waitlist_reply(request, 200, "Thanks! We'll email you with updates.")
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        return _waitlist_reply(request, 422, "Please enter a valid email address.")

    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    if db.waitlist_count_since(since) >= settings.waitlist_limit_per_hour:
        return _waitlist_reply(request, 429, "Lots of signups right now. Please try again later.")

    # Same answer whether or not the email was already there, so the form
    # can't be used to check who signed up. The email itself is never logged.
    if db.add_to_waitlist(email):
        _log.info("New waitlist signup.")
    return _waitlist_reply(request, 200, "Thanks! We'll email you with updates.")


# --- Self-serve sign-up ------------------------------------------------------

SIGNUP_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Your Briefcast API key</title>
<style>:root {{ color-scheme: light dark; }}
body {{ font: 17px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       max-width: 560px; margin: 0 auto; padding: 48px 16px; }}
code {{ overflow-wrap: anywhere; }}</style></head>
<body><h1>Your API key</h1>
<p><strong>Copy it now. We only store a hash, so we can't show it again.</strong></p>
<p><code>{key}</code></p>
<h2>Add Briefcast to Claude Code</h2><p>Run this in your terminal:</p>
<p><code>{command}</code></p>
<h2>Follow your feed</h2><p>Open <a href="{setup_url}">your private setup page</a>
on your iPhone. Your feed fills up once you've made your first episode.</p>
</body></html>
"""


def _signup_refused(request: Request, status: int, message: str) -> Response:
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": False, "message": message}, status_code=status)
    page = THANKS_PAGE.format(heading="That didn't work", message=html.escape(message))
    return HTMLResponse(page, status_code=status)


@app.post("/signup", dependencies=[HostedOnly])
async def sign_up(request: Request) -> Response:
    """Hand out a new API key for an email address (a normal form post)."""
    body = await request.body()
    if len(body) > MAX_FORM_BYTES:
        return _signup_refused(request, 413, "That form was too large.")
    form = parse_qs(body.decode("utf-8", errors="replace"))
    email = form.get("email", [""])[0].strip().lower()

    # Same trick as the waitlist: bots that fill the hidden field get its
    # normal-looking answer, and no key.
    if form.get("website", [""])[0]:
        return _waitlist_reply(request, 200, "Thanks! We'll email you with updates.")
    if not settings.signups_open:
        return _signup_refused(request, 503, "Sign-ups are paused. Please try again later.")
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        return _signup_refused(request, 422, "Please enter a valid email address.")

    # Every real attempt counts, so repeats can't be used to probe many addresses.
    if not signup.allow_ip(signup.client_ip(request)):
        return _signup_refused(request, 429, "Too many sign-ups from here. Try again tomorrow.")
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    if db.signups_since(since) >= settings.signup_limit_per_hour:
        return _signup_refused(request, 429, "Lots of sign-ups right now. Please try again soon.")

    api_key = signup.create_key(email)
    if api_key is None:
        return _signup_refused(
            request,
            409,
            f"This email already has a key. Lost it? Write to {settings.contact_email}.",
        )
    _log.info("New sign-up.")  # never the email or the key
    setup_url = feed.setup_url(api_key)
    command = signup.setup_command(api_key)
    # The reply holds the key, so it must never be cached, indexed or leaked.
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
               "X-Robots-Tag": "noindex, nofollow"}  # fmt: skip
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse(
            {"ok": True, "api_key": api_key, "setup_command": command, "setup_url": setup_url},
            headers=headers,
        )
    page = SIGNUP_PAGE.format(
        key=html.escape(api_key),
        command=html.escape(command),
        setup_url=html.escape(setup_url, quote=True),
    )
    return HTMLResponse(page, headers=headers)


# --- Billing (Stripe) --------------------------------------------------------


@app.get("/v1/account")
def get_account(owner: Owner) -> dict:
    """Your plan ("free", "monthly" or "unlimited") and episodes used and left."""
    return billing.account_view(owner)


def _stripe_call(fn, owner: str) -> str | None:
    """Run a billing call that talks to Stripe, turning failures into clear errors."""
    try:
        return fn(owner)
    except billing.BillingNotConfigured as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    except stripe.StripeError as e:
        # Only the error's type is logged: messages can echo request details.
        _log.warning("Stripe call failed: %s", type(e).__name__)
        raise HTTPException(
            status_code=502, detail="Stripe didn't answer properly. Please try again."
        ) from None


class RevokeRequest(BaseModel):
    email: str = Field(max_length=254)


@app.post("/v1/admin/keys/revoke")
def revoke_key(body: RevokeRequest, owner: Owner) -> dict:
    """Turn off a sign-up key (abuse, or a lost key: the email can then sign up
    again). Only exempt keys may call this; anyone else sees a plain 404."""
    if not billing.is_exempt(owner):
        raise HTTPException(status_code=404, detail="Not Found")
    revoked = db.revoke_api_key(signup.email_key(body.email))
    if revoked:
        _log.info("Revoked a sign-up key.")
    return {"revoked": revoked}


class DeleteUserRequest(BaseModel):
    email: str | None = Field(default=None, max_length=254)
    # The sha256 of their API key, for someone who has no email on file.
    key_hash: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")


@app.post("/v1/admin/users/delete")
def delete_user(body: DeleteUserRequest, owner: Owner) -> dict:
    """Delete a user's key, email, jobs, episodes, audio and feed (for privacy
    requests). Send email or key_hash, not both. This can't be undone. Only
    exempt keys may call this; anyone else sees a plain 404."""
    if not billing.is_exempt(owner):
        raise HTTPException(status_code=404, detail="Not Found")
    if bool(body.email) == bool(body.key_hash):
        raise HTTPException(status_code=422, detail="Send either email or key_hash.")
    email = body.email.strip().lower() if body.email else None
    target = body.key_hash.lower() if body.key_hash else None
    try:
        result = signup.delete_user(email=email, owner=target)
    except (signup.UserBusy, signup.ProtectedUser) as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    _log.info("Deleted a user: %s", result)  # counts only, never who
    return result


@app.post("/v1/billing/checkout", dependencies=[HostedOnly])
def create_checkout(owner: Owner) -> dict:
    """A Stripe page where you subscribe to Briefcast Monthly. Open it in a browser."""
    return {"checkout_url": _stripe_call(billing.checkout_url, owner)}


@app.post("/v1/billing/portal", dependencies=[HostedOnly])
def create_portal(owner: Owner) -> dict:
    """Stripe's page to cancel your subscription or change your card."""
    url = _stripe_call(billing.portal_url, owner)
    if url is None:
        raise HTTPException(status_code=404, detail="You haven't subscribed yet.")
    return {"portal_url": url}


@app.post("/stripe/webhook", dependencies=[HostedOnly])
async def stripe_webhook(request: Request) -> dict:
    """Stripe calls this when a subscription starts, changes, or a payment fails.

    No API key here: the Stripe-Signature header proves the request came from
    Stripe. The signature covers the exact bytes, so we read the raw body.
    """
    payload = await request.body()
    try:
        event = billing.parse_webhook(payload, request.headers.get("stripe-signature"))
    except billing.BillingNotConfigured as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid signature.") from None
    try:
        billing.handle_event(event)
    except stripe.StripeError as e:
        # A 500 makes Stripe retry later, e.g. if it couldn't be reached just now.
        _log.warning("Stripe webhook %s failed: %s", event["type"], type(e).__name__)
        raise HTTPException(status_code=500, detail="Try again later.") from None
    return {"received": True}


@app.get("/billing/success", response_class=HTMLResponse, dependencies=[HostedOnly])
def billing_success() -> HTMLResponse:
    return HTMLResponse(
        THANKS_PAGE.format(
            heading="You're subscribed",
            message="Thanks for subscribing to Briefcast Monthly. You can make new episodes "
            "right away; it may take a few seconds to show up.",
        )
    )


@app.get("/billing/cancelled", response_class=HTMLResponse, dependencies=[HostedOnly])
def billing_cancelled() -> HTMLResponse:
    return HTMLResponse(
        THANKS_PAGE.format(
            heading="No charge made",
            message="You left the payment page, so nothing was charged. Ask your agent "
            "for a new link whenever you're ready.",
        )
    )
