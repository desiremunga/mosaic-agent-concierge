# Architecture

How the Mosaic Agent Concierge is put together, and why.

---

## The shape of the thing

```
        Mosaic Companion tab                  MCP client                Browser
     (mosaic-addon://agent-concierge)        (any MCP host)          (signed-in web)
                 │                                  │                        │
                 │        node bridge (CDP)         │                        │
                 └──────────────┬───────────────────┴────────────────────────┘
                                │
                                ▼
                    ┌───────────────────────┐
                    │   HTTP API (8810)     │  origin guard · session auth
                    │   python server.py    │  account + workspace scope
                    └───────────┬───────────┘
                                │
        ┌───────────────────────┼───────────────────────────┐
        ▼                       ▼                           ▼
   ┌─────────┐          ┌──────────────┐            ┌──────────────┐
   │ intent  │          │  orchestrator│            │    scope     │
   │ routing │─────────▶│  delegation  │───────────▶│  isolation   │
   └─────────┘          │  + synthesis │            └──────────────┘
        │               └──────┬───────┘                   │
        │                      │                           ▼
        ▼                      ▼                     ┌──────────────┐
  ┌───────────┐        ┌──────────────┐             │  SQLite (db) │
  │  agents   │        │    live.py   │             │  per account │
  │ registry  │        │  providers   │             └──────────────┘
  └───────────┘        └──────────────┘
                                │
                                ▼
                    ┌───────────────────────┐
                    │   Mosaic node bridge  │  read-only discovery
                    │   nodes.py            │  manifest + cost + sanitise
                    └───────────────────────┘
```

Three surfaces, one intelligence layer. The MCP server and the add-on both go
through the HTTP API. **Nothing talks to the database directly** — that is what
gives every client the same authorisation path, the same scoping rules and the
same audit trail.

---

## The layers

### 1. Intent — `app/intent.py`

The request is classified into a mode (`personal` or `business`) and a set of
**capabilities**. The capability vocabulary is shared with the agent registry
and the provider router, so a new specialist is discoverable the moment it
declares its capabilities.

Routing is by meaning, not by keyword stuffing. `"I need to source 20 units of
steel stock from a supplier"` routes to procurement; `"what is the share price
of AAPL"` routes to finance; `"compare prices for a laptop"` routes to
shopping. Buying markers suppress finance routing, and market vocabulary
routes to finance in both workspaces.

### 2. Discovery — `app/agents.py`

The registry holds the specialists. Discovery asks for *capabilities* and gets
back agents whose capabilities match — never a hard-coded name. A specialist
that declares `procurement` is found by a procurement request; it does not have
to be named anywhere in the routing code.

Each spec carries its pricing model, price estimate, lead time and trust
score, which is what makes the cost estimate in the plan explainable.

### 3. Orchestration — `app/orchestrator.py`

The orchestrator runs the plan:

1. Classify and discover.
2. Build the plan: which specialist does which piece, what it costs, what
   needs approval.
3. Delegate, gathering results with their evidence.
4. Synthesise **one** result, with the evidence attached to the right section.
5. Route every sensitive action to the approval queue instead of executing it.

Section assignment is explicit. A market quote is never attached to a buying
section even though the buying specialists also carry a finance capability.

### 4. Evidence — `app/live.py`

Every live provider returns per-item provenance: the source URL, when it was
retrieved, what was searched for, how many items were examined, how many
matched, and the **evidence class**:

| Class | Meaning |
|---|---|
| `live` | A live fact from the source itself. |
| `live_context` | Live context that is **not** a fact about the thing asked for (a company-register entry, a subject disambiguation). |
| `synthetic_demonstration` | A demonstration value. Never presented as live. |

Searched-state classes distinguish the important negatives: `searched`,
`partial`, `cached`, `rate_limited`, `failed`, `not_attempted`. A provider that
was never asked is `not_attempted` — a different fact from one that was asked
and held nothing.

Providers run concurrently under a wall-clock budget (`AC_LIVE_PROVIDER_BUDGET_S`),
and a provider that fails is left alone for a cooldown (`AC_LIVE_FAILURE_COOLDOWN_S`)
rather than being hammered on every request.

### 5. Nodes — `app/nodes.py`

