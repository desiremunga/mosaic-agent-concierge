"""The agent registry and the specialist agents themselves.

Two kinds of row live in the registry:

  internal  agents that ship with the product
  external  independent providers, discovered the same way

Every agent in this build returns SYNTHETIC DEMONSTRATION DATA. The service
runs the same way with live providers connected later: the registry entry
carries the price model, the lead time and the trust score, and the dispatcher
calls the agent's `run` function.

The point of the registry is that the Concierge DISCOVERS agents from
capability tags rather than calling them by name. Adding a specialist is a
row, not a code change.
"""
from __future__ import annotations

import json
import re
from typing import Callable

from . import config, db, learning, nodes, scope

# --------------------------------------------------------------------------
# Specialist implementations.
#
# Each returns a dict:
#   summary   one line the Concierge shows
#   findings  list of {"label", "value", "note"} rows
#   options   list of comparable options (price, availability, lead time)
#   cost      what the agent charges for this piece of work
#   unavailable set when the agent cannot fulfil the request - the Concierge
#             then asks it for alternatives rather than restarting the project
#   needs_approval  the action class the result would need, if any
# --------------------------------------------------------------------------

def _money(n: float) -> str:
    return f"{config.CURRENCY_SYMBOL}{n:,.0f}"


def travel_research(brief: str, ctx: dict) -> dict:
    dest = ctx.get("destination") or "the destination"
    return {
        "summary": f"Flight options and travel dates researched for {dest}.",
        "findings": [
            {"label": "Route", "value": f"Departure city to {dest}", "note": "from the request"},
            {"label": "Best departure window", "value": "Two mornings, 24-hour spread", "note": "sample dataset"},
            {"label": "Direct routes found", "value": "3 of 6 itineraries", "note": "sample dataset"},
            {"label": "Visa lead time", "value": "Allow 3 weeks before travel", "note": "see the visa specialist"},
        ],
        "options": [
            {"label": "Option A - economy, direct", "price": 412.00, "currency": config.CURRENCY,
             "lead_time": "6 hours", "available": True,
             "note": "1 stop, baggage included"},
            {"label": "Option B - economy, fastest", "price": 588.00, "currency": config.CURRENCY,
             "lead_time": "4 hours", "available": True,
             "note": "1 stop, carry-on only"},
            {"label": "Option C - premium, direct", "price": 964.00, "currency": config.CURRENCY,
             "lead_time": "3 hours", "available": True,
             "note": "non-stop, flexible fare"},
        ],
        "cost": 6.50,
        "unavailable": None,
        "needs_approval": None,
    }


def visa_information(brief: str, ctx: dict) -> dict:
    dest = ctx.get("destination") or "the destination"
    return {
        "summary": f"Entry requirements for {dest} checked against the guidance set.",
        "findings": [
            {"label": "Passport validity", "value": "6 months beyond the entry date", "note": "sample guidance"},
            {"label": "Visa type", "value": "Tourist visa - apply in advance", "note": "sample guidance"},
            {"label": "Application lead time", "value": "3 weeks", "note": "sample guidance"},
            {"label": "Documents needed", "value": "Passport, proof of accommodation, return ticket",
             "note": "sample guidance"},
            {"label": "Fee", "value": _money(75), "note": "sample guidance, non-refundable"},
        ],
        "options": [
            {"label": "Standard processing", "price": 75.00, "currency": config.CURRENCY,
             "lead_time": "3 weeks", "available": True, "note": "sample dataset"},
            {"label": "Express processing", "price": 148.00, "currency": config.CURRENCY,
             "lead_time": "5 days", "available": True, "note": "sample dataset"},
        ],
        "cost": 4.00,
        "unavailable": None,
        "needs_approval": None,
    }


