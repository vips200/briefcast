"""Store the web API's briefing jobs in SQLite (Python's built-in sqlite3).

Each function opens its own short-lived connection. That keeps things simple
and safe across threads: the web server and the background worker never share
a connection object.

The database file (settings.database_path) and its folder are created on first use.
"""

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime

from briefcast.config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    -- sha256 of the caller's bearer token, so we never store the token itself
    owner            TEXT NOT NULL,
    idempotency_key  TEXT,
    status           TEXT NOT NULL,     -- queued / running / done / failed
    request          TEXT NOT NULL,     -- the POST body, as JSON
    script           TEXT,              -- the finished script, as JSON
    duration_seconds REAL,
    audio_path       TEXT,
    error            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    -- One job per (caller, Idempotency-Key). SQLite allows many NULLs here,
    -- so requests without the header never clash.
    UNIQUE (owner, idempotency_key)
)
"""

# Emails from the landing page's waitlist form. One row per address: signing
# up twice keeps the first row (and its date).
WAITLIST_SCHEMA = """
CREATE TABLE IF NOT EXISTS waitlist (
    email      TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
)
"""


# Billing state per caller (owner = sha256 of their API key, as in jobs).
# Only callers who started a Stripe checkout get a row; no row = free plan.
ACCOUNTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    owner               TEXT PRIMARY KEY,
    stripe_customer     TEXT UNIQUE,
    stripe_subscription TEXT,
    -- Stripe's subscription status: active, trialing, past_due, canceled...
    subscription_status TEXT,
    updated_at          TEXT NOT NULL
)
"""

# API keys from self-serve sign-up (keys in BRIEFCAST_API_KEYS aren't here).
# owner is the sha256 of the key, so the key itself is never stored. The feed
# token can't be recomputed without the key, so its hash is kept for lookups.
# Revoking clears email_key, which frees that address for a new sign-up.
API_KEYS_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    owner           TEXT PRIMARY KEY,
    email           TEXT NOT NULL,
    -- the address with Gmail dots and +tags removed: one key per real inbox
    email_key       TEXT UNIQUE,
    feed_token_hash TEXT UNIQUE,
    created_at      TEXT NOT NULL,
    revoked_at      TEXT
)
"""

# Stripe webhook events already handled. Stripe may send one twice.
STRIPE_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS stripe_events (
    id          TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
)
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def owner_id(api_key: str) -> str:
    """A stable id for a caller that doesn't reveal their token."""
    return hashlib.sha256(api_key.encode()).hexdigest()


def connect() -> sqlite3.Connection:
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.database_path)
    conn.row_factory = sqlite3.Row  # rows act like dicts: row["status"]
    return conn


def init() -> None:
    with closing(connect()) as conn, conn:
        # WAL ("write-ahead log") mode is what Litestream copies from (see
        # litestream.yml). It's saved in the file, so setting it once is enough.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(SCHEMA)
        conn.execute(WAITLIST_SCHEMA)
        conn.execute(ACCOUNTS_SCHEMA)
        conn.execute(API_KEYS_SCHEMA)
        conn.execute(STRIPE_EVENTS_SCHEMA)


def _to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    job = dict(row)
    job["request"] = json.loads(job["request"])
    job["script"] = json.loads(job["script"]) if job["script"] else None
    return job


def create_job(owner: str, request: dict, idempotency_key: str | None = None) -> tuple[dict, bool]:
    """Insert a queued job. Returns (job, created).

    If this owner already used idempotency_key, nothing is inserted and the
    existing job comes back with created=False.
    """
    job_id = uuid.uuid4().hex
    now = _now()
    try:
        with closing(connect()) as conn, conn:
            conn.execute(
                "INSERT INTO jobs (id, owner, idempotency_key, status, request, created_at,"
                " updated_at) VALUES (?, ?, ?, 'queued', ?, ?, ?)",
                (job_id, owner, idempotency_key, json.dumps(request), now, now),
            )
    except sqlite3.IntegrityError:
        # The UNIQUE constraint caught a repeat. Checking first and inserting
        # second would leave a gap where two identical requests both get in.
        return find_by_idempotency_key(owner, idempotency_key), False
    return get_job(job_id), True


def get_job(job_id: str, owner: str | None = None) -> dict | None:
    """Fetch a job by id. With owner, only return it if that caller created it."""
    sql, params = "SELECT * FROM jobs WHERE id = ?", [job_id]
    if owner is not None:
        sql += " AND owner = ?"
        params.append(owner)
    with closing(connect()) as conn:
        return _to_dict(conn.execute(sql, params).fetchone())