The Mosaic node bridge is **read-only discovery**. It reads the saved-AIM map
and each node's `/info` record, reconciles the two by explicit identity, and
derives capabilities, actions, slots, cost, identity and labels from the
result.

Two things matter here:

* **Credential-shaped fields are stripped** — in the server layer *and* again
  in the renderer layer. A node cannot leak a secret into the UI by
  advertising one.
* **A slot with actions but no price is kept.** A missing price is a missing
  fact, not a missing capability.

Node execution is approval-gated. A node that cannot be reached is reported
unavailable or degraded — local output is never relabelled as successful
remote-node output.

### 6. Accounts and scope — `app/accounts.py`, `app/scope.py`

`scope.py` holds a request-scoped `ContextVar` carrying the account and
workspace. `db.py` is account-aware: every user-owned query is filtered by
both.

Passwords use PBKDF2-HMAC-SHA256 with random salts and constant-time
verification. Session tokens are random, stored as hashes, delivered as
HttpOnly cookies, and paired with CSRF tokens.

### 7. Permissions — `app/permissions.py`

Three levels, and no ambiguity between them:

| Level | Meaning |
|---|---|
| `allowed` | The action may be taken. |
| `may_prepare` | The action may be prepared and shown to the user. |
| `needs_approval` | The action becomes an approval request and waits. |

`owner_only` restricts an action to the owner of the account.

### 8. The learning loop — `app/learning.py`

Feedback is recorded and recomputed immediately, per account. A learned
preference is only published once it has enough samples; until then it stays
`pending` and the clients say so. A rating of one does not publish a
preference; a rating of two with two samples does.

### 9. Optional local model — `app/llm.py`

The concierge's core behaviour — routing, discovery, orchestration, permission
gating, synthesis — is **deterministic** and runs without any model. That is
deliberate: the product's promise is that it never spends money without
approval, and a promise that depends on a model having a good day is not a
promise.

When a local Ollama model is enabled, its output is used only to polish the
deterministic result. If the model is slow, absent or returns rubbish, the
deterministic result stands and the response is labelled as such. One local
model is resident at a time; a model is never evicted while a generation is in
flight.

---

## The add-on — `addon/`

| Piece | Responsibility |
|---|---|
| `mosaic-addon/agent-concierge/manifest.json` | Declares the add-on: id, version, mount point, and the `nodes:read` permission. |
| `mosaic-addon/agent-concierge/renderer/` | The Concierge tab. Sanitises node data again on the client side, and renders results, evidence, approvals and the learning state. |
| `mcp/server.js` | The MCP server. Calls the HTTP API. |
| `mcp/setup.js` | Registers the MCP server with Mosaic, preserving existing registrations. |
| `scripts/install-addon.js` | Installs the add-on, preserving every other add-on. |
| `scripts/verify_live.mjs` | Drives the live Mosaic instance over CDP and asserts the real behaviour. |
| `scripts/verify_public.mjs` | Verifies the public HTTPS surface. |
| `vault/` | The Vault box content and its seeder. |

The manifest requests exactly one permission: `nodes:read`. Without it, node
discovery returns nothing — which is exactly the bug that was found and fixed
during development.

---

## The web surface — `web/`

A signed-in browser experience for individuals and businesses. It is served by
the same process on a different loopback port, and it is the surface that a
tunnel exposes. It renders the same evidence, with the same labels, as the
add-on — including the market-data label that keeps a listed-instrument quote
from reading as a supplier quote.

---

## Deployment order

The Vault pipeline has a mandatory order, and it is followed every time:

```
seed-content  →  verify the payload  →  seed-vault  →  verify the live store
```

---

## Design decisions worth knowing

**Why the MCP server uses the API and not SQLite.** One authorisation path,
one audit trail, one set of scoping rules. A client that reads the database
directly bypasses all three.

**Why the renderer sanitises again.** The server is the trust boundary, but the
renderer is where the data is displayed. Defence in depth for the same data
means a bug in one layer is not automatically a leak.

**Why the approval gate is separate from the permission layer.** A permission
says what *may* happen. An approval is a specific, human decision about a
specific action, recorded with its intent. Keeping them separate means an
approved action can never be replayed as a general grant.

**Why capability discovery rather than named routing.** Hard-coded names are a
brittleness tax: every new specialist becomes a code change, and the routing
becomes a list of special cases. Capabilities make the registry the single
source of truth.
