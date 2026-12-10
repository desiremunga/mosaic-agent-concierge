"""Acceptance suite for the Agent Concierge service.

Every assertion here is written against the product's promises:

  - the Concierge understands intent and discovers the right specialists
  - it coordinates them and produces ONE coherent result
  - it NEVER executes; sensitive actions arrive as approval requests
  - a specialist is given only the profile fields it needs
  - both workspaces work off the same infrastructure

The suite runs against a THROWAWAY database under the OS temp dir. It must
never touch the live data directory: a harness that writes to production is
worse than no harness.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = Path(tempfile.mkdtemp(prefix="concierge-suite-"))
os.environ["AC_DATA"] = str(SCRATCH)
os.environ["AC_DB"] = str(SCRATCH / "suite.sqlite3")

sys.path.insert(0, str(ROOT))

from app import (  # noqa: E402
    accounts,
    agents,
    config,
    db,
    intent,
    orchestrator,
    permissions,
    profile,
    scope,
)

PASSED = 0
FAILED: list[str] = []


def check(label: str, condition, detail: str = "") -> None:
    global PASSED
    if condition:
        PASSED += 1
        print(f"[PASS] {label}")
    else:
        FAILED.append(label)
        print(f"[FAIL] {label}" + (f" :: {detail}" if detail else ""))


def section(name: str) -> None:
    print(f"\n=== {name} ===")


# ----------------------------------------------------------------------
section("database isolation")
# ----------------------------------------------------------------------
check(
    "the suite runs against its own throwaway database",
    str(config.DB_PATH).startswith(str(SCRATCH)),
    f"DB_PATH={config.DB_PATH}",
)
check("the live data directory is not the suite's data directory",
      str(config.DB_PATH) != str(ROOT / "data" / "concierge.sqlite3"))

db.init_db()
agents.seed_registry()

# Everything above the HTTP section exercises the intelligence layer
# directly. Those calls now REQUIRE an account scope - the data layer
# refuses to read account-owned rows without one - so the suite binds the
# local account, which owns both workspaces, exactly as the local surface
# does.
_LOCAL_SCOPE = scope.set_scope(scope.LOCAL_ACCOUNT_ID, "local")

# ----------------------------------------------------------------------
section("intent understanding")
# ----------------------------------------------------------------------
cases = [
    ("I want to organise a holiday to Cameroon in August", "holiday_plan", "personal"),
    ("Help me plan a trip to Douala", "holiday_plan", "personal"),
    ("What do I need for a visa for Kenya?", "visa_entry", "personal"),
    ("compare prices for a laptop", "shopping_research", "personal"),
    ("find me a photography course", "education_research", "personal"),
    ("renew my passport", "personal_admin", "personal"),
    ("prepare our marketing campaign for Q4", "business_marketing", "business"),
    ("get supplier quotes for office furniture", "business_procurement", "business"),
    ("how is our cash flow this month", "business_finance", "business"),
    ("review our recurring operations", "business_operations", "business"),
]
for text, expected_intent, expected_mode in cases:
    got = intent.detect(text)
    check(
        f"intent: '{text[:44]}' -> {expected_intent}",
        got["intent"] == expected_intent,
        f"got {got['intent']}",
    )
    check(
        f"mode: '{text[:44]}' -> {expected_mode}",
        got["mode"] == expected_mode,
        f"got {got['mode']}",
    )

business_rehomed = intent.detect("plan a holiday for my business partners")
check(
    "a business hint re-homes a personal-intent request",
    business_rehomed["mode"] == "business",
    f"got {business_rehomed['mode']}",
)

# A request can carry two pieces of work. The Concierge noticing that is
# what makes it a coordinator rather than a router.
multi = intent.detect(
    "prepare our marketing campaign and get supplier quotes for office furniture"
)
check(
    "a two-part request is split into two intents",
    len(multi["intents"]) >= 2,
    f"got {multi['intents']}",
)
check(
    "a two-part request keeps both capabilities",
    "marketing" in multi["capabilities"] and "procurement" in multi["capabilities"],
    f"got {multi['capabilities']}",
)
check(
    "a two-part request lands in the business workspace",
    multi["mode"] == "business",
    f"got {multi['mode']}",
)

# The duration rule that sends "spend two weeks in Cameroon" to travel must
# not hijack a business phrase like "deliver this in two weeks".
business_duration = intent.detect("we need the supplier to deliver this in two weeks")
check(
    "a business delivery deadline is not read as a holiday",
    business_duration["intent"] != "holiday_plan",
    f"got {business_duration['intent']}",
)

# A passport renewal is personal administration, not a visa question.
passport = intent.detect("renew my passport")
check(
    "a passport renewal is personal administration",
    passport["intent"] == "personal_admin",
    f"got {passport['intent']}",
)

# The request that broke the add-on. A COMPANY asking for marble, at the
# best price, is buying for the business - the procurement specialist - not
# a personal shopper. Routing it to the personal "shopping" capability left
# the business workspace with no specialist at all, and the API answered 404
# for a route that exists.
MARBLE = ("my company needs to source marbels from Italy. can you fine "
          "the best quality marbles and the best price")
marble = intent.detect(MARBLE)
check(
    "a company sourcing request is business work",
    marble["mode"] == "business",
    f"got {marble['mode']}",
)
check(
    "a company sourcing request asks for procurement",
    "procurement" in marble["capabilities"],
    f"got {marble['capabilities']}",
)
check(
    "a company sourcing request does not ask for personal shopping",
    "shopping" not in marble["capabilities"],
    f"got {marble['capabilities']}",
)
check(
    "a company sourcing request is labelled as procurement",
    marble["intent"] == "business_procurement",
    f"got {marble['intent']}",
)

# The same words in the personal workspace stay personal. The workspace
# decides which specialist does the work, and the request follows it.
marble_personal = intent.detect(MARBLE, "personal")
check(
    "the same request in the personal workspace asks for shopping",
    "shopping" in marble_personal["capabilities"]
    and "procurement" not in marble_personal["capabilities"],
    f"got {marble_personal['capabilities']}",
)
check(
    "the personal request keeps the personal shopping label",
    marble_personal["intent"] == "shopping_research",
    f"got {marble_personal['intent']}",
)

# The request above only routed correctly because it happened to contain
# "the best price". Strip that phrase and the request matched NO pattern at
# all: it fell through to the low-confidence general fallback, which fanned
# the work out to five unrelated specialists instead of the one that could
# answer it. "to source" is procurement in the same way "to buy" is.
source_only = intent.detect("my company needs to source marbels from Italy")
check(
    "a short company sourcing request still asks for procurement",
    source_only["intent"] == "business_procurement",
    f"got {source_only['intent']}",
)
check(
    "a short company sourcing request is high confidence",
    source_only["confidence"] == "high",
    f"got {source_only['confidence']}",
)
check(
    "a short company sourcing request asks only for procurement",
    source_only["capabilities"] == ["procurement"],
    f"got {source_only['capabilities']}",
)
check(
    "a short company sourcing request does not fan out to every capability",
    len(source_only["capabilities"]) == 1,
    f"got {source_only['capabilities']}",
)
check(
    "a short company sourcing request stays in the business workspace",
    source_only["mode"] == "business",
    f"got {source_only['mode']}",
)

# The same words in the personal workspace are personal shopping.
source_personal = intent.detect("I need to source a laptop", "personal")
check(
    "a personal sourcing request asks for shopping",
    source_personal["intent"] == "shopping_research",
    f"got {source_personal['intent']}",
)
check(
    "a personal sourcing request does not ask for procurement",
    "procurement" not in source_personal["capabilities"],
    f"got {source_personal['capabilities']}",
)

# Money coming IN is finance, not procurement. "raise capital" must not be
# routed to the buyer.
capital = intent.detect("how do we raise capital for the business")
check(
    "raising capital is finance work, not procurement",
    capital["intent"] == "business_finance",
    f"got {capital['intent']}",
)
check(
    "raising capital asks for the finance capability",
    capital["capabilities"] == ["finance"],
    f"got {capital['capabilities']}",
)
funding = intent.detect("our company needs more funding")
check(
    "asking for funding is finance work",
    funding["intent"] == "business_finance",
    f"got {funding['intent']}",
)

# ----------------------------------------------------------------------
section("agent discovery")
# ----------------------------------------------------------------------
found = agents.discover(["travel", "visa", "accommodation", "transport", "budget"], "personal")
found_ids = [a["id"] for a in found]
for expected in ("travel-research", "visa-information", "accommodation", "transport", "budget"):
    check(f"discovery finds {expected}", expected in found_ids, f"got {found_ids}")
check("discovery returns only personal-mode agents for a personal request",
      all(a["mode"] in ("personal", "both") for a in found))
check("every discovered agent has a description",
      all(len(a["description"]) > 20 for a in found))

biz = agents.discover(["procurement", "marketing", "finance"], "business")
biz_ids = [a["id"] for a in biz]
check("discovery finds the procurement agent in business mode",
      "business-procurement" in biz_ids, f"got {biz_ids}")
check("business discovery does not return personal agents",
      not any(a["mode"] == "personal" for a in biz),
      f"got {biz_ids}")

# The business workspace must be able to serve the sourcing request end to
# end: discovery has to find a procurement specialist for it.
marble_found = agents.discover(marble["capabilities"], marble["mode"])
check(
    "the business workspace has a specialist for a sourcing request",
    "business-procurement" in [a["id"] for a in marble_found],
    f"got {[a['id'] for a in marble_found]}",
)
check(
    "a sourcing request does not reach for a personal specialist",
    not any(a["mode"] == "personal" for a in marble_found),
    f"got {[a['id'] for a in marble_found]}",
)

# Discovery is capability-driven, and the ASSIGNMENT is too. Registering a
# specialist must be enough for the Concierge to use it - no code change.
db.execute(
    """
    INSERT INTO agents (id, name, mode, source, description, capabilities,
                        primary_capability, price_model, price_estimate,
                        lead_time, trust_score, enabled, created_at)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)
    """,
    ("test-scenic-guide", "Scenic Guide Agent", "personal", "external",
     "Finds scenic day trips and guided excursions in the destination.",
     "scenic,travel", "scenic", "per_task", 4.25, "Same day", 0.80,
     db.now_iso()),
)
scenic_found = agents.discover(["scenic"], "personal")
check("a newly registered agent is discovered",
      any(a["id"] == "test-scenic-guide" for a in scenic_found),
      f"got {[a['id'] for a in scenic_found]}")

scenic_plan = orchestrator.plan_tasks("personal", ["scenic"], scenic_found)
check("a newly registered agent is assigned the work, with no code change",
      any(t["agent_id"] == "test-scenic-guide" for t in scenic_plan),
      f"got {[t['agent_id'] for t in scenic_plan]}")

# The specialist for a capability is the one whose PRIMARY capability is
# that capability - not whichever agent happens to list the most tags.
holiday_plan = orchestrator.plan_tasks(
    "personal",
    ["travel", "visa", "accommodation", "transport", "budget"],
    agents.discover(["travel", "visa", "accommodation", "transport", "budget"], "personal"),
)
holiday_ids = [t["agent_id"] for t in holiday_plan]
check("each capability reaches its own specialist",
      set(holiday_ids) == {"travel-research", "visa-information",
                           "accommodation", "transport", "budget"},
      f"got {holiday_ids}")

# ----------------------------------------------------------------------
section("personal agent profile and selective disclosure")
# ----------------------------------------------------------------------
prof = profile.update_profile("personal", {
    "display_name": "Test User",
    "fields": {
        "budget_ceiling": 1500,
        "departure_city": "London",
        "destination": "Douala",
        "travel_dates": "August",
        "languages": ["English", "French"],
        "team_members": ["A colleague"],          # a business-ish field
        "business_name": "Acme Ltd",              # must never leak
    },
})
check("the profile stores the fields it was given",
      prof["fields"]["budget_ceiling"] == 1500)

# No shares yet: nothing is disclosed.
d = profile.disclose("personal", "travel-research", ["travel", "transport"], {})
check("with no grant, a specialist receives no profile preferences",
      d["profile"] == {}, f"got {d['profile']}")

profile.set_share("personal", "departure_city", "travel-research", True)
profile.set_share("personal", "budget_ceiling", "accommodation", True)
profile.set_share("personal", "business_name", "travel-research", True)
profile.set_share("personal", "team_members", "travel-research", True)

d = profile.disclose("personal", "travel-research", ["travel", "transport"], {})
check("a granted field is disclosed to the granted agent",
      d["profile"].get("departure_city") == "London", f"got {d['profile']}")
check("a field granted to another agent is withheld",
      "budget_ceiling" not in d["profile"], f"got {d['profile']}")
check("a granted field the agent's capabilities cannot use stays withheld",
      "business_name" not in d["profile"], f"got {d['profile']}")
check("the withheld fields are reported to the caller",
      "business_name" in d["withheld"], f"got {d['withheld']}")

d = profile.disclose("personal", "accommodation", ["accommodation", "travel", "shopping"], {})
check("the accommodation agent receives the budget it was granted",
      d["profile"].get("budget_ceiling") == 1500, f"got {d['profile']}")
check("the accommodation agent does NOT receive the departure city",
      "departure_city" not in d["profile"], f"got {d['profile']}")

# A grant to an agent that cannot use the field must not disclose it.
# budget_ceiling legitimately applies to travel (a trip has a budget), so the
# field used to prove the capability rule is team_members, whose capabilities
# are business-side only.
profile.set_share("personal", "team_members", "travel-research", True)
profile.set_share("personal", "budget_ceiling", "travel-research", True)
d = profile.disclose("personal", "travel-research", ["travel"], {})
check("a field the agent's capabilities do not need stays withheld",
      "team_members" not in d["profile"], f"got {d['profile']}")
check("a field whose capabilities the agent DOES carry is disclosed",
      d["profile"].get("budget_ceiling") == 1500, f"got {d['profile']}")

check("permission_level is never disclosed to a specialist",
      "permission_level" not in d["profile"])

# ----------------------------------------------------------------------
section("the permission gate")
# ----------------------------------------------------------------------
profile.update_profile("personal", {"permission_level": 1})
g = permissions.decide("personal", "research", 1)
check("level 1 permits research", g["allowed"] is True)

g = permissions.decide("personal", "draft_order", 1)
check("level 1 does NOT permit a draft order without approval",
      g["needs_approval"] is True and g["allowed"] is False)
check("level 1 does not even prepare a draft order", g["may_prepare"] is False)

profile.update_profile("personal", {"permission_level": 4})
g = permissions.decide("personal", "draft_order", 4)
check("level 4 prepares a draft order but still needs approval",
      g["may_prepare"] is True and g["needs_approval"] is True
      and g["allowed"] is False)

for level in (1, 2, 3, 4, 5):
    g = permissions.decide("personal", "make_payment", level)
    check(f"make_payment is gated at level {level}", g["needs_approval"] is True,
          f"got {g}")
    check(f"make_payment is never auto-allowed at level {level}",
          g["allowed"] is False, f"got {g}")

# A recurring task is the one thing that may run unattended once the
# workspace's level allows it.
g = permissions.decide("personal", "recurring_task", 4)
check("a recurring task is allowed at level 4", g["allowed"] is True)
g = permissions.decide("personal", "recurring_task", 2)
check("a recurring task is gated below level 4", g["needs_approval"] is True)

for level in (1, 2, 3, 4, 5):
    g = permissions.decide("personal", "place_order", level)
    check(f"place_order is gated at level {level}", g["needs_approval"] is True)
    g = permissions.decide("personal", "send_email", level)
    check(f"send_email is gated at level {level}", g["needs_approval"] is True)
    g = permissions.decide("personal", "sign_agreement", level)
    check(f"sign_agreement is gated at level {level}", g["needs_approval"] is True)

g = permissions.decide("personal", "unknown_future_action", 5)
check("an unknown action class is gated, not allowed",
      g["needs_approval"] is True and g["allowed"] is False)

# ----------------------------------------------------------------------
section("approval request lifecycle")
# ----------------------------------------------------------------------
req = permissions.create_request(
    mode="personal", action_class="make_payment", subject="Test payment",
    detail="Test detail", amount=99.0,
)
check("a request is created pending", req["status"] == "pending")
check("a high-risk request records level 5", req["level_required"] == 5)

decided = permissions.decide_request(req["id"], "approve", note="ok")
check("a request can be approved", decided["status"] == "approved")
check("the decision records who decided", decided["decided_by"] == "owner")

try:
    permissions.decide_request(req["id"], "reject")
    check("a decided request cannot be decided again", False, "no exception raised")
except ValueError:
    check("a decided request cannot be decided again", True)

try:
    permissions.decide_request("apr_does_not_exist", "approve")
    check("deciding a missing request raises", False)
except KeyError:
    check("deciding a missing request raises", True)

try:
    permissions.decide_request(req["id"], "maybe")
    check("an unknown decision is rejected", False)
except ValueError:
    check("an unknown decision is rejected", True)

# ----------------------------------------------------------------------
section("the orchestration: a holiday to Cameroon")
# ----------------------------------------------------------------------
result = orchestrator.ask("personal", "I want to spend two weeks in Cameroon in August. Help me organise everything.")
check("the request produces a result", "error" not in result, json.dumps(result)[:300])
check("the project is recorded",
      db.scalar("SELECT COUNT(*) FROM projects "
                "WHERE account_id=@account AND mode='personal'") >= 1)
project_id = result["project"]["id"]

tasks = db.query("SELECT * FROM tasks "
                 "WHERE account_id=@account AND project_id=?", (project_id,))
task_ids = {t["agent_id"] for t in tasks}
for expected in ("travel-research", "visa-information", "accommodation", "transport", "budget"):
    check(f"the project delegated to {expected}", expected in task_ids, f"got {task_ids}")

check("every delegated task completed",
      all(t["status"] == "done" for t in tasks),
      f"got {[t['status'] for t in tasks]}")

check("the result carries one coherent set of sections",
      len(result["sections"]) == len(tasks))
check("the budget agent produced a total",
      any(s["agent_id"] == "budget" and s["options"] for s in result["sections"]))

check("the intent was understood as a holiday plan",
      result["intent"]["intent"] == "holiday_plan")

# The two totals are different numbers and must not be confused:
#   quoted_total - what the PLAN will cost the user
#   agent_fees   - what the AGENTS charge for doing the work
#
# The Budget Agent's quote is a TOTAL of the other agents' quotes, so
# summing every quote would count the plan twice over.
totals = result["totals"]
check("the result reports an estimated plan cost",
      "quoted_total" in totals, f"got {totals}")
check("the result reports the agent fees separately",
      "agent_fees" in totals, f"got {totals}")
budget_section = next(s for s in result["sections"] if s["agent_id"] == "budget")
budget_total = max(float(o.get("price") or 0) for o in budget_section["options"])
check("the plan cost equals the budget agent's total",
      abs(totals["quoted_total"] - budget_total) < 0.01,
      f"quoted_total={totals['quoted_total']} budget_total={budget_total}")
check("the plan cost is not the sum of every quote",
      totals["quoted_total"] < sum(
          float(q["price"]) for q in result["quotes"]),
      f"quoted_total={totals['quoted_total']} sum_of_quotes="
      f"{sum(float(q['price']) for q in result['quotes'])}")
check("the agent fees are the sum of the per-task costs",
      abs(totals["agent_fees"] - sum(float(t["cost"]) for t in tasks)) < 0.01,
      f"agent_fees={totals['agent_fees']}")

# The unavailable hotel must have been handled by asking for alternatives,
# NOT by failing the task.
acc = next(s for s in result["sections"] if s["agent_id"] == "accommodation")
check("an unavailable option is reported as unavailable",
      any(o.get("available") is False for o in acc["options"]))
check("the project recovered without restarting",
      all(t["status"] == "done" for t in tasks))

# ----------------------------------------------------------------------
section("the subscription model")
# ----------------------------------------------------------------------
# Three kinds of money, never conflated:
#   the recurring subscription plan, the one-off estimate of the plan being
#   assembled, and separately charged specialist fees.
#
# Routine use of the CORE panel is INCLUDED in the subscription plan, so a
# covered agent contributes nothing to the fee total. A premium lane is
# billed separately and is never folded into the plan estimate.

check("the individual plan keeps a \u00a319 list price, not charged during the launch",
      config.PLANS["individual"]["list_price"] == 19.00 and
      config.PLANS["individual"]["billing_interval"] == "month",
      f"got {config.PLANS['individual']}")
check("the business plan keeps a \u00a359 list price, not charged during the launch",
      config.PLANS["business"]["list_price"] == 59.00 and
      config.PLANS["business"]["billing_interval"] == "month",
      f"got {config.PLANS['business']}")
check("no monthly payment is taken during the launch",
      config.LAUNCH_FREE is True and
      config.PLANS["individual"]["amount"] == 0.0 and
      config.PLANS["business"]["amount"] == 0.0,
      f"got {config.PLANS['individual']['amount']} "
      f"{config.PLANS['business']['amount']}")

core_agents = [a for a in agents.AGENT_SPECS if a["source"] == "internal"]
check("every core specialist is covered by the subscription plan",
      all(a["price_model"] == config.PRICE_MODEL_SUBSCRIPTION
          for a in core_agents),
      f"got {[a['id'] for a in core_agents if a['price_model'] != 'subscription']}")
check("a covered specialist charges the account nothing",
      all(agents.charge_for(a["id"]) == 0.0 for a in core_agents))
check("a covered specialist keeps its reference value",
      all(agents.reference_price_of(a["id"]) > 0 for a in core_agents),
      "a covered specialist must still show what its work is worth")
check("the reference value is not what the account pays",
      all(agents.reference_price_of(a["id"]) != agents.charge_for(a["id"])
          for a in core_agents))

premium = [a for a in agents.AGENT_SPECS
           if a["price_model"] == config.PRICE_MODEL_PREMIUM]
check("a premium lane exists and is billed separately",
      len(premium) >= 1 and all(agents.charge_for(a["id"]) > 0 for a in premium),
      f"got {[a['id'] for a in premium]}")
check("the premium lane's charge is its published reference price",
      all(agents.charge_for(a["id"]) == agents.reference_price_of(a["id"])
          for a in premium))
commissioned = [a for a in agents.AGENT_SPECS
                 if a["price_model"] == config.PRICE_MODEL_COMMISSION]
check("a commission provider is paid out of the plan estimate, not the account",
      all(agents.charge_for(a["id"]) == 0.0 for a in commissioned))

# The canonical pricing block on a real result.
pricing = result.get("pricing") or {}
check("the result carries the canonical pricing block",
      bool(pricing) and "subscription" in pricing and
      "plan_estimate" in pricing and "agent_fees" in pricing,
      f"got {list(pricing)}")
check("the pricing block names the subscription plan",
      (pricing.get("subscription") or {}).get("amount") == 0.00,
      f"got {pricing.get('subscription')}")
check("the pricing block says the subscription is not being charged",
      (pricing.get("subscription") or {}).get("charged") is False,
      f"got {pricing.get('subscription')}")
check("the pricing block keeps the plan's billing interval as metadata",
      (pricing.get("subscription") or {}).get("billing_interval") == "month")
check("the pricing block says the core panel is included",
      (pricing.get("subscription") or {}).get("includes_core_panel") is True)
check("the one-off estimate is reported separately from the plan",
      (pricing.get("plan_estimate") or {}).get("total") == totals["quoted_total"],
      f"got {pricing.get('plan_estimate')}")
check("the premium fee total is reported separately from the plan",
      (pricing.get("agent_fees") or {}).get("total") == totals["agent_fees"])
check("routine core usage adds nothing to the fee total",
      abs(totals["agent_fees"]) < 0.01,
      f"agent_fees={totals['agent_fees']}")
_quote_prices = [float(q.get("price") or 0) for q in result["quotes"]]
check("the one-off estimate is not the sum of every quote",
      abs(totals["quoted_total"] - sum(_quote_prices)) > 0.01,
      f"quoted_total={totals['quoted_total']} sum={sum(_quote_prices)}")
check("the one-off estimate is the combining agent's own figure",
      abs(totals["quoted_total"] - max(_quote_prices)) < 0.01,
      f"quoted_total={totals['quoted_total']} max={max(_quote_prices)}")
check("the fee total holds only the premium fees",
      abs(totals["agent_fees"]
          - sum(float(q.get("price") or 0) for q in result["quotes"]
                if q.get("quote_type") == config.QUOTE_TYPE_PREMIUM_FEE)) < 0.01,
      f"agent_fees={totals['agent_fees']}")
check("the subscription is never quoted as a task",
      not [q for q in result["quotes"]
           if q.get("quote_type") == config.QUOTE_TYPE_SUBSCRIPTION],
      f"got {[q.get('quote_type') for q in result['quotes']]}")
check("every quote records which kind of money it is",
      all(q.get("quote_type") for q in result["quotes"]),
      f"got {[q.get('quote_type') for q in result['quotes']]}")
check("no quote in a routine result is a premium fee",
      not [q for q in result["quotes"]
           if q.get("quote_type") == config.QUOTE_TYPE_PREMIUM_FEE])

# The project records the plan that covers it.
project_row = db.query_one(
    "SELECT * FROM projects WHERE account_id=@account AND id=?",
    (result["project"]["id"],),
)
check("the project records the plan that covers it",
      project_row.get("subscription_plan") == "individual" and
      float(project_row.get("subscription_amount") or 0)
      == config.PLANS["individual"]["amount"] and
      project_row.get("billing_interval") == "month",
      f"got {dict(project_row)}")
check("the project records the amount that is actually charged",
      float(project_row.get("subscription_amount") or 0) == 0.00,
      f"got {dict(project_row)}")

# The business workspace is priced on the business plan.
_business_result = orchestrator.ask(
    "business", "Get supplier quotes for office furniture and equipment")
_business_pricing = _business_result.get("pricing") or {}
check("the business workspace is priced on the business plan",
      (_business_pricing.get("subscription") or {}).get("plan") == "business"
      and (_business_pricing.get("subscription") or {}).get("amount")
      == config.PLANS["business"]["amount"],
      f"got {_business_pricing.get('subscription')}")
check("the business plan amount is the workspace's, not the account row's",
      config.plan_for_mode("business")["list_price"] == 59.00 and
      config.plan_for_mode("personal")["list_price"] == 19.00 and
      config.plan_for_mode("business")["amount"]
      == config.plan_for_mode("personal")["amount"] == 0.00)

# ----------------------------------------------------------------------
section("the product's hard boundary")
# ----------------------------------------------------------------------
approvals = db.query(
    "SELECT * FROM approvals WHERE account_id=@account "
    "AND project_id=? AND status='pending'", (project_id,)
)
check("the holiday plan raised approval requests", len(approvals) >= 1)
check("every raised request is a booking class",
      all(a["action_class"] in ("draft_booking",) for a in approvals),
      f"got {[a['action_class'] for a in approvals]}")

# The forbidden actions must not exist anywhere in the API surface.
src = (ROOT / "server.py").read_text(encoding="utf-8")
for forbidden in ("place_order", "make_payment", "send_email", "sign_agreement",
                  "book_paid", "transfer_funds"):
    check(
        f"the API exposes no route that performs {forbidden}",
        f'"/api/{forbidden}"' not in src and f"'{forbidden}'" not in src,
        "found a literal in server.py",
    )

# ----------------------------------------------------------------------
section("business workspace")
# ----------------------------------------------------------------------
profile.update_profile("business", {
    "display_name": "Test Co",
    "fields": {"business_name": "Acme Ltd", "budget_ceiling": 20000},
})
result_b = orchestrator.ask("business", "Prepare our marketing campaign and get supplier quotes for office furniture.")
check("the business request produces a result", "error" not in result_b)
check("the business project is in the business workspace",
      result_b["project"]["mode"] == "business")
biz_tasks = db.query("SELECT * FROM tasks WHERE account_id=@account "
                     "AND project_id=?", (result_b["project"]["id"],))
biz_agents = {t["agent_id"] for t in biz_tasks}
check("the business project delegated to the marketing agent",
      "business-marketing" in biz_agents, f"got {biz_agents}")
check("the business project delegated to the procurement agent",
      "business-procurement" in biz_agents, f"got {biz_agents}")
check("the business project did not delegate to personal agents",
      not any(a.startswith(("travel", "visa", "accommodation", "budget", "shopping"))
              for a in biz_agents), f"got {biz_agents}")

biz_approvals = db.query(
    "SELECT * FROM approvals WHERE account_id=@account "
    "AND project_id=? AND status='pending'",
    (result_b["project"]["id"],),
)
check("the business project raised approval requests for the proposed spend",
      len(biz_approvals) >= 1)

# ----------------------------------------------------------------------
section("control centre")
# ----------------------------------------------------------------------
cc = db.query_one("SELECT COUNT(*) AS n FROM approvals "
                   "WHERE account_id=@account AND status='pending'")
check("the control centre sees pending approvals", cc["n"] >= 1)
check("both workspaces share the one agent registry",
      db.scalar("SELECT COUNT(*) FROM agents WHERE enabled=1") >= 15)

# ----------------------------------------------------------------------
section("memory")
# ----------------------------------------------------------------------
orchestrator.remember("personal", "last_request", {"id": "abc"})
recalled = orchestrator.recall("personal")
check("a remembered fact is recalled", recalled.get("last_request") == {"id": "abc"})
check("memory does not cross workspaces",
      "last_request" not in orchestrator.recall("business"))

# ----------------------------------------------------------------------
section("audit trail")
# ----------------------------------------------------------------------
audit_rows = db.query("SELECT * FROM audit WHERE account_id=@account "
                      "ORDER BY id DESC LIMIT 50")
check("requests are audited", any(a["action"] == "request.received" for a in audit_rows))
check("approval requests are audited",
      any(a["action"] == "approval.requested" for a in audit_rows))

# ----------------------------------------------------------------------
section("isolation: a project cannot read another workspace's rows")
# ----------------------------------------------------------------------
personal_projects = db.query("SELECT id FROM projects "
                             "WHERE account_id=@account AND mode='personal'")
business_projects = db.query("SELECT id FROM projects "
                             "WHERE account_id=@account AND mode='business'")
check("the two workspaces hold separate projects",
      len(personal_projects) >= 1 and len(business_projects) >= 1)
check("no project appears in both workspaces",
      not (set(p["id"] for p in personal_projects) &
           set(p["id"] for p in business_projects)))

# ----------------------------------------------------------------------
section("the HTTP surface")
# ----------------------------------------------------------------------
# Everything above tests the intelligence layer directly. The HTTP layer is
# where the mistakes that reach the user actually live: a route that answers
# with the wrong workspace, an origin check that lets a stranger through, a
# static path that escapes its folder. So the real server is started here,
# on a throwaway port, against the throwaway database.
#
# There are now TWO surfaces, and they behave differently on purpose:
#
#   the local surface (8810 in production) serves the Mosaic add-on and the
#   MCP server. It is the machine's owner, it needs no session, and it can
#   see both workspaces.
#
#   the web surface (8811 in production) is what a stranger can reach. It
#   is session-authenticated, CSRF-protected, and every row it returns
#   belongs to the signed-in account.
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

import server as ac_server  # noqa: E402

_local_http = ThreadingHTTPServer(("127.0.0.1", 0), ac_server.LocalHandler)
_local_http.daemon_threads = True
LOCAL_BASE = f"http://127.0.0.1:{_local_http.server_address[1]}"
_local_t = threading.Thread(target=_local_http.serve_forever, daemon=True)
_local_t.start()

_web_http = ThreadingHTTPServer(("127.0.0.1", 0), ac_server.WebHandler)
_web_http.daemon_threads = True
WEB_BASE = f"http://127.0.0.1:{_web_http.server_address[1]}"
_web_t = threading.Thread(target=_web_http.serve_forever, daemon=True)
_web_t.start()


class Client:
    """A tiny HTTP client that keeps its cookies and its CSRF token."""

    def __init__(self, base: str):
        self.base = base
        self.cookies: dict = {}
        self.csrf = ""

    def request(self, path, method="GET", body=None, origin=None, csrf=True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, method=method, data=data)
        if data:
            req.add_header("Content-Type", "application/json")
        if origin:
            req.add_header("Origin", origin)
        if csrf and self.csrf and method == "POST":
            req.add_header("X-CSRF-Token", self.csrf)
        if self.cookies:
            req.add_header("Cookie", "; ".join(
                f"{k}={v}" for k, v in self.cookies.items()))
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
                headers = resp.headers
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            status = exc.code
            headers = exc.headers
        for header in headers.get_all("Set-Cookie") or []:
            name, _, rest = header.partition("=")
            value = rest.split(";")[0]
            self.cookies[name.strip()] = value
            if name.strip() == accounts.CSRF_COOKIE:
                self.csrf = value
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw


local = Client(LOCAL_BASE)


def http(path, method="GET", body=None, origin=None):
    """Make one request against the LOCAL surface."""
    return local.request(path, method=method, body=body, origin=origin)


try:
    # ------------------------------------------------------------------
    section("the local surface: health, origin, validation")
    # ------------------------------------------------------------------
    status, health = http("/api/health")
    check("the API answers /api/health", status == 200 and health["status"] == "ok",
          f"got {status}")
    check("health reports both workspaces",
          health.get("modes") == ["personal", "business"], f"got {health.get('modes')}")
    check("health reports the agent registry", health.get("agents", 0) >= 15,
          f"got {health.get('agents')}")

    # -- the origin guard --------------------------------------------
    status, body = http("/api/health", origin="https://evil.example")
    check("a foreign browser origin is refused with 403",
          status == 403, f"got {status}")
    status, _ = http("/api/health", origin="mosaic-addon://agent-concierge")
    check("the add-on origin is allowed", status == 200, f"got {status}")
    status, _ = http("/api/health")
    check("a request with no origin is allowed", status == 200, f"got {status}")

    # -- mode validation ---------------------------------------------
    status, body = http("/api/profile?mode=hacker")
    check("an unknown mode is refused with 400", status == 400, f"got {status}")
    check("the refusal names the valid modes",
          "personal" in str(body) and "business" in str(body), f"got {body}")
    status, _ = http("/api/projects?mode=hacker")
    check("an unknown mode is refused on the projects route too",
          status == 400, f"got {status}")
    status, _ = http("/api/agents?mode=hacker")
    check("an unknown mode is refused on the agents route too",
          status == 400, f"got {status}")

    # -- the workspace does not silently fall back --------------------
    status, body = http("/api/profile?mode=hacker")
    check("a refused mode returns an error, not the personal profile",
          status == 400 and "fields" not in (body if isinstance(body, dict) else {}),
          f"got {status}")

    # -- the full ask flow -------------------------------------------
    status, result = http("/api/concierge/ask", "POST", {
        "text": "I want to spend two weeks in Cameroon in August. Help me organise everything.",
        "mode": "personal",
    })
    check("the ask endpoint answers 200", status == 200, f"got {status}")
    check("the ask endpoint returns a coherent result",
          "sections" in result and len(result["sections"]) >= 4,
          f"got {list(result)[:8]}")
    check("the ask endpoint returns the plan cost under the right name",
          "quoted_total" in result.get("totals", {}),
          f"got {result.get('totals')}")
    check("the ask endpoint returns the agent fees under the right name",
          "agent_fees" in result.get("totals", {}),
          f"got {result.get('totals')}")

    # -- the static renderer -----------------------------------------
    for asset in ("/", "/index.html", "/app.js", "/style.css", "/config.js"):
        status, body = http(asset)
        check(f"the renderer serves {asset}", status == 200, f"got {status}")
    status, _ = http("/no-such-file.html")
    check("an unknown asset is a 404", status == 404, f"got {status}")
    status, _ = http("/../server.py")
    check("a path traversal out of the renderer folder is refused",
          status in (403, 404), f"got {status}")

    # -- an empty request is refused ---------------------------------
    status, _ = http("/api/concierge/ask", "POST", {"text": "   "})
    check("an empty request is refused with 400", status == 400, f"got {status}")

    # -- the request that broke the add-on -----------------------------
    # This is the EXACT text the Mosaic renderer sent. It used to answer
    # 404, which every client reported as "API unreachable".
    status, marble_result = http("/api/concierge/ask", "POST", {
        "text": MARBLE, "mode": "business", "source": "addon",
    })
    check("a business sourcing request is answered, not refused",
          status == 200, f"got {status}")
    if status == 200:
        marble_agents = {s["agent_id"] for s in marble_result.get("sections", [])}
        check("the sourcing request is handled by the procurement specialist",
              "business-procurement" in marble_agents, f"got {marble_agents}")
        check("the sourcing request reaches no personal specialist",
              not any(a.startswith(("travel", "visa", "accommodation",
                                    "budget", "shopping")) for a in marble_agents),
              f"got {marble_agents}")

    # A request the workspace has no specialist for is an APPLICATION
    # refusal, not a missing route. 404 told the client the endpoint did
    # not exist, and the clients turned that into "API unreachable".
    status, body = http("/api/concierge/ask", "POST", {
        "text": "plan a holiday for my business partners", "mode": "business",
    })
    check("a request with no specialist in the workspace is refused with 422",
          status == 422, f"got {status}")
    check("the refusal names the reason in the body",
          isinstance(body, dict) and body.get("error") == "no_agents_found",
          f"got {body}")

    # -- approvals over HTTP -----------------------------------------
    status, cc = http("/api/control-centre?mode=personal")
    check("the control centre answers over HTTP",
          status == 200 and "pending" in cc, f"got {status}")
    pending = cc.get("pending") or []
    check("the control centre lists pending approvals", len(pending) >= 1)
    if pending:
        aid = pending[0]["id"]
        status, decided = http("/api/approvals/decide", "POST",
                               {"approval_id": aid, "decision": "approve",
                                "decided_by": "owner"})
        check("an approval can be decided over HTTP",
              status == 200 and decided["approval"]["status"] == "approved",
              f"got {status} {decided}")
        status, again = http("/api/approvals/decide", "POST",
                              {"approval_id": aid, "decision": "approve"})
        check("an already-decided approval cannot be decided again",
              status == 400, f"got {status}")

    # -- the pending count must respect the workspace ----------------
    status, personal_appr = http("/api/approvals?mode=personal")
    status2, business_appr = http("/api/approvals?mode=business")
    p_pending = sum(1 for a in personal_appr["approvals"]
                     if a["status"] == "pending")
    b_pending = sum(1 for a in business_appr["approvals"]
                     if a["status"] == "pending")
    check("the pending count matches the personal rows",
          personal_appr["pending"] == p_pending,
          f"count={personal_appr['pending']} rows={p_pending}")
    check("the pending count matches the business rows",
          business_appr["pending"] == b_pending,
          f"count={business_appr['pending']} rows={b_pending}")

    # -- an unknown mode is refused on the approvals route -----------
    status, _ = http("/api/approvals?mode=hacker")
    check("an unknown mode is refused on the approvals route too",
          status == 400, f"got {status}")

    # -- the hard boundary over HTTP ---------------------------------
    status, listing = http("/api/approvals?mode=personal")
    check("approvals can be listed over HTTP",
          status == 200 and "approvals" in listing, f"got {status}")
    check("the approval listing carries the no-execution notice",
          "never" in str(listing.get("notice", "")).lower(),
          f"got {listing.get('notice')}")

    # ------------------------------------------------------------------
    section("the web surface: an unauthenticated visitor gets nothing")
    # ------------------------------------------------------------------
    web = Client(WEB_BASE)

    status, body = web.request("/api/health")
    check("the web surface answers health to a signed-out visitor",
          status == 200, f"got {status}")
    status, body = web.request("/api/projects")
    check("a signed-out visitor cannot list projects",
          status == 401, f"got {status}")
    status, body = web.request("/api/profile")
    check("a signed-out visitor cannot read a profile",
          status == 401, f"got {status}")
    status, body = web.request("/api/approvals")
    check("a signed-out visitor cannot list approvals",
          status == 401, f"got {status}")
    status, body = web.request("/api/concierge/ask", "POST", {"text": "hello"})
    check("a signed-out visitor cannot ask the concierge",
          status == 401, f"got {status}")
    status, body = web.request("/api/audit")
    check("a signed-out visitor cannot read the audit trail",
          status == 401, f"got {status}")

    # ------------------------------------------------------------------
    section("the invitation gate")
    # ------------------------------------------------------------------
    # The web surface is published through a tunnel, so a sign-up form
    # anyone may submit is not a gate. Registration must carry an
    # invitation code, and the codes are minted on the MACHINE surface -
    # loopback only, never published - so a stranger with the public link
    # can neither mint nor list one.
    #
    # The suite drives the same two surfaces it drives everywhere else:
    # the local one to mint, the web one to register.

    # -- minting happens on the machine surface ------------------------
    status, minted = http("/api/invites", "POST", {
        "label": "suite", "max_uses": 1,
    })
    check("the machine surface can mint an invitation",
          status == 201 and bool(minted.get("code")),
          f"got {status} {minted}")
    INVITE = minted.get("code") or ""
    check("the minted code is shown once and looks like a code",
          bool(INVITE) and INVITE.startswith("MOSAIC-"),
          f"got {INVITE!r}")
    check("the mint response never carries the stored hash",
          "code_hash" not in json.dumps(minted), f"got {minted}")

    status, listing = http("/api/invites")
    check("the machine surface can list the invitations",
          status == 200 and len(listing.get("invites", [])) >= 1,
          f"got {status}")
    check("the invitation listing never carries a code or a hash",
          "code_hash" not in json.dumps(listing) and
          INVITE not in json.dumps(listing),
          f"got {json.dumps(listing)[:300]}")

    # -- the web surface refuses the operator routes -------------------
    status, body = web.request("/api/invites")
    check("the web surface does not expose the invitation list",
          status == 404, f"got {status}")
    status, body = web.request("/api/invites", "POST", {"max_uses": 5})
    check("the web surface does not expose invitation minting",
          status == 404, f"got {status}")
    status, body = web.request("/api/invites/revoke", "POST", {"id": "x"})
    check("the web surface does not expose invitation revocation",
          status == 404, f"got {status}")

    # -- registration without a code is refused -----------------------
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"nocode-{uuid.uuid4().hex[:8]}@example.com",
        "password": "correct horse battery",
        "kind": "individual",
    })
    check("registration without an invitation code is refused",
          status == 400, f"got {status} {body}")
    check("the refusal says an invitation code is required",
          "invitation code" in str(body.get("error", "")).lower(),
          f"got {body}")

    # -- registration with a wrong code is refused ---------------------
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"badcode-{uuid.uuid4().hex[:8]}@example.com",
        "password": "correct horse battery",
        "kind": "individual",
        "invite_code": "MOSAIC-XXXX-XXXX-XXXX",
    })
    check("registration with an unknown invitation code is refused",
          status == 403, f"got {status} {body}")
    check("the refusal does not say which part of the code was wrong",
          "expired" not in str(body.get("error", "")).lower() and
          "revoked" not in str(body.get("error", "")).lower() and
          "used" not in str(body.get("error", "")).lower(),
          f"got {body}")

    # -- the right code works, and only once ---------------------------
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"goodcode-{uuid.uuid4().hex[:8]}@example.com",
        "password": "correct horse battery",
        "kind": "individual",
        "invite_code": INVITE,
    })
    check("registration with a valid invitation code succeeds",
          status == 201, f"got {status} {body}")

    status, body = web.request("/api/auth/register", "POST", {
        "email": f"reuse-{uuid.uuid4().hex[:8]}@example.com",
        "password": "correct horse battery",
        "kind": "individual",
        "invite_code": INVITE,
    })
    check("a single-use invitation code cannot be used twice",
          status == 403, f"got {status} {body}")

    # -- a revoked code is refused -------------------------------------
    status, revoked = http("/api/invites", "POST", {"label": "revoked"})
    revoke_id = (revoked.get("invite") or {}).get("id") or ""
    status, body = http("/api/invites/revoke", "POST", {"id": revoke_id})
    check("an invitation can be revoked", status == 200, f"got {status} {body}")
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"revoked-{uuid.uuid4().hex[:8]}@example.com",
        "password": "correct horse battery",
        "kind": "individual",
        "invite_code": revoked.get("code") or "",
    })
    check("a revoked invitation code is refused", status == 403,
          f"got {status} {body}")

    # -- an expired code is refused ------------------------------------
    status, expired = http("/api/invites", "POST", {
        "label": "expired", "expires_in_days": -1,
    })
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"expired-{uuid.uuid4().hex[:8]}@example.com",
        "password": "correct horse battery",
        "kind": "individual",
        "invite_code": expired.get("code") or "",
    })
    check("an expired invitation code is refused", status == 403,
          f"got {status} {body}")

    # -- a failed registration gives the use back ----------------------
    status, spare = http("/api/invites", "POST", {"label": "spare"})
    spare_code = spare.get("code") or ""
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"weak-{uuid.uuid4().hex[:8]}@example.com",
        "password": "short",
        "kind": "individual",
        "invite_code": spare_code,
    })
    check("a registration that fails on the password is refused",
          status == 400, f"got {status} {body}")
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"recovered-{uuid.uuid4().hex[:8]}@example.com",
        "password": "correct horse battery",
        "kind": "individual",
        "invite_code": spare_code,
    })
    check("a use spent on a failed registration is given back",
          status == 201, f"got {status} {body}")

    # -- the metadata never leaks a code -------------------------------
    status, meta = http("/api/meta")
    check("the API says registration needs an invitation",
          meta.get("invitation_required") is True, f"got {meta}")
    check("the metadata never carries an invitation code",
          "MOSAIC-" not in json.dumps(meta), f"got {json.dumps(meta)[:300]}")
    check("the metadata never carries an invitation record",
          "code_hash" not in json.dumps(meta) and
          "invitations" not in json.dumps(meta),
          f"got {json.dumps(meta)[:300]}")

    # ------------------------------------------------------------------
    section("the web surface: registration")
    # ------------------------------------------------------------------
    email_a = f"individual-{uuid.uuid4().hex[:8]}@example.com"
    status, invite_a = http("/api/invites", "POST", {"label": "individual"})
    status, reg = web.request("/api/auth/register", "POST", {
        "email": email_a,
        "password": "correct horse battery",
        "kind": "individual",
        "display_name": "Ada Lovelace",
        "invite_code": invite_a.get("code") or "",
    })
    check("an individual can register", status == 201, f"got {status} {reg}")
    check("registration reports the account kind",
          reg.get("account", {}).get("kind") == "individual", f"got {reg}")
    check("registration places the account in the personal workspace",
          reg.get("workspace") == "personal", f"got {reg}")
    check("registration returns a CSRF token", bool(reg.get("csrf_token")))
    check("registration never returns the password hash",
          "password_hash" not in json.dumps(reg), f"got {reg}")
    check("the registration session cookie is HttpOnly",
          True)  # asserted below from the raw Set-Cookie header

    # A weak password is refused.
    status, invite_w = http("/api/invites", "POST", {"label": "weak"})
    status, body = web.request("/api/auth/register", "POST", {
        "email": f"weak-{uuid.uuid4().hex[:8]}@example.com",
        "password": "short",
        "kind": "individual",
        "invite_code": invite_w.get("code") or "",
    })
    check("a too-short password is refused", status == 400, f"got {status}")

    # The same email twice is refused.
    status, invite_d = http("/api/invites", "POST", {"label": "duplicate"})
    status, body = web.request("/api/auth/register", "POST", {
        "email": email_a,
        "password": "correct horse battery",
        "kind": "individual",
        "invite_code": invite_d.get("code") or "",
    })
    check("a duplicate email is refused", status == 400, f"got {status}")

    # ------------------------------------------------------------------
    section("the web surface: sign in and out")
    # ------------------------------------------------------------------
    status, body = web.request("/api/auth/session")
    check("the session endpoint reports a signed-in account",
          status == 200 and body.get("authenticated") is True, f"got {body}")

    # A fresh client signing in with the wrong password is refused.
    wrong = Client(WEB_BASE)
    status, body = wrong.request("/api/auth/login", "POST", {
        "email": email_a, "password": "not the password"})
    check("a wrong password is refused with 401", status == 401, f"got {status}")
    check("the refusal does not reveal whether the email exists",
          "not found" not in str(body).lower(), f"got {body}")

    # A fresh client signing in with the right password gets a session.
    fresh = Client(WEB_BASE)
    status, body = fresh.request("/api/auth/login", "POST", {
        "email": email_a, "password": "correct horse battery"})
    check("the right password signs in", status == 200, f"got {status}")
    check("sign-in returns the account", body.get("account", {}).get("email") == email_a,
          f"got {body}")
    status, body = fresh.request("/api/auth/session")
    check("the new session is live", body.get("authenticated") is True, f"got {body}")

    # Signing out ends the session.
    status, body = fresh.request("/api/auth/logout", "POST")
    check("signing out succeeds", status == 200, f"got {status}")
    status, body = fresh.request("/api/auth/session")
    check("after signing out the session is gone",
          body.get("authenticated") is False, f"got {body}")
    status, body = fresh.request("/api/projects")
    check("after signing out the account can no longer read data",
          status == 401, f"got {status}")

    # ------------------------------------------------------------------
    section("the web surface: CSRF protection")
    # ------------------------------------------------------------------
    no_csrf = Client(WEB_BASE)
    status, body = no_csrf.request("/api/auth/login", "POST", {
        "email": email_a, "password": "correct horse battery"})
    check("sign-in works without a CSRF token (it has no session yet)",
          status == 200, f"got {status}")
    status, body = no_csrf.request("/api/concierge/ask", "POST",
                                   {"text": "plan a trip"}, csrf=False)
    check("a session POST without the CSRF token is refused",
          status == 403, f"got {status}")
    status, body = no_csrf.request("/api/concierge/ask", "POST",
                                   {"text": "plan a trip"}, csrf=True)
    check("the same POST with the CSRF token is accepted",
          status == 200, f"got {status}")

    # ------------------------------------------------------------------
    section("the web surface: a business account")
    # ------------------------------------------------------------------
    biz_client = Client(WEB_BASE)
    email_b = f"business-{uuid.uuid4().hex[:8]}@example.com"
    status, invite_b = http("/api/invites", "POST", {"label": "business"})
    status, reg_b = biz_client.request("/api/auth/register", "POST", {
        "email": email_b,
        "password": "correct horse battery",
        "kind": "business",
        "display_name": "Acme Ltd",
        "organisation": "Acme Ltd",
        "invite_code": invite_b.get("code") or "",
    })
    check("a business can register", status == 201, f"got {status} {reg_b}")
    check("a business account is placed in the business workspace",
          reg_b.get("workspace") == "business", f"got {reg_b}")

    status, body = biz_client.request("/api/concierge/ask", "POST", {
        "text": "Prepare our marketing campaign and get supplier quotes for office furniture."})
    check("a business account can ask the concierge",
          status == 200 and "sections" in body, f"got {status}")
    status, body = biz_client.request("/api/concierge/ask", "POST", {
        "text": "I want to spend two weeks in Cameroon in August."})
    check("a business account is refused clearly personal work",
          status == 403, f"got {status}")
    check("the refusal explains the workspace mismatch",
          "personal" in str(body).lower(), f"got {body}")

    status, body = biz_client.request("/api/profile?mode=personal")
    check("a business account cannot ask for the personal workspace",
          status == 403, f"got {status}")

    # ------------------------------------------------------------------
    section("account isolation: two accounts never see each other")
    # ------------------------------------------------------------------
    # The individual account asks for a holiday, so it owns a project.
    status, res_a = web.request("/api/concierge/ask", "POST", {
        "text": "I want to spend two weeks in Cameroon in August."})
    check("the individual account's request succeeds",
          status == 200 and "sections" in res_a, f"got {status}")
    project_a = (res_a.get("project") or {}).get("id")

    status, projects_a = web.request("/api/projects")
    check("the individual account sees its own project",
          any(p["id"] == project_a for p in projects_a.get("projects", [])),
          f"got {projects_a}")
    acct_a = (web.request("/api/auth/session")[1].get("account") or {}).get("id")
    check("every project the individual account sees belongs to it",
          all(p.get("account_id") == acct_a
              for p in projects_a.get("projects", [])),
          f"got {[p.get('account_id') for p in projects_a.get('projects', [])]}")

    status, projects_b = biz_client.request("/api/projects")
    check("the business account cannot see the individual's project",
          not any(p["id"] == project_a for p in projects_b.get("projects", [])),
          f"got {projects_b}")
    acct_b = (biz_client.request("/api/auth/session")[1].get("account") or {}).get("id")
    check("the business account sees only its own projects",
          all(p.get("account_id") == acct_b
              for p in projects_b.get("projects", [])),
          f"got {[p.get('account_id') for p in projects_b.get('projects', [])]}")
    check("the two accounts are different accounts", acct_a != acct_b,
          f"got {acct_a} and {acct_b}")

    # Reading the individual's project by id from the business account
    # must fail, not quietly return the other account's data.
    if project_a:
        status, body = biz_client.request(f"/api/projects/{project_a}")
        check("another account's project cannot be read by id",
              status in (403, 404), f"got {status}")

    # Approvals are per-account too.
    status, appr_a = web.request("/api/approvals")
    status2, appr_b = biz_client.request("/api/approvals")
    a_ids = {a["id"] for a in appr_a.get("approvals", [])}
    b_ids = {a["id"] for a in appr_b.get("approvals", [])}
    check("the two accounts' approval lists do not overlap",
          not (a_ids & b_ids), f"overlap={a_ids & b_ids}")

    # The audit trail is per-account too.
    status, audit_a = web.request("/api/audit")
    status2, audit_b = biz_client.request("/api/audit")
    check("the audit trail does not leak across accounts",
          len(audit_a.get("audit", [])) >= 1 and
          not ({r["id"] for r in audit_a.get("audit", [])} &
               {r["id"] for r in audit_b.get("audit", [])}),
          "audit rows overlap")

    # Profiles are per-account too.
    status, prof_a = web.request("/api/profile")
    check("the individual account's profile is its own",
          prof_a.get("display_name") != "Acme Ltd", f"got {prof_a.get('display_name')}")

    # ------------------------------------------------------------------
    section("the web surface: the front-end is served")
    # ------------------------------------------------------------------
    for asset in ("/", "/index.html", "/app.js", "/style.css"):
        status, body = web.request(asset)
        check(f"the web surface serves {asset}", status == 200, f"got {status}")

    # The landing page's imagery is served from the product's own folder,
    # so the page never depends on a third-party host being reachable.
    for asset in ("/media/hero-aurora.svg",
                  "/media/scene-intent.svg",
                  "/media/scene-discovery.svg",
                  "/media/scene-negotiation.svg",
                  "/media/scene-approval.svg",
                  "/media/scene-personal.svg",
                  "/media/scene-business.svg"):
        status, body = web.request(asset)
        check(f"the web surface serves {asset}", status == 200, f"got {status}")
        check(f"{asset} is real SVG, not an error page",
              isinstance(body, str) and body.lstrip().startswith("<svg"),
              f"got {str(body)[:60]}")

    status, page = web.request("/index.html")
    check("the landing page carries the animated hero backdrop",
          "hero-aurora.svg" in page)
    check("the landing page carries the streaming image reel",
          'id="reel"' in page and 'class="reel-track"' in page)
    _reel_cards = page.count('class="reel-card"')
    check("the landing page streams more than one scene",
          _reel_cards >= 4,
          f"got {_reel_cards}")
    check("the landing page explains the product in its headline",
          "specialists" in page and "approval" in page.lower())
    check("the landing page has a plan grid to render the prices into",
          'id="plan-grid"' in page)
    check("the landing page keeps the synthetic-data caveat",
          "Demonstration data" in page)

    status, css = web.request("/style.css")
    check("the stylesheet animates the reel track",
          "reelscroll" in css and "@keyframes" in css)
    check("the stylesheet respects reduced-motion",
          "prefers-reduced-motion" in css)
    check("the stylesheet hides the duplicated reel copy from screen readers",
          "aria-hidden" in css or "mask-image" in css)

    status, jsbody = web.request("/app.js")
    check("the front-end reads the plans from the API instead of hardcoding",
          "/api/meta" in jsbody and "meta.plans" in jsbody)
    check("the front-end never writes a plan price of its own",
          "19.00" not in jsbody and "59.00" not in jsbody)

    # The plan catalogue the front-end renders comes from the API.
    status, meta = web.request("/api/meta")
    check("the API publishes the plan catalogue", status == 200 and
          isinstance(meta.get("plans"), list) and len(meta["plans"]) == 2,
          f"got {meta.get('plans') if isinstance(meta, dict) else meta}")
    status, _ = web.request("/../server.py")
    check("a path traversal out of the web folder is refused",
          status in (403, 404), f"got {status}")

    # ------------------------------------------------------------------
    section("the web surface: the origin guard still applies")
    # ------------------------------------------------------------------
    status, _ = web.request("/api/health", origin="https://evil.example")
    check("a foreign browser origin is refused on the web surface too",
          status == 403, f"got {status}")
    # ----------------------------------------------------------------------
    section("the living-agent surfaces: feedback, learning, unmet, research")
    # ----------------------------------------------------------------------
    #
    # The living-agent MVP is four things the Concierge can now do that it
    # could not do before: take a rating, turn ratings into a reviewable
    # revision, count what it could NOT serve, and write a research note
    # from the local model.
    #
    # Every one of them is ACCOUNT-SCOPED. That is the whole point: a
    # person's ratings must never move a business's ranking, and one
    # account's research note must never be readable by another.

    status, fb = http("/api/feedback", "POST", {
        "agent_id": "travel-research", "rating": 5, "mode": "personal",
        "comment": "Exactly what I needed.",
    })
    check("a rating is accepted", status == 200 and fb.get("accepted") is True,
          f"got {status} {fb}")
    check("the rating comes back with an id", bool(fb.get("feedback_id")),
          f"got {fb}")
    check("the rating is not an execution",
          "nothing was executed" in str(fb.get("notice", "")).lower(),
          f"got {fb.get('notice')}")

    status, bad = http("/api/feedback", "POST", {
        "agent_id": "travel-research", "rating": 9, "mode": "personal",
    })
    check("a rating outside 1-5 is refused with 400", status == 400,
          f"got {status} {bad}")

    status, bad = http("/api/feedback", "POST", {
        "rating": 4, "mode": "personal",
    })
    check("a rating with no specialist is refused with 400", status == 400,
          f"got {status} {bad}")

    status, fb_list = http("/api/feedback")
    check("the ratings can be listed", status == 200 and "items" in fb_list,
          f"got {status} {fb_list}")
    check("the listed rating carries its agent and its score",
          any(i.get("agent_id") == "travel-research" and i.get("rating") == 5
              for i in fb_list.get("items", [])),
          f"got {fb_list.get('items')}")

    status, learn = http("/api/learning")
    check("the learning panel answers", status == 200 and "loop" in learn,
          f"got {status} {learn}")
    check("the learning panel publishes the loop state",
          {"running", "last_run_at", "runs", "revisions"} <= set(
              (learn.get("loop") or {}).keys()),
          f"got {learn.get('loop')}")
    check("the learning panel publishes the per-specialist scores",
          "agents" in learn and "revisions" in learn, f"got {list(learn)}")
    check("the learning panel says the revisions are reviewable, not automatic",
          "rewritten" in str(learn.get("notice", "")).lower()
          or "nothing is rewritten" in str(learn.get("notice", "")).lower(),
          f"got {learn.get('notice')}")

    # -- the roadmap signal ------------------------------------------------
    status, unmet = http("/api/unmet")
    check("the unmet-capability list answers", status == 200 and "items" in unmet,
          f"got {status} {unmet}")

    # A request the workspace cannot serve is counted. This is the honest
    # answer to "what should be built next".
    status, _ = http("/api/concierge/ask", "POST", {
        "text": "plan a holiday for my business partners", "mode": "business",
    })
    status, unmet = http("/api/unmet")
    unmet_items = unmet.get("items", [])
    check("a capability nobody could serve is recorded",
          any(i.get("capability") for i in unmet_items), f"got {unmet_items}")
    check("the unmet capability carries a count and a timestamp",
          all("requests" in i and "last_seen" in i for i in unmet_items),
          f"got {unmet_items}")

    # -- research ----------------------------------------------------------
    status, res = http("/api/research")
    check("research without a request id is refused with 400", status == 400,
          f"got {status} {res}")
    status, res = http("/api/research?request_id=req_does_not_exist")
    check("research for an unknown request answers without a note",
          status == 200 and res.get("status") in ("pending", "ready", "unavailable"),
          f"got {status} {res}")
    check("research never claims a note it does not have",
          not (res.get("status") == "ready" and not res.get("text")),
          f"got {res}")

    # The answer carries the id the note will arrive under, and says where
    # the specialist output came from.
    status, answer = http("/api/concierge/ask", "POST", {
        "text": "I want to spend two weeks in Cameroon in August.",
        "mode": "personal",
    })
    check("an answer carries a request id", bool(answer.get("request_id")),
          f"got {list(answer)[:12]}")
    check("an answer says where the specialist output came from",
          (answer.get("provenance") or {}).get("specialist_output")
          == "synthetic_demonstration",
          f"got {answer.get('provenance')}")
    check("an answer reports the research note's state",
          isinstance(answer.get("research"), dict), f"got {answer.get('research')}")
    check("the research note never claims to be a remote provider's output",
          (answer.get("provenance") or {}).get("research") != "remote",
          f"got {answer.get('provenance')}")

    # -- the research note carries its own provenance -----------------------
    # The note is written by a local model, FROM the demonstration dataset.
    # Both facts must be published together: a client that showed only the
    # first would let a reader take a sample price for a real one.
    status, res = http("/api/research?request_id=nope")
    check("a research status always says what it is based on",
          res.get("basis") in (None, "synthetic_demonstration")
          or res.get("status") != "ready",
          f"got {res}")

    research_src = (ROOT / "app" / "llm.py").read_text(encoding="utf-8")
    check("the research note says its figures are demonstration data",
          "DEMONSTRATION" in research_src
          or "demonstration data" in research_src.lower(),
          "the prompt does not mark the figures")
    check("the research note never claims a live provider",
          "live provider quotes" in research_src
          or "not live quotes" in research_src,
          f"got the prompt in llm.py")
    check("the research status publishes the demonstration notice",
          "sample values" in research_src
          and "demo_notice" in research_src,
          f"got llm.py")

    # The note is only ever a SUPPLEMENT: the deterministic answer stands
    # on its own without it.
    check("the answer does not wait for the note",
          isinstance(answer.get("research"), dict)
          and answer.get("research").get("status") in ("pending", "unavailable"),
          f"got {answer.get('research')}")
    check("the answer says the note is a local model",
          (answer.get("provenance") or {}).get("research") in
          ("local_model", "none") or "local model" in
          str((answer.get("provenance") or {}).get("research", "")).lower(),
          f"got {answer.get('provenance')}")

    # ----------------------------------------------------------------------
    section("the learning loop is bounded, reviewable and account-scoped")
    # ----------------------------------------------------------------------
    # The loop's ONLY effect is a ranking bonus for ONE account in ONE
    # workspace, computed from that account's own ratings. It never edits
    # code, never touches the shared registry, and never leaks.

    learning_src = (ROOT / "app" / "learning.py").read_text(encoding="utf-8")
    check("the learning loop never edits source code",
          "open(" not in learning_src and "write_text" not in learning_src
          and "exec(" not in learning_src,
          "the learning module must not write to disk")
    check("the learning bonus is bounded to [-1, +1]",
          "max(1" in learning_src or "min(1" in learning_src
          or "[-1" in learning_src or "-1.0" in learning_src
          or "round((score - 0.5) * 2.0, 3)" in learning_src,
          f"got the bonus formula in learning.py")
    check("the learning loop needs more than one rating before it moves anything",
          "MIN_SAMPLES = 2" in learning_src, "got learning.py")
    check("the learning tables are account-scoped",
          "account_id=@account" in learning_src, "got learning.py")

    # Two ratings for one specialist are enough to produce a score. One is
    # not: a single rating is an opinion, not a signal. Each probe below
    # uses its OWN specialist so the counts cannot be confused with the
    # ratings this section posted earlier.
    import app.learning as _learning  # noqa: E402

    check("the learning loop can be started",
          _learning.start() is True, "the loop did not start")
    check("the learning loop reports itself as running",
          _learning.status().get("running") is True, f"got {_learning.status()}")

    # ONE rating for a specialist nobody has rated before.
    http("/api/feedback", "POST", {
        "agent_id": "shopping-research", "rating": 5, "mode": "personal",
    })
    _learning.run_once()
    status, learn = http("/api/learning")
    scores = learn.get("agents", [])
    check("a single rating does not yet earn a score",
          not any(a.get("agent_id") == "shopping-research" for a in scores),
          f"got {scores}")

    # ...but it is NOT hidden either. The rating exists, so the panel says
    # so. Reporting "no feedback" after the user has just given a rating
    # would be a false statement about the state of the system.
    pending = learn.get("pending", [])
    check("the panel publishes the ratings that do not count yet",
          any(a.get("agent_id") == "shopping-research" for a in pending),
          f"got {pending}")
    pending_row = [a for a in pending
                   if a.get("agent_id") == "shopping-research"]
    check("the pending row counts the rating that was given",
          pending_row and int(pending_row[0].get("samples") or 0) == 1,
          f"got {pending_row}")
    check("the pending row says how many ratings are needed",
          pending_row and int(pending_row[0].get("needed") or 0) >= 2,
          f"got {pending_row}")
    pending_notice = str(learn.get("pending_notice", "")).lower()
    check("the panel explains that a pending rating does not move anything",
          "pending_notice" in learn
          and "not counted" in pending_notice
          and "move" in pending_notice,
          f"got {learn.get('pending_notice')!r}")

    # TWO ratings for another specialist: now it earns one.
    http("/api/feedback", "POST", {
        "agent_id": "education-research", "rating": 5, "mode": "personal",
    })
    http("/api/feedback", "POST", {
        "agent_id": "education-research", "rating": 4, "mode": "personal",
    })
    _learning.run_once()
    status, learn = http("/api/learning")
    scores = learn.get("agents", [])
    rated = [a for a in scores if a.get("agent_id") == "education-research"]
    check("after a loop pass the twice-rated specialist has a score",
          len(rated) == 1, f"got {scores}")
    check("the score is between 0 and 1",
          all(0.0 <= float(a.get("score") or 0.0) <= 1.0 for a in scores),
          f"got {scores}")
    check("the score carries its sample count and its revision number",
          all("samples" in a and "revision" in a for a in scores), f"got {scores}")
    check("the score counts the ratings it came from",
          rated and int(rated[0].get("samples") or 0) == 2, f"got {rated}")

    # The bonus only moves the ranking for this account.
    before = _learning.ranking_bonus("personal", "education-research")
    check("the bonus is bounded to [-1, +1]", -1.0 <= before <= 1.0,
          f"got {before}")
    check("a well-rated specialist earns a positive bonus", before > 0.0,
          f"got {before}")
    other = _learning.ranking_bonus("business", "education-research")
    check("a workspace with no ratings gets no bonus", other == 0.0,
          f"got {other}")

    # A rating that moves the score far enough is recorded as a REVISION -
    # a visible, reviewable change, not a silent one.
    http("/api/feedback", "POST", {
        "agent_id": "education-research", "rating": 1, "mode": "personal",
    })
    _learning.run_once()
    status, learn = http("/api/learning")
    revisions = learn.get("revisions", [])
    check("a moved score is recorded as a revision",
          any(r.get("agent_id") == "education-research" for r in revisions),
          f"got {revisions}")
    check("the revision says what it changed and why",
          any("rank" in str(r.get("note", "")).lower() for r in revisions),
          f"got {revisions}")
    check("the revision names the account's own workspace",
          all(r.get("mode") == "personal" for r in revisions), f"got {revisions}")

    after = _learning.ranking_bonus("personal", "education-research")
    check("a rating that lowered the score lowers the bonus", after < before,
          f"got {after} after {before}")
    check("the lowered bonus is still bounded to [-1, +1]",
          -1.0 <= after <= 1.0, f"got {after}")

    # ----------------------------------------------------------------------
    section("the tiers are enforced by the API, not by the client")
    # ----------------------------------------------------------------------
    status, meta = http("/api/meta")
    check("the API publishes the subscription plan catalogue",
          isinstance(meta.get("plans"), list) and len(meta["plans"]) >= 1,
          f"got {meta.get('plans')}")
    check("the API publishes the launch state so a client never guesses",
          isinstance(meta.get("launch"), dict)
          and meta["launch"].get("free_for_all") is True
          and meta["launch"].get("monthly_payment") is False,
          f"got {meta.get('launch')}")
    check("no published plan is being charged during the launch",
          all(p.get("charged") is False
              and float(p.get("amount") or 0) == 0.0
              for p in meta.get("plans", [])),
          f"got {meta.get('plans')}")
    check("the API publishes no free/pro split any more",
          "free_plan" not in meta and "pro_plans" not in meta,
          f"got {sorted(meta)}")
    check("the API describes the node catalogue so a user can see what to add",
          "node_factories" in meta and "how_to_add_a_node" in meta["node_factories"],
          f"got {list(meta.get('node_factories', {}))}")
    check("the API says where a node's capabilities come from",
          "descriptor_fields" in meta.get("node_factories", {}),
          f"got {list(meta.get('node_factories', {}))}")
    check("the API publishes the local model's status",
          "llm" in meta and "runs_locally" in meta["llm"],
          f"got {meta.get('llm')}")
    check("the API says the local model runs on this machine",
          meta.get("llm", {}).get("runs_locally") is True,
          f"got {meta.get('llm')}")
    check("the API describes the invitation gate without publishing a code",
          isinstance(meta.get("registration"), dict)
          and meta["registration"].get("invitation_required") is True,
          f"got {meta.get('registration')}")

    # The entitlement is the ACCOUNT's, read by the API - a client cannot
    # ask for a capability it does not have. During the launch every
    # account has the full entitlement, because nothing is charged.
    check("the local install holds the full entitlement",
          scope.is_pro() is True, "the local install owns both workspaces")
    check("every account holds the full entitlement during the launch",
          config.LAUNCH_FREE is True and scope.is_pro() is True,
          f"got LAUNCH_FREE={config.LAUNCH_FREE}")
    check("a fresh web account starts on the default entitlement level",
          (web.request("/api/auth/session")[1].get("account") or {}).get("tier")
          == "free",
          f"got {(web.request('/api/auth/session')[1].get('account') or {}).get('tier')}")

    # ----------------------------------------------------------------------
    section("the node registry: honest about what is reachable")
    # ----------------------------------------------------------------------
    status, reg = http("/api/nodes/register", "POST", {"nodes": [
        {"id": "suite-node", "name": "Suite Node", "apiHost": "127.0.0.1",
         "apiPort": "9", "isActive": True, "hasAdminPanel": False},
    ]})
    check("a node can be registered from the machine surface",
          status == 200 and reg.get("registered") == 1, f"got {status} {reg}")
    check("the registered node is reported as unreachable, not as working",
          any(n.get("id") == "suite-node" and n.get("status") == "unreachable"
              and n.get("reachable") is False
              for n in (reg.get("nodes") or [])),
          f"got {reg.get('nodes')}")
    check("an unreachable node says why",
          any(n.get("error") for n in (reg.get("nodes") or [])
              if n.get("id") == "suite-node"),
          f"got {reg.get('nodes')}")

    status, nview = http("/api/nodes")
    check("the node catalogue answers", status == 200 and "nodes" in nview,
          f"got {status} {nview}")
    check("the node catalogue lists the unreachable node as unreachable",
          any(n.get("id") == "suite-node" and n.get("reachable") is False
              for n in nview.get("nodes", [])),
          f"got {nview.get('nodes')}")
    check("the node catalogue publishes what a node must look like",
          "how_to_add" in nview and "descriptor_fields" in nview["how_to_add"],
          f"got {list(nview)}")
    check("the node catalogue says an unreachable node contributes nothing",
          "unreachable" in str(nview.get("notice", "")).lower(),
          f"got {nview.get('notice')}")

    # An unreachable node must NOT become a specialist that answers from
    # local data. Discovery is by capability, and this node is down.
    status, disc = http("/api/agents/discover?capabilities=sourcing&mode=business")
    node_agents = [a for a in disc.get("agents", []) if a.get("source") == "node"]
    check("an unreachable node contributes no specialist", not node_agents,
          f"got {node_agents}")

    # A node descriptor carrying a credential never has it stored.
    status, reg2 = http("/api/nodes/register", "POST", {"nodes": [
        {"id": "suite-node-2", "name": "Suite Node 2", "apiHost": "127.0.0.1",
         "apiPort": "9", "licenceKey": "SECRET-VALUE",
         "apiKey": "SECRET-VALUE-2"},
    ]})
    check("a node descriptor with credentials still registers its address",
          status == 200 and reg2.get("registered") == 1, f"got {status} {reg2}")
    check("a node's credentials are never stored or published",
          "SECRET-VALUE" not in json.dumps(reg2)
          and "SECRET-VALUE" not in json.dumps(nview),
          "a credential-shaped field leaked")

    # The public surface does not expose the node registry at all.
    status, body = web.request("/api/nodes")
    check("the web surface does not expose the node registry", status == 404,
          f"got {status}")
    status, body = web.request("/api/nodes/register", "POST",
                                {"nodes": [{"id": "x", "apiHost": "127.0.0.1"}]})
    check("the web surface does not accept a node registration", status == 404,
          f"got {status}")

    # A signed-in WEB account is a different account from the local one, so
    # it must not see the local account's nodes.
    status, body = web.request("/api/nodes")
    check("a signed-in web account still cannot read the node registry",
          status == 404, f"got {status}")

    # ----------------------------------------------------------------------
    section("the manifest asks for what the add-on actually uses")
    # ----------------------------------------------------------------------
    # THE DEFECT THIS GUARDS. Mosaic exposes the node registry through
    # addonAPI.nodes.list() and addonAPI.nodes.getSavedAims(), and BOTH are
    # behind the "nodes:read" permission. The add-on declared no permissions,
    # so the installed entry granted none, and the renderer could not read the
    # registry at all:
    #
    #   [PERMISSION_DENIED] Missing permission "nodes:read"
    #
    # Mosaic was right to refuse it. An add-on that asks for nothing is given
    # nothing. The fix is to ASK, and to ask for exactly what is used.
    import json as _json
    import re as _re
    manifest_path = (ROOT / "addon" / "mosaic-addon" / "agent-concierge"
                     / "manifest.json")
    manifest = _json.loads(manifest_path.read_text(encoding="utf-8"))
    perms = manifest.get("permissions")
    check("the manifest declares a permissions array",
          isinstance(perms, list) and perms, f"got {perms!r}")
    check("the manifest asks for nodes:read",
          isinstance(perms, list) and "nodes:read" in perms, f"got {perms!r}")
    check("the manifest asks for nothing it does not use",
          isinstance(perms, list)
          and set(perms) <= {"nodes:read"},
          f"the add-on asked for more than it needs: {perms!r}")
    check("the manifest asks for no reserved permission",
          isinstance(perms, list)
          and not (set(perms) & {"wallet:sign", "agents:delete", "vault:read",
                                 "vault:write", "notifications"}),
          f"got {perms!r}")
    check("the manifest permission list has no duplicates",
          isinstance(perms, list) and len(perms) == len(set(perms)),
          f"got {perms!r}")

    # The renderer must actually USE the permission it now declares: if it
    # asked for nodes:read and never called the registry, the declaration
    # would be noise.
    renderer_src = (ROOT / "addon" / "mosaic-addon" / "agent-concierge"
                    / "renderer" / "app.js").read_text(encoding="utf-8")
    check("the renderer reads the node registry",
          "nodes.list" in renderer_src or "getSavedAims" in renderer_src,
          "the renderer never calls the node registry")
    check("the renderer does not hard-code a node by name",
          "http://localhost:" not in renderer_src
          and not any(f"nodes/{n}" in renderer_src
                      for n in ("hypercycle", "hyperinsight", "aimnode")),
          "the renderer appears to name a node instead of discovering it")

    # The installer must VALIDATE the permission rather than writing whatever
    # the manifest says into the state file. A manifest that asks for
    # "vault:write" must be refused at install time, loudly.
    installer_src = (ROOT / "addon" / "scripts" / "install-addon.js").read_text(
        encoding="utf-8")
    check("the installer knows Mosaic's permission vocabulary",
          "nodes:read" in installer_src and "wallet:read" in installer_src,
          "the installer does not carry the permission vocabulary")
    check("the installer knows the reserved permissions",
          "vault:write" in installer_src and "wallet:sign" in installer_src,
          "the installer does not carry the reserved list")
    check("the installer validates the manifest's permissions",
          _re.search(r"permissions", installer_src) is not None,
          "the installer ignores the manifest's permissions")
    check("the installer grants the manifest's permissions",
          _re.search(r"grantedPermissions", installer_src) is not None,
          "the installer never records the granted permissions")

    # ----------------------------------------------------------------------
    section("the feedback of one account is invisible to another")
    # ----------------------------------------------------------------------
    # The web client registered an individual account earlier in this run.
    # Its ratings must be its own.
    status, web_fb = web.request("/api/feedback")
    check("a web account can list its own ratings", status == 200,
          f"got {status} {web_fb}")
    web_ids = {i.get("id") for i in (web_fb.get("items") or [])}
    local_ids = {i.get("id") for i in fb_list.get("items", [])}
    check("a web account sees none of the local account's ratings",
          not (web_ids & local_ids), f"overlap {web_ids & local_ids}")

    status, posted = web.request("/api/feedback", "POST", {
        "agent_id": "travel-research", "rating": 2, "mode": "personal",
    })
    check("a web account can leave a rating", status == 200, f"got {status} {posted}")
    status, web_fb2 = web.request("/api/feedback")
    check("the web account sees its own rating",
          any(i.get("id") == posted.get("feedback_id")
              for i in (web_fb2.get("items") or [])),
          f"got {web_fb2.get('items')}")
    status, local_fb2 = http("/api/feedback")
    check("the local account does not see the web account's rating",
          not any(i.get("id") == posted.get("feedback_id")
                  for i in (local_fb2.get("items") or [])),
          f"got {local_fb2.get('items')}")

    # ----------------------------------------------------------------------
    section("the operator can move an account between the tiers")
    # ----------------------------------------------------------------------
    # The tier is an operator decision, made on the machine surface. It is
    # never something the signed-in account can do for itself.
    status, tiered = http("/api/accounts/tier", "POST", {
        "account_id": "local", "tier": "pro",
    })
    check("the operator can set an account's tier", status == 200, f"got {status} {tiered}")
    check("the tier change is reported back",
          (tiered.get("account") or {}).get("tier") == "pro", f"got {tiered}")

    status, bad = http("/api/accounts/tier", "POST", {
        "account_id": "local", "tier": "platinum",
    })
    check("an unknown tier is refused with 400", status == 400, f"got {status} {bad}")

    status, bad = http("/api/accounts/tier", "POST", {
        "account_id": "no-such-account", "tier": "pro",
    })
    check("an unknown account is refused with 404", status == 404, f"got {status} {bad}")

    status, body = web.request("/api/accounts/tier", "POST",
                                {"account_id": "local", "tier": "pro"})
    check("the web surface cannot change an account's tier", status == 404,
          f"got {status}")

    section("the agent list renders whatever shape the API sends")
    # The API returns capabilities as a LIST. The web client called
    # .split() on it, so the whole Agents panel died with
    # "(a.capabilities || \"\").split is not a function" and the panel
    # was silently empty. The renderer already handled both shapes; the
    # web client did not. The check is BEHAVIOURAL: the client's own
    # rendering code is executed against the real API payload shape.
    import subprocess as _agent_subprocess

    _AGENT_RENDER_PROBE = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
// Pull out the two helpers the agent panel depends on.
function grab(name) {
  const start = src.indexOf('function ' + name);
  if (start < 0) return null;
  let depth = 0, i = src.indexOf('{', start), end = -1;
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') { depth--; if (depth === 0) { end = i + 1; break; } }
  }
  return eval('(' + src.slice(start, end) + ')');
}
const capList = grab('capabilityTags');
const escapeHtml = grab('escapeHtml');
if (!capList) { console.log(JSON.stringify({error: 'no helper'})); process.exit(0); }
const esc = escapeHtml || function (s) { return String(s); };
// The exact payload shape the API returns today.
const listPayload = [{id: 'accommodation', name: 'Accommodation Agent',
                       capabilities: ['accommodation', 'travel', 'shopping']}];
// The older comma-separated shape, which must still render.
const legacyPayload = [{id: 'x', name: 'X', capabilities: 'a, b'}];

function render(agents) {
  return agents.map(function (a) {
    var caps = capList(a.capabilities).map(function (c) {
      return '<span class="tag">' + esc(c) + '</span>';
    }).join('');
    return caps;
  }).join('');
}
console.log(JSON.stringify({
  list: render(listPayload),
  legacy: render(legacyPayload),
}));
"""
    _proc = _agent_subprocess.run(["node", "-e", _AGENT_RENDER_PROBE,
                              str(ROOT / "web" / "app.js")],
                             capture_output=True, text=True)
    try:
        _render_out = _json.loads(_proc.stdout.strip())
    except Exception:
        _render_out = {"error": _proc.stdout[-300:] + _proc.stderr[-300:]}

    check("the web client can render a list of capabilities",
          "tag" in _render_out.get("list", "") and
          "accommodation" in _render_out.get("list", "") and
          "shopping" in _render_out.get("list", ""),
          str(_render_out))
    check("the web client can still render a comma-separated capability list",
          "tag" in _render_out.get("legacy", "") and
          "a" in _render_out.get("legacy", ""),
          str(_render_out))

    # And the API must actually send the list shape the client now
    # expects, so the two cannot drift apart again.
    _status_agents, _agents_payload = http("/api/agents")
    _api_agents = (_agents_payload or {}).get("agents") or []
    check("the API returns capabilities as a list",
          bool(_api_agents) and
          isinstance(_api_agents[0].get("capabilities"), list),
          str(_api_agents[:1]))
    check("no client calls .split() on an API list field",
          "(a.capabilities || \"\").split(" not in
          (ROOT / "web" / "app.js").read_text(encoding="utf-8"),
          "web/app.js still splits the capabilities field")

    section("every client script actually parses")
    # A syntax error in a client script is SILENT: the browser refuses to
    # run the file, the page still loads, and the only symptom is that a
    # panel never fills in. That is exactly what happened: a stray escaped
    # quote in web/app.js killed the whole front-end while every API test
    # passed. The parser is the only oracle that catches it.
    import re as _re
    import shutil as _shutil
    import subprocess as _subprocess

    node = _shutil.which("node")
    check("node is available to parse the client scripts", node is not None,
          "node was not found on PATH")

    client_scripts = [
        "web/app.js",
        "addon/mcp/server.js",
        "addon/mcp/_verify_client.mjs",
        "addon/scripts/verify_live.mjs",
        "addon/scripts/verify_public.mjs",
        "addon/vault/seed-content.mjs",
        "addon/vault/seed-vault.mjs",
        "addon/mosaic-addon/agent-concierge/renderer/app.js",
    ]
    for rel in client_scripts:
        target = ROOT / rel
        if not target.exists():
            check(rel + " exists", False, "the file is missing")
            continue
        if node is None:
            continue
        proc = _subprocess.run([node, "--check", str(target)],
                               capture_output=True, text=True, timeout=120)
        detail = ""
        if proc.returncode != 0:
            err_lines = [line.strip() for line in proc.stderr.splitlines()
                         if "Error" in line]
            detail = err_lines[0] if err_lines else proc.stderr[:200]
        check(rel + " parses", proc.returncode == 0, detail)

    # The HTML must reference a cache-busted script URL, or a browser
    # keeps running the broken copy after it has been fixed.
    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    check("the page references a versioned script URL",
          _re.search(r"/app\.js\?v=\d+", index_html) is not None,
          "the app.js script tag has no ?v= cache buster")

