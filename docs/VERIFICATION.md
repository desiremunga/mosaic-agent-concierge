# Verification report — Mosaic Agent Concierge v1.0.0

Mosaic Companion installed version: **0.1.14**

This report records the verification state of the release. Every number below
is a real tool result from the development machine; the transcripts those
numbers came from are kept locally with the working tree and are not part of
the public repository.

---

## 1. The verification chain

| Surface | Command | Result |
|---|---|---|
| Acceptance suite | `python tests/suite.py` | **773 passed, 0 failed** |
| MCP client | `node addon/mcp/_verify_client.mjs` | **45 passed, 0 failed** |
| Public HTTPS surface | `node addon/scripts/verify_public.mjs <url>` | **43 passed, 0 failed** |
| Live Mosaic (over CDP) | `node addon/scripts/verify_live.mjs --port 9347` | **78 passed, 0 failed** |
| Vault content | `node addon/vault/seed-content.mjs` | 39 entries written |
| Vault seed | `node addon/vault/seed-vault.mjs --port 9347` | **PASSED: 21 FAILED: 0** |
| Add-on install | `node addon/scripts/install-addon.js` | rc 0, existing add-ons preserved |
| API restart | `python scripts/concierge_watchdog.py --restart` | restarted and healthy |

The public surface was verified against a live tunnel URL read immediately
before the run; `/api/health` returned `200`.

---

## 1a. Hosted CI

The same acceptance suite runs in GitHub Actions on every push to `main`:

| Job | Result |
|---|---|
| Acceptance suite (Python 3.10 / 3.11 / 3.12 / 3.13 / 3.14) | 5 jobs, all green |
| Client syntax and manifest checks | green |
| Repository hygiene (secrets, databases, logs, absolute paths) | green |

The workflow runs the suite on **five** Python versions because the backend
must work on the oldest interpreter the project claims to support. The
first release attempt failed here, which was the point of running it:

* The suite contained an f-string with a backslash in its expression part.
  That is only legal from **Python 3.12** (PEP 701), so the 3.10 and 3.11
  legs failed to byte-compile while the development interpreter (3.14)
  accepted it silently.
* The failure was invisible locally precisely because the local interpreter
  was newer than the oldest supported one. The suite is now run against real
  3.10, 3.11, 3.13 and 3.14 interpreters before publishing.

The hygiene job is the permanent form of the release curation: it fails the
build if a credential-shaped string, a database, a log file or an absolute
machine path is ever committed.

---

## 2. The Mosaic 0.1.14 AIM manifest contract

The authoritative source for this contract is the installed Mosaic Companion
`app.asar` — not documentation, and not memory.

**What Mosaic 0.1.14 actually stores**

* `getSavedAims()` with no argument returns the **complete** saved-AIM map.
* Node metadata lives under `aim.manifest.*`: `name`, `short_name`,
  `endpoints[]` (`uri`, `methods`, `documentation`, `example_calls`).
* Cost lives in `aim.uri_cost[uri][currency]` — it is **per endpoint**.
* The saved manifest record and the node's own `/info` record are **two**
  sources that must be reconciled.

**The defect that was found**

Both the server sanitiser and the renderer sanitiser dropped `aim.manifest.*`.
That silently removed every node's capabilities, actions and usable specialist
identity: the node appeared in the list and contributed nothing.

**What was done**

* `app/nodes.py` retains and normalises `aim.manifest.*`, and derives
  capabilities, actions, slots, cost, identity and labels from the manifest
  and `/info`.
* Saved manifest records and `/info` records are reconciled by **explicit**
  AIM/slot identity; positional fallback is used only where explicit identity
  is absent.
* Both `saved.info.aim.aims` and `saved.aims` are read.
* The published price **for the endpoint actually being used** wins over a
  generic default.
* A slot with actions but no price is **kept** — a missing price is a missing
  fact, not a missing capability.
* The sanitised manifest is retained on the slot, so identity, actions and
  documentation survive a degraded node.
