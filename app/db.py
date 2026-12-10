"""SQLite storage layer for Mosaic Agent Concierge.

One database holds both workspaces and every account. Rows that differ
between the personal and the business workspace carry a `mode` column; rows
that belong to a particular person or business carry an `account_id`.

ACCOUNT SCOPING - HOW IT IS ENFORCED
-------------------------------------
Every table that holds somebody's data is listed in ACCOUNT_SCOPED_TABLES.
A statement that touches one of those tables must name the account, using
the `@account` token:

    db.query("SELECT * FROM projects WHERE account_id=@account AND mode=?",
             (mode,))

The data layer replaces `@account` with the id of the account bound to the
current request (see app/scope.py) and binds it as a parameter. The id
always comes from the bound scope, never from the caller, so a request
cannot ask for somebody else's account by passing a different id.

The important part is what happens when the token is MISSING. The layer
raises a RuntimeError instead of running the statement. A forgotten account
filter therefore fails loudly at the point of the mistake, and cannot
quietly return another account's rows. That is the difference between a
scoping convention and a scoping guarantee.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone

from . import config, scope

_local = threading.local()
_write_lock = threading.Lock()

# --------------------------------------------------------------------------
# Tables that hold account-owned data.
#
# `agents` is deliberately absent: the specialist registry is the product's
# shared catalogue, the same for everybody, and carries no user data. The
# per-account authorisations live in profile_authorised_agents.
#
# `invitations` is deliberately absent too, for a different reason: an
# invitation belongs to the OPERATOR, not to the account that redeems it,
# and it is redeemed before any account exists. It is owner-side
# configuration, like the agent registry.
# --------------------------------------------------------------------------
ACCOUNT_SCOPED_TABLES = {
    "profiles",
    "profile_authorised_agents",
    "profile_shares",
    "projects",
    "tasks",
    "messages",
    "quotes",
    "approvals",
    "audit",
    "memories",
    # The living-agent tables. Each of these holds data that belongs to a
    # person or a business, so each of them is account-scoped by the same
    # guard as the rest. A rating given by one account must never move the
    # ranking another account sees.
    "feedback",
    "unmet_capabilities",
    "agent_scores",
    "agent_revisions",
    "research_jobs",
    "node_registry",
    # The live evidence a request produced: which public source was
    # asked, what it said, and where it can be checked. It is the
    # account's own audit trail of what was looked up on its behalf, so
    # it is scoped exactly like every other account-owned table.
    "live_evidence",
}

# The token that binds a statement to the current account.
ACCOUNT_TOKEN = "@account"

# Finds the tables a statement touches.
_TABLE_RE = re.compile(
    r"\b(?:from|join|into|update)\s+([A-Za-z_][A-Za-z0-9_]*)", re.I
)

TABLE_DDL = [
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT);
    """,
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL,
        email_normalised TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        password_salt TEXT NOT NULL,
        password_iterations INTEGER NOT NULL,
        kind TEXT NOT NULL,                -- individual | business
        display_name TEXT NOT NULL,
        organisation TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        tier TEXT NOT NULL DEFAULT 'free',   -- entitlement level: free | pro
        created_at TEXT NOT NULL,
        last_login_at TEXT,
        updated_at TEXT);                     -- last tier or profile change
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,       -- sha256 of the bearer token
        account_id TEXT NOT NULL,
        csrf_token TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        user_agent TEXT,
        FOREIGN KEY(account_id) REFERENCES accounts(id));
    """,
    """
    CREATE TABLE IF NOT EXISTS agents (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        mode TEXT NOT NULL,                 -- personal | business | both
        source TEXT NOT NULL DEFAULT 'internal',  -- internal | external
        description TEXT NOT NULL,
        capabilities TEXT NOT NULL,         -- comma separated capability tags
        primary_capability TEXT,            -- the agent's main specialty
        combines_costs INTEGER NOT NULL DEFAULT 0,
                                        -- 1 = this agent's quote is a TOTAL
                                        -- of the other agents' costs, not
                                        -- another line item to add to them
        price_model TEXT NOT NULL,          -- subscription | premium_per_task
                                            --   | commission | free
        price_estimate REAL NOT NULL DEFAULT 0,
        lead_time TEXT,                     -- human readable delivery estimate
        trust_score REAL NOT NULL DEFAULT 0.8,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS profiles (
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        display_name TEXT,
        summary TEXT,
        fields TEXT NOT NULL DEFAULT '{}',   -- JSON: preferences etc.
        permission_level INTEGER NOT NULL DEFAULT 2,
        monthly_budget REAL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, mode));
    """,
    """
    CREATE TABLE IF NOT EXISTS profile_authorised_agents (
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        granted_at TEXT NOT NULL,
        PRIMARY KEY (account_id, mode, agent_id));
    """,
    """
    CREATE TABLE IF NOT EXISTS profile_shares (
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        field TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        granted_at TEXT NOT NULL,
        PRIMARY KEY (account_id, mode, field, agent_id));
    """,
    """
    CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        title TEXT NOT NULL,
        goal TEXT NOT NULL,
        intent TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        budget_cap REAL,
        subscription_plan TEXT,              -- which subscription plan covers this work
        subscription_amount REAL,             -- the plan's recurring amount
        subscription_currency TEXT,           -- the currency of that amount
        billing_interval TEXT,                -- month | year
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        title TEXT NOT NULL,
        brief TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        output TEXT,                           -- JSON payload from the agent
        cost REAL NOT NULL DEFAULT 0,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        project_id TEXT,
        task_id TEXT,
        role TEXT NOT NULL,                   -- user | concierge | agent | system
        content TEXT NOT NULL,
        meta TEXT,                            -- JSON
        created_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS quotes (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        price REAL NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'GBP',
        delivery_estimate TEXT,
        available INTEGER NOT NULL DEFAULT 1,
        negotiated INTEGER NOT NULL DEFAULT 0,
        negotiated_price REAL,
        item TEXT,                            -- which option this quote is for
        note TEXT,
        quote_type TEXT,                      -- subscription | plan_estimate
                                            --   | premium_fee
        billing_interval TEXT,                -- month | year
        price_model TEXT,                     -- the quoting agent's price model
        created_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS approvals (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        project_id TEXT,
        task_id TEXT,
        mode TEXT NOT NULL,
        action_class TEXT NOT NULL,
        subject TEXT NOT NULL,
        detail TEXT NOT NULL,
        amount REAL,
        currency TEXT NOT NULL DEFAULT 'GBP',
        level_required INTEGER NOT NULL DEFAULT 5,
        status TEXT NOT NULL DEFAULT 'pending',
        requested_at TEXT NOT NULL,
        decided_at TEXT,
        decided_by TEXT,
        decision_note TEXT);
    """,
    """
    CREATE TABLE IF NOT EXISTS audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        detail TEXT,
        request_id TEXT,
        source TEXT);
    """,
    """
    CREATE TABLE IF NOT EXISTS memories (
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, mode, key));
    """,
    """
    CREATE TABLE IF NOT EXISTS invitations (
        id TEXT PRIMARY KEY,
        code_hash TEXT NOT NULL UNIQUE,
        label TEXT,
        max_uses INTEGER NOT NULL DEFAULT 1,   -- 0 means unlimited
        uses INTEGER NOT NULL DEFAULT 0,
        expires_at TEXT,
        revoked INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        last_used_at TEXT);
    """,
    """
    CREATE TABLE IF NOT EXISTS feedback (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        request_id TEXT,
        rating INTEGER NOT NULL,
        comment TEXT,
        created_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS unmet_capabilities (
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        capability TEXT NOT NULL,
        requests INTEGER NOT NULL DEFAULT 1,
        last_seen TEXT NOT NULL,
        PRIMARY KEY (account_id, mode, capability));
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_scores (
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        score REAL NOT NULL DEFAULT 0.5,
        samples INTEGER NOT NULL DEFAULT 0,
        revision TEXT NOT NULL DEFAULT '0',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, mode, agent_id));
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_revisions (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0,
        note TEXT,
        created_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS research_jobs (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        mode TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        text TEXT,
        model TEXT,
        elapsed_ms INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL);
    """,
    """
    CREATE TABLE IF NOT EXISTS node_registry (
        account_id TEXT NOT NULL,
        node_id TEXT NOT NULL,
        name TEXT,
        api_host TEXT,
        api_port TEXT,
        is_active INTEGER NOT NULL DEFAULT 1,
        has_admin_panel INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'unknown',
        error TEXT,
        capabilities TEXT NOT NULL DEFAULT '[]',
        aim_slots TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, node_id));
    """,
    """
    CREATE TABLE IF NOT EXISTS live_evidence (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        project_id TEXT,
        provider TEXT NOT NULL,
        source TEXT,
        source_url TEXT,
        title TEXT,
        value TEXT,
        detail TEXT,
        retrieved_at TEXT,
        evidence TEXT NOT NULL,
        matched_terms TEXT,
        matched_kinds TEXT,
        matches_product INTEGER,
        created_at TEXT NOT NULL);
    """,
]

# Every statement needs its terminating semicolon: executescript() runs
# the joined text as one script, and two statements without a separator
# between them are a syntax error rather than two statements.
INDEX_DDL = [
    "CREATE INDEX IF NOT EXISTS idx_agents_mode ON agents(mode, enabled);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_account ON sessions(account_id);",
    "CREATE INDEX IF NOT EXISTS idx_projects_mode "
    "ON projects(account_id, mode, updated_at);",
    "CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);",
    "CREATE INDEX IF NOT EXISTS idx_tasks_agent ON tasks(agent_id);",
    "CREATE INDEX IF NOT EXISTS idx_messages_project "
    "ON messages(account_id, project_id, created_at);",
    "CREATE INDEX IF NOT EXISTS idx_quotes_task ON quotes(task_id);",
    "CREATE INDEX IF NOT EXISTS idx_approvals_status "
    "ON approvals(account_id, status, requested_at);",
    "CREATE INDEX IF NOT EXISTS idx_approvals_mode "
    "ON approvals(account_id, mode, status);",
    "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(account_id, ts);",
    "CREATE INDEX IF NOT EXISTS idx_feedback_account "
    "ON feedback(account_id, created_at);",
    "CREATE INDEX IF NOT EXISTS idx_research_jobs_request "
    "ON research_jobs(account_id, request_id);",
    "CREATE INDEX IF NOT EXISTS idx_agent_scores_account "
    "ON agent_scores(account_id, mode);",
    "CREATE INDEX IF NOT EXISTS idx_live_evidence_request "
    "ON live_evidence(account_id, request_id);",
]

SCHEMA = "\n".join(TABLE_DDL + INDEX_DDL)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(config.DB_PATH), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def init_db() -> sqlite3.Connection:
    conn = connect()
    with _write_lock:
        conn.executescript("PRAGMA journal_mode=WAL;")
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executescript("\n".join(INDEX_DDL))
        conn.commit()
    return conn


# --------------------------------------------------------------------------
# Scoping guard
# --------------------------------------------------------------------------

def _tables_in(sql: str) -> set[str]:
    return {m.group(1).lower() for m in _TABLE_RE.finditer(sql)}


def _guard(sql: str) -> None:
    """Refuse a statement that touches account-owned data without an account.

    This is the enforcement point for tenant isolation. A statement naming
    an account-scoped table must contain the `@account` token; without it
    the statement could match rows belonging to any account, so it is
    rejected rather than executed.
    """
    scoped = _tables_in(sql) & ACCOUNT_SCOPED_TABLES
    if not scoped:
        return
    if ACCOUNT_TOKEN not in sql:
        raise RuntimeError(
            "Refusing to run a statement against account-owned table(s) "
            f"{sorted(scoped)} without an account filter. Bind the current "
            f"account with '{ACCOUNT_TOKEN}', e.g. "
            f"'... WHERE account_id={ACCOUNT_TOKEN} ...'."
        )
    if re.search(r"\binsert\b", sql, re.I):
        # An INSERT must also place the account in the column list, not only
        # in the values.
        m = re.search(r"\binto\s+[A-Za-z_][A-Za-z0-9_]*\s*\(([^)]*)\)", sql, re.I)
        cols = {c.strip().strip('"').lower() for c in m.group(1).split(",")} if m else set()
        if "account_id" not in cols:
            raise RuntimeError(
                "Refusing to INSERT into an account-owned table without "
                "listing account_id in the column list."
            )


def _split_params(sql: str) -> list[str]:
    """Split a statement into literal and placeholder segments.

    A `?` inside a quoted string is part of the string, not a parameter
    placeholder, so the scanner skips over quoted sections. Splitting the
    statement this way is what lets the account token be bound as a named
    parameter without corrupting literals.
    """
    segments: list[str] = []
    buf: list[str] = []
    in_quote = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if in_quote:
            buf.append(ch)
            if ch == "'":
                if i + 1 < len(sql) and sql[i + 1] == "'":
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_quote = False
            i += 1
            continue
        if ch == "'":
            in_quote = True
            buf.append(ch)
            i += 1
            continue
        if ch == "?":
            segments.append("".join(buf))
            buf = []
            segments.append("?")
            i += 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return segments


def _compile(sql: str, params, *, fill: bool = True) -> tuple[str, dict, list[str]]:
    """Rewrite `@account` into a bound parameter and name the parameters.

    sqlite3 will not mix positional and named parameters, so when the
    account token is present every `?` is renamed as well. The account id
    comes from the bound scope, never from the caller, so a caller cannot
    ask for somebody else's account by passing a different id.

    Returns the compiled SQL, the bound parameter mapping, and the names of
    the positional parameters in order (the last part is what executemany
    needs to build one row at a time).
    """
    if ACCOUNT_TOKEN not in sql:
        return sql, (tuple(params) if fill else {}), []

    account = scope.current().account_id
    named: dict = {}
    order: list[str] = []
    positional = iter(params)

    # Split on the account token first, then rename the `?` placeholders in
    # each piece, so the two never interfere.
    pieces = sql.split(ACCOUNT_TOKEN)
    compiled_pieces: list[str] = []
    for piece in pieces:
        out: list[str] = []
        for segment in _split_params(piece):
            if segment == "?":
                name = f"p{len(order)}"
                order.append(name)
                if fill:
                    named[name] = next(positional)
                out.append(f":{name}")
            else:
                out.append(segment)
        compiled_pieces.append("".join(out))

    result = [compiled_pieces[0]]
    for i in range(1, len(compiled_pieces)):
        name = f"account{i - 1}"
        named[name] = account
        result.append(f":{name}" + compiled_pieces[i])
    return "".join(result), named, order


# --------------------------------------------------------------------------
# Query helpers
# --------------------------------------------------------------------------

def query(sql, params=()) -> list[dict]:
    _guard(sql)
    compiled, bound, _ = _compile(sql, params)
    return [dict(r) for r in connect().execute(compiled, bound).fetchall()]


def query_one(sql, params=()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


# ------------------------------------------------------------------
# Live evidence
# ------------------------------------------------------------------

def record_live_evidence(request_id: str, project_id: str | None,
                         findings: list[dict]) -> int:
    """Store the live findings a request published.

    One row per finding, so a reader can look up WHAT was said, by
    WHOM, and WHERE to check it, long after the answer was delivered.
    Only the live classes are stored: a demonstration value is not
    evidence and has no source to point at.

    The row belongs to the account bound to the current scope, so the
    write can never land in another account's trail.
    """
    import uuid as _uuid

    written = 0
    now = now_iso()
    for finding in findings or []:
        if not isinstance(finding, dict):
            continue
        evidence = str(finding.get("evidence") or "")
        if evidence not in ("live", "live_context"):
            continue
        url = finding.get("source_url") or finding.get("url") or ""
        execute(
            """
            INSERT INTO live_evidence (id, account_id, request_id, project_id,
                                       provider, source, source_url, title,
                                       value, detail, retrieved_at, evidence,
                                       matched_terms, matched_kinds,
                                       matches_product, created_at)
            VALUES (?, @account, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "le_" + _uuid.uuid4().hex[:12],
                request_id,
                project_id,
                str(finding.get("provider") or "unknown"),
                finding.get("source") or "",
                url,
                finding.get("title") or "",
                finding.get("value") or "",
                finding.get("detail") or "",
                finding.get("retrieved_at") or now,
                evidence,
                json.dumps(list(finding.get("matched_terms") or [])),
                json.dumps(list(finding.get("matched_kinds") or [])),
                (None if finding.get("matches_product") is None
                 else (1 if finding.get("matches_product") else 0)),
                now,
            ),
        )
        written += 1
    return written