def accommodation(brief: str, ctx: dict) -> dict:
    dest = ctx.get("destination") or "the destination"
    if ctx.get("alternatives"):
        return {
            "summary": f"Alternative accommodation found in {dest} after the first search came back full.",
            "findings": [
                {"label": "Search rerun", "value": "3 alternatives in a nearby area", "note": "sample dataset"},
                {"label": "Why rerun", "value": "The first hotel had no availability for the dates", "note": "sample dataset"},
            ],
            "options": [
                {"label": "Alternative 1 - guesthouse", "price": 68.00, "currency": config.CURRENCY,
                 "lead_time": "instant", "available": True, "note": "sample dataset"},
                {"label": "Alternative 2 - serviced apartment", "price": 96.00, "currency": config.CURRENCY,
                 "lead_time": "instant", "available": True, "note": "sample dataset"},
            ],
            "cost": 5.00,
            "unavailable": None,
            "needs_approval": "draft_booking",
        }
    return {
        "summary": f"Accommodation options in {dest} compared.",
        "findings": [
            {"label": "Properties searched", "value": "24 across 3 areas", "note": "sample dataset"},
            {"label": "Best value area", "value": "Central district", "note": "sample dataset"},
            {"label": "Caveat", "value": "Prices shown exclude local tourist tax", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Hotel du Port - 2 nights", "price": 145.00, "currency": config.CURRENCY,
             "lead_time": "instant", "available": True,
             "note": "sample dataset, breakfast included"},
            {"label": "Apartment Les Fleuves - 2 nights", "price": 112.00, "currency": config.CURRENCY,
             "lead_time": "instant", "available": True, "note": "sample dataset, kitchen"},
            {"label": "Beach Resort Kribi - 2 nights", "price": 310.00, "currency": config.CURRENCY,
             "lead_time": "instant", "available": False,
             "note": "SAMPLE DATASET - no availability for these dates"},
        ],
        "cost": 5.50,
        "unavailable": None,
        "needs_approval": "draft_booking",
    }


def transport(brief: str, ctx: dict) -> dict:
    dest = ctx.get("destination") or "the destination"
    return {
        "summary": f"Airport transfer and local transport in {dest} mapped out.",
        "findings": [
            {"label": "Airport transfer", "value": "Private transfer or shared shuttle", "note": "sample dataset"},
            {"label": "Local transport", "value": "Taxis and a ride-hailing app both available", "note": "sample dataset"},
            {"label": "Cash note", "value": "Cards are widely accepted in cities, less so upcountry",
             "note": "sample dataset"},
        ],
        "options": [
            {"label": "Private transfer", "price": 42.00, "currency": config.CURRENCY,
             "lead_time": "same day", "available": True, "note": "sample dataset"},
            {"label": "Shared shuttle", "price": 11.00, "currency": config.CURRENCY,
             "lead_time": "on the hour", "available": True, "note": "sample dataset"},
        ],
        "cost": 3.00,
        "unavailable": None,
        "needs_approval": None,
    }


def budget(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Estimated total cost assembled from the specialist findings.",
        "findings": [
            {"label": "Flights", "value": _money(412), "note": "lowest viable option"},
            {"label": "Visa", "value": _money(75), "note": "standard processing"},
            {"label": "Accommodation", "value": _money(145), "note": "2 nights, one property"},
            {"label": "Transport", "value": _money(42), "note": "private transfer"},
            {"label": "Contingency", "value": _money(68), "note": "10% of the subtotal"},
        ],
        "options": [
            {"label": "Estimated total (recommended plan)", "price": 742.00, "currency": config.CURRENCY,
             "lead_time": "n/a", "available": True, "note": "sample dataset"},
        ],
        "cost": 2.00,
        "unavailable": None,
        "needs_approval": None,
    }


def shopping_research(brief: str, ctx: dict) -> dict:
    item = ctx.get("item") or "the item"
    return {
        "summary": f"Options and prices for {item} compared across retailers.",
        "findings": [
            {"label": "Retailers compared", "value": "6", "note": "sample dataset"},
            {"label": "Price range", "value": f"{_money(48)} to {_money(129)}", "note": "sample dataset"},
            {"label": "Worth waiting for", "value": "Price dip of 18% expected in 3 weeks", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Retailer A", "price": 48.00, "currency": config.CURRENCY,
             "lead_time": "2 days", "available": True, "note": "sample dataset"},
            {"label": "Retailer B", "price": 79.00, "currency": config.CURRENCY,
             "lead_time": "1 day", "available": True, "note": "sample dataset"},
            {"label": "Retailer C", "price": 129.00, "currency": config.CURRENCY,
             "lead_time": "5 days", "available": True, "note": "sample dataset"},
        ],
        "cost": 2.50,
        "unavailable": None,
        "needs_approval": "draft_order",
    }


