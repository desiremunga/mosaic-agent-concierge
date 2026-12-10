"""Live data providers for the Concierge.

The specialists' own dataset is a DEMONSTRATION dataset: its prices, lead
times and availabilities are sample figures, and every surface says so.
This module asks real, public, key-free sources for facts that are true
RIGHT NOW, and it records exactly where every figure came from.

Three provenance levels for a WHOLE answer, and they are never mixed:

    live                            every fact in the finding set is live.
    live_with_demonstration_prices  live facts, PLUS the demonstration
                                    dataset's price and lead-time estimates.
                                    The prices stay labelled as
                                    demonstration values.
    synthetic_demonstration         nothing live was available; the answer
                                    is the local demonstration dataset only.

And three provenance classes for a SINGLE item, because a live fact and a
contextual listing are not the same kind of thing:

    live                  a live fact directly about the request: a published
                          procurement notice with a real value, a current FX
                          rate, a current weather reading.
    live_context          retrieved live, but CONTEXT only: an entity summary,
                          a directory listing of a place of interest. It is
                          NOT a quote, a price, a stock level or an
                          availability claim.
    synthetic_demonstration  the local sample dataset.

The providers are deliberately key-free and public, so the product can be
honest about live data without asking the operator for credentials:

    Wikipedia (REST summary + opensearch)   real entities, summaries, URLs
    Wikidata (search + entity data)          company facts: official site,
                                             headquarters, inception
    Open-Meteo (geocoding + forecast)        real place resolution and real
                                             current weather
    Frankfurter (ECB reference rates)        live currency reference rates
    UK Contracts Finder (OCDS)               real published procurement
                                             notices with real values
    Find a Tender (OCDS)                     real published procurement
                                             notices, filtered client-side
    Nominatim (OpenStreetMap)                directory listings of venues,
                                             suppliers and offices
    GLEIF (Global LEI Index)                 real company registry records:
                                             legal names, registered
                                             addresses, registration
                                             status - CONTEXT, never a
                                             price
    Yahoo Finance (market data)              live quotes for LISTED
                                             INSTRUMENTS - asked for
                                             only when the request asks
                                             for a market quote, and
                                             never a supplier price

Nothing here ever places an order, signs anything or spends money. These
are READ-ONLY lookups of public information.
"""

from __future__ import annotations

import json
import os
import re
import socket
import concurrent.futures
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

ENABLED = os.environ.get("AC_LIVE_PROVIDERS", "1").strip().lower() not in (
    "0", "false", "no", "off")

# The budget for ONE task's live lookups. A specialist's answer must not
# wait on the network for longer than this; past it, the demonstration
# dataset is used and labelled.
BUDGET_SECONDS = float(os.environ.get("AC_LIVE_BUDGET_S", "8"))

# The procurement providers have to walk a published feed, so they need
# more room than a single-answer source. A budget that cannot cover the
# source's own legitimate work turns a healthy source into a reported
# failure, so the budget is set from what the slowest provider actually
# needs rather than from a round number.
PROVIDER_BUDGET_SECONDS = float(
    os.environ.get("AC_LIVE_PROVIDER_BUDGET_S", "12"))

# Per-request timeout for a single provider call.
TIMEOUT = float(os.environ.get("AC_LIVE_TIMEOUT_S", "6"))

# How long a provider answer is reused. Facts that are minutes old are
# still facts; a live rate does not need re-fetching per request.
CACHE_TTL = float(os.environ.get("AC_LIVE_CACHE_TTL_S", "900"))

USER_AGENT = "MosaicAgentConcierge/1.0 (local research; contact: operator)"

# The provenance vocabulary, published to every client.
BASIS_LIVE = "live"
BASIS_LIVE_PRICES = "live_with_demonstration_prices"
BASIS_SYNTHETIC = "synthetic_demonstration"

# The per-ITEM evidence vocabulary. Every published finding carries one of
# these, and every client renders it as a badge.
EVIDENCE_LIVE = "live"
EVIDENCE_LIVE_CONTEXT = "live_context"
EVIDENCE_SYNTHETIC = "synthetic_demonstration"

EVIDENCE_CLASSES = {
    EVIDENCE_LIVE: (
        "A live fact about this request, retrieved just now from a public "
        "source: a published procurement notice with its real value, a "
        "current reference rate, a current weather reading."
    ),
    EVIDENCE_LIVE_CONTEXT: (
        "Retrieved live, but CONTEXT only: an entity summary or a directory "
        "listing of a place of interest. It is not a quote, a price, a stock "
        "level or an availability claim."
    ),
    EVIDENCE_SYNTHETIC: (
        "A sample value from the local demonstration dataset. Not a live "
        "quote and not a real price."
    ),
}

LIVE_NOTICE = (
    "LIVE FACTS. These findings come from live public sources, retrieved "
    "just now, and each one names its source and its evidence class. Any "
    "price or lead time shown alongside them is still a demonstration "
    "value, not a live quote."
)

DEMO_PRICE_NOTICE = (
    "Prices and lead times are demonstration values from the local sample "
    "dataset, not live quotes from any supplier, carrier or venue."
)

CONTEXT_NOTICE = (
    "CONTEXT, NOT A QUOTE. These items were retrieved live and show that a "
    "place, company or notice exists. They are not prices, stock levels or "
    "availability."
)

RETRIES = 3
BACKOFF = 1.5

# How long a source that rate limited us is left alone.
#
# The point is to stop hammering a source that has said no, not to take
# it out of service for a long time: fifteen minutes of silence over
# one rate-limited request would leave a reader without a source that
# is perfectly healthy. Two minutes is long enough to be a real pause
# and short enough that the source comes back on its own.
FAILURE_COOLDOWN = float(os.environ.get("AC_LIVE_FAILURE_COOLDOWN_S", "120"))

_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()
_failures: dict[str, tuple[float, str]] = {}

# What each source was ASKED and what it HELD. A source that was searched
# and held nothing relevant is not the same as a source that was never
# reached, and the reader is told which one happened.
#
# The ledger is REQUEST-SCOPED, not global. The API serves each request
# on its own thread, so a global ledger would let one request wipe
# another's record of what was searched - the ledger would then describe
# a request the reader never made.
_search_state = threading.local()
_search_lock = threading.Lock()


def _ledger() -> dict:
    """This request's search ledger."""
    led = getattr(_search_state, "ledger", None)
    if led is None:
        led = {}
        _search_state.ledger = led
    return led


def _new_ledger() -> dict:
    """Start a fresh ledger for a new request."""
    led = {}
    _search_state.ledger = led
    return led


def _remember_search(provider: str, source: str, terms: list[str],
                      examined: int, matched: int,
                      status: str = "searched") -> None:
    """Record what a source was asked and what it held.

    `status` says how the search ended:
      * "searched"  - the source was walked and it held what it held.
      * "partial"  - the source was walked but the walk was cut short.
      * "failed"   - the source could not be read at all.
      * "cached"   - the source was NOT walked this time; the answer
                     comes from an earlier walk of the same source, and
                     the examined count is that of the earlier walk.
      * "rate_limited" - the source was asked and answered "not now".
                     The source is healthy; it is the request rate
                     that was too high.
      * "not_attempted" - the source was NOT asked this time at all,
                     because the budget ran out first or the source is
                     backing off after an earlier rate limit. Nothing
                     was examined, because nothing was looked at.

    The record is written even when the search FAILED, because a source
    that was asked and could not answer is a different fact from a source
    that was never asked, and the reader is told which one happened.
    """
    led = _ledger()
    with _search_lock:
        led[provider] = {
            "provider": provider,
            "source": source,
            "terms": list(terms or []),
            "examined": int(examined or 0),
            "matched": int(matched or 0),
            "status": status,
            "searched_at": now_iso(),
        }


def searches() -> list[dict]:
    """Every source that was searched, with what it held."""
    led = _ledger()
    with _search_lock:
        return [dict(row) for row in led.values()]

# The deadline of the live lookup currently running. The live lookups
# happen ON the request path, so the budget has to be a HARD ceiling: a
# source that is slow, paginating or backing off must never hold the
# answer back longer than the budget allows.
#
# This is thread-local on purpose. The API serves each request on its own
# thread, so one request's deadline can never shorten another's.
_deadline = threading.local()

def _set_deadline(when: float) -> None:
    _deadline.when = when


def _clear_deadline() -> None:
    _deadline.when = 0.0
    _deadline.provider = 0.0


def _set_provider_deadline(when: float) -> None:
    _deadline.provider = when


def _clear_provider_deadline() -> None:
    _deadline.provider = 0.0


def _time_left() -> float:
    """Seconds of the live-lookup budget still available.

    The tighter of the whole-request budget and the single-provider
    budget applies, so one slow source cannot eat the request.
    """
    when = getattr(_deadline, "when", 0.0)
    if not when:
        return float("inf")
    left = when - time.time()
    provider = getattr(_deadline, "provider", 0.0)
    if provider:
        left = min(left, provider - time.time())
    return left


def _expired() -> bool:
    return _time_left() <= 0


class ProviderError(RuntimeError):
    """A provider was ATTEMPTED and could not answer.

    This is the difference between "the source said there is nothing" and
    "the source could not be reached". The first is an answer; the second
    must be reported as a degradation, never swallowed.

    `status` is the HTTP status when there was one. A 404 is a genuine
    answer from a reachable source - "there is no article with that
    name" - and must not be reported as a degradation.
    """

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _cached(key: str):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and (time.time() - hit[0]) < CACHE_TTL:
            return hit[1]
    return None


def _failure_cooldown(provider: str) -> str:
    """A provider that is rate limiting us is left alone for a while.

    Retrying a blocked provider in the same breath only deepens the
    block. The failure is remembered so the next request reports the
    degradation immediately instead of hammering a source that has
    already said no.
    """
    with _cache_lock:
        until, reason = _failures.get(provider, (0.0, ""))
    if until > time.time():
        return reason or "the source is rate limiting requests right now"
    return ""


def _failure_reason(exc: ProviderError) -> str:
    """Say what happened to a source in words a reader can act on.

    "HTTP 429" is a fact about the wire, not about the answer. The
    reader needs to know whether the source is broken, whether it is
    asking us to slow down, or whether our own budget ran out first -
    because those call for different things.
    """
    if exc.status == 429:
        return ("this source is asking us to slow down (rate limited); "
                "it is not broken")
    if exc.status is not None:
        return f"this source answered HTTP {exc.status} and could not "\
               "be read"
    text = str(exc)
    if "the live-lookup budget was used up" in text:
        return ("not attempted to the end: the live-lookup budget was used "
                "up before this source finished answering")
    return text or "the source could not be read"


def _record_failure(provider: str, reason: str) -> None:
    with _cache_lock:
        _failures[provider] = (time.time() + FAILURE_COOLDOWN, reason)


def _store(key: str, value) -> None:
    with _cache_lock:
        _cache[key] = (time.time(), value)


# How many notices the ORIGINAL search examined, kept beside the cached
# rows. Without it a cached answer would report "0 examined", which
# reads as "nothing was looked at" and is not true.
_examined: dict[str, int] = {}


def _store_examined(key: str, examined: int) -> None:
    with _cache_lock:
        _examined[key] = int(examined or 0)


def _cached_examined(key: str) -> int:
    with _cache_lock:
        return int(_examined.get(key, 0) or 0)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _fetch(url: str, timeout: float = TIMEOUT) -> object | None:
    """GET a JSON document. Returns None on ANY failure - a provider that
    cannot answer must never take the specialist down with it."""
    try:
        return _fetch_json(url, timeout)
    except ProviderError:
        return None


def _fetch_json(url: str, timeout: float = TIMEOUT) -> object:
    """GET a JSON document, raising ProviderError when it cannot be had.

    The strict form is used by the providers whose failure the caller has
    to REPORT. A swallowed failure would look exactly like a source that
    simply had nothing to say.
    """
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    })
    last = ""
    raw = None
    # The HTTP status of the last failure is kept, so a rate limit can
    # be told from a source that is broken. Without it the caller
    # cannot tell "come back later" from "this source is down".
    last_status: int | None = None
    for attempt in range(RETRIES + 1):
        left = _time_left()
        if left <= 0:
            break
        try:
            with urllib.request.urlopen(
                request, timeout=max(0.5, min(timeout, left))
            ) as response:
                raw = response.read()
            break
        except (socket.timeout, TimeoutError) as exc:
            # A timeout caused by OUR OWN budget is not the source
            # failing. The source answered the previous requests; we
            # simply ran out of time before it answered this one. Saying
            # "the source timed out" would blame a healthy source for
            # the shape of our budget.
            if _expired():
                raise ProviderError(
                    "not attempted to the end: the live-lookup budget was "
                    "used up before this source finished answering") from exc
            last = "the source did not answer in time"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            last_status = exc.code
            # A rate limit is not a failure of the source - it is a
            # temporary condition, so it is retried before it is
            # reported as a degradation.
            if exc.code not in (429, 500, 502, 503, 504):
                raise ProviderError(last, exc.code) from exc
            # Respect the source's own pacing instruction when it gives
            # one, so a retry does not make the block worse.
            retry_after = (exc.headers.get("Retry-After")
                           if exc.headers else None)
            try:
                wait = min(float(retry_after), 30.0) if retry_after else 0.0
            except (TypeError, ValueError):
                wait = 0.0
            if wait:
                time.sleep(min(wait, max(0.0, _time_left())))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            last = str(reason) or exc.__class__.__name__
        if attempt >= RETRIES:
            break
        wait = BACKOFF * (2 ** attempt)
        left = _time_left()
        if left <= 0:
            break
        time.sleep(min(wait, left))
    if raw is None:
        raise ProviderError(last or "the source could not be reached",
                            last_status)
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise ProviderError("the response was not readable JSON") from exc


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------


