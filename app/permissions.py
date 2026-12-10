"""The human approval and control centre: the permission gate.

The rule the product makes: the Concierge prepares and negotiates, it never
executes. Anything that would spend money, place an order, send a message,
sign something or book a paid item is turned into an APPROVAL REQUEST and
the run stops there until a human decides.

The gate lives in the dispatcher, not in a prompt, and it is decided by the
ACTION CLASS of the action - not by the agent that produced it. An agent
cannot raise its own authority by asking nicely.

Levels are read from the user's profile. Level 5 is not a wider grant than
level 4: it is the clause that stays in force at every level, so a class
listed in ALWAYS_GATED is gated whatever the profile says.
"""
from __future__ import annotations

from . import config, db


def required_level(action_class: str) -> int:
    """The permission level at which this action class may execute directly."""
    return config.ACTION_LEVELS.get(action_class, 5)


def is_always_gated(action_class: str) -> bool:
    return required_level(action_class) >= 5


def decide(mode: str, action_class: str, permission_level: int) -> dict:
    """Decide what the Concierge may do with an action.

    The gate answers three separate questions, and collapsing them into one
    "allowed" flag is what makes a permission system ambiguous:

      may_prepare     may the Concierge produce the proposal at all?
      needs_approval  must a human decide before the real-world action?
      allowed         may it happen with no question asked?

    Level 1 ("research and recommend") may_prepare is False for anything
    that would commit the user to something, so the Concierge reports
    findings and proposes nothing.

    A DRAFT action (an order, a booking, an email) is the PREPARATION, and
    preparing it is exactly what level 2 means. It still needs an approval
    request, because the real-world action is carried out by the owner.

    Returns a dict with may_prepare, needs_approval, allowed, owner_only,
    reason and level_required.
    """
    level = int(permission_level or 1)
    needed = required_level(action_class)

    if action_class in config.OWNER_ACTION_CLASSES:
        return {
            "may_prepare": level >= config.PREPARE_LEVEL,
            "needs_approval": True,
            "allowed": False,
            "owner_only": True,
            "reason": (
                f"'{action_class}' is an owner action. The Concierge prepares "
                f"the draft and the owner carries it out, at every permission "
                f"level."
                + ("" if level >= config.PREPARE_LEVEL else
                   f" At level {level} the Concierge only researches and "
                   f"recommends.")
            ),
            "level_required": needed,
        }

    if is_always_gated(action_class):
        return {
            "may_prepare": level >= config.PREPARE_LEVEL,
            "needs_approval": True,
            "allowed": False,
            "owner_only": True,
            "reason": (
                f"'{action_class}' is a high-risk action. It always requires "
                f"explicit approval, at every permission level including "
                f"level {level}."
                + ("" if level >= config.PREPARE_LEVEL else
                   f" At level {level} the Concierge only researches and "
                   f"recommends.")
            ),
            "level_required": needed,
        }

    if action_class in config.AUTO_EXECUTABLE_CLASSES:
        if level >= needed:
            return {
                "may_prepare": True,
                "needs_approval": False,
                "allowed": True,
                "owner_only": False,
                "reason": (
                    f"'{action_class}' may be handled directly at permission "
                    f"level {level} (level {needed} or above)."
                ),
                "level_required": needed,
            }
        return {
            "may_prepare": True,
            "needs_approval": True,
            "allowed": False,
            "owner_only": False,
            "reason": (
                f"'{action_class}' needs permission level {needed}; this "
                f"workspace is at level {level}. Preparing it for your "
                f"approval instead."
            ),
            "level_required": needed,
        }

    # Research and comparison actions. They are what the Concierge is for,
    # and they commit the user to nothing.
    return {
        "may_prepare": True,
        "needs_approval": False,
        "allowed": True,
        "owner_only": False,
        "reason": (
            f"'{action_class}' is permitted at permission level {level}."
        ),
        "level_required": needed,
    }


