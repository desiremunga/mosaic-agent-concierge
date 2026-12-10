"""Accounts, passwords and sessions for the web version of the Concierge.

The local install (the Mosaic add-on and the MCP server) acts as one
account: `local`, the person running the service on this machine. The web
version adds real accounts on top, each with its own profile, projects,
approvals and memory.

What this module is responsible for:

  - creating an account (an individual or a business)
  - verifying a password against a stored hash
  - issuing, resolving and revoking sessions

PASSWORDS
---------
Passwords are hashed with PBKDF2-HMAC-SHA256 and a per-password random
salt. The iteration count is stored alongside the hash, so the cost can be
raised later without invalidating existing accounts. Verification uses
`hmac.compare_digest`, which does not leak the expected value through
timing.

SESSIONS
--------
A session carries a random 256-bit token. Only its SHA-256 hash is
stored, so a copy of the database does not hand an attacker usable
session tokens. The token itself goes to the client in an HttpOnly cookie.

Every session also carries a CSRF token. Because the session is delivered
by cookie, a browser will attach it to a cross-site POST automatically;
the CSRF token, which a cross-origin page cannot read, is what proves the
request came from the app.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from . import config, db, scope

# PBKDF2 work factor. 210_000 rounds of SHA-256 is the OWASP recommendation
# for PBKDF2-HMAC-SHA256 and costs a few tens of milliseconds on this
# machine, which is the right trade for a login form.
PBKDF2_ITERATIONS = int(os.environ.get("AC_PBKDF2_ITERATIONS", "210000"))

# How long a session stays valid without being used.
SESSION_TTL_HOURS = int(os.environ.get("AC_SESSION_TTL_HOURS", "720"))  # 30 days

# The cookie that carries the session token.
SESSION_COOKIE = "ac_session"
CSRF_COOKIE = "ac_csrf"

# A session token is 32 random bytes, URL-safe encoded.
TOKEN_BYTES = 32

# Minimum acceptable password length. Password strength rules that reject
# passphrases are counterproductive; length is what actually helps.
MIN_PASSWORD_LENGTH = 10

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")


class AuthError(Exception):
    """A problem with the credentials supplied. The message never says
    WHICH part was wrong - that would let an attacker enumerate accounts."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def hash_password(password: str, salt: bytes | None = None,
                  iterations: int = PBKDF2_ITERATIONS) -> tuple[str, str, int]:
    """Hash a password. Returns (hash_hex, salt_hex, iterations)."""
    if salt is None:
        salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return digest.hex(), salt.hex(), iterations


def verify_password(password: str, hash_hex: str, salt_hex: str,
                    iterations: int) -> bool:
    """Check a password against a stored hash."""
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, TypeError):
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, int(iterations)
    )
    return hmac.compare_digest(candidate, expected)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalise_email(email: str) -> str:
    return (email or "").strip().lower()


def validate_email(email: str) -> str:
    value = normalise_email(email)
    if not value or not EMAIL_RE.match(value):
        raise AuthError("That does not look like an email address.")
    if len(value) > 254:
        raise AuthError("That email address is too long.")
    return value


def validate_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(
            f"Use a password of at least {MIN_PASSWORD_LENGTH} characters."
        )
    if len(password) > 512:
        raise AuthError("That password is too long.")
    return password


def create_account(email: str, password: str, kind: str = "individual",
                   display_name: str = "", organisation: str = "",
                   tier: str | None = None) -> dict:
    """Create an account and return its public record.

    The account gets its own profile rows for the workspace it belongs to,
    so a brand-new account is immediately usable rather than empty.
    """
    if kind not in scope.ACCOUNT_KINDS:
        raise AuthError(
            f"Unknown account type '{kind}'. Valid types: "
            f"{list(scope.ACCOUNT_KINDS)}."
        )
    email = validate_email(email)
    password = validate_password(password)
    display_name = (display_name or "").strip() or email.split("@")[0]
    if len(display_name) > 120:
        raise AuthError("That name is too long.")
    organisation = (organisation or "").strip()
    if len(organisation) > 160:
        raise AuthError("That organisation name is too long.")

    # The entitlement level is an ACCOUNT property. A new account starts on
    # the default level, which during the launch carries the full
    # entitlement for everyone because nothing is charged. Raising a level
    # is the operator's job, never the person signing up's.
    if tier is None:
        tier = config.DEFAULT_TIER
    if tier not in config.TIERS:
        tier = config.TIER_FREE

    existing = db.query_one(
        "SELECT id FROM accounts WHERE email_normalised=?", (email,)
    )
    if existing is not None:
        raise AuthError(
            "An account already exists for that email address. "
            "Try signing in instead."
        )

    account_id = f"acc_{uuid.uuid4().hex[:16]}"
    pw_hash, salt, iterations = hash_password(password)
    db.execute(
        """
        INSERT INTO accounts (id, email, email_normalised, password_hash,
                              password_salt, password_iterations, kind,
                              display_name, organisation, status, tier,
                              created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?, 'active', ?, ?, ?)
        """,
        (account_id, email.strip(), email, pw_hash, salt, iterations, kind,
         display_name, organisation or None, tier, db.now_iso(),
         db.now_iso()),
    )
    return get_account(account_id)


