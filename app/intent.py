"""Intent understanding for the Concierge.

The Concierge's first job is to work out what the user actually wants, in
which workspace, and which specialist agents that implies. This module does
that deterministically.

Why deterministic: the mapping from "plan a holiday to Cameroon" to
{travel-research, visa-information, accommodation, transport, budget} is a
product decision, not a creative one. If it lived in a model prompt, the same
request would select different agents on different days, and a permission
system that gates on "which agent is doing this" would be unenforceable.

The pattern list is ordered most-specific first. A generic keyword rule placed
before a specific one swallows the specific request, and the symptom is a
well-formed answer to the wrong question.
"""
from __future__ import annotations

import re

# Each intent names the workspace it belongs to, the capabilities it needs and
# a plain-language label. `capabilities` are the tags the agent registry is
# searched on, so discovery is a data lookup and not another inference.
INTENTS = (
    {
        "id": "holiday_plan",
        "mode": "personal",
        "capabilities": ["travel", "visa", "accommodation", "transport", "budget"],
        "label": "plan a trip",
        "patterns": (
            r"\bholiday\b", r"\bvacation\b", r"\btrip\b", r"\btravel plan\b",
            r"\bvisit\b", r"\bflight(s)?\b", r"\bbook(ing)? a flight\b",
            r"\bwhere should i go\b", r"\bholiday to\b",
            # A trip described by its LENGTH rather than its name:
            # "spend two weeks in Cameroon" is a holiday plan, even though
            # the word "spend" also reads as a finance request. The pattern
            # is scoped to TRAVEL context - a length next to a place, a stay
            # or a spend - so "deliver this in two weeks" is not read as a
            # holiday. The longer pattern wins the tie against the bare
            # "\bspend\b" in the finance intent.
            r"\b(?:spend|stay|going|go|travell?ing)\b[^.?!]{0,40}\b(?:one|two|three|four|five|six|seven|eight|\d+)\s+(?:weeks?|months?|days?|nights?)\b",
            r"\b(?:one|two|three|four|five|six|seven|eight|\d+)\s+(?:weeks?|months?|nights?)\b[^.?!]{0,40}\bin\b",
            r"\borgani[sz]e everything\b",
        ),
    },
    {
        "id": "visa_entry",
        "mode": "personal",
        "capabilities": ["visa"],
        "label": "entry requirements",
        "patterns": (
            r"\bvisa\b", r"\bentry require", r"\bpassport\b",
            r"\bdo i need a visa\b", r"\bwork permit\b",
        ),
    },
    {
        "id": "shopping_research",
        "mode": "personal",
        "capabilities": ["shopping"],
        "label": "shopping research",
        "patterns": (
            r"\bbuy\b", r"\bshop(ping)?\b", r"\bcompare price", r"\bbest deal\b",
            r"\bproduct\b", r"\bprice\b", r"\bdiscount\b",
        ),
    },
    {
        "id": "education_research",
        "mode": "personal",
        "capabilities": ["education"],
        "label": "education and courses",
        "patterns": (
            r"\bcourse\b", r"\bstudy\b", r"\blearn\b", r"\bscholarship\b",
            r"\bexam\b", r"\btraining\b", r"\buniversity\b",
        ),
    },
    {
        "id": "personal_admin",
        "mode": "personal",
        "capabilities": ["admin", "documents"],
        "label": "personal administration",
        "patterns": (
            # The renewal pattern is deliberately longer than the bare
            # "\bpassport\b" in the visa intent: "renew my passport" is an
            # administration task, not a visa question, and the longest
            # matching pattern wins the tie.
            r"\brenew\b.*\bpassport\b",
            r"\brenew\b", r"\bappointment\b", r"\bforms?\b",
            r"\butilit(y|ies)\b", r"\bpaperwork\b", r"\bdocuments?\b",
            r"\bhomework\b", r"\bbills?\b",
        ),
    },
    {
        "id": "personal_finance",
        "mode": "personal",
        "capabilities": ["finance"],
        "label": "personal finance",
        "patterns": (
            r"\bbudget\b", r"\bsavings?\b", r"\bafford\b", r"\bspend\b",
            r"\bexpenses?\b", r"\bpersonal finance\b",
            # A MARKET quote is a finance question, not a buying one. A
            # request for the price of a LISTED INSTRUMENT belongs with
            # the finance specialist, so a share price can never be
            # handed to the buyer as if it were a supplier quote.
            #
            # These patterns are deliberately longer than the bare
            # "\bprice\b" of the shopping intent, and the longest
            # pattern wins the tie, so "compare prices for a laptop"
            # still goes shopping and "the share price of Shell" goes
            # to finance.
            r"\bshare price\b", r"\bstock price\b", r"\bmarket cap\b",
            r"\bmarket capitali[sz]ation\b", r"\bstock quote\b",
            r"\bmarket quote\b", r"\bdividend yield\b",
            r"\bprice[ -]to[ -]earnings\b", r"\bp/e ratio\b",
            r"\bticker\b", r"\bshareholder value\b",
            # An exchange and a ticker is an unambiguous market question,
            # and it is longer than the bare "\bquote\b" of the buying
            # intent, so the longest pattern sends it to finance.
            r"\b(?:nasdaq|nyse|lse|asx|tsx|otc)\s*[:=]",
        ),
    },
    {
        "id": "business_operations",
        "mode": "business",
        "capabilities": ["operations"],
        "label": "business operations",
        "patterns": (
            r"\boperations?\b", r"\bworkflow\b", r"\bprocess\b",
            r"\bdaily run\b", r"\bscheduling\b", r"\bstaff\b",
            r"\binventory\b", r"\bstock\b", r"\bsupply\b",
        ),
    },
    {
        "id": "business_marketing",
        "mode": "business",
        "capabilities": ["marketing"],
        "label": "marketing and sales",
        "patterns": (
            r"\bmarketing\b", r"\bcampaign\b", r"\bsocial media\b",
            r"\badvertis", r"\bpromot", r"\bbrand\b", r"\bcontent plan\b",
            r"\bleads?\b", r"\bprospect", r"\bsales pipeline\b",
        ),
    },
    {
        "id": "business_procurement",
        "mode": "business",
        "capabilities": ["procurement"],
        "label": "procurement and suppliers",
        "patterns": (
            r"\bprocure", r"\bsupplier", r"\bvendor\b", r"\bquotation\b",
            r"\bquote\b", r"\bcontract\b", r"\btender\b",
            r"\bbuy (equipment|supplies|furniture)\b", r"\bsourcing\b",
            # "to source X" is procurement in the same way "to buy X" is.
            # Without this a business request that said "my company needs
            # to source marble from Italy" matched NO pattern at all, fell
            # through to the low-confidence general fallback, and fanned
            # out to five unrelated specialists instead of the one that
            # could answer it.
            r"\bto source\b",
            r"\bsource (?:a|an|some|new|the best|good|quality|cheaper)\b",
        ),
    },
    {
        "id": "business_finance",
        "mode": "business",
        "capabilities": ["finance"],
        "label": "business finance",
        "patterns": (
            r"\bcash ?flow\b", r"\bprofit\b", r"\brevenue\b", r"\bexpenses?\b",
            r"\bbookkeep", r"\baccounts?\b", r"\bpayroll\b", r"\bbudget\b",
            r"\bfinancial report\b", r"\binvoice\b", r"\btax\b",
            # The same market-quote vocabulary as the personal finance
            # intent: an investor's question about a listed instrument is
            # finance wherever it is asked.
            r"\bshare price\b", r"\bstock price\b", r"\bmarket cap\b",
            r"\bmarket capitali[sz]ation\b", r"\bstock quote\b",
            r"\bmarket quote\b", r"\bdividend yield\b",
            r"\bprice[ -]to[ -]earnings\b", r"\bp/e ratio\b",
            r"\bticker\b", r"\bshareholder value\b",
            # An exchange and a ticker is an unambiguous market question,
            # and it is longer than the bare "\bquote\b" of the buying
            # intent, so the longest pattern sends it to finance.
            r"\b(?:nasdaq|nyse|lse|asx|tsx|otc)\s*[:=]",
            # Money that comes in is finance, not procurement: "how do we
            # raise capital" must not be routed to the buyer.
            r"\bfunding\b", r"\braise (?:capital|funds|money)\b",
            r"\bcapital\b",
        ),
    },
    {
        "id": "business_admin",
        "mode": "business",
        "capabilities": ["admin", "documents"],
        "label": "business administration",
        "patterns": (
            r"\bcompany admin", r"\bpolicy\b", r"\bhandbook\b",
            r"\bcompliance\b", r"\bminute[sz]?\b", r"\bmeeting notes\b",
            r"\bboard\b", r"\bcorporate\b", r"\bregistr",
        ),
    },
)