def wikipedia_search(term: str, limit: int = 3) -> list[dict]:
    """Real Wikipedia search.

    The REST search endpoint (CirrusSearch) is used because it ranks by
    relevance: "marble" returns the ROCK first, where opensearch returned
    the toy. The lead section of each hit is fetched as well, so the
    finding carries a real sentence and a canonical URL.
    """
    # The plural of a noun searches badly, so the singular is asked
    # about instead: "marbles" finds the toy, "marble" finds the rock.
    wanted = singular(term)
    key = f"wiki:search:{term}:{limit}"
    hit = _cached(key)
    if hit is not None:
        return hit
    query = urllib.parse.quote(wanted)
    url = (f"https://en.wikipedia.org/w/rest.php/v1/search/title?q={query}"
           f"&limit={limit}")
    try:
        data = _fetch_json(url)
    except ProviderError as exc:
        if exc.status == 404:
            # The search endpoint is reachable and has nothing for this
            # term. That is an answer, not a broken source.
            _store(key, {"rows": [], "degraded": []})
            return {"rows": [], "degraded": []}
        raise
    pages = list(((data or {}).get("pages") or []))

    # An article whose title IS the thing asked about comes first. A
    # search that ranks "Marble (toy)" above "Marble" for a request to
    # source marble is answering a different question, and the reader
    # has to be able to tell that from the result itself.
    def rank(page: dict) -> tuple:
        title = str(page.get("title") or "").strip().lower()
        if title == wanted.lower():
            return (0, 0)
        if title.startswith(wanted.lower()):
            return (1, len(title))
        return (2, len(title))

    pages.sort(key=rank)
    rows: list[dict] = []
    failures: list[str] = []
    for page in pages[:limit]:
        title = page.get("title")
        if not title:
            continue
        try:
            summary = wikipedia_summary(title)
        except ProviderError as exc:
            # One unreachable article does not condemn the whole search,
            # but it must be reported rather than silently dropped.
            failures.append(f"{title}: {exc}")
            continue
        if not summary:
            continue
        if page.get("description"):
            summary["detail"] = page.get("description")
        rows.append(summary)
    if not rows and failures:
        # Nothing came back and the reason was a failure, not an absence.
        raise ProviderError("; ".join(failures[:2]))
    if not rows:
        # Fall back to opensearch when the search endpoint is unavailable.
        data = _fetch(
            f"https://en.wikipedia.org/w/api.php?action=opensearch"
            f"&search={urllib.parse.quote(wanted)}&limit={limit}"
            f"&namespace=0&format=json")
        if isinstance(data, list) and len(data) > 1:
            for title in (data[1] or [])[:limit]:
                try:
                    summary = wikipedia_summary(title)
                except ProviderError as exc:
                    failures.append(f"{title}: {exc}")
                    continue
                if summary:
                    rows.append(summary)
    if not rows and failures:
        raise ProviderError("; ".join(failures[:2]))
    payload = {"rows": rows, "degraded": failures}
    _store(key, payload)
    return payload


_IRREGULAR_SINGULARS = {
    "marbles": "marble", "freezers": "freezer", "glass": "glass",
    "supplies": "supply", "services": "service", "goods": "good",
    "fixtures": "fixture", "works": "work", "chemicals": "chemical",
    "materials": "material", "textiles": "textile", "furniture": "furniture",
    "equipment": "equipment", "machinery": "machinery", "vehicles": "vehicle",
    "services": "service", "steel": "steel", "timber": "timber",
}


def singular(term: str) -> str:
    """The singular form of an English noun.

    This matters because Wikipedia's search ranks a PLURAL query badly:
    "marbles" returns the toy and a YouTuber's name, while "marble"
    returns the rock - the thing a reader sourcing marble actually means.
    Asking for the singular gets the right article.
    """
    term = (term or "").strip()
    if not term:
        return term
    lowered = term.lower()
    if lowered in _IRREGULAR_SINGULARS:
        return _IRREGULAR_SINGULARS[lowered]
    words = term.split()
    last = words[-1]
    lowered_last = last.lower()
    if lowered_last in _IRREGULAR_SINGULARS:
        last = _IRREGULAR_SINGULARS[lowered_last]
    elif lowered_last.endswith("ies") and len(last) > 4:
        last = last[:-3] + "y"
    elif (lowered_last.endswith("ses") or lowered_last.endswith("xes")
          or lowered_last.endswith("zes") or lowered_last.endswith("ches")
          or lowered_last.endswith("shes")) and len(last) > 4:
        last = last[:-2]
    elif lowered_last.endswith("s") and not lowered_last.endswith("ss") \
            and len(last) > 3:
        last = last[:-1]
    words[-1] = last
    return " ".join(words)


def wikipedia_summary(title: str) -> dict | None:
    """The lead section and canonical URL of a Wikipedia article.

    The REST summary endpoint follows REDIRECTS, which makes it the most
    reliable way to ask for a subject: "Freezer" resolves to the article
    "Refrigerator", and "Marble" resolves to the rock rather than to the
    toy. A search ranks by text similarity and will happily put a sports
    trophy in front of a reader who asked to source marble.
    """
    key = f"wiki:summary:{title}"
    hit = _cached(key)
    if hit is not None:
        return hit
    quoted = urllib.parse.quote(title.replace(" ", "_"), safe="")
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{quoted}"
    try:
        data = _fetch_json(url)
    except ProviderError as exc:
        # 404 is an ANSWER: the source is reachable and there is no
        # article with that name. It is not a degradation.
        if exc.status == 404:
            return None
        raise
    if not isinstance(data, dict):
        return None
    extract = (data.get("extract") or "").strip()
    if not extract:
        return None
    row = {
        "provider": "wikipedia",
        "source": "Wikipedia",
        "title": data.get("title") or title,
        "value": extract[:320],
        "detail": (data.get("description") or "").strip(),
        "url": (data.get("content_urls", {}).get("desktop", {}) or {}).get(
            "page")
        or f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}",
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE_CONTEXT,
    }
    _store(key, row)
    return row


_COMPANY_WORDS = (
    "company", "corporation", "manufacturer", "supplier", "business",
    "brand", "carrier", "airline", "shipping", "logistics", "bank",
    "group", "distributor", "merchant", "trader", "producer", "mill",
)

# Words that say the entity IS a place. When the reader asked for a
# supplier or a product IN a place, an entity that is itself a place is
# the wrong answer, however well it matches the words.
_PLACE_WORDS = (
    "village", "town", "city", "municipality", "district", "regency",
    "settlement", "suburb", "hamlet", "borough", "province", "county",
    "neighbourhood", "neighborhood", "commune", "parish", "census-designated",
)


def wikidata_entity(term: str, place: str = "") -> dict | None:
    """Real Wikidata facts about a supplier or a product.

    A company is what a procurement request wants: its official website,
    where it sits, when it was founded. A product with a real country of
    origin is the next best thing - "Carrara marble, country of origin
    Italy" tells a buyer where the stone comes from. Both are facts from
    a live source, and both name their entity.
    """
    key = f"wikidata:entity:{term}:{place}"
    hit = _cached(key)
    if hit is not None:
        return hit
    queries = []
    if place:
        queries.append(f"{place} {term}")
    queries.append(term)
    best = None
    best_rank = None
    failures: list[str] = []
    # How many candidates are inspected. Every candidate costs one
    # request, so the list is short - but the PROMINENCE of the winner
    # matters more than the size of the list.
    inspected = 0
    for query in queries:
        rows = _wikidata_search(query, limit=25)
        for row in rows:
            if inspected >= 6:
                break
            label = row.get("label") or ""
            description = (row.get("description") or "").lower()
            haystack = (label + " " + description).lower()
            if place and place.lower() not in haystack:
                continue
            is_company = any(word in description for word in _COMPANY_WORDS)
            is_place = any(word in description for word in _PLACE_WORDS)
            exact = label.strip().lower() == term.strip().lower()
            if place and is_place and not exact:
                # The reader asked for a supplier or a product IN the
                # place. The place itself is not that. Without this a
                # hamlet that shares the name was accepted as a source
                # for what the reader asked about.
                continue
            if not is_company and not exact:
                # Not a company and not the exact thing that was asked
                # for. It may still be the right product, so it stays as
                # a candidate - but it has to be PROMINENT enough to
                # win, which the ranking below decides.
                if not (place and place.lower() in haystack):
                    continue
            try:
                facts = _wikidata_claims(row.get("id"))
            except ProviderError as exc:
                failures.append(f"{row.get('id')}: {exc}")
                continue
            if not facts:
                continue
            inspected += 1
            sitelinks = int(facts.pop("_sitelinks", 0) or 0)
            facts.update({
                "provider": "wikidata",
                "source": "Wikidata",
                "title": label or row.get("id"),
                "detail": row.get("description") or facts.get("detail", ""),
                "url": f"https://www.wikidata.org/wiki/{row.get('id')}",
                "retrieved_at": now_iso(),
                "evidence": EVIDENCE_LIVE_CONTEXT,
                # The term this entity was found BY, and what kind of
                # term it was. A reader can then see whether the
                # entity answers the product they asked about or only
                # the place they named.
                "matched_terms": [term],
                "matched_kinds": ["place" if place else "product"],
            })
            # THE RANK. Prominence comes FIRST, because a search for
            # "London" will happily return a hamlet that shares the
            # name, and a hamlet is not what the reader meant. The
            # prominence is bucketed rather than raw, so that an
            # obscure exact match cannot outrank a well known one on
            # the strength of a label alone. Within a bucket, the
            # exact label wins, then a company, then the raw count.
            if sitelinks >= 20:
                bucket = 2
            elif sitelinks >= 3:
                bucket = 1
            else:
                bucket = 0
            rank = (bucket, 1 if exact else 0,
                    1 if is_company else 0, sitelinks)
            if best_rank is None or rank > best_rank:
                best = facts
                best_rank = rank
            if exact and bucket == 2:
                # The prominent entity whose label IS the term. No
                # further reading can improve on it.
                break
        if (best is not None and best_rank is not None
                and best_rank[0] == 2 and best_rank[1] == 1):
            break
    if best is None and failures:
        raise ProviderError("; ".join(failures[:2]))
    _store(key, best)
    return best


def _wikidata_search(query: str, limit: int = 10) -> list[dict]:
    key = f"wikidata:search:{query}:{limit}"
    hit = _cached(key)
    if hit is not None:
        return hit
    url = (f"https://www.wikidata.org/w/api.php?action=wbsearchentities"
           f"&search={urllib.parse.quote(query)}&language=en&format=json"
           f"&limit={limit}&type=item")
    # The STRICT fetch: a source that cannot be reached must be reported
    # as a degradation, not swallowed into an empty answer.
    data = _fetch_json(url)
    rows = (data or {}).get("search") or []
    _store(key, rows)
    return rows


def _wikidata_claims(qid: str) -> dict:
    url = (f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json")
    data = _fetch_json(url)
    entity = ((data or {}).get("entities") or {}).get(qid) or {}
    claims = entity.get("claims") or {}
    out = {}
    # How many Wikipedias the entity is written in. This is the
    # prominence measure: the city of London is in hundreds of them and
    # a hamlet that happens to share its name is in a handful.
    out["_sitelinks"] = len(entity.get("sitelinks") or {})
    label = _wikidata_label(claims, "P1813")
    website = _wikidata_url(claims, "P856")
    headquarters = _wikidata_label(claims, "P159")
    inception = _wikidata_time(claims, "P571")
    industry = _wikidata_label(claims, "P452")
    origin = _wikidata_label(claims, "P495")
    country = _wikidata_label(claims, "P17")
    instance = _wikidata_label(claims, "P31")
    parts = []
    if origin:
        parts.append(f"country of origin {origin}")
    if country:
        parts.append(f"country {country}")
    if instance:
        parts.append(f"instance of {instance}")
    if label:
        parts.append(f"also known as {label}")
    if website:
        parts.append(f"official site {website}")
    if headquarters:
        parts.append(f"headquartered in {headquarters}")
    if inception:
        parts.append(f"founded {inception}")
    if industry:
        parts.append(f"industry: {industry}")
    if not parts:
        return {}
    out["value"] = "; ".join(parts)[:320]
    out["detail"] = "Company facts from Wikidata"
    return out


def _wikidata_label(claims: dict, prop: str) -> str:
    for statement in claims.get(prop) or []:
        try:
            value = statement["mainsnak"]["datavalue"]["value"]
        except (KeyError, TypeError):
            continue
        if isinstance(value, dict) and value.get("id"):
            # The Q-id, kept whole so it can be looked up. Stripping the
            # Q left a bare number that means nothing to a reader.
            return str(value["id"])
        if isinstance(value, str):
            return value
    return ""


def _wikidata_url(claims: dict, prop: str) -> str:
    for statement in claims.get(prop) or []:
        try:
            value = statement["mainsnak"]["datavalue"]["value"]
        except (KeyError, TypeError):
            continue
        if isinstance(value, str) and value.startswith("http"):
            return value
    return ""


def _wikidata_time(claims: dict, prop: str) -> str:
    for statement in claims.get(prop) or []:
        try:
            value = statement["mainsnak"]["datavalue"]["value"]
            return str(value.get("time", ""))[:10]
        except (KeyError, TypeError, AttributeError):
            continue
    return ""


def open_meteo_place(name: str) -> dict | None:
    """Real place resolution - the coordinates a live weather reading
    belongs to."""
    key = f"om:place:{name}"
    hit = _cached(key)
    if hit is not None:
        return hit
    query = urllib.parse.quote(name)
    url = (f"https://geocoding-api.open-meteo.com/v1/search?name={query}"
           "&count=1&language=en&format=json")
    data = _fetch_json(url)
    results = (data or {}).get("results") or []
    if not results:
        _store(key, None)
        return None
    place = results[0]
    row = {
        "provider": "open-meteo",
        "source": "Open-Meteo",
        "title": f"{place.get('name', name)}, {place.get('country', '')}".strip(", "),
        "value": (f"{place.get('latitude')}, {place.get('longitude')}"
                  f" - {place.get('country', '')}"
                  f" ({place.get('admin1', '')})"),
        "detail": "Live place resolution from Open-Meteo",
        "url": f"https://geocoding-api.open-meteo.com/v1/search?name={query}",
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE_CONTEXT,
    }
    _store(key, row)
    return row


def open_meteo_weather(latitude: float, longitude: float) -> dict | None:
    """A REAL current weather observation for the resolved place."""
    key = f"om:weather:{latitude:.2f},{longitude:.2f}"
    hit = _cached(key)
    if hit is not None:
        return hit
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={latitude}&longitude={longitude}"
           "&current=temperature_2m,relative_humidity_2m,wind_speed_10m,"
           "precipitation,weather_code&timezone=auto")
    data = _fetch_json(url)
    current = (data or {}).get("current") or {}
    if not current:
        _store(key, None)
        return None
    units = (data or {}).get("current_units") or {}
    code = current.get("weather_code")
    row = {
        "provider": "open-meteo",
        "source": "Open-Meteo",
        "title": "Live current conditions",
        "value": (f"{current.get('temperature_2m')}{units.get('temperature_2m', 'C')}"
                  f", wind {current.get('wind_speed_10m')}"
                  f"{units.get('wind_speed_10m', 'km/h')}"
                  f", precipitation {current.get('precipitation')}"
                  f"{units.get('precipitation', 'mm')}"
                  f" (weather code {code})"),
        "detail": (f"Observed at {current.get('time')} - a live reading, "
                   "not a forecast"),
        "url": url,
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE,
    }
    _store(key, row)
    return row


