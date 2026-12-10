"""The Concierge's orchestration layer.

This module implements the seven core capabilities of the product:

  1 Intent understanding      -> app.intent
  2 Context and memory        -> app.profile, this module's context store
  3 Agent discovery           -> app.agents.discover
  4 Task orchestration        -> plan_tasks / run_task
  5 Negotiation               -> negotiate
  6 Permission management     -> app.permissions
  7 Results management        -> synthesise

The critical property, and the reason this is one module rather than seven:
THE CONCIERGE RETAINS RESPONSIBILITY FOR THE OVERALL TASK. The specialists
work independently and return findings; the Concierge decides what to do
next, asks a specialist to try again when it is stuck, and produces one
coherent result. Nothing here hands the user's request to a single agent and
walks away.
"""
from __future__ import annotations

import json
import re
import uuid

from . import (agents, config, db, intent, learning, live, llm, permissions, profile, scope)

# --------------------------------------------------------------------------
# 2. Context and memory
# --------------------------------------------------------------------------

_DESTINATION_PATTERNS = (
    r"\bto\s+([A-Z][A-Za-zÀ-ÿ'’-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'’-]+)?)",
    r"\bin\s+([A-Z][A-Za-zÀ-ÿ'’-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'’-]+)?)\b",
    r"\bvisit(?:ing)?\s+([A-Z][A-Za-zÀ-ÿ'’-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'’-]+)?)",
)

_DATES_PATTERN = (
    r"\b(?:in|on|from|during)?\s*((?:january|february|march|april|may|june|july|"
    r"august|september|october|november|december)\s+\d{1,2}(?:st|nd|rd|th)?"
    r"(?:\s*[-–]\s*\d{4})?)\b",
    r"\b(\d{1,2}\s+(?:january|february|march|april|may|june|july|august|"
    r"september|october|november|december)(?:\s+\d{4})?)\b",
    r"\b(two weeks|a fortnight|one week|3 days|three days|next month)\b",
)

_BUDGET_PATTERN = (
    r"[£$€]\s?(\d[\d,]*(?:\.\d+)?)\s*(k\b|thousand|m\b|million)?",
    r"\b(?:budget|under|below|around|max(?:imum)?|up to)\s+(\d[\d,]*(?:\.\d+)?)\s*(k\b|thousand)?",
)

_ITEM_PATTERN = (
    r"\b(?:buy|get|order|purchase|find|compare|shop(?:ping)? for)\s+(?:a|an|the)?\s*"
    r"([a-z][a-z0-9'’\- ]{2,40}?)(?:\s+for\b|\s+under\b|[.,?!]|$)"
)


def extract_context(text: str) -> dict:
    """Pull the request's own parameters out of the free-text request.

    This is the request's parameters, not the user's profile. The two are
    kept apart on purpose: the request's parameters are what the task is
    ABOUT, and the profile is what the user PREFERS.
    """
    ctx: dict = {}
    raw = (text or "").strip()

    for pattern in _DESTINATION_PATTERNS:
        m = re.search(pattern, raw)
        if m:
            candidate = m.group(1).strip()
            # Guard against picking up "I want to" fragments.
            if candidate.lower() not in ("i", "we", "my", "the", "a", "an"):
                ctx["destination"] = candidate
                break

    for pattern in _DATES_PATTERN:
        m = re.search(pattern, raw, re.I)
        if m:
            ctx["travel_dates"] = m.group(1).strip()
            break

    for pattern in _BUDGET_PATTERN:
        m = re.search(pattern, raw, re.I)
        if m:
            amount = float(m.group(1).replace(",", ""))
            suffix = (m.group(2) or "").lower()
            if suffix.startswith("k") or suffix == "thousand":
                amount *= 1000
            elif suffix.startswith("m") or suffix == "million":
                amount *= 1_000_000
            ctx["budget_ceiling"] = amount
            break

    m = re.search(_ITEM_PATTERN, raw, re.I)
    if m:
        item = m.group(1).strip()
        if item and item.lower() not in ("me", "it", "some", "one"):
            ctx["item"] = item
    return ctx


def remember(mode: str, key: str, value) -> None:
    """Store a small durable fact about the user's workspace.

    One row per fact. The key encodes the workspace, so a personal fact is
    never recalled into a business project.
    """
    db.execute(
        "INSERT INTO memories (account_id, mode, key, value, updated_at) "
        "VALUES (@account, ?,?,?,?) "
        "ON CONFLICT(account_id, mode, key) DO UPDATE SET "
        "value=excluded.value, updated_at=excluded.updated_at",
        (mode, key, json.dumps(value, ensure_ascii=False), db.now_iso()),
    )


def recall(mode: str) -> dict:
    """Recall every durable fact for a workspace.

    The row stores the fact's VALUE directly, so it is returned as-is. (An
    earlier version stored a dict and returned the dict, which meant a
    recalled fact came back as {"last_request": {"last_request": ...}}.)
    """
    rows = db.query(
        "SELECT key, value FROM memories WHERE account_id=@account AND mode=?",
        (mode,),
    )
    out: dict = {}
    for r in rows:
        field = r["key"]
        try:
            out[field] = json.loads(r["value"])
        except (TypeError, ValueError):
            out[field] = r["value"]
    return out


# --------------------------------------------------------------------------
# 4. Task orchestration
# --------------------------------------------------------------------------
#
# There is deliberately NO capability-to-agent table here. Which specialist
# answers a capability is decided by the DISCOVERY result's own capability
# tags and match scores, so registering a specialist is enough for the
# Concierge to start using it, and a better-scoring specialist replaces a
# worse one without a code change. See plan_tasks().


