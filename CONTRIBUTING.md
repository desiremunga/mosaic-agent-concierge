# Contributing to Mosaic Agent Concierge

Thanks for taking the time. This document is short on purpose: the project has
a small number of hard rules, and they are the rules.

---

## The ground rules

These are not style preferences. Each one exists because breaking it breaks a
promise the product makes.

1. **Never execute on the user's behalf.** Spending, ordering, booking,
   sending, signing and paying produce an *approval request*. If your change
   lets an agent act without a human decision, it will be rejected.
2. **Never present a fact without its provenance.** Every finding carries a
   source, a retrieval time and an evidence class: `live`, `live_context` or
   `synthetic_demonstration`.
3. **Never let a degraded thing look successful.** If a provider or node could
   not be reached, say so. Local output must never be relabelled as remote
   output.
4. **Never widen the blast radius.** The API binds loopback. The origin guard
   refuses every browser origin but the configured one. Accounts and
   workspaces stay isolated. If a change touches any of these, expect
   questions and expect a test.
5. **Never commit local state.** No database, no logs, no tunnel URL, no
   invitation code, no credential, no absolute machine path. The `.gitignore`
   covers the common cases; the review covers the rest.

---

## Before you open a pull request

```bash
python tests/suite.py          # the acceptance suite - must be green
node --check <changed .js files>
```

If you touched the add-on, the MCP server or the clients, also run the
verifiers that apply (see the README). A pull request that makes the suite
red will not be reviewed.

---

## Commit messages

Short, imperative, and about *why*:

```
fix: reject currency pairs when resolving a market instrument
feat: add a provenance note to cached provider results
docs: explain why the market source is not routed by capability
```

`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:` are the prefixes in
use.

---

## Adding a specialist agent

1. Add the run function and a spec to `AGENT_SPECS` in `app/agents.py`. The
   spec carries `id`, `name`, `mode`, `source`, `description`, `capabilities`,
   `primary_capability`, `price_model`, `price_estimate`, `lead_time` and
   `trust_score`.
2. Give it **capabilities**, not a hard-coded name. Discovery is by
   capability — a new capability means the intent router may need to know it.
3. If it uses the network, add a provider to `app/live.py` with per-item
   provenance and a failure state. Never let a provider failure return an
   empty list silently.
4. Add tests to `tests/suite.py` covering: routing, scoping, and the failure
   path.

---

## Adding a live provider

* Key it under `PROVIDER_CAPABILITIES`, with the narrowest capability set
  that is correct. Capabilities are a **normaliser**, not a trigger — a
  provider must not be asked merely because it can serve a capability.
* Return per-item provenance: source URL, retrieval metadata, and the matched
  terms you used to decide relevance.
* Respect the provider budget (`AC_LIVE_PROVIDER_BUDGET_S`) and the failure
  cooldown (`AC_LIVE_FAILURE_COOLDOWN_S`).
* Record `not_attempted` for a provider that was never asked. It is a
  different fact from one that was asked and held nothing.
* Never present a demonstration value as a live one.

---

## Style

* Python: standard library only. Do not add a runtime dependency without a
  discussion in an issue first — the "no `pip install`" property is a feature.
* Follow the surrounding code. The comments in this project explain *why*,
  not *what*; keep it that way.
* British spelling, consistent with the existing codebase.

---

## Reporting bugs and security issues

Bugs and feature requests: use the issue templates in `.github/`.

Security issues: **do not open a public issue.** Use the private security
advisory form linked in [SECURITY.md](SECURITY.md).

---

By contributing you agree that your contributions are licensed under the
project's MIT licence.