def live_evidence_for(request_id: str) -> list[dict]:
    """The live evidence stored for one request, for THIS account only.

    The "why it matched" columns are stored as JSON text and are returned
    as the LISTS they are, so a caller does not have to know the storage
    format. `matches_product` is None when the finding was not
    term-matched at all, which is not the same as False.
    """
    rows = query(
        "SELECT * FROM live_evidence WHERE account_id=@account AND request_id=? "
        "ORDER BY created_at, rowid",
        (request_id,),
    )
    for row in rows:
        for column in ("matched_terms", "matched_kinds"):
            raw = row.get(column)
            if isinstance(raw, str):
                try:
                    row[column] = json.loads(raw)
                except (ValueError, TypeError):
                    row[column] = []
            elif raw is None:
                row[column] = []
        if row.get("matches_product") is not None:
            row["matches_product"] = bool(row["matches_product"])
        # The stored row and the published finding carry the SAME
        # fields. The column is called `source_url`, but every client
        # reads `url`, so a stored finding would reach the reader with
        # a dead link - the one field that lets them CHECK the claim.
        row["url"] = row.get("source_url") or ""
        row["source"] = row.get("source") or row.get("provider") or ""
    return rows


def execute(sql, params=()) -> int:
    _guard(sql)
    compiled, bound, _ = _compile(sql, params)
    conn = connect()
    with _write_lock:
        cur = conn.execute(compiled, bound)
        conn.commit()
        return cur.lastrowid


