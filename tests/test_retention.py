"""Offline tests for deleting stored inputs after INPUT_RETENTION_DAYS."""

from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from briefcast import db, jobs
from briefcast.config import settings

SECRET = "my-very-private-session-text"
REQUEST = {
    "inputs": [SECRET],
    "mode": "agent_recap",
    "minutes": 3,
    "focus": "private focus",
    "webhook_url": "https://example.com/hook?token=abc",
    "project": "Billing",
}
SCRIPT = {"title": "A title", "summary": "What it covers."}


@pytest.fixture(autouse=True)
def tmp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "input_retention_days", 30)
    db.init()


def make_job(age_days: float, status: str = "done") -> str:
    job, _ = db.create_job("owner", REQUEST)
    db.update_job(job["id"], status=status, script=SCRIPT, audio_path="/x.mp3")
    created = datetime.now(UTC) - timedelta(days=age_days)
    with closing(db.connect()) as conn, conn:
        conn.execute(
            "UPDATE jobs SET created_at = ? WHERE id = ?",
            (created.isoformat(timespec="seconds"), job["id"]),
        )
    return job["id"]


def test_old_inputs_are_deleted_and_the_episode_stays():
    job_id = make_job(31)
    assert jobs.delete_old_inputs() == 1
    job = db.get_job(job_id)
    assert job["request"]["inputs"] == []
    assert job["request"]["focus"] is None
    assert job["request"]["webhook_url"] is None
    # Everything else is untouched, and the job can still be shown.
    assert job["request"]["project"] == "Billing"
    assert job["script"] == SCRIPT and job["audio_path"] == "/x.mp3"
    view = jobs.job_view(job)
    assert view["mode"] == "agent_recap" and view["title"] == "A title"


def test_failed_jobs_are_cleaned_too():
    job_id = make_job(31, status="failed")
    jobs.delete_old_inputs()
    assert db.get_job(job_id)["request"]["inputs"] == []


def test_recent_inputs_are_kept():
    job_id = make_job(29)
    assert jobs.delete_old_inputs() == 0
    assert db.get_job(job_id)["request"]["inputs"] == [SECRET]


@pytest.mark.parametrize("status", ["queued", "running"])
def test_unfinished_jobs_keep_their_inputs(status):
    job_id = make_job(31, status=status)
    assert jobs.delete_old_inputs() == 0
    assert db.get_job(job_id)["request"]["inputs"] == [SECRET]


def test_running_it_twice_changes_nothing():
    make_job(31)
    assert jobs.delete_old_inputs() == 1
    assert jobs.delete_old_inputs() == 0


def test_zero_days_turns_it_off(monkeypatch):
    monkeypatch.setattr(settings, "input_retention_days", 0)
    job_id = make_job(400)
    assert jobs.delete_old_inputs() == 0
    assert db.get_job(job_id)["request"]["inputs"] == [SECRET]


def test_the_text_is_gone_from_the_database_file():
    make_job(31)
    with closing(db.connect()) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert SECRET.encode() in settings.database_path.read_bytes()
    jobs.delete_old_inputs()
    with closing(db.connect()) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert SECRET.encode() not in settings.database_path.read_bytes()


def test_server_start_deletes_old_inputs(monkeypatch):
    job_id = make_job(31)
    monkeypatch.setattr(
        jobs, "_worker", object.__new__(type("W", (), {"is_alive": lambda s: True}))
    )
    monkeypatch.setattr(jobs, "_cleaner", jobs._worker)
    jobs.start()
    assert db.get_job(job_id)["request"]["inputs"] == []