def plan_tasks(mode: str, capabilities: list[str], found: list[dict]) -> list[dict]:
    """Turn the requested capabilities into a list of tasks.

    One task per required capability, assigned to the BEST DISCOVERED agent
    that carries that capability. The assignment is made from the
    discovery result's own capability tags - never from a hardcoded
    capability-to-agent table - so adding a specialist to the registry is
    enough for the Concierge to start using it, and a better-scoring
    specialist replaces a worse one without a code change.

    An agent that carries several of the requested capabilities is given
    ONE task covering all of them, because two tasks for the same agent
    would have it do the same job twice.
    """
    tasks: list[dict] = []
    assigned: dict[str, list[str]] = {}

    def caps_of(agent: dict) -> set[str]:
        """The agent's capability tags, as a lowercase set.

        The registry stores them comma separated; list_agents() hands back a
        list. Both shapes are accepted so this does not depend on which
        helper produced the discovery result.
        """
        raw = agent.get("capabilities") or []
        if isinstance(raw, str):
            raw = raw.split(",")
        return {str(c).strip().lower() for c in raw if str(c).strip()}

    def rank(agent: dict, cap: str) -> tuple:
        """Rank a candidate for ONE capability.

        The order matters. An agent whose PRIMARY capability is this one is
        the specialist for it, and comes first. Then agents that are not
        already carrying a task, so the work spreads across distinct
        specialists instead of one agent absorbing everything. Then the
        discovery score, which accounts for trust and authorisation.
        """
        primary = (agent.get("primary_capability") or "").strip().lower()
        is_primary = 1 if primary == cap else 0
        is_free = 0 if agent["id"] in assigned else 1
        return (is_primary, is_free, agent.get("match_score") or 0,
                agent.get("trust_score") or 0)

    for capability in capabilities:
        cap = capability.strip().lower()
        if not cap:
            continue
        candidates = [a for a in found if cap in caps_of(a)]
        if not candidates:
            # A capability nobody covers is dropped from the plan and
            # REPORTED, never silently skipped.
            continue

        # Capability tags overlap: the Transport agent also carries "travel",
        # and the Travel Research agent also carries "transport". Ranking
        # per capability - rather than picking one agent for the whole
        # request - is what stops one agent absorbing the whole job and the
        # dedicated specialist for another capability never being asked.
        best = max(candidates, key=lambda a: rank(a, cap))
        agent_id = best["id"]
        if agent_id in assigned:
            # Every capable agent is already busy, so this capability rides
            # along with one of them.
            assigned[agent_id].append(cap)
            continue
        assigned[agent_id] = [cap]
        tasks.append({
            "agent_id": agent_id,
            "capability": cap,
            "capabilities": [cap],
            "title": best["name"],
        })

    for task in tasks:
        task["capabilities"] = assigned.get(task["agent_id"], [task["capability"]])
    return tasks


def create_project(mode: str, title: str, goal: str, intent_id: str,
                   budget_cap: float | None = None) -> str:
    project_id = f"prj_{uuid.uuid4().hex[:12]}"
    now = db.now_iso()
    plan = config.plan_for_mode(mode)
    db.execute(
        """
        INSERT INTO projects (id, account_id, mode, title, goal, intent, status,
                              budget_cap, subscription_plan, subscription_amount,
                              subscription_currency, billing_interval,
                              created_at, updated_at)
        VALUES (?, @account, ?,?,?,?, 'active', ?,?,?,?,?,?,?)
        """,
        (project_id, mode, title, goal, intent_id, budget_cap,
         plan["id"], float(plan["amount"]), plan["currency"],
         plan["billing_interval"], now, now),
    )
    return project_id


def add_message(project_id: str | None, task_id: str | None, role: str,
                content: str, meta: dict | None = None) -> str:
    msg_id = f"msg_{uuid.uuid4().hex[:12]}"
    db.execute(
        """
        INSERT INTO messages (id, account_id, project_id, task_id, role, content,
                              meta, created_at)
        VALUES (?, @account, ?,?,?,?,?,?)
        """,
        (msg_id, project_id, task_id, role, content,
         json.dumps(meta or {}, ensure_ascii=False), db.now_iso()),
    )
    return msg_id


