"""Shared helpers for calling Gemini: client setup, retries, and model fallback.

Both stages (script writing and TTS) use these so they handle busy or slow
servers the same way.
"""

import sys
import time

from google import genai

from briefcast.config import settings

# HTTP codes that usually mean "busy, try again soon": rate limited (429) or
# server overloaded (500/503). Anything else (bad key, bad request) fails fast.
RETRYABLE_STATUS = {429, 500, 503}

# Seconds per request. Without a timeout a stuck request can hang forever.
# Long scripts or long audio chunks can take a minute or two, so be generous.
REQUEST_TIMEOUT = 300


def get_client() -> genai.Client:
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it to your .env file.")
    return genai.Client(api_key=settings.gemini_api_key)


def _status(e: Exception) -> int | None:
    # The SDK's error classes aren't all public, so we check the status code
    # attribute instead of the exception type.
    return getattr(e, "status_code", None)


def _is_timeout(e: Exception) -> bool:
    # Same reason: the SDK's timeout error class is private, but its name says it.
    return "Timeout" in type(e).__name__


def with_retries(call, attempts: int = 4):
    """Run call(), retrying with exponential backoff (2s, 4s, 8s) on busy errors.

    Timeouts are not retried here: if a request already waited REQUEST_TIMEOUT
    seconds, waiting that long again rarely helps. with_fallback handles them.
    """
    for attempt in range(attempts):
        try:
            return call()
        except Exception as e:
            status = _status(e)
            if status not in RETRYABLE_STATUS or attempt == attempts - 1:
                raise
            wait = 2 ** (attempt + 1)
            print(f"Gemini busy (HTTP {status}), retrying in {wait}s...", file=sys.stderr)
            time.sleep(wait)


def with_fallback(models: list[str], call):
    """Try call(model) for each model in order, moving on if one is overloaded.

    "Overloaded" means it still failed with a busy error after retries, or it
    timed out. Other errors (like a bad request) are raised straight away,
    since a different model wouldn't fix them.
    """
    for i, model in enumerate(models):
        try:
            # `m=model` pins this loop's model into the lambda (a classic Python gotcha).
            return with_retries(lambda m=model: call(m))
        except Exception as e:
            overloaded = _status(e) in RETRYABLE_STATUS or _is_timeout(e)
            if not overloaded or i == len(models) - 1:
                raise
            print(f"{model} is overloaded, falling back to {models[i + 1]}...", file=sys.stderr)