* Secret-shaped endpoint paths are dropped **whole**, in the server layer and
  in the renderer layer.
* The renderer groups the saved map by licence and reconciles manifest and
  `/info` slots independently, so one licence's slots never mix with
  another's.
* The renderer accepts current arrays and legacy comma-separated strings.

**Evidence**

* Fixture: `tests/fixtures/mosaic_014_saved_aims.json` (four licences).
* Backend and renderer conformance: `tests/suite.py` and
  `tests/renderer_manifest_probe.cjs`.
* The live verifier drives the live bridge (`getSavedAims()`, `nodes.list()`),
  evaluates the renderer helpers as actually served to the live add-on
  webview, and registers a synthetic future node through the live API.

### Future-node activation

A node registered with saved AIM metadata contributes its specialists, carries
the node's own published price and the capability derived from the node's own
words, and is discovered by capability alone. The shipped code contains **no
node name** — the live verifier asserts this against the running install.

Any future node therefore activates by being added to the registry, with no
edit to this product. That has been proven against a synthetic node registered
through the live API; no third-party node is bundled or required by this
release.

---

## 3. Live provider adapters

### GLEIF — the company register

* Provider key `gleif`, source name `GLEIF (Global LEI Index)`.
* Endpoint `https://api.gleif.org/api/v1/lei-records`, filter
  `filter[entity.legalName]`, limit 5. Address fields are
  `entity.legalAddress` / `entity.headquartersAddress`.
* Evidence class **live_context** — never a price, a stock level, a capacity
  figure or a booking.
* Live probe: a company-name term returned 5 real LEI records, each with a
  real `source_url` and `matches_product: true`; a nonsense term returned 0.

### Yahoo Finance — market data

* Provider key `yahoo-finance`, evidence class **live**, kind `market_quote`.
* Chart endpoint
  `https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1d&interval=1d`;
  search endpoint
  `https://query1.finance.yahoo.com/v1/finance/search?q={query}`.
* Live probe: `what is the share price of AAPL` → **Apple Inc. (AAPL),
  352.27 USD**, ledger `searched / examined 1 / matched 1`, no degradation.
  An unknown symbol returns HTTP 404.

### Two real defects, found by probing rather than by reading

1. The search URL was built as `q=Apple?quotesCount=…` — a second `?` — which
   made every name-to-ticker resolution return `None` silently. Fixed to
   `q={query}&quotesCount=…`.
2. The search endpoint returns equities, ETFs, funds and indices. **A currency
   pair is not a company**, and must never resolve as an instrument.

### The safeguards, which are the point

* The market source is **never routed by capability**. It is triggered only by
  the request's own words: an explicit ticker in an unambiguous context
  (`$AAPL`, `AAPL stock`, `NASDAQ:AAPL`) or market vocabulary about a named
  instrument (`the share price of Shell`, `market cap of Apple`, `dividend
  yield of Shell`).
* Buying markers (`supplier`, `vendor`, `procure*`, `sourc*`, `order`,
  `quotation`, `contract`, `units`, `inventory`, `stock level`) suppress the
  non-ticker trigger. `"I need to source 20 units of steel stock from a
  supplier"` → **not asked**. `"price of freezers from a supplier"` → **not
  asked**. `"compare prices for a laptop"` → **not asked**.
* A name resolves only to an instrument whose published name actually contains
  the words asked for; a currency pair or an unrelated ticker is rejected.
* An unknown ticker is an **answer from a reachable source** (nothing there),
  not a degradation. A source that was never asked is recorded
  `not_attempted` — a different fact from one that was asked and held nothing.
* A market quote is **never attached to a buying section** (an explicit guard
  in `app/orchestrator.py`), because the buying specialists carry a finance
  capability too.
* Market-quote requests route to the finance specialists in both workspaces
  (`app/intent.py`), so the answer comes back from the right desk.
* Web, renderer and MCP label a market quote **MARKET — a listed instrument,
  not a supplier quote**, and the finding text states that nothing was bought,
  sold or paid for.

