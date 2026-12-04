"""Offline tests for the web API and job queue.

Gemini is never called: write_script and render_audio are replaced with fakes,
and the database and output folder live in a temporary directory per test.
"""

import copy
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from briefcast import db, gemini, jobs, script
from briefcast.config import settings
from briefcast.main import BriefingRequest, app

KEY = "test-key"
OTHER_KEY = "other-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
BODY = {"inputs": ["Heat pumps move heat instead of making it."], "minutes": 1}

FAKE_SCRIPT = {
    "title": "Heat Pumps in a Minute",
    "turns": [{"speaker": "Host A", "text": "Hi."}, {"speaker": "Host B", "text": "Hello."}],
    "citations": [{"claim": "Heat pumps move heat.", "source_index": 1}],
}


@pytest.fixture
def calls(monkeypatch, tmp_path):
    """Point storage at tmp_path, set test API keys, and fake the Gemini steps.

    Returns a dict counting how often each fake was called.
    """
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "output_dir", tmp_path / "output")
    monkeypatch.setattr(settings, "briefcast_api_keys", f"{KEY}, {OTHER_KEY}")
    monkeypatch.setattr(settings, "public_base_url", "http://testserver")
    # These tests make many jobs; the free episode limit is tested in test_billing.py.
    monkeypatch.setattr(settings, "free_episodes", 0)
    counts = {"script": 0, "audio": 0, "sources": None, "project": None, "voices": None}

    def fake_write_script(sources, minutes, mode, focus, project=None, voices=2):
        counts["script"] += 1
        counts["voices"] = voices
        counts["sources"] = sources
        counts["project"] = project
        # Like the real one: the project goes into the title and first line.
        return script.apply_project(copy.deepcopy(FAKE_SCRIPT), project)

    def fake_render_audio(script, out_path):
        counts["audio"] += 1
        # Like the real render_audio, create the folder and write the file.
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"fake mp3")
        return {"path": out_path, "duration_seconds": 1.5}

    monkeypatch.setattr(jobs, "write_script", fake_write_script)
    monkeypatch.setattr(jobs, "render_audio", fake_render_audio)
    yield counts
    # The worker thread is shared by all tests. If a test ends while its jobs
    # are still queued, the worker would run them after the fakes above are
    # removed: calling real Gemini and stalling the next tests. So wait first.
    wait_for_idle_worker()


def wait_for_idle_worker() -> None:
    """Wait (max 5s) until no job in the test database is queued or running."""
    if not settings.database_path.exists():
        return  # this test never created a job
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with closing(db.connect()) as conn:
            busy = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchone()[0]
        if busy == 0:
            return
        time.sleep(0.02)
    raise AssertionError("background jobs were still running when the test ended")


@pytest.fixture
def client(calls):
    # Using TestClient in a `with` block runs the app's startup code
    # (database setup, restart cleanup, background worker).
    with TestClient(app) as c:
        yield c


