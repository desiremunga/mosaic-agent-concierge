"""Configuration for Mosaic Agent Concierge.

One intelligence layer, two workspaces:

  personal  - everyday life: travel, shopping, education, research, personal admin
  business  - operations, marketing, procurement, finance, sales, business admin

Everything runs locally on this machine. The API binds loopback only.
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("AC_DATA", str(BASE_DIR / "data")))
DB_PATH = Path(os.environ.get("AC_DB", str(DATA_DIR / "concierge.sqlite3")))

HOST = os.environ.get("AC_HOST", "127.0.0.1")
PORT = int(os.environ.get("AC_PORT", "8810"))

# The WEB surface. Loopback only, exactly like the local one - what makes
# it reachable from a browser is a tunnel in front of it, never a wider
# bind address. It is the surface that individuals and businesses sign
# into, so it is session-authenticated and every request is scoped to the
# signed-in account.
WEB_HOST = os.environ.get("AC_WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.environ.get("AC_WEB_PORT", "8811"))

# The browser origin of the Mosaic add-on tab. Every other browser origin is
# refused with 403 by the API's origin guard.
ADDON_ORIGIN = os.environ.get("AC_ADDON_ORIGIN", "mosaic-addon://agent-concierge")

PRODUCT_NAME = "Mosaic Agent Concierge"

# -----------------------------------------------------------------------
# Public registration is invitation-only.
#
# The web surface is reachable from the internet through a tunnel, so a
# sign-up form that anyone may submit is not a gate. A registration must
# carry an invitation code.
#
# The codes themselves live in the database (app/invites.py), because a
# code that cannot be revoked or counted is not a gate. What lives HERE is
# the switch and the optional shared bootstrap code.
#
# INVITE_CODE is read from the environment or the operator's own config
# file, both of which sit outside the served front-end. It is NEVER
# published through the API, and never returned by /api/meta.
# -----------------------------------------------------------------------
def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() not in (
        "0", "false", "no", "off",
    )


INVITE_REQUIRED = _flag("AC_INVITE_REQUIRED", "1")
INVITE_CODE = os.environ.get("AC_INVITE_CODE", "").strip()
PRODUCT_VERSION = "1.0.0"

# The two workspaces served by the one platform.
MODES = ("personal", "business")
MODE_LABELS = {
    "personal": "Personal Concierge",
    "business": "Business Concierge",
}

# --------------------------------------------------------------------------
# Optional LLM refinement.
#
# The concierge's CORE behaviour - intent routing, agent discovery, task
# orchestration, permission gating, result synthesis - is DETERMINISTIC and
# runs without any model. That is deliberate: the product's promise is that it
# never spends money without approval, and a promise that depends on a model
# having a good day is not a promise.
#
# When AC_LLM is set to "ollama", the deterministic result is polished with a
# local model. If the model is slow, absent or returns rubbish, the
# deterministic result stands and the response is labelled as such.
# --------------------------------------------------------------------------
# The local model is ON by default. The research note is written by a
# model running on THIS machine - nothing about the account, the
# workspace or the request leaves it - and the deterministic result still
# stands on its own if the model is missing, slow or unhelpful. Set
# AC_LLM=off to switch it off entirely.
LLM_MODE = os.environ.get("AC_LLM", "ollama").strip().lower()   # off | ollama
OLLAMA_URL = os.environ.get("AC_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("AC_OLLAMA_MODEL", "qwen2.5:3b")
# The FIRST generation on this machine has to load the model into memory,
# and that load alone can take a minute. A tight timeout would fail every
# cold request and look like a broken feature, so the budget is generous.
# The generation itself is around eight seconds once the model is warm.
LLM_TIMEOUT_S = int(os.environ.get("AC_LLM_TIMEOUT", "180"))
# How long a research note may be. An account without the paid entitlement
# gets a short note; one with it gets a longer one. The token budget is
# applied at generation time, so the difference is real rather than a
# label. During the launch every account has the full entitlement, so
# everyone gets the longer note.
LLM_RESEARCH_TOKENS = int(os.environ.get("AC_LLM_RESEARCH_TOKENS", "320"))
LLM_RESEARCH_TOKENS_FREE = int(os.environ.get("AC_LLM_RESEARCH_TOKENS_FREE", "140"))

# --------------------------------------------------------------------------
# Permission levels. The user picks one; the product enforces it.
#
#  1  research and recommend only
#  2  may prepare actions for approval
#  3  may execute low-risk approved actions within limits
#  4  may manage recurring tasks within defined budgets
#  5  high-risk actions always require explicit approval (never relaxes)
#
# Level 5 is not a larger grant than 4: it is the clause that stays in force
# at every level. Every action class in ACTION_LEVELS at level 5 or above is
# ALWAYS gated, whatever the workspace's level.
# --------------------------------------------------------------------------
PERMISSION_LEVELS = {
    1: "Research and recommend",
    2: "Prepare actions for approval",
    3: "Execute low-risk approved actions within limits",
    4: "Manage recurring tasks within defined budgets",
    5: "High-risk actions always require explicit approval",
}

# action class -> minimum permission level required to EXECUTE it without an
# explicit per-item approval. Level 5 classes are gated at every level.
ACTION_LEVELS = {
    "research": 1,
    "compare": 1,
    "draft_order": 2,
    "draft_booking": 2,
    "draft_email": 2,
    "recurring_task": 4,
    "submit_application": 5,
    "place_order": 5,
    "make_payment": 5,
    "send_email": 5,
    "sign_agreement": 5,
    "book_paid": 5,
    "transfer_funds": 5,
}

# Action classes that are gated at EVERY permission level, without exception.
ALWAYS_GATED = tuple(
    cls for cls, lvl in ACTION_LEVELS.items() if lvl >= 5
)

# Action classes that only the OWNER can carry out. The Concierge prepares
# them and presents them; it never performs them, at any permission level.
# A permission level governs what may be done WITHOUT asking - it cannot
# make the concierge the party that spends the user's money.
OWNER_ACTION_CLASSES = ("draft_order", "draft_booking", "draft_email")

# Action classes the Concierge may carry out itself, without an approval
# request, once the workspace's permission level reaches the required level.
# None of these touches money or contacts a third party.
AUTO_EXECUTABLE_CLASSES = ("recurring_task",)

# The level at which the Concierge may PREPARE an action at all. Below it
# the Concierge researches and recommends, and proposes nothing that would
# commit the user to anything. This is the difference between level 1
# ("research and recommend") and level 2 ("prepare actions for approval").
PREPARE_LEVEL = 2

# --------------------------------------------------------------------------
# The product's hard boundary.
#
# The concierge can research, compare, negotiate, plan, draft and REQUEST
# approval. It cannot place an order, send an email, make a payment, sign
# anything or book a paid item. That is not a runtime flag - there is no
# route and no tool that performs those actions, so there is no caller to
# bypass the guard and no misconfiguration to leak them.
# --------------------------------------------------------------------------
NO_EXECUTION_NOTICE = (
    "The Concierge prepares and negotiates; it never executes. Booking, "
    "ordering, paying, sending or signing is left to the owner, and every "
    "such action arrives as a request for approval first."
)

DEMO_NOTICE = (
    "Demonstration data. The agent findings, prices and quotes shown here are "
    "synthetic sample output from a local demonstration dataset, not live "
    "supplier, carrier or venue results, and not a quote from any provider."
)

# --------------------------------------------------------------------------
# Currency shown in estimates.
#
# The API is the single source of truth for money. The clients - the web
# front-end, the Mosaic renderer and the MCP server - read these values
# from the API and never compute a price of their own.
# --------------------------------------------------------------------------
CURRENCY = os.environ.get("AC_CURRENCY", "GBP")
CURRENCY_SYMBOL = os.environ.get("AC_CURRENCY_SYMBOL", "£")

# --------------------------------------------------------------------------
# Plans and billing.
#
# Routine usage of the CORE specialist panel is INCLUDED in the
# subscription plan: a core specialist's per-task fee is zero, because the
# subscription plan is what pays for it.
#
# Three different kinds of money exist in a result, and they are never
# conflated:
#
#   subscription   the recurring subscription plan. One charge per billing
#                  interval, covering the core panel's routine usage.
#   plan_estimate  a ONE-OFF estimate of what the plan itself will cost
#                  the user (the trip, the furniture, the campaign). This
#                  is an estimate, not a charge to the account.
#   premium_fee    a separately charged per-task or commission fee for a
#                  premium or separately commissioned specialist.
#
# A one-off estimate is never added to the subscription plan, and the
# subscription plan is never hidden inside a fee.
# --------------------------------------------------------------------------
BILLING_INTERVAL = os.environ.get("AC_BILLING_INTERVAL", "month")


def _amount(env_name: str, default: float) -> float:
    try:
        return float(os.environ.get(env_name, default))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# THE LAUNCH: subscription plans, free for everyone, for now.
#
# The product is sold as SUBSCRIPTION PLANS. There is no free/pro split any
# more: the catalogue IS the offer, and every account is on one of the
# plans.
#
# During launch NO PAYMENT IS TAKEN. The owner's decision was "free for all
# tier for now", so:
#
#   - every plan's CHARGED amount is zero,
#   - every account gets the full entitlement (the node-calling and
#     long-research capabilities that were once paid),
#   - the list prices stay on the plans so charging can be switched on
#     later by changing one flag.
#
# THE LIST PRICES ARE NOT PUBLISHED TO CLIENTS WHILE THE LAUNCH IS ON. A
# page that shows "GBP 19 per month" for a plan it is not charging is
# lying, and the whole point of removing the monthly payment is that no
# monthly payment is taken. The prices live in the configuration and in the
# Vault documentation, where the operator can see them.
# --------------------------------------------------------------------------
LAUNCH_FREE = os.environ.get("AC_LAUNCH_FREE", "1").strip().lower() not in (
    "0", "false", "no", "off")

LAUNCH_NOTICE = (
    "Every plan is free for everyone for now: no payment is taken and no "
    "monthly charge is billed. The subscription plans are in place and "
    "start charging when pricing is set."
)


def _charged_amount(list_price: float) -> float:
    """What an account is actually charged for a plan right now."""
    return 0.0 if LAUNCH_FREE else round(float(list_price), 2)


# The subscription plans. `list_price` is what the plan costs once
# charging is switched on; `amount` is what is charged TODAY.
PLANS = {
    "individual": {
        "id": "individual",
        "label": "Individual Concierge",
        "list_price": _amount("AC_PLAN_INDIVIDUAL_AMOUNT", 19.00),
        "amount": _charged_amount(_amount("AC_PLAN_INDIVIDUAL_AMOUNT", 19.00)),
        "currency": CURRENCY,
        "billing_interval": BILLING_INTERVAL,
        "workspace_modes": ("personal",),
        "account_kinds": ("individual",),
        "description": "The whole core specialist panel for personal work, "
                       "included, in one subscription plan.",
    },
    "business": {
        "id": "business",
        "label": "Business Concierge",
        "list_price": _amount("AC_PLAN_BUSINESS_AMOUNT", 59.00),
        "amount": _charged_amount(_amount("AC_PLAN_BUSINESS_AMOUNT", 59.00)),
        "currency": CURRENCY,
        "billing_interval": BILLING_INTERVAL,
        "workspace_modes": ("business",),
        "account_kinds": ("business",),
        "description": "The whole core specialist panel for company work, "
                       "included, in one subscription plan.",
    },
}

# Which plan applies in which workspace. The plan follows the WORKSPACE,
# not the account row, because the local install owns both workspaces and
# must be priced for whichever one it is working in.
PLAN_BY_MODE = {
    "personal": "individual",
    "business": "business",
}


def plan_for_mode(mode: str) -> dict:
    """The plan that covers routine usage in this workspace."""
    return PLANS[PLAN_BY_MODE.get(mode, "individual")]


def plan_for_kind(kind: str) -> dict:
    """The plan that applies to an account of this kind."""
    return PLANS["business" if kind == "business" else "individual"]


def plans_public() -> list[dict]:
    """The subscription plan catalogue, as the API publishes it.

    There is no free/pro split any more: the catalogue IS the offer, and
    every account is on one of these plans. Each entry carries the amount
    that is charged TODAY and says so, so a client renders what the API
    says and never guesses. The list price is deliberately NOT published
    while the launch is on - a page must not show a monthly figure for a
    plan that is not being charged.
    """
    return [
        {
            "id": p["id"],
            "label": p["label"],
            "amount": round(float(p["amount"]), 2),
            "currency": p["currency"],
            "billing_interval": p["billing_interval"],
            "description": p["description"],
            "workspace_modes": list(p["workspace_modes"]),
            "charged": not LAUNCH_FREE,
            "charge_status": ("active" if not LAUNCH_FREE
                              else "not_charged_during_launch"),
            "invitation_required": bool(INVITE_REQUIRED),
        }
        for p in PLANS.values()
    ]


def plan_amount_for(mode: str) -> float:
    """The amount CHARGED today for the plan that covers a workspace.

    During the launch nothing is charged, so this is zero even though the
    catalogue still holds the list price the plan will carry when charging
    switches on. The API publishes THIS number, never the list price.
    """
    if LAUNCH_FREE:
        return 0.0
    return round(float(plan_for_mode(mode)["amount"]), 2)


def launch_public() -> dict:
    """What the API publishes about the current charging state.

    The client shows this as a banner, so the page never has to guess
    whether the amount on a card is being charged.
    """
    return {
        "free_for_all": LAUNCH_FREE,
        "notice": LAUNCH_NOTICE,
        "monthly_payment": (not LAUNCH_FREE),
    }



# --------------------------------------------------------------------------
# Entitlement.
#
# There is no free/pro split in the OFFER any more: the product is sold as
# subscription plans, and every account is on one of them.
#
# What remains is an INTERNAL entitlement level, which decides which
# capabilities an account may use. The paid capabilities are paid NODE
# calls and the longer research note. During the launch NOTHING is
# charged, so nothing is withheld: every account gets the full
# entitlement, and the level on the account row is kept for when charging
# switches on.
#
# The entitlement is an ACCOUNT property, enforced server-side. It is never
# a client-side flag, and a client that asks for a paid capability on an
# account that does not have it is refused by the API.
# --------------------------------------------------------------------------
TIER_FREE = "free"
TIER_PRO = "pro"
TIERS = (TIER_FREE, TIER_PRO)

DEFAULT_TIER = os.environ.get("AC_DEFAULT_TIER", TIER_FREE).strip().lower()
if DEFAULT_TIER not in TIERS:
    DEFAULT_TIER = TIER_FREE

# The background learning loop. It is a TIMED loop over stored feedback,
# not continuous inference and not unrestricted self-modification.
LEARNING_INTERVAL_S = max(30, int(os.environ.get("AC_LEARNING_INTERVAL_S", "900")))

# How long a node probe may take before the node is reported unreachable.
NODE_PROBE_TIMEOUT_S = max(1.0, float(os.environ.get("AC_NODE_PROBE_TIMEOUT_S", "3.0")))

# The plans are the whole offer. There is no separate free tier: every
# account is on a plan, and during the launch every plan is charged
# nothing. A one-off plan estimate and a premium specialist fee are always
# quoted on their own line and are never folded into the subscription.

# The price model vocabulary carried by every agent in the registry.
PRICE_MODEL_SUBSCRIPTION = "subscription"
PRICE_MODEL_PREMIUM = "premium_per_task"
PRICE_MODEL_COMMISSION = "commission"
PRICE_MODEL_FREE = "free"
PRICE_MODELS = (
    PRICE_MODEL_SUBSCRIPTION,
    PRICE_MODEL_PREMIUM,
    PRICE_MODEL_COMMISSION,
    PRICE_MODEL_FREE,
)

# The quote type vocabulary: which kind of money a quote row represents.
QUOTE_TYPE_SUBSCRIPTION = "subscription"
QUOTE_TYPE_PLAN_ESTIMATE = "plan_estimate"
QUOTE_TYPE_PREMIUM_FEE = "premium_fee"
QUOTE_TYPES = (
    QUOTE_TYPE_SUBSCRIPTION,
    QUOTE_TYPE_PLAN_ESTIMATE,
    QUOTE_TYPE_PREMIUM_FEE,
)

# The billing interval vocabulary.
BILLING_INTERVALS = ("month", "year")
