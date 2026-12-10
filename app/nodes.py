"""HyperCycle node factories: the user's own AIM-backed compute.

Mosaic keeps a registry of the user's nodes - the HyperCycle node managers
the user has configured - and exposes it to add-ons through the
`nodes:read` permission (addonAPI.nodes.list() and
addonAPI.nodes.getSavedAims()). This module is the Concierge's side of
that integration.

WHAT THE CONCIERGE DOES WITH A NODE
-----------------------------------
It DISCOVERS what a node can do, and it prices it. It does not execute
node work by itself: a paid AIM call is signed and settled by Mosaic's own
node bridge, with Mosaic's payment approval in front of it. So the
Concierge's job is to turn a request into a node-backed specialist the
user can see, price and approve - and to be honest when a node is down.

NODE-BACKED WORK IS A PAID CAPABILITY
-------------------------------------
A node call can cost money. Node-backed specialists are therefore quoted
on their own line and gated behind an approval - nothing that would spend
the user's money happens without them saying yes. During the launch
nothing is charged, so every account can use node-backed specialists; the
capability is not withdrawn, only not billed.

NO CREDENTIAL IS EVER STORED OR PUBLISHED
-----------------------------------------
The Mosaic node registry carries a licence key. It is stripped on the way
in and never written to the database, the API or the renderer. What is
stored is the address, the display name and the capabilities that came
back from a probe.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from . import config, db, intent

# The fields the Concierge accepts from a node descriptor. Anything else
# is dropped rather than trusted.
ALLOWED_FIELDS = ("id", "name", "apiHost", "apiPort", "isActive",
                  "hasAdminPanel")

# The fields the Concierge accepts from an AIM descriptor - the metadata
# that says what a slot can do, what it costs and what it is called. The
# endpoint URIs are kept too: they are the ACTIONS a slot offers, and
# discovery matches on them.
AIM_ALLOWED_FIELDS = ("slot", "index", "name", "label", "title",
                      "description", "capabilities", "tags", "features",
                      "actions", "action_paths", "endpoints", "uri",
                      "uri_cost", "cost", "manifest")

# The fields kept from inside an AIM manifest. Mosaic 0.1.14 files an
# AIM's identity, its endpoints and their documentation under
# `aim.manifest.*`, so the CONTAINER is allowed through and normalised
# from inside it - the allowlist is never widened to the whole node.
MANIFEST_ALLOWED_FIELDS = ("name", "short_name", "description", "endpoints",
                           "capabilities", "tags", "features", "uri_cost",
                           "cost", "slot", "index")

# The fields kept from one endpoint inside a manifest.
ENDPOINT_ALLOWED_FIELDS = ("uri", "path", "action", "methods",
                           "documentation", "description")

# A key that looks like a credential is never stored, even if it arrives
# under an unexpected name.
_SECRET_KEY = re.compile(r"licen|secret|token|password|credential|apikey|api_key",
                         re.I)

# A VALUE that looks like a credential is never stored either, whatever
# key it arrived under.
_SECRET_VALUE = re.compile(r"licen|secret|password|credential|api[_-]?key|"
                            r"bearer\s|private[_-]?key", re.I)

# A credential that is ASSIGNED in free text is never kept. The WORD
# alone is not enough: a node whose manifest talks about licences or
# tokens is legitimate, so only an assignment is stripped.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(api[_-]?key|secret|token|password|credential|private[_-]?key)\s*[:=]\s*\S+",
    re.I)


def sanitize_node(raw: dict) -> dict:
    """Reduce a node descriptor to the fields that are safe to keep."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key in ALLOWED_FIELDS:
        value = raw.get(key)
        if value is None:
            continue
        if key == "id":
            if isinstance(value, str) and value.strip():
                out["id"] = value.strip()[:120]
            continue
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = value
        elif isinstance(value, str):
            out[key] = value.strip()[:200]
    # Belt and braces: drop anything credential-shaped that slipped
    # through under a name that is not in ALLOWED_FIELDS.
    for key in list(raw.keys()):
        if key in out:
            continue
        if _SECRET_KEY.search(str(key)):
            continue
    if not out.get("id"):
        return {}
    return out


def _actions_from_aim(aim: dict) -> list[str]:
    """The action paths one AIM descriptor offers.

    These are the endpoints the slot answers on. They are kept as
    reported (lower-cased, credential-shaped values dropped) because
    discovery matches a request against what a slot can DO, and a
    capability tag alone does not say that.
    """
    actions: list[str] = []
    for key in ("actions", "action_paths", "endpoints", "uri"):
        value = aim.get(key)
        paths: list = []
        if isinstance(value, dict):
            paths = list(value.keys())
        elif isinstance(value, list):
            paths = value
        elif isinstance(value, str):
            paths = [value]
        for path in paths:
            if isinstance(path, dict):
                path = path.get("uri") or path.get("path") or path.get("action")
            if not isinstance(path, str):
                continue
            text = path.strip()
            if not text or _SECRET_VALUE.search(text):
                continue
            if text not in actions:
                actions.append(text[:200])
    return actions[:24]