def run_task(task_id: str, mode: str, request_text: str, context: dict) -> dict:
    """Run one specialist task and persist what came back."""
    task = db.query_one(
        "SELECT * FROM tasks WHERE account_id=@account AND id=?", (task_id,)
    )
    if task is None:
        return {"ok": False, "error": "task not found"}
    agent_id = task["agent_id"]
    agent = agents.get_agent(agent_id)
    if agent is None:
        db.execute(
            "UPDATE tasks SET status='failed', error=?, updated_at=? "
            "WHERE account_id=@account AND id=?",
            (f"agent {agent_id} is not in the registry", db.now_iso(), task_id),
        )
        return {"ok": False, "error": "agent not in registry"}

    caps = agent.get("capabilities") or []
    disclosed = profile.disclose(mode, agent_id, caps, context)

    db.execute(
        "UPDATE tasks SET status='running', updated_at=? "
        "WHERE account_id=@account AND id=?",
        (db.now_iso(), task_id),
    )
    add_message(
        task["project_id"], task_id, "concierge",
        f"Delegating: {task['title']}",
        {"agent_id": agent_id, "disclosed_fields": sorted(disclosed["profile"].keys()),
         "request_fields": sorted(disclosed["request"].keys())},
    )

    # The agent context carries the request parameters and only the profile
    # fields the user granted it.
    agent_ctx = dict(disclosed["request"])
    # `disclosed["profile"]` has ALREADY been filtered to the fields this
    # agent was granted AND that its capabilities need (see
    # profile.disclose). Re-filtering it here compared profile FIELD names
    # against the agent's CAPABILITY tags - never true - and the trailing
    # `or True` made the condition vacuous, so the filter did nothing
    # while hiding where the real filtering lives.
    agent_ctx.update(disclosed["profile"])

    result = agents.run_agent(agent_id, task["brief"], agent_ctx)

    status = "done"
    if result.get("unavailable"):
        status = "needs_alternatives"
    # The task's cost is what the ACCOUNT is charged for this task, which
    # is not what the agent's own per-task price says. A specialist covered
    # by the subscription plan charges nothing extra - the plan pays for it. A
    # premium lane is billed separately. The agent's own figure stays
    # visible as the reference value of the work.
    charged = agents.charge_for(agent_id)
    result["charge"] = charged
    result["reference_price"] = agents.reference_price_of(agent_id)
    result["price_model"] = agents.price_model_of(agent_id)
    db.execute(
        """
        UPDATE tasks SET status=?, output=?, cost=?, error=?, updated_at=?
        WHERE account_id=@account AND id=?
        """,
        (status, json.dumps(result, ensure_ascii=False), charged,
         result.get("unavailable"), db.now_iso(), task_id),
    )
    add_message(
        task["project_id"], task_id, "agent",
        result.get("summary") or "",
        {"agent_id": agent_id, "cost": result.get("cost")},
    )

    # 5. Negotiation: the agent's price and delivery estimate become a quote
    # the Concierge records and can negotiate.
    negotiate(task_id, task["project_id"], agent_id, result)

    return {"ok": True, "result": result, "agent": agent}


def negotiate(task_id: str, project_id: str, agent_id: str, result: dict) -> dict:
    """Record the price, delivery estimate and availability the agent gave.

    The Concierge negotiates the terms of a PROPOSAL. It does not buy
    anything: a quote is a number on a record, and the approval request is
    what asks a human to act on it.
    """
    options = result.get("options") or []
    if not options:
        return {}
    best = None
    for opt in options:
        if opt.get("available") and (best is None or float(opt.get("price") or 0) < float(best.get("price") or 0)):
            best = opt
    if best is None:
        best = options[0]

    quote_id = f"quo_{uuid.uuid4().hex[:12]}"
    price_model = agents.price_model_of(agent_id)
    db.execute(
        """
        INSERT INTO quotes (id, account_id, task_id, project_id, agent_id, price,
                            currency, delivery_estimate, available, negotiated,
                            negotiated_price, item, note, quote_type,
                            billing_interval, price_model, created_at)
        VALUES (?, @account, ?,?,?,?,?,?,?,0,NULL,?,?,?,?,?,?)
        """,
        (quote_id, task_id, project_id, agent_id, float(best.get("price") or 0),
         best.get("currency") or config.CURRENCY, best.get("lead_time"),
         1 if best.get("available") else 0, best.get("label") or "",
         best.get("note"), config.QUOTE_TYPE_PLAN_ESTIMATE, None,
         price_model, db.now_iso()),
    )

    # A premium specialist is charged for its work SEPARATELY from the
    # subscription plan and from the one-off plan estimate. Its fee is recorded
    # as its own quote row so the money can be told apart later, and it is
    # never added to the plan estimate.
    premium_fee = agents.charge_for(agent_id)
    if premium_fee > 0:
        fee_id = f"quo_{uuid.uuid4().hex[:12]}"
        agent_name = (agents.get_agent(agent_id) or {}).get("name") or agent_id
        db.execute(
            """
            INSERT INTO quotes (id, account_id, task_id, project_id, agent_id, price,
                                currency, delivery_estimate, available, negotiated,
                                negotiated_price, item, note, quote_type,
                                billing_interval, price_model, created_at)
            VALUES (?, @account, ?,?,?,?,?,?,?,0,NULL,?,?,?,?,?,?)
            """,
            (fee_id, task_id, project_id, agent_id, premium_fee, config.CURRENCY,
             None, 1, 0, f"{agent_name} premium fee",
             "Separately charged specialist fee.",
             config.QUOTE_TYPE_PREMIUM_FEE, None, price_model, db.now_iso()),
        )

    return db.query_one(
        "SELECT * FROM quotes WHERE account_id=@account AND id=?", (quote_id,)
    )


def list_quotes(project_id: str) -> list[dict]:
    return db.query(
        "SELECT * FROM quotes WHERE account_id=@account AND project_id=? "
        "ORDER BY created_at", (project_id,)
    )


# --------------------------------------------------------------------------
# 6. Permission management
# --------------------------------------------------------------------------

def raise_approval(mode: str, project_id: str, task_id: str | None,
                   action_class: str, subject: str, detail: str,
                   amount: float | None = None) -> dict:
    """Turn a proposed action into an approval request.

    This is called from the results stage: the specialist produced an option
    whose action class needs a human. Nothing is executed either way.
    """
    return permissions.create_request(
        mode=mode,
        action_class=action_class,
        subject=subject,
        detail=detail,
        project_id=project_id,
        task_id=task_id,
        amount=amount,
    )


# --------------------------------------------------------------------------
# 7. Results management
# --------------------------------------------------------------------------