def frankfurter_rates(base: str = "GBP", symbols: str = "USD,EUR,NGN,XAF,ZAR") -> dict | None:
    """LIVE currency reference rates (ECB). A procurement or finance answer
    can state the rate it used and where it came from."""
    key = f"fx:{base}:{symbols}"
    hit = _cached(key)
    if hit is not None:
        return hit
    url = (f"https://api.frankfurter.app/latest?from={urllib.parse.quote(base)}"
           f"&to={urllib.parse.quote(symbols)}")
    data = _fetch_json(url)
    if not isinstance(data, dict) or not data.get("rates"):
        _store(key, None)
        return None
    rates = data.get("rates") or {}
    pairs = ", ".join(f"{base}->{code} {value}" for code, value in rates.items())
    row = {
        "provider": "frankfurter",
        "source": "Frankfurter (ECB reference rates)",
        "title": "Live currency reference rates",
        "value": pairs,
        "detail": (f"Rate date {data.get('date')} - reference rates, not a "
                   "dealable quote"),
        "url": url,
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE,
    }
    _store(key, row)
    return row


# --------------------------------------------------------------------------
# Procurement providers: UK Contracts Finder and Find a Tender
# --------------------------------------------------------------------------

CONTRACTS_FINDER_SEARCH = (
    "https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search")
FIND_TENDER_PACKAGES = (
    "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages")


def _money(value) -> tuple[float | None, str]:
    """An OCDS value object -> (amount, currency)."""
    if not isinstance(value, dict):
        return None, ""
    amount = value.get("amount")
    currency = value.get("currency") or ""
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        amount = None
    return amount, str(currency).upper()


def _notice_url(release: dict, provider: str) -> str:
    """The citable URL of a notice.

    A notice document is preferred - it is the thing a reader can open and
    check. The notice page itself is the fallback.
    """
    for document in (release.get("documents") or []):
        url = document.get("url")
        if url:
            return url
    identifier = release.get("id") or release.get("ocid") or ""
    if identifier:
        if provider == "find-tender":
            return f"https://www.find-tender.service.gov.uk/Notice/{identifier}"
        return f"https://www.contractsfinder.service.gov.uk/Notice/{identifier}"
    if provider == "find-tender":
        return FIND_TENDER_PACKAGES
    return CONTRACTS_FINDER_SEARCH


def _party_name(parties: list, roles: tuple[str, ...]) -> str:
    for party in parties or []:
        role = str(party.get("role") or "").lower()
        if role in roles and party.get("name"):
            return str(party.get("name"))
    return ""


def _notice_finding(release: dict, provider: str, source: str,
                    matched: list[str] | None = None,
                    kinds: dict | None = None) -> dict | None:
    """One published procurement notice, as a live finding.

    It records WHY it was kept: the terms that matched, and whether one
    of them was the PRODUCT the reader asked about. A notice that matched
    only the place is shown with that stated plainly, because a reader
    who cannot tell the difference will believe it is about their product
    when it is not.
    """
    tender = release.get("tender") or {}
    title = (tender.get("title") or "").strip()
    if not title:
        return None
    parties = release.get("parties") or []
    buyer = _party_name(parties, ("buyer", "procuringentity", "procuring_body"))
    awards = release.get("awards") or []
    award = awards[0] if awards else {}
    amount, currency = _money(award.get("value") or tender.get("value"))
    supplier = ""
    for named in (award.get("suppliers") or []):
        if named.get("name"):
            supplier = str(named.get("name"))
            break
    published = (award.get("date") or release.get("date")
                 or release.get("publishedDate") or "")
    if isinstance(published, str):
        published = published[:10]
    classification = tender.get("classification") or ""
    if isinstance(classification, dict):
        # The raw structure is not a sentence. "CPV 38000000 - Laboratory,
        # optical and precision equipments" is.
        _cls_bits = []
        _cls_id = classification.get("id") or ""
        _cls_desc = classification.get("description") or ""
        _cls_scheme = classification.get("scheme") or ""
        if _cls_id:
            _cls_bits.append(f"{_cls_scheme} {_cls_id}".strip())
        if _cls_desc:
            _cls_bits.append(_cls_desc)
        classification = " - ".join(_cls_bits)
    items = tender.get("items") or []
    item_text = ""
    if items:
        first = items[0]
        item_text = (first.get("description") or first.get("title") or "")
    detail_bits = []
    if buyer:
        detail_bits.append(f"buyer {buyer}")
    if supplier:
        detail_bits.append(f"supplier {supplier}")
    if published:
        detail_bits.append(f"published {published}")
    if classification:
        detail_bits.append(f"classification {classification}")
    detail = "; ".join(detail_bits) or "published procurement notice"
    value = "published notice"
    if amount is not None:
        value = f"{amount:,.2f} {currency}".strip()
    url = _notice_url(release, provider)
    matched = list(matched or [])
    kinds = kinds or {}
    matched_kinds = sorted({kinds.get(m, "place") for m in matched})
    # `matches_product` is None when the finding was not matched by a
    # term at all. Saying False there would claim the source was
    # checked against the product and did not match, which is a
    # different statement from "this finding was not term-matched".
    matches_product = (None if not matched
                       else ("product" in matched_kinds))
    return {
        "provider": provider,
        "source": source,
        "title": title[:240],
        "matched_kinds": matched_kinds,
        "matches_product": matches_product,
        "value": value,
        "detail": detail[:320],
        "url": url,
        "source_url": url,
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE,
        "amount": amount,
        "currency": currency,
        "item": item_text[:120],
        "published_at": published,
    }


CF_PAGE_SIZE = 100

# How many publication windows BACKWARDS the procurement search looks.
# The cursor walk covers the newest notices; these windows reach the
# weeks before that.
#
# These counts are bounded so the WHOLE walk fits inside the live-lookup
# budget: the sources are asked concurrently, so the request takes as
# long as the SLOWEST source, and a walk that overruns the budget would
# turn a healthy source into a reported failure.
CF_BACK_WINDOWS = int(os.environ.get("AC_CF_BACK_WINDOWS", "2"))
CF_MAX_PAGES = 2
CF_PAGE_DELAY = 0.4


def contracts_finder_notices(terms, limit: int = 3) -> list[dict]:
    """Real procurement notices from UK Contracts Finder (OCDS).

    A published notice carries a real, published VALUE and a real buyer and
    supplier. That is a live fact about the market the request is in. It
    is NOT a quote for this request - the notice says what was published,
    not what it would cost the reader today.

    The endpoint IGNORES a keyword parameter and answers every query with
    the same newest notices, so the feed is walked forward through its
    own cursor and every notice is checked against the requested terms
    before it is allowed to become evidence.

    The newest notices are only the newest DAY of notices, so the walk
    also steps BACKWARDS through the feed by publication window. A
    reader asking about marble deserves the marble notices from the
    last few weeks, not only the ones published this morning. Each
    window is one request, and the walk stops as soon as the answer has
    enough notices - or when the budget runs out.

    Whatever happens, the search is RECORDED: the source was asked, how
    many notices were examined and how many were relevant. A source that
    was asked and held nothing is not the same as a source that was
    never asked.
    """
    kinds = terms if isinstance(terms, dict) else {
        t: "place" for t in ([terms] if isinstance(terms, str) else (terms or []))
        if t}
    key = f"cf:notices:{'|'.join(sorted(kinds))}:{limit}"
    hit = _cached(key)
    if hit is not None:
        # The cached answer still says what was searched, so a reader
        # who gets the cached answer is told the same thing as one who
        # gets a fresh walk.
        # The count of notices examined is the one from the ORIGINAL
        # search: that is how many notices were looked at before this
        # answer was decided. Reporting zero would read as "nothing was
        # looked at", which is not what happened.
        _remember_search("contracts-finder", "UK Contracts Finder",
                         sorted(kinds), _cached_examined(key), len(hit),
                         "cached")
        return hit
    rows: list[dict] = []
    seen_ids: set[str] = set()
    searched = 0
    outcome = "searched"
    url = (f"{CONTRACTS_FINDER_SEARCH}?"
           + urllib.parse.urlencode({"limit": CF_PAGE_SIZE}))
    try:
        rows, searched, outcome = _walk_contracts_finder(
            url, rows, seen_ids, kinds, limit, searched)
    except ProviderError as exc:
        # A rate limit is not the source failing - the source said it
        # would not answer right now. The two are told apart, because
        # one is a temporary block and the other is a real problem.
        outcome = "rate_limited" if exc.status == 429 else "failed"
        raise
    finally:
        _remember_search("contracts-finder", "UK Contracts Finder",
                         sorted(kinds), searched, len(rows), outcome)
    _store(key, rows)
    _store_examined(key, searched)
    return rows


def _product_matched(rows: list[dict], kinds: dict) -> bool:
    """Did the walk find a notice about the PRODUCT, not just the place?

    A notice that names only the place is published activity THERE, not
    a source for what the reader asked for. So the walk keeps going until
    it has a notice about the product itself, and stops there - a second
    place-only notice would not make the answer better, and reaching it
    costs the reader seconds on the request path.
    """
    for row in rows:
        for term in (row.get("matched_terms") or []):
            if kinds.get(term) == "product":
                return True
    return False


def _walk_contracts_finder(url, rows, seen_ids, kinds, limit, searched):
    """Walk the Contracts Finder feed forward and backward in time.

    The cursor walk covers the newest notices. The publication windows
    behind it reach the weeks before that, because a contract published
    three weeks ago is still a published contract.

    The walk stops as soon as it holds a notice about the PRODUCT that
    was asked for. Hunting for a second row after that only delays the
    answer, and a second place-only notice is not what the reader asked
    for either.

    Returns (rows, notices_examined, outcome). The outcome is "searched"
    when the walk finished on its own terms and "partial" when the
    budget cut it short.
    """
    pages = 0
    while url and pages < CF_MAX_PAGES and len(rows) < limit:
        if _expired():
            return rows, searched, "partial"
        data = _fetch_json(url)
        pages += 1
        releases = (data or {}).get("releases") or []
        searched += len(releases)
        if not releases:
            break
        rows.extend(_take_releases(releases, seen_ids, kinds,
                                   "contracts-finder", "UK Contracts Finder",
                                   limit, len(rows)))
        if _product_matched(rows, kinds):
            return rows, searched, "searched"
        next_url = ((data or {}).get("links") or {}).get("next")
        url = next_url if next_url and next_url != url else ""
        if url and len(rows) < limit and pages < CF_MAX_PAGES:
            # Be a polite caller: the source publishes a lot and there is
            # no need to take more pages than the answer needs.
            time.sleep(min(CF_PAGE_DELAY, max(0.0, _time_left())))

    # The cursor walk only covers the newest notices. Older publication
    # windows are searched too, because a contract published three weeks
    # ago is still a published contract.
    if len(rows) < limit:
        for window in _cf_back_windows():
            if _expired():
                return rows, searched, "partial"
            if len(rows) >= limit:
                break
            data = _fetch_json(window)
            releases = (data or {}).get("releases") or []
            searched += len(releases)
            rows.extend(_take_releases(releases, seen_ids, kinds,
                                       "contracts-finder",
                                       "UK Contracts Finder",
                                       limit, len(rows)))
            if _product_matched(rows, kinds):
                return rows, searched, "searched"
    return rows, searched, "searched"


def _take_releases(releases, seen_ids, kinds, provider, source, limit,
                   already: int) -> list[dict]:
    """Turn the relevant releases of one page into findings."""
    taken: list[dict] = []
    for release, matched in relevant_releases(releases, kinds):
        identifier = str(release.get("id") or release.get("ocid") or "")
        if identifier and identifier in seen_ids:
            continue
        if identifier:
            seen_ids.add(identifier)
        finding = _notice_finding(release, provider, source, matched, kinds)
        if not finding:
            continue
        finding["matched_terms"] = matched
        taken.append(finding)
        if already + len(taken) >= limit:
            break
    return taken