def _action_slug(action: str) -> str:
    """The capability-shaped name of one action path.

    A slot that advertises no capability tag is still matched by what it
    does: `/sourcing/search` becomes `sourcing_search`.
    """
    return re.sub(r"[^a-z0-9]+", "_", str(action).lower()).strip("_")[:60]


def _manifest_view(aim: dict) -> dict:
    """The AIM manifest, normalised from inside the container.

    Mosaic 0.1.14 files an AIM's identity, its actions and its
    documentation under `aim.manifest.*`; the AIM's own top level is
    nearly empty. The CONTAINER is allowed through and normalised from
    INSIDE it - never by widening the allowlist to the whole node, and
    never by keeping a field the manifest does not publish.

    Only the fields below are read, so a credential that arrives under
    any other name inside the manifest is dropped with the rest of it.
    """
    raw = aim.get("manifest")
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key in MANIFEST_ALLOWED_FIELDS:
        value = raw.get(key)
        if value is None:
            continue
        if key == "endpoints":
            endpoints: list[dict] = []
            if isinstance(value, list):
                for item in value:
                    if not isinstance(item, dict):
                        continue
                    ep: dict = {}
                    for field in ENDPOINT_ALLOWED_FIELDS:
                        got = item.get(field)
                        if got is None:
                            continue
                        if isinstance(got, str):
                            if field in ("uri", "path", "action"):
                                # An action path is credential-shaped when
                                # it carries an assignment, and also when
                                # the PATH ITSELF is named after a secret
                                # (a `/secret/...` route). Such a route is
                                # dropped whole, so the stored manifest
                                # never carries it either.
                                if _CREDENTIAL_ASSIGNMENT.search(got):
                                    continue
                                if _SECRET_VALUE.search(got):
                                    continue
                            elif _CREDENTIAL_ASSIGNMENT.search(got):
                                continue
                            ep[field] = got.strip()[:400]
                        elif isinstance(got, list):
                            ep[field] = [str(v)[:80] for v in got][:12]
                        elif isinstance(got, (int, float)) \
                                and not isinstance(got, bool):
                            ep[field] = got
                    if ep.get("uri") or ep.get("path") or ep.get("action"):
                        endpoints.append(ep)
            if endpoints:
                out["endpoints"] = endpoints[:24]
        elif key in ("capabilities", "tags", "features"):
            caps: list[str] = []
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, str) and item.strip():
                        caps.append(item.strip()[:60])
                    elif isinstance(item, dict):
                        name = (item.get("name") or item.get("id")
                                or item.get("label"))
                        if isinstance(name, str) and name.strip():
                            caps.append(name.strip()[:60])
            elif isinstance(value, str):
                caps = [c.strip()[:60] for c in value.split(",") if c.strip()]
            if caps:
                out[key] = caps[:12]
        elif key in ("uri_cost", "cost"):
            out[key] = value
        elif isinstance(value, str):
            if _CREDENTIAL_ASSIGNMENT.search(value):
                continue
            out[key] = value.strip()[:200]
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = value
    return out


def _manifest_actions(view: dict) -> list[str]:
    """The action paths the manifest publishes."""
    actions: list[str] = []
    for ep in view.get("endpoints") or []:
        uri = ep.get("uri") or ep.get("path") or ep.get("action")
        if not isinstance(uri, str):
            continue
        text = uri.strip()
        if not text or _SECRET_VALUE.search(text):
            continue
        if text not in actions:
            actions.append(text[:200])
    return actions[:24]


def _manifest_words(view: dict) -> str:
    """The node's own words: its name, its short name, its endpoints."""
    parts: list[str] = []
    for key in ("name", "short_name"):
        value = view.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    for ep in view.get("endpoints") or []:
        uri = ep.get("uri") or ep.get("path") or ep.get("action")
        if isinstance(uri, str) and uri.strip():
            parts.append(uri.strip())
    return " ".join(parts)


def _manifest_capabilities(view: dict) -> list[str]:
    """The capability tags the node's own words map onto.

    The node publishes free text - a name, a short name, an endpoint
    path - and discovery matches on capability TAGS, so the words are
    translated through the product's vocabulary. The translation is a
    table of WORDS, so it holds for any node, including one added to
    Mosaic after this code was written. No node is named here.
    """
    return intent.capabilities_from_text(_manifest_words(view))


