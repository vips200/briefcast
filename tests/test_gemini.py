"""Offline tests for the retry and fallback helpers. No network calls."""

import threading
import time
from types import SimpleNamespace

import httpx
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
    """Named like the SDK's APITimeoutError, which gemini._is_dropped_connection checks."""


class APIConnectionError(Exception):
    """Named like the SDK's error for "Server disconnected without sending a response"."""

    status_code = None  # like the SDK's: no HTTP status, since no response came back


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


def test_falls_back_when_first_model_keeps_timing_out(sleeps):
    tried = []

    def call(model):
        tried.append(model)
        if model == "big":
            raise FakeTimeoutError()
        return f"audio from {model}"

    assert gemini.with_fallback(["big", "small"], call) == "audio from small"
    # A timeout gets one retry (2 tries in all), then we fall back.
    assert tried == ["big", "big", "small"]
    assert sleeps == [2]


# --- Dropped connections ------------------------------------------------------


def flaky(error: Exception, failures: int):
    """A call that raises `error` the first `failures` times, then succeeds."""
    attempts = []

    def call():
        attempts.append(1)
        if len(attempts) <= failures:
            raise error
        return "ok"

    return call, attempts


@pytest.mark.parametrize(
    "error",
    [
        APIConnectionError("Server disconnected without sending a response."),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        httpx.ConnectError("Connection refused"),
        ConnectionResetError("Connection reset by peer"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_dropped_connections_are_retried_with_backoff(sleeps, error):
    call, attempts = flaky(error, failures=3)
    assert gemini.with_retries(call) == "ok"
    assert len(attempts) == 4  # the full 4 tries
    assert sleeps == [2, 4, 8]


TIMEOUTS = [
    FakeTimeoutError("Request timed out."),  # like the SDK's APITimeoutError
    httpx.ReadTimeout("timed out"),
    httpx.ConnectTimeout("timed out"),
    TimeoutError(),
]


@pytest.mark.parametrize("error", TIMEOUTS, ids=lambda e: type(e).__name__)
def test_a_timeout_is_retried_once(sleeps, error):
    call, attempts = flaky(error, failures=1)
    assert gemini.with_retries(call) == "ok"
    assert len(attempts) == 2
    assert sleeps == [2]


@pytest.mark.parametrize("error", TIMEOUTS, ids=lambda e: type(e).__name__)
def test_a_second_timeout_is_raised_for_fallback(sleeps, error):
    call, attempts = flaky(error, failures=99)
    with pytest.raises(type(error)):
        gemini.with_retries(call)
    assert len(attempts) == 2  # one try plus one retry, not four
    assert sleeps == [2]


def test_timeouts_and_drops_are_counted_separately(sleeps):
    # A drop, a timeout, another drop, then success: only one timeout, so
    # we keep going. Two timeouts would have stopped it.
    errors = iter([APIConnectionError("x"), FakeTimeoutError(), APIConnectionError("x")])

    def call():
        error = next(errors, None)
        if error:
            raise error
        return "ok"

    assert gemini.with_retries(call) == "ok"
    assert sleeps == [2, 4, 8]


def test_wrapped_timeout_counts_as_a_timeout(sleeps):
    wrapped = RuntimeError("request failed")
    wrapped.__cause__ = httpx.ReadTimeout("timed out")
    call, attempts = flaky(wrapped, failures=99)
    with pytest.raises(RuntimeError):
        gemini.with_retries(call)
    assert len(attempts) == 2


def test_hung_model_still_leaves_time_for_fallback():
    # Worst case for one model: two timeouts plus the 2s wait between them.
    worst_case = 2 * gemini.REQUEST_TIMEOUT + 2
    assert gemini.REQUEST_TIMEOUT == 90
    assert worst_case + gemini.REQUEST_TIMEOUT < settings.run_time_limit_seconds


def test_wrapped_dropped_connection_is_retried(sleeps):
    # The SDK sometimes raises its own error "from" the httpx one.
    try:
        raise httpx.ReadError("connection reset")
    except httpx.ReadError as cause:
        wrapped = RuntimeError("request failed")
        wrapped.__cause__ = cause
    call, attempts = flaky(wrapped, failures=1)
    assert gemini.with_retries(call) == "ok"
    assert len(attempts) == 2


def test_dropped_connection_gives_up_after_4_tries(sleeps):
    call, attempts = flaky(APIConnectionError("disconnected"), failures=99)
    with pytest.raises(APIConnectionError):
        gemini.with_retries(call)
    assert len(attempts) == 4
    assert sleeps == [2, 4, 8]  # same backoff, all well under MAX_RETRY_WAIT
    assert max(sleeps) <= gemini.MAX_RETRY_WAIT


def test_falls_back_when_connection_keeps_dropping(sleeps):
    tried = []

    def call(model):
        tried.append(model)
        if model == "big":
            raise APIConnectionError("disconnected")
        return f"audio from {model}"

    assert gemini.with_fallback(["big", "small"], call) == "audio from small"
    assert tried == ["big"] * 4 + ["small"]


def test_dropped_connection_on_last_model_is_raised(sleeps):
    def call(model):
        raise httpx.RemoteProtocolError("disconnected")

    with pytest.raises(httpx.RemoteProtocolError):
        gemini.with_fallback(["big", "small"], call)


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_real_errors_are_not_retried_and_dont_fall_back(sleeps, status):
    # Bad requests and auth failures would fail the same way again, on any model.
    tried = []

    def call(model):
        tried.append(model)
        raise FakeAPIError(status)

    with pytest.raises(FakeAPIError):
        gemini.with_fallback(["big", "small"], call)
    assert tried == ["big"]
    assert sleeps == []


def test_other_exceptions_are_not_mistaken_for_dropped_connections(sleeps):
    call, attempts = flaky(ValueError("bad JSON"), failures=1)
    with pytest.raises(ValueError):
        gemini.with_retries(call)
    assert len(attempts) == 1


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


# --- Token usage -------------------------------------------------------------


def reply(input_tokens, output_tokens, thinking_tokens=None):
    """A stand-in for an SDK Interaction, with only the usage part."""
    usage = SimpleNamespace(
        total_input_tokens=input_tokens,
        total_output_tokens=output_tokens,
        total_thought_tokens=thinking_tokens,
    )
    return SimpleNamespace(usage=usage)


def test_fallback_records_usage_under_the_model_that_answered(sleeps):
    def call(model):
        if model == "big":
            raise FakeAPIError(503)
        return reply(100, 20, 5)

    with gemini.track_usage() as usage:
        gemini.with_fallback(["big", "small"], call)
    assert usage == [
        {"model": "small", "input_tokens": 100, "output_tokens": 20, "thinking_tokens": 5}
    ]


def test_usage_is_logged_without_any_text(caplog):
    caplog.set_level("INFO", logger="briefcast.gemini")
    gemini.with_fallback(["tts"], lambda m: reply(1234, 3750))
    assert "Gemini call tts: 1,234 input, 3,750 output, 0 thinking tokens" in caplog.text


def test_usage_outside_track_usage_is_only_logged():
    # No tracking list: nothing is collected, and nothing fails.
    assert gemini.record_usage("m", reply(1, 2)) is not None
    with gemini.track_usage() as usage:
        pass
    assert usage == []


def test_replies_without_usage_are_skipped():
    with gemini.track_usage() as usage:
        gemini.with_fallback(["m"], lambda m: "not an interaction")
    assert usage == []


def test_tracking_is_per_thread():
    # Another thread's calls (e.g. an abandoned job) never land in this run's list.
    with gemini.track_usage() as usage:
        t = threading.Thread(target=gemini.record_usage, args=("other", reply(9, 9)))
        t.start()
        t.join()
    assert usage == []


def test_usage_summary_totals_per_model():
    calls = [
        {"model": "flash", "input_tokens": 2500, "output_tokens": 900, "thinking_tokens": 1200},
        {"model": "tts", "input_tokens": 600, "output_tokens": 3750, "thinking_tokens": 0},
        {"model": "tts", "input_tokens": 500, "output_tokens": 3000, "thinking_tokens": 0},
    ]
    assert gemini.usage_summary(calls) == (
        "flash (1 call): 2,500 input, 900 output, 1,200 thinking tokens; "
        "tts (2 calls): 1,100 input, 6,750 output, 0 thinking tokens"
    )
    assert gemini.usage_summary([]) == "no Gemini usage reported"
