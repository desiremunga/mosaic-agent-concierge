"""The personal agent profile, and selective disclosure.

The profile is the Concierge's memory of the user: languages, budget,
preferences, working hours, authorised agents and services. It is also the
thing most likely to contain information the user did not mean to hand to
every specialist.

The rule this module enforces: a specialist receives only the profile fields
it needs for the task, and only the ones the user has granted it.

So the travel agent gets departure city and travel dates. The accommodation
agent gets destination and budget ceiling. Neither gets the whole profile,
and neither gets the other's fields unless the user granted them.
"""
from __future__ import annotations

import json

from . import config, db

# The profile fields the product understands. Each one names the capabilities
# that need it. `disclose` uses this map to decide what an agent may see.
PROFILE_FIELDS = {
    "languages": {
        "label": "Preferred languages",
        "default": ["English"],
        "capabilities": ["travel", "admin", "education", "operations", "marketing"],
    },
    "communication_style": {
        "label": "Communication preferences",
        "default": "concise, phone-friendly summaries first",
        "capabilities": ["travel", "shopping", "education", "admin", "finance",
                          "operations", "marketing", "procurement", "documents"],
    },
    "budget_ceiling": {
        "label": "Budget preferences",
        "default": None,
        "capabilities": ["shopping", "travel", "accommodation", "budget",
                          "procurement", "finance"],
    },
    "currency": {
        "label": "Currency",
        "default": config.CURRENCY,
        "capabilities": ["shopping", "travel", "accommodation", "budget",
                          "procurement", "finance"],
    },
    "departure_city": {
        "label": "Departure city",
        "default": None,
        "capabilities": ["travel", "transport"],
    },
    "destination": {
        "label": "Destination",
        "default": None,
        "capabilities": ["travel", "visa", "accommodation", "transport", "budget"],
    },
    "travel_dates": {
        "label": "Travel dates",
        "default": None,
        "capabilities": ["travel", "visa", "accommodation", "transport", "budget"],
    },
    "accommodation_preferences": {
        "label": "Travel preferences",
        "default": "quiet room, walking distance, late check-in",
        "capabilities": ["accommodation", "travel"],
    },
    "working_hours": {
        "label": "Working hours",
        "default": "09:00-17:00 local",
        "capabilities": ["operations", "marketing", "procurement", "admin", "documents"],
    },
    "preferred_providers": {
        "label": "Preferred service providers",
        "default": [],
        "capabilities": ["procurement", "accommodation", "shopping", "travel"],
    },
    "frequently_used_apps": {
        "label": "Frequently used applications",
        "default": [],
        "capabilities": ["operations", "marketing", "admin", "documents", "finance"],
    },
    "business_name": {
        "label": "Business name",
        "default": None,
        "capabilities": ["operations", "marketing", "procurement", "finance",
                          "admin", "documents"],
    },
    "team_members": {
        "label": "Team members",
        "default": [],
        "capabilities": ["operations", "marketing", "admin", "documents"],
    },
    "active_projects": {
        "label": "Active projects",
        "default": [],
        "capabilities": ["operations", "marketing", "procurement", "finance", "admin"],
    },
}

# The profile fields that are never disclosed to a specialist, whatever the
# grant says. These are the settings that control the CONCIERGE ITSELF, not
# the user's circumstances: sharing them would let a specialist widen its own
# authority.
NEVER_DISCLOSED = ("permission_level", "monthly_budget")

# Fields the Concierge uses to build the request context handed to a
# specialist. These are the request's own parameters, not profile preferences,
# so they are passed because the task needs them - and are still recorded in
# the audit trail.
CONTEXT_FIELDS = ("destination", "departure_city", "travel_dates",
                  "budget_ceiling", "item", "business_name")


def default_fields(mode: str) -> dict:
    out = {}
    for name, spec in PROFILE_FIELDS.items():
        out[name] = spec["default"]
    if mode == "business":
        out["business_name"] = "Your business"
    return out


def get_profile(mode: str) -> dict:
    row = db.query_one(
        "SELECT * FROM profiles WHERE account_id=@account AND mode=?", (mode,)
    )
    if row is None:
        fields = default_fields(mode)
        db.execute(
            """
            INSERT INTO profiles (account_id, mode, display_name, summary, fields,
                                  permission_level, monthly_budget, updated_at)
            VALUES (@account, ?,?,?,?,?,?,?)
            """,
            (mode, config.MODE_LABELS.get(mode, mode), "", json.dumps(fields),
             2, None, db.now_iso()),
        )
        row = db.query_one(
            "SELECT * FROM profiles WHERE account_id=@account AND mode=?", (mode,)
        )
    fields = {}
    try:
        fields = json.loads(row.get("fields") or "{}")
    except (TypeError, ValueError):
        fields = {}
    for name, spec in PROFILE_FIELDS.items():
        fields.setdefault(name, spec["default"])
    return {
        "mode": mode,
        "label": config.MODE_LABELS.get(mode, mode),
        "display_name": row.get("display_name") or config.MODE_LABELS.get(mode, mode),
        "summary": row.get("summary") or "",
        "fields": fields,
        "permission_level": row.get("permission_level") or 2,
        "monthly_budget": row.get("monthly_budget"),
        "updated_at": row.get("updated_at"),
    }