def sanitize_aim(raw: dict, index: int = 0) -> dict:
    """Reduce one AIM descriptor to the metadata the Concierge may keep.

    Only the capability tags, the action paths, the slot number, the
    label and the cost survive. Anything credential-shaped is dropped
    even if it arrives under an unexpected key, because the AIM
    descriptor comes from a remote node and is not trusted by default.
    """
    if not isinstance(raw, dict):
        return {}
    aim = {k: v for k, v in raw.items()
           if k in AIM_ALLOWED_FIELDS and not _SECRET_KEY.search(str(k))}
    # Mosaic 0.1.14 keeps the AIM's identity, its actions and its
    # documentation under `aim.manifest.*`, so the manifest is read
    # HERE and everything else is read from the top level. Both are
    # kept, because a node may publish either.
    manifest = _manifest_view(aim)
    slot = aim.get("slot")
    if not isinstance(slot, int):
        slot = aim.get("index")
    if not isinstance(slot, int):
        slot = manifest.get("slot")
    if not isinstance(slot, int):
        slot = manifest.get("index")
    if not isinstance(slot, int):
        slot = index
    # The LABEL is the AIM's own name: that is its identity. A generic
    # description is only a fallback.
    label = None
    for key in ("name", "short_name"):
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            label = value.strip()[:160]
            break
    if not label:
        for key in ("name", "label", "title", "description"):
            value = aim.get(key)
            if isinstance(value, str) and value.strip():
                label = value.strip()[:160]
                break
    # The ACTIONS: the paths the slot answers on.
    actions = _actions_from_aim(aim)
    for action in _manifest_actions(manifest):
        if action not in actions:
            actions.append(action)
    actions = actions[:24]
    # The CAPABILITIES: what the node declares, then what its own words
    # translate to, then what its name slugs to.
    capabilities = _capabilities_from_aim(aim)
    for key in ("capabilities", "tags", "features"):
        for cap in manifest.get(key) or []:
            cap = str(cap).strip().lower()[:60]
            if cap and cap not in capabilities:
                capabilities.append(cap)
    for cap in _manifest_capabilities(manifest):
        if cap not in capabilities:
            capabilities.append(cap)
    if not capabilities:
        for key in ("name", "short_name"):
            value = manifest.get(key)
            if isinstance(value, str) and value.strip():
                slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")[:60]
                if slug:
                    capabilities.append(slug)
                break
    capabilities = capabilities[:12]
    # The COST: the node's own published price. It lives on the live
    # /info answer, not in the manifest, but a manifest that carries
    # one is honoured too.
    cost = _cost_from_aim(aim, actions)
    if cost.get("amount") is None:
        manifest_cost = _cost_from_aim(manifest, actions)
        if manifest_cost.get("amount") is not None:
            cost = manifest_cost
    out = {
        "index": slot,
        "label": label,
        "capabilities": capabilities,
        "actions": actions,
        "cost": cost,
    }
    # The MANIFEST is kept, normalised, as part of the slot. Mosaic
    # 0.1.14 publishes the AIM's identity, its actions and their
    # documentation there, so a slot that keeps it can still say what
    # the AIM is even after the node stops answering.
    if manifest:
        out["manifest"] = manifest
    # The node's own published price map travels with the slot, so the
    # price of the endpoint the slot answers on can be read from it and
    # not only the figure that happened to be resolved first.
    price_map = aim.get("uri_cost") if isinstance(aim.get("uri_cost"), dict) else None
    if price_map is None and isinstance(manifest.get("uri_cost"), dict):
        price_map = manifest["uri_cost"]
    if price_map:
        out["uri_cost"] = price_map
    return out


def _explicit_slot(aim: dict) -> int | None:
    """The AIM a descriptor names, when the descriptor names one.

    Mosaic's saved AIM manifest files a slot under `aim.manifest.slot`
    and its /info answer files it under `aim.slot`. A descriptor that
    names neither is identified by its position among the records that
    name none, which is how a manifest list and an /info list stay
    aligned once they travel together.
    """
    if not isinstance(aim, dict):
        return None
    manifest = aim.get("manifest")
    sources = [aim]
    if isinstance(manifest, dict):
        sources.append(manifest)
    for source in sources:
        for key in ("slot", "index"):
            value = source.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _aim_lists(raw) -> list[list]:
    """The lists of AIM records a payload carries, in the order they travel.

    Mosaic 0.1.14 files a node's AIM metadata in TWO places: the SAVED
    manifest (the AIM's identity, its endpoints and their
    documentation) and the node's own /info answer (the slot numbers
    and the price). Both lists describe the SAME slots, so they are
    read as separate lists and reconciled by slot identity afterwards.
    """
    lists: list[list] = []
    if isinstance(raw, dict):
        info = raw.get("info")
        if isinstance(info, dict):
            container = info.get("aim")
            if isinstance(container, dict) and isinstance(container.get("aims"), list):
                lists.append(container["aims"])
            elif isinstance(info.get("aims"), list):
                lists.append(info["aims"])
        for key in ("aims", "slots", "aim_slots"):
            value = raw.get(key)
            if isinstance(value, list):
                lists.append(value)
                break
    elif isinstance(raw, list):
        lists.append(raw)
    return [lst for lst in lists if lst]


