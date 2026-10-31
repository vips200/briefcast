"""Offline tests for POST /v1/admin/users/delete, used for privacy requests."""

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from briefcast import db, feed, jobs, signup
from briefcast.config import settings
from briefcast.main import app

JSON = {"Accept": "application/json"}
BODY = {"inputs": ["some text"], "minutes": 3}
ADMIN = "the-admin-key"
PLAIN = "a-configured-key"
URL = "/v1/admin/users/delete"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "database_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "output_dir", tmp_path / "output")
    monkeypatch.setattr(settings, "briefcast_api_keys", f"{ADMIN},{PLAIN}")
    monkeypatch.setattr(settings, "billing_exempt_keys", db.owner_id(ADMIN))
    monkeypatch.setattr(settings, "signups_open", True)
    monkeypatch.setattr(settings, "signup_limit_per_ip_per_day", 1000)
    monkeypatch.setattr(settings, "signup_limit_per_hour", 1000)
    monkeypatch.setattr(settings, "daily_episode_limit", 0)
    monkeypatch.setattr(settings, "rate_limit_per_hour", 0)
    monkeypatch.setattr(settings, "free_episodes", 10)
    monkeypatch.setattr(jobs, "enqueue", lambda job_id: None)  # jobs stay queued
    signup._attempts.clear()
    feed._episode_cache.clear()
    settings.output_dir.mkdir()
    db.init()
    return TestClient(app)


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def sign_up(client, email="ada@example.com") -> str:
    return client.post("/signup", data={"email": email}, headers=JSON).json()["api_key"]


def finished_episode(client, key: str) -> str:
    """A done job with its mp3 and episode file, as the worker leaves them."""
    job_id = client.post("/v1/briefings", json=BODY, headers=bearer(key)).json()["id"]
    db.update_job(job_id, status="done")
    feed.mp3_path(job_id).write_bytes(b"fake mp3")
    data = {"id": job_id, "owner": db.owner_id(key), "title": "T", "summary": "S",
            "duration_seconds": 1.0, "created_at": "2026-10-01T00:00:00+00:00", "size": 8}  # fmt: skip
    feed.episode_path(job_id).write_text(json.dumps(data))
    return job_id


def rows(table: str, owner: str) -> int:
    with closing(db.connect()) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE owner = ?", (owner,)).fetchone()[0]


def admin(client, **body):
    return client.post(URL, json=body, headers=bearer(ADMIN))


@pytest.mark.parametrize("by", ["email", "key_hash"])
def test_delete_removes_everything(client, by):
    key = sign_up(client)
    owner = db.owner_id(key)
    client.post("/waitlist", data={"email": "ada@example.com"})
    job_id = finished_episode(client, key)
    client.post("/v1/briefings", json=BODY, headers=bearer(key))  # one still queued
    client.patch("/v1/feed", json={"title": "Mine"}, headers=bearer(key))
    token = feed.token_for(key)
    db.save_account(owner, subscription_status="canceled")
    assert feed.episodes(owner)

    target = {"email": "ADA@example.com"} if by == "email" else {"key_hash": owner}
    answer = admin(client, **target)
    assert answer.status_code == 200
    assert answer.json() == {
        "keys_deleted": 1,
        "jobs_deleted": 1,  # the done job; the queued one went first
        "files_deleted": 3,  # mp3, episode file, feed settings
        "waitlist_deleted": 1,
    }
    for table in ("jobs", "accounts", "api_keys"):
        assert rows(table, owner) == 0
    assert db.waitlist_emails() == []
    assert not feed.mp3_path(job_id).exists() and not feed.episode_path(job_id).exists()
    assert not (settings.output_dir / "feeds" / f"{owner}.json").exists()
    assert client.get("/v1/account", headers=bearer(key)).status_code == 401
    assert client.get(f"/feed/{token}.xml").status_code == 404
    assert client.get(f"/feed/{token}/{job_id}.mp3").status_code == 404


def test_other_users_are_untouched(client):
    key, other = sign_up(client), sign_up(client, "bob@example.com")
    client.post("/waitlist", data={"email": "bob@example.com"})
    finished_episode(client, key)
    theirs = finished_episode(client, other)
    admin(client, email="ada@example.com")
    assert client.get("/v1/account", headers=bearer(other)).status_code == 200
    assert feed.mp3_path(theirs).exists()
    assert db.get_job(theirs) is not None
    assert db.waitlist_emails() == ["bob@example.com"]