def _pricing_block(project: dict, mode: str, quoted_total: float,
                   quoted_source: str, total_fees: float,
                   premium_quotes: list[dict]) -> dict:
    """Assemble the one canonical statement of what this work costs.

    Three components, each labelled with what it IS:

      subscription   the recurring subscription plan. The core specialist panel
                     is included in it, so routine usage adds nothing.
      plan_estimate  a one-off estimate of what the plan itself costs.
                     An estimate, not a charge to the account.
      agent_fees     separately charged specialist fees, itemised.

    The clients - the web front-end, the Mosaic renderer and the MCP
    server - read this block and never compute a price of their own.
    """
    plan = config.plan_for_mode(mode)
    plan_id = project.get("subscription_plan") or plan["id"]
    interval = project.get("billing_interval") or plan["billing_interval"]
    # WHAT IS CHARGED TODAY. During the launch nothing is charged, so the
    # figure a project was created with is a list price that is not being
    # collected - it must not appear as a bill.
    if config.LAUNCH_FREE:
        amount = 0.0
    else:
        amount = project.get("subscription_amount")
        if amount is None:
            amount = plan["amount"]

    fee_items = []
    for q in premium_quotes:
        fee_items.append({
            "agent_id": q.get("agent_id"),
            "item": q.get("item") or "",
            "amount": round(float(q.get("price") or 0), 2),
            "currency": q.get("currency") or config.CURRENCY,
        })

    return {
        "subscription": {
            "plan": plan_id,
            "label": plan["label"],
            "amount": round(float(amount), 2),
            "currency": plan["currency"],
            "billing_interval": interval,
            # What the plan covers: routine use of the core specialist panel.
            "includes_core_panel": True,
            # Whether this figure is being charged at all. A client shows
            # the launch notice instead of a period when it is not.
            "charged": not config.LAUNCH_FREE,
            "charge_status": ("active" if not config.LAUNCH_FREE
                              else "not_charged_during_launch"),
            "note": (config.LAUNCH_NOTICE if config.LAUNCH_FREE else
                     "The subscription covers routine use of the core "
                     "specialist panel."),
        },
        "plan_estimate": {
            "total": round(float(quoted_total), 2),
            "source": quoted_source,
            "currency": config.CURRENCY,
            "note": "One-off estimate of what the plan itself will cost. "
                    "Not a charge to the account, and not part of the "
                    "subscription.",
        },
        "agent_fees": {
            "total": round(float(total_fees), 2),
            "currency": config.CURRENCY,
            "items": fee_items,
            "note": "Separately charged specialist fees. Routine use of the "
                    "core panel is included in the subscription plan.",
        },
        "currency": config.CURRENCY,
    }


def pricing_for(project_id: str, mode: str) -> dict:
    """The canonical pricing block for a project, on its own.

    The same block that `synthesise` returns, so a project fetched later
    shows the same three kinds of money with the same labels.
    """
    project = db.query_one(
        "SELECT * FROM projects WHERE account_id=@account AND id=?",
        (project_id,),
    )
    if project is None:
        return {}
    quotes = list_quotes(project_id)
    combiner_ids = {
        a["id"] for a in db.query(
            "SELECT id FROM agents WHERE combines_costs=1 AND enabled=1"
        )
    }
    estimate_quotes = [
        q for q in quotes
        if (q.get("quote_type") or config.QUOTE_TYPE_PLAN_ESTIMATE)
        == config.QUOTE_TYPE_PLAN_ESTIMATE
    ]
    premium_quotes = [
        q for q in quotes
        if q.get("quote_type") == config.QUOTE_TYPE_PREMIUM_FEE
    ]
    line_quotes = [q for q in estimate_quotes if q["agent_id"] not in combiner_ids]
    combiner_quotes = [q for q in estimate_quotes if q["agent_id"] in combiner_ids]
    if combiner_quotes:
        quoted_total = max(float(q.get("price") or 0) for q in combiner_quotes)
        quoted_source = "combined"
    else:
        quoted_total = sum(float(q.get("price") or 0) for q in line_quotes)
        quoted_source = "sum_of_quotes"
    total_fees = sum(
        float(q.get("price") or 0) for q in premium_quotes
    )
    return _pricing_block(project, mode, quoted_total, quoted_source,
                          total_fees, premium_quotes)