# The two workspaces do not use the same words for the same buying work,
# and each workspace only carries the specialists that work in it. A
# company asking for "the best price" is doing PROCUREMENT; a person
# asking for it is doing SHOPPING. These maps route a request to the
# capability the CHOSEN workspace actually has a specialist for.
#
# Without them a business request kept the personal capability
# ("shopping"), no business specialist carried it, discovery found
# nothing, the API answered 404 - and the clients then reported that
# application refusal as a connectivity failure ("API unreachable").
WORKSPACE_INTENT_MAP = {
    "business": {"shopping_research": "business_procurement"},
    "personal": {"business_procurement": "shopping_research"},
}
WORKSPACE_CAPABILITY_MAP = {
    "business": {"shopping": "procurement"},
    "personal": {"procurement": "shopping"},
}

# The capability tags this product speaks. Discovery matches a request's
# capability tags against a specialist's, so this is the vocabulary every
# specialist has to be expressed in - including a node-backed one.
CAPABILITY_TAGS = frozenset(
    {cap for spec in INTENTS for cap in spec["capabilities"]}
    | set(WORKSPACE_CAPABILITY_MAP["business"].values())
    | set(WORKSPACE_CAPABILITY_MAP["personal"].values())
)

# A NODE publishes its own words: an AIM manifest's `name` and
# `short_name`, and its endpoint URIs. Those words are not this product's
# vocabulary, so each one is expanded through this table into the
# capability tags the product speaks.
#
# This table is a table of WORDS, not of nodes: no node is named here, so
# a node added to Mosaic later needs no change to the Concierge. A
# hard-coded node name would mean the preparation was never done - the
# integration would only work for the node that was known in advance.
CAPABILITY_SYNONYMS = {
    "travel": ("travel", "trip", "tour", "flight", "airfare", "holiday",
               "vacation", "itinerary", "airport"),
    "visa": ("visa", "passport", "immigration", "consular", "entry",
             "border"),
    "accommodation": ("accommodation", "hotel", "lodging", "hostel",
                      "resort", "booking", "stay"),
    "transport": ("transport", "car", "taxi", "shuttle", "transfer",
                  "delivery", "shipping", "freight", "courier"),
    "budget": ("budget", "cost", "spend", "spending", "estimate",
               "pricing", "price", "quote", "expense", "affordable"),
    "shopping": ("shopping", "shop", "shopper", "store", "retail",
                 "ecommerce", "merchandise", "basket"),
    "education": ("education", "course", "curriculum", "training",
                  "school", "university", "scholarship", "tutorial"),
    "admin": ("admin", "administration", "onboarding", "compliance",
              "payroll", "hiring", "hr"),
    "documents": ("document", "documents", "contract", "filing", "report",
                  "certificate", "licence", "permit", "notary"),
    "finance": ("finance", "financial", "invoice", "payment", "loan",
                "funding", "capital", "tax", "accounting", "payable"),
    "operations": ("operations", "logistics", "warehouse", "inventory",
                   "fulfilment", "fulfillment", "manufacturing", "workflow"),
    "marketing": ("marketing", "campaign", "advertising", "advertisement",
                  "seo", "brand", "content", "lead", "social", "launch"),
    "procurement": ("procurement", "procure", "sourcing", "supplier",
                    "suppliers", "vendor", "purchase", "buy", "tender",
                    "rfp", "quotation", "supply", "materials", "commodity"),
}