def find_by_idempotency_key(owner: str, key: str) -> dict | None:
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE owner = ? AND idempotency_key = ?", (owner, key)
        ).fetchone()
    return _to_dict(row)


def job_times_since(owner: str, since: str) -> list[str]:
    """created_at of this owner's jobs created at or after `since`, oldest first.

    Used for the rate limit. Timestamps are all ISO strings in UTC, so
    comparing them as text gives the right order.
    """
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT created_at FROM jobs WHERE owner = ? AND created_at >= ? ORDER BY created_at",
            (owner, since),
        ).fetchall()
    return [r["created_at"] for r in rows]


def update_job(job_id: str, **fields) -> None:
    """Set some columns, e.g. update_job(id, status="done", duration_seconds=12.3)."""
    if "script" in fields and fields["script"] is not None:
        fields["script"] = json.dumps(fields["script"], ensure_ascii=False)
    fields["updated_at"] = _now()
    # Column names come from our own code, never from the request, so
    # building this part of the SQL with an f-string is safe.
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with closing(connect()) as conn, conn:
        conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", [*fields.values(), job_id])


def fail_interrupted_jobs() -> list[str]:
    """Mark jobs left "running" by a previous server process as failed.

    A job can only be running inside a live server, so at startup any
    "running" row is a leftover from a crash or restart. Returns their ids.
    """
    with closing(connect()) as conn, conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE status = 'running'")]
        conn.execute(
            "UPDATE jobs SET status = 'failed', error = ?, updated_at = ? WHERE status = 'running'",
            ("The server restarted while this job was running.", _now()),
        )
    return ids


def queued_job_ids() -> list[str]:
    """Jobs still waiting their turn, oldest first."""
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at, rowid"
        )
        return [r["id"] for r in rows]


def delete_old_inputs(before: str) -> int:
    """Blank the text people sent in finished jobs created before `before`.

    Keeps the rest of the request, since job_view shows its mode and minutes.
    Every request has at least one input, so an empty list means already done.
    Unfinished jobs are skipped: they still need their inputs. Returns how
    many jobs changed.
    """
    with closing(connect()) as conn, conn:
        # Otherwise SQLite only marks the old text as free space in the file.
        conn.execute("PRAGMA secure_delete = ON")
        cursor = conn.execute(
            "UPDATE jobs SET request = json_set(request, '$.inputs', json('[]'),"
            " '$.focus', NULL, '$.webhook_url', NULL)"
            " WHERE created_at < ? AND status IN ('done', 'failed')"
            " AND json_array_length(request, '$.inputs') > 0",
            (before,),
        )
    return cursor.rowcount


def add_to_waitlist(email: str) -> bool:
    """Save a waitlist signup. Returns False if the email was already on it."""
    with closing(connect()) as conn, conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO waitlist (email, created_at) VALUES (?, ?)", (email, _now())
        )
    return cursor.rowcount == 1


def waitlist_count_since(since: str) -> int:
    """How many new signups arrived at or after `since` (for the rate limit)."""
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM waitlist WHERE created_at >= ?", (since,)
        ).fetchone()
    return row[0]


# --- Self-serve API keys ------------------------------------------------------


def add_api_key(owner: str, email: str, email_key: str, feed_token_hash: str) -> bool:
    """Save a new key. Returns False if this email already has one.

    The UNIQUE constraint decides, so two sign-ups at once can't both get in.
    """
    try:
        with closing(connect()) as conn, conn:
            conn.execute(
                "INSERT INTO api_keys (owner, email, email_key, feed_token_hash, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (owner, email, email_key, feed_token_hash, _now()),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def api_key_is_active(owner: str) -> bool:
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT 1 FROM api_keys WHERE owner = ? AND revoked_at IS NULL", (owner,)
        ).fetchone()
    return row is not None


def revoke_api_key(email_key: str) -> bool:
    """Turn off the key for this address and free the address. False if there's none."""
    with closing(connect()) as conn, conn:
        cursor = conn.execute(
            "UPDATE api_keys SET revoked_at = ?, email_key = NULL WHERE email_key = ?",
            (_now(), email_key),
        )
    return cursor.rowcount == 1


def revoke_owner(owner: str) -> None:
    """Turn off this caller's key right away. Safe to run twice."""
    with closing(connect()) as conn, conn:
        conn.execute(
            "UPDATE api_keys SET revoked_at = COALESCE(revoked_at, ?), email_key = NULL"
            " WHERE owner = ?",
            (_now(), owner),
        )


