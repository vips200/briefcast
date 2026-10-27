"""Offline tests for the retry and fallback helpers. No network calls."""

import threading
import time
from types import SimpleNamespace

import pytest

from briefcast import cli, gemini
from briefcast.config import settings


class FakeAPIError(Exception):
    """Looks like the SDK's errors: a status_code, and a response with headers."""

    def __init__(self, status_code, retry_after=None):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
        self.response = SimpleNamespace(headers=headers)


class FakeTimeoutError(Exception):
    """Named like the SDK's timeout error, which is what gemini._is_timeout checks."""


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    # Retries back off with time.sleep; record the waits instead of waiting.
    waits = []
    monkeypatch.setattr(gemini.time, "sleep", waits.append)
    return waits


def test_retries_busy_errors_then_succeeds():
    attempts = []

    def call():
        attempts.append(1)
        if len(attempts) < 3:
            raise FakeAPIError(503)
        return "ok"

    assert gemini.with_retries(call) == "ok"
    assert len(attempts) == 3


def test_does_not_retry_other_errors():
    attempts = []

    def call():
        attempts.append(1)
        raise FakeAPIError(400)

    with pytest.raises(FakeAPIError):
        gemini.with_retries(call)
    assert len(attempts) == 1


def test_falls_back_when_first_model_is_overloaded():
    tried = []

    def call(model):
        tried.append(model)
        if model == "big":
            raise FakeTimeoutError()
        return f"audio from {model}"

    assert gemini.with_fallback(["big", "small"], call) == "audio from small"
    assert tried == ["big", "small"]


def test_no_fallback_for_bad_requests():
    tried = []

    def call(model):
        tried.append(model)
        raise FakeAPIError(400)

    with pytest.raises(FakeAPIError):
        gemini.with_fallback(["big", "small"], call)
    assert tried == ["big"]


# --- Overall time limit and SDK retries ---------------------------------------


def test_time_limit_returns_the_result():
    assert gemini.run_with_time_limit(5, lambda x: x * 2, 21) == 42


def test_time_limit_passes_errors_through():
    def boom():
        raise ValueError("bad input")

    with pytest.raises(ValueError, match="bad input"):
        gemini.run_with_time_limit(5, boom)


def test_time_limit_passes_sys_exit_through():
    def exit_early():
        raise SystemExit("stopped")

    with pytest.raises(SystemExit):
        gemini.run_with_time_limit(5, exit_early)


def test_time_limit_gives_up_on_a_hung_call():
    # threading.Event().wait blocks like a stuck network read would. (We can't
    # use time.sleep here: the sleeps fixture makes it return instantly.)
    hang = threading.Event()
    started = time.monotonic()

    with pytest.raises(gemini.TimeLimitExceeded):
        gemini.run_with_time_limit(0.2, hang.wait, 30)

    assert time.monotonic() - started < 2
    hang.set()  # let the background thread finish


def test_cli_exits_cleanly_when_a_run_hits_the_time_limit(monkeypatch):
    monkeypatch.setattr(settings, "run_time_limit_seconds", 0.2)
    hang = threading.Event()

    with pytest.raises(SystemExit, match="Gave up after"):
        cli.run_limited(lambda args, started: hang.wait(30), args=None)
    hang.set()


def test_sdk_hidden_retries_are_turned_down(monkeypatch):
    # The SDK's own retries slept 8.5 hours on a quota error inside one call.
    # This builds a client offline and checks the SDK won't retry error
    # responses at all (only 599, which no server sends), and retries a
    # dropped connection at most once.
    monkeypatch.setattr(settings, "gemini_api_key", "test-key-not-real")
    config = gemini.get_client().interactions.sdk_configuration.retry_config
    assert config.status_codes_override == ["599"]
    assert config.max_retries == 1


# --- Quota errors (long "retry after") ----------------------------------------


def test_long_retry_after_is_a_quota_error_with_no_waiting(sleeps):
    def call():
        raise FakeAPIError(429, retry_after=30883)  # what Google sent: 8.5 hours

    with pytest.raises(gemini.QuotaExceeded, match="8h34m"):
        gemini.with_retries(call)
    assert sleeps == []


def test_short_retry_after_is_respected(sleeps):
    attempts = []

    def call():
        attempts.append(1)
        if len(attempts) == 1:
            raise FakeAPIError(429, retry_after=5)
        return "ok"

    assert gemini.with_retries(call) == "ok"
    assert sleeps == [5]  # Google's 5s, longer than our first 2s backoff


def test_falls_back_when_first_model_quota_is_used_up():
    def call(model):
        if model == "big":
            raise FakeAPIError(429, retry_after=30883)
        return f"script from {model}"

    assert gemini.with_fallback(["big", "small"], call) == "script from small"


def test_quota_error_on_last_model_is_raised():
    def call(model):
        raise FakeAPIError(429, retry_after=30883)

    with pytest.raises(gemini.QuotaExceeded):
        gemini.with_fallback(["big", "small"], call)