def test_email_variants_and_revoked_keys_are_found(client):
    old = sign_up(client, "ada.b@gmail.com")
    old_job = finished_episode(client, old)
    admin_revoke = {"email": "ada.b@gmail.com"}
    client.post("/v1/admin/keys/revoke", json=admin_revoke, headers=bearer(ADMIN))
    sign_up(client, "adab+new@gmail.com")
    answer = admin(client, email="a.d.a.b@gmail.com").json()
    assert answer["keys_deleted"] == 2
    assert not feed.mp3_path(old_job).exists()


def test_files_are_found_even_if_the_job_row_is_lost(client):
    key = sign_up(client)
    job_id = finished_episode(client, key)
    with closing(db.connect()) as conn, conn:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    admin(client, email="ada@example.com")
    assert not feed.mp3_path(job_id).exists() and not feed.episode_path(job_id).exists()


def test_waitlist_only_email_is_removed(client):
    client.post("/waitlist", data={"email": "ada@example.com"})
    answer = admin(client, email="ada@example.com").json()
    assert answer == {
        "keys_deleted": 0, "jobs_deleted": 0, "files_deleted": 0, "waitlist_deleted": 1,
    }  # fmt: skip
    assert db.waitlist_emails() == []


def test_unknown_user_and_repeats_are_harmless(client):
    sign_up(client)
    assert admin(client, email="ada@example.com").status_code == 200
    again = admin(client, email="ada@example.com")
    assert again.status_code == 200 and again.json()["keys_deleted"] == 0


def test_a_running_episode_blocks_it_but_the_key_goes_off(client):
    key = sign_up(client)
    job_id = client.post("/v1/briefings", json=BODY, headers=bearer(key)).json()["id"]
    db.update_job(job_id, status="running")
    assert admin(client, email="ada@example.com").status_code == 409
    assert client.get("/v1/account", headers=bearer(key)).status_code == 401
    assert db.get_job(job_id) is not None

    # Once the episode has finished, the same request completes the delete.
    db.update_job(job_id, status="done")
    assert admin(client, email="ada@example.com").json()["jobs_deleted"] == 1
    assert db.get_job(job_id) is None


def test_a_failed_file_delete_can_be_retried(client, monkeypatch):
    key = sign_up(client)
    job_id = finished_episode(client, key)
    real = feed.delete_owner_files

    def broken(owner, job_ids):
        raise OSError("bucket hiccup")

    monkeypatch.setattr(feed, "delete_owner_files", broken)
    with pytest.raises(OSError):
        admin(client, email="ada@example.com")
    assert db.get_job(job_id) is not None
    monkeypatch.setattr(feed, "delete_owner_files", real)
    assert admin(client, email="ada@example.com").json()["keys_deleted"] == 1
    assert db.get_job(job_id) is None and not feed.mp3_path(job_id).exists()


def test_only_exempt_keys_can_delete(client):
    key = sign_up(client)
    other = sign_up(client, "bob@example.com")
    for caller in (other, PLAIN):
        answer = client.post(URL, json={"email": "ada@example.com"}, headers=bearer(caller))
        assert answer.status_code == 404
    assert client.post(URL, json={"email": "ada@example.com"}).status_code == 401
    assert client.get("/v1/account", headers=bearer(key)).status_code == 200


@pytest.mark.parametrize("key", [ADMIN, PLAIN])
def test_exempt_and_configured_keys_cant_be_deleted(client, key):
    answer = admin(client, key_hash=db.owner_id(key))
    assert answer.status_code == 409
    assert client.get("/v1/account", headers=bearer(key)).status_code == 200


@pytest.mark.parametrize(
    "body",
    [{}, {"email": "a@b.co", "key_hash": "a" * 64}, {"key_hash": "not-a-hash"}],
)
def test_must_name_exactly_one_target(client, body):
    assert client.post(URL, json=body, headers=bearer(ADMIN)).status_code == 422


def test_they_can_sign_up_again_with_a_fresh_start(client):
    sign_up(client)
    admin(client, email="ada@example.com")
    key = sign_up(client)
    assert client.get("/v1/account", headers=bearer(key)).json()["episodes_used"] == 0
