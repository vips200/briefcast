"""Offline tests for the retry and fallback helpers. No network calls."""

import pytest

from briefcast import gemini


class FakeAPIError(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class FakeTimeoutError(Exception):
    """Named like the SDK's timeout error, which is what gemini._is_timeout checks."""


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    # Retries back off with time.sleep; skip the waiting in tests.
    monkeypatch.setattr(gemini.time, "sleep", lambda seconds: None)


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