def synthesise(project_id: str, mode: str) -> dict:
    """Combine the specialists' findings into one coherent result."""
    tasks = db.query(
        "SELECT * FROM tasks WHERE account_id=@account AND project_id=? "
        "ORDER BY created_at", (project_id,)
    )
    project = db.query_one(
        "SELECT * FROM projects WHERE account_id=@account AND id=?", (project_id,)
    )
    if project is None:
        return {"error": "project not found"}

    approvals = db.query(
        "SELECT * FROM approvals WHERE account_id=@account AND project_id=? "
        "AND status='pending' ORDER BY requested_at",
        (project_id,),
    )
    quotes = list_quotes(project_id)

    # What the account is charged for the AGENTS' work. A core specialist
    # covered by the subscription plan charges nothing; only a separately billed
    # premium or commission lane lands here.
    total_cost = sum(float(t.get("cost") or 0) for t in tasks)

    # Two different numbers, and confusing them makes the answer wrong:
    #
    #   agent_fees  - what the AGENTS charge the user for doing the work.
    #                 This is the sum of the per-task costs.
    #   quoted_total - what the PLAN will cost the user. This is the sum of
    #                 the quotes, EXCEPT where a combining agent has already
    #                 produced a total of the others' quotes - adding that
    #                 total to the items it was built from double-counts
    #                 every pound of it.
    #
    # A combining agent (the Budget Agent) is marked with combines_costs in
    # the registry. Its quote IS the total, so the line items it summarises
    # are excluded from the sum.
    combiner_ids = {
        a["id"] for a in db.query(
            "SELECT id FROM agents WHERE combines_costs=1 AND enabled=1"
        )
    }
    # A premium fee is NOT part of the plan estimate, so it never enters
    # the sum. Only the one-off estimate lines do.
    estimate_quotes = [
        q for q in quotes
        if (q.get("quote_type") or config.QUOTE_TYPE_PLAN_ESTIMATE)
        == config.QUOTE_TYPE_PLAN_ESTIMATE
    ]
    premium_quotes = [
        q for q in quotes
        if q.get("quote_type") == config.QUOTE_TYPE_PREMIUM_FEE
    ]
    line_quotes = [q for q in estimate_quotes if q["agent_id"] not in combiner_ids]
    combiner_quotes = [q for q in estimate_quotes if q["agent_id"] in combiner_ids]

    if combiner_quotes:
        # The combining agent's own figure is the authoritative total.
        quoted_total = max(float(q.get("price") or 0) for q in combiner_quotes)
        quoted_source = "combined"
    else:
        quoted_total = sum(float(q.get("price") or 0) for q in line_quotes)
        quoted_source = "sum_of_quotes"

    sections = []
    for task in tasks:
        try:
            payload = json.loads(task.get("output") or "{}")
        except ValueError:
            payload = {}
        agent = agents.get_agent(task["agent_id"]) or {}
        sections.append({
            "agent_id": task["agent_id"],
            "agent_name": agent.get("name") or task["agent_id"],
            "agent_source": agent.get("source") or "internal",
            "agent_trust": agent.get("trust_score"),
            "title": task["title"],
            "status": task["status"],
            "summary": payload.get("summary") or "",
            "findings": payload.get("findings") or [],
            "options": payload.get("options") or [],
            "missing": payload.get("missing") or [],
            "cost": float(task.get("cost") or 0),
        })

    status = "complete"
    if approvals:
        status = "awaiting_approval"
    elif any(t["status"] == "failed" for t in tasks):
        status = "failed"
    elif any(t["status"] == "needs_alternatives" for t in tasks):
        status = "active"

    db.execute(
        "UPDATE projects SET status=?, updated_at=? "
        "WHERE account_id=@account AND id=?",
        (status, db.now_iso(), project_id),
    )

    return {
        "project": {
            "id": project_id,
            "mode": mode,
            "title": project["title"],
            "goal": project["goal"],
            "intent": project["intent"],
            "status": status,
        },
        "sections": sections,
        "quotes": quotes,
        "approvals": approvals,
        # THE CANONICAL PRICING BLOCK. Three kinds of money, never mixed:
        #
        #   subscription   the recurring subscription plan. Routine use of the
        #                  core panel is INCLUDED in it.
        #   plan_estimate  a one-off estimate of what the plan itself will
        #                  cost - the trip, the furniture, the campaign.
        #   agent_fees     separately charged specialist fees, itemised.
        #
        # A one-off estimate is never added to the subscription plan and the
        # subscription plan is never hidden inside a fee.
        "pricing": _pricing_block(project, mode, quoted_total, quoted_source,
                                   total_cost, premium_quotes),
        # The flat view of the same numbers, kept for clients that render a
        # single total line.
        "totals": {
            # What the separately billed specialists charge for the work.
            "agent_fees": round(total_cost, 2),
            # What the plan itself is estimated to cost the user.
            "quoted_total": round(quoted_total, 2),
            "quoted_source": quoted_source,
            "currency": config.CURRENCY,
        },
        "notice": config.NO_EXECUTION_NOTICE,
    }