def education_research(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Courses and funding routes researched.",
        "findings": [
            {"label": "Courses matched", "value": "5", "note": "sample dataset"},
            {"label": "Funding route", "value": "One scholarship and two employer routes apply",
             "note": "sample dataset"},
            {"label": "Time to start", "value": "Next intake in 5 weeks", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Course 1 - certificate, part time", "price": 320.00, "currency": config.CURRENCY,
             "lead_time": "5 weeks", "available": True, "note": "sample dataset"},
            {"label": "Course 2 - scholarship track", "price": 0.00, "currency": config.CURRENCY,
             "lead_time": "8 weeks", "available": True, "note": "sample dataset, application required"},
        ],
        "cost": 2.00,
        "unavailable": None,
        "needs_approval": "draft_order",
    }


def personal_admin(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Documents, deadlines and appointments mapped out.",
        "findings": [
            {"label": "Deadlines found", "value": "3 in the next 60 days", "note": "sample dataset"},
            {"label": "Longest lead time", "value": "Passport renewal - 6 weeks", "note": "sample dataset"},
            {"label": "Documents to gather", "value": "2 originals and 1 photo", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Appointment slot - week 2", "price": 0.00, "currency": config.CURRENCY,
             "lead_time": "2 weeks", "available": True, "note": "sample dataset"},
        ],
        "cost": 1.50,
        "unavailable": None,
        "needs_approval": "draft_email",
    }


def personal_finance(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Spending against your budget profile, with suggestions.",
        "findings": [
            {"label": "Budget remaining", "value": _money(640), "note": "sample dataset, this month"},
            {"label": "Largest category", "value": "Accommodation and travel", "note": "sample dataset"},
            {"label": "Recurring items", "value": "6 subscriptions detected", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Trim 3 unused subscriptions", "price": 27.00, "currency": config.CURRENCY,
             "lead_time": "immediate", "available": True, "note": "sample dataset, savings per month"},
        ],
        "cost": 1.50,
        "unavailable": None,
        "needs_approval": None,
    }


def business_operations(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Operating rhythm, bottlenecks and workload reviewed.",
        "findings": [
            {"label": "Recurring jobs found", "value": "11", "note": "sample dataset"},
            {"label": "Main bottleneck", "value": "Order confirmation is manual", "note": "sample dataset"},
            {"label": "Hours saved by automating it", "value": "6 per week", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Automate order confirmation", "price": 40.00, "currency": config.CURRENCY,
             "lead_time": "1 week", "available": True, "note": "sample dataset, one-off"},
        ],
        "cost": 5.00,
        "unavailable": None,
        "needs_approval": "recurring_task",
    }


def business_marketing(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Channel plan and content calendar prepared.",
        "findings": [
            {"label": "Best value channel", "value": "Email - lowest cost per contact", "note": "sample dataset"},
            {"label": "Posts to prepare", "value": "8 across 4 weeks", "note": "sample dataset"},
            {"label": "List size", "value": "1,240 contacts", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Email campaign", "price": 18.00, "currency": config.CURRENCY,
             "lead_time": "3 days", "available": True, "note": "sample dataset"},
            {"label": "Paid social - 2 weeks", "price": 240.00, "currency": config.CURRENCY,
             "lead_time": "2 days", "available": True, "note": "sample dataset"},
        ],
        "cost": 6.00,
        "unavailable": None,
        "needs_approval": "recurring_task",
    }


