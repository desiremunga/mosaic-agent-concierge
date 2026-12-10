# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 1.0.x | ✅ |

## Reporting a vulnerability

**Please do not open a public issue for a security problem.**

Use GitHub's private reporting form for this repository:

**Security → Report a vulnerability** on the repository page, or the
"Report a vulnerability" link in the repository's Security tab.

If that path is unavailable to you, open a regular issue that says only
"Security report available on request" with no technical detail, and ask the
maintainer for a private channel.

### What to include

* What the issue is, and which component is affected (API, add-on renderer,
  MCP server, web surface).
* Steps to reproduce.
* The impact you believe it has.

### What to expect

* An acknowledgement within a few days.
* An assessment of severity and impact.
* A fix, and a release, for confirmed issues.
* Credit in the release notes, if you want it.

---

## How this project is built, security-wise

The design is deliberately defensive. If you are reviewing the code, these are
the properties to check first:

| Property | Where it lives |
|---|---|
| Loopback-only binding | `app/config.py` (`HOST`, `WEB_HOST`) |
| Origin guard (403 for any other browser origin) | `server.py` |
| Account + workspace scoping on every user-owned query | `app/scope.py`, `app/db.py` |
| PBKDF2-HMAC-SHA256 password hashing, random salts | `app/accounts.py` |
| Random session tokens, stored hashed; HttpOnly cookies; CSRF tokens | `app/accounts.py` |
| Invitation codes stored only as SHA-256 hashes | `app/invites.py` |
| Invitation administration restricted to loopback (`404` publicly) | `server.py` |
| Credential-shaped fields stripped in the server layer | `app/nodes.py` |
| Credential-shaped fields stripped in the renderer layer | `addon/mosaic-addon/agent-concierge/renderer/app.js` |
| Approval gating before any sensitive action | `app/permissions.py`, `app/orchestrator.py` |
| Selective profile disclosure to specialists | `app/profile.py` |
| MCP talks to the HTTP API, not to SQLite | `addon/mcp/server.js` |

---

## Out of scope

* Findings that require an attacker to already have shell access to the
  machine as the user.
* The public, unauthenticated nature of the market-data and directory
  providers — these are public feeds by design, and their figures are
  point-in-time.
* Denial of service against a locally-bound, single-user service.
* Missing hardening headers on the loopback web surface.

---

## Secrets

If you believe a secret has been committed to this repository, treat it as
compromised: rotate it first, then report it. Removing it from history does not
undo the exposure.