def capabilities_from_text(text: str) -> list[str]:
    """The capability tags a piece of a NODE's own words maps onto.

    A node publishes free text - an AIM manifest's name and short_name,
    an endpoint URI - and discovery matches on capability tags, so the
    words have to be translated into the vocabulary above. The translation
    is a table of WORDS, so it holds for any node, including one added
    after this code was written.

    Matching is deliberately loose about plurals and compound words
    ("suppliers" contains "supplier", "transportation" contains
    "transport") but it never matches on a short fragment, because
    "art" inside "marketing" would tag a node as marketing when it said
    nothing of the sort.
    """
    if not text:
        return []
    out: list[str] = []
    for word in re.split(r"[^a-z0-9]+", str(text).lower()):
        if len(word) < 3:
            continue
        for tag, synonyms in CAPABILITY_SYNONYMS.items():
            for syn in synonyms:
                if len(syn) < 4:
                    continue
                if word == syn or syn in word or (
                        len(word) >= 4 and word in syn):
                    if tag not in out:
                        out.append(tag)
                    break
    return out

_INTENT_BY_ID = {spec["id"]: spec for spec in INTENTS}

# A request that mentions both workspaces is a business request: the business
# workspace is the one that can act on company resources.
_CALIBRATED = re.compile(
    r"\bfor (my|the) (business|company|team|firm)\b"
    r"|\bmy (business|company|firm|startup)\b"
    r"|\bwe (need|want|should)\b"
    r"|\bour (clients|customers|team|company)\b"
    r"|\bbusiness\b",
    re.I,
)

_PERSONAL_HINT = re.compile(
    r"\bfor me\b|\bmy (holiday|trip|family|house|car|personal)\b"
    r"|\bpersonal\b",
    re.I,
)