### Scope boundary kept

A market quote is a live fact about a **listed instrument**. It is never used
as evidence for supplier prices, stock levels, carrier capacity or venue
bookability, and it never reaches a buying section. Public-directory and
procurement-notice evidence remains, as before, not equivalent to
authoritative live quotes, stock, carrier capacity or venue bookability.

---

## 4. The Vault

* `node addon/vault/seed-content.mjs` → `addon/vault/box-content.json` =
  **39 entries**. The payload is verified before it is seeded.
* `node addon/vault/seed-vault.mjs --port 9347` → **PASSED: 21 FAILED: 0**,
  39 entries upserted into the live box, grants merged, and a negative-control
  grant revoked and restored.
* Deployment order was mandatory and was followed: seed-content → verify
  payload → seed-vault → verify the live store.

---

## 5. Add-on installation

* `node addon/scripts/install-addon.js` → rc 0; existing add-ons preserved,
  none dropped; `agent-concierge.grantedPermissions: ["nodes:read"]`.
* Every installed file under the Mosaic add-ons directory is **SHA-256
  identical** to its source.
* `node --check` → rc 0 on the source *and* the installed renderer, and on the
  MCP server, the web client, the live and public verifiers, both Vault
  scripts and the renderer conformance probe.

---

## 6. Data hygiene

Cleanup runs **last**, after every verifier, because the verifiers register
real accounts.

* A dry run identified the probe accounts before anything was deleted.
* The real cleanup removed the probe accounts and their rows across every
  user-owned table, and pruned duplicate local projects.
* Accounts remaining: the reserved local account and the real account. No
  probe account remains.
* The real account's data was intact: **9 projects / 23 tasks / 64 messages**.
* `PRAGMA integrity_check` = **ok**.
* Orphan check across messages, tasks, quotes, approvals, live evidence and
  research jobs: **0 orphans in every table**.

---

## 7. Standing constraints, re-checked

* **Pricing:** free for all tiers for now. Subscription plans are presented
  without monthly-payment or recurring-charge language, and the API reports
  the subscription charge as `0.0`.
* **Locality:** the API binds loopback only; the privileged API is on
  `127.0.0.1:8810` and the authenticated web surface on `127.0.0.1:8811`.
  Reachability from outside is a tunnel in front of the web surface, never a
  wider bind address.
* **Approval gating:** spending, ordering, booking, sending, signing and
  payment are never executed; an approval records intent only.
* **Scoping:** account *and* workspace scoping on every user-owned query;
  specialists receive only granted profile fields; the MCP server uses the
  HTTP API, not SQLite.
* **No secrets preserved:** no credentials, tokens, invitation codes or
  connection strings are stored anywhere. Invitation codes are kept only as
  SHA-256 hashes.
* **Honest degradation:** a node that cannot be reached is reported
  unavailable or degraded. Local output is never relabelled as successful
  remote-node output.

---

## 8. Honest limitations

* No live third-party node is bundled or required by this release. The
  0.1.14 contract and future-node activation are proven against a synthetic
  node registered through the live API.
* The market-data source is a public, unauthenticated feed. Its figures are
  real and cited, but they are point-in-time and carry no exchange-grade
  guarantee.
* `PRAGMA integrity_check` and the row counts above were taken after the final
  cleanup. A further verifier run creates new probe accounts again, so cleanup
  must follow any verifier.

---

## 9. Reproducing it

```bash
python tests/suite.py                                  # 773 / 0
node addon/mcp/_verify_client.mjs                      # 45 / 0
node addon/scripts/verify_public.mjs "<public-url>"    # 43 / 0
node addon/scripts/verify_live.mjs --port 9347         # 78 / 0
node addon/vault/seed-content.mjs                      # 39 entries
node addon/vault/seed-vault.mjs --port 9347            # 21 / 0
python scripts/cleanup_probe_data.py                   # LAST
```
