"""Self-serve sign-up: an email address gets its own API key at once.

The key is shown once and never stored. We keep its sha256 (the "owner", the
same id jobs, billing and feeds use), so a sign-up key works everywhere a key
from BRIEFCAST_API_KEYS does. A plain hash is safe here because the key is 32
random bytes: there's no list of likely values to try, as there is with passwords.
"""

import ipaddress
import secrets
import threading
import time

from fastapi import Request

from briefcast import db, feed
from briefcast.config import settings

KEY_PREFIX = "bc_"
DAY_SECONDS = 86_400

# What the landing page tells people to run. --scope user keeps the key in
# their private Claude Code settings: --scope project would write it into a
# file that gets committed.
SETUP_COMMAND = (
    "claude mcp add briefcast --scope user --env BRIEFCAST_API_KEY={key} -- uvx briefcast-mcp"
)


def setup_command(api_key: str) -> str:
    return SETUP_COMMAND.format(key=api_key)


def email_key(email: str) -> str:
    """The address used to check for repeats: one key per real inbox.

    "ada+1@x.com" reaches the same inbox as "ada@x.com" on most providers, and
    Gmail also ignores dots, so those don't earn a second free key.
    """
    name, _, domain = email.strip().lower().rpartition("@")
    name = name.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        name, domain = name.replace(".", ""), "gmail.com"
    return f"{name}@{domain}"


def create_key(email: str) -> str | None:
    """Make and save a key for this email. None if the email already has one."""
    api_key = KEY_PREFIX + secrets.token_urlsafe(32)
    feed_hash = feed.token_hash(feed.token_for(api_key))
    saved = db.add_api_key(db.owner_id(api_key), email, email_key(email), feed_hash)
    return api_key if saved else None


# --- Per-IP limit ------------------------------------------------------------
# In memory, like the feed's rate limit: no IP address is ever stored, and with
# one Cloud Run instance that's enough. A restart resets the counts, which is
# why signup_limit_per_hour (counted in the database) is the real backstop.

_attempts: dict[str, list[float]] = {}
_attempts_lock = threading.Lock()


def client_ip(request: Request) -> str:
    """The caller's address, grouped to a /64 for IPv6 (one home gets a whole /64).

    On Cloud Run the connection comes from Google's proxy, which appends the
    real address to X-Forwarded-For. Anything before that was sent by the
    caller and can be faked, so only the last entry counts.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    raw = forwarded.rsplit(",", 1)[-1].strip() or (request.client.host if request.client else "")
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return raw or "unknown"
    if address.version == 6:
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def allow_ip(ip: str) -> bool:
    """Record a sign-up attempt; False if this address is over its daily limit."""
    now = time.monotonic()
    with _attempts_lock:
        # Sign-ups are rare, so sweeping everything each time is cheap, and it
        # keeps this dict from growing forever.
        for known in list(_attempts):
            _attempts[known] = [t for t in _attempts[known] if now - t < DAY_SECONDS]
            if not _attempts[known]:
                del _attempts[known]
        times = _attempts.setdefault(ip, [])
        if len(times) >= settings.signup_limit_per_ip_per_day:
            return False
        times.append(now)
        return True
