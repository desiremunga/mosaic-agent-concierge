"""The bounded learning loop: feedback in, reviewable revisions out.

WHAT THIS IS
------------
A user rates an answer. The rating is stored with the account and the
workspace it belongs to, and a background loop turns those ratings into
two visible things:

  1. a per-specialist score for that account, and
  2. a REVISION - a small, bounded, recorded change to how that
     specialist is RANKED for that account.

WHAT THIS IS NOT
----------------
It is not self-modification. Nothing here edits source code, rewrites a
shared prompt, or changes a registry row that other accounts share. The
only effect of a revision is a ranking bonus for ONE account in ONE
workspace, computed from that account's own ratings - and it disappears
when the feedback rows are deleted. The loop is also not continuous
inference: it runs on a timer, over stored feedback, with no model in
the path.

WHY IT IS ACCOUNT AND WORKSPACE SCOPED
---------------------------------------
A rating is about a person's work, in a workspace of theirs. If it were
global, a business's ratings would change what an individual is shown,
and vice versa. The tables are account-scoped, so the data layer refuses
a query that reads them without an account.

THE ROADMAP SIGNAL
------------------
A capability nobody can serve yet is recorded with a count and a
timestamp. That is the honest answer to "what should be built next":
not a guess, but what people actually asked for and could not get.
"""
from __future__ import annotations

import threading
import uuid

from . import config, db, scope

# The loop's own state. It lives in the process, not the database: it
# describes THIS running service, and there is exactly one of them.
_state: dict = {
    "running": False,
    "last_run_at": None,
    "runs": 0,
    "revisions": 0,
    "interval_s": config.LEARNING_INTERVAL_S,
}
_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop = threading.Event()

# A score needs at least this many ratings before it is allowed to
# change anything. One rating is an opinion, not a signal.
MIN_SAMPLES = 2

# How far a score has to move before a revision is recorded. Without
# this the loop would write a revision on every single rating and the
# revision list would become noise.
REVISION_DELTA = 0.05


# ----------------------------------------------------------------------
# Feedback
# ----------------------------------------------------------------------

def record_feedback(agent_id: str, rating: int, mode: str,
                    request_id: str | None = None,
                    comment: str = "") -> dict:
    """Store one rating against one specialist."""
    try:
        rating = int(rating)
    except (TypeError, ValueError):
        raise ValueError("The rating must be a whole number from 1 to 5.")
    if rating < 1 or rating > 5:
        raise ValueError("The rating must be a whole number from 1 to 5.")
    agent_id = (agent_id or "").strip()[:120]
    if not agent_id:
        raise ValueError("Which specialist is this rating about?")
    mode = mode if mode in config.MODES else "personal"
    comment = (comment or "").strip()[:600]
    request_id = (request_id or "").strip()[:64] or None
    feedback_id = "fb_" + uuid.uuid4().hex[:12]
    db.execute(
        """
        INSERT INTO feedback (id, account_id, mode, agent_id, request_id,
                              rating, comment, created_at)
        VALUES (?, @account, ?, ?, ?, ?, ?, ?)
        """,
        (feedback_id, mode, agent_id, request_id, rating, comment,
         db.now_iso()),
    )
    return {
        "id": feedback_id,
        "agent_id": agent_id,
        "mode": mode,
        "request_id": request_id,
        "rating": rating,
        "comment": comment,
    }


def list_feedback(limit: int = 100) -> list[dict]:
    """This account's feedback, newest first."""
    limit = max(1, min(int(limit or 100), 500))
    return db.query(
        "SELECT id, agent_id, mode, request_id, rating, comment, created_at "
        "FROM feedback WHERE account_id=@account "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (limit,),
    )


# ----------------------------------------------------------------------
# The roadmap signal
# ----------------------------------------------------------------------

def record_unmet(capability: str, mode: str) -> None:
    """Count a capability that could not be served."""
    capability = (capability or "").strip().lower()[:80]
    if not capability:
        return
    mode = mode if mode in config.MODES else "personal"
    db.execute(
        """
        INSERT INTO unmet_capabilities (account_id, mode, capability,
                                       requests, last_seen)
        VALUES (@account, ?, ?, 1, ?)
        ON CONFLICT(account_id, mode, capability) DO UPDATE SET
            requests = requests + 1,
            last_seen = excluded.last_seen
        """,
        (mode, capability, db.now_iso()),
    )