def create_request(
    mode: str,
    action_class: str,
    subject: str,
    detail: str,
    project_id: str | None = None,
    task_id: str | None = None,
    amount: float | None = None,
    currency: str = config.CURRENCY,
) -> dict:
    """Persist an approval request and return the row."""
    import uuid

    profile = db.query_one(
        "SELECT permission_level FROM profiles "
        "WHERE account_id=@account AND mode=?", (mode,)
    )
    level = (profile or {}).get("permission_level") or 2
    gate = decide(mode, action_class, level)
    approval_id = f"apr_{uuid.uuid4().hex[:12]}"
    db.execute(
        """
        INSERT INTO approvals (id, account_id, project_id, task_id, mode, action_class,
                               subject, detail, amount, currency, level_required, status,
                               requested_at)
        VALUES (?, @account, ?,?,?,?,?,?,?,?,?, 'pending', ?)
        """,
        (approval_id, project_id, task_id, mode, action_class, subject, detail,
         amount, currency, gate["level_required"], db.now_iso()),
    )
    db.execute(
        """
        INSERT INTO audit (account_id, ts, actor, action, detail, request_id, source)
        VALUES (@account, ?,?,?,?,?,?)
        """,
        (db.now_iso(), "concierge", "approval.requested",
         f"{action_class}: {subject}", approval_id, "service"),
    )
    return get_request(approval_id)


def get_request(approval_id: str) -> dict | None:
    return db.query_one(
        "SELECT * FROM approvals WHERE account_id=@account AND id=?", (approval_id,)
    )


def list_requests(mode: str | None = None, status: str | None = None) -> list[dict]:
    sql = "SELECT * FROM approvals WHERE account_id=@account"
    params: list = []
    if mode in ("personal", "business"):
        sql += " AND mode=?"
        params.append(mode)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY (status='pending') DESC, requested_at DESC"
    return db.query(sql, tuple(params))


def decide_request(approval_id: str, decision: str, decided_by: str = "owner",
                   note: str = "") -> dict:
    """Record a human decision on an approval request.

    'approve' means the owner takes the action themselves, or authorises a
    human to do it. The concierge does NOT carry it out - there is no code
    path that executes an approved request, because the product's promise is
    that it never executes.

    The accepted decision words are 'approve'/'reject'. The past-tense forms
    'approved'/'declined' and 'rejected' are accepted too, because a language
    model driving this tool writes the past tense more often than the
    imperative, and rejecting a well-formed decision over a word is a poor
    trade. Both spellings normalise to the same two internal statuses.
    """
    row = get_request(approval_id)
    if row is None:
        raise KeyError(f"No approval request with id {approval_id}.")
    if row["status"] != "pending":
        raise ValueError(
            f"Approval {approval_id} was already {row['status']}; only a "
            f"pending request can be decided."
        )
    decision = (decision or "").strip().lower()
    synonyms = {
        "approve": "approve", "approved": "approve", "accept": "approve",
        "accepted": "approve", "yes": "approve", "allow": "approve",
        "reject": "reject", "rejected": "reject", "decline": "reject",
        "declined": "reject", "no": "reject", "deny": "reject",
        "denied": "reject",
    }
    if decision not in synonyms:
        raise ValueError(
            "Decision must be 'approve' or 'reject' (also accepted: "
            "'approved'/'declined')."
        )
    decision = synonyms[decision]

    status = "approved" if decision == "approve" else "rejected"
    db.execute(
        """
        UPDATE approvals SET status=?, decided_at=?, decided_by=?, decision_note=?
        WHERE account_id=@account AND id=?
        """,
        (status, db.now_iso(), decided_by, note, approval_id),
    )
    db.execute(
        """
        INSERT INTO audit (account_id, ts, actor, action, detail, request_id, source)
        VALUES (@account, ?,?,?,?,?,?)
        """,
        (db.now_iso(), decided_by, f"approval.{status}",
         f"{row['action_class']}: {row['subject']}", approval_id, "service"),
    )
    return get_request(approval_id)


def pending_count(mode: str | None = None) -> int:
    if mode in ("personal", "business"):
        return db.scalar(
            "SELECT COUNT(*) FROM approvals "
            "WHERE account_id=@account AND status='pending' AND mode=?", (mode,)
        )
    return db.scalar(
        "SELECT COUNT(*) FROM approvals "
        "WHERE account_id=@account AND status='pending'"
    )


def audit(ts: str, actor: str, action: str, detail: str = "",
          request_id: str | None = None, source: str = "service") -> None:
    db.execute(
        """
        INSERT INTO audit (account_id, ts, actor, action, detail, request_id, source)
        VALUES (@account, ?,?,?,?,?,?)
        """,
        (ts, actor, action, detail, request_id, source),
    )