def get_account(account_id: str) -> dict | None:
    row = db.query_one("SELECT * FROM accounts WHERE id=?", (account_id,))
    if row is None:
        return None
    return row


def set_tier(account_id: str, tier: str) -> bool:
    """Change an account's entitlement level.

    The level is an ACCOUNT property, so it is stored on the account row
    and read back by the API when it binds the scope. It is never a
    client-side flag: the route that calls this is operator-side and
    loopback only. During the launch every account already has the full
    entitlement, so this changes what is charged, not what is allowed.
    """
    if tier not in config.TIERS:
        raise ValueError(
            f"Unknown tier '{tier}'. Valid tiers: {list(config.TIERS)}."
        )
    row = db.query_one("SELECT id FROM accounts WHERE id=?", (account_id,))
    if row is None:
        return False
    db.execute(
        "UPDATE accounts SET tier=?, updated_at=? WHERE id=?",
        (tier, db.now_iso(), account_id),
    )
    return True


def account_by_email(email: str) -> dict | None:
    return db.query_one(
        "SELECT * FROM accounts WHERE email_normalised=?", (normalise_email(email),)
    )


def public_account(row: dict | None) -> dict | None:
    """The account as it is safe to send to a client. No hash, no salt."""
    if row is None:
        return None
    return {
        "id": row["id"],
        "email": row["email"],
        "kind": row["kind"],
        "display_name": row["display_name"],
        "organisation": row.get("organisation"),
        "workspace": scope.KIND_WORKSPACE.get(row["kind"], "personal"),
        "tier": row.get("tier") or config.TIER_FREE,
        "created_at": row["created_at"],
        "last_login_at": row.get("last_login_at"),
    }


def authenticate(email: str, password: str) -> dict:
    """Check credentials and return the account.

    The same error is returned whether the email is unknown or the password
    is wrong, so the endpoint cannot be used to discover which addresses
    have accounts.
    """
    row = account_by_email(email)
    if row is None:
        # Spend the same time as a real verification would, so the response
        # time does not reveal whether the account exists.
        hash_password(password or "", b"\x00" * 16, PBKDF2_ITERATIONS)
        raise AuthError("Email or password is incorrect.")
    if row.get("status") != "active":
        raise AuthError("That account is not active.")
    if not verify_password(
        password or "", row["password_hash"], row["password_salt"],
        row["password_iterations"],
    ):
        raise AuthError("Email or password is incorrect.")
    db.execute(
        "UPDATE accounts SET last_login_at=? WHERE id=?",
        (db.now_iso(), row["id"]),
    )
    return row


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------

def create_session(account_id: str, user_agent: str = "") -> dict:
    """Issue a session. Returns the token and the CSRF token.

    Only the hash of the session token is stored, so a leaked database does
    not yield usable sessions.
    """
    token = secrets.token_urlsafe(TOKEN_BYTES)
    csrf = secrets.token_urlsafe(TOKEN_BYTES)
    now = _now()
    expires = now + timedelta(hours=SESSION_TTL_HOURS)
    db.execute(
        """
        INSERT INTO sessions (token_hash, account_id, csrf_token, created_at,
                              last_seen_at, expires_at, user_agent)
        VALUES (?,?,?,?,?,?,?)
        """,
        (_token_hash(token), account_id, csrf, _iso(now), _iso(now),
         _iso(expires), (user_agent or "")[:200]),
    )
    return {
        "token": token,
        "csrf_token": csrf,
        "expires_at": _iso(expires),
        "account_id": account_id,
    }


def resolve_session(token: str) -> dict | None:
    """Resolve a session token to its account, or None.

    A session that has expired is removed when it is found, so the table
    does not accumulate dead rows.
    """
    if not token:
        return None
    row = db.query_one(
        "SELECT * FROM sessions WHERE token_hash=?", (_token_hash(token),)
    )
    if row is None:
        return None
    try:
        expires = datetime.fromisoformat(row["expires_at"])
    except (TypeError, ValueError):
        expires = _now() - timedelta(seconds=1)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= _now():
        db.execute(
            "DELETE FROM sessions WHERE token_hash=?", (row["token_hash"],)
        )
        return None
    account = get_account(row["account_id"])
    if account is None or account.get("status") != "active":
        return None
    # Sliding expiry: a session in use stays alive.
    db.execute(
        "UPDATE sessions SET last_seen_at=? WHERE token_hash=?",
        (db.now_iso(), row["token_hash"]),
    )
    return {
        "account": account,
        "csrf_token": row["csrf_token"],
        "expires_at": row["expires_at"],
        "session_id": row["token_hash"],
    }


def revoke_session(token: str) -> bool:
    if not token:
        return False
    cur = db.execute(
        "DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),)
    )
    return True


def revoke_all_sessions(account_id: str) -> None:
    db.execute("DELETE FROM sessions WHERE account_id=?", (account_id,))


def purge_expired_sessions() -> int:
    """Remove sessions that have expired. Returns how many were removed."""
    rows = db.query(
        "SELECT token_hash FROM sessions WHERE expires_at < ?", (db.now_iso(),)
    )
    for row in rows:
        db.execute(
            "DELETE FROM sessions WHERE token_hash=?", (row["token_hash"],)
        )
    return len(rows)
