"""Shared helpers for calling Gemini: client setup, retries, model fallback,
and an overall time limit.

Both stages (script writing and TTS) use these so they handle busy or slow
servers the same way.

How long can one run take? Three layers keep it bounded:
1. Each request has a REQUEST_TIMEOUT.
2. Our own retries (with_retries) are short and few. The SDK's hidden retries
   are switched off for error responses (see get_client), and we never wait
   longer than MAX_RETRY_WAIT, whatever Google's "retry after" says.
3. run_with_time_limit caps the whole run, as a backstop for anything we
   didn't think of.
"""

import sys
import threading
import time

from google import genai
from google.genai import types

from briefcast.config import settings

# HTTP codes that usually mean "busy, try again soon": rate limited (429) or
# server overloaded (500/503). Anything else (bad key, bad request) fails fast.
RETRYABLE_STATUS = {429, 500, 503}

# Seconds per request. Without a timeout a stuck request can hang forever.
# Real calls have taken under a minute (script ~30-60s, a 450-word TTS chunk
# ~60s), so two minutes is generous without letting one call eat the whole
# run's time limit.
REQUEST_TIMEOUT = 120

# The longest we'll wait before retrying, in seconds. If Google asks for a
# longer wait, it's not a brief spike: usually a daily quota is used up (the
# free tier allows only ~20 requests per day per model), so we stop retrying
# and let with_fallback try another model.
MAX_RETRY_WAIT = 30


class QuotaExceeded(Exception):
    """Google asked us to wait too long before retrying (usually a daily quota)."""


def get_client() -> genai.Client:
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it to your .env file.")
    # The SDK quietly retries failed requests by itself, and when Google replies
    # "retry after N seconds" it sleeps that long with no upper limit. When the
    # free-tier daily quota ran out, Google said "retry after 30883" and the SDK
    # slept for 8.5 hours inside one call, which is what made a run hang.
    # http_status_codes=[599] (a code no server sends) stops the SDK retrying
    # any error response, so they all come straight to with_retries. It still
    # retries once (the minimum it allows) if the connection drops.
    retry_options = types.HttpRetryOptions(attempts=1, max_delay=8, http_status_codes=[599])
    return genai.Client(
        api_key=settings.gemini_api_key,
        http_options=types.HttpOptions(retry_options=retry_options),
    )


def _status(e: Exception) -> int | None:
    # The SDK's error classes aren't all public, so we check the status code
    # attribute instead of the exception type.
    return getattr(e, "status_code", None)


def _is_timeout(e: Exception) -> bool:
    # Same reason: the SDK's timeout error class is private, but its name says it.
    return "Timeout" in type(e).__name__


def _retry_after(e: Exception) -> float | None:
    """Seconds Google asked us to wait (the Retry-After header), if it said."""
    response = getattr(e, "response", None)
    headers = getattr(response, "headers", None) or {}
    try:
        return float(headers.get("retry-after"))
    except (TypeError, ValueError):
        return None


def _describe_wait(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    return f"{hours}h{rest // 60:02d}m" if hours else f"{rest // 60}m{rest % 60:02d}s"


def with_retries(call, attempts: int = 4):
    """Run call(), retrying with exponential backoff (2s, 4s, 8s) on busy errors.

    If Google says how long to wait, we wait that long instead, but only up to
    MAX_RETRY_WAIT. A longer wait raises QuotaExceeded straight away.

    Timeouts are not retried here: if a request already waited REQUEST_TIMEOUT
    seconds, waiting that long again rarely helps. with_fallback handles them.
    """
    for attempt in range(attempts):
        try:
            return call()
        except Exception as e:
            status = _status(e)
            if status not in RETRYABLE_STATUS:
                raise
            retry_after = _retry_after(e)
            if retry_after is not None and retry_after > MAX_RETRY_WAIT:
                raise QuotaExceeded(
                    f"Gemini says to retry in {_describe_wait(retry_after)} (HTTP {status}); "
                    "the free-tier daily quota for this model is probably used up."
                ) from e
            if attempt == attempts - 1:
                raise
            wait = max(2 ** (attempt + 1), retry_after or 0)
            print(f"Gemini busy (HTTP {status}), retrying in {wait:.0f}s...", file=sys.stderr)
            time.sleep(wait)


def with_fallback(models: list[str], call):
    """Try call(model) for each model in order, moving on if one is unavailable.

    "Unavailable" means it still failed with a busy error after retries, it
    timed out, or its quota is used up (each model has its own quota). Other
    errors (like a bad request) are raised straight away, since a different
    model wouldn't fix them.
    """
    # dict.fromkeys drops duplicates (e.g. if a fallback is set to the same model).
    models = list(dict.fromkeys(models))
    for i, model in enumerate(models):
        try:
            # `m=model` pins this loop's model into the lambda (a classic Python gotcha).
            return with_retries(lambda m=model: call(m))
        except Exception as e:
            unavailable = (
                isinstance(e, QuotaExceeded) or _status(e) in RETRYABLE_STATUS or _is_timeout(e)
            )
            if not unavailable or i == len(models) - 1:
                raise
            reason = e if isinstance(e, QuotaExceeded) else "overloaded."
            print(f"{model}: {reason} Falling back to {models[i + 1]}...", file=sys.stderr)


# --- Overall time limit ------------------------------------------------------


class TimeLimitExceeded(Exception):
    """Raised when a whole run takes longer than its time limit."""


def run_with_time_limit(seconds: float, fn, *args, **kwargs):
    """Run fn(*args, **kwargs), giving up with TimeLimitExceeded after `seconds`.

    Why a thread? Python can't safely interrupt a function that's stuck in a
    network read or a sleep inside a library. So we run the work in a
    background thread and wait for it here with a deadline. If the deadline
    passes, we stop waiting and raise. The thread is a "daemon", which means
    it can't keep the program alive: when the CLI exits, it's killed too.
    """
    outcome = {}

    def worker():
        try:
            outcome["value"] = fn(*args, **kwargs)
        # Catch everything, even sys.exit() (SystemExit), and hand it to the
        # waiting thread, which re-raises it. Otherwise errors here would vanish.
        except BaseException as e:  # noqa: BLE001
            outcome["error"] = e

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(seconds)

    if thread.is_alive():
        raise TimeLimitExceeded(f"Gave up after {seconds:.0f}s (time limit for one run).")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]