def execute_affected(sql, params=()) -> int:
    """Run a statement and report how many rows it changed.

    `execute` returns the rowid of the last insert, which says nothing
    about an UPDATE. A guarded UPDATE ("... WHERE uses < max_uses") needs
    the row COUNT to know whether it took effect, and that count is what
    makes spending the last use of a single-use code atomic.
    """
    _guard(sql)
    compiled, bound, _ = _compile(sql, params)
    conn = connect()
    with _write_lock:
        cur = conn.execute(compiled, bound)
        conn.commit()
        return cur.rowcount


def executemany(sql, seq):
    _guard(sql)
    rows = list(seq)
    if not rows:
        return
    if ACCOUNT_TOKEN not in sql:
        conn = connect()
        with _write_lock:
            conn.executemany(sql, rows)
            conn.commit()
        return
    compiled, bound, order = _compile(sql, (), fill=False)
    payload = []
    for row in rows:
        item = dict(bound)
        if len(row) != len(order):
            raise ValueError(
                f"executemany row has {len(row)} values but the statement "
                f"takes {len(order)}."
            )
        for name, value in zip(order, row):
            item[name] = value
        payload.append(item)
    conn = connect()
    with _write_lock:
        conn.executemany(compiled, payload)
        conn.commit()


def scalar(sql, params=(), default=0):
    row = query_one(sql, params)
    if not row:
        return default
    value = list(row.values())[0]
    return default if value is None else value