def business_procurement(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Supplier quotes collected and compared.",
        "findings": [
            {"label": "Quotes collected", "value": "3", "note": "sample dataset"},
            {"label": "Lowest price", "value": _money(1180), "note": "sample dataset"},
            {"label": "Caveat", "value": "The cheapest quote has the longest lead time", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Supplier North - lowest price", "price": 1180.00, "currency": config.CURRENCY,
             "lead_time": "4 weeks", "available": True, "note": "sample dataset"},
            {"label": "Supplier East - balanced", "price": 1345.00, "currency": config.CURRENCY,
             "lead_time": "2 weeks", "available": True, "note": "sample dataset"},
            {"label": "Supplier West - fastest", "price": 1610.00, "currency": config.CURRENCY,
             "lead_time": "5 days", "available": True, "note": "sample dataset"},
        ],
        "cost": 7.00,
        "unavailable": None,
        "needs_approval": "draft_order",
    }


def business_finance(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Cash position and the next decisions that move it.",
        "findings": [
            {"label": "Cash in the bank", "value": _money(28400), "note": "sample dataset"},
            {"label": "Committed this month", "value": _money(11900), "note": "sample dataset"},
            {"label": "Headroom", "value": _money(16500), "note": "sample dataset"},
            {"label": "Note", "value": "This is cash position, not profit", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Defer one software renewal", "price": 2400.00, "currency": config.CURRENCY,
             "lead_time": "immediate", "available": True, "note": "sample dataset, cash preserved"},
        ],
        "cost": 4.00,
        "unavailable": None,
        "needs_approval": None,
    }


def business_admin(brief: str, ctx: dict) -> dict:
    return {
        "summary": "Policies, filings and meeting records gathered.",
        "findings": [
            {"label": "Filings due", "value": "2 in the next 30 days", "note": "sample dataset"},
            {"label": "Policies out of date", "value": "1", "note": "sample dataset"},
            {"label": "Unminuted meetings", "value": "2", "note": "sample dataset"},
        ],
        "options": [
            {"label": "Draft the outstanding minutes", "price": 0.00, "currency": config.CURRENCY,
             "lead_time": "1 day", "available": True, "note": "sample dataset"},
        ],
        "cost": 2.50,
        "unavailable": None,
        "needs_approval": "draft_email",
    }