def wait_for(client, job_id, statuses=("done", "failed"), headers=AUTH) -> dict:
    """Poll until the background worker has finished the job (max 5s)."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = client.get(f"/v1/briefings/{job_id}", headers=headers).json()
        if job["status"] in statuses:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never reached {statuses}: {job}")


# --- Health and auth ---------------------------------------------------------


def test_health_needs_no_auth(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.parametrize(
    "headers",
    [
        {},  # no header at all
        {"Authorization": "Bearer wrong-key"},
        {"Authorization": f"Basic {KEY}"},  # right key, wrong scheme
        {"Authorization": "Bearer "},
    ],
)
def test_v1_and_files_need_a_valid_key(client, calls, headers):
    assert client.post("/v1/briefings", json=BODY, headers=headers).status_code == 401
    assert client.get("/v1/briefings/abc", headers=headers).status_code == 401
    assert client.get("/files/abc.mp3", headers=headers).status_code == 401
    assert calls["script"] == 0


def test_no_keys_configured_means_no_access(client, monkeypatch):
    monkeypatch.setattr(settings, "briefcast_api_keys", "")
    assert client.post("/v1/briefings", json=BODY, headers=AUTH).status_code == 401


def test_api_keys_setting_is_split_on_commas(monkeypatch):
    monkeypatch.setattr(settings, "briefcast_api_keys", " a ,b,, c ")
    assert settings.api_keys == ["a", "b", "c"]


# --- Creating jobs and checking status ---------------------------------------


def test_create_job_returns_202_then_finishes(client, calls):
    response = client.post("/v1/briefings", json=BODY, headers=AUTH)
    assert response.status_code == 202
    created = response.json()
    assert created == {"id": created["id"], "status": "queued"}

    job = wait_for(client, created["id"])
    assert job["status"] == "done"
    assert job["error"] is None
    assert job["title"] == FAKE_SCRIPT["title"]
    assert job["script"] == FAKE_SCRIPT
    assert job["duration_seconds"] == 1.5
    assert job["audio_url"] == f"http://testserver/files/{created['id']}.mp3"
    assert calls["sources"] == BODY["inputs"]

    audio = client.get(f"/files/{created['id']}.mp3", headers=AUTH)
    assert audio.status_code == 200
    assert audio.headers["content-type"] == "audio/mpeg"
    assert audio.content == b"fake mp3"


def test_unknown_job_is_404(client):
    assert client.get("/v1/briefings/nope", headers=AUTH).status_code == 404
    assert client.get("/files/nope.mp3", headers=AUTH).status_code == 404


def test_other_callers_cannot_see_your_job(client):
    job_id = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    wait_for(client, job_id)
    other = {"Authorization": f"Bearer {OTHER_KEY}"}
    assert client.get(f"/v1/briefings/{job_id}", headers=other).status_code == 404
    assert client.get(f"/files/{job_id}.mp3", headers=other).status_code == 404


def test_failed_job_reports_its_error(client, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("Gemini returned nonsense")

    monkeypatch.setattr(jobs, "write_script", broken)
    job_id = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    job = wait_for(client, job_id)
    assert job["status"] == "failed"
    assert job["error"] == "Gemini returned nonsense"
    assert job["audio_url"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"inputs": []},
        {"inputs": ["x"], "mode": "monologue"},
        {"inputs": ["x"], "minutes": 0},
        {"inputs": ["x"], "webhook_url": "not a url"},
        {"inputs": ["x"], "voices": 3},
        {"inputs": ["x"], "voices": 0},
    ],
)
def test_bad_requests_are_rejected(client, calls, body):
    assert client.post("/v1/briefings", json=body, headers=AUTH).status_code == 422
    assert calls["script"] == 0


def test_request_modes_match_script_modes():
    modes = BriefingRequest.model_json_schema()["properties"]["mode"]["enum"]
    assert modes == script.MODES


def test_file_paths_are_treated_as_text_not_read(client, calls, tmp_path):
    # The API must never read files from the server's disk.
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    body = {"inputs": [str(secret)], "minutes": 1}
    job_id = client.post("/v1/briefings", json=body, headers=AUTH).json()["id"]
    wait_for(client, job_id)
    assert calls["sources"] == [str(secret)]


# --- Idempotency -------------------------------------------------------------


def test_same_idempotency_key_returns_the_same_job(client, calls):
    headers = {**AUTH, "Idempotency-Key": "abc-123"}
    first = client.post("/v1/briefings", json=BODY, headers=headers)
    assert first.status_code == 202
    job_id = first.json()["id"]
    wait_for(client, job_id)

    again = client.post("/v1/briefings", json=BODY, headers=headers)
    assert again.status_code == 200
    assert again.json()["id"] == job_id
    assert again.json()["status"] == "done"
    assert calls["script"] == 1  # Gemini was only paid for once


def test_idempotency_keys_are_per_api_key(client, calls):
    mine = client.post("/v1/briefings", json=BODY, headers={**AUTH, "Idempotency-Key": "k"})
    theirs = client.post(
        "/v1/briefings",
        json=BODY,
        headers={"Authorization": f"Bearer {OTHER_KEY}", "Idempotency-Key": "k"},
    )
    assert mine.status_code == theirs.status_code == 202
    assert mine.json()["id"] != theirs.json()["id"]


def test_no_idempotency_key_means_a_new_job_each_time(client):
    first = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    second = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    assert first != second


# --- Restart cleanup ---------------------------------------------------------


def test_restart_fails_running_jobs_and_resumes_queued_ones(calls):
    # Pretend a previous server left one job mid-run and one still waiting.
    db.init()
    owner = db.owner_id(KEY)
    running, _ = db.create_job(owner, {**BODY, "mode": "two_host"})
    db.update_job(running["id"], status="running")
    waiting, _ = db.create_job(owner, {**BODY, "mode": "two_host"})

    with TestClient(app) as client:  # "restart" the server
        interrupted = client.get(f"/v1/briefings/{running['id']}", headers=AUTH).json()
        assert interrupted["status"] == "failed"
        assert "restarted" in interrupted["error"]
        assert wait_for(client, waiting["id"])["status"] == "done"

    assert calls["script"] == 1  # only the waiting job ran; the interrupted one isn't retried


def test_jobs_survive_a_restart(calls):
    with TestClient(app) as client:
        job_id = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
        wait_for(client, job_id)
    with TestClient(app) as client:
        assert client.get(f"/v1/briefings/{job_id}", headers=AUTH).json()["status"] == "done"


# --- Webhooks ----------------------------------------------------------------


def test_webhook_gets_the_job_json(client, monkeypatch):
    sent = []
    monkeypatch.setattr(jobs, "_post", lambda url, payload: sent.append((url, payload)) or ok())
    body = {**BODY, "webhook_url": "https://example.com/hook"}
    job_id = client.post("/v1/briefings", json=body, headers=AUTH).json()["id"]
    wait_for(client, job_id)

    deadline = time.monotonic() + 5
    while not sent and time.monotonic() < deadline:
        time.sleep(0.02)
    url, payload = sent[0]
    assert url == "https://example.com/hook"
    assert payload["id"] == job_id
    assert payload["status"] == "done"


def ok() -> httpx.Response:
    return httpx.Response(200, request=httpx.Request("POST", "https://example.com/hook"))


def test_webhook_retries_once_then_gives_up_quietly(monkeypatch):
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)
    attempts = []

    def failing_post(url, payload):
        attempts.append(url)
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(jobs, "_post", failing_post)
    assert jobs.send_webhook("https://example.com/hook", {"id": "x"}) is False
    assert len(attempts) == 2


def test_webhook_retry_can_succeed(monkeypatch):
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)
    responses = iter([httpx.ConnectError("refused"), ok()])

    def flaky_post(url, payload):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(jobs, "_post", flaky_post)
    assert jobs.send_webhook("https://example.com/hook", {"id": "x"}) is True


# --- Limits ------------------------------------------------------------------


def test_oversized_inputs_are_rejected_with_413(client, calls, monkeypatch):
    monkeypatch.setattr(settings, "max_input_chars", 1_000)
    body = {"inputs": ["a" * 600, "b" * 600], "minutes": 1}

    r = client.post("/v1/briefings", json=body, headers=AUTH)

    assert r.status_code == 413
    assert "1,000" in r.json()["detail"]
    assert calls["script"] == 0


def test_rate_limit_per_api_key(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_hour", 2)
    for _ in range(2):
        assert client.post("/v1/briefings", json=BODY, headers=AUTH).status_code == 202

    r = client.post("/v1/briefings", json=BODY, headers=AUTH)
    assert r.status_code == 429
    assert 0 < int(r.headers["Retry-After"]) <= 3600

    # Another key has its own allowance.
    other = {"Authorization": f"Bearer {OTHER_KEY}"}
    assert client.post("/v1/briefings", json=BODY, headers=other).status_code == 202


def test_rate_limit_only_counts_the_last_hour(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_hour", 1)
    job_id = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    wait_for(client, job_id)
    # Pretend that job was made long ago.
    db.update_job(job_id, created_at="2000-01-01T00:00:00+00:00")

    assert client.post("/v1/briefings", json=BODY, headers=AUTH).status_code == 202


def test_repeating_an_idempotent_request_is_not_rate_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_hour", 1)
    headers = {**AUTH, "Idempotency-Key": "same"}
    first = client.post("/v1/briefings", json=BODY, headers=headers)
    again = client.post("/v1/briefings", json=BODY, headers=headers)

    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json()["id"] == first.json()["id"]


def test_rate_limit_zero_turns_it_off(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_hour", 0)
    for _ in range(12):
        assert client.post("/v1/briefings", json=BODY, headers=AUTH).status_code == 202


def test_audio_url_uses_the_public_base_url(client, monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://briefcast.example.run.app/")
    job_id = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    job = wait_for(client, job_id)
    assert job["audio_url"] == f"https://briefcast.example.run.app/files/{job_id}.mp3"


def test_api_jobs_apply_the_size_limit_after_fetching(client, calls, monkeypatch):
    from briefcast import sources

    monkeypatch.setattr(settings, "max_input_chars", 5_000)
    page = httpx.Response(
        200, text="x" * 4_000, headers={"content-type": "text/plain"},
        request=httpx.Request("GET", "https://a.example.com"),
    )  # fmt: skip
    monkeypatch.setattr(sources, "_http_get", lambda url: page)
    body = {"inputs": ["https://a.example.com", "https://b.example.com"], "minutes": 1}

    job_id = client.post("/v1/briefings", json=body, headers=AUTH).json()["id"]
    job = wait_for(client, job_id)

    assert job["status"] == "failed"
    assert "the limit is 5,000" in job["error"]
    assert calls["script"] == 0


def test_database_uses_wal_mode(calls):
    # Litestream (which backs the database up on Cloud Run) needs WAL mode.
    db.init()
    with closing(db.connect()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


# --- Project names -----------------------------------------------------------


def test_project_goes_to_the_script_and_the_job(client, calls):
    body = {**BODY, "project": "  Rocket\tApp  "}
    job_id = client.post("/v1/briefings", json=body, headers=AUTH).json()["id"]
    job = wait_for(client, job_id)
    assert calls["project"] == "Rocket App"  # tidied before it's used
    assert job["project"] == "Rocket App"
    assert job["title"] == f"Rocket App — {FAKE_SCRIPT['title']}"


def test_no_project_means_the_title_is_unchanged(client, calls):
    job_id = client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"]
    job = wait_for(client, job_id)
    assert calls["project"] is None and job["project"] is None
    assert job["title"] == FAKE_SCRIPT["title"]


def test_overlong_project_is_refused(client):
    body = {**BODY, "project": "x" * 201}
    assert client.post("/v1/briefings", json=body, headers=AUTH).status_code == 422


def test_generate_collects_the_episodes_gemini_usage(calls, monkeypatch):
    # Make the faked script step report usage, as a real Gemini reply would.
    fake = jobs.write_script

    def write_script_with_usage(*args, **kwargs):
        usage = SimpleNamespace(
            total_input_tokens=2500, total_output_tokens=900, total_thought_tokens=1200
        )
        gemini.record_usage("flash", SimpleNamespace(usage=usage))
        return fake(*args, **kwargs)

    monkeypatch.setattr(jobs, "write_script", write_script_with_usage)
    result = jobs.generate(BODY | {"mode": "two_host"}, str(settings.output_dir / "x.mp3"))
    assert result["usage"] == [
        {"model": "flash", "input_tokens": 2500, "output_tokens": 900, "thinking_tokens": 1200}
    ]


def test_voices_default_to_two_and_can_be_one(client, calls, monkeypatch):
    job = wait_for(client, client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"])
    assert job["voices"] == 2 and calls["voices"] == 2

    body = {**BODY, "voices": 1}
    job = wait_for(client, client.post("/v1/briefings", json=body, headers=AUTH).json()["id"])
    assert job["voices"] == 1 and calls["voices"] == 1

    # A self-hosted server can make one voice its default.
    monkeypatch.setattr(settings, "default_voices", 1)
    job = wait_for(client, client.post("/v1/briefings", json=BODY, headers=AUTH).json()["id"])
    assert job["voices"] == 1 and calls["voices"] == 1