def _cf_back_windows(count: int = CF_BACK_WINDOWS) -> list[str]:
    """Publication windows going back from today, newest window first.

    The Contracts Finder search endpoint answers a bounded window of
    publication dates, so each window is one request. The windows are
    the ones the reader actually cares about - the last few weeks of
    notices - rather than the whole archive.
    """
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    windows: list[str] = []
    for days in range(1, count + 1):
        start = now - datetime.timedelta(days=days)
        end = now - datetime.timedelta(days=days - 1)
        windows.append(
            f"{CONTRACTS_FINDER_SEARCH}?"
            + urllib.parse.urlencode({
                "limit": CF_PAGE_SIZE,
                "publishedFrom": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "publishedTo": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }))
    return windows


def find_tender_notices(terms, limit: int = 3) -> list[dict]:
    """Real procurement notices from Find a Tender (OCDS).

    The Find a Tender endpoint publishes a package of releases rather than
    a keyword search, so the term filter is applied CLIENT-SIDE over the
    tender title, the tender description, the items and the parties.
    """
    kinds = terms if isinstance(terms, dict) else {
        t: "place" for t in ([terms] if isinstance(terms, str) else (terms or []))
        if t}
    key = f"fat:notices:{'|'.join(sorted(kinds))}:{limit}"
    hit = _cached(key)
    if hit is not None:
        _remember_search("find-tender", "Find a Tender", sorted(kinds),
                         _cached_examined(key), len(hit), "cached")
        return hit
    rows: list[dict] = []
    examined = 0
    try:
        packages = _fetch_json(FIND_TENDER_PACKAGES)
        releases = (packages or {}).get("releases") or []
        examined = len(releases)
        for release, matched in relevant_releases(releases, kinds):
            finding = _notice_finding(release, "find-tender", "Find a Tender",
                                      matched, kinds)
            if not finding:
                continue
            finding["matched_terms"] = matched
            rows.append(finding)
            if len(rows) >= limit:
                break
    except ProviderError as exc:
        _remember_search("find-tender", "Find a Tender", sorted(kinds),
                         examined, len(rows),
                         "rate_limited" if exc.status == 429 else "failed")
        raise
    _store(key, rows)
    _store_examined(key, examined)
    _remember_search("find-tender", "Find a Tender", sorted(kinds),
                     examined, len(rows), "searched")
    return rows


def _release_matches(release: dict, needle: str) -> bool:
    """Does a release mention the keyword in its title, text or parties?"""
    tender = release.get("tender") or {}
    haystack = " ".join([
        str(tender.get("title") or ""),
        str(tender.get("description") or ""),
        " ".join(str(p.get("name") or "") for p in (release.get("parties") or [])),
    ]).lower()
    return needle in haystack


def _release_subject_text(release: dict) -> str:
    """What the contract is ABOUT: title, description, classification, items.

    This is the text a PRODUCT term has to be answered by. The names of
    the organisations involved are deliberately NOT here: a company called
    "Blue Marble Research Ltd" is a research firm, and a research
    contract is not evidence about marble.
    """
    tender = release.get("tender") or {}
    parts = [
        str(tender.get("title") or ""),
        str(tender.get("description") or ""),
        str(tender.get("classification") or ""),
    ]
    for item in (tender.get("items") or []):
        parts.append(str(item.get("description") or ""))
        parts.append(str(item.get("title") or ""))
    return " ".join(parts).lower()


def _release_party_text(release: dict) -> str:
    """Who was involved: the parties, their addresses and the suppliers.

    This is the text a PLACE term may be answered by, because where a
    contract was bought or awarded is part of the answer.
    """
    parts: list[str] = []
    for party in (release.get("parties") or []):
        parts.append(str(party.get("name") or ""))
        address = party.get("address") or {}
        if isinstance(address, dict):
            parts.append(str(address.get("locality") or ""))
            parts.append(str(address.get("region") or ""))
            parts.append(str(address.get("countryName") or ""))
    for award in (release.get("awards") or []):
        for supplier in (award.get("suppliers") or []):
            parts.append(str(supplier.get("name") or ""))
    return " ".join(parts).lower()


def _release_text(release: dict) -> str:
    """Everything a reader could reasonably search a notice for."""
    tender = release.get("tender") or {}
    parts = [
        str(tender.get("title") or ""),
        str(tender.get("description") or ""),
        str(tender.get("classification") or ""),
    ]
    for item in (tender.get("items") or []):
        parts.append(str(item.get("description") or ""))
        parts.append(str(item.get("title") or ""))
    for party in (release.get("parties") or []):
        parts.append(str(party.get("name") or ""))
    for award in (release.get("awards") or []):
        for supplier in (award.get("suppliers") or []):
            parts.append(str(supplier.get("name") or ""))
    return " ".join(parts).lower()


def _word_matches(word: str, haystack: str) -> bool:
    """Does the text contain this WORD?

    The comparison is made WHOLE WORD BY WHOLE WORD, not by
    substring. A substring test finds "marble" inside "Marbella" and
    calls a notice about a Spanish resort evidence about marble.

    Three ways to match, in order of confidence:

      1. the same word appears ("marbles" in "supply of marbles")
      2. the same STEM appears ("marbles" finds "marble")
      3. the same word with ONE slip ("marbels" finds "marble")

    The third rule is what stops a misspelling from throwing away the
    right answer, and it is deliberately tight - see
    _one_edit_apart for exactly which slips are forgiven.
    """
    word = (word or "").strip().lower()
    if len(word) < 3:
        return False
    haystack = (haystack or "").lower()
    if _word_in(word, haystack):
        return True
    stem = singular(word).lower()
    if stem != word and _word_in(stem, haystack):
        return True
    return _typo_matches(word, haystack)


def _word_in(word: str, haystack: str) -> bool:
    """Is this word in the text as a WHOLE word?

    A letter, a digit and the ends of the text are boundaries; a
    hyphen is not, so "laboratory-grade" still contains "laboratory".
    """
    if not word or not haystack:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])"
    return re.search(pattern, haystack) is not None


def _typo_matches(word: str, haystack: str) -> bool:
    """Is any word in the text ONE SLIP away from this word?

    "marbels" is one transposition away from "marble", and that is
    the whole difference between a reader getting a real published
    notice and being shown nothing.
    """
    if len(word) < 5:
        return False
    stem = singular(word).lower()
    for token in re.findall(r"[a-z0-9]+", (haystack or "").lower()):
        if len(token) < 5:
            continue
        for candidate in (token, singular(token).lower()):
            if _one_edit_apart(candidate, word) or _one_edit_apart(candidate, stem):
                return True
    return False


def _one_edit_apart(a: str, b: str) -> bool:
    """Are these two words the SAME word with one slip?

    Exactly three slips are forgiven:

      * a SWAPPED PAIR of letters - "marbel" for "marble"
      * one letter EXTRA - "marblle" for "marble"
      * one letter MISSING - "marbl" for "marble"

    A wrongly TYPED letter is forgiven only for a long word that
    clearly shares a stem, because one letter apart is also how two
    DIFFERENT subjects spell themselves: "stone" and "store" are one
    letter apart, and they are not the same thing. Answering a
    question about stone with a notice about store is the same fault
    as answering it about a place, so it is not forgiven unless the
    words share four leading letters.
    """
    if not a or not b or a == b:
        return False
    if abs(len(a) - len(b)) > 1:
        return False
    if _common_prefix(a, b) < 2:
        return False
    if len(a) == len(b):
        for i in range(len(a) - 1):
            if (a[:i] == b[:i] and a[i] == b[i + 1] and a[i + 1] == b[i]
                    and a[i + 2:] == b[i + 2:]):
                return True
        # A letter typed wrong. EXACTLY one letter may differ - a
        # shared opening is not enough, because "freehills" and
        # "freezers" open the same way and are not the same word.
        # A wrongly typed letter is forgiven only for a long word that
        # clearly shares a stem, because one letter apart is also how
        # two DIFFERENT subjects spell themselves: "stone" and "store"
        # are one letter apart, and they are not the same thing.
        if len(a) < 5 or _common_prefix(a, b) < 4:
            return False
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    longer, shorter = (a, b) if len(a) > len(b) else (b, a)
    for i in range(len(longer)):
        if longer[:i] + longer[i + 1:] == shorter:
            return True
    return False


def _token_matches(token: str, haystack: str) -> bool:
    """Does a search term match the text?

    A multi-word term is matched on its WORDS, not as a phrase.
    "laboratory freezers" must match a notice that says "freezers for a
    laboratory building", because that IS the notice the reader wants -
    and matching it as a phrase would throw away the very result that is
    right.
    """
    token = (token or "").strip().lower()
    if len(token) < 3:
        return False
    words = [w for w in re.split(r"[^a-z0-9'&-]+", token) if len(w) >= 3]
    if not words:
        return False
    if len(words) == 1:
        return _word_matches(words[0], haystack)
    # Every word must be present. The phrase itself need not be.
    return all(_word_matches(word, haystack) for word in words)


def relevant_releases(releases, terms) -> list[tuple[dict, list[str]]]:
    """Keep only the notices that actually mention what was asked for.

    This filtering is NOT optional. The Contracts Finder OCDS endpoint
    IGNORES its own 'q' parameter and answers every query with the same
    newest notices, so without a client-side check a reader asking about
    marble would be shown a clean-energy contract and told it was
    evidence about marble.

    A notice that mentions none of the requested terms is not a weak
    match - it is a different subject, and it is dropped.

    The notices are RANKED. A notice that names the PRODUCT the reader
    asked about comes first; a notice that names only the PLACE comes
    after it, because "a contract published in London" is not evidence
    about marble, even when the marble was wanted for a hotel in London.
    """
    kinds = terms if isinstance(terms, dict) else {
        t: "place" for t in (terms or []) if len(str(t).strip()) >= 3}
    wanted = [t for t in kinds if len(str(t).strip()) >= 3]
    if not wanted:
        return []
    scored: list[tuple[dict, list[str]]] = []
    for release in releases or []:
        # A PRODUCT term must be answered by the notice's SUBJECT: what
        # the contract is about. An organisation's NAME is not its
        # subject - "Blue Marble Research Ltd" is a market research
        # company whose name happens to contain "Marble", and a notice
        # about research services is not evidence about marble.
        #
        # A PLACE term may be answered by the parties, because WHERE a
        # contract was bought or awarded is a real part of the answer.
        subject = _release_subject_text(release)
        parties = _release_party_text(release)
        matched = []
        for term in wanted:
            kind = kinds.get(term, "place")
            if kind == "product":
                if _token_matches(term, subject):
                    matched.append(term)
            elif (_token_matches(term, subject)
                  or _token_matches(term, parties)):
                matched.append(term)
        if matched:
            scored.append((release, matched))
    scored.sort(key=lambda pair: (
        0 if any(kinds.get(t) == "product" for t in pair[1]) else 1,
        -len(pair[1]),
    ))
    return scored


# --------------------------------------------------------------------------
# Directory provider: Nominatim (OpenStreetMap)
# --------------------------------------------------------------------------

NOMINATIM_SEARCH = "https://nominatim.openstreetmap.org/search"

# What a place of interest is being looked up AS. The qualifier is only
# used when the plain query found nothing, and the kind is always stated
# in the finding so nobody reads a directory listing as a quote.
_NOMINATIM_QUALIFIERS = {
    "venue": "conference centre hotel event venue",
    "hotel": "hotel accommodation",
    "supplier": "supplier merchant shop",
    "office": "business office",
    "place": "",
}


def nominatim_places(query: str, kind: str = "place", limit: int = 3) -> list[dict]:
    """Directory evidence for a venue, a supplier or an office.

    A Nominatim result is a DIRECTORY LISTING: it says that a place of
    interest exists, where it is and what it is called. It says nothing
    about a price, a stock level or an availability, so every finding it
    produces is labelled live_context and never live.
    """
    key = f"nom:places:{query}:{kind}:{limit}"
    hit = _cached(key)
    if hit is not None:
        return hit
    qualifier = _NOMINATIM_QUALIFIERS.get(kind, "")
    rows: list[dict] = []
    attempts = [query]
    if qualifier:
        attempts.append(f"{query} {qualifier}".strip())
    for attempt in attempts:
        if not attempt:
            continue
        url = (f"{NOMINATIM_SEARCH}?"
               + urllib.parse.urlencode({
                   "q": attempt,
                   "format": "jsonv2",
                   "limit": max(1, limit),
                   "addressdetails": 1,
               }))
        data = _fetch_json(url)
        for item in (data or [])[:limit]:
            row = _nominatim_finding(item, kind, attempt)
            if row:
                rows.append(row)
        if rows:
            break
    _store(key, rows)
    return rows


def _nominatim_finding(item: dict, kind: str, query: str) -> dict | None:
    if not isinstance(item, dict):
        return None
    name = (item.get("name") or item.get("display_name") or "").strip()
    if not name:
        return None
    osm_type = item.get("osm_type") or ""
    osm_id = item.get("osm_id") or ""
    url = "https://www.openstreetmap.org/"
    if osm_type and osm_id:
        url += f"{osm_type}/{osm_id}"
    else:
        url += (NOMINATIM_SEARCH + "?"
                + urllib.parse.urlencode({"q": query, "format": "jsonv2"}))
    category = item.get("category") or item.get("type") or kind
    address = item.get("display_name") or ""
    parts = [f"{category}"]
    if item.get("lat") and item.get("lon"):
        parts.append(f"{item.get('lat')}, {item.get('lon')}")
    return {
        "provider": "nominatim",
        "source": "OpenStreetMap (Nominatim)",
        "title": name[:240],
        "value": ", ".join(parts)[:160],
        "detail": (f"Directory listing ({kind}) - {address}"
                   if address else f"Directory listing ({kind})")[:320],
        "url": url,
        "source_url": url,
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE_CONTEXT,
        "kind": kind,
    }