# --------------------------------------------------------------------------
# The registry. `run` is the callable; `findings` is what the capability tags
# are matched against.
# --------------------------------------------------------------------------
AGENT_SPECS = (
    {
        "id": "travel-research",
        "name": "Travel Research Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Finds flight options, travel dates and route advice for a destination.",
        "capabilities": "travel,transport",
        "primary_capability": "travel",
        "price_model": "subscription",
        "price_estimate": 6.50,
        "lead_time": "Same day",
        "trust_score": 0.88,
        "run": travel_research,
    },
    {
        "id": "visa-information",
        "name": "Visa Information Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Returns entry requirements, document lists and application lead times.",
        "capabilities": "visa,travel,documents",
        "primary_capability": "visa",
        "price_model": "subscription",
        "price_estimate": 4.00,
        "lead_time": "Same day",
        "trust_score": 0.91,
        "run": visa_information,
    },
    {
        "id": "accommodation",
        "name": "Accommodation Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Compares hotels, apartments and availability for the requested dates.",
        "capabilities": "accommodation,travel,shopping",
        "primary_capability": "accommodation",
        "price_model": "subscription",
        "price_estimate": 5.50,
        "lead_time": "Same day",
        "trust_score": 0.85,
        "run": accommodation,
    },
    {
        "id": "transport",
        "name": "Local Transport Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Maps airport transfers, local transport and practical travel details.",
        "capabilities": "transport,travel",
        "primary_capability": "transport",
        "price_model": "subscription",
        "price_estimate": 3.00,
        "lead_time": "Same day",
        "trust_score": 0.83,
        "run": transport,
    },
    {
        "id": "budget",
        "name": "Budget Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Combines costs from the other specialists into one estimated total and compares alternatives.",
        "capabilities": "budget,finance,shopping",
        "primary_capability": "budget",
        "combines_costs": True,
        "price_model": "subscription",
        "price_estimate": 2.00,
        "lead_time": "Same day",
        "trust_score": 0.87,
        "run": budget,
    },
    {
        "id": "shopping-research",
        "name": "Shopping Research Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Compares products and prices across retailers and flags price dips.",
        "capabilities": "shopping,finance",
        "primary_capability": "shopping",
        "price_model": "subscription",
        "price_estimate": 2.50,
        "lead_time": "Same day",
        "trust_score": 0.80,
        "run": shopping_research,
    },
    {
        "id": "education-research",
        "name": "Education Research Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Finds courses, funding routes and intake dates.",
        "capabilities": "education",
        "primary_capability": "education",
        "price_model": "subscription",
        "price_estimate": 2.00,
        "lead_time": "Same day",
        "trust_score": 0.84,
        "run": education_research,
    },
    {
        "id": "personal-admin",
        "name": "Personal Admin Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Tracks documents, deadlines, appointments and paperwork.",
        "capabilities": "admin,documents",
        "primary_capability": "admin",
        "price_model": "subscription",
        "price_estimate": 1.50,
        "lead_time": "Same day",
        "trust_score": 0.86,
        "run": personal_admin,
    },
    {
        "id": "personal-finance",
        "name": "Personal Finance Agent",
        "mode": "personal",
        "source": "internal",
        "description": "Reviews spending against the user's budget profile and finds savings.",
        "capabilities": "finance,budget",
        "primary_capability": "finance",
        "price_model": "subscription",
        "price_estimate": 1.50,
        "lead_time": "Same day",
        "trust_score": 0.82,
        "run": personal_finance,
    },
    {
        "id": "business-operations",
        "name": "Business Operations Agent",
        "mode": "business",
        "source": "internal",
        "description": "Reviews the operating rhythm, recurring jobs and bottlenecks.",
        "capabilities": "operations,admin",
        "primary_capability": "operations",
        "price_model": "subscription",
        "price_estimate": 5.00,
        "lead_time": "Same day",
        "trust_score": 0.85,
        "run": business_operations,
    },
    {
        "id": "business-marketing",
        "name": "Marketing & Sales Agent",
        "mode": "business",
        "source": "internal",
        "description": "Plans campaigns, content calendars and channel allocation.",
        "capabilities": "marketing,sales",
        "primary_capability": "marketing",
        "price_model": "subscription",
        "price_estimate": 6.00,
        "lead_time": "Same day",
        "trust_score": 0.81,
        "run": business_marketing,
    },
    {
        "id": "business-procurement",
        "name": "Procurement Agent",
        "mode": "business",
        "source": "internal",
        "description": "Collects supplier quotes and compares price against lead time.",
        "capabilities": "procurement",
        "primary_capability": "procurement",
        "price_model": "subscription",
        "price_estimate": 7.00,
        "lead_time": "Same day",
        "trust_score": 0.84,
        "run": business_procurement,
    },
    {
        "id": "business-finance",
        "name": "Business Finance Agent",
        "mode": "business",
        "source": "internal",
        "description": "Reports the cash position and the decisions that would change it.",
        "capabilities": "finance",
        "primary_capability": "finance",
        "price_model": "subscription",
        "price_estimate": 4.00,
        "lead_time": "Same day",
        "trust_score": 0.89,
        "run": business_finance,
    },
    {
        "id": "business-admin",
        "name": "Business Admin Agent",
        "mode": "business",
        "source": "internal",
        "description": "Gathers policies, filings, minutes and governance records.",
        "capabilities": "admin,documents",
        "primary_capability": "admin",
        "price_model": "subscription",
        "price_estimate": 2.50,
        "lead_time": "Same day",
        "trust_score": 0.83,
        "run": business_admin,
    },
    {
        "id": "external-travel-broker",
        "name": "TravelBroker (external)",
        "mode": "personal",
        "source": "external",
        "description": "Independent travel broker. Provides negotiated fares and 24-hour quotes.",
        "capabilities": "travel,accommodation",
        "primary_capability": "travel",
        "price_model": "commission",
        "price_estimate": 0.0,
        "lead_time": "2 hours",
        "trust_score": 0.68,
        "run": travel_research,
    },
    {
        "id": "external-procurement-hub",
        "name": "SupplyHub (external)",
        "mode": "business",
        "source": "external",
        "description": "Independent supplier network. Provides competing quotes across categories.",
        "capabilities": "procurement,operations",
        "primary_capability": "procurement",
        "price_model": "premium_per_task",
        "price_estimate": 18.0,
        "lead_time": "4 hours",
        "trust_score": 0.64,
        "run": business_procurement,
    },
)