def _reconcile_records(lists: list[list]) -> list[dict]:
    """Merge the lists into one record per slot, by AIM identity.

    The two lists are parallel: the SAVED manifest list holds the AIM's
    identity and its actions, the /info list holds the same slots'
    numbers and their prices. A slot number that any list names is the
    number that slot carries in EVERY list - so a manifest record and
    its /info record are reconciled even when the /info record names a
    different number than the manifest's position, which is exactly
    what Mosaic's own consumer does when it matches an AIM's cost
    record by its index.
    """
    slot_at: dict[int, int] = {}
    for lst in lists:
        for index, aim in enumerate(lst):
            if not isinstance(aim, dict):
                continue
            slot = aim.get("slot")
            if (isinstance(slot, int) and not isinstance(slot, bool)
                    and slot_at.get(index) is None):
                slot_at[index] = slot
    merged: dict[int, dict] = {}
    order: list[int] = []
    for lst in lists:
        for index, aim in enumerate(lst):
            if not isinstance(aim, dict):
                continue
            key = slot_at.get(index, index)
            record = merged.get(key)
            if record is None:
                record = {"slot": key}
                merged[key] = record
                order.append(key)
            # The identity lives in the manifest container, so the
            # container is copied whole and read from inside later.
            if aim.get("manifest") and not record.get("manifest"):
                record["manifest"] = aim["manifest"]
            for field in ("name", "label", "title", "description",
                          "short_name", "endpoints"):
                if aim.get(field) and not record.get(field):
                    record[field] = aim[field]
            for field in ("capabilities", "tags", "features",
                          "actions", "action_paths"):
                value = aim.get(field)
                if isinstance(value, list):
                    target = record.setdefault(field, [])
                    for item in value:
                        if item not in target:
                            target.append(item)
            for field in ("uri_cost", "cost"):
                value = aim.get(field)
                if isinstance(value, dict):
                    target = record.setdefault(field, {})
                    for uri, entry in value.items():
                        if uri not in target:
                            target[uri] = entry
    return [merged[key] for key in order]


def sanitize_aims(raw) -> list[dict]:
    """Sanitise a payload of AIM descriptors, keeping the usable slots.

    The payload may hold TWO kinds of record for the SAME AIM: the saved
    manifest, which carries the slot's identity and its actions, and the
    node's /info answer, which carries its price. They are reconciled
    by AIM identity here, so one slot carries its name, its actions and
    its cost together - and a slot with actions but no price is KEPT,
    because a missing price is a missing fact, not a missing
    capability.
    """
    lists = _aim_lists(raw)
    if not lists:
        return []
    out: list[dict] = []
    for record in _reconcile_records(lists):
        clean = sanitize_aim(record, record.get("slot", 0))
        if not clean:
            continue
        out.append(clean)
    return _merge_slots([], out)


def _host_port(node: dict) -> tuple[str, int] | None:
    host = str(node.get("apiHost") or "").strip()
    port_raw = str(node.get("apiPort") or "").strip()
    if not host:
        return None
    try:
        port = int(port_raw) if port_raw else 80
    except (TypeError, ValueError):
        port = 80
    if not (1 <= port <= 65535):
        return None
    return host, port


def _base_url(node: dict) -> str | None:
    hp = _host_port(node)
    if hp is None:
        return None
    host, port = hp
    if host.startswith("http://") or host.startswith("https://"):
        host = host.split("://", 1)[1].rstrip("/")
    return f"http://{host}:{port}"