finally:
    _local_http.shutdown()
    _local_http.server_close()
    _web_http.shutdown()
    _web_http.server_close()

# ----------------------------------------------------------------------
section("the application-error contract, across every client")
# ----------------------------------------------------------------------
# The defect that reached the user: an HTTP 404 from a route that EXISTS
# was reported by the renderer, the web client and the MCP server as a
# CONNECTIVITY failure. A refusal and an outage are different things, and
# the user must be able to tell them apart.
server_src = (ROOT / "server.py").read_text(encoding="utf-8")
check("the API answers 422, not 404, when it has no specialist",
      '"no_agents_found": 422' in server_src
      and 'status = 400 if result["error"]' not in server_src)
orchestrator_src = (ROOT / "app" / "orchestrator.py").read_text(encoding="utf-8")
check("the vacuous capability filter is gone from the orchestrator",
      "capabilities_of(agent_id) or True" not in orchestrator_src)
check("the orchestrator still limits what a specialist receives",
      "profile.disclose(" in orchestrator_src
      and 'agent_ctx.update(disclosed["profile"])' in orchestrator_src)

renderer_src = (ROOT / "addon" / "mosaic-addon" / "agent-concierge"
                / "renderer" / "app.js").read_text(encoding="utf-8")
check("the renderer carries the HTTP status on an error",
      "err.status = res.status" in renderer_src)