def ask(mode: str, text: str, request_id: str | None = None,
        source: str = "api") -> dict:
    """The Concierge's front door: a request in, one coherent result out.

    The sequence is the product's promise in code:
      understand -> discover -> delegate -> negotiate -> gate -> synthesise
    """
    text = (text or "").strip()
    if not text:
        return {"error": "empty_request", "message": "Say what you would like done."}

    # Every request carries an id. The client polls for the research note
    # under it, and the audit trail is written under it, so an answer and
    # the note that came with it can always be put back together.
    request_id = request_id or llm.new_request_id()

    detected = intent.detect(text, mode)
    mode = detected["mode"]
    context = extract_context(text)

    add_message(None, None, "user", text, {"mode": mode, "request_id": request_id})
    permissions.audit(db.now_iso(), "user", "request.received", text[:280],
                      request_id, source)

    found = agents.discover(detected["capabilities"], mode)

    # What nobody could serve is the roadmap signal. It is counted per
    # account and workspace, so it answers "what should be built next" for
    # this person's work without leaking anybody else's.
    covered: set[str] = set()
    for agent in found:
        raw_caps = agent.get("capabilities") or []
        if isinstance(raw_caps, str):
            raw_caps = raw_caps.split(",")
        covered |= {str(c).strip().lower() for c in raw_caps if str(c).strip()}
    uncovered = [
        c for c in detected["capabilities"]
        if c.strip().lower() not in covered
    ]
    for capability in uncovered:
        learning.record_unmet(capability, mode)

    if not found:
        return {
            "error": "no_agents_found",
            "message": (
                f"No specialist agent in the {mode} workspace covers "
                f"{', '.join(detected['capabilities'])}."
            ),
            "intent": detected,
            "request_id": request_id,
            "unmet_capabilities": uncovered,
            "notice": config.NO_EXECUTION_NOTICE,
        }

    planned = plan_tasks(mode, detected["capabilities"], found)
    title = _title_for(text, detected)
    project_id = create_project(mode, title, text, detected["intent"],
                                context.get("budget_ceiling"))

    profile_row = profile.get_profile(mode)
    permission_level = profile_row["permission_level"]

    add_message(
        project_id, None, "concierge",
        f"Understood: {detected['label']} ({mode}). "
        f"Coordinating {len(planned)} specialist agents.",
        {"intent": detected, "agents": [t["agent_id"] for t in planned],
         "permission_level": permission_level},
    )

    for plan in planned:
        brief = _brief_for(text, plan, context)
        task_id = f"tsk_{uuid.uuid4().hex[:12]}"
        now = db.now_iso()
        db.execute(
            """
            INSERT INTO tasks (id, account_id, project_id, agent_id, title, brief,
                               status, cost, created_at, updated_at)
            VALUES (?, @account, ?,?,?,?, 'queued', 0, ?, ?)
            """,
            (task_id, project_id, plan["agent_id"], plan["title"], brief, now, now),
        )

    # Delegate. A specialist that comes back unavailable is asked for
    # alternatives - the project is NOT restarted.
    for plan in planned:
        task = db.query_one(
            "SELECT * FROM tasks WHERE account_id=@account AND project_id=? "
            "AND agent_id=?",
            (project_id, plan["agent_id"]),
        )
        if task is None:
            continue
        run_task(task["id"], mode, text, context)
        task = db.query_one(
            "SELECT * FROM tasks WHERE account_id=@account AND id=?",
            (task["id"],),
        )
        if task and task["status"] == "needs_alternatives":
            _ask_for_alternatives(task, mode, text, context)

    result = synthesise(project_id, mode)

    # Raise approval requests for anything the specialists proposed that
    # needs a human before it happens.
    _raise_approvals(project_id, mode, result, permission_level)

    # LIVE FACTS. The specialists' own dataset is a DEMONSTRATION dataset,
    # so before the answer is returned the live public sources are asked
    # what they can say about this request. ONE lookup per request, not one
    # per task, and a provider that cannot answer is skipped rather than
    # allowed to slow the answer down.
    live_block = _live_block(text, found)

    result = synthesise(project_id, mode)
    result["intent"] = detected
    result["discovered_agents"] = [
        {"id": a["id"], "name": a["name"], "source": a["source"],
         "authorised": a["authorised"], "match_score": a["match_score"]}
        for a in found
    ]
    result["permission_level"] = permission_level
    result["demo_notice"] = config.DEMO_NOTICE
    result["request_id"] = request_id
    result["unmet_capabilities"] = uncovered
    # The live findings, and the basis of every section, so no surface has
    # to guess whether a figure is live or a demonstration value.
    #
    # THE LABEL IS PER ITEM, NOT PER BLOCK. A live answer mixes kinds of
    # evidence: a published procurement notice with a real value, a live
    # reference rate, a directory listing of a venue. Each finding carries
    # its OWN evidence class, and each section is labelled by the findings
    # actually attached to it - a section with no live finding of its own
    # is demonstration data, whatever the rest of the answer contains.
    result["live_findings"] = _live_findings(live_block)
    result["live_basis"] = live_block.get("basis")
    # The sources that answered, and the ones that did not. A reader
    # gets both from the answer itself, without a second call.
    result["live_sources"] = live_block.get("sources") or []
    result["live_degraded"] = live_block.get("degraded") or []
    result["live_partial"] = bool(live_block.get("partial"))
    # What each live source was asked and what it held. A source that
    # was searched and held nothing relevant is named, so "nothing was
    # published about that" is never confused with "we never looked".
    result["live_searched"] = live_block.get("searched") or []
    result["evidence_classes"] = (live_block.get("evidence_classes")
                                   or dict(live.EVIDENCE_CLASSES))
    for section in result.get("sections") or []:
        attached = _section_findings(section, result["live_findings"])
        section["evidence"] = attached
        section["live"] = bool(attached)
        section["basis"] = (
            live.BASIS_LIVE_PRICES if attached else live.BASIS_SYNTHETIC
        )

    # The evidence trail: one stored row per published live finding, so
    # the account can look up afterwards WHAT was said and WHERE it came
    # from. It is written under the account bound to this request.
    try:
        db.record_live_evidence(request_id, project_id, result["live_findings"])
    except Exception:
        # A failed write must never take the answer down: the answer is
        # still true, it just has no stored trail.
        pass

    # The research note is produced OFF the request path. A generation on
    # this hardware takes tens of seconds, so the answer is returned now
    # and the note is picked up a moment later under the request id.
    research = _enqueue_research(request_id, project_id, mode, text,
                                 detected, result)
    result["research"] = research
    result["provenance"] = {
        # What the specialists returned, and where it came from. A reader
        # is never left guessing whether a number came off a live provider
        # or out of the local demonstration dataset.
        #
        # The specialists' own figures are the local demonstration dataset,
        # whatever the live block found: their prices and lead times are
        # sample values, and this field says so. The live evidence is
        # published beside it, item by item, with its own classes.
        "specialist_output": live.BASIS_SYNTHETIC,
        # The block-level view of the live lookups, kept because a reader
        # may want one word for "did anything live come back at all".
        "live": bool(live_block.get("live")),
        "live_basis": live_block.get("basis"),
        "live_sources": live_block.get("sources") or [],
        # Which sources were asked and could not answer. A source that
        # failed is NAMED here; it is never silently replaced by the
        # demonstration dataset.
        "degraded": live_block.get("degraded") or [],
        "partial": bool(live_block.get("partial")),
        # What each live source was asked and what it held. A source
        # that was searched and held nothing relevant is named, so
        # "nothing was published about that" is never confused with
        # "we never looked".
        "searched": live_block.get("searched") or [],
        # The vocabulary every client renders badges from.
        "evidence_classes": live_block.get("evidence_classes")
        or dict(live.EVIDENCE_CLASSES),
        "live_notice": live_block.get("notice"),
        "demo_notice": config.DEMO_NOTICE,
        "research": ("local_model" if research.get("status") == "pending"
                     else research.get("reason") or "none"),
        "nodes": "none_reachable" if not found else "not_used",
    }
    return result