def _capabilities_from_aim(aim: dict) -> list[str]:
    """Pull capability tags out of one AIM descriptor.

    The AIM shape varies between node implementations, so several
    spellings are accepted. When a node says nothing useful, the slot is
    still listed - an unnamed slot is better than a hidden node.
    """
    caps: list[str] = []
    for key in ("capabilities", "tags", "features"):
        value = aim.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    caps.append(item.strip().lower()[:60])
                elif isinstance(item, dict):
                    name = item.get("name") or item.get("id") or item.get("label")
                    if isinstance(name, str) and name.strip():
                        caps.append(name.strip().lower()[:60])
    if not caps:
        for key in ("uri", "actions", "action_paths", "endpoints"):
            value = aim.get(key)
            if isinstance(value, dict):
                for path in value.keys():
                    slug = re.sub(r"[^a-z0-9]+", "_", str(path).lower()).strip("_")
                    if slug:
                        caps.append(slug[:60])
            elif isinstance(value, list):
                for path in value:
                    slug = re.sub(r"[^a-z0-9]+", "_", str(path).lower()).strip("_")
                    if slug:
                        caps.append(slug[:60])
    if not caps:
        for key in ("name", "label", "title"):
            value = aim.get(key)
            if isinstance(value, str) and value.strip():
                caps.append(re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")[:60])
                break
    seen: list[str] = []
    for cap in caps:
        if cap and cap not in seen:
            seen.append(cap)
    return seen[:12]


# The currencies a node may quote a cost in.
CURRENCY_KEYS = ("usdc", "hypc", "gbp", "usd", "eur")


def _cost_from_aim(aim: dict, preferred_uris=None) -> dict:
    """The per-call cost the node itself advertises, if it advertises one.

    Nodes publish their cost per endpoint and per currency, e.g.
    `uri_cost: {"/search": {"USDC": {"fixed": 0.5}}}`. A `default` entry
    applies to every endpoint. The number is the node's own figure, so
    it is read as published - but only the amount and the currency are
    kept.

    The price that is published FOR THE ENDPOINT THE SLOT ACTUALLY
    ANSWERS ON is the one the slot's cost is read from, and the
    `default` entry is the fallback - the node's own consumer resolves
    it the same way, so a slot whose first action costs 0.5 USDC is
    not published at the cheaper default rate.
    """
    costs = aim.get("uri_cost") or aim.get("cost") or {}
    amount = None
    currency = None
    if isinstance(costs, dict):
        entries = []
        # The endpoint-specific price FIRST, for the endpoints this slot
        # answers on, then the node's own default.
        for uri in preferred_uris or []:
            if not isinstance(uri, str):
                continue
            for key in (uri, uri.lstrip("/"), "/" + uri.lstrip("/")):
                value = costs.get(key)
                if isinstance(value, dict):
                    entries.append(value)
        default = costs.get("default")
        if isinstance(default, dict):
            entries.append(default)
        for value in costs.values():
            if isinstance(value, dict):
                entries.append(value)
        for entry in entries:
            for cur_key, val in entry.items():
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    amount = val
                    break
                if not isinstance(val, dict):
                    continue
                found = val.get("fixed")
                if found is None:
                    found = val.get("estimated_cost")
                if found is None:
                    continue
                amount = found
                quoted = val.get("currency")
                if isinstance(quoted, str) and quoted.strip():
                    currency = quoted.strip().upper()
                elif (isinstance(cur_key, str)
                      and cur_key.strip().lower() in CURRENCY_KEYS):
                    currency = cur_key.strip().upper()
                break
            if amount is not None:
                break
    try:
        amount = float(amount) if amount is not None else None
    except (TypeError, ValueError):
        amount = None
    return {"amount": amount, "currency": currency}


def probe(node: dict) -> dict:
    """Ask a node what it can do. Never raises.

    A node that cannot be reached is reported as unreachable. That
    distinction matters: presenting local data as if a remote node had
    produced it would be a lie, and an unreachable node is a fact the user
    needs.
    """
    base = _base_url(node)
    if base is None:
        return {"status": "unknown", "error": "The node has no address.",
                "aim_slots": []}
    try:
        with urllib.request.urlopen(
            urllib.request.Request(f"{base}/info",
                                   headers={"Accept": "application/json"}),
            timeout=config.NODE_PROBE_TIMEOUT_S,
        ) as resp:
            info = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        return {"status": "unreachable",
                "error": f"The node answered with HTTP {exc.code}.",
                "aim_slots": []}
    except Exception as exc:
        return {"status": "unreachable",
                "error": f"The node could not be reached: {exc}",
                "aim_slots": []}

    aims = []
    aim_container = info.get("aim") if isinstance(info, dict) else None
    if isinstance(aim_container, dict):
        aims = aim_container.get("aims") or []
    elif isinstance(info, dict) and isinstance(info.get("aims"), list):
        aims = info.get("aims") or []

    slots = []
    for index, aim in enumerate(aims):
        if not isinstance(aim, dict):
            continue
        slot = sanitize_aim(aim, index)
        if not slot:
            continue
        slot["source"] = "probe"
        slots.append(slot)
    slots.sort(key=lambda s: s["index"])
    return {"status": "online", "error": None, "aim_slots": slots,
            "protocol_version": (info.get("protocol_version")
                                 if isinstance(info, dict) else None)}


def register(nodes_in: list[dict]) -> dict:
    """Replace this account's node registry with the sanitised list.

    A node descriptor may also carry the AIM METADATA that Mosaic has
    already saved for it (`aims`). When it does, the node's capabilities,
    actions, slots and costs are known without waiting for a probe -
    which is what makes an AIM Mosaic has already saved usable at once.

    The metadata is sanitised like everything else: only capability
    tags, action paths, slot numbers, labels and costs are kept, and
    anything credential-shaped is dropped.
    """
    kept: list[dict] = []
    rejected: list[dict] = []
    for raw in nodes_in or []:
        clean = sanitize_node(raw)
        if not clean:
            rejected.append({
                "id": str((raw or {}).get("id") or "unknown")[:120],
                "reason": "The node descriptor had no usable id or address.",
            })
            continue
        # The AIM metadata rides alongside the address. It is optional:
        # a node with no metadata is simply a node whose slots are not
        # known yet.
        slots = sanitize_aims(raw.get("aims") or raw.get("aim_slots"))
        for slot in slots:
            slot["source"] = "supplied"
        clean["aim_slots"] = slots
        kept.append(clean)
    now = db.now_iso()
    existing = {
        row["node_id"]
        for row in db.query(
            "SELECT node_id FROM node_registry WHERE account_id=@account")
    }
    for node in kept:
        host, port = _host_port(node) or ("", "0")
        slots = node.get("aim_slots") or []
        capabilities = []
        for slot in slots:
            for cap in slot.get("capabilities") or []:
                if cap not in capabilities:
                    capabilities.append(cap)
        # Nothing is claimed about reachability here. The node is probed
        # next, and the probe's answer decides whether it is online.
        # The AIM metadata that came with it is kept either way, because
        # it is the node's own published data.
        status = "unknown"
        db.execute(
            """
            INSERT INTO node_registry (account_id, node_id, name, api_host,
                                       api_port, is_active, has_admin_panel,
                                       status, error, capabilities, aim_slots,
                                       updated_at)
            VALUES (@account, ?,?,?,?,?,?, ?, NULL, ?, ?, ?)
            ON CONFLICT(account_id, node_id) DO UPDATE SET
                name=excluded.name, api_host=excluded.api_host,
                api_port=excluded.api_port, is_active=excluded.is_active,
                has_admin_panel=excluded.has_admin_panel,
                status=excluded.status, error=NULL,
                capabilities=excluded.capabilities,
                aim_slots=excluded.aim_slots,
                updated_at=excluded.updated_at
            """,
            (node["id"], node.get("name") or node["id"], host, str(port),
             1 if node.get("isActive", True) else 0,
             1 if node.get("hasAdminPanel") else 0, status,
             json.dumps(capabilities), json.dumps(slots), now),
        )
    for gone in existing - {n["id"] for n in kept}:
        db.execute(
            "DELETE FROM node_registry WHERE account_id=@account AND node_id=?",
            (gone,),
        )
    return {"ok": True, "registered": len(kept), "rejected": rejected}


def _merge_slots(probed: list[dict], supplied: list[dict]) -> list[dict]:
    """Combine what a probe found with what was already known.

    The probe is the node's OWN answer and wins on labels and costs.
    Supplied metadata adds capabilities and actions the probe did not
    report, because Mosaic's saved AIM manifest carries them.
    """
    merged = {s["index"]: dict(s) for s in probed if isinstance(s, dict)}
    for slot in supplied or []:
        if not isinstance(slot, dict):
            continue
        index = slot.get("index")
        current = merged.get(index)
        if current is None:
            entry = dict(slot)
            entry.setdefault("source", "supplied")
            entry["has_manifest"] = True
            merged[index] = entry
            continue
        caps = list(current.get("capabilities") or [])
        for cap in slot.get("capabilities") or []:
            if cap not in caps:
                caps.append(cap)
        current["capabilities"] = caps
        # The saved manifest stays part of the slot's provenance after a
        # probe, so a node that stops answering is still described by
        # what Mosaic has saved for it.
        current["has_manifest"] = True
        actions = list(current.get("actions") or [])
        for action in slot.get("actions") or []:
            if action not in actions:
                actions.append(action)
        current["actions"] = actions
        if not current.get("label") and slot.get("label"):
            current["label"] = slot["label"]
        # The PRICE lives in the node's own /info answer and the IDENTITY
        # in the saved manifest, so the two records are reconciled on the
        # cost as well. A record that carries no price never erases one
        # that does.
        if (current.get("cost") or {}).get("amount") is None:
            supplied_cost = slot.get("cost") or {}
            if supplied_cost.get("amount") is not None:
                current["cost"] = supplied_cost
        current.setdefault("source", "probe")
    out = list(merged.values())
    out.sort(key=lambda s: s.get("index") if isinstance(s.get("index"), int) else 0)
    return out


def refresh() -> list[dict]:
    """Probe every registered node and store what came back.

    A probe that answers makes the node ONLINE. A probe that does not
    answer leaves the node UNREACHABLE - unless Mosaic has already
    saved that node's AIM metadata, in which case the node is reported
    as SAVED: the metadata is the node's own, seen earlier, and it is
    still the honest description of what that AIM offers.
    """
    rows = db.query(
        "SELECT * FROM node_registry WHERE account_id=@account ORDER BY name")
    out = []
    for row in rows:
        node = {
            "id": row["node_id"],
            "name": row["name"],
            "apiHost": row["api_host"],
            "apiPort": row["api_port"],
            "isActive": bool(row["is_active"]),
            "hasAdminPanel": bool(row["has_admin_panel"]),
        }
        stored = []
        try:
            stored = json.loads(row.get("aim_slots") or "[]")
        except ValueError:
            stored = []
        if not isinstance(stored, list):
            stored = []
        stored = [s for s in stored if isinstance(s, dict)]
        # The slots that came from MOSAIC's own saved AIM manifest for
        # this node, as opposed to slots an earlier probe found. Only
        # these say what the node offers without a probe.
        manifest = [s for s in stored
                    if s.get("source") == "supplied" or s.get("has_manifest")]
        result = probe(node)
        probed = result.get("aim_slots") or []
        if result["status"] == "online":
            # The node's own answer wins on labels and costs; the
            # saved manifest adds capabilities and actions the probe
            # did not report.
            slots = _merge_slots(probed, manifest)
            status = "online"
        elif manifest:
            # The node did not answer this probe. What it OFFERS is
            # still known, because Mosaic has that node's own AIM
            # manifest saved - so the node is reported as SAVED rather
            # than as unknown. It is not claimed to be online.
            slots = _merge_slots([], manifest)
            status = "saved"
        else:
            slots = []
            status = "unreachable"
        capabilities = []
        for slot in slots:
            for cap in slot.get("capabilities") or []:
                if cap not in capabilities:
                    capabilities.append(cap)
        db.execute(
            """
            UPDATE node_registry SET status=?, error=?, capabilities=?,
                   aim_slots=?, updated_at=?
            WHERE account_id=@account AND node_id=?
            """,
            (status, result.get("error"),
             json.dumps(capabilities), json.dumps(slots),
             db.now_iso(), row["node_id"]),
        )
        out.append({
            "id": row["node_id"],
            "name": row["name"],
            "host": row["api_host"],
            "port": row["api_port"],
            "reachable": status == "online",
            "status": status,
            "error": result.get("error"),
            "aim_slots": slots,
            "is_active": bool(row["is_active"]),
        })
    return out


def list_nodes() -> list[dict]:
    rows = db.query(
        "SELECT * FROM node_registry WHERE account_id=@account ORDER BY name")
    out = []
    for row in rows:
        # The AIM SLOTS are what the node actually offers. They are
        # stored in their own column, because the flat capability list is
        # a different thing: losing the slots loses the node's actions,
        # its costs and its labels.
        try:
            slots = json.loads(row.get("aim_slots") or "[]")
        except ValueError:
            slots = []
        if not slots:
            try:
                slots = json.loads(row.get("capabilities") or "[]")
            except ValueError:
                slots = []
        out.append({
            "id": row["node_id"],
            "name": row["name"],
            "host": row["api_host"],
            "port": row["api_port"],
            "reachable": row["status"] == "online",
            "status": row["status"],
            "error": row.get("error"),
            "aim_slots": slots if isinstance(slots, list) else [],
            "is_active": bool(row["is_active"]),
        })
    return out


def node_agents() -> list[dict]:
    """Node-backed specialists, as discovery sees them.

    Two states produce a specialist:

    - ONLINE: the node answered the Concierge's own probe of its /info
      endpoint, so what it offers is the node's own answer.
    - SAVED: the node did not answer the probe, but Mosaic has already
      saved that node's AIM metadata - the capabilities, actions, slots
      and costs the node itself published. That is the node's own data,
      not local data, so it may be used.

    A node that is UNREACHABLE and has no saved metadata contributes
    nothing. A node that cannot be reached must never answer from local
    data.
    """
    agents_out = []
    for row in db.query(
        "SELECT * FROM node_registry WHERE account_id=@account "
        "AND status IN ('online','saved') ORDER BY name"
    ):
        # A node that is ONLINE contributes what its own probe said. A
        # node whose AIM MANIFEST Mosaic has saved contributes too:
        # that manifest is the node's own published data, not local
        # data, so the slot can be matched by capability. A node that
        # is UNREACHABLE and has no saved manifest contributes NOTHING.
        # The AIM SLOTS are what the node actually offers. They are
        # stored in their own column, because the flat capability list is
        # a different thing: losing the slots loses the node's actions,
        # its costs and its labels.
        try:
            slots = json.loads(row.get("aim_slots") or "[]")
        except ValueError:
            slots = []
        if not slots:
            try:
                slots = json.loads(row.get("capabilities") or "[]")
            except ValueError:
                slots = []
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            caps = list(slot.get("capabilities") or [])
            actions = list(slot.get("actions") or [])
            if not caps and not actions:
                continue
            if not caps:
                # A slot that offers no capability tag is still matched
                # on what it DOES: the action paths it answers on.
                caps = [_action_slug(a) for a in actions]
                caps = [c for c in caps if c]
            if not caps:
                continue
            cost = slot.get("cost") or {}
            agents_out.append({
                "id": f"node-{row['node_id']}-slot-{slot.get('index')}",
                "name": (f"{row['name']} (AIM slot {slot.get('index')})"),
                "source": "node",
                "description": (
                    f"A specialist provided by the user's own node "
                    f"'{row['name']}'. Work is executed and paid for through "
                    f"Mosaic's node bridge, with the user's approval."
                ),
                "capabilities": ",".join(caps),
                # The primary capability is the first tag the PRODUCT
                # speaks, so discovery's primary bonus lands on a tag a
                # request can actually name. A node's own tag comes
                # first when the product has no word for it.
                "primary_capability": next(
                    (c for c in caps if c in intent.CAPABILITY_TAGS), caps[0]),
                "price_model": "premium_per_task",
                "price_estimate": float(cost.get("amount") or 0.0),
                "lead_time": "On demand",
                "trust_score": 0.7,
                "match_score": 0.0,
                "authorised": False,
                # A node-backed specialist is a paid capability. During
                # the launch nothing is charged, so it is open to every
                # account rather than locked to one.
                "pro_only": not config.LAUNCH_FREE,
                "open_to_all": bool(config.LAUNCH_FREE),
                "execution": "via_mosaic_node_bridge",
                "node_id": row["node_id"],
                "slot": slot.get("index"),
                "actions": actions,
                "cost": cost,
            })
    return agents_out


def guide() -> dict:
    """What a node must be, and what the Concierge does with one.

    This is the catalogue a user reads to find out what they could add
    or implement. It is published by /api/meta, so it is written for a
    person, not for the code.
    """
    return {
        "what_a_node_is": (
            "A node factory is a service that exposes AIM slots. Each "
            "slot names the capabilities it answers to, the actions it "
            "can perform, the slots it needs filled in, and what it "
            "costs. Mosaic holds the registry; the Concierge discovers "
            "by CAPABILITY, never by node name."
        ),
        "descriptor_fields": {
            "id": "A stable name for the node. Required.",
            "name": "A human-readable name, shown in the add-on.",
            "apiHost": "The address the node serves its API on.",
            "apiPort": "The port the node serves its API on.",
            "isActive": "Whether the node is switched on in Mosaic.",
            "hasAdminPanel": "Whether the node exposes an admin panel.",
        },
        "what_the_concierge_does": [
            "Reads the node's AIM slots and turns their capabilities into "
            "discoverable specialists.",
            "Matches a request to a slot by capability, never by name.",
            "Quotes a node's cost separately from the subscription plan.",
            "Never calls a node without an explicit approval, and never "
            "presents local data as a node's answer.",
            "Reports an unreachable node as unreachable.",
        ],
        "manifest_contract": (
            "Mosaic 0.1.14 files an AIM's identity, its actions and its "
            "documentation under aim.manifest.*, and its price on the "
            "node's live /info answer. The Concierge reads the manifest "
            "for the identity and the actions, the /info answer for the "
            "price, and merges the two by slot number. A slot that "
            "publishes actions but no price is kept: the missing price "
            "is a missing fact, not a missing capability."
        ),
        "how_to_add_a_node": [
            "Add the node in Mosaic's own node registry.",
            "Give the slot the capabilities it really covers - they are "
            "what the Concierge matches on.",
            "Open the Concierge's Nodes tab and refresh: the Concierge "
            "registers the address and probes it.",
            "A node that answers is listed as online with its slots; one "
            "that does not is listed as unreachable, and contributes "
            "nothing.",
        ],
        "entitlement_note": (
            "Node-backed specialists are a paid capability: a node call "
            "can cost money, so it is quoted on its own line and gated "
            "behind an approval. During the launch nothing is charged, "
            "so every account can use them."
        ),
    }


def summary() -> dict:
    rows = db.query(
        "SELECT status FROM node_registry WHERE account_id=@account")
    return {
        "supported": True,
        # Whether node-backed work is limited to accounts with the paid
        # entitlement. During the launch every account has it, so nothing
        # is locked out and the flag must not say otherwise.
        "pro_only": not config.LAUNCH_FREE,
        "open_to_all": bool(config.LAUNCH_FREE),
        "registered": len(rows),
        "reachable": sum(1 for r in rows if r.get("status") == "online"),
    }