# A request can carry more than one piece of work:
#   "Prepare our marketing campaign AND get supplier quotes for furniture"
# is two jobs, and the Concierge is the thing that notices. Splitting the
# request into clauses and detecting each one separately is what finds them.
# Splitting is deliberately conservative - only conjunctions that join two
# PIECES OF WORK are treated as a boundary, so "a laptop and a phone" still
# reads as one shopping request (the second clause matches nothing, and a
# clause that matches nothing adds no capability).
_CLAUSE_SPLIT = re.compile(
    r"\band\b(?=\s+(?:get|prepare|plan|find|book|look|check|compare|arrange|"
    r"research|organi[sz]e|send|draft|set\s+up|build|create|make|collect))"
    r"|\bplus\b|\balso\b|;|,\s*(?=(?:and\s+)?(?:get|prepare|plan|find|book|"
    r"look|check|compare|arrange|research|organi[sz]e|send|draft)\b)",
    re.I,
)


def _clauses(text: str) -> list[str]:
    parts = [p.strip() for p in _CLAUSE_SPLIT.split(text or "") if p and p.strip()]
    return parts or [(text or "").strip()]


def _match_intent(chunk: str) -> dict | None:
    """Match one clause against the intent table. Longest pattern wins."""
    lowered = chunk.lower()
    best = None
    best_len = 0
    for spec in INTENTS:
        for pattern in spec["patterns"]:
            if re.search(pattern, lowered) and len(pattern) > best_len:
                best = spec
                best_len = len(pattern)
    return best


def detect(text: str, mode: str | None = None) -> dict:
    """Work out the intent of a request.

    Returns a dict with:
      intent      the matched intent id, or 'general'
      mode        the workspace the request belongs to
      capabilities the capability tags the specialists are searched for
      confidence  'high' for an explicit match, 'low' for the fallback
      matched     the pattern that matched, for the audit trail
      intents     every intent the request matched, in clause order
    """
    raw = (text or "").strip()
    lowered = raw.lower()

    matched: list[dict] = []
    for chunk in _clauses(raw):
        spec = _match_intent(chunk)
        if spec is not None:
            matched.append(spec)

    if matched:
        primary = matched[0]
        capabilities: list[str] = []
        for spec in matched:
            for cap in spec["capabilities"]:
                if cap not in capabilities:
                    capabilities.append(cap)

        # The workspace follows the work, not the sentence order: a request
        # that names a business piece of work belongs to the business
        # workspace even if the personal clause came first.
        modes = [spec["mode"] for spec in matched]
        if "business" in modes:
            chosen_mode = "business"
        else:
            chosen_mode = "personal"
        if _CALIBRATED.search(raw) and "business" not in modes:
            # A calibrated business phrase re-homes a request whose intent
            # matched a personal rule ("budget for the business").
            chosen_mode = "business"
        if _PERSONAL_HINT.search(raw):
            chosen_mode = "personal"
        if mode and mode in ("personal", "business"):
            chosen_mode = mode

        # Route the request to the vocabulary of the workspace it landed
        # in, so discovery looks for specialists that exist there.
        intent_map = WORKSPACE_INTENT_MAP.get(chosen_mode, {})
        capability_map = WORKSPACE_CAPABILITY_MAP.get(chosen_mode, {})
        mapped: list[str] = []
        for cap in capabilities:
            translated = capability_map.get(cap, cap)
            if translated not in mapped:
                mapped.append(translated)
        capabilities = mapped
        primary_id = intent_map.get(primary["id"], primary["id"])
        primary_label = _INTENT_BY_ID.get(primary_id, primary)["label"]

        return {
            "intent": primary_id,
            "mode": chosen_mode,
            "capabilities": capabilities,
            "label": primary_label,
            "confidence": "high",
            "matched": primary_id,
            "intents": [intent_map.get(spec["id"], spec["id"]) for spec in matched],
        }

    # No pattern matched. Fall back to the workspace the caller was in, and
    # give the orchestrator a broad capability set so it can still discover
    # agents. The confidence is marked low so the Concierge says so.
    #
    # The fallback applies the SAME workspace calibration as a matched
    # request. Without it, a request that matched no rule at all - "my
    # company needs to source marble from Italy" - was silently treated as
    # personal work and answered with personal specialists.
    if mode in ("personal", "business"):
        fallback_mode = mode
    elif _CALIBRATED.search(raw) and not _PERSONAL_HINT.search(raw):
        fallback_mode = "business"
    else:
        fallback_mode = "personal"
    fallback_caps = (
        ["travel", "shopping", "finance", "admin", "education"]
        if fallback_mode == "personal"
        else ["operations", "marketing", "procurement", "finance", "admin"]
    )
    return {
        "intent": "general",
        "mode": fallback_mode,
        "capabilities": fallback_caps,
        "label": "general request",
        "confidence": "low",
        "matched": None,
    }