def _live_findings(live_block: dict) -> list[dict]:
    """The published live findings, each with its own evidence class.

    Every item keeps the fields a reader needs to CHECK it: which source
    it came from, the URL to open, when it was retrieved, and which of the
    three evidence classes it belongs to.
    """
    rows: list[dict] = []
    for row in (live_block.get("findings") or []):
        if not isinstance(row, dict):
            continue
        url = row.get("url") or row.get("source_url") or ""
        rows.append({
            "provider": row.get("provider") or "",
            "source": row.get("source") or row.get("provider") or "",
            "title": row.get("title") or "",
            "value": row.get("value") or "",
            "detail": row.get("detail") or "",
            "url": url,
            "source_url": url,
            "retrieved_at": row.get("retrieved_at") or "",
            "evidence": row.get("evidence") or live.EVIDENCE_LIVE_CONTEXT,
            "capabilities": list(row.get("capabilities") or []),
            "kind": row.get("kind") or "",
            # WHY this item was matched to the request. A reader can see
            # the terms the notice was found by, so a relevant-looking
            # result can be judged rather than taken on trust.
            "matched_terms": list(row.get("matched_terms") or []),
            # Whether the notice names the PRODUCT the reader asked about
            # or only the PLACE. A place-only match is still shown, but
            # it is not dressed up as evidence about their product.
            "matched_kinds": list(row.get("matched_kinds") or []),
            # None means "this finding was not term-matched"; False
            # means "it was matched, but only on the place". The
            # difference is kept rather than flattened.
            "matches_product": (None if row.get("matches_product") is None
                                 else bool(row.get("matches_product"))),
            "amount": row.get("amount"),
            "currency": row.get("currency") or "",
            "published_at": row.get("published_at") or "",
        })
    return rows


# The capabilities that mean this section BUYS something. A market
# quote is never attached to one of these.
_BUYING_CAPS = frozenset({
    "shopping", "procurement", "sourcing", "supplier", "operations",
    "travel", "accommodation", "transport",
})


def _section_findings(section: dict, findings: list[dict]) -> list[dict]:
    """The live findings that actually back THIS section.

    A section is backed by a finding when the finding's provider speaks to
    one of the section's agent's capabilities. The section's own option
    prices stay demonstration values, which is why the section keeps the
    live_with_demonstration_prices basis even when it has live evidence.
    """
    agent = agents.get_agent(section.get("agent_id")) or {}
    raw = agent.get("capabilities") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    caps = {str(c).strip().lower() for c in raw if str(c).strip()}
    if not caps:
        return []
    attached = []
    for finding in findings:
        own = {str(c).strip().lower() for c in (finding.get("capabilities") or [])}
        if not (own & caps):
            continue
        # A MARKET quote is not a supplier price. The buying specialists
        # carry a finance capability too, so capability alone would let a
        # share price sit next to the prices of the things being bought,
        # and the reader would take one for the other. A market quote is
        # only attached to a section that does not buy.
        if finding.get("kind") == "market_quote" and (caps & _BUYING_CAPS):
            continue
        attached.append(finding)
    return attached


def _live_block(text: str, found: list[dict]) -> dict:
    """Ask the live providers what they can say about this request.

    The specialists' own figures stay the demonstration dataset; the live
    findings are added BESIDE them and labelled, so a reader always knows
    which is which. A provider that cannot answer is skipped - a slow or
    dead source must never hold the answer back.
    """
    capabilities: list[str] = []
    for entry in found or []:
        agent = agents.get_agent(entry.get("id")) or {}
        for capability in (agent.get("capabilities") or []):
            if capability not in capabilities:
                capabilities.append(capability)
    try:
        return live.enrich(capabilities, text, config.CURRENCY)
    except Exception:
        return live.synthetic_block(
            "The live sources could not be reached for this request.")


def _research_material(text: str, mode: str, detected: dict,
                       result: dict) -> str:
    """The material the local model is allowed to work from.

    It is the deterministic result and nothing else. The model may
    EXPLAIN what the specialists found; it may not add a supplier, a
    price or a date that is not in here.
    """
    lines = [
        f"Request: {text}",
        f"Workspace: {mode}",
        f"Understood as: {detected.get('label') or 'general'}",
        "",
        "The material below is the Concierge's own deterministic output, "
        "and every figure in it comes from the local DEMONSTRATION dataset. "
        "Those figures are sample values, not live provider results, and "
        "the note must not present them as real prices or real quotes.",
        "",
    ]
    for section in (result.get("sections") or [])[:8]:
        summary = section.get("summary")
        if summary:
            lines.append(f"- {section.get('agent_name')}: {summary}")
        for finding in (section.get("findings") or [])[:8]:
            lines.append(
                f"    {finding.get('label')}: {finding.get('value')}"
            )
        for option in (section.get("options") or [])[:6]:
            lines.append(
                f"    option {option.get('label')}: "
                f"{option.get('price')} {option.get('currency')} "
                f"(demonstration value, not a live quote), "
                f"lead time {option.get('lead_time')}, "
                f"available {option.get('available')}"
            )
    return "\n".join(lines)