def close_db() -> None:
    """Close this thread's handle. Windows keeps a WAL database locked while
    the handle is open, so a test harness that wants to delete the data
    directory must call this first."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            _local.conn = None


# --------------------------------------------------------------------------
# Migrations
# --------------------------------------------------------------------------

def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an older database up to the current schema.

    Two shapes of change are needed:

      - a table gains a column (projects, tasks, messages, quotes,
        approvals, audit). SQLite can add a column, so the existing rows
        are kept and stamped with the local account.

      - a table's PRIMARY KEY gains the account (profiles,
        profile_authorised_agents, profile_shares). SQLite cannot alter a
        primary key, so the table is rebuilt: the new table is created,
        the rows are copied with the local account id, and the old table is
        dropped.

    The rows that already exist belong to the person running the service on
    this machine, so they are attributed to the local account. That keeps
    the existing install's history intact and visible to its owner.
    """
    local = scope.LOCAL_ACCOUNT_ID

    # -- tables that merely gain a column --------------------------------
    for table in ("projects", "tasks", "messages", "quotes", "approvals", "audit"):
        cols = _columns(conn, table)
        if cols and "account_id" not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN account_id TEXT NOT NULL "
                f"DEFAULT '{local}'"
            )

    # -- pricing metadata on an older install ----------------------------
    #
    # A project learns which subscription plan covers it, and a quote learns
    # what KIND of money it is. Both are additive columns, so the rows
    # that already exist are kept and simply carry the default.
    additive = {
        "live_evidence": [
            ("matched_terms", "TEXT"),
            ("matched_kinds", "TEXT"),
            ("matches_product", "INTEGER"),
        ],
        "projects": [
            ("subscription_plan", "TEXT"),
            ("subscription_amount", "REAL"),
            ("subscription_currency", "TEXT"),
            ("billing_interval", "TEXT"),
        ],
        "quotes": [
            ("quote_type", "TEXT"),
            ("billing_interval", "TEXT"),
            ("price_model", "TEXT"),
        ],
    }
    for table, columns in additive.items():
        existing = _columns(conn, table)
        if not existing:
            continue
        for column, kind in columns:
            if column not in existing:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {kind}"
                )

    # -- the account's entitlement level --------------------------------
    #
    # The level decides which capabilities an account may use: the core
    # panel is always available, and the paid node calls and the longer
    # research note are the paid capabilities. It is a COLUMN on the
    # account, not a client-side flag, because the API is the only thing
    # that may grant a capability.
    account_cols = _columns(conn, "accounts")
    if account_cols and "tier" not in account_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN tier TEXT NOT NULL DEFAULT 'free'"
        )
    conn.execute("UPDATE accounts SET tier='free' WHERE tier IS NULL")
    if "updated_at" not in account_cols:
        # When an operator moves an account between the tiers, the time of
        # that decision is worth keeping. It is a nullable column so the
        # rows that already exist keep their own created_at.
        conn.execute("ALTER TABLE accounts ADD COLUMN updated_at TEXT")

    # -- the launch: nothing is charged ---------------------------------
    #
    # A project records the amount its subscription plan covers. While the
    # launch is on NOTHING is charged, so a stored amount from before the
    # launch is a list price that is not being collected. Leaving it there
    # would publish a figure the account is never billed, so it is brought
    # back to zero. Switching charging on later restores the catalogue
    # amount for new projects.
    if config.LAUNCH_FREE:
        conn.execute(
            "UPDATE projects SET subscription_amount=0 "
            "WHERE subscription_amount IS NOT NULL AND subscription_amount<>0"
        )

    # -- the project keeps the id of its research job ---------------------
    #
    # The research note is produced OFF the request path by the local
    # model, so the project has to remember WHICH request to poll for.
    project_cols = _columns(conn, "projects")
    if project_cols and "research_request_id" not in project_cols:
        conn.execute(
            "ALTER TABLE projects ADD COLUMN research_request_id TEXT"
        )

    # -- tables whose primary key gains the account ----------------------
    rebuilds = [
        (
            "profiles",
            """
            CREATE TABLE profiles_new (
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                display_name TEXT,
                summary TEXT,
                fields TEXT NOT NULL DEFAULT '{}',
                permission_level INTEGER NOT NULL DEFAULT 2,
                monthly_budget REAL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (account_id, mode))
            """,
            "SELECT ?, mode, display_name, summary, fields, permission_level, "
            "monthly_budget, updated_at FROM profiles",
        ),
        (
            "profile_authorised_agents",
            """
            CREATE TABLE profile_authorised_agents_new (
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                granted_at TEXT NOT NULL,
                PRIMARY KEY (account_id, mode, agent_id))
            """,
            "SELECT ?, mode, agent_id, granted_at FROM profile_authorised_agents",
        ),
        (
            "profile_shares",
            """
            CREATE TABLE profile_shares_new (
                account_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                field TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                granted_at TEXT NOT NULL,
                PRIMARY KEY (account_id, mode, field, agent_id))
            """,
            "SELECT ?, mode, field, agent_id, granted_at FROM profile_shares",
        ),
    ]
    for table, create_sql, select_sql in rebuilds:
        cols = _columns(conn, table)
        if not cols or "account_id" in cols:
            continue
        conn.execute(f"DROP TABLE IF EXISTS {table}_new")
        conn.execute(create_sql)
        conn.execute(f"INSERT INTO {table}_new {select_sql}", (local,))
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")

    # -- memories: migrate the old key-encoded memory rows ---------------
    rows = conn.execute(
        "SELECT key, value FROM meta WHERE key LIKE 'memory:%'"
    ).fetchall()
    for row in rows:
        parts = row[0].split(":", 2)
        if len(parts) != 3:
            continue
        _, mode, key = parts
        conn.execute(
            "INSERT OR IGNORE INTO memories (account_id, mode, key, value, "
            "updated_at) VALUES (?,?,?,?,?)",
            (local, mode, key, row[1], now_iso()),
        )

    # -- the live evidence table ----------------------------------------
    #
    # An older install does not have it. The statement is idempotent, so
    # it can be run on every start without harm, and the rows that are
    # already there are kept.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS live_evidence (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            project_id TEXT,
            provider TEXT NOT NULL,
            source TEXT,
            source_url TEXT,
            title TEXT,
            value TEXT,
            detail TEXT,
            retrieved_at TEXT,
            evidence TEXT NOT NULL,
            created_at TEXT NOT NULL)
        """
    )

    # -- the live evidence table: the third state ------------------------
    #
    # "matches_product" has THREE states: 1 (the product was named), 0
    # (it was not - only the place was named) and NULL (the finding was
    # not term-matched at all, so the question does not apply).
    #
    # A NOT NULL column cannot hold the third one, so a table created
    # with NOT NULL is rebuilt. The rows are copied across unchanged.
    _le_cols = _columns(conn, "live_evidence")
    if _le_cols and "matches_product" in _le_cols:
        _notnull = conn.execute(
            "SELECT COUNT(*) FROM pragma_table_info('live_evidence') "
            "WHERE name='matches_product' AND \"notnull\"=1"
        ).fetchone()[0]
        if _notnull:
            conn.execute("DROP TABLE IF EXISTS live_evidence_new")
            conn.execute(
                """
                CREATE TABLE live_evidence_new (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    project_id TEXT,
                    provider TEXT NOT NULL,
                    source TEXT,
                    source_url TEXT,
                    title TEXT,
                    value TEXT,
                    detail TEXT,
                    retrieved_at TEXT,
                    evidence TEXT NOT NULL,
                    matched_terms TEXT,
                    matched_kinds TEXT,
                    matches_product INTEGER,
                    created_at TEXT NOT NULL)
                """
            )
            conn.execute(
                "INSERT INTO live_evidence_new (id, account_id, request_id, "
                "project_id, provider, source, source_url, title, value, "
                "detail, retrieved_at, evidence, matched_terms, "
                "matched_kinds, matches_product, created_at) "
                "SELECT id, account_id, request_id, project_id, provider, "
                "source, source_url, title, value, detail, retrieved_at, "
                "evidence, matched_terms, matched_kinds, matches_product, "
                "created_at FROM live_evidence"
            )
            conn.execute("DROP TABLE live_evidence")
            conn.execute("ALTER TABLE live_evidence_new RENAME TO live_evidence")

    # -- the local account row -------------------------------------------
    conn.execute(
        "INSERT OR IGNORE INTO accounts (id, email, email_normalised, "
        "password_hash, password_salt, password_iterations, kind, "
        "display_name, organisation, status, tier, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            local,
            "owner@local.invalid",
            "owner@local.invalid",
            # Not a real hash: bytes.fromhex() fails on it, so
            # verify_password() always returns False. The local account owns
            # the machine's existing data but can never be signed into.
            "!local-account-not-loginable!",
            "!local!",
            1,
            "local",
            "Local workspace",
            None,
            # 'active' so that the local scope resolves; the unloginable
            # password is what stops it being signed into.
            "active",
            # The person running the service on this machine owns the
            # whole product, so the local account is on the Pro tier.
            "pro",
            now_iso(),
        ),
    )
    conn.execute(
        "UPDATE accounts SET tier='pro' WHERE id=? AND tier<>'pro'",
        (local,),
    )