def unmet_items(limit: int = 100) -> list[dict]:
    """What people asked for that the product could not serve yet."""
    limit = max(1, min(int(limit or 100), 500))
    return db.query(
        "SELECT capability, mode, requests, last_seen "
        "FROM unmet_capabilities WHERE account_id=@account "
        "ORDER BY requests DESC, capability ASC LIMIT ?",
        (limit,),
    )


# ----------------------------------------------------------------------
# Scores and revisions
# ----------------------------------------------------------------------

def ranking_bonus(mode: str, agent_id: str) -> float:
    """How much this account's own ratings lift (or lower) a specialist.

    Bounded to [-1, +1] and derived only from the current account's
    feedback. A specialist nobody has rated gets no bonus.
    """
    if scope.current_or_none() is None:
        return 0.0
    row = db.query_one(
        "SELECT score FROM agent_scores WHERE account_id=@account "
        "AND mode=? AND agent_id=?",
        (mode, agent_id),
    )
    if not row:
        return 0.0
    try:
        score = float(row["score"])
    except (TypeError, ValueError):
        return 0.0
    return round((score - 0.5) * 2.0, 3)


def recompute() -> int:
    """Recompute the scores for the current account. Returns revisions made."""
    rows = db.query(
        "SELECT mode, agent_id, rating FROM feedback WHERE account_id=@account"
    )
    buckets: dict[tuple[str, str], list[float]] = {}
    for row in rows:
        buckets.setdefault((row["mode"], row["agent_id"]), []).append(
            float(row["rating"])
        )

    revisions = 0
    for (mode, agent_id), ratings in buckets.items():
        samples = len(ratings)
        if samples < MIN_SAMPLES:
            continue
        score = round((sum(ratings) / samples) / 5.0, 4)
        existing = db.query_one(
            "SELECT score, samples, revision FROM agent_scores "
            "WHERE account_id=@account AND mode=? AND agent_id=?",
            (mode, agent_id),
        )
        if existing is None:
            db.execute(
                """
                INSERT INTO agent_scores (account_id, mode, agent_id, score,
                                          samples, revision, updated_at)
                VALUES (@account, ?, ?, ?, ?, ?, ?)
                """,
                (mode, agent_id, score, samples, "0", db.now_iso()),
            )
            continue

        try:
            previous = float(existing.get("score"))
        except (TypeError, ValueError):
            previous = score
        try:
            revision = int(existing.get("revision") or 0)
        except (TypeError, ValueError):
            revision = 0

        moved = abs(score - previous) >= REVISION_DELTA
        if moved:
            revision += 1
            direction = "raised" if score > previous else "lowered"
            note = (
                f"Rating for {agent_id} moved the score from {previous:.2f} to "
                f"{score:.2f} on {samples} rating(s), so its rank in the "
                f"{mode} workspace was {direction} by "
                f"{abs(round((score - previous) * 2.0, 3)):.2f}."
            )
            db.execute(
                """
                INSERT INTO agent_revisions (id, account_id, mode, agent_id,
                                             revision, note, created_at)
                VALUES (?, @account, ?, ?, ?, ?, ?)
                """,
                ("rev_" + uuid.uuid4().hex[:12], mode, agent_id,
                 str(revision), note, db.now_iso()),
            )
            revisions += 1

        db.execute(
            """
            UPDATE agent_scores SET score=?, samples=?, revision=?,
                   updated_at=?
            WHERE account_id=@account AND mode=? AND agent_id=?
            """,
            (score, samples, str(revision), db.now_iso(), mode, agent_id),
        )
    return revisions


# ----------------------------------------------------------------------
# The loop itself
# ----------------------------------------------------------------------

def _tier_of(account_id: str) -> str:
    row = db.query_one("SELECT tier FROM accounts WHERE id=?", (account_id,))
    tier = (row or {}).get("tier") or config.TIER_FREE
    return tier if tier in config.TIERS else config.TIER_FREE