def seed_registry() -> int:
    """Insert the built-in agents. Idempotent - re-running updates the rows."""
    written = 0
    now = db.now_iso()
    for spec in AGENT_SPECS:
        db.execute(
            """
            INSERT INTO agents (id, name, mode, source, description, capabilities,
                                primary_capability, combines_costs, price_model,
                                price_estimate, lead_time, trust_score, enabled,
                                created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, mode=excluded.mode, source=excluded.source,
                description=excluded.description, capabilities=excluded.capabilities,
                primary_capability=excluded.primary_capability,
                combines_costs=excluded.combines_costs,
                price_model=excluded.price_model, price_estimate=excluded.price_estimate,
                lead_time=excluded.lead_time, trust_score=excluded.trust_score
            """,
            (spec["id"], spec["name"], spec["mode"], spec["source"], spec["description"],
             spec["capabilities"], spec.get("primary_capability"),
             1 if spec.get("combines_costs") else 0,
             spec["price_model"], spec["price_estimate"],
             spec["lead_time"], spec["trust_score"], now),
        )
        written += 1
    return written


def list_agents(mode: str | None = None) -> list[dict]:
    if mode in ("personal", "business"):
        rows = db.query(
            "SELECT * FROM agents WHERE enabled=1 AND (mode=? OR mode='both') ORDER BY name",
            (mode,),
        )
    else:
        rows = db.query("SELECT * FROM agents WHERE enabled=1 ORDER BY name")
    for r in rows:
        r["capabilities"] = [c for c in (r.get("capabilities") or "").split(",") if c]
        # What the account actually pays for this agent, and what the
        # agent's own figure is worth. For a subscription-covered agent
        # the charge is zero and the figure is a reference value.
        r["charge"] = charge_for(r.get("agent_id") or r.get("id"))
        r["reference_price"] = reference_price_of(r.get("agent_id") or r.get("id"))
        r["price_model"] = price_model_of(r.get("agent_id") or r.get("id"))
    return rows


def discover(capabilities: list[str], mode: str, limit: int = 12) -> list[dict]:
    """Find the specialist agents that match a set of capability tags.

    Discovery is a scored lookup over the registry, not a hardcoded list. An
    agent scores a point for every capability it carries that the request
    needs, and a point for being in the right workspace. Ties break on trust
    score, so the better-regarded agent wins.

    An agent the user has not authorised is still returned, but ranked after
    the authorised ones and marked, so the Concierge can ask for the grant
    rather than silently using it.
    """
    wanted = {c.strip().lower() for c in capabilities if c and c.strip()}
    rows = list_agents(mode)

    # Node-backed specialists are discovered by CAPABILITY, exactly like
    # the internal ones - there is no node-name table anywhere in this
    # product. A node that is not reachable contributes nothing, because a
    # node that cannot be reached must never answer from local data.
    #
    # A node call can cost money, so it is a paid capability. The level is
    # the ACCOUNT's tier, bound by the API, never a client-side flag.
    if scope.current_or_none() is not None and scope.is_pro():
        for node_agent in nodes.node_agents():
            caps = [c.strip() for c in
                    str(node_agent.get("capabilities") or "").split(",")
                    if c.strip()]
            if not caps:
                continue
            row = dict(node_agent)
            row["capabilities"] = caps
            # A node slot also carries the ACTION PATHS it answers on.
            # Those are matched too, so a request that names what the
            # slot DOES finds the slot that does it - still by
            # capability, never by node name.
            for action in row.get("actions") or []:
                slug = re.sub(r"[^a-z0-9]+", "_", str(action).lower()).strip("_")
                if slug and slug not in caps:
                    caps.append(slug)
            row["capabilities"] = caps
            rows.append(row)

    authorised = {
        r["agent_id"]
        for r in db.query(
            "SELECT agent_id FROM profile_authorised_agents "
            "WHERE account_id=@account AND mode=?", (mode,)
        )
    }
    scored: list[tuple[float, dict]] = []
    for row in rows:
        caps = {c.lower() for c in row["capabilities"]}
        overlap = len(wanted & caps)
        if overlap == 0:
            continue
        score = float(overlap) * 2.0 + row["trust_score"]
        # The bounded learning loop: this account's own ratings move this
        # account's ranking. The bonus is capped, and it is derived only
        # from this account and workspace, so no account can move another
        # account's results.
        score += learning.ranking_bonus(mode, row["id"])
        if row["id"] in authorised:
            score += 1.0
        if row["source"] == "internal":
            score += 0.25
        # An agent's PRIMARY capability is what it is actually for. Without
        # this, an agent that lists three capabilities outranks the
        # dedicated specialist for the thing being asked, and the Travel
        # Research agent ends up answering visa questions.
        if (row.get("primary_capability") or "").lower() in wanted:
            score += 1.5
        scored.append((score, row))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    out = []
    for score, row in scored[:limit]:
        item = dict(row)
        item["match_score"] = round(score, 3)
        item["authorised"] = row["id"] in authorised
        out.append(item)
    return out