# --------------------------------------------------------------------------
# Company registry provider: GLEIF (Global Legal Entity Identifier Index)
# --------------------------------------------------------------------------

GLEIF_LEI_RECORDS = "https://api.gleif.org/api/v1/lei-records"

# The readable name of the source. Used in the searched ledger and in
# every finding, so a reader sees the name the registry publishes under.
GLEIF_SOURCE = "GLEIF (Global LEI Index)"

# How many registry records one term may return.
GLEIF_LIMIT = 5


def _gleif_text(value) -> str:
    """A GLEIF field as plain text.

    Some of the fields are objects ("legalName" is {"name": ..., 
    "language": ...}) and some are plain strings, so both shapes are
    read the same way.
    """
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()
    return str(value or "").strip()


def _gleif_address(address: dict) -> str:
    """The address of a registry record, as one readable line."""
    lines = [str(x).strip() for x in (address.get("addressLines") or [])
             if str(x or "").strip()]
    city = str(address.get("city") or "").strip()
    postal = str(address.get("postalCode") or "").strip()
    country = str(address.get("country")
                  or address.get("country_code") or "").strip()
    bits = lines + [part for part in (city, postal, country) if part]
    return ", ".join(bits[:4])


def _gleif_name_matches(name: str, term: str) -> bool:
    """Does the legal name really contain the term that was asked for?

    The registry's own filter is loose - it matches words ANYWHERE in
    the legal name - so the record is checked here before it is allowed
    to become evidence. A record whose name does not contain the term
    is a different entity, and it is dropped.
    """
    low_name = (name or "").lower()
    words = [w for w in re.split(r"[^a-z0-9]+", (term or "").lower())
             if len(w) >= 3]
    if not words:
        return False
    for word in words:
        if _word_in(word, low_name):
            continue
        stem = singular(word).lower()
        if stem != word and _word_in(stem, low_name):
            continue
        return False
    return True


def _gleif_finding(record: dict, term: str) -> dict | None:
    """One company-registry record, as a live CONTEXT finding.

    A LEI record says that a legal entity exists, under what name, and
    where it is registered. It says NOTHING about what the entity
    charges, what it can supply or when it is free, so the finding is
    labelled live_context and no price is ever read out of one.
    """
    attributes = record.get("attributes") or {}
    entity = attributes.get("entity") or {}
    name = _gleif_text(entity.get("legalName"))
    if not name:
        return None
    if not _gleif_name_matches(name, term):
        return None
    registration = attributes.get("registration") or {}
    status = str(registration.get("status")
                 or entity.get("status") or "").strip()
    lei = str(attributes.get("lei") or record.get("id") or "").strip()
    address = entity.get("legalAddress") or {}
    where = _gleif_address(address)
    url = f"{GLEIF_LEI_RECORDS}/{lei}" if lei else GLEIF_LEI_RECORDS
    bits = []
    if where:
        bits.append(f"registered address {where}")
    if lei:
        bits.append(f"LEI {lei}")
    if status:
        bits.append(f"registration status {status}")
    detail = "; ".join(bits) or "registered legal entity"
    detail = (f"{detail}. Company registry record: it shows that the "
              "entity exists under that name and where it is registered "
              "- it is not a price, a quote, a stock level or an "
              "availability claim.")
    return {
        "provider": "gleif",
        "source": GLEIF_SOURCE,
        "title": name[:240],
        # The value is a REGISTRY STATUS, never a figure: a number here
        # would read as a price.
        "value": f"registered legal entity - {status or 'status unknown'}",
        "detail": detail[:320],
        "url": url,
        "source_url": url,
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE_CONTEXT,
        "matched_terms": [term],
    }


def _gleif_search(term: str, limit: int = GLEIF_LIMIT) -> tuple:
    """Search the registry for one term.

    Returns (rows, records_examined, came_from_cache). The count of
    records examined is kept beside the cached rows, so a cached answer
    still says how many records were looked at before it was decided.
    """
    key = f"gleif:companies:{term}:{limit}"
    hit = _cached(key)
    if hit is not None:
        return hit, _cached_examined(key), True
    url = (GLEIF_LEI_RECORDS + "?"
           + urllib.parse.urlencode({
               "filter[entity.legalName]": term,
               "page[size]": str(max(1, int(limit or GLEIF_LIMIT))),
           }))
    data = _fetch_json(url)
    records = ((data or {}).get("data") or [])
    rows: list[dict] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        finding = _gleif_finding(record, term)
        if finding:
            rows.append(finding)
    _store(key, rows)
    _store_examined(key, len(records))
    return rows, len(records), False


def gleif_companies(term: str, limit: int = GLEIF_LIMIT) -> list[dict]:
    """Company-registry records for one term.

    A registry record is DIRECTORY CONTEXT: it says that a legal entity
    exists under that name and where it is registered. It is never a
    price, a stock level, a capacity figure or a bookability claim.
    """
    rows, _examined, _cached = _gleif_search(term, limit)
    return rows


# --------------------------------------------------------------------------
# Yahoo Finance: a market quote, and only when one was asked for
# --------------------------------------------------------------------------
#
# This source answers a different question from the others. Every other
# live provider answers a question about the thing the reader is SOURCING.
# Yahoo Finance answers a question about a LISTED INSTRUMENT, and mixing
# the two would put a share price next to a supplier price and let the
# reader take one for the other.
#
# So this source is asked only when the request clearly asks for a market
# quote:
#
#   * it uses a market-quote phrase ("share price", "market cap",
#     "stock quote", "dividend yield"), or
#   * it names a ticker in an unambiguous ticker context ("$AAPL",
#     "ticker AAPL", "AAPL stock", "NASDAQ:AAPL").
#
# A request that merely says "price" or "quote" - which is most of what
# a procurement request says - is NOT a market-quote request, and this
# source is not asked at all. It is not merely asked and found empty:
# it is never asked, so no answer can be misread as a market quote.

YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_SEARCH = "https://query1.finance.yahoo.com/v1/finance/search?q={query}"
YAHOO_SOURCE = "Yahoo Finance (market data)"
YAHOO_LIMIT = 3

# The phrases that ask for a market quote. None of them is a word that
# appears in an ordinary buying request.
_YAHOO_QUOTE_PHRASES = (
    r"share price", r"stock price", r"market cap", r"market capitalis",
    r"market capitaliz", r"stock quote", r"market quote", r"equity price",
    r"share value", r"shareholder value", r"dividend yield",
    r"price to earnings", r"\bp/e\b", r"closing price",
    r"price of (?:the |its |their )?shares?",
    r"value of (?:the |its |their )?shares?",
)

# An unambiguous ticker context. The token has to be in UPPER CASE and in
# a context that only a ticker would be in.
_YAHOO_TICKER_CONTEXTS = (
    r"\$\s*([A-Z]{1,6}(?:[.\-][A-Z0-9]{1,4})?)\b",
    r"\btickers?\s*[:=]?\s*([A-Z]{1,6}(?:[.\-][A-Z0-9]{1,4})?)\b",
    r"\b([A-Z]{1,6}(?:[.\-][A-Z0-9]{1,4})?)\s+(?:stock|shares|equity)\b",
    r"\b(?:NASDAQ|NYSE|LSE|ASX|TSX)\s*[:=]\s*([A-Z0-9.]{1,8})\b",
)

# What the request asks a market about, when it asks about one.
#
# Each pattern names a MARKET subject, because the subject was found
# next to market vocabulary ("... stock", "the shares of ..."). A
# subject found only next to ordinary buying vocabulary ("the price of
# freezers") is not a market subject and is not asked about.
_YAHOO_SUBJECTS = (
    r"(?:share|stock|equity|market)\s+price\s+(?:of|for)\s+"
    r"([A-Za-z0-9][A-Za-z0-9&.\- ]{0,38})",
    r"market\s+cap(?:italisation|italization)?\s+(?:of|for)\s+"
    r"([A-Za-z0-9][A-Za-z0-9&.\- ]{0,38})",
    r"(?:price|quote|value)\s+(?:of|for)\s+the\s+shares\s+of\s+"
    r"([A-Za-z0-9][A-Za-z0-9&.\- ]{0,38})",
    r"price\s+of\s+([A-Za-z0-9][A-Za-z0-9&.\- ]{0,38}?)\s+"
    r"(?:stock|shares|equity)\b",
    r"(?:dividend\s+yield|price[ -]to[ -]earnings|p/e\s+ratio)\s+"
    r"(?:of|for)\s+([A-Za-z0-9][A-Za-z0-9&.\- ]{0,38})",
    r"(?:closing|share|stock|market)\s+price\s+(?:of|for)\s+"
    r"([A-Za-z0-9][A-Za-z0-9&.\- ]{0,38})",
    r"\b([A-Z][A-Za-z0-9&.\-]{1,28}(?:\s+[A-Z][A-Za-z0-9&.\-]{1,28})?)\s+"
    r"(?:stock|shares|equity)\b",
)

# A request that is clearly about BUYING things is not a market-quote
# request, whatever vocabulary it uses. "20 units of steel stock" is
# inventory; "the shares of Shell" is an equity. When a buying marker
# is present, only an explicit ticker or an explicit market-quote phrase
# can make this source be asked.
_YAHOO_BUYING_MARKERS = (
    r"\bsupplier\b", r"\bvendor\b", r"\bprocure\w*\b", r"\bsourc\w*\b",
    r"\bbuy\b", r"\bbuying\b", r"\border\b", r"\bordering\b",
    r"\bquote\s+from\b", r"\bquotation\b", r"\bcontract\b",
    r"\bdelivery\b", r"\bfreight\b", r"\bunits\b", r"\binventory\b",
    r"\bstock\s+level\b", r"\bwarehouse\b",
)

# Ordinary words that are never a subject, however they are phrased.
_YAHOO_STOP_SUBJECTS = {
    "the", "a", "an", "its", "their", "my", "our", "his", "her", "this",
    "that", "these", "those", "some", "any", "all", "each", "which",
    "who", "what", "when", "where", "why", "how", "is", "are", "was",
    "were", "do", "does", "did", "can", "could", "should", "would",
    "buy", "sell", "buy", "get", "find", "show", "give", "tell",
    "price", "prices", "quote", "quotes", "cost", "costs", "value",
    "market", "share", "shares", "stock", "equity", "shareholder",
    "dividend", "current", "latest", "today", "now", "me", "us",
}


def _yahoo_phrase_present(text: str) -> bool:
    low = str(text or "").lower()
    return any(re.search(pattern, low) for pattern in _YAHOO_QUOTE_PHRASES)


def _yahoo_tickers_in(text: str) -> list[str]:
    """Tickers named in an unambiguous ticker context."""
    out: list[str] = []
    for pattern in _YAHOO_TICKER_CONTEXTS:
        for match in re.finditer(pattern, str(text or "")):
            token = (match.group(1) or "").strip().upper()
            if token and token not in out:
                out.append(token)
    return out


def _yahoo_is_buying(text: str) -> bool:
    """Is this request about buying things rather than about a market?"""
    low = str(text or "").lower()
    return any(re.search(pattern, low) for pattern in _YAHOO_BUYING_MARKERS)


def _yahoo_subjects_in(text: str) -> list[str]:
    """The names of the instruments the request asks a market quote for."""
    out: list[str] = []
    for pattern in _YAHOO_SUBJECTS:
        for match in re.finditer(pattern, str(text or "")):
            name = (match.group(1) or "").strip(" \t.,;:!?'\"")
            name = re.sub(r"\s+", " ", name)
            if not name:
                continue
            if name.lower() in _YAHOO_STOP_SUBJECTS:
                continue
            if name.lower() not in [o.lower() for o in out]:
                out.append(name)
    return out


def yahoo_quote_request(text: str) -> dict:
    """What, if anything, this request asks a market quote for.

    Returns {"asked": bool, "tickers": [...], "subjects": [...]}.

    "asked" is False for an ordinary buying request. That matters: a
    procurement request says "quote" and "price" in almost every
    sentence, and neither of those is a request for a share price.

    A request DOES ask for a market quote when it names a ticker in an
    unambiguous ticker context, when it uses market vocabulary about a
    named instrument ("Apple stock", "the shares of Shell"), or when it
    uses a market-quote phrase AND names something to ask about.
    """
    body = str(text or "")
    tickers = _yahoo_tickers_in(body)
    subjects = _yahoo_subjects_in(body)
    buying = _yahoo_is_buying(body)
    # A subject found next to market vocabulary ("... stock", "the
    # shares of ...") is a MARKET subject on its own.
    #
    # UNLESS the request is plainly about buying things. In that case
    # "steel stock" is inventory and "shares of Shell" is a purchase
    # order, and a company whose name happens to contain the commodity
    # word would otherwise be shown a share price the reader never
    # asked for. So a buying request is asked ONLY about a ticker the
    # reader named explicitly.
    market_subject = bool(subjects) and not buying
    asked = bool(tickers) or market_subject
    if asked and not tickers and not subjects:
        # The phrase is there but nothing was named. There is nothing to
        # ask about, so this source has nothing to offer.
        asked = False
    return {"asked": asked, "tickers": tickers, "subjects": subjects}


def _yahoo_name_matches(name: str, published: str) -> bool:
    """Does the instrument Yahoo lists actually answer to this name?

    A name that resolves to an unrelated ticker is worse than no
    answer: the reader would be shown a share price for a company they
    never asked about. So the published name has to contain the words of
    the name that was asked for.
    """
    words = [w for w in re.split(r"[^A-Za-z0-9]+", str(name or "").lower())
             if len(w) >= 3]
    if not words:
        return False
    low = str(published or "").lower()
    for word in words:
        if word in low:
            continue
        if len(word) >= 5 and word[:-1] in low:
            continue
        return False
    return True