def run_once() -> int:
    """One pass over every account. Returns the revisions recorded."""
    total = 0
    accounts = db.query(
        "SELECT id, kind FROM accounts WHERE status='active'"
    )
    for row in accounts:
        token = scope.set_scope(
            row["id"], row.get("kind") or "individual",
            _tier_of(row["id"]),
        )
        try:
            total += recompute()
        except Exception:
            pass
        finally:
            scope.reset_scope(token)
    with _lock:
        _state["runs"] = int(_state["runs"]) + 1
        _state["last_run_at"] = db.now_iso()
        _state["revisions"] = int(_state["revisions"]) + total
    return total


def _loop_body() -> None:
    while not _stop.is_set():
        try:
            run_once()
        except Exception:
            pass
        _stop.wait(max(5, int(_state["interval_s"])))


def start() -> bool:
    """Start the background loop. Returns True if it was started now."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _state["running"] = True
        _state["interval_s"] = config.LEARNING_INTERVAL_S
        _thread = threading.Thread(target=_loop_body, name="ac-learning",
                                   daemon=True)
        _thread.start()
        return True


def stop() -> None:
    global _thread
    _stop.set()
    with _lock:
        _state["running"] = False
        _thread = None


def status() -> dict:
    with _lock:
        return dict(_state)


# ----------------------------------------------------------------------
# What the API publishes
# ----------------------------------------------------------------------

def pending_view() -> list[dict]:
    """Ratings that exist but have not yet reached the scoring threshold.

    A score needs MIN_SAMPLES ratings before it is allowed to change any
    ranking. Until then there is nothing to publish in agent_scores - but
    the ratings were given, and hiding them would make the panel say
    "no feedback" when the user has just given some. So they are reported
    here, plainly marked as not yet counted.
    """
    rows = db.query(
        "SELECT mode, agent_id, COUNT(*) AS samples, AVG(rating) AS average "
        "FROM feedback WHERE account_id=@account "
        "GROUP BY mode, agent_id"
    )
    pending = []
    for row in rows:
        samples = int(row["samples"] or 0)
        if samples >= MIN_SAMPLES:
            continue
        try:
            average = float(row["average"] or 0.0)
        except (TypeError, ValueError):
            average = 0.0
        pending.append({
            "agent_id": row["agent_id"],
            "mode": row["mode"],
            "samples": samples,
            "average_rating": round(average, 2),
            "needed": MIN_SAMPLES,
        })
    pending.sort(key=lambda item: (item["mode"], item["agent_id"]))
    return pending


def learning_view() -> dict:
    """The learning panel's payload."""
    agent_rows = db.query(
        "SELECT agent_id, mode, score, samples, revision, updated_at "
        "FROM agent_scores WHERE account_id=@account "
        "ORDER BY updated_at DESC, agent_id ASC"
    )
    revisions = db.query(
        "SELECT id, agent_id, mode, revision, note, created_at "
        "FROM agent_revisions WHERE account_id=@account "
        "ORDER BY created_at DESC, id DESC LIMIT 50"
    )
    pending = pending_view()
    return {
        "loop": status(),
        "pending": pending,
        "min_samples": MIN_SAMPLES,
        "agents": [
            {
                "agent_id": row["agent_id"],
                "mode": row["mode"],
                "score": float(row["score"] or 0.0),
                "samples": int(row["samples"] or 0),
                "revision": str(row["revision"] or "0"),
                "updated_at": row["updated_at"],
            }
            for row in agent_rows
        ],
        "revisions": [
            {
                "id": row["id"],
                "agent_id": row["agent_id"],
                "mode": row["mode"],
                "revision": int(row["revision"] or 0),
                "note": row["note"],
                "created_at": row["created_at"],
            }
            for row in revisions
        ],
        "notice": (
            "Revisions are small, recorded ranking changes for this "
            "account and workspace, based on the ratings you gave. "
            "Nothing is rewritten automatically and nothing is shared "
            "with other accounts."
        ),
        "pending_notice": (
            "These ratings have been recorded but are not counted yet: "
            "a score needs {n} ratings before it can change any ranking. "
            "Until then they are shown but do not move anything."
        ).format(n=MIN_SAMPLES),
    }