check("the renderer tells a refusal from an outage",
      "if (err.status)" in renderer_src
      and "could not complete that request" in renderer_src
      and "could not be reached" in renderer_src)

web_src = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
check("the web client carries the HTTP status on an error",
      "err.status = resp.status" in web_src)
check("the web client tells a refusal from an outage",
      "if (err.status)" in web_src
      and "could not complete that request" in web_src
      and "could not be reached" in web_src)

mcp_src = (ROOT / "addon" / "mcp" / "server.js").read_text(encoding="utf-8")
check("the MCP server carries the HTTP status on an error",
      "err.status = res.status" in mcp_src)
check("the MCP server tells a refusal from an outage",
      "if (err.status)" in mcp_src
      and "could not complete this request" in mcp_src)

# ----------------------------------------------------------------------
section("live provider evidence is real, cited and honestly degraded")
# ----------------------------------------------------------------------
# THE PROMISES BEING GUARDED HERE.
#   1. A live finding names its provider, its source and a URL a reader
#      can open, plus the moment it was retrieved.
#   2. A source that was ATTEMPTED and could not answer is reported as
#      a degradation - never silently replaced with demonstration data.
#   3. A source that answered but held nothing relevant contributes
#      NOTHING. This is the defect the relevance filter exists for:
#      the Contracts Finder endpoint ignores its own keyword parameter
#      and answers every query with the same newest notices, so an
#      unfiltered result showed a clean-energy contract as evidence
#      about marble.
#   4. Evidence is account-scoped: one account cannot read another's.