def _yahoo_search_symbol(name: str) -> str | None:
    """Resolve a company or instrument name to a ticker symbol.

    Only a listed instrument whose published name actually answers to
    the name that was asked for is accepted, so a name never resolves
    to an unrelated company.
    """
    url = (YAHOO_SEARCH.format(query=urllib.parse.quote(name)) + "&"
           + urllib.parse.urlencode({"quotesCount": "8", "newsCount": "0"}))
    data = _fetch_json(url)
    quotes = ((data or {}).get("quotes") or [])
    best = None
    for quote in quotes:
        if not isinstance(quote, dict):
            continue
        symbol = str(quote.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        # An EQUITY or an ETF is a listed instrument; a future is a
        # contract on something else, and a currency pair is not a
        # company at all.
        kind = str(quote.get("quoteType") or "").upper()
        if kind not in ("EQUITY", "ETF", "MUTUALFUND", "INDEX"):
            continue
        published = (str(quote.get("shortname") or "")
                     + " " + str(quote.get("longname") or ""))
        if not _yahoo_name_matches(name, published):
            continue
        if best is None or float(quote.get("score") or 0) > float(
                best.get("score") or 0):
            best = quote
    if not best:
        return None
    return str(best.get("symbol") or "").strip().upper() or None


def _yahoo_resolve_symbol(name: str) -> str | None:
    """Resolve a name the request used to the ticker Yahoo lists it under.

    A name that is ALREADY a ticker is used as it stands. A company name
    is looked up, and only a listed instrument is accepted, so a request
    about a private company does not resolve to an unrelated ticker.
    """
    text = str(name or "").strip()
    if not text:
        return None
    if re.fullmatch(r"[A-Z]{1,6}(?:[.\-][A-Z0-9]{1,4})?", text):
        return text
    try:
        return _yahoo_search_symbol(text)
    except ProviderError:
        return None


def _yahoo_quote(symbol: str) -> dict | None:
    """The live quote for one ticker symbol."""
    url = (YAHOO_CHART.format(symbol=urllib.parse.quote(symbol))
           + "?range=1d&interval=1d")
    data = _fetch_json(url)
    results = (((data or {}).get("chart") or {}).get("result") or [])
    if not results:
        return None
    meta = results[0].get("meta") or {}
    price = meta.get("regularMarketPrice")
    if price is None:
        return None
    return {
        "symbol": str(meta.get("symbol") or symbol).upper(),
        "name": str(meta.get("shortName") or meta.get("longName")
                    or symbol),
        "price": float(price),
        "currency": str(meta.get("currency") or "").upper(),
        "instrument_type": str(meta.get("instrumentType") or ""),
        "exchange": str(meta.get("fullExchangeName")
                        or meta.get("exchangeName") or ""),
        "change_percent": meta.get("regularMarketChangePercent"),
    }


def _yahoo_finding(quote: dict, asked_for: str) -> dict:
    """One market quote, as a live finding.

    A listed-market price is a real, live figure, so it is published as
    live evidence. It is also labelled for what it is: the price of a
    listed instrument, not a supplier quote for the reader's request,
    and nothing was bought, sold or paid for.
    """
    symbol = quote.get("symbol") or ""
    price = quote.get("price")
    currency = quote.get("currency") or ""
    bits = []
    if quote.get("instrument_type"):
        bits.append(str(quote["instrument_type"]).lower())
    if quote.get("exchange"):
        bits.append(str(quote["exchange"]))
    change = quote.get("change_percent")
    if isinstance(change, (int, float)):
        bits.append(f"{change:+.2f}% on the day")
    detail = (
        f"Live market quote for {quote.get('name')} ({symbol})"
        + (f" on {quote.get('exchange')}" if quote.get("exchange") else "")
        + ". This is the price of a listed instrument"
        + (f" ({', '.join(bits)})" if bits else "")
        + ". It is NOT a supplier quote for this request, and nothing was "
          "bought, sold or paid for."
    )
    url = f"https://finance.yahoo.com/quote/{urllib.parse.quote(symbol)}"
    return {
        "provider": "yahoo-finance",
        "source": YAHOO_SOURCE,
        "title": f"{quote.get('name')} ({symbol})",
        "value": f"{price} {currency}".strip(),
        "detail": detail,
        "url": url,
        "source_url": url,
        "retrieved_at": now_iso(),
        "evidence": EVIDENCE_LIVE,
        "kind": "market_quote",
        "amount": price,
        "currency": currency,
        "matched_terms": [asked_for or symbol],
        "matched_kinds": ["product"],
        "matches_product": True,
    }


def _provider_yahoo(terms, started: float) -> list[dict]:
    """Market quotes for the instruments this request named.

    The symbols were worked out from the request itself, before this
    provider was even asked, so this provider never decides on its own
    that a request was about a share price.
    """
    targets = getattr(_search_state, "quote_targets", None) or []
    if not targets:
        # Not asked. Recorded as NOT ATTEMPTED, because a source that
        # was never asked is a different fact from one that was asked
        # and held nothing.
        _remember_search("yahoo-finance", YAHOO_SOURCE, [], 0, 0,
                         "not_attempted")
        return []
    rows: list[dict] = []
    searched: list[str] = []
    reasons: list[str] = []
    failed = False
    for symbol, asked_for in targets[:YAHOO_LIMIT]:
        if _expired():
            break
        searched.append(symbol)
        try:
            quote = _yahoo_quote(symbol)
        except ProviderError as exc:
            # A 404 is a real answer from a reachable source: this
            # ticker does not exist. It is not a degradation.
            if exc.status == 404:
                continue
            failed = True
            reasons.append(f"{symbol}: {exc}")
            continue
        if not quote:
            continue
        rows.append(_yahoo_finding(quote, asked_for))
    if failed and not rows:
        _remember_search("yahoo-finance", YAHOO_SOURCE, searched, len(searched),
                         0, "failed")
        raise ProviderError("; ".join(reasons[:2]), 500)
    status = "partial" if failed else "searched"
    _remember_search("yahoo-finance", YAHOO_SOURCE, searched, len(searched),
                     len(rows), status)
    if reasons:
        return {"rows": rows, "degraded": reasons}
    return rows


def _provider_gleif(terms, started: float) -> list[dict]:
    """Company-registry context for the thing the reader is sourcing.

    The registry is asked about the PRODUCT the reader named, because a
    company whose registered legal name contains that word is a real
    entity in that trade. A PLACE is not asked about on its own: a
    registry record matched by a country name says where a company is
    registered, not that the reader's product can be had there.
    """
    kinds = terms if isinstance(terms, dict) else {
        t: "place" for t in ([terms] if isinstance(terms, str)
                             else (terms or [])) if t}
    wanted = [(str(term), str(kind)) for term, kind in kinds.items()
              if str(term or "").strip()]
    # The PRODUCT terms are what the registry is asked about; the place
    # terms are the fallback when the request named no product at all.
    products = [(t, k) for t, k in wanted if k == "product"]
    places = [(t, k) for t, k in wanted if k != "product"]
    plan = products or places
    rows: list[dict] = []
    examined = 0
    searched: list[str] = []
    fresh = False
    failed = False
    rate_limited = False
    reasons: list[str] = []
    for term, kind in plan[:3]:
        if _expired():
            break
        queries = [term]
        # A two-word product ("laboratory freezers") is also searched by
        # its head noun, because a registry name rarely carries the
        # modifier as well.
        words = [w for w in re.split(r"[^A-Za-z0-9]+", term)
                 if len(w) >= 4]
        if len(words) > 1:
            queries.append(words[-1])
        for query in queries:
            if _expired():
                break
            try:
                found, seen, cached = _gleif_search(query)
            except ProviderError as exc:
                failed = True
                if exc.status == 429:
                    rate_limited = True
                reasons.append(f"{query}: {exc}")
                continue
            if query not in searched:
                searched.append(query)
            examined += seen
            fresh = fresh or not cached
            for finding in found:
                # A copy, not the cached row itself: the cached rows are
                # shared between requests, and the "why it matched" is a
                # fact about THIS request.
                row = dict(finding)
                row["matched_terms"] = [term]
                row["matched_kinds"] = [kind]
                row["matches_product"] = (kind == "product")
                rows.append(row)
            if found:
                break
    if not searched and not failed:
        # The source was NOT asked: there was nothing it could answer.
        # It is still recorded, because a source that was never asked is
        # a different fact from a source that was asked and held nothing.
        _remember_search("gleif", GLEIF_SOURCE, [], 0, 0, "not_attempted")
        return []
    if failed and not rows:
        status = "rate_limited" if rate_limited else "failed"
        _remember_search("gleif", GLEIF_SOURCE, searched, examined,
                         len(rows), status)
        # The status is kept on the error, so a source that asked us to
        # slow down is not reported further up as a broken source.
        raise ProviderError("; ".join(reasons[:2]),
                            429 if rate_limited else 500)
    if failed:
        status = "partial"
    elif not fresh:
        status = "cached"
    else:
        status = "searched"
    _remember_search("gleif", GLEIF_SOURCE, searched, examined,
                     len(rows), status)
    if reasons:
        return {"rows": rows, "degraded": reasons}
    return rows


# --------------------------------------------------------------------------
# Turning a request into something a provider can answer
# --------------------------------------------------------------------------

# Words that look like a product but are only the shape of the request.
_NOISE_TERMS = {
    "ship", "shipping", "send", "order", "orders", "book", "booking",
    "hire", "rent", "quote", "quotes", "price", "prices", "cost", "costs",
    "best", "cheapest", "good", "quality", "top", "right", "nearest",
    "venue", "supplier", "carrier", "vendor", "options", "option",
    "recommendations", "recommendation", "details", "detail", "information",
    "info", "help", "list", "lists",
}

_MONTHS = {
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december", "spring",
    "summer", "autumn", "fall", "winter", "week", "weekend", "month",
    "year", "day", "days", "night", "morning", "afternoon", "evening",
}

_STOPWORDS = {
    "i", "we", "my", "our", "the", "a", "an", "please", "can", "you",
    "need", "needs", "want", "looking", "find", "best", "cheapest",
    "quality", "me", "us", "company", "business", "firm", "please",
    "source", "sourcing", "buy", "purchase", "order", "quote", "quotes",
    "price", "prices", "cost", "costs", "budget", "arrange", "arrangement",
    "trip", "work", "businesses", "supplier", "suppliers", "what", "which",
    "where", "when", "how", "much", "is", "are", "for", "and", "that",
    "with", "from", "into", "about", "would", "like", "help", "new",
    "current", "live", "recent", "today", "now", "please", "thanks",
}

_LEADIN = re.compile(
    r"\b(?:source|buy|purchase|order|procure|book|ship|rent|hire|find|"
    r"get|arrange|search for|look for|compare|quote for|supply|"
    r"supplies|provide|provides|need)\s+"
    r"(?:me\s+|us\s+|some\s+|the\s+|best\s+|cheapest\s+|good\s+|"
    r"quality\s+|top\s+)*", re.I)

# "who supplies freezers for a laboratory" -> the thing supplied.
_WHO_SUPPLIES = re.compile(
    r"\b(?:who|which|what)\s+(?:can\s+|should\s+|would\s+|could\s+)?"
    r"(?:supply|supplies|provide|provides|procure|sell|sells|source|"
    r"sources)\s+"
    r"(?:me\s+|us\s+|the\s+|a\s+|an\s+|some\s+|best\s+|good\s+|"
    r"quality\s+)*([A-Za-z][A-Za-z0-9'&-]{2,})", re.I)

# "a supplier of freezers", "suppliers for freezers"
_SUPPLIER_OF = re.compile(
    r"\b(?:suppliers?|vendors?|carriers?|merchants?|distributors?|"
    r"providers?)\s+(?:of|for|in)\s+"
    r"((?:[A-Za-z][A-Za-z0-9'&-]{2,}\s+){0,2}"
    r"[A-Za-z][A-Za-z0-9'&-]{2,})", re.I)

_PREP = re.compile(
    r"\b(?:from|in|to|for|of|near|around|at)\s+"
    r"([A-Za-z][A-Za-z'&-]{2,}(?:\s+[A-Z][A-Za-z'&-]+)*)")

_QUOTED = re.compile(r"[\"“']([^\"”']{3,60})[\"”']")


def candidate_terms(text: str) -> list[str]:
    """The nouns worth asking a live source about.

    A specialist brief is a sentence in the owner's own words, so the
    terms are read out of it: the thing after a preposition ("marbles from
    Italy"), a quoted phrase, and a capitalised name. Stop words are
    removed so "the best price" never becomes a search term.
    """
    return list(term_terms(text).keys())


def term_terms(text: str) -> dict:
    """The search terms, each marked as a PRODUCT or a PLACE.

    The distinction matters for relevance. A published notice that names
    the PRODUCT the reader asked about is evidence about their request. A
    notice that names only the PLACE is evidence about a different thing
    that happens to be nearby - "a contract in London" is not evidence
    about marble for a hotel in London. So the terms carry their kind, and
    a place-only match is ranked below a product match rather than being
    dropped: the reader may still want to know what was published there.

    The order is meaningful: the product term comes first, because it is
    what the sources are asked about first.
    """
    text = (text or "").strip()
    if not text:
        return {}
    terms: dict[str, str] = {}

    def add(term: str, kind: str = "place") -> None:
        term = term.strip(" .,;:'\"")
        # A leading article is never part of the thing being sought.
        term = re.sub(r"^(?:the|a|an|some|any)\s+", "", term, flags=re.I)
        term = term.strip(" .,;:'\"")
        if len(term) < 3:
            return
        lowered = term.lower()
        if lowered in _STOPWORDS or lowered in _MONTHS:
            return
        if lowered in _NOISE_TERMS:
            return
        # "500 kg", "20 tonnes" - a quantity is not a search term.
        if re.match(r"^[\d.,]+\s*[A-Za-z]{0,4}$", term):
            return
        if not any(ch.isalpha() for ch in term):
            return
        if term in terms:
            # A term already known as a place stays a place; a product
            # finding wins, because it is the stronger signal.
            if kind == "product":
                terms[term] = "product"
            return
        terms[term] = kind

    for match in _QUOTED.findall(text):
        add(match, "product")
    for pattern in (_WHO_SUPPLIES, _SUPPLIER_OF):
        for match in pattern.findall(text):
            add(match, "product")
    # The thing itself, read straight after the request verb: "source
    # marbles from Italy" -> "marbles". Without this the only term left
    # is the place, and the live sources are asked about the country
    # instead of the product.
    lead = _LEADIN.search(text)
    if lead:
        tail = text[lead.end():]
        product = re.split(
            r"\b(?:from|in|to|for|of|near|around|at|with|and|who|that)\b",
            tail, maxsplit=1)[0]
        add(product.strip(), "product")
    for match in _PREP.findall(text):
        add(match.split()[0], "place")
    stripped = _LEADIN.sub("", text)
    for chunk in re.split(r"[.;,!?\n]", stripped):
        words = chunk.split()
        for index, word in enumerate(words):
            cleaned = word.strip(".,;:!?'\"")
            if not cleaned or not cleaned[0].isupper():
                continue
            if index == 0 and chunk is stripped.split(".")[0]:
                # A capitalised first word is usually just the sentence
                # starting, unless it is a proper name of two words.
                if len(words) == 1:
                    continue
            if cleaned.lower() in _STOPWORDS:
                continue
            add(cleaned, "place")
    return dict(list(terms.items())[:4])


# Which capabilities each provider can speak to. A provider is only asked
# when the request actually needs what it knows.
_PROCUREMENT_CAPS = {"procurement", "sourcing", "shopping", "operations"}
_VENUE_CAPS = {"venue", "events", "travel", "accommodation"}
_FINANCE_CAPS = {"finance", "budget"}
_ENTITY_CAPS = {"supplier", "carrier", "sourcing", "procurement", "shopping",
                "operations", "marketing", "sales", "education",
                "transport", "travel", "accommodation", "venue", "events",
                "finance", "budget"}

# The requests a COMPANY REGISTRY can speak to. A LEI record answers
# "is there a legal entity under that name, and where is it
# registered" - which is what a reader asking about a supplier, a
# vendor or a carrier needs. It is never asked about a price.
_COMPANY_CAPS = {"supplier", "carrier", "sourcing", "procurement",
                 "shopping", "operations"}

# The capabilities a provider's findings are relevant to. The orchestrator
# uses this to attach each finding to the section it actually backs.
PROVIDER_CAPABILITIES = {
    "wikipedia": {"travel", "transport", "accommodation", "venue", "events",
                  "supplier", "carrier", "procurement", "sourcing",
                  "shopping", "operations", "marketing", "sales", "education",
                  "finance", "budget"},
    "wikidata": {"supplier", "carrier", "procurement", "sourcing", "shopping",
                 "operations", "marketing", "sales", "transport"},
    "contracts-finder": _PROCUREMENT_CAPS,
    "find-tender": _PROCUREMENT_CAPS,
    "nominatim": {"venue", "events", "travel", "accommodation", "supplier",
                  "operations"},
    "gleif": _COMPANY_CAPS,
    "open-meteo": {"travel", "transport", "accommodation", "venue", "events"},
    "frankfurter": {"finance", "budget"},
    # A market quote is only relevant to a request that asked for one,
    # so these capabilities are a NORMALISER, not a trigger: the
    # request itself has to name a ticker or ask for a market price.
    #
    # They are deliberately finance-only. A market quote must never be
    # attached to a BUYING section, where it would read as a supplier
    # price for the thing being bought.
    "yahoo-finance": {"finance", "budget"},
}


def providers_for(capabilities) -> list[str]:
    """Which live providers are worth asking for these capabilities.

    The routing is by what the request needs:

        procurement / sourcing / shopping / operations
            -> Contracts Finder and Find a Tender (real published notices)
        venue / events / travel / accommodation
            -> Nominatim (directory evidence) and the weather providers
        finance / budget
            -> the live reference rates
        supplier / carrier entity lookups
            -> Wikipedia and Wikidata
        supplier / vendor / company lookups
            -> GLEIF, the company registry

    Wikipedia is asked for every request: it is the cheapest entity lookup
    and it answers the widest range of briefs.
    """
    caps = {str(c).lower() for c in (capabilities or [])}
    chosen = ["wikipedia"]
    if caps & _PROCUREMENT_CAPS:
        chosen += ["contracts-finder", "find-tender"]
    if caps & _VENUE_CAPS:
        chosen += ["nominatim", "weather"]
    if caps & _FINANCE_CAPS:
        chosen.append("fx")
    if caps & _ENTITY_CAPS:
        chosen.append("wikidata")
    if caps & _COMPANY_CAPS:
        # The company registry: real legal entities, with the name and
        # the address they are registered at.
        chosen.append("gleif")
    # Keep the order stable and free of duplicates.
    seen = set()
    ordered = []
    for name in chosen:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


# --------------------------------------------------------------------------
# Running the providers
# --------------------------------------------------------------------------


def _provider_weather(terms: list[str], started: float) -> list[dict]:
    """Place resolution plus a real current reading."""
    rows: list[dict] = []
    for term in terms:
        if _expired():
            break
        place = open_meteo_place(term)
        if not place:
            continue
        rows.append(place)
        try:
            latitude = float(str(place["value"]).split(",")[0])
            longitude = float(str(place["value"]).split(",")[1])
        except (ValueError, IndexError):
            break
        weather = open_meteo_weather(latitude, longitude)
        if weather:
            rows.append(weather)
        break
    return rows


def _provider_wikidata(terms: list[str], started: float) -> list[dict]:
    place = ""
    for term in terms[1:]:
        if term[:1].isupper():
            place = term
            break
    for term in terms:
        if _expired():
            break
        company = wikidata_entity(term, place)
        if company:
            return [company]
    return []


def _edit_distance(a: str, b: str) -> int:
    """How many single-character edits turn one word into another."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1,
                               previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]



def _common_prefix(a: str, b: str) -> int:
    """How many leading characters two words share."""
    count = 0
    for x, y in zip(a, b):
        if x != y:
            break
        count += 1
    return count


# Words that say an article is about a PLACE. The check is kept apart
# from the Wikidata set because a title like "Capital Group" contains
# a place word without being about a place.
_WIKI_PLACE_WORDS = tuple(_PLACE_WORDS) + (
    "capital", "prefecture", "island", "kingdom", "republic", "emirate",
    "canton",
)


def _wikipedia_place_article(row: dict) -> bool:
    """True when the article is about a PLACE rather than about a thing.

    A reader who asked for a product must not be handed the article
    about the town that happens to share the name. "Marbel" is the
    former name of a Philippine city and Wikipedia redirects there
    faithfully; the redirect is correct and the answer is still wrong.
    """
    hay = (f"{row.get('title') or ''} {row.get('detail') or ''}").lower()
    for word in _WIKI_PLACE_WORDS:
        if re.search(rf"\b{re.escape(word)}\b", hay):
            return True
    return False


def _title_score(title: str, term: str, wanted: str) -> int:
    """How well an article title answers the term that was asked about.

    The HEAD of the title is what is compared - "Marble (toy)" is the
    toy, not the rock - and a title that merely STARTS with the
    wanted word is not a better answer than the word itself:
    "Marbella" starts with "marbel", but it is a Spanish resort, not
    the stone the reader asked for.
    """
    full = (title or "").strip().lower()
    head = full.split("(")[0].split(",")[0].strip()
    term_low = (term or "").strip().lower()
    want_low = (wanted or "").strip().lower()
    if not head or not want_low:
        return 0
    if head == want_low:
        score = 100
    elif head == term_low:
        score = 95
    elif _one_edit_apart(head, want_low):
        score = 60
    elif _one_edit_apart(head, term_low):
        score = 55
    elif (want_low.startswith(head) and len(want_low) - len(head) <= 2
          and len(head) >= 4):
        score = 45
    elif head.startswith(want_low) and len(head) - len(want_low) <= 2:
        score = 40
    else:
        score = 0
    if score and head != full:
        # A QUALIFIER means a different sense: "Marble (toy)" is the
        # toy, not the rock, even though the words match.
        score -= 30
    return max(score, 0)


def wikipedia_search_pages(query: str, limit: int = 10) -> list[dict]:
    """The raw Wikipedia title search, without fetching any article."""
    key = f"wiki:pages:{query}:{limit}"
    hit = _cached(key)
    if hit is not None:
        return hit
    url = ("https://en.wikipedia.org/w/rest.php/v1/search/title?q="
           f"{urllib.parse.quote(query)}&limit={limit}")
    try:
        data = _fetch_json(url)
    except ProviderError as exc:
        if exc.status == 404:
            _store(key, [])
            return []
        raise
    pages = list(((data or {}).get("pages") or []))
    out = [{"title": str(p.get("title") or ""),
            "description": str(p.get("description") or "")}
           for p in pages if p.get("title")]
    _store(key, out)
    return out


def wikipedia_subject(term: str, kind: str = "place",
                      failures: list | None = None) -> tuple:
    """The Wikipedia article that is actually about the term.

    Two ways to be wrong here, and both produce a real, citable
    article about the wrong thing. A name can REDIRECT elsewhere -
    "marbel" is the former name of a Philippine city - and a search
    can rank a different subject first. So the article is checked
    against the kind of thing that was asked for, and when the
    redirected article is about something else the ORIGINAL spelling
    is searched instead of the singular, because the singular of a
    misspelled plural is often a real word about something else.
    """
    failures = failures if failures is not None else []
    wanted = singular(term)
    canonical = None
    try:
        canonical = wikipedia_summary(wanted)
    except ProviderError as exc:
        # A source that failed is reported, not quietly turned into
        # "there is no article".
        failures.append(f"{term}: {exc}")
        canonical = None
    if canonical and not (kind == "product"
                           and _wikipedia_place_article(canonical)):
        return canonical, ""
    reason = ("the article this name redirects to is about a place, "
              "not about the product asked for" if canonical
              else "there is no article with that name")
    try:
        pages = wikipedia_search_pages(term, limit=10)
    except ProviderError as exc:
        failures.append(f"{term}: {exc}")
        pages = []
    best = None
    best_score = 0
    for page in pages:
        title = str(page.get("title") or "")
        if "disambiguation" in title.lower():
            continue
        if kind == "product" and _wikipedia_place_article(
                {"title": title, "detail": page.get("description") or ""}):
            continue
        score = _title_score(title, term, wanted)
        if score > best_score:
            best, best_score = page, score
    if best is None:
        return None, reason
    try:
        row = wikipedia_summary(best["title"])
    except ProviderError as exc:
        failures.append(f"{best['title']}: {exc}")
        return None, reason
    if not row:
        return None, reason
    return row, ""


def _provider_wikipedia(terms, started: float) -> list[dict]:
    rows: list[dict] = []
    failures: list[str] = []
    asked = 0
    kinds = terms if isinstance(terms, dict) else {
        t: "place" for t in ([terms] if isinstance(terms, str)
                             else (terms or [])) if t}
    # A phrase like "laboratory freezers" has no article of its own, so
    # its words are looked up too - otherwise the source is asked a
    # question it cannot answer and reports nothing.
    lookups: list[tuple] = []
    for term, kind in kinds.items():
        lookups.append((term, kind))
        words = [w for w in re.split(r"[^A-Za-z0-9'-]+", term) if len(w) >= 3]
        if len(words) > 1:
            lookups.extend((w, kind) for w in words)
    for term, kind in lookups:
        if asked >= 2 or _expired():
            break
        row = None
        try:
            row, _reason = wikipedia_subject(term, kind, failures)
        except ProviderError as exc:
            failures.append(f"{term}: {exc}")
        if row:
            # The article was retrieved FOR this term, so the terms that
            # led to it are recorded: a reader can see what it answers.
            row["matched_terms"] = [term]
            row["matched_kinds"] = [kind]
            row["matches_product"] = (kind == "product")
            rows.append(row)
            asked += 1
    if not rows and failures:
        raise ProviderError("; ".join(failures[:2]))
    if failures:
        return {"rows": rows, "degraded": failures}
    return rows

def _provider_contracts_finder(terms, started: float) -> list[dict]:
    """Real published notices from UK Contracts Finder.

    The terms are passed with their kinds, because the endpoint ignores a
    keyword and the relevance check is what decides what is evidence.
    """
    if _expired():
        return []
    return contracts_finder_notices(terms, limit=2)


def _provider_find_tender(terms, started: float) -> list[dict]:
    """Real published notices from Find a Tender."""
    if _expired():
        return []
    return find_tender_notices(terms, limit=2)


def _provider_nominatim(terms: list[str], started: float,
                        capabilities) -> list[dict]:
    kind = "venue"
    caps = {str(c).lower() for c in (capabilities or [])}
    if caps & {"supplier", "procurement", "sourcing", "shopping",
               "operations"}:
        kind = "supplier"
    rows: list[dict] = []
    for term in terms:
        if _expired():
            break
        places = nominatim_places(term, kind=kind, limit=3)
        if places:
            rows.extend(places)
            break
    return rows


def _provider_fx(currency: str, started: float) -> list[dict]:
    if _expired():
        return []
    rates = frankfurter_rates(currency or "GBP")
    return [rates] if rates else []


def _term_list(terms) -> list[str]:
    """The term keys, in order, whether terms is a map or a list."""
    if isinstance(terms, dict):
        return list(terms.keys())
    return list(terms or [])


# The readable name of each source. Used when a source is recorded in
# the searched ledger, so the reader sees the same name the source
# publishes under rather than its internal key.
_SOURCE_NAMES = {
    "wikipedia": "Wikipedia",
    "wikidata": "Wikidata",
    "weather": "Open-Meteo",
    "nominatim": "OpenStreetMap (Nominatim)",
    "contracts-finder": "UK Contracts Finder",
    "find-tender": "Find a Tender",
    "fx": "Frankfurter (ECB reference rates)",
    "gleif": GLEIF_SOURCE,
    "yahoo-finance": YAHOO_SOURCE,
}


_PROVIDER_RUNNERS = {
    "wikipedia": lambda terms, started, caps, currency: _provider_wikipedia(
        terms, started),
    "wikidata": lambda terms, started, caps, currency: _provider_wikidata(
        _term_list(terms), started),
    "weather": lambda terms, started, caps, currency: _provider_weather(
        _term_list(terms), started),
    "nominatim": lambda terms, started, caps, currency: _provider_nominatim(
        _term_list(terms), started, caps),
    "contracts-finder": lambda terms, started, caps, currency:
        _provider_contracts_finder(terms, started),
    "find-tender": lambda terms, started, caps, currency:
        _provider_find_tender(terms, started),
    "fx": lambda terms, started, caps, currency: _provider_fx(
        currency, started),
    "gleif": lambda terms, started, caps, currency: _provider_gleif(
        terms, started),
    "yahoo-finance": lambda terms, started, caps, currency:
        _provider_yahoo(terms, started),
}


def enrich(capabilities, text: str, currency: str = "GBP") -> dict:
    """Ask the live providers for facts about this request.

    Returns a provenance block:

        {
          "basis": "live" | "live_with_demonstration_prices"
                    | "synthetic_demonstration",
          "live": bool,
          "findings": [ {provider, source, source_url, url, title, value,
                         detail, retrieved_at, evidence}, ... ],
          "sources": [ {name, url, retrieved_at}, ... ],
          "degraded": [ {provider, reason}, ... ],
          "partial": bool,
          "evidence_classes": { ... },
          "notice": str,
          "demo_notice": str | None,
        }

    A provider that was attempted and could not answer is reported in
    `degraded` and marks the block `partial`. It is never quietly left
    out, and it is never presented as a complete answer.
    """
    if not ENABLED:
        return synthetic_block("Live providers are switched off on this install.")

    started = time.time()
    # The budget is a hard ceiling on the whole live lookup, because
    # this work happens on the request path.
    _set_deadline(started + BUDGET_SECONDS)
    _new_ledger()
    terms = term_terms(text)
    findings: list[dict] = []
    degraded: list[dict] = []
    providers = providers_for(capabilities)

    # Yahoo Finance is asked ONLY when the request itself asks for a
    # market quote. An ordinary buying request says "price" and "quote"
    # in nearly every sentence, so a capability-driven trigger would put
    # a share price next to a supplier price. The trigger here is the
    # request's own words.
    quote_request = yahoo_quote_request(text)
    targets: list[tuple[str, str]] = []
    if quote_request.get("asked"):
        for ticker in quote_request.get("tickers") or []:
            targets.append((ticker, ticker))
        for subject in quote_request.get("subjects") or []:
            symbol = _yahoo_resolve_symbol(subject)
            if symbol and all(symbol != t for t, _ in targets):
                targets.append((symbol, subject))
        if targets:
            providers = list(providers) + ["yahoo-finance"]
    # The targets are carried on the request state, because the provider
    # runs on its own thread and must not re-read the request text.
    _search_state.quote_targets = targets

    try:
        return _run_providers(providers, terms, capabilities, currency,
                              started, findings, degraded)
    finally:
        _clear_deadline()


def _run_providers(providers, terms, capabilities, currency, started,
                   findings, degraded):
    """Ask every source, at the same time, under its own budget.

    The sources are asked CONCURRENTLY. A source that has to walk a
    published feed takes seconds, and a source that answers in a
    fraction of a second should not have to wait behind it. Asking them
    in sequence meant the slowest source could use up the whole request
    budget and leave the sources after it never asked - and a source
    that was never asked is not the same as a source that held nothing,
    so the answer was wrong as well as slow.

    Each source still gets its OWN ceiling, so one source that runs away
    cannot hold the whole request up, and the whole request still has a
    hard deadline on top of that.
    """
    wanted: list[tuple[str, object]] = []
    for provider in providers:
        runner = _PROVIDER_RUNNERS.get(provider)
        if runner is None:
            continue
        if _expired():
            degraded.append({
                "provider": provider,
                "reason": ("not attempted: the live-lookup budget was used "
                           "up before this source was reached"),
            })
            # The source was NOT asked. It is still recorded, because a
            # source that was never asked is a different fact from a
            # source that was asked and held nothing.
            _remember_search(provider, _SOURCE_NAMES.get(provider, provider),
                             [], 0, 0, "not_attempted")
            continue
        # A source that recently rate limited us is not asked again
        # until its cool-down expires: the degradation is reported
        # honestly and the block is not made worse.
        cooling = _failure_cooldown(provider)
        if cooling:
            degraded.append({
                "provider": provider,
                "reason": (f"not attempted: this source is backing off after "
                           f"an earlier request was rate limited ({cooling})"),
            })
            # Recorded as NOT ATTEMPTED. Reporting it as a source that
            # was searched and failed would be false: this request never
            # asked it, and the earlier rate limit is not this
            # request's failure to answer.
            _remember_search(provider, _SOURCE_NAMES.get(provider, provider),
                             [], 0, 0, "not_attempted")
            continue
        wanted.append((provider, runner))

    if wanted:
        request_deadline = getattr(_deadline, "when", 0.0)
        ledger = _ledger()
        quote_targets = getattr(_search_state, "quote_targets", None) or []
        outcomes: dict[str, tuple[list, list[str]]] = {}

        def _ask(provider, runner):
            """Ask one source, under its own ceiling."""
            # The deadline is thread-local, so each source sets its own
            # in its own thread: one source's ceiling never shortens
            # another's, and the request ceiling still applies to all.
            _set_deadline(request_deadline)
            _set_provider_deadline(time.time() + PROVIDER_BUDGET_SECONDS)
            # The search ledger is request-scoped, so a source running
            # in its own thread records into THIS request's ledger.
            _search_state.ledger = ledger
            # The quote targets travel with the request, so the
            # provider thread knows what it was asked for.
            _search_state.quote_targets = quote_targets
            try:
                outcome = runner(terms, started, capabilities, currency)
            except ProviderError as exc:
                reason = _failure_reason(exc)
                _record_failure(provider, reason)
                return provider, [], [reason]
            except Exception as exc:  # pragma: no cover - defensive
                _record_failure(provider, f"unexpected error: {exc}")
                return provider, [], [f"unexpected error: {exc}"]
            finally:
                _clear_provider_deadline()
                _clear_deadline()
            if isinstance(outcome, dict):
                rows = outcome.get("rows") or []
                reasons = [str(r) for r in (outcome.get("degraded") or [])]
                return provider, rows, reasons
            return provider, outcome or [], []

        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(len(wanted), 8)) as pool:
            futures = [pool.submit(_ask, provider, runner)
                       for provider, runner in wanted]
            for future in concurrent.futures.as_completed(futures):
                try:
                    provider, rows, reasons = future.result()
                except Exception as exc:  # pragma: no cover - defensive
                    degraded.append({"provider": "unknown",
                                     "reason": f"unexpected error: {exc}"})
                    continue
                outcomes[provider] = (rows, reasons)

        # The findings come back in the order the sources were ASKED, so
        # the answer is the same shape on every run.
        for provider, _runner in wanted:
            rows, reasons = outcomes.get(provider, ([], []))
            for reason in reasons:
                degraded.append({"provider": provider, "reason": reason,
                                 "partial": True})
            for row in rows:
                row.setdefault("evidence", EVIDENCE_LIVE_CONTEXT)
                row.setdefault("retrieved_at", now_iso())
                row.setdefault("url", row.get("source_url") or "")
                row.setdefault("source_url", row.get("url") or "")
                # The capabilities a finding is relevant to come from the
                # provider that PRODUCED it, not from the runner key: the
                # weather runner and the fx runner publish rows under their
                # own provider names.
                producer = str(row.get("provider") or provider).strip()
                row["capabilities"] = sorted(
                    PROVIDER_CAPABILITIES.get(producer)
                    or PROVIDER_CAPABILITIES.get(provider) or set())
                findings.append(row)

    if not findings:
        reason = "No live source answered this request in time."
        if degraded:
            names = ", ".join(
                f"{d['provider']} ({d['reason']})" for d in degraded)
            reason = (f"No live source answered this request. These sources "
                      f"did not answer: {names}.")
        block = synthetic_block(reason)
        block["degraded"] = degraded
        block["partial"] = bool(degraded)
        block["evidence_classes"] = dict(EVIDENCE_CLASSES)
        block["searched"] = searches()
        block["elapsed_ms"] = int((time.time() - started) * 1000)
        return block

    sources = []
    seen = set()
    for row in findings:
        name = row.get("source") or row.get("provider")
        url = row.get("url") or row.get("source_url") or ""
        if (name, url) in seen:
            continue
        seen.add((name, url))
        sources.append({
            "name": name,
            "url": url,
            "retrieved_at": row.get("retrieved_at"),
        })

    return {
        "basis": BASIS_LIVE_PRICES,
        "live": True,
        "findings": findings,
        "sources": sources,
        "degraded": degraded,
        "partial": bool(degraded),
        "evidence_classes": dict(EVIDENCE_CLASSES),
        "notice": LIVE_NOTICE,
        "demo_notice": DEMO_PRICE_NOTICE,
        # What each source was asked, and what it held. A source that
        # was searched and held nothing relevant is named here, so a
        # reader can tell "nothing published about that" from "we never
        # looked".
        "searched": searches(),
        "elapsed_ms": int((time.time() - started) * 1000),
    }


def synthetic_block(reason: str = "") -> dict:
    """The honest answer when nothing live is available."""
    return {
        "basis": BASIS_SYNTHETIC,
        "live": False,
        "findings": [],
        "sources": [],
        "degraded": [],
        "partial": False,
        "evidence_classes": dict(EVIDENCE_CLASSES),
        # What was searched and what it held. Even a degraded answer
        # says which sources were reached, so an empty result is never
        # mistaken for a source that was never asked.
        "searched": searches(),
        "notice": (reason or
                   "This answer comes from the local demonstration dataset."),
        "demo_notice": DEMO_PRICE_NOTICE,
    }


def catalogue() -> list[dict]:
    """What live sources this install can reach. Published by the API so a
    reader can see where live facts could come from."""
    return [
        {
            "id": "wikipedia",
            "name": "Wikipedia",
            "covers": ["entity facts", "suppliers", "carriers", "venues",
                       "destinations"],
            "key_required": False,
            "url": "https://en.wikipedia.org",
            "evidence_classes": [EVIDENCE_LIVE_CONTEXT],
        },
        {
            "id": "wikidata",
            "name": "Wikidata",
            "covers": ["company facts", "official website", "headquarters"],
            "key_required": False,
            "url": "https://www.wikidata.org",
            "evidence_classes": [EVIDENCE_LIVE_CONTEXT],
        },
        {
            "id": "open-meteo",
            "name": "Open-Meteo",
            "covers": ["live current weather", "place resolution"],
            "key_required": False,
            "url": "https://open-meteo.com",
            "evidence_classes": [EVIDENCE_LIVE, EVIDENCE_LIVE_CONTEXT],
        },
        {
            "id": "frankfurter",
            "name": "Frankfurter (ECB reference rates)",
            "covers": ["live currency reference rates"],
            "key_required": False,
            "url": "https://frankfurter.app",
            "evidence_classes": [EVIDENCE_LIVE],
        },
        {
            "id": "contracts-finder",
            "name": "UK Contracts Finder (OCDS)",
            "covers": ["published procurement notices", "published contract "
                       "values", "buyers", "awarded suppliers"],
            "key_required": False,
            "url": CONTRACTS_FINDER_SEARCH,
            "evidence_classes": [EVIDENCE_LIVE],
        },
        {
            "id": "find-tender",
            "name": "Find a Tender (OCDS)",
            "covers": ["published procurement notices", "published contract "
                       "values", "buyers", "awarded suppliers"],
            "key_required": False,
            "url": FIND_TENDER_PACKAGES,
            "evidence_classes": [EVIDENCE_LIVE],
        },
        {
            "id": "nominatim",
            "name": "OpenStreetMap (Nominatim)",
            "covers": ["venue directory listings", "supplier directory "
                       "listings", "office directory listings"],
            "key_required": False,
            "url": NOMINATIM_SEARCH,
            "evidence_classes": [EVIDENCE_LIVE_CONTEXT],
        },
        {
            "id": "gleif",
            "name": GLEIF_SOURCE,
            "covers": ["company registry records", "legal entity names",
                       "registered addresses", "registration status"],
            "key_required": False,
            "url": GLEIF_LEI_RECORDS,
            # A registry record says that an entity EXISTS and where it
            # is registered. It is never a price, so it is never
            # published as a live price source.
            "evidence_classes": [EVIDENCE_LIVE_CONTEXT],
        },
        {
            "id": "yahoo-finance",
            "name": YAHOO_SOURCE,
            "covers": ["live market quotes for listed instruments",
                       "share prices", "market capitalisation"],
            "key_required": False,
            "url": "https://finance.yahoo.com",
            # A market quote IS a live price, but it is the price of a
            # LISTED INSTRUMENT and never a supplier quote for the
            # reader's request. It is asked for only when the request
            # asks for a market quote.
            "evidence_classes": [EVIDENCE_LIVE],
        },
    ]
