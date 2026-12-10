## What this changes

<!-- One paragraph. What is different after this pull request? -->

## Why

<!-- The problem being solved. Link the issue if there is one: Fixes #123 -->

## How it was verified

<!-- Be specific. The suite output, the verifier, the manual check. -->

- [ ] `python tests/suite.py` is green
- [ ] `node --check` passes on every changed JavaScript file
- [ ] The relevant verifier was run (MCP / public / live)

```
paste the relevant output here
```

## Checklist

- [ ] The change does not let the Concierge spend, order, book, send, sign or pay without an explicit human approval.
- [ ] Every new fact carries provenance (source, retrieval time, evidence class).
- [ ] A degraded or unreachable source is reported as degraded, not as an empty result.
- [ ] Account and workspace scoping still holds on every user-owned query.
- [ ] No credential, invitation code, personal data or absolute machine path is included.
- [ ] No dependency was added to the Python runtime (it is standard library only).
- [ ] The README or the relevant documentation was updated, if the change is visible to a user.