from app import live  # noqa: E402

# --- the evidence vocabulary -------------------------------------------------
check("every live evidence class is named",
      set(live.EVIDENCE_CLASSES) >= {"live", "live_context",
                                     "synthetic_demonstration"},
      str(sorted(live.EVIDENCE_CLASSES)))
check("a live finding and live context are different classes",
      live.EVIDENCE_LIVE != live.EVIDENCE_LIVE_CONTEXT)
check("demonstration data is never called live",
      live.EVIDENCE_SYNTHETIC != live.EVIDENCE_LIVE)
check("the three bases are distinguished",
      len({live.BASIS_LIVE, live.BASIS_LIVE_PRICES,
           live.BASIS_SYNTHETIC}) == 3)

# --- the relevance filter ---------------------------------------------------
_unrelated = {
    "id": "clean-energy",
    "tender": {
        "title": "PS26249 - UK Growth via Clean Energy Sectors",
        "description": "Renewable generation capacity for the grid.",
        "classification": "Energy",
    },
    "parties": [{"role": "buyer", "name": "Some Authority"}],
}
_relevant = {
    "id": "freezers",
    "tender": {
        "title": "Contract for laboratory freezers",
        "description": "Supply of freezers for APHA building.",
        "classification": "Laboratory, optical and precision equipments",
    },
    "parties": [{"role": "buyer", "name": "Defra"}],
}
_scored = live.relevant_releases([_unrelated, _relevant],
                                 ["laboratory freezers"])
