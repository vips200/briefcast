"""Run briefing jobs in the background, one at a time.

The API only adds a job to the database and to an in-memory queue, then
answers straight away. A single worker thread takes jobs off the queue and
runs them in order. One worker means only one generation talks to Gemini at a
time, which keeps us under the (small) free-tier rate limits.

The queue lives in memory, but every job is also in SQLite, so on startup we
rebuild the queue from the database (see start()).
"""

import logging
import queue
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx

from briefcast import db, feed, safe_http
from briefcast.audio import render_audio
from briefcast.config import settings
from briefcast.gemini import run_with_time_limit, track_usage, usage_summary
from briefcast.script import write_script
from briefcast.sources import load_sources, source_link

log = logging.getLogger("briefcast.jobs")

WEBHOOK_TIMEOUT = 10  # seconds per attempt
WEBHOOK_ATTEMPTS = 2  # the first try plus one retry
CLEANUP_SECONDS = 6 * 3600  # how often to look for inputs past their retention

_queue: queue.Queue[str] = queue.Queue()
_worker: threading.Thread | None = None
_cleaner: threading.Thread | None = None


def job_view(job: dict) -> dict:
    """The public JSON for a job: what GET returns and what webhooks receive.

    Leaves out internal fields (owner, audio_path) and the inputs, which can
    be long pasted text.
    """
    request = job["request"]
    done = job["status"] == "done"
    base_url = settings.public_base_url.rstrip("/")  # "https://x/" and "https://x" both work
    return {
        "id": job["id"],
        "status": job["status"],
        "mode": request["mode"],
        "minutes": request["minutes"],
        "focus": request.get("focus"),
        "project": request.get("project"),
        "voices": request.get("voices", 2),  # jobs queued before this existed had two
        "title": job["script"]["title"] if job["script"] else None,
        "script": job["script"],
        "duration_seconds": job["duration_seconds"],
        "audio_url": f"{base_url}/files/{job['id']}.mp3" if done else None,
        "error": job["error"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
    }


def generate(request: dict, mp3_path: str) -> dict:
    """The actual work: sources -> script -> mp3. Same steps as `briefcast audio`.

    Also returns the Gemini token usage of the run (see gemini.track_usage).
    """
    sources = load_sources(
        request["inputs"], allow_files=False, max_total_chars=settings.max_input_chars
    )
    with track_usage() as usage:
        script = write_script(
            sources,
            minutes=request["minutes"],
            mode=request["mode"],
            focus=request.get("focus"),
            project=request.get("project"),  # absent in jobs queued before projects existed
            voices=request.get("voices", 2),
        )
        audio = render_audio(script, mp3_path)
    links = [link for s in sources if (link := source_link(s))]
    return {
        "script": script,
        "duration_seconds": audio["duration_seconds"],
        "links": links,
        "usage": usage,
    }


def run_job(job_id: str) -> None:
    """Run one job to the end, recording the result (or the error) in the database."""
    job = db.get_job(job_id)
    if job is None or job["status"] != "queued":
        return  # already handled (e.g. queued twice), nothing to do
    db.update_job(job_id, status="running")
    started = time.monotonic()
    log.info("Job %s running", job_id)

    mp3_path = settings.output_dir / f"{job_id}.mp3"
    try:
        # Same 5-minute cap as the CLI. Note: if the cap is hit, the stuck
        # call is abandoned in its thread (it can't be killed), and the next
        # job starts while it may still be finishing in the background.
        result = run_with_time_limit(
            settings.run_time_limit_seconds, generate, job["request"], str(mp3_path)
        )
    except BaseException as e:  # noqa: BLE001 - a job must never kill the worker
        message = str(e) or type(e).__name__
        db.update_job(job_id, status="failed", error=message)
        log.warning("Job %s failed after %.0fs: %s", job_id, time.monotonic() - started, message)
    else:
        db.update_job(
            job_id,
            status="done",
            script=result["script"],
            duration_seconds=result["duration_seconds"],
            audio_path=str(mp3_path),
        )
        log.info("Job %s done in %.0fs", job_id, time.monotonic() - started)
        # The episode's total, e.g. for working out what episodes cost. (A
        # failed job's calls still show up in the per-call lines.)
        log.info("Job %s Gemini usage: %s", job_id, usage_summary(result["usage"]))
        try:
            # The podcast feed is built from this file, not from SQLite, so
            # the episode survives a restart (see feed.py).
            feed.write_episode(
                job, result["script"], result["duration_seconds"], mp3_path, result["links"]
            )
        except OSError as e:
            # The briefing itself worked; it just won't appear in the feed.
            log.warning("Job %s: couldn't save its feed episode: %s", job_id, type(e).__name__)

    notify_webhook(job_id)


# --- Webhooks ----------------------------------------------------------------


def _post(url: str, payload: dict) -> httpx.Response:
    """Send one webhook request. Kept separate so tests can replace it.

    Goes through safe_http so a webhook can't be aimed at a private address.
    Redirects aren't followed (a 3xx counts as a failure).
    """
    return safe_http.request("POST", url, json=payload, timeout=WEBHOOK_TIMEOUT)


def send_webhook(url: str, payload: dict) -> bool:
    """POST payload to url, retrying once. Never raises; returns True on success."""
    for attempt in range(1, WEBHOOK_ATTEMPTS + 1):
        try:
            _post(url, payload).raise_for_status()
            return True
        except Exception as e:  # noqa: BLE001 - a broken webhook must not crash anything
            # Log only the error type: the URL may hold a secret token.
            log.warning(
                "Webhook for job %s failed (attempt %d/%d): %s",
                payload.get("id"),
                attempt,
                WEBHOOK_ATTEMPTS,
                type(e).__name__,
            )
            if attempt < WEBHOOK_ATTEMPTS:
                time.sleep(1)
    return False


def notify_webhook(job_id: str) -> None:
    """If the job asked for a webhook, send it in its own thread.

    A separate thread means a slow webhook (up to ~20s) doesn't hold up the
    next job in the queue.
    """
    job = db.get_job(job_id)
    url = job and job["request"].get("webhook_url")
    if url:
        threading.Thread(target=send_webhook, args=(url, job_view(job)), daemon=True).start()


# --- The worker --------------------------------------------------------------


def enqueue(job_id: str) -> None:
    _queue.put(job_id)


def _work_forever() -> None:
    while True:
        job_id = _queue.get()
        try:
            run_job(job_id)
        except Exception:
            log.exception("Worker error on job %s", job_id)


def delete_old_inputs() -> int:
    """Delete the text of finished jobs older than input_retention_days."""
    days = settings.input_retention_days
    if days <= 0:
        return 0  # turned off
    before = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    deleted = db.delete_old_inputs(before)
    if deleted:
        log.info("Deleted the stored inputs of %d old job(s)", deleted)
    return deleted


def _clean_forever() -> None:
    while True:
        time.sleep(CLEANUP_SECONDS)
        try:
            delete_old_inputs()
        except Exception:
            log.exception("Couldn't delete old inputs")


def start() -> None:
    """Called once when the server starts.

    1. Create the database if needed.
    2. Any job still "running" was cut off by a restart: mark it failed.
       (We don't rerun it automatically, since it may already have used
       Gemini credits.)
    3. Put jobs that never started back on the queue.
    4. Delete inputs past their retention, now and every few hours after.
       Doing it at startup matters: Cloud Run may stop an idle server, so a
       long sleep alone might never finish.
    5. Start the worker threads (daemons, so they never block shutdown).
    """
    global _worker, _cleaner
    db.init()
    for job_id in db.fail_interrupted_jobs():
        log.warning("Job %s was interrupted by a restart; marked failed", job_id)
        notify_webhook(job_id)
    for job_id in db.queued_job_ids():
        enqueue(job_id)
    delete_old_inputs()
    if _cleaner is None or not _cleaner.is_alive():
        _cleaner = threading.Thread(target=_clean_forever, name="briefcast-cleaner", daemon=True)
        _cleaner.start()
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_work_forever, name="briefcast-worker", daemon=True)
        _worker.start()