def _enqueue_research(request_id: str, project_id: str, mode: str,
                      text: str, detected: dict, result: dict) -> dict:
    """Queue a research note from the local model. Never blocks.

    The honest failure modes are reported as themselves: 'the local model
    is switched off', 'no local model is installed', 'there was nothing
    to research'. None of them is dressed up as a research note.
    """
    if config.LLM_MODE != "ollama":
        return {
            "status": "unavailable",
            "reason": "The local model is switched off in this install.",
        }
    current = scope.current_or_none()
    if current is None:
        return {"status": "unavailable",
                "reason": "No account scope was bound to the request."}
    material = _research_material(text, mode, detected, result)
    if not material.strip():
        return {"status": "unavailable",
                "reason": "There was nothing for the model to work from."}
    # An account without the paid entitlement gets a SHORT note and one
    # with it gets a longer one. The token
    # budget is applied at generation time, so the difference is real
    # rather than a label.
    tokens = (config.LLM_RESEARCH_TOKENS if current.is_pro
              else config.LLM_RESEARCH_TOKENS_FREE)
    queued = llm.enqueue_research(request_id, current.account_id,
                                  current.kind, current.tier, material,
                                  mode=mode, max_tokens=tokens)
    if not queued:
        return {
            "status": "unavailable",
            "reason": "No local model is available on this machine.",
        }
    # The project remembers which request to poll for, so a project opened
    # later still shows its research note.
    db.execute(
        """
        UPDATE projects SET research_request_id=?, updated_at=?
        WHERE account_id=@account AND id=?
        """,
        (request_id, db.now_iso(), project_id),
    )
    return {"status": "pending", "model": None}


def _ask_for_alternatives(task: dict, mode: str, text: str, context: dict) -> None:
    """Re-run a stuck specialist with the alternatives flag set.

    The rest of the project keeps its findings. This is the difference
    between an orchestrator and a queue.
    """
    ctx = dict(context)
    ctx["alternatives"] = True
    result = agents.run_agent(task["agent_id"], task["brief"], ctx)
    db.execute(
        "UPDATE tasks SET status='done', output=?, error=NULL, updated_at=? "
        "WHERE account_id=@account AND id=?",
        (json.dumps(result, ensure_ascii=False), db.now_iso(), task["id"]),
    )
    add_message(
        task["project_id"], task["id"], "concierge",
        f"{task['title']} had no availability; asked it for alternatives.",
        {"agent_id": task["agent_id"]},
    )
    add_message(
        task["project_id"], task["id"], "agent",
        result.get("summary") or "", {"agent_id": task["agent_id"],
                                      "cost": result.get("cost")},
    )
    negotiate(task["id"], task["project_id"], task["agent_id"], result)


def _raise_approvals(project_id: str, mode: str, result: dict, level: int) -> None:
    """Create approval requests for the proposed actions that need one."""
    for section in result.get("sections") or []:
        action_class = None
        try:
            payload = json.loads(
                db.query_one(
                    "SELECT output FROM tasks WHERE account_id=@account "
                    "AND project_id=? AND agent_id=?",
                    (project_id, section["agent_id"]),
                )["output"]
            )
        except (TypeError, ValueError, KeyError):
            payload = {}
        action_class = payload.get("needs_approval")
        if not action_class:
            continue

        gate = permissions.decide(mode, action_class, level)
        if not gate["needs_approval"]:
            # The action may happen with no question asked. Nothing to raise.
            continue
        if not gate["may_prepare"]:
            # The workspace's level does not permit preparing this action at
            # all - the Concierge researches and recommends, and proposes
            # nothing. Recorded, not raised.
            permissions.audit(
                db.now_iso(), "concierge", "approval.not_prepared",
                f"{action_class}: {section['title']} (level {level})", None, "service",
            )
            continue

        # One request per option, so the owner can decide on each item.
        for option in section.get("options") or []:
            if not option.get("available"):
                continue
            subject = option.get("label") or section["title"]
            amount = float(option.get("price") or 0)
            detail = (
                f"{section['agent_name']} proposes: {subject}. "
                f"{option.get('note') or ''} "
                f"Delivery estimate: {option.get('lead_time') or 'not stated'}. "
                f"{config.NO_EXECUTION_NOTICE}"
            )
            raise_approval(mode, project_id, None, action_class, subject, detail, amount)


def _title_for(text: str, detected: dict) -> str:
    first = re.split(r"[.!?\n]", text.strip())[0]
    if len(first) > 70:
        first = first[:67].rstrip() + "..."
    return first or detected["label"]


def _brief_for(text: str, plan: dict, context: dict) -> str:
    parts = [text]
    if context.get("destination"):
        parts.append(f"Destination: {context['destination']}.")
    if context.get("travel_dates"):
        parts.append(f"Dates: {context['travel_dates']}.")
    if context.get("budget_ceiling"):
        parts.append(f"Budget ceiling: {config.CURRENCY_SYMBOL}{context['budget_ceiling']:,.0f}.")
    if context.get("departure_city"):
        parts.append(f"Departure city: {context['departure_city']}.")
    if context.get("item"):
        parts.append(f"Item: {context['item']}.")
    return " ".join(parts)