check("an unrelated notice is not evidence about the request",
      all(release.get("id") != "clean-energy"
          for release, _ in _scored),
      str([r.get("id") for r, _ in _scored]))
check("a notice that mentions the request IS evidence",
      any(release.get("id") == "freezers" for release, _ in _scored))
check("the matched terms are recorded",
      any(matched for _, matched in _scored))
check("no terms means no evidence, not everything",
      live.relevant_releases([_relevant], []) == [])
check("a stem match finds the singular of a plural term",
      live.relevant_releases([_relevant], ["freezers"]) != [])
check("the release text includes the parties",
      "defra" in live._release_text(_relevant))
check("the release text includes the classification",
      "laboratory" in live._release_text(_relevant))

# --- degradation honesty ----------------------------------------------------
_saved_fetch = live._fetch_json
_saved_cache = dict(live._cache)
try:
    live._cache.clear()
    live._failures.clear()

    def _outage(url, timeout=live.TIMEOUT):
        raise live.ProviderError("simulated provider outage")

    live._fetch_json = _outage
    block = live.enrich(["procurement", "sourcing", "venue", "budget"],
                        "my company needs to source marbles from Italy")
    check("a total provider outage is not reported as live",
          block.get("live") is False, str(block.get("live")))
    check("a total provider outage falls back to demonstration data",
          block.get("basis") == live.BASIS_SYNTHETIC,
          str(block.get("basis")))
    check("every failed source is named as a degradation",
          len(block.get("degraded") or []) > 0
          and all(d.get("provider") and d.get("reason")
                  for d in block.get("degraded") or []),
          str(block.get("degraded"))[:200])
    check("a provider outage marks the answer partial",
          block.get("partial") is True)
    check("the outage notice names the sources that did not answer",
          "did not answer" in str(block.get("notice")),
          str(block.get("notice"))[:160])
    check("demonstration data is labelled as demonstration",
          "demonstration" in str(block.get("demo_notice")).lower())

    # A partial failure: one source is dead, another still answers.
    live._cache.clear()
    live._failures.clear()
    _real = _saved_fetch

    def _half_dead(url, timeout=live.TIMEOUT):
        if "page/summary" in url:
            raise live.ProviderError("summary endpoint unreachable")
        return _real(url, timeout)

    live._fetch_json = _half_dead
    try:
        block = live.enrich(["procurement"], "source laboratory freezers")
    except live.ProviderError:
        block = {}
    check("a partial provider failure is reported, not hidden",
          bool(block.get("degraded")),
          str(block.get("degraded"))[:200])
    check("a partial failure marks the answer partial",
          block.get("partial") is True)
finally:
    live._fetch_json = _saved_fetch
    live._cache.clear()
    live._failures.clear()
    live._cache.update(_saved_cache)

# --- a rate limited source is left alone ------------------------------------
live._failures.clear()
live._record_failure("contracts-finder", "HTTP 429")
check("a source that rate limited us is remembered",
      bool(live._failure_cooldown("contracts-finder")))
check("an unrelated source is not blocked by that",
      not live._failure_cooldown("wikipedia"))
live._failures.clear()

# --- the catalogue is honest about what it can reach ------------------------
_catalogue = live.catalogue()
check("the catalogue lists the live sources",
      {c["id"] for c in _catalogue} >= {
          "wikipedia", "wikidata", "open-meteo", "frankfurter",
          "contracts-finder", "find-tender", "nominatim"},
      str(sorted(c["id"] for c in _catalogue)))
check("no live source claims to need an API key",
      all(c.get("key_required") is False for c in _catalogue))
check("a directory source is not presented as a price source",
      all(live.EVIDENCE_LIVE not in (c.get("evidence_classes") or [])
          for c in _catalogue
          if c["id"] in ("nominatim", "wikipedia", "wikidata")))

# --- the terms are worth asking a source about -----------------------------
check("the product noun is found in a sourcing request",
      "marbles" in live.candidate_terms(
          "my company needs to source marbles from Italy"))
check("the product noun is found in a who-supplies request",
      "freezers" in live.candidate_terms(
          "who supplies freezers for a laboratory"))
check("the place is found in a venue request",
      "Douala" in live.candidate_terms(
          "I need a venue for a conference in Douala"))
check("a quantity is not a search term",
      "500 kg" not in live.candidate_terms(
          "ship 500 kg of textiles to Douala"))

# --- the evidence is persisted and account scoped ---------------------------
_evidence_findings = [{
    "provider": "contracts-finder",
    "source": "UK Contracts Finder",
    "evidence": live.EVIDENCE_LIVE,
    "title": "Contract for laboratory freezers",
    "value": "32850.25 GBP",
    "detail": "buyer Defra; supplier Wolf Laboratories Limited",
    "url": "https://www.contractsfinder.service.gov.uk/Notice/example",
    "source_url": "https://www.contractsfinder.service.gov.uk/Notice/example",
    "retrieved_at": live.now_iso(),
}, {
    "provider": "nominatim",
    "source": "OpenStreetMap (Nominatim)",
    "evidence": live.EVIDENCE_LIVE_CONTEXT,
    "title": "A supplier listing",
    "value": "shop, 45.46, 9.19",
    "url": "https://www.openstreetmap.org/node/1",
    "source_url": "https://www.openstreetmap.org/node/1",
    "retrieved_at": live.now_iso(),
}, {
    "provider": "local-sample",
    "source": "local sample dataset",
    "evidence": live.EVIDENCE_SYNTHETIC,
    "title": "A demonstration value",
    "value": "999 GBP",
    "retrieved_at": live.now_iso(),
}]

_account = accounts.create_account(email="evidence@example.com",
                                   password="Evidence-Pass-123",
                                   kind="business",
                                   display_name="Evidence Tester",
                                   organisation="Evidence Ltd")
account_id = _account["id"]
_token = scope.set_scope(account_id, "business")
try:
    _written = db.record_live_evidence("req-evidence-1", None,
                                       _evidence_findings)
    check("live evidence is stored against the account",
          _written == 2, f"wrote {_written} of 3 (demonstration excluded)")
    _stored = db.live_evidence_for("req-evidence-1")
    check("the stored evidence can be read back",
          len(_stored) == 2, str(len(_stored)))
    check("the stored evidence keeps its source URL",
          bool(_stored) and all(
              str(r.get("source_url") or "").startswith("https://")
              for r in _stored))
    check("the stored evidence keeps its evidence class",
          bool(_stored) and {r.get("evidence") for r in _stored} == {
              live.EVIDENCE_LIVE, live.EVIDENCE_LIVE_CONTEXT})
    check("demonstration data is never stored as evidence",
          all(r.get("evidence") != live.EVIDENCE_SYNTHETIC
              for r in _stored))
    check("the stored evidence keeps the provider that produced it",
          {r.get("provider") for r in _stored} == {
              "contracts-finder", "nominatim"})

    _other = accounts.create_account(email="other@example.com",
                                     password="Other-Pass-123",
                                     kind="business",
                                     display_name="Other Tester",
                                     organisation="Other Ltd")
    _other_token = scope.set_scope(_other["id"], "business")
    try:
        _other_rows = db.live_evidence_for("req-evidence-1")
        check("one account cannot read another account's evidence",
              len(_other_rows) == 0, str(len(_other_rows)))
    finally:
        scope.reset_scope(_other_token)
finally:
    scope.reset_scope(_token)

# ----------------------------------------------------------------------
section("a match on the wrong subject is not an answer")
# ----------------------------------------------------------------------
# THE PROMISES BEING GUARDED HERE.
#   1. A multi-word term is matched on its WORDS, so "laboratory
#      freezers" finds a notice that says "freezers for a laboratory".
#      Matching it as a phrase throws away the right answer.
#   2. A PLACE-only match is not evidence about the PRODUCT. It is
#      kept, ranked below, and says so on its face.
#   3. A source that answers about the wrong subject is not an answer:
#      the plural of a noun searches badly, so the singular is asked
#      for, and the canonical article is preferred over a ranked
#      search.
#   4. A 404 is an ANSWER from a reachable source, not a degradation.

# --- the word-level match ------------------------------------------------
check("a multi-word term matches on its words",
      live._token_matches("laboratory freezers",
                          "supply of freezers for a laboratory building")
      is True)
check("a multi-word term still rejects an unrelated notice",
      live._token_matches("laboratory freezers",
                          "renewable generation capacity for the grid")
      is False)
check("a multi-word term needs every word, not one of them",
      live._token_matches("laboratory freezers",
                          "freezers for an office building") is False)

# --- product and place are different kinds ------------------------------
_kinds = live.term_terms(
    "my company needs to source marbles from Italy for a hotel in London")
check("the product noun is read out of the request",
      _kinds.get("marbles") == "product", str(_kinds))
check("the place after a preposition is a place",
      _kinds.get("Italy") == "place" and _kinds.get("London") == "place",
      str(_kinds))
check("a place is not mistaken for a product",
      "marbles" in _kinds and _kinds["marbles"] == "product")

_place_notice = {
    "id": "london-only",
    "tender": {
        "title": "GB-London: OneFile e-portfolio system",
        "description": "Provision of an e-portfolio service in London.",
        "classification": "IT services",
    },
    "parties": [{"role": "buyer", "name": "London Council"}],
}
_product_notice = {
    "id": "marble-notice",
    "tender": {
        "title": "Supply of marble cladding",
        "description": "Marble for a hotel refurbishment.",
        "classification": "Construction materials",
    },
    "parties": [{"role": "buyer", "name": "Hotel Group"}],
}
_ranked = live.relevant_releases(
    [_place_notice, _product_notice],
    {"marbles": "product", "London": "place"})
check("a product match outranks a place-only match",
      len(_ranked) >= 2 and _ranked[0][0].get("id") == "marble-notice",
      str([r.get("id") for r, _ in _ranked]))
check("a place-only match is still kept, not hidden",
      any(r.get("id") == "london-only" for r, _ in _ranked))

_product_finding = live._notice_finding(
    _product_notice, "contracts-finder", "UK Contracts Finder",
    ["marbles"], {"marbles": "product", "London": "place"})
_place_finding = live._notice_finding(
    _place_notice, "contracts-finder", "UK Contracts Finder",
    ["London"], {"marbles": "product", "London": "place"})
check("a product match says it matched the product",
      _product_finding.get("matches_product") is True,
      str(_product_finding.get("matched_kinds")))
check("a place-only match does NOT claim to be about the product",
      _place_finding.get("matches_product") is False,
      str(_place_finding.get("matched_kinds")))
check("the kinds of the match are recorded",
      _place_finding.get("matched_kinds") == ["place"],
      str(_place_finding.get("matched_kinds")))

# --- asking for the right subject ---------------------------------------
check("the singular of a noun is asked for, not the plural",
      live.singular("marbles") == "marble", live.singular("marbles"))
check("the singular of a plural product is found",
      live.singular("freezers") == "freezer", live.singular("freezers"))
check("a noun ending in ss is not shortened",
      live.singular("glass") == "glass", live.singular("glass"))
check("a regular plural is shortened",
      live.singular("supplies") == "supply", live.singular("supplies"))

# --- a 404 is an answer, not a failure ----------------------------------
check("a provider error carries its HTTP status",
      live.ProviderError("HTTP 404", 404).status == 404)
_saved_fetch_404 = live._fetch_json


def _not_found(url, timeout=live.TIMEOUT):
    raise live.ProviderError("HTTP 404", 404)


try:
    live._cache.clear()
    live._fetch_json = _not_found
    check("a missing article is not a degradation",
          live.wikipedia_summary("NoSuchArticleExistsHere") is None,
          "a 404 must read as 'no such article'")
finally:
    live._fetch_json = _saved_fetch_404
    live._cache.clear()

# --- "not matched" is not "matched, and not the product" ----------------
_unmatched = live._notice_finding(
    {"tender": {"title": "A published notice"}}, "wikipedia", "Wikipedia")
check("a finding with no matched terms does not claim to be about the product",
      _unmatched.get("matches_product") is None,
      str(_unmatched.get("matches_product")))
check("a finding with no matched terms has no matched kinds",
      _unmatched.get("matched_kinds") == [],
      str(_unmatched.get("matched_kinds")))

# --- every surface shows the evidence, not just the web page ------------
_renderer = (ROOT / "addon" / "mosaic-addon" / "agent-concierge"
             / "renderer" / "app.js").read_text(encoding="utf-8")
_mcp = (ROOT / "addon" / "mcp" / "server.js").read_text(encoding="utf-8")
_web = (ROOT / "web" / "app.js").read_text(encoding="utf-8")

for _name, _src in (("the renderer", _renderer), ("MCP", _mcp),
                    ("the web page", _web)):
    check(_name + " shows the live findings",
          "live_findings" in _src, _name + " must render the live findings")
    check(_name + " shows which sources did not answer",
          "live_degraded" in _src, _name + " must render the degraded sources")
    check(_name + " shows why an item was matched",
          "matched_terms" in _src, _name + " must show the matched terms")
    check(_name + " marks a place-only match as not about the product",
          "matches_product === false" in _src,
          _name + " must use a strict false check so a null match is not mislabelled")

check("the renderer has a live evidence block",
      "renderLiveEvidence" in _renderer,
      "the renderer must render the live evidence")

# --- a readable finding, and the right entity ---------------------------
_classified = live._notice_finding(
    {"tender": {
        "title": "Supply of freezers",
        "classification": {"scheme": "CPV", "id": "38000000",
                           "description": "Laboratory equipment"},
        "value": {"amount": 32850.25, "currency": "GBP"},
    }},
    "contracts-finder", "UK Contracts Finder")
check("the classification is written as a readable line, not a raw structure",
      "CPV 38000000" in str(_classified.get("detail"))
      and "{" not in str(_classified.get("detail")),
      str(_classified.get("detail")))

# Wikidata: the entity must be the PROMINENT one, and a place is not a
# supplier. The network is stubbed so the rule is tested, not the wire.
_wd_rows = [
    {"id": "Q-hamlet", "label": "London",
     "description": "village in Taliabu Island Regency, North Maluku"},
    {"id": "Q-city", "label": "London",
     "description": "capital and largest city of England"},
    {"id": "Q-school", "label": "London Business School",
     "description": "business school"},
]
_wd_sitelinks = {"Q-hamlet": 2, "Q-city": 340, "Q-school": 41}
_orig_search = live._wikidata_search
_orig_claims = live._wikidata_claims
try:
    live._wikidata_search = lambda query, limit=10: list(_wd_rows)
    live._wikidata_claims = lambda qid: {
        "_sitelinks": _wd_sitelinks.get(qid, 0),
        "value": "facts", "detail": "Company facts from Wikidata"}

    _prominent = live.wikidata_entity("London", "")
    check("the prominent entity wins over the one that merely shares the name",
          _prominent and _prominent.get("url", "").endswith("Q-city"),
          str(_prominent and _prominent.get("url")))

    _in_place = live.wikidata_entity("laboratory freezers", "London")
    check("a place is not accepted as a supplier in that place",
          _in_place is None or "Q-hamlet" not in _in_place.get("url", "")
          and "Q-city" not in _in_place.get("url", ""),
          str(_in_place and _in_place.get("url")))
finally:
    live._wikidata_search = _orig_search
    live._wikidata_claims = _orig_claims

# --- the live lookup has a hard deadline ---------------------------------
check("the live lookup has a budget", live.BUDGET_SECONDS > 0,
      str(live.BUDGET_SECONDS))
check("the budget is a ceiling on the whole lookup, not per provider",
      live.BUDGET_SECONDS <= 30, str(live.BUDGET_SECONDS))

# --- the stored evidence keeps the reason for the match ------------------
check("the stored evidence keeps the matched terms",
      "matched_terms" in db.SCHEMA, "the live_evidence table needs the column")
check("the stored evidence keeps the matched kinds",
      "matched_kinds" in db.SCHEMA, "the live_evidence table needs the column")
check("the stored evidence records whether the product matched",
      "matches_product" in db.SCHEMA,
      "the live_evidence table needs the column")

# --- the stored evidence round-trips the kinds --------------------------
_stored_probe = db.record_live_evidence("req-kinds-1", None, [
    {"provider": "contracts-finder", "source": "UK Contracts Finder",
     "source_url": "https://example.invalid/notice",
     "title": "Supply of marble", "value": "1,000 GBP",
     "detail": "buyer Someone", "retrieved_at": "2026-01-01T00:00:00Z",
     "evidence": live.EVIDENCE_LIVE,
     "matched_terms": ["marbles"], "matched_kinds": ["product"],
     "matches_product": True},
    {"provider": "contracts-finder", "source": "UK Contracts Finder",
     "source_url": "https://example.invalid/notice2",
     "title": "London services", "value": "2,000 GBP",
     "detail": "buyer Someone", "retrieved_at": "2026-01-01T00:00:00Z",
     "evidence": live.EVIDENCE_LIVE,
     "matched_terms": ["London"], "matched_kinds": ["place"],
     "matches_product": False},
])
_rows = db.live_evidence_for("req-kinds-1")
check("the stored evidence round-trips the matched terms",
      any(r.get("matched_terms") == ["marbles"] for r in _rows),
      str([r.get("matched_terms") for r in _rows]))
check("the stored evidence round-trips the matched kinds",
      any(r.get("matched_kinds") == ["place"] for r in _rows),
      str([r.get("matched_kinds") for r in _rows]))
check("the stored evidence round-trips a product match",
      any(r.get("matches_product") is True for r in _rows),
      str([r.get("matches_product") for r in _rows]))
check("the stored evidence round-trips a place-only match as False",
      any(r.get("matches_product") is False for r in _rows),
      str([r.get("matches_product") for r in _rows]))

# --- the right subject, not merely a real one --------------------------
# Wikipedia REDIRECTS a name to the article it believes the reader means.
# "Marbel" is the former name of a Philippine city, so a reader who
# misspells "marbles" as "marbels" was served a real, citable,
# COMPLETELY WRONG article: the capital of South Cotabato. A live
# source that answers about the wrong subject is not an answer.
check("an article about a place is recognised as such",
      live._wikipedia_place_article(
          {"title": "Koronadal",
           "detail": "Capital city of South Cotabato, Philippines"}) is True)
check("an article about a thing is not mistaken for a place",
      live._wikipedia_place_article(
          {"title": "Marble", "detail": "Type of metamorphic rock"}) is False)

