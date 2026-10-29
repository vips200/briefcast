"""Shared helpers for calling Gemini: client setup, retries, model fallback,
and an overall time limit.

Both stages (script writing and TTS) use these so they handle busy or slow
servers the same way.

How long can one run take? Three layers keep it bounded:
1. Each request has a REQUEST_TIMEOUT.
2. Our own retries (with_retries) are short and few (busy errors and dropped
   connections are retried 3 times, timeouts once; real errors never). The SDK's hidden retries
   are switched off for error responses (see get_client), and we never wait
   longer than MAX_RETRY_WAIT, whatever Google's "retry after" says.
3. run_with_time_limit caps the whole run, as a backstop for anything we
   didn't think of.

Every successful call also logs its token usage (see "Token usage" below),
so we can see what each episode really costs.
"""

import logging
import sys
import threading
import time
from contextlib import contextmanager

import httpx
from google import genai
from google.genai import types

from briefcast.config import settings

log = logging.getLogger("briefcast.gemini")

# HTTP codes that usually mean "busy, try again soon": rate limited (429) or
# server overloaded (500/503). Anything else (bad key, bad request) fails fast.
RETRYABLE_STATUS = {429, 500, 503}

# Seconds per request. Without a timeout a stuck request can hang forever.
# Real calls have taken under a minute (script ~30-60s, a 450-word TTS chunk
# ~35-60s), so 90s leaves headroom. It's also short enough that a model that
# hangs every time (two tries: 90s + 2s + 90s) still leaves the fallback model
# about two minutes of the 5-minute run limit.
REQUEST_TIMEOUT = 90

# How many times to retry a request that timed out, before falling back.
# Lower than for other errors: a timeout already cost REQUEST_TIMEOUT seconds,
# and a model that's hanging usually keeps hanging.
TIMEOUT_RETRIES = 1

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


def _is_dropped_connection(e: BaseException) -> bool:
    """True for a timeout or a connection that broke before Gemini answered.

    These are network hiccups, not mistakes in our request, so they're worth
    retrying just like a busy server. Examples: the SDK's APIConnectionError
    ("Server disconnected without sending a response") and APITimeoutError,
    httpx's ConnectError/ReadError/RemoteProtocolError/timeouts, and Python's
    own ConnectionResetError.
    """
    # The SDK sometimes wraps the underlying error, so check its causes too.
    while e is not None:
        if isinstance(e, httpx.TransportError | ConnectionError | TimeoutError):
            return True
        # Same reason as _status: the SDK's own classes are private, but their
        # names say what they are.
        name = type(e).__name__
        if "Timeout" in name or "Connection" in name:
            return True
        e = e.__cause__
    return False


def _is_timeout(e: BaseException) -> bool:
    """True if the request timed out (a kind of dropped connection)."""
    while e is not None:
        if isinstance(e, httpx.TimeoutException | TimeoutError) or "Timeout" in type(e).__name__:
            return True
        e = e.__cause__
    return False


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
    """Run call(), retrying with exponential backoff (2s, 4s, 8s) on busy errors
    and dropped connections.

    Timeouts are retried only TIMEOUT_RETRIES times (then raised, so
    with_fallback can try the next model), since each one already took
    REQUEST_TIMEOUT seconds.

    If Google says how long to wait, we wait that long instead, but only up to
    MAX_RETRY_WAIT. A longer wait raises QuotaExceeded straight away.

    Anything else (a bad request, a bad key) is raised at once: retrying
    wouldn't fix it.
    """
    timeouts = 0
    for attempt in range(attempts):
        try:
            return call()
        except Exception as e:
            status = _status(e)
            dropped = status is None and _is_dropped_connection(e)
            if status not in RETRYABLE_STATUS and not dropped:
                raise
            if dropped and _is_timeout(e):
                timeouts += 1
                if timeouts > TIMEOUT_RETRIES:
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
            reason = (
                f"connection dropped ({type(e).__name__})" if dropped else f"busy (HTTP {status})"
            )
            print(f"Gemini {reason}, retrying in {wait:.0f}s...", file=sys.stderr)
            time.sleep(wait)


def with_fallback(models: list[str], call):
    """Try call(model) for each model in order, moving on if one is unavailable.

    "Unavailable" means it still failed with a busy error or a dropped
    connection (or timeout) after retries, or its quota is used up (each model
    has its own quota). Other
    errors (like a bad request) are raised straight away, since a different
    model wouldn't fix them.
    """
    # dict.fromkeys drops duplicates (e.g. if a fallback is set to the same model).
    models = list(dict.fromkeys(models))
    for i, model in enumerate(models):
        try:
            # `m=model` pins this loop's model into the lambda (a classic Python gotcha).
            result = with_retries(lambda m=model: call(m))
            record_usage(model, result)
            return result
        except Exception as e:
            unavailable = (
                isinstance(e, QuotaExceeded)
                or _status(e) in RETRYABLE_STATUS
                or (_status(e) is None and _is_dropped_connection(e))
            )
            if not unavailable or i == len(models) - 1:
                raise
            if isinstance(e, QuotaExceeded):
                reason = e
            elif _status(e) is None:
                reason = f"connection kept dropping ({type(e).__name__})."
            else:
                reason = "overloaded."
            print(f"{model}: {reason} Falling back to {models[i + 1]}...", file=sys.stderr)


# --- Token usage -------------------------------------------------------------
# Gemini bills by tokens, so we log what each call used: one line per call,
# plus a total per episode from the callers (jobs.py, mcp_server.py, cli.py).
# Only the model name and numbers are logged, never prompts, text or keys.
#
# The calls of one run all happen in one thread (run_with_time_limit's), so
# a thread-local list collects them without passing anything around, and
# two runs in different threads never mix.

_tracked = threading.local()


@contextmanager
def track_usage():
    """`with track_usage() as calls:` collects every call made inside it in this
    thread, as dicts: {model, input_tokens, output_tokens, thinking_tokens}."""
    calls: list[dict] = []
    _tracked.calls = calls
    try:
        yield calls
    finally:
        _tracked.calls = None


def record_usage(model: str, interaction) -> dict | None:
    """Log one reply's token counts (and add them to the run's list, if tracked)."""
    usage = getattr(interaction, "usage", None)
    if usage is None:
        return None  # e.g. fakes in tests
    call = {
        "model": model,
        "input_tokens": usage.total_input_tokens or 0,
        "output_tokens": usage.total_output_tokens or 0,
        # Billed at the output price too. Logged on its own so we can see
        # how much the model "thinks" before writing.
        "thinking_tokens": usage.total_thought_tokens or 0,
    }
    log.info("Gemini call %s: %s", model, _counts(call))
    if (calls := getattr(_tracked, "calls", None)) is not None:
        calls.append(call)
    return call


def _counts(c: dict) -> str:
    return (
        f"{c['input_tokens']:,} input, {c['output_tokens']:,} output, "
        f"{c['thinking_tokens']:,} thinking tokens"
    )


def usage_summary(calls: list[dict]) -> str:
    """One line with the totals per model, e.g. for "Job X used: ..."."""
    if not calls:
        return "no Gemini usage reported"
    totals: dict[str, dict] = {}  # keeps the order models were first used
    for c in calls:
        t = totals.setdefault(
            c["model"],
            {"calls": 0, "input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0},
        )
        t["calls"] += 1
        for key in ("input_tokens", "output_tokens", "thinking_tokens"):
            t[key] += c[key]
    return "; ".join(
        f"{model} ({t['calls']} call{'s' if t['calls'] > 1 else ''}): {_counts(t)}"
        for model, t in totals.items()
    )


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
