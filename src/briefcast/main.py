"""FastAPI app: create briefing jobs, check on them, and download the mp3.

Endpoints:
    POST /v1/briefings          queue a new briefing (202, returns its id)
    GET  /v1/briefings/{id}     status, script, and audio_url when done
    GET  /files/{id}.mp3        the finished audio
    GET  /health                no auth, for checking the server is up

Everything except /health needs "Authorization: Bearer <key>", where <key>
is one of BRIEFCAST_API_KEYS in .env.
"""

import logging
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, HttpUrl

from briefcast import __version__, db, jobs
from briefcast.config import settings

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup: set up the database, clean up after a restart,
    # and start the background worker.
    jobs.start()
    yield


app = FastAPI(title="Briefcast", version=__version__, lifespan=lifespan)


# --- Auth --------------------------------------------------------------------

# auto_error=False lets us send our own 401 (FastAPI's default is a 403).
_bearer = HTTPBearer(auto_error=False)


def require_api_key(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    """Check the bearer token and return the caller's owner id (a hash of it)."""
    token = credentials.credentials if credentials else ""
    # compare_digest takes the same time whether the first or last character
    # differs, so an attacker can't guess a key one character at a time.
    # We check every key (no early exit) for the same reason.
    valid = False
    for key in settings.api_keys:
        valid |= secrets.compare_digest(token.encode(), key.encode())
    if not token or not valid:
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid API key.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return db.owner_id(token)


# Add `owner: Owner` to an endpoint to require a valid API key.
Owner = Annotated[str, Depends(require_api_key)]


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


# --- Endpoints ---------------------------------------------------------------


class BriefingRequest(BaseModel):
    inputs: list[str] = Field(min_length=1, description="Plain text and/or http(s) URLs.")
    # Must match script.MODES (a test checks this).
    mode: Literal["two_host", "agent_recap"] = "two_host"
    # Capped so one request can't burn through the day's TTS quota.
    minutes: int = Field(default=5, ge=1, le=15)
    focus: str | None = None
    webhook_url: HttpUrl | None = None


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
    check_rate_limit(owner)

    request = body.model_dump(mode="json")  # mode="json" turns HttpUrl into a plain string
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