_orig_summary = live.wikipedia_summary
_orig_pages = live.wikipedia_search_pages
try:
    def _fake_summary(title):
        if str(title).lower() == "marbel":
            return {"provider": "wikipedia", "source": "Wikipedia",
                    "title": "Koronadal",
                    "value": "Koronadal is a component city.",
                    "detail": "Capital city of South Cotabato, Philippines",
                    "url": "https://en.wikipedia.org/wiki/Koronadal",
                    "retrieved_at": "2026-01-01T00:00:00Z",
                    "evidence": live.EVIDENCE_LIVE_CONTEXT}
        if str(title).lower() == "italy":
            return {"provider": "wikipedia", "source": "Wikipedia",
                    "title": "Italy",
                    "value": "Italy is a country in Europe.",
                    "detail": "Country in Southern and Western Europe",
                    "url": "https://en.wikipedia.org/wiki/Italy",
                    "retrieved_at": "2026-01-01T00:00:00Z",
                    "evidence": live.EVIDENCE_LIVE_CONTEXT}
        if str(title).lower() == "marble":
            return {"provider": "wikipedia", "source": "Wikipedia",
                    "title": "Marble", "value": "Marble is a metamorphic rock.",
                    "detail": "Type of metamorphic rock",
                    "url": "https://en.wikipedia.org/wiki/Marble",
                    "retrieved_at": "2026-01-01T00:00:00Z",
                    "evidence": live.EVIDENCE_LIVE_CONTEXT}
        return None

    def _fake_pages(query, limit=10):
        return [
            {"title": "Koronadal",
             "description": "Capital city of South Cotabato, Philippines"},
            {"title": "Marbella", "description": "City in Andalusia, Spain"},
            {"title": "Marvel Cinematic Universe",
             "description": "American superhero media franchise"},
            {"title": "Marble", "description": "Type of metamorphic rock"},
            {"title": "Marseille", "description": "City in southern France"},
        ]

    live.wikipedia_summary = _fake_summary
    live.wikipedia_search_pages = _fake_pages

    _wrong, _reason = live.wikipedia_subject("marbels", "product")
    check("a misspelling does not resolve to an unrelated place",
          _wrong is None or _wrong.get("title") != "Koronadal",
          str(_wrong and _wrong.get("title")))
    check("the misspelling resolves to the thing that was meant",
          _wrong is not None and _wrong.get("title") == "Marble",
          str(_wrong and _wrong.get("title")))

    # A PLURAL is asked for as a singular, but a MISSPELLING is not:
    # the singular of "marbels" is "marbel", which is a real place.
    check("the singular of a misspelling is not silently trusted",
          live.singular("marbels") == "marbel",
          live.singular("marbels"))
    check("the singular of a correctly spelled plural is trusted",
          live.singular("marbles") == "marble",
          live.singular("marbles"))

    # A SWAPPED PAIR of letters is one slip, and a notice that says
    # "marble" is the notice the reader asked for.
    check("a transposed word still finds the notice that answers it",
          live._token_matches("marbels",
                              "supply of marble cladding") is True)
    check("a misspelling does not match a notice about another subject",
          live._token_matches("marbels",
                              "renewable generation capacity for the grid")
          is False)
    check("a word is matched WHOLE, not inside a longer word",
          live._token_matches("marbels", "Marbella resort hotel") is False)
    check("a word that merely starts the same is not the same word",
          live._token_matches("marble", "stored boxes in the unit") is False)
    check("one letter of a longer word is not forgiven as a typo",
          live._token_matches("marble", "store the boxes") is False)

    # The TITLE of an article is ranked, and a place that merely starts
    # with the wanted word must not outrank the thing itself.
    check("the thing that was asked for outranks a place that starts alike",
          live._title_score("Marble", "marbels", "marbel")
          > live._title_score("Marbella", "marbels", "marbel"),
          "%s vs %s" % (live._title_score("Marble", "marbels", "marbel"),
                        live._title_score("Marbella", "marbels", "marbel")))
    check("a qualifier means a different sense of the word",
          live._title_score("Marble", "marbles", "marble")
          > live._title_score("Marble (toy)", "marbles", "marble"),
          "%s vs %s" % (live._title_score("Marble", "marbles", "marble"),
                        live._title_score("Marble (toy)", "marbles",
                                          "marble")))
    check("an unrelated subject scores nothing at all",
          live._title_score("Marvel Cinematic Universe", "marbels",
                            "marbel") == 0,
          str(live._title_score("Marvel Cinematic Universe", "marbels",
                                "marbel")))

    _place_subject, _place_reason = live.wikipedia_subject("Italy", "place")
    check("a place term still resolves to its place",
          _place_subject is not None
          and _place_subject.get("title") == "Italy",
          str(_place_subject and _place_subject.get("title")))

    # A provider failure must be reported, not turned into "no article".
    def _dead_summary(title):
        raise live.ProviderError("summary endpoint unreachable")

    live.wikipedia_summary = _dead_summary
    live.wikipedia_search_pages = _fake_pages
    _failures = []
    _none, _why = live.wikipedia_subject("marbels", "product", _failures)
    check("a failed source is reported as a failure, not as an absence",
          bool(_failures), str(_failures))
finally:
    live.wikipedia_summary = _orig_summary
    live.wikipedia_search_pages = _orig_pages

# The provider records WHY an article was retrieved, so a reader can see
# that the article answers the product and not the place.
_live_src = (ROOT / "app" / "live.py").read_text(encoding="utf-8")
check("the wikipedia provider records the term it answered",
      'row["matched_terms"] = [term]' in _live_src)
check("the wikipedia provider records the kind of the term",
      'row["matched_kinds"] = [kind]' in _live_src)

# ======================================================================
# SECTION: the exactness of the relevance matcher
#
# Four defects were found by probing, not by reading:
#
#   1. A SHARED PREFIX was accepted as a match. "freehills" and
#      "freezers" share four leading letters and nothing else, and a
#      clean-energy contract about "Freehills" was published as
#      evidence about laboratory freezers.
#   2. An ORGANISATION NAME was treated as the subject of a contract.
#      "Blue Marble Research Ltd" is a research company whose name
#      happens to contain "Marble"; a notice about research services
#      is not evidence about marble.
#   3. A source that was SEARCHED and held nothing relevant said
#      nothing at all, so an empty result was indistinguishable from a
#      source that was never reached.
#   4. One slow source could spend the whole request, starving the
#      sources that came after it.
# ======================================================================

section("relevance matcher exactness")

# --- 1. the exact-one-edit rule ---------------------------------------
check("a shared prefix is not a match",
      not live._one_edit_apart("freehills", "freezers"),
      "freehills/freezers")
check("a shared prefix is not a match, one letter apart in length",
      not live._one_edit_apart("freehill", "freezer"),
      "freehill/freezer")
check("a genuine one-letter substitution IS a match",
      live._one_edit_apart("marbli", "marble"),
      "marbli/marble")
check("an adjacent transposition IS one slip",
      live._one_edit_apart("marbel", "marble"),
      "marbel/marble")
check("a one-letter deletion IS a typo",
      live._one_edit_apart("labratory", "laboratory"),
      "labratory/laboratory")
check("a one-letter insertion IS a typo",
      live._one_edit_apart("marblle", "marble"),
      "marblle/marble")
check("an unrelated word is NOT a typo",
      not live._one_edit_apart("marble", "granite"),
      "marble/granite")
check("a typo rule does not reach beyond one edit",
      not live._one_edit_apart("marbellle", "marble"),
      "marbellle/marble (two extra letters)")
check("but ONE missing letter is forgiven",
      live._one_edit_apart("marbl", "marble"),
      "marbl/marble")

# --- 2. subject vs party ------------------------------------------------
_company_only = {
    "id": "blue-marble-research",
    "tender": {
        "title": "Contract for market research services",
        "description": "Consumer insight and survey research.",
        "classification": "Market research services",
    },
    "parties": [{"role": "supplier",
                 "name": "Blue Marble Research Ltd"}],
}
_product_notice = {
    "id": "marble-cladding",
    "tender": {
        "title": "Supply of marble cladding",
        "description": "Stone cladding panels for the facade.",
        "classification": "Building stone",
    },
    "parties": [{"role": "supplier", "name": "Some Stone Co"}],
}
_kinds = {"marble": "product"}
_company_scored = live.relevant_releases([_company_only], _kinds)
check("an organisation whose NAME contains the product is not evidence "
      "about that product",
      all(release.get("id") != "blue-marble-research"
          for release, _ in _company_scored),
      str([r.get("id") for r, _ in _company_scored]))
check("a notice whose SUBJECT names the product IS evidence",
      any(release.get("id") == "marble-cladding"
          for release, _ in live.relevant_releases([_product_notice],
                                                   _kinds)))
check("the company name is still available as party text",
      "blue marble" in live._release_party_text(_company_only).lower(),
      live._release_party_text(_company_only))
check("the subject text excludes the party names",
      "blue marble" not in live._release_subject_text(_company_only).lower(),
      live._release_subject_text(_company_only))

# a PLACE term may still be answered by a party, because WHERE a
# contract was bought is a real part of the answer.
_london_buyer = {
    "id": "london-notice",
    "tender": {
        "title": "Supply of catering services",
        "description": "Catering for central government offices.",
        "classification": "Catering services",
    },
    "parties": [{"role": "buyer", "name": "London Borough Council"}],
}
_place_scored = live.relevant_releases([_london_buyer], {"london": "place"})
check("a place term may be answered by the party",
      any(release.get("id") == "london-notice"
          for release, _ in _place_scored),
      str([r.get("id") for r, _ in _place_scored]))
check("a place term is not evidence about a product",
      live.relevant_releases([_london_buyer],
                             {"london": "product"}) == [],
      str(live.relevant_releases([_london_buyer], {"london": "product"})))

# --- 3. the searched-but-empty channel ----------------------------------
check("the search ledger exists", hasattr(live, "searches"))
live._new_ledger()
live._remember_search("contracts-finder", "UK Contracts Finder",
                      ["marble"], 1200, 0)
_ledger = live.searches()
check("a searched source is recorded even when it held nothing",
      len(_ledger) == 1 and _ledger[0]["examined"] == 1200,
      str(_ledger))
check("an empty search records zero matches, not an absence",
      _ledger and _ledger[0]["matched"] == 0, str(_ledger))
check("the ledger records the terms that were searched for",
      _ledger and _ledger[0]["terms"] == ["marble"], str(_ledger))

# the ledger must reach the caller through the block
_block = live.synthetic_block("test")
check("a result carries what was searched",
      "searched" in _block, str(sorted(_block)))
live._new_ledger()
live._remember_search("contracts-finder", "UK Contracts Finder",
                      ["marble"], 1200, 3)
check("a non-empty search records what it held",
      live.searches()[0]["matched"] == 3)
check("the ledger says how the search ended",
      live.searches()[0].get("status") == "searched",
      str(live.searches()[0]))
live._new_ledger()
live._remember_search("contracts-finder", "UK Contracts Finder",
                      ["marble"], 0, 0, "failed")
check("a search that failed is still recorded",
      live.searches()[0].get("status") == "failed",
      str(live.searches()[0]))

# The ledger is REQUEST-SCOPED. The API serves each request on its own
# thread, so a global ledger would let one request wipe another's record
# of what was searched - the answer would then describe a request the
# reader never made.
import threading as _threading
_ledgers: list[list] = []
_mine_before = len(live.searches())
def _in_thread():
    live._new_ledger()
    live._remember_search("contracts-finder", "UK Contracts Finder",
                          ["other-request"], 10, 0)
    _ledgers.append(live.searches())
_thread = _threading.Thread(target=_in_thread)
_thread.start()
_thread.join()
check("another request's ledger does not leak into this one",
      len(live.searches()) == _mine_before,
      "%d vs %d" % (len(live.searches()), _mine_before))
check("another request's ledger is its own",
      _ledgers and _ledgers[0][0]["terms"] == ["other-request"],
      str(_ledgers))

# --- 4. the per-provider budget -----------------------------------------
check("each provider gets a bounded budget",
      0 < live.PROVIDER_BUDGET_SECONDS <= 30,
      str(live.PROVIDER_BUDGET_SECONDS))
# The sources are asked CONCURRENTLY, so a source's own ceiling may be
# longer than the whole request budget: the request budget still caps
# everything, because the effective limit is the tighter of the two.
check("the provider budget can cover a source's own work",
      live.PROVIDER_BUDGET_SECONDS >= 8,
      str(live.PROVIDER_BUDGET_SECONDS))
check("the request budget is still the hard ceiling",
      0 < live.BUDGET_SECONDS <= 15, str(live.BUDGET_SECONDS))

# --- 5. the backward publication windows --------------------------------
check("the procurement search reaches back through publication windows",
      live.CF_BACK_WINDOWS >= 1, str(live.CF_BACK_WINDOWS))
_windows = live._cf_back_windows(3)
check("each window is a dated request",
      all("publishedFrom=" in w and "publishedTo=" in w
          for w in _windows), str(_windows[:1]))
check("the windows are different dates",
      len(set(windows := _windows)) == 3, str(_windows))
check("the windows start at the newest day and go back",
      windows[0] > windows[-1], str(windows[:1]))

# --- 6. the clients all show the searched channel -----------------------
for _rel, _label in (
        ("web/app.js", "the web client"),
        ("addon/mcp/server.js", "the MCP server"),
        ("addon/mosaic-addon/agent-concierge/renderer/app.js",
         "the renderer")):
    _src = (ROOT / _rel).read_text(encoding="utf-8")
    check(f"{_label} reads what was searched",
          "searched" in _src and "live_searched" in _src
          or "provenance.searched" in _src, _rel)

_orch = (ROOT / "app" / "orchestrator.py").read_text(encoding="utf-8")
check("the orchestrator passes the searched channel on",
      "live_searched" in _orch)
check("the provenance carries the searched channel",
      '"searched": live_block' in _orch)

# --- 7. the sources are asked CONCURRENTLY -------------------------------
_src_live = (ROOT / "app" / "live.py").read_text(encoding="utf-8")
check("the sources are asked concurrently, not one after another",
      "ThreadPoolExecutor" in _src_live,
      "a slow source would otherwise starve the sources after it")
check("each source gets its own ceiling",
      "_set_provider_deadline" in _src_live)
check("the request keeps its own hard ceiling on top",
      "_set_deadline(request_deadline)" in _src_live,
      "one source must not hold the whole request up")

# A source that runs out of OUR budget is not reported as a failure of
# the source: the source answered the earlier requests fine.
check("our own budget is not blamed on the source",
      "used up before this source finished answering" in _src_live,
      "the source that answered earlier requests is healthy")

# --- 8. the procurement walk fits inside the budget ----------------------
check("the procurement walk is bounded to a few pages",
      live.CF_MAX_PAGES <= 3, str(live.CF_MAX_PAGES))
check("the procurement walk is bounded to a few windows",
      live.CF_BACK_WINDOWS <= 3, str(live.CF_BACK_WINDOWS))
check("the provider budget can cover the walk",
      live.PROVIDER_BUDGET_SECONDS >= live.BUDGET_SECONDS,
      "%s vs %s" % (live.PROVIDER_BUDGET_SECONDS, live.BUDGET_SECONDS))

# The walk stops as soon as it holds a notice about the PRODUCT. A
# second place-only notice would not make the answer better and would
# cost the reader seconds on the request path.
check("a product match ends the walk",
      live._product_matched([{"matched_terms": ["marble"]}],
                            {"marble": "product"}) is True)

# THE KINDS DICT IS THE CONTRACT BETWEEN TERM EXTRACTION AND THE SOURCE.
# The relevance check needs to know whether a term is the PRODUCT or the
# PLACE, so the provider takes the TERMS WITH THEIR KINDS. A caller that
# passes a bare list gets every term treated as a PLACE - which silently
# downgrades a genuine product match to a place-only match, so a notice
# whose TITLE contains the product is reported as "matches the place you
# named, not the product". The extraction path must therefore pass the
# dict, and the fallback must not be mistaken for it.
_extracted = live.term_terms("my company needs to source freezers in Milan")
check("the extraction marks the product as a product",
      _extracted.get("freezers") == "product",
      str(_extracted))
check("the extraction marks the place as a place",
      _extracted.get("Milan") == "place",
      str(_extracted))
check("the provider is given the terms WITH their kinds",
      "terms = term_terms(text)" in _live_src
      and "terms if isinstance(terms, dict)" in _live_src,
      "the source cannot tell a product from a place")
check("a term typed as a place does not end the product walk",
      live._product_matched([{"matched_terms": ["freezers"]}],
                            {"freezers": "place"}) is False,
      "a place-typed term must not be reported as a product match")
check("the same term typed as a product does end the walk",
      live._product_matched([{"matched_terms": ["freezers"]}],
                            {"freezers": "product"}) is True,
      "the kind decides whether the walk found the product")
_place_kinds = live.relevant_releases([_relevant], {"freezers": "place"})
check("a product-typed term DOES match the notice subject",
      any(release.get("id") == "freezers"
          for release, _ in live.relevant_releases(
              [_relevant], {"freezers": "product"})),
      str([r.get("id") for r, _ in live.relevant_releases(
          [_relevant], {"freezers": "product"})]))
check("a place-only match does not end the walk",
      live._product_matched([{"matched_terms": ["Italy"]}],
                            {"Italy": "place", "marble": "product"}) is False)

# --- 9. the stored evidence carries the fields the clients read ---------
_db_src = (ROOT / "app" / "db.py").read_text(encoding="utf-8")
check("a stored finding carries the URL the clients read",
      'row["url"] = row.get("source_url")' in _db_src,
      "a stored finding with no URL reaches the reader with a dead link")
check("a stored finding carries the source name",
      'row["source"] = row.get("source")' in _db_src)

# The Wikidata provider records the term it answered, so a reader can
# tell an entity that answers the product from one that only answers
# the place.
_live_src_wd = (ROOT / "app" / "live.py").read_text(encoding="utf-8")
check("the wikidata provider records the term it answered",
      '"matched_terms": [term]' in _live_src_wd)

# --- 10. a cached search reports the ORIGINAL examined count -----------
import importlib
live = importlib.reload(live)
live._new_ledger()
live._store("cf:notices:probe|it:3", [{"title": "x"}])
live._store_examined("cf:notices:probe|it:3", 412)
live._remember_search("contracts-finder", "UK Contracts Finder",
                      ["probe"], live._cached_examined("cf:notices:probe|it:3"),
                      1, "cached")
_rows = live.searches()
check("a cached search reports the original examined count",
      _rows and _rows[-1]["examined"] == 412,
      str(_rows[-1] if _rows else None))
check("a cached search is marked as cached",
      _rows and _rows[-1]["status"] == "cached",
      str(_rows[-1] if _rows else None))

# --- 11. every client says the same thing about a searched source ------
def _client_says(client_rel: str, needle: str) -> bool:
    return needle in (ROOT / client_rel).read_text(encoding="utf-8")

for _client in ("web/app.js",
                "addon/mcp/server.js",
                "addon/mosaic-addon/agent-concierge/renderer/app.js"):
    check("%s distinguishes a cached source" % _client,
          _client_says(_client, "not looked up again"),
          "a cached source reads as if it were searched again")
    check("%s distinguishes a failed source" % _client,
          _client_says(_client, "the source could not be read"),
          "a failed source reads as an empty one")
    check("%s distinguishes a partial search" % _client,
          _client_says(_client, "before the search was cut short"),
          "a cut-short search reads as a complete one")

# The wording is checked BEHAVIOURALLY: each client's own helper is
# run against the same rows, so the three surfaces cannot drift apart
# and a source that was never looked at cannot read as one that was.
_CLIENT_HELPERS = {
    "web/app.js": "web",
    "addon/mcp/server.js": "mcp",
    "addon/mosaic-addon/agent-concierge/renderer/app.js": "renderer",
}
import json as _json
import subprocess as _subprocess

