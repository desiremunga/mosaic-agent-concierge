<div align="center">

# Mosaic Agent Concierge

**One local intelligence layer over a network of specialist agents.**

Personal and business workspaces · capability-based discovery ·
human approval centre · evidence with provenance

[![License: MIT](https://img.shields.io/badge/Licence-MIT-yellow.svg)](LICENSE)
[![Mosaic](https://img.shields.io/badge/add--on-`agent--concierge`-blue.svg)](addon/mosaic-addon/agent-concierge/manifest.json)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Node](https://img.shields.io/badge/node-22%2B-339933.svg)](https://nodejs.org/)
[![CI](https://github.com/desiremunga/mosaic-agent-concierge/actions/workflows/ci.yml/badge.svg)](https://github.com/desiremunga/mosaic-agent-concierge/actions/workflows/ci.yml)

</div>

---

## What this is

The Concierge is **not** another assistant that tries to do everything itself.
It is the intelligent manager of other agents: it understands the goal, finds the
right specialists **by capability**, coordinates their work, and delivers **one**
combined result.

> *"I want to spend two weeks in Cameroon in August."*

One request. The Concierge classifies the intent, discovers the specialists that
can serve it (travel, visa, accommodation, transport, budget), delegates the
pieces with only the profile fields each one actually needs, negotiates prices
and lead times, and returns a single coherent plan — with every source cited
and every sensitive action waiting for your approval.

### The three promises this codebase is built around

1. **It never executes on its own.**
   Spending, ordering, booking, sending, signing and paying are *approval
   requests*, not actions. An approval records intent; it never spends money.
   The agent's own routing, discovery, orchestration and synthesis are
   deterministic — they do not depend on a model having a good day.

2. **It shows its evidence, and it grades it.**
   Every finding carries its source URL, retrieval metadata and an evidence
   class: `live`, `live_context`, or `synthetic_demonstration`. A source that
   was never asked is recorded `not_attempted` — a different fact from one that
   was asked and held nothing. A degraded source is reported degraded. A market
   quote is never presented as a supplier quote.

3. **It stays in its lane.**
   Accounts and workspaces are isolated end to end. Specialists receive only the
   profile fields granted to them. Credential-shaped fields are stripped in
   *both* the server layer and the renderer layer, so a node manifest can never
   leak a secret into the UI or into a transcript.

---

## Repository layout

```
app/                      the Python intelligence layer (stdlib only)
  accounts.py             accounts, PBKDF2 password hashing, session tokens
  agents.py               the specialist registry and its capabilities
  config.py               configuration, modes, feature flags
  db.py                   account-aware SQLite schema and access
  intent.py               intent classification and capability vocabulary
  invites.py              invitation codes, stored only as SHA-256 hashes
  learning.py             feedback loop and learned preferences
  live.py                 live provider adapters and provenance
  llm.py                  optional local-model refinement (Ollama)
  nodes.py                Mosaic node discovery, manifests, cost, sanitisation
  orchestrator.py         delegation, synthesis, evidence routing
  permissions.py          permission levels and approval gating
  profile.py              profile fields and selective disclosure
  scope.py                request-scoped account/workspace context

web/                      the browser surface (HTML, CSS, JS, animated SVG)
addon/                    the Mosaic Companion add-on
  mosaic-addon/           manifest + renderer (the Concierge tab)
  mcp/                    the MCP server and its setup/verification clients
  scripts/                add-on installer, live and public verifiers
  vault/                  the Vault box content and seeder
scripts/                  service install, watchdogs, invite minting, cleanup
tests/                    the acceptance suite and the conformance fixtures
server.py                 the HTTP API (stdlib http.server, loopback only)
```

---

## The three surfaces

| Surface | What it is | Bound to |
|---|---|---|
| **Mosaic add-on** | A tab inside Mosaic Companion, talking to the local API through the node bridge | `mosaic-addon://agent-concierge` |
| **MCP server** | An MCP server for any MCP-capable client — it calls the HTTP API, never SQLite | `http://127.0.0.1:8810` |
| **Web surface** | The signed-in browser experience for individuals and businesses | `http://127.0.0.1:8811` |

The MCP server consumes the HTTP API rather than the database. That is not a
stylistic choice: it means one authorisation path, one audit trail and one
set of scoping rules for every client.

---

## Requirements

* **Python 3.10+** — the backend uses **only the standard library**. No
  `pip install` is needed to run it. (`requirements.txt` exists and is empty
  of runtime dependencies on purpose.)
* **Node.js 22+** — needed for the MCP server, the add-on installer and the
  verifiers.
* **Mosaic Companion 0.1.14+** — for the add-on tab and node discovery.
* **Optional:** [Ollama](https://ollama.com) with a small local model, for
  optional local-model refinement of results. The product is fully functional
  without it; the refinement is labelled as such when it is absent.

---

## Getting started

### 1. Clone and start the API

```bash
git clone https://github.com/desiremunga/mosaic-agent-concierge.git
cd mosaic-agent-concierge

python server.py
```

The API binds **loopback only** — `127.0.0.1:8810` for the privileged API and
`127.0.0.1:8811` for the signed-in web surface. There is no wider bind address
to misconfigure.

### 2. Install the add-on into Mosaic

```bash
cd addon
npm install
npm run install-addon
```

This installs the `agent-concierge` add-on, requests the `nodes:read`
permission, and registers the MCP server — **without dropping any add-on you
already have**. To undo it:

```bash
npm run uninstall-addon
npm run unregister-mcp
```

### 3. Run the acceptance suite

```bash
python tests/suite.py
```

The suite runs against a **throwaway** database under the OS temp directory. It
never touches the live data directory — a harness that writes to production is
worse than no harness.

### 4. Seed the Vault (optional)

The Vault gives the local agent its own working knowledge of the product.

```bash
cd addon
npm run seed-vault
```

---

## Configuration

Everything is environment-driven, with safe defaults.

| Variable | Default | Purpose |
|---|---|---|
| `AC_HOST` / `AC_PORT` | `127.0.0.1` / `8810` | The privileged API. Loopback only. |
| `AC_WEB_HOST` / `AC_WEB_PORT` | `127.0.0.1` / `8811` | The signed-in web surface. |
| `AC_DATA` / `AC_DB` | `./data` | Where the SQLite database lives. |
| `AC_ADDON_ORIGIN` | `mosaic-addon://agent-concierge` | The only browser origin the API accepts. |
| `AC_INVITE_REQUIRED` | `1` | Registration requires an invitation code. |
| `AC_LLM` | *(off)* | Set to `ollama` to enable local-model refinement. |
| `AC_OLLAMA_MODEL` | `qwen2.5:3b` | The local model to use. |
| `AC_LIVE_PROVIDER_BUDGET_S` | `12` | Wall-clock budget for live provider lookups. |
| `AC_LIVE_FAILURE_COOLDOWN_S` | `120` | How long a failed provider is left alone. |

---

## Live evidence providers

| Provider | Key | Evidence class | What it is |
|---|---|---|---|
| UK Contracts Finder | `contracts-finder` | `live` | Real procurement notices: value, supplier, buyer, dates, award. |
| GLEIF | `gleif` | `live_context` | The global company register (LEI records). Context, never a price. |
| Yahoo Finance | `yahoo-finance` | `live` | Market data for a **listed instrument**. Never a supplier quote. |
| Frankfurter | `frankfurter` | `live` | Reference exchange rates. |
| Wikidata | `wikidata` | `live_context` | Entity disambiguation for places and organisations. |
| Open-Meteo | `open-meteo` | `live` | Weather and forecast. |
| Wikipedia | `wikipedia` | `live_context` | Subject disambiguation. |

Every adapter records **per-item provenance**: the source URL, when it was
retrieved, and whether the value is live, contextual or a demonstration value.
A provider that cannot be reached is reported as `failed` or `rate_limited` —
never quietly as an empty result.

### Why the market data source is asked separately

A share price is a live fact about a **listed instrument**. It is not evidence
for a supplier's price, a stock level, a carrier's capacity or a venue's
availability, and it never reaches a buying section — the buying specialists
also carry a finance capability, so the guard is explicit rather than
incidental.

The market source is triggered only by the request's own words: an explicit
ticker in an unambiguous context (`$AAPL`, `AAPL stock`, `NASDAQ:AAPL`) or
market vocabulary about a named instrument (`the share price of Shell`,
`market cap of Apple`, `dividend yield of Shell`). Buying markers (`supplier`,
`vendor`, `procure*`, `sourc*`, `order`, `quotation`, `contract`, `units`,
`inventory`, `stock level`) suppress the trigger.

---

## Security and privacy model

* **Loopback only.** The API binds `127.0.0.1`. Reachability from outside is a
  tunnel in front of the web surface, never a wider bind address.
* **Origin guard.** Every browser origin other than the configured add-on
  origin is refused with `403`.
* **Session auth.** PBKDF2-HMAC-SHA256 with random salts, constant-time
  verification, random session tokens stored as hashes, HttpOnly cookies and
  CSRF tokens.
* **Invitations.** Codes are stored **only** as SHA-256 hashes, are
  revocable, and are counted. The administration routes are restricted to
  loopback and return `404` on the public surface.
* **Scoped everything.** Every user-owned query is scoped to the account *and*
  the workspace.
* **Selective disclosure.** A specialist receives only the profile fields
  granted to it.
* **Secret stripping.** Credential-shaped fields are removed in the server
  layer *and* the renderer layer, so a malicious or careless node manifest
  cannot leak a secret into the UI.
* **Approval gating.** Node execution and any sensitive action is gated by an
  explicit human decision.
* **Honest degradation.** A node that cannot be reached is reported
  unavailable or degraded. Local output is never relabelled as successful
  remote-node output.

---

## Testing and verification

```bash
python tests/suite.py                       # acceptance suite
node addon/mcp/_verify_client.mjs           # MCP client conformance
node addon/scripts/verify_public.mjs <url>  # public HTTPS surface
node addon/scripts/verify_live.mjs --port 9347   # live Mosaic over CDP
```

The verifiers are the same ones used to develop the product. They are shipped
because a project whose verification is not reproducible is a project whose
claims are decoration.

---

## Contributing

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for the
ground rules, the commit style and how to run the suite before opening a pull
request. Bug reports and feature requests use the issue templates in
`.github/`.

---

## Licence

[MIT](LICENSE) © 2026 Mosaic Agent Concierge contributors.

---

<div align="center">
<sub>Built for <a href="https://github.com/desiremunga">desiremunga</a> · runs entirely on your own machine</sub>
</div>
