"""Remove verification/probe residue from the live Concierge database.

The live acceptance, MCP, public and live-Mosaic verifiers register real
accounts against the running API, because that is the only honest way to
prove registration, sign-in, workspace isolation and approval gating end to
end. Those probe accounts are not wanted in the operator's own database, so
this script removes them afterwards.

Rules (deliberately narrow, so real user data is never touched):

* Accounts whose e-mail matches a known probe pattern are deleted together
  with every row that is scoped to that account.
* For the reserved ``local`` account only, duplicate projects - the same
  (mode, title) created more than once by repeated verification runs - are
  pruned down to the most recent one. The real account's own history is
  never modified.

Usage::

    .venv/Scripts/python.exe scripts/cleanup_probe_data.py            # clean
    .venv/Scripts/python.exe scripts/cleanup_probe_data.py --dry-run  # report
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "concierge.sqlite3")

# E-mail local parts used by the verification suites.
PROBE_EMAIL = re.compile(
    r"^(probe|probe2|invited|nocode|verify|test)[-.]?[^@]*@example\.com$", re.I
)

# ``.invalid`` is reserved by RFC 2606 and can never be a registrable
# domain, so an account at one of these is a probe by definition - no
# real person can hold one. The reserved operator account lives at
# ``local.invalid``, which is a DIFFERENT domain and is therefore not
# matched here.
PROBE_INVALID_EMAIL = re.compile(
    r"^(probe|browser|diag|typo|final)[-._]?[^@]*@probe\.invalid$", re.I
)

PROBE_ACCOUNT_IDS = {"ac-verify"}

SCOPED_TABLES = [
    "profiles", "profile_authorised_agents", "profile_shares", "projects",
    "tasks", "messages", "quotes", "approvals", "audit", "memories",
    "feedback", "unmet_capabilities", "agent_scores", "agent_revisions",
    "research_jobs", "node_registry", "live_evidence",
]


def existing_tables(con: sqlite3.Connection) -> set[str]:
    """The tables actually present.

    A cleanup script that crashes on a table it expects but cannot find is
    worse than one that quietly skips it: the residue it was written to
    remove would stay behind AND the operator would see a traceback.
    """
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row["name"] for row in rows}


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def probe_accounts(con: sqlite3.Connection) -> list[str]:
    ids = []
    for row in con.execute("SELECT id, email_normalised FROM accounts"):
        email = (row["email_normalised"] or "").lower()
        if (row["id"] in PROBE_ACCOUNT_IDS
                or PROBE_EMAIL.match(email)
                or PROBE_INVALID_EMAIL.match(email)):
            ids.append(row["id"])
    return ids


def delete_account(con: sqlite3.Connection, account_id: str, counts: dict) -> None:
    present = existing_tables(con)
    for table in SCOPED_TABLES:
        if table not in present:
            continue
        cur = con.execute(f"DELETE FROM {table} WHERE account_id=?", (account_id,))
        if cur.rowcount:
            counts[table] = counts.get(table, 0) + cur.rowcount
    if "sessions" in present:
        cur = con.execute("DELETE FROM sessions WHERE account_id=?", (account_id,))
        if cur.rowcount:
            counts["sessions"] = counts.get("sessions", 0) + cur.rowcount
    con.execute("DELETE FROM accounts WHERE id=?", (account_id,))


def prune_local_duplicates(con: sqlite3.Connection, counts: dict) -> int:
    """Keep only the newest project per (mode, title) for the local account."""
    removed = 0
    has_evidence = "live_evidence" in existing_tables(con)
    groups = con.execute(
        "SELECT mode, title FROM projects WHERE account_id='local' "
        "GROUP BY mode, title HAVING COUNT(*) > 1"
    ).fetchall()
    for group in groups:
        keep = con.execute(
            "SELECT id FROM projects WHERE account_id='local' AND mode=? AND title=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (group["mode"], group["title"]),
        ).fetchone()["id"]
        others = con.execute(
            "SELECT id FROM projects WHERE account_id='local' AND mode=? AND title=? AND id<>?",
            (group["mode"], group["title"], keep),
        ).fetchall()
        for row in others:
            pid = row["id"]
            proj = con.execute(
                "SELECT research_request_id FROM projects WHERE id=?", (pid,)
            ).fetchone()
            tasks = [t["id"] for t in con.execute(
                "SELECT id FROM tasks WHERE project_id=?", (pid,))]
            for tid in tasks:
                con.execute("DELETE FROM messages WHERE task_id=?", (tid,))
                con.execute("DELETE FROM quotes WHERE task_id=?", (tid,))
                con.execute("DELETE FROM approvals WHERE task_id=?", (tid,))
            con.execute("DELETE FROM messages WHERE project_id=?", (pid,))
            con.execute("DELETE FROM quotes WHERE project_id=?", (pid,))
            con.execute("DELETE FROM approvals WHERE project_id=?", (pid,))
            if proj and proj["research_request_id"]:
                con.execute("DELETE FROM research_jobs WHERE request_id=?",
                            (proj["research_request_id"],))
                # The live evidence rows are keyed by the request id too, so a
                # pruned verifier project must not leave its evidence behind.
                if has_evidence:
                    con.execute("DELETE FROM live_evidence WHERE request_id=?",
                                (proj["research_request_id"],))
            con.execute("DELETE FROM tasks WHERE project_id=?", (pid,))
            con.execute("DELETE FROM projects WHERE id=?", (pid,))
            removed += 1
    if removed:
        counts["local_duplicate_projects"] = removed
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db", default=DB_PATH)
    args = parser.parse_args()

    if not os.path.exists(args.db):
        print(f"database not found: {args.db}")
        return 1

    con = connect(args.db)
    counts: dict = {}
    try:
        victims = probe_accounts(con)
        print(f"probe accounts: {len(victims)}")
        for victim in victims:
            email = con.execute(
                "SELECT email_normalised FROM accounts WHERE id=?", (victim,)
            ).fetchone()
            label = email[0] if email else victim
            print(f"  - {label} ({victim})")
        if args.dry_run:
            print("dry run - nothing deleted")
            return 0
        for victim in victims:
            delete_account(con, victim, counts)
        prune_local_duplicates(con, counts)
        con.commit()
    finally:
        con.close()

    print("removed:", counts or "nothing")
    return 0


if __name__ == "__main__":
    sys.exit(main())