def get_agent(agent_id: str) -> dict | None:
    row = db.query_one("SELECT * FROM agents WHERE id=?", (agent_id,))
    if row:
        row["capabilities"] = [c for c in (row.get("capabilities") or "").split(",") if c]
    return row


def run_agent(agent_id: str, brief: str, ctx: dict) -> dict:
    """Dispatch a task to a specialist.

    The callable lives in the registry specs, so an external provider can be
    swapped in behind the same signature without touching the orchestrator.
    """
    spec = next((s for s in AGENT_SPECS if s["id"] == agent_id), None)
    if spec is None:
        return {
            "summary": f"Agent {agent_id} is not available.",
            "findings": [], "options": [], "cost": 0.0,
            "unavailable": "agent_not_found",
            "needs_approval": None,
        }
    return spec["run"](brief, ctx)


def price_model_of(agent_id: str) -> str:
    """The agent's price model: subscription | premium_per_task | commission | free.

    Coverage is DATA, not an assumption. An agent covered by the
    subscription plan contributes nothing to the per-task fee total; a premium lane is
    billed separately; an external commission provider is paid out of the
    plan estimate, so it costs the account nothing.
    """
    spec = next((s for s in AGENT_SPECS if s["id"] == agent_id), None)
    if spec is None:
        return config.PRICE_MODEL_FREE
    return spec.get("price_model") or config.PRICE_MODEL_SUBSCRIPTION


def reference_price_of(agent_id: str) -> float:
    """What the work would be worth billed separately.

    This is REFERENCE information - what the specialist's own per-task
    value is. It is not what the account is charged for a routine task
    covered by the subscription plan.
    """
    spec = next((s for s in AGENT_SPECS if s["id"] == agent_id), None)
    if spec is None:
        return 0.0
    return float(spec.get("price_estimate") or 0.0)


def charge_for(agent_id: str) -> float:
    """What this agent actually charges the account for one task.

    A subscription-covered agent charges nothing - the subscription plan pays
    for it. A premium lane is billed separately. A commission provider is
    paid out of the plan estimate, so it is not charged to the account.
    """
    model = price_model_of(agent_id)
    if model == config.PRICE_MODEL_PREMIUM:
        return round(reference_price_of(agent_id), 2)
    return 0.0


def is_subscription_covered(agent_id: str) -> bool:
    return price_model_of(agent_id) == config.PRICE_MODEL_SUBSCRIPTION


def capabilities_of(agent_id: str) -> list[str]:
    spec = next((s for s in AGENT_SPECS if s["id"] == agent_id), None)
    return [c.strip() for c in (spec["capabilities"].split(",") if spec else []) if c.strip()]


def json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)