def update_profile(mode: str, patch: dict) -> dict:
    profile = get_profile(mode)
    fields = dict(profile["fields"])

    if "display_name" in patch and patch["display_name"] is not None:
        profile["display_name"] = str(patch["display_name"])
    if "summary" in patch and patch["summary"] is not None:
        profile["summary"] = str(patch["summary"])
    if "permission_level" in patch and patch["permission_level"] is not None:
        level = int(patch["permission_level"])
        if level not in config.PERMISSION_LEVELS:
            raise ValueError(
                f"Unknown permission level {level}; valid levels are "
                f"{sorted(config.PERMISSION_LEVELS)}."
            )
        profile["permission_level"] = level
    if "monthly_budget" in patch:
        profile["monthly_budget"] = (
            None if patch["monthly_budget"] is None else float(patch["monthly_budget"])
        )
    if isinstance(patch.get("fields"), dict):
        for name, value in patch["fields"].items():
            if name in PROFILE_FIELDS:
                fields[name] = value

    db.execute(
        """
        UPDATE profiles SET display_name=?, summary=?, fields=?,
                           permission_level=?, monthly_budget=?, updated_at=?
        WHERE account_id=@account AND mode=?
        """,
        (profile["display_name"], profile["summary"], json.dumps(fields),
         profile["permission_level"], profile["monthly_budget"], db.now_iso(), mode),
    )
    return get_profile(mode)


def authorised_agents(mode: str) -> list[str]:
    return [
        r["agent_id"]
        for r in db.query(
            "SELECT agent_id FROM profile_authorised_agents "
            "WHERE account_id=@account AND mode=? ORDER BY agent_id",
            (mode,),
        )
    ]


def set_agent_authorised(mode: str, agent_id: str, authorised: bool) -> list[str]:
    if authorised:
        db.execute(
            "INSERT OR IGNORE INTO profile_authorised_agents "
            "(account_id, mode, agent_id, granted_at) VALUES (@account,?,?,?)",
            (mode, agent_id, db.now_iso()),
        )
    else:
        db.execute(
            "DELETE FROM profile_authorised_agents "
            "WHERE account_id=@account AND mode=? AND agent_id=?",
            (mode, agent_id),
        )
    return authorised_agents(mode)


def shares(mode: str) -> list[dict]:
    return db.query(
        "SELECT field, agent_id, granted_at FROM profile_shares "
        "WHERE account_id=@account AND mode=? ORDER BY field, agent_id",
        (mode,),
    )


def set_share(mode: str, field: str, agent_id: str, granted: bool) -> list[dict]:
    if field not in PROFILE_FIELDS:
        raise ValueError(
            f"Unknown profile field '{field}'. Valid fields: "
            f"{sorted(PROFILE_FIELDS)}."
        )
    if granted:
        db.execute(
            "INSERT OR IGNORE INTO profile_shares "
            "(account_id, mode, field, agent_id, granted_at) VALUES (@account,?,?,?,?)",
            (mode, field, agent_id, db.now_iso()),
        )
    else:
        db.execute(
            "DELETE FROM profile_shares "
            "WHERE account_id=@account AND mode=? AND field=? AND agent_id=?",
            (mode, field, agent_id),
        )
    return shares(mode)


def disclose(mode: str, agent_id: str, capabilities: list[str], context: dict) -> dict:
    """Build exactly what one specialist is allowed to see.

    The result has two parts:

      request   the request's own parameters (destination, dates, budget) -
                these are what the task is ABOUT, so the specialist needs them
      profile   the profile PREFERENCES the user granted to this agent for
                capabilities this agent carries

    A profile field is disclosed only when the user granted it to that agent
    AND the agent carries a capability that needs it. An explicit grant to an
    agent that cannot use the field does not disclose it.
    """
    profile = get_profile(mode)
    caps = {c.lower() for c in capabilities}
    granted_rows = db.query(
        "SELECT field FROM profile_shares "
        "WHERE account_id=@account AND mode=? AND agent_id=?", (mode, agent_id)
    )
    granted = {r["field"] for r in granted_rows}

    disclosed: dict = {}
    for name, spec in PROFILE_FIELDS.items():
        if name in NEVER_DISCLOSED:
            continue
        if name not in granted:
            continue
        if not (caps & {c.lower() for c in spec["capabilities"]}):
            continue
        value = profile["fields"].get(name, spec["default"])
        if value in (None, "", [], {}):
            continue
        disclosed[name] = value

    request = {k: context[k] for k in CONTEXT_FIELDS if context.get(k) not in (None, "")}
    return {
        "request": request,
        "profile": disclosed,
        "withheld": sorted(
            name for name in PROFILE_FIELDS
            if name not in disclosed and name not in NEVER_DISCLOSED
        ),
    }