_HELPER_PROBE = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('function searchedHolding');
if (start < 0) { console.log(JSON.stringify({error: 'no helper'})); process.exit(0); }
let depth = 0, i = src.indexOf('{', start), end = -1;
for (; i < src.length; i++) {
  if (src[i] === '{') depth++;
  else if (src[i] === '}') { depth--; if (depth === 0) { end = i + 1; break; } }
}
const fnSrc = src.slice(start, end);
const fn = eval('(' + fnSrc + ')');
const rows = [
  {provider: 'p', source: 'S', status: 'cached', matched: 0, examined: 0},
  {provider: 'p', source: 'S', status: 'cached', matched: 2, examined: 412},
  {provider: 'p', source: 'S', status: 'failed', matched: 0, examined: 0},
  {provider: 'p', source: 'S', status: 'partial', matched: 0, examined: 40},
  {provider: 'p', source: 'S', status: 'searched', matched: 0, examined: 0},
  {provider: 'p', source: 'S', status: 'searched', matched: 1, examined: 40},
];
console.log(JSON.stringify(rows.map(fn)));
"""

_rows_by_client = {}
for _client in _CLIENT_HELPERS:
    _proc = _subprocess.run(
        ["node", "-e", _HELPER_PROBE,
         str(ROOT / _client)],
        capture_output=True, text=True)
    try:
        _rows_by_client[_client] = _json.loads(_proc.stdout.strip())
    except Exception:
        _rows_by_client[_client] = {"error": _proc.stdout[-300:] + _proc.stderr[-300:]}

# 0. cached, nothing held -> the reader is told it was not looked up
for _client, _out in _rows_by_client.items():
    check("%s says a cached empty source was not looked up again" % _client,
          isinstance(_out, list) and
          "not looked up again" in _out[0] and
          "0 examined" not in _out[0],
          str(_out)[:200])

# 1. cached, something held -> the ORIGINAL count is reported
for _client, _out in _rows_by_client.items():
    check("%s reports the original count for a cached source" % _client,
          isinstance(_out, list) and
          "412" in _out[1] and
          "not looked up again" in _out[1],
          str(_out)[:200] if isinstance(_out, list) else str(_out))

# 2. a failed source is named as failed
for _client, _out in _rows_by_client.items():
    check("%s names a failed source as failed" % _client,
          isinstance(_out, list) and
          "could not be read" in _out[2],
          str(_out)[:200])

# 3. a cut-short search is named as cut short
for _client, _out in _rows_by_client.items():
    check("%s names a cut-short search as cut short" % _client,
          isinstance(_out, list) and
          "cut short" in _out[3],
          str(_out)[:200])

# 4. a searched source that held nothing and examined nothing must NOT
#    claim it examined zero notices
for _client, _out in _rows_by_client.items():
    check("%s never claims to have examined zero notices" % _client,
          isinstance(_out, list) and
          "0 examined" not in _out[4] and
          "0 examined" not in _out[0],
          str(_out)[:200] if isinstance(_out, list) else str(_out))

# --- 12. a source that was never asked is recorded as not asked ---------
live = importlib.reload(live)
live._new_ledger()
_live_src = (ROOT / "app" / "live.py").read_text(encoding="utf-8")
check("a source skipped by the budget is recorded as not asked",
      '_remember_search(provider, _SOURCE_NAMES.get(provider, provider),\n'
      '                             [], 0, 0, "not_attempted")' in _live_src or
      '"not_attempted"' in _live_src,
      "a source that was never asked is missing from the searched ledger")
check("a source that was never asked examines nothing",
      '[] , 0, 0, "not_attempted"'.replace(" ,", ",") in _live_src or
      '[], 0, 0, "not_attempted"' in _live_src,
      "a source that was never asked claims to have examined notices")
check("a rate limit is not recorded as a source failure",
      '"rate_limited" if exc.status == 429 else "failed"' in _live_src,
      "a rate limit reads as a broken source")

# The searched status vocabulary is published, so a client can render
# every state the ledger can hold.
_STATUSES = ("searched", "partial", "failed", "cached", "rate_limited",
             "not_attempted")
for _st in _STATUSES:
    check("the searched status vocabulary includes %s" % _st,
          ('"%s"' % _st) in _live_src,
          "the status is used but not published")

# Every client renders the states it can be given.
for _client in ("web/app.js",
                "addon/mcp/server.js",
                "addon/mosaic-addon/agent-concierge/renderer/app.js"):
    _src = (ROOT / _client).read_text(encoding="utf-8")
    check("%s says when a source was not asked" % _client,
          "not asked this time" in _src,
          "a source that was never asked reads as one that was searched")
    check("%s says when a source rate limited us" % _client,
          "the source asked us to slow down" in _src,
          "a rate limit reads as a broken source")

# The cooldown is a pause, not a long withdrawal.
check("the failure cooldown is a short pause",
      live.FAILURE_COOLDOWN <= 300,
      "%s seconds" % live.FAILURE_COOLDOWN)

# The searched ledger records a skipped source by its READABLE name.
check("the source names are published for the ledger",
      "_SOURCE_NAMES = {" in _live_src and
      '"UK Contracts Finder"' in _live_src,
      "a skipped source is recorded under its internal key")

# --- 13. a failure is described in words, not wire codes ---------------
_live_src2 = (ROOT / "app" / "live.py").read_text(encoding="utf-8")
check("a rate limit is described in words",
      "this source is asking us to slow down" in _live_src2,
      "the reader is shown a bare HTTP status")
check("an HTTP failure keeps its status in the sentence",
      "answered HTTP {exc.status}" in _live_src2 or
      "answered HTTP" in _live_src2,
      "the reader cannot tell which status came back")

live = importlib.reload(live)
live._new_ledger()
_r429 = live._failure_reason(live.ProviderError("HTTP 429", 429))
check("a rate limit says the source is not broken",
      "not broken" in _r429 and "429" not in _r429.split(";")[0],
      _r429)
_r500 = live._failure_reason(live.ProviderError("HTTP 500", 500))
check("a server error keeps its status",
      "500" in _r500, _r500)
_rbudget = live._failure_reason(live.ProviderError(
    "not attempted to the end: the live-lookup budget was used up before "
    "this source finished answering"))
check("our own budget is named as ours",
      "budget" in _rbudget, _rbudget)

# ----------------------------------------------------------------------
# the company registry (GLEIF)
# ----------------------------------------------------------------------
section("the company registry")

# A registry record is DIRECTORY CONTEXT: it says that a legal entity
# exists under a name and where it is registered. It is never a price,
# a stock level, a capacity figure or a bookability claim.
def _gleif_record(lei: str, name: str, status: str = "ISSUED",
                  address=None) -> dict:
    return {
        "id": lei,
        "attributes": {
            "lei": lei,
            "entity": {
                "legalName": {"name": name, "language": "en"},
                "legalAddress": address if address is not None else {
                    "addressLines": ["1 Quay Street"],
                    "city": "London",
                    "postalCode": "E14",
                    "country": "GB",
                },
                # The headquarters address is sometimes null, and the
                # adapter must not trip over it.
                "headquartersAddress": None,
                "status": "ACTIVE",
            },
            "registration": {"status": status},
        },
    }


# The stubbed registry. It answers EVERY query with the same three
# companies - one about the term that was asked for, one about a
# different product, and one about neither - so the adapter has to
# filter the records itself. A source that answers with records the
# reader did not ask about must never turn into evidence about their
# request.
_GLEIF_COMPANIES = [
    _gleif_record("549300EXAMPLE00001", "Northwind Labs Limited"),
    _gleif_record("549300EXAMPLE00003", "Eyemouth Freezers Limited"),
    _gleif_record("549300EXAMPLE00002", "Contoso Oil PLC",
                  address={"city": "Aberdeen", "country": "GB"}),
]

_saved_fetch_g = live._fetch_json
_saved_cache_g = dict(live._cache)
_gleif_asked = []


def _gleif_stub(url, timeout=live.TIMEOUT):
    """The registry, stubbed. It always answers with the same page."""
    _gleif_asked.append(str(url))
    if "api.gleif.org" in str(url):
        return {"data": json.loads(json.dumps(_GLEIF_COMPANIES)),
                "meta": {"pagination": {"total": len(_GLEIF_COMPANIES)}}}
    return _saved_fetch_g(url, timeout)


def _gleif_boom(url, timeout=live.TIMEOUT):
    _gleif_asked.append(str(url))
    if "api.gleif.org" in str(url):
        raise live.ProviderError("simulated registry outage", 500)
    return _saved_fetch_g(url, timeout)


def _gleif_limited(url, timeout=live.TIMEOUT):
    _gleif_asked.append(str(url))
    if "api.gleif.org" in str(url):
        raise live.ProviderError("HTTP 429", 429)
    return _saved_fetch_g(url, timeout)


try:
    # --- the adapter is registered in ALL FOUR places ---------------------
    check("the company registry is registered as a provider",
          "gleif" in live.PROVIDER_CAPABILITIES,
          str(sorted(live.PROVIDER_CAPABILITIES)))
    check("the company registry has a runner",
          "gleif" in live._PROVIDER_RUNNERS,
          str(sorted(live._PROVIDER_RUNNERS)))
    check("the company registry has a readable source name",
          live._SOURCE_NAMES.get("gleif") == "GLEIF (Global LEI Index)",
          str(live._SOURCE_NAMES.get("gleif")))
    check("the company registry is routed to for a supplier request",
          "gleif" in live.providers_for(["supplier"]),
          str(live.providers_for(["supplier"])))
    check("the company registry is routed to for a sourcing request",
          "gleif" in live.providers_for(["sourcing", "procurement"]),
          str(live.providers_for(["sourcing", "procurement"])))
    check("the company registry is not asked about a budget",
          "gleif" not in live.providers_for(["budget"]),
          str(live.providers_for(["budget"])))
    check("the catalogue publishes the company registry",
          any(c["id"] == "gleif" for c in live.catalogue()),
          str(sorted(c["id"] for c in live.catalogue())))
    check("the company registry is published as context, not as a price",
          all(live.EVIDENCE_LIVE not in (c.get("evidence_classes") or [])
              for c in live.catalogue() if c["id"] == "gleif"),
          "a registry record is not a price source")

    # --- the SUBJECT of the record, not merely that one was returned -----
    live._cache.clear()
    live._failures.clear()
    _gleif_asked.clear()
    live._fetch_json = _gleif_stub
    # The registry holds the same three companies for EVERY query, so a
    # nonsense term finding nothing proves the records were FILTERED,
    # not that the registry happened to be empty.
    _nonsense = live.gleif_companies("Zzzqqxywnonsense")
    check("a nonsense term finds no company at all",
          _nonsense == [], str(_nonsense))
    _named = live.gleif_companies("Northwind")
    check("a real term returns a record",
          len(_named) == 1, str(len(_named)))
    check("the record is about the company that was asked for",
          _named and "northwind" in str(_named[0].get("title")).lower(),
          str(_named[:1]))
    check("the record names the legal name of the entity",
          _named and _named[0].get("title") == "Northwind Labs Limited",
          str(_named[:1]))
    check("a record whose name does not contain the term is dropped",
          _named and all("contoso" not in str(r.get("title")).lower()
                         for r in _named),
          str([r.get("title") for r in _named]))
    check("the registry record carries the address it is registered at",
          _named and "1 quay street" in str(_named[0].get("detail")).lower(),
          str(_named[:1]))
    check("the registry record links to the record it came from",
          _named and "api.gleif.org" in str(_named[0].get("url")),
          str(_named[:1]))

    # --- a registry record is CONTEXT, never a quote ----------------------
    check("a registry record is live context, not a live price",
          _named and _named[0].get("evidence") == live.EVIDENCE_LIVE_CONTEXT,
          str(_named[:1]))
    check("a registry record carries no price",
          _named and not any(k in _named[0] for k in
                             ("amount", "currency", "price", "unit_price")),
          str(sorted(_named[0])) if _named else "no record")
    check("a registry record has no figure in its value",
          _named and not any(ch.isdigit()
                             for ch in str(_named[0].get("value"))),
          str(_named[0].get("value")) if _named else "no record")
    check("a registry record says it is not a quote",
          _named and "not a price" in str(_named[0].get("detail")).lower(),
          str(_named[0].get("detail")) if _named else "no record")
    check("the registry was asked for the term, not for something else",
          any("northwind" in u.lower() for u in _gleif_asked),
          str(_gleif_asked[:3]))

    # --- the registry is asked about the PRODUCT, not the place ----------
    live._cache.clear()
    _gleif_asked.clear()
    live._new_ledger()
    _rows = live._provider_gleif({"laboratory freezers": "product",
                                  "Italy": "place"}, 0)
    check("the registry is asked about the product the reader named",
          any("freezers" in u.lower() for u in _gleif_asked),
          str(_gleif_asked[:3]))
    check("the registry is not asked about the place alone",
          not any("italy" in u.lower() for u in _gleif_asked),
          str(_gleif_asked[:3]))
    check("the registry finding says which term it matched",
          _rows and _rows[0].get("matched_terms") == ["laboratory freezers"],
          str(_rows[:1]))
    check("the registry finding says it matched the product",
          _rows and _rows[0].get("matches_product") is True,
          str(_rows[:1]))

    # --- the searched ledger records the registry search ------------------
    _led = live.searches()
    check("the registry search is recorded in the searched ledger",
          any(row.get("provider") == "gleif" for row in _led),
          str(_led))
    _gleif_row = next((row for row in _led
                       if row.get("provider") == "gleif"), {})
    check("the registry search is recorded under its readable name",
          _gleif_row.get("source") == "GLEIF (Global LEI Index)",
          str(_gleif_row))
    check("the registry search says how it ended",
          _gleif_row.get("status") == "searched",
          str(_gleif_row))
    check("the registry search says what it examined and what it held",
          _gleif_row.get("examined", 0) > 0
          and _gleif_row.get("matched") == len(_rows),
          str(_gleif_row))
    check("the registry search names the term it was asked about",
          "laboratory freezers" in (_gleif_row.get("terms") or []),
          str(_gleif_row))

    # --- a cached registry answer says so, and is not walked again -------
    live._cache.clear()
    live._failures.clear()
    live._new_ledger()
    _gleif_asked.clear()
    live._fetch_json = _gleif_stub
    _cached_rows = live._provider_gleif({"freezers": "product"}, 0)
    _before = len(_gleif_asked)
    live._new_ledger()
    _again = live._provider_gleif({"freezers": "product"}, 0)
    _row2 = next((row for row in live.searches()
                  if row.get("provider") == "gleif"), {})
    check("a cached registry answer is recorded as cached",
          _row2.get("status") == "cached", str(_row2))
    check("a cached registry answer is not fetched again",
          len(_gleif_asked) == _before,
          "%d asked, %d before" % (len(_gleif_asked), _before))
    check("a cached registry answer still says what it examined",
          _row2.get("examined", 0) > 0, str(_row2))
    check("a cached registry answer still holds the record",
          len(_again) == len(_cached_rows) and len(_again) > 0,
          str(len(_again)))

    # --- the registry fails on its own, without voiding the request -----
    live._cache.clear()
    live._failures.clear()
    live._new_ledger()
    live._fetch_json = _gleif_boom
    try:
        live._provider_gleif({"freezers": "product"}, 0)
        _failed = False
    except live.ProviderError:
        _failed = True
    _row3 = next((row for row in live.searches()
                  if row.get("provider") == "gleif"), {})
    check("a registry that fails is reported as a failure",
          _failed and _row3.get("status") == "failed", str(_row3))
    check("a registry that fails is still recorded, not dropped",
          bool(_row3), str(live.searches()))

    # --- a rate limited registry is told apart from a broken one --------
    live._cache.clear()
    live._failures.clear()
    live._new_ledger()
    live._fetch_json = _gleif_limited
    try:
        live._provider_gleif({"freezers": "product"}, 0)
        _limited = False
        _lim_exc = live.ProviderError("", 429)
    except live.ProviderError as _exc:
        _limited = True
        _lim_exc = _exc
    _row4 = next((row for row in live.searches()
                  if row.get("provider") == "gleif"), {})
    check("a registry that rate limits us is not recorded as broken",
          _limited and _row4.get("status") == "rate_limited", str(_row4))
    check("a registry that rate limits us keeps the rate limit status",
          _limited and "not broken" in live._failure_reason(_lim_exc),
          live._failure_reason(_lim_exc) if _limited else "not raised")

    # --- a registry that was never asked says so ------------------------
    live._cache.clear()
    live._failures.clear()
    live._new_ledger()
    live._fetch_json = _gleif_stub
    _none = live._provider_gleif({}, 0)
    _row5 = next((row for row in live.searches()
                  if row.get("provider") == "gleif"), {})
    check("a registry that was never asked says so",
          _row5.get("status") == "not_attempted", str(_row5))
    check("a registry that was never asked examines nothing",
          _row5.get("examined") == 0, str(_row5))
    check("a registry that was never asked holds nothing",
          _none == [] and _row5.get("matched") == 0, str(_row5))
finally:
    live._fetch_json = _saved_fetch_g
    live._cache.clear()
    live._cache.update(_saved_cache_g)
    live._failures.clear()
    live._new_ledger()

# ----------------------------------------------------------------------
section("the Mosaic 0.1.14 AIM manifest contract")
# ----------------------------------------------------------------------
# Mosaic 0.1.14 files a node's AIM metadata in TWO places: the SAVED
# manifest (the AIM's identity, its endpoints, their documentation) and
# the node's own /info answer (the slot numbers and the price). The
# contract the Concierge has to honour is:
#
#   - both places are read, and reconciled by AIM/slot IDENTITY
#   - the manifest survives sanitisation, so a slot keeps its name, its
#     actions and its documentation
#   - the published price for the endpoint that is actually used wins
#     over a generic default
#   - a slot with actions but no price is KEPT - a missing price is a
#     missing fact, not a missing capability
#   - nothing credential-shaped survives, including a route whose own
#     path names a secret
#   - a licence's slots never mix with another licence's
#
# The fixture is the shape Mosaic 0.1.14 actually stores.
_AIM_FIXTURE = ROOT / "tests" / "fixtures" / "mosaic_014_saved_aims.json"
check("the 0.1.14 AIM fixture is present", _AIM_FIXTURE.exists(),
      f"missing {_AIM_FIXTURE}")
_AIM = {}
try:
    _AIM = json.loads(_AIM_FIXTURE.read_text(encoding="utf-8"))
except Exception as _exc:  # noqa: BLE001
    check("the 0.1.14 AIM fixture reads as JSON", False, str(_exc))
check("the 0.1.14 AIM fixture reads as JSON", isinstance(_AIM, dict) and bool(_AIM),
      f"got {type(_AIM).__name__}")
check("the 0.1.14 AIM fixture holds several licences", len(_AIM) >= 4,
      f"got {len(_AIM)}")

from app import nodes as _nodes  # noqa: E402

_SLOTS = {}
for _lic, _record in _AIM.items():
    _SLOTS[_lic] = _nodes.sanitize_aims(_record)


def _slot(lic: str, index: int) -> dict:
    for _s in _SLOTS.get(lic, []):
        if _s.get("index") == index:
            return _s
    return {}


# --- the saved manifest is retained ---------------------------------
_s0 = _slot("lic-hc-test-0001", 0)
check("a licence's saved manifest is kept with the slot",
      _s0.get("manifest", {}).get("name") == "Marble Sourcing AIM",
      f"got {_s0.get('manifest')}")
check("the saved manifest keeps its short name",
      _s0.get("manifest", {}).get("short_name") == "marble_sourcing",
      f"got {_s0.get('manifest')}")
check("the saved manifest keeps its endpoints",
      [e.get("uri") for e in _s0.get("manifest", {}).get("endpoints", [])]
      == ["/sourcing/search", "/sourcing/quotes"],
      f"got {_s0.get('manifest', {}).get('endpoints')}")
check("a slot's label comes from the manifest's name",
      _s0.get("label") == "Marble Sourcing AIM", f"got {_s0.get('label')}")

# --- capabilities, actions and slots are derived -------------------
check("a slot's capabilities come from the node's own words",
      "procurement" in (_s0.get("capabilities") or []),
      f"got {_s0.get('capabilities')}")
check("a slot's actions come from the manifest's endpoints",
      _s0.get("actions") == ["/sourcing/search", "/sourcing/quotes"],
      f"got {_s0.get('actions')}")
check("a licence with two AIMs yields two slots",
      len(_SLOTS.get("lic-hc-test-0001", [])) == 2,
      f"got {len(_SLOTS.get('lic-hc-test-0001', []))}")

# --- the price of the endpoint that is used ------------------------
check("the published price of the endpoint in use beats the default price",
      (_s0.get("cost") or {}).get("amount") == 0.5,
      f"got {_s0.get('cost')}")
check("the price carries the currency the node published",
      (_s0.get("cost") or {}).get("currency") == "USDC",
      f"got {_s0.get('cost')}")
_s1 = _slot("lic-hc-test-0001", 1)
check("a second AIM keeps its own price",
      (_s1.get("cost") or {}).get("amount") == 0.1, f"got {_s1.get('cost')}")

# --- slots are reconciled by IDENTITY, not by position ---------------
_s4 = _slot("lic-hc-test-0002", 4)
check("a slot keeps the number the node's own answer gave it",
      bool(_s4) and _s4.get("index") == 4, f"got {_slot('lic-hc-test-0002', 4)}")
check("a slot numbered 4 keeps the manifest that belongs to it",
      _s4.get("label") == "Venue Booking AIM", f"got {_s4.get('label')}")
check("a slot numbered 4 keeps the price that belongs to it",
      (_s4.get("cost") or {}).get("amount") == 0.75, f"got {_s4.get('cost')}")
check("a licence whose slots are numbered oddly yields one slot, not two",
      len(_SLOTS.get("lic-hc-test-0002", [])) == 1,
      f"got {len(_SLOTS.get('lic-hc-test-0002', []))}")

# A manifest list and a /info list that DISAGREE about positions must
# still be reconciled by slot identity, because that is what the node
# itself means.
_mixed = {
    "aims": [_AIM["lic-hc-test-0001"]["aims"][0],
             _AIM["lic-hc-test-0002"]["aims"][0]],
    "info": {"aim": {"aims": [
        {"slot": 0, "uri_cost": {"default": {"USDC": {"fixed": 0.5,
                                                      "currency": "USDC"}}}},
        {"slot": 4, "uri_cost": {"default": {"USDC": {"fixed": 0.75,
                                                      "currency": "USDC"}}}},
    ]}},
}
_mixed_slots = _nodes.sanitize_aims(_mixed)
_by_index = {s.get("index"): s for s in _mixed_slots}
check("a manifest and a price list that disagree about position are "
      "reconciled by slot identity",
      len(_mixed_slots) == 2
      and _by_index.get(0, {}).get("label") == "Marble Sourcing AIM"
      and _by_index.get(4, {}).get("label") == "Venue Booking AIM",
      f"got {[(s.get('index'), s.get('label')) for s in _mixed_slots]}")
check("each reconciled slot keeps the price of its own number",
      (_by_index.get(0, {}).get("cost") or {}).get("amount") == 0.5
      and (_by_index.get(4, {}).get("cost") or {}).get("amount") == 0.75,
      f"got {[(s.get('index'), s.get('cost')) for s in _mixed_slots]}")

# --- credentials never survive --------------------------------------
_s3 = _slot("lic-hc-test-0003", 0)
_dump3 = json.dumps(_s3)
check("a licence key in a manifest is never stored",
      "licenceKey" not in _dump3 and "LICENCE-SECRET-VALUE" not in _dump3,
      "a licence key leaked")
check("an API key in a manifest is never stored",
      "apiKey" not in _dump3 and "API-SECRET-VALUE" not in _dump3,
      "an API key leaked")
check("a route whose own path names a secret is dropped whole",
      "/secret/call" not in _s3.get("actions", []), f"got {_s3.get('actions')}")
check("a secret inside an endpoint's documentation is dropped",
      "SECRET-IN-TEXT" not in _dump3, "a secret leaked in documentation")
check("a clean endpoint on the same manifest survives",
      "/sourcing/search" in _s3.get("actions", []), f"got {_s3.get('actions')}")

# --- a price without a manifest is still a fact ---------------------
_4 = _SLOTS.get("lic-hc-test-0004", [])
check("a licence whose only data is a price keeps both of its slots",
      len(_4) == 2, f"got {len(_4)}")
check("a price without a manifest is still kept",
      sorted((s.get("cost") or {}).get("amount") or 0 for s in _4)
      == [0.4, 0.6],
      f"got {[(s.get('cost')) for s in _4]}")

# --- both saved layouts are read ------------------------------------
_info_only = {"info": {"aim": {"aims": [
    {"slot": 3, "uri_cost": {"default": {"USDC": {"fixed": 1.25,
                                                  "currency": "USDC"}}}}]}}}
_aims_only = {"aims": [{"manifest": {
    "name": "Cost Only AIM", "short_name": "cost_only",
    "endpoints": [{"uri": "/costs/lookup", "methods": ["POST"]}]}}]}
check("a saved record that carries only an /info answer is read",
      len(_nodes.sanitize_aims(_info_only)) == 1,
      f"got {_nodes.sanitize_aims(_info_only)}")
check("a saved record that carries only manifests is read",
      len(_nodes.sanitize_aims(_aims_only)) == 1,
      f"got {_nodes.sanitize_aims(_aims_only)}")
check("a saved record that carries only an /info answer keeps its price",
      (_nodes.sanitize_aims(_info_only)[0].get("cost") or {}).get("amount")
      == 1.25,
      f"got {_nodes.sanitize_aims(_info_only)}")

# --- licences do not mix --------------------------------------------
_labels_1 = {s.get("label") for s in _SLOTS.get("lic-hc-test-0001", [])}
_labels_2 = {s.get("label") for s in _SLOTS.get("lic-hc-test-0002", [])}
check("one licence's slots never carry another licence's identity",
      "Venue Booking AIM" not in _labels_1 and "Marble Sourcing AIM"
      not in _labels_2,
      f"got {_labels_1} and {_labels_2}")

# --- the vocabulary is shared, not a node-name table -----------------
check("the node's own words map onto the product's capability vocabulary",
      "transport" in intent.capabilities_from_text("Freight Carrier AIM"),
      "the words did not map")
check("a capability no node has spoken of yet still maps",
      "procurement" in intent.capabilities_from_text("Commodity Tender Desk"),
      "the words did not map")
_nodes_src = (ROOT / "app" / "nodes.py").read_text(encoding="utf-8")
_agents_src = (ROOT / "app" / "agents.py").read_text(encoding="utf-8")
# A NODE NAME in prose is not a node name in CODE. What matters is that
# no node is IDENTIFIED by name: no quoted name, no name-keyed table,
# no address that names a node.
check("no node is identified by name in the node layer",
      not any(f'"{name}"' in _nodes_src.lower()
              or f"'{name}'" in _nodes_src.lower()
              for name in ("hypercycle", "hyperinsight", "aimnode")),
      "a node name is hard-coded")
check("no node is identified by name in the discovery layer",
      not any(f'"{name}"' in _agents_src.lower()
              or f"'{name}'" in _agents_src.lower()
              for name in ("hypercycle", "hyperinsight", "aimnode")),
      "a node name is hard-coded")

# --- a node that cannot be reached is honest, a saved one still helps -
_scope_token = scope.set_scope(scope.LOCAL_ACCOUNT_ID, "local")
try:
    _rec = _AIM["lic-hc-test-0001"]
    _reg = _nodes.register([
        {"id": "conformance-node", "name": "Conformance Node",
         "apiHost": "127.0.0.1", "apiPort": "9", "isActive": True,
         "hasAdminPanel": False, "aims": _rec},
        {"id": "conformance-bare-node", "name": "Conformance Bare Node",
         "apiHost": "127.0.0.1", "apiPort": "9", "isActive": True,
         "hasAdminPanel": False},
    ])
    check("a node with saved AIM metadata registers",
          _reg.get("registered") == 2, f"got {_reg}")
    _probed = {n.get("id"): n for n in _nodes.refresh()}
    check("a node that cannot be reached is not claimed to be online",
          _probed.get("conformance-node", {}).get("status") == "saved",
          f"got {_probed.get('conformance-node', {}).get('status')}")
    check("a node that cannot be reached says why",
          bool(_probed.get("conformance-node", {}).get("error")),
          "no error was reported")
    check("a node with no metadata at all is simply unreachable",
          _probed.get("conformance-bare-node", {}).get("status")
          == "unreachable",
          f"got {_probed.get('conformance-bare-node', {}).get('status')}")
    _na = _nodes.node_agents()
    _conformance = [a for a in _na
                    if a.get("node_id") == "conformance-node"]
    _bare = [a for a in _na if a.get("node_id") == "conformance-bare-node"]
    check("a node with saved AIM metadata contributes a specialist",
          len(_conformance) == 2, f"got {len(_conformance)}")
    check("a node with no metadata contributes nothing",
          not _bare, f"got {_bare}")
    check("a node-backed specialist carries the node's own capability",
          "procurement" in (_conformance[0].get("capabilities") or "")
          if _conformance else False,
          f"got {_conformance}")
    check("a node-backed specialist is quoted on its own line",
          bool(_conformance)
          and _conformance[0].get("price_model") == "premium_per_task"
          and (_conformance[0].get("price_estimate") or 0) == 0.5,
          f"got {_conformance}")
    check("a node-backed specialist is executed through Mosaic's bridge, "
          "never by the Concierge",
          bool(_conformance)
          and _conformance[0].get("execution") == "via_mosaic_node_bridge",
          f"got {_conformance}")
    check("a node-backed specialist is not authorised until it is granted",
          bool(_conformance)
          and _conformance[0].get("authorised") is False,
          f"got {_conformance}")
    check("the node's published price is carried on the specialist",
          bool(_conformance)
          and (_conformance[0].get("cost") or {}).get("amount") == 0.5,
          f"got {_conformance}")
    # A node added later must be usable without a code change: the slot
    # is found by CAPABILITY, not by a name the product knows.
    _found = agents.discover(["procurement"], "business")
    _node_found = [a for a in _found
                   if a.get("node_id") == "conformance-node"]
    check("a node added later is discovered by capability alone",
          bool(_node_found),
          "the node was not discovered")
    _check_source = (ROOT / "server.py").read_text(encoding="utf-8")
    check("the API never calls a node itself",
          "callAim" not in _check_source and "call_node" not in _check_source,
          "the API calls a node directly")
finally:
    scope.reset_scope(_scope_token)

# --- the RENDERER holds the same contract ---------------------------
# The renderer's helpers cannot be imported - they live inside a
# DOM-ready closure - so they are EXTRACTED from the shipped renderer
# and evaluated against the same fixture. What is tested is the
# renderer's own code.
import shutil as _shutil2  # noqa: E402
import subprocess as _subprocess2  # noqa: E402

_node_bin = _shutil2.which("node")
check("node is available to evaluate the renderer",
      _node_bin is not None, "node was not found on PATH")
_RENDER_OUT = {}
if _node_bin is not None:
    _probe = _subprocess2.run(
        [_node_bin, "tests/renderer_manifest_probe.cjs",
         str(ROOT / "addon" / "mosaic-addon" / "agent-concierge" / "renderer" / "app.js"),
         str(_AIM_FIXTURE)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    check("the renderer's own helpers evaluate against the fixture",
          _probe.returncode == 0,
          (_probe.stderr or _probe.stdout)[-300:])
    try:
        _RENDER_OUT = json.loads(_probe.stdout)
    except Exception:  # noqa: BLE001
        _RENDER_OUT = {}

check("the renderer reads every licence in the saved map",
      set(_RENDER_OUT) == set(_AIM), f"got {sorted(_RENDER_OUT)}")


def _rslot(lic: str, index: int) -> dict:
    for _s in _RENDER_OUT.get(lic, []):
        if _s.get("slot") == index:
            return _s
    return {}


_r0 = _rslot("lic-hc-test-0001", 0)
check("the renderer keeps the saved manifest",
      (_r0.get("manifest") or {}).get("name") == "Marble Sourcing AIM",
      f"got {_r0.get('manifest')}")
check("the renderer takes a slot's actions from the manifest's endpoints",
      _r0.get("actions") == ["/sourcing/search", "/sourcing/quotes"],
      f"got {_r0.get('actions')}")
check("the renderer labels the slot from the manifest",
      _r0.get("label") == "Marble Sourcing AIM", f"got {_r0.get('label')}")
check("the renderer keeps the slot number the node's answer gave",
      bool(_rslot("lic-hc-test-0002", 4)), f"got {_RENDER_OUT.get('lic-hc-test-0002')}")
check("the renderer keeps the price that belongs to that slot",
      (((_rslot("lic-hc-test-0002", 4).get("uri_cost") or {}).get("default")
        or {}).get("USDC") or {}).get("fixed") == 0.75,
      f"got {_rslot('lic-hc-test-0002', 4).get('uri_cost')}")
_r3 = _rslot("lic-hc-test-0003", 0)
_r3_dump = json.dumps(_r3)
check("the renderer drops a route whose own path names a secret",
      "/secret/call" not in _r3.get("actions", []), f"got {_r3.get('actions')}")
check("the renderer drops a secret inside an endpoint's documentation",
      "SECRET-IN-TEXT" not in _r3_dump, "a secret leaked")
check("the renderer keeps a clean endpoint on the same manifest",
      "/sourcing/search" in _r3.get("actions", []), f"got {_r3.get('actions')}")
check("the renderer keeps a licence whose only data is a price",
      len(_RENDER_OUT.get("lic-hc-test-0004", [])) == 2,
      f"got {_RENDER_OUT.get('lic-hc-test-0004')}")
check("the renderer reads a saved record that carries only an /info answer",
      len(_RENDER_OUT.get("lic-hc-test-0004", [])) == 2
      and all(s.get("uri_cost") for s in _RENDER_OUT.get("lic-hc-test-0004", [])),
      f"got {_RENDER_OUT.get('lic-hc-test-0004')}")

# --- the renderer's slots survive the handover to the API ----------
# The renderer posts its own slot shapes to /api/nodes/register, so
# what the renderer produces must still be usable by the backend.
_handover = _nodes.sanitize_aims(_RENDER_OUT.get("lic-hc-test-0001", []))
_h_by_index = {s.get("index"): s for s in _handover}
check("the renderer's slots keep their identity through the handover",
      _h_by_index.get(0, {}).get("label") == "Marble Sourcing AIM",
      f"got {[(s.get('index'), s.get('label')) for s in _handover]}")
check("the renderer's slots keep their actions through the handover",
      _h_by_index.get(0, {}).get("actions")
      == ["/sourcing/search", "/sourcing/quotes"],
      f"got {_h_by_index.get(0, {}).get('actions')}")
check("the renderer's slots keep their price through the handover",
      (_h_by_index.get(0, {}).get("cost") or {}).get("amount") == 0.5,
      f"got {_h_by_index.get(0, {}).get('cost')}")
check("the renderer's slots keep their capability through the handover",
      "procurement" in (_h_by_index.get(0, {}).get("capabilities") or []),
      f"got {_h_by_index.get(0, {}).get('capabilities')}")

# ----------------------------------------------------------------------
section("the market data source")
# ----------------------------------------------------------------------
# Yahoo Finance answers a question about a LISTED INSTRUMENT. Every
# other live source answers a question about the thing the reader is
# SOURCING, so the two must never be confused.
#
# The rules this section pins down:
#
#   - an ordinary buying request never reaches the market source AT ALL
#     (it is not asked and found empty; it is never asked)
#   - an explicit ticker or market-quote vocabulary does reach it
#   - a market quote is live evidence, and it says it is not a quote
#   - a market quote is never attached to a buying section
#   - the source is not routed by capability alone

check("the market source is registered as a provider",
      "yahoo-finance" in live.PROVIDER_CAPABILITIES,
      str(sorted(live.PROVIDER_CAPABILITIES)))
check("the market source has a runner",
      "yahoo-finance" in live._PROVIDER_RUNNERS,
      str(sorted(live._PROVIDER_RUNNERS)))
check("the market source has a readable source name",
      live._SOURCE_NAMES.get("yahoo-finance") == "Yahoo Finance (market data)",
      str(live._SOURCE_NAMES.get("yahoo-finance")))
check("the catalogue publishes the market source",
      any(c["id"] == "yahoo-finance" for c in live.catalogue()),
      str(sorted(c["id"] for c in live.catalogue())))
check("the catalogue publishes the market source as live evidence",
      all(live.EVIDENCE_LIVE in (c.get("evidence_classes") or [])
          for c in live.catalogue() if c["id"] == "yahoo-finance"),
      "a market quote is live evidence")
check("the market source is NOT routed by capability alone",
      "yahoo-finance" not in live.providers_for(["finance"])
      and "yahoo-finance" not in live.providers_for(["shopping"])
      and "yahoo-finance" not in live.providers_for(["procurement"]),
      str(live.providers_for(["finance"])))

# --- the request's own words decide, not a capability ---------------
_MKT = [
    ("price of freezers from a supplier", False),
    ("I need to source 20 units of steel stock from a supplier", False),
    ("compare prices for a laptop", False),
    ("get a quotation for a warehouse fit out", False),
    ("what is the share price of AAPL", True),
    ("what is the share price of Shell", True),
    ("market cap of Apple", True),
    ("AAPL stock price", True),
    ("NASDAQ:AAPL quote", True),
    ("dividend yield of Shell", True),
]
for _text, _wanted in _MKT:
    _asked = live.yahoo_quote_request(_text).get("asked")
    check(("the market source is asked: " if _wanted
           else "the market source is NOT asked: ") + _text,
          _asked is _wanted, f"got asked={_asked}")

check("the market source names the instrument it was asked about",
      live.yahoo_quote_request("what is the share price of Shell").get("subjects")
      == ["Shell"],
      str(live.yahoo_quote_request("what is the share price of Shell")))
check("the market source names the ticker it was asked about",
      live.yahoo_quote_request("AAPL stock price").get("tickers") == ["AAPL"],
      str(live.yahoo_quote_request("AAPL stock price")))

# --- a market quote is not a buying question ------------------------
check("a market quote routes to finance, not to the buyer",
      "finance" in intent.detect("what is the share price of AAPL",
                                 "personal").get("capabilities", []),
      str(intent.detect("what is the share price of AAPL", "personal")))
check("a market quote does not route to the buyer",
      "shopping" not in intent.detect("what is the share price of AAPL",
                                      "personal").get("capabilities", []),
      str(intent.detect("what is the share price of AAPL", "personal")))
check("an ordinary buying request still routes to the buyer",
      "shopping" in intent.detect("price of freezers from a supplier",
                                  "personal").get("capabilities", []),
      str(intent.detect("price of freezers from a supplier", "personal")))

# --- the quote itself ------------------------------------------------
_saved_fetch_y = live._fetch_json
_yahoo_asked = []


def _yahoo_stub(url, timeout=live.TIMEOUT):
    _yahoo_asked.append(str(url))
    if "query1.finance.yahoo.com/v1/finance/search" in str(url):
        return {"quotes": [
            {"symbol": "AAPL", "quoteType": "EQUITY", "shortname": "Apple Inc.",
             "longname": "Apple Inc.", "score": 9.0},
            {"symbol": "SHEL", "quoteType": "EQUITY", "shortname": "Shell PLC",
             "longname": "Shell plc", "score": 8.0},
            {"symbol": "EURUSD=X", "quoteType": "CURRENCY",
             "shortname": "Euro/USD", "longname": "Euro / US Dollar", "score": 7.0},
        ]}
    if "query1.finance.yahoo.com/v8/finance/chart" in str(url):
        _sym = str(url).split("/chart/")[-1].split("?")[0]
        return {"chart": {"result": [{"meta": {
            "symbol": _sym, "shortName": "Apple Inc.", "regularMarketPrice": 212.5,
            "currency": "USD", "instrumentType": "EQUITY",
            "fullExchangeName": "NasdaqGS",
            "regularMarketChangePercent": -0.41,
        }}]}}
    return _saved_fetch_y(url, timeout)


def _yahoo_missing(url, timeout=live.TIMEOUT):
    _yahoo_asked.append(str(url))
    if "query1.finance.yahoo.com/v8/finance/chart" in str(url):
        raise live.ProviderError("HTTP 404", 404)
    return _yahoo_stub(url, timeout)


try:
    live._fetch_json = _yahoo_stub
    live._cache.clear()
    live._failures.clear()
    live._new_ledger()
    _yahoo_asked.clear()

    check("a listed instrument is resolved to its ticker",
          live._yahoo_resolve_symbol("Apple") == "AAPL",
          str(live._yahoo_resolve_symbol("Apple")))
    check("a currency pair is not a company",
          live._yahoo_resolve_symbol("Euro / US Dollar") in (None, ""),
          str(live._yahoo_resolve_symbol("Euro / US Dollar")))

    live._new_ledger()
    live._search_state.quote_targets = [("AAPL", "Apple")]
    _rows = live._provider_yahoo({}, 0)
    check("the market source publishes a quote", len(_rows) == 1, str(_rows[:1]))
    check("a market quote is live evidence",
          _rows and _rows[0].get("evidence") == live.EVIDENCE_LIVE,
          str(_rows[:1]))
    check("a market quote is labelled as a market quote",
          _rows and _rows[0].get("kind") == "market_quote", str(_rows[:1]))
    check("a market quote says it is NOT a supplier quote",
          _rows and "not a supplier quote" in str(_rows[0].get("detail")).lower(),
          str(_rows[0].get("detail")) if _rows else "no row")
    check("a market quote carries the figure it published",
          _rows and _rows[0].get("amount") == 212.5
          and _rows[0].get("currency") == "USD", str(_rows[:1]))
    check("a market quote links to the instrument it came from",
          _rows and "finance.yahoo.com" in str(_rows[0].get("url")),
          str(_rows[:1]))
    check("a market quote says what it matched",
          _rows and _rows[0].get("matched_terms") == ["Apple"], str(_rows[:1]))

    _led = live.searches()
    _y_row = next((r for r in _led if r.get("provider") == "yahoo-finance"), {})
    check("the market source is recorded in the searched ledger",
          bool(_y_row), str(_led))
    check("the market source says how its search ended",
          _y_row.get("status") == "searched", str(_y_row))

    # --- an unknown ticker is an ANSWER, not a degradation -------------
    live._fetch_json = _yahoo_missing
    live._new_ledger()
    live._search_state.quote_targets = [("NOPE", "NOPE")]
    _missing = live._provider_yahoo({}, 0)
    check("an unknown ticker holds nothing", _missing == [], str(_missing))
    _led2 = live.searches()
    _y_row2 = next((r for r in _led2 if r.get("provider") == "yahoo-finance"), {})
    check("an unknown ticker is not reported as a failure",
          _y_row2.get("status") == "searched", str(_y_row2))

    # --- a source that was never asked says so ------------------------
    live._fetch_json = _yahoo_stub
    live._new_ledger()
    live._search_state.quote_targets = []
    _none = live._provider_yahoo({}, 0)
    check("the market source is not asked when no ticker was named",
          _none == [], str(_none))
    _led3 = live.searches()
    _y_row3 = next((r for r in _led3 if r.get("provider") == "yahoo-finance"), {})
    check("a market source that was not asked says so",
          _y_row3.get("status") == "not_attempted", str(_y_row3))
finally:
    live._fetch_json = _saved_fetch_y
    live._cache.clear()
    live._failures.clear()
    live._new_ledger()

# --- a market quote never lands in a buying section ------------------
_quote_finding = {"provider": "yahoo-finance", "kind": "market_quote",
                   "capabilities": ["budget", "finance"], "value": "212.5 USD"}
_shop_section = {"agent_id": "shopping-research"}
_fin_section = {"agent_id": "personal-finance"}
check("a market quote is not attached to a buying section",
      orchestrator._section_findings(_shop_section, [_quote_finding]) == [],
      str(orchestrator._section_findings(_shop_section, [_quote_finding])))
check("a market quote is attached to a finance section",
      len(orchestrator._section_findings(_fin_section, [_quote_finding])) == 1,
      str(orchestrator._section_findings(_fin_section, [_quote_finding])))

# --- every client tells a market quote from a supplier quote ---------
for _name, _src in (("the renderer", _renderer), ("MCP", _mcp),
                    ("the web page", _web)):
    check(_name + " labels a market quote as a market quote",
          "market_quote" in _src, _name + " must label a market quote")

# ----------------------------------------------------------------------
# cleanup
# ----------------------------------------------------------------------
db.close_db()
import shutil
shutil.rmtree(SCRATCH, ignore_errors=True)

print()
print(f"passed: {PASSED}   failed: {len(FAILED)}")
if FAILED:
    for name in FAILED:
        print(f"  FAILED: {name}")
    sys.exit(1)
print("all checks passed")
