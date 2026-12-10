"""Invitation codes for public registration.

WHY THIS EXISTS
---------------
The web surface is published through a tunnel, so "anyone holding the link
can sign up" is not a gate at all - it is an open door. A registration must
carry an INVITATION CODE, and the code is what the operator hands to the
people they want to serve.

HOW A CODE IS STORED
--------------------
Only the SHA-256 hash of the code is stored, exactly like a session token.
The database therefore holds no working invitation: somebody who copies the
file still cannot register. The plain code is returned ONCE, at the moment
it is minted, and never again - the operator keeps it.

WHY THE CODES LIVE IN THE DATABASE
----------------------------------
A code that cannot be revoked or counted is not a gate. Each record
carries how many times it may be used, when it expires, and whether it has
been revoked, so a leaked code can be switched off without taking the
service down. The table is deliberately NOT account-scoped: an invitation
belongs to the operator, not to the account that redeems it, and it is
redeemed BEFORE any account exists.

THE OPERATOR PATH
-----------------
Minting happens on the LOCAL surface, which is loopback-only and is never
published through the tunnel. The web surface - the one a stranger can
reach - has no route that mints, lists or revokes anything.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from . import config, db

# The alphabet avoids the characters that are easy to confuse when a code
# is read off a screen and typed back in: no I, O, 0 or 1.
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PREFIX = "MOSAIC"
GROUPS = 3
GROUP_LEN = 4

# A record id, not a secret.
SHARED_ID = "shared"


def normalise(code: str) -> str:
    """Fold a typed code into the exact form that is hashed.

    Dashes, spaces and case are all presentation, so they are removed
    before hashing. "mosaic a1b2-c3d4 e5f6" and "MOSAIC-A1B2-C3D4-E5F6" are
    the same code, and a user who mistypes the grouping still gets in.
    """
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def _hash(code: str) -> str:
    return hashlib.sha256(normalise(code).encode("utf-8")).hexdigest()


def generate_code() -> str:
    """A fresh, human-typeable invitation code."""
    body = "".join(secrets.choice(ALPHABET) for _ in range(GROUPS * GROUP_LEN))
    parts = [body[i:i + GROUP_LEN] for i in range(0, len(body), GROUP_LEN)]
    return "-".join([PREFIX] + parts)


def canonical_ts(value) -> str | None:
    """Normalise a timestamp to the one format the table compares.

    Every timestamp is stored as UTC ISO-8601 with a second of precision,
    so the comparison in the SQL is a plain string comparison and every
    row sorts and compares the same way.
    """
    if value in (None, ""):
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _usable(row: dict | None, now: str) -> bool:
    if not row:
        return False
    if row.get("revoked"):
        return False
    expires_at = row.get("expires_at")
    if expires_at and expires_at <= now:
        return False
    max_uses = row.get("max_uses") or 0
    if max_uses and (row.get("uses") or 0) >= max_uses:
        return False
    return True


def mint(label: str = "", max_uses: int = 1, expires_at: str | None = None,
         expires_in_days: int | None = None) -> dict:
    """Create an invitation and return it WITH the plain code.

    The plain code is returned here and nowhere else - it is never stored
    and never listed again.
    """
    code = generate_code()
    code_hash = _hash(code)
    invite_id = "inv-" + uuid.uuid4().hex[:12]
    if expires_at is None and expires_in_days is not None:
        moment = datetime.now(timezone.utc) + timedelta(days=int(expires_in_days))
        expires_at = moment.isoformat(timespec="seconds")
    expires_at = canonical_ts(expires_at)
    try:
        uses_allowed = max(0, int(max_uses))
    except (TypeError, ValueError):
        uses_allowed = 1
    db.execute(
        "INSERT INTO invitations (id, code_hash, label, max_uses, uses, "
        "expires_at, revoked, created_at) VALUES (?, ?, ?, ?, 0, ?, 0, ?)",
        (invite_id, code_hash, (label or "").strip()[:120], uses_allowed,
         expires_at, db.now_iso()),
    )
    row = db.query_one("SELECT * FROM invitations WHERE id=?", (invite_id,)) or {}
    row["code"] = code
    return row


def check(code: str) -> dict | None:
    """The usable invitation a code names, or None.

    None covers every failure - unknown, revoked, expired, exhausted - so
    a caller cannot tell them apart and probe which codes exist.
    """
    raw = (code or "").strip()
    if not raw:
        return None
    now = db.now_iso()
    row = db.query_one("SELECT * FROM invitations WHERE code_hash=?", (_hash(raw),))
    if row is not None:
        return row if _usable(row, now) else None
    shared = (config.INVITE_CODE or "").strip()
    if shared and hmac.compare_digest(_hash(shared), _hash(raw)):
        return {
            "id": SHARED_ID,
            "label": "shared bootstrap code",
            "max_uses": 0,
            "uses": 0,
            "expires_at": None,
            "revoked": 0,
        }
    return None


def consume(code: str) -> dict | None:
    """Spend one use of an invitation, atomically.

    The UPDATE carries its own guard, so two registrations arriving at the
    same moment cannot both spend the last use of a single-use code.
    """
    row = check(code)
    if row is None:
        return None
    if row.get("id") == SHARED_ID:
        return row
    now = db.now_iso()
    changed = db.execute_affected(
        "UPDATE invitations SET uses = uses + 1, last_used_at = ? "
        "WHERE id = ? AND revoked = 0 AND (max_uses = 0 OR uses < max_uses) "
        "AND (expires_at IS NULL OR expires_at > ?)",
        (now, row["id"], now),
    )
    if not changed:
        return None
    return db.query_one("SELECT * FROM invitations WHERE id=?", (row["id"],))


def refund(invite_id: str) -> None:
    """Give a use back when the account it was meant for was not created.

    Without this, a typo in an email address would burn a single-use
    code and the person would be locked out by their own mistake.
    """
    if not invite_id or invite_id == SHARED_ID:
        return
    db.execute(
        "UPDATE invitations SET uses = CASE WHEN uses > 0 THEN uses - 1 ELSE 0 END, "
        "last_used_at = ? WHERE id = ?",
        (db.now_iso(), invite_id),
    )


def list_all() -> list[dict]:
    """Every invitation record, WITHOUT the hash and WITHOUT the code."""
    return db.query(
        "SELECT id, label, max_uses, uses, expires_at, revoked, created_at, "
        "last_used_at FROM invitations ORDER BY created_at DESC"
    )


def revoke(invite_id: str) -> bool:
    """Switch an invitation off. Returns False when there is no such record."""
    changed = db.execute_affected(
        "UPDATE invitations SET revoked = 1 WHERE id = ?", (invite_id,)
    )
    return bool(changed)