def api_key_rows() -> list[dict]:
    """Every sign-up's owner and email, revoked ones too."""
    with closing(connect()) as conn:
        return [dict(r) for r in conn.execute("SELECT owner, email FROM api_keys")]


def waitlist_emails() -> list[str]:
    with closing(connect()) as conn:
        return [r["email"] for r in conn.execute("SELECT email FROM waitlist")]


def jobs_of(owner: str) -> list[dict]:
    """This caller's job ids and statuses."""
    with closing(connect()) as conn:
        rows = conn.execute("SELECT id, status FROM jobs WHERE owner = ?", (owner,))
        return [dict(r) for r in rows]


def delete_queued_jobs(owner: str) -> None:
    """The worker skips a job whose row is gone, so these will never start."""
    with closing(connect()) as conn, conn:
        conn.execute("DELETE FROM jobs WHERE owner = ? AND status = 'queued'", (owner,))


def delete_owner_rows(owner: str) -> None:
    """Remove this caller from every table. All or nothing: it's one transaction."""
    with closing(connect()) as conn, conn:
        conn.execute("PRAGMA secure_delete = ON")  # overwrite, don't just mark as free
        for table in ("jobs", "accounts", "api_keys"):
            # Table names come from the line above, never from a request.
            conn.execute(f"DELETE FROM {table} WHERE owner = ?", (owner,))


def delete_from_waitlist(emails: list[str]) -> None:
    with closing(connect()) as conn, conn:
        conn.execute("PRAGMA secure_delete = ON")
        conn.executemany("DELETE FROM waitlist WHERE email = ?", [(e,) for e in emails])


def signups_since(since: str) -> int:
    """How many keys were handed out at or after `since` (for the sign-up limit)."""
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM api_keys WHERE created_at >= ?", (since,)
        ).fetchone()
    return row[0]


def owner_for_feed_token_hash(token_hash: str) -> str | None:
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT owner FROM api_keys WHERE feed_token_hash = ? AND revoked_at IS NULL",
            (token_hash,),
        ).fetchone()
    return row["owner"] if row else None


def set_feed_token_hash(owner: str, token_hash: str) -> None:
    """Record a rotated feed token. Does nothing for keys from BRIEFCAST_API_KEYS."""
    with closing(connect()) as conn, conn:
        conn.execute("UPDATE api_keys SET feed_token_hash = ? WHERE owner = ?", (token_hash, owner))


# --- Billing -----------------------------------------------------------------


def episode_count(owner: str) -> int:
    """Episodes this caller has used up: done jobs plus ones queued or running.

    Failed jobs don't count. Counting queued ones stops someone on their last
    free episode from queueing ten at once.
    """
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE owner = ? AND status IN ('done', 'queued', 'running')",
            (owner,),
        ).fetchone()
    return row[0]


def jobs_since(since: str, excluding: set[str]) -> int:
    """All callers' jobs since `since`, for the daily limit.

    Failed jobs count here (unlike episode_count): they still cost Gemini calls.
    """
    marks = ", ".join("?" for _ in excluding)
    with closing(connect()) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE created_at >= ? AND owner NOT IN ({marks})",
            (since, *excluding),
        ).fetchone()
    return row[0]


def get_account(owner: str) -> dict | None:
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM accounts WHERE owner = ?", (owner,)).fetchone()
    return dict(row) if row else None


def owner_for_customer(customer_id: str) -> str | None:
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT owner FROM accounts WHERE stripe_customer = ?", (customer_id,)
        ).fetchone()
    return row["owner"] if row else None


def save_account(owner: str, **fields) -> None:
    """Create or update a caller's billing row, e.g. save_account(o, subscription_status="active")."""
    fields["updated_at"] = _now()
    names = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    # Column names come from our own code (billing.py), never from a request.
    updates = ", ".join(f"{name} = excluded.{name}" for name in fields)
    with closing(connect()) as conn, conn:
        conn.execute(
            f"INSERT INTO accounts (owner, {names}) VALUES (?, {marks})"
            f" ON CONFLICT (owner) DO UPDATE SET {updates}",
            [owner, *fields.values()],
        )


def stripe_event_seen(event_id: str) -> bool:
    with closing(connect()) as conn:
        row = conn.execute("SELECT 1 FROM stripe_events WHERE id = ?", (event_id,)).fetchone()
    return row is not None


def remember_stripe_event(event_id: str) -> None:
    """Record an event once it's fully handled (so a failure lets Stripe's retry through)."""
    with closing(connect()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO stripe_events (id, received_at) VALUES (?, ?)",
            (event_id, _now()),
        )
