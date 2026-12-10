"""Mosaic Agent Concierge - the local API and the multi-user web API.

One engine, two HTTP surfaces, one database.

  LOCAL SURFACE  http://127.0.0.1:8810
      Loopback only. This is what the Mosaic add-on tab and the MCP server
      talk to. It acts as the `local` account - the person who runs the
      service on this machine - and that account may use BOTH workspaces.
      It serves the add-on renderer.

  WEB SURFACE  http://127.0.0.1:8811
      Loopback only as well. A tunnel in front of it is what makes it
      reachable from a browser; the bind address never widens. This is the
      surface individuals and businesses sign into, so every request is
      scoped to the signed-in account and every mutating request carries a
      CSRF token. It serves the web front-end.

Both surfaces run the SAME intelligence layer, the SAME permission gate and
the SAME database. The only difference is who the caller is: the local
surface is the machine's owner, the web surface is a signed-in account.

The hard boundary is the same on both: the Concierge prepares and
negotiates, it never executes.
"""
from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import traceback
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app import (
    accounts,
    agents,
    config,
    db,
    invites,
    intent,
    learning,
    live,
    llm,
    nodes,
    orchestrator,
    permissions,
    profile,
    scope,
)

ROOT = Path(__file__).resolve().parent

# The add-on renderer is served by Mosaic from the installed add-on folder.
# It is ALSO served from the local surface, so the Concierge works when
# opened directly in a browser at http://127.0.0.1:8810/.
RENDERER_DIR = ROOT / "addon" / "mosaic-addon" / "agent-concierge" / "renderer"

# The web front-end: landing page, sign-up, sign-in, dashboard, profile
# builder.
WEB_DIR = ROOT / "web"

ADDON_ORIGIN = config.ADDON_ORIGIN
ALLOWED_ORIGINS = {ADDON_ORIGIN}

# Only these file types are served, and only from inside the folder that
# belongs to the surface serving them.
_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

# The routes a signed-out visitor may reach on the web surface.
WEB_PUBLIC_PATHS = {
    "/api/health",
    "/api/meta",
    "/api/auth/register",
    "/api/auth/login",
    "/api/auth/session",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ConciergeHandler(BaseHTTPRequestHandler):
    """The shared implementation of both surfaces."""

    server_version = "MosaicAgentConcierge/2.0"
    protocol_version = "HTTP/1.1"

    # True for the local surface (the machine's owner), False for the web
    # surface (a signed-in account).
    LOCAL_SURFACE = False

    # The folder this surface serves its front-end from.
    STATIC_ROOT = WEB_DIR

    def handle_error(self, request, client_address):
        """Do not shout about a client that hung up.

        A public tunnel drops connections whenever its tunnel is replaced,
        and a browser drops them when a page is navigated away from mid
        request. Both arrive here as ConnectionResetError or
        BrokenPipeError. Neither is a defect, and a full traceback in the
        service log for each one buries the errors that DO matter.

        Anything else is a genuine fault, so it is still reported - through
        the server's own logging rather than as an unhandled exception dump.
        """
        kind = sys.exc_info()[0]
        if kind in (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            return
        super().handle_error(request, client_address)

    # ---------------------------------------------------------- state --
    def _reset_state(self) -> None:
        self.account = None
        self.account_kind = "local"
        self.csrf_token = None
        self._scope_token = None
        # Cookies are collected here and written by _send(), AFTER the
        # status line. Calling send_header() before send_response() puts
        # the Set-Cookie line ABOVE the status line, and the client reads
        # it as a malformed status line and drops the connection.
        self._cookies: list[str] = []

    def _prepare(self) -> bool:
        """Bind the account scope for this request.

        Returns True when a scope is bound, which is what every
        account-owned query needs. On the web surface an unauthenticated
        request binds nothing, so a route that touches account data
        without a session cannot silently read the local account's rows.
        """
        self._reset_state()
        if self.LOCAL_SURFACE:
            self.account_kind = "local"
            self._scope_token = scope.set_scope(scope.LOCAL_ACCOUNT_ID, "local")
            self.account = accounts.get_account(scope.LOCAL_ACCOUNT_ID)
            return True
        token = self._cookie(accounts.SESSION_COOKIE)
        if token:
            info = accounts.resolve_session(token)
            if info:
                account = info["account"]
                self.account = account
                self.account_kind = account.get("kind") or "individual"
                self.csrf_token = info["csrf_token"]
                # The tier is the ACCOUNT's tier, read from the account
                # row. It is not a client-side flag and not a default: a
                # Pro account must get its Pro entitlements, and a free
                # one must not get them by accident. The scope carries
                # the tier so that every route below sees the tier of
                # the account it is actually serving.
                self._scope_token = scope.set_scope(
                    account["id"], self.account_kind,
                    account.get("tier"),
                )
                return True
        return False

    def _release(self) -> None:
        if self._scope_token is not None:
            scope.reset_scope(self._scope_token)
            self._scope_token = None

    # ------------------------------------------------------- origin --
    def _origin(self) -> str | None:
        origin = self.headers.get("Origin")
        return origin.strip() if origin else None

    def _origin_allowed(self) -> bool:
        """Allow the add-on, a request with no Origin, and same-origin.

        "Same-origin" is decided by comparing the ORIGIN's host with the
        Host header, not by comparing whole origins: the web surface is
        reached over https through a tunnel, and the scheme in the Origin
        header is then not the scheme the server itself listens on.
        Comparing hosts is what the browser actually guarantees, and it
        still refuses a foreign origin such as https://evil.example.
        """
        origin = self._origin()
        if not origin:
            return True  # no Origin: a script, the MCP server, curl
        if origin in ALLOWED_ORIGINS:
            return True
        host = self.headers.get("Host")
        if not host:
            return False
        parsed = urlparse(origin)
        if parsed.netloc and parsed.netloc.lower() == host.lower():
            return True
        return False

    def _cors_headers(self) -> dict:
        origin = self._origin()
        if not origin or not self._origin_allowed():
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
            "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, X-CSRF-Token",
            "Access-Control-Max-Age": "600",
        }

    def _forbidden_origin(self) -> bool:
        origin = self._origin()
        if not origin or self._origin_allowed():
            return False
        body = json.dumps({"error": "origin not allowed", "origin": origin}).encode()
        self.send_response(403)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        return True

    # --------------------------------------------------------- cookies --
    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _is_forwarded_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
        return proto == "https"

    def _set_session_cookie(self, token: str, max_age: int) -> None:
        parts = [
            f"{accounts.SESSION_COOKIE}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={max_age}",
        ]
        if self._is_forwarded_https():
            parts.append("Secure")
        self._cookies.append("; ".join(parts))

    def _clear_session_cookie(self) -> None:
        parts = [
            f"{accounts.SESSION_COOKIE}=",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            "Max-Age=0",
        ]
        if self._is_forwarded_https():
            parts.append("Secure")
        self._cookies.append("; ".join(parts))

    def _set_csrf_cookie(self, token: str) -> None:
        parts = [
            f"{accounts.CSRF_COOKIE}={token}",
            "Path=/",
            "SameSite=Lax",
            "Max-Age=7200",
        ]
        if self._is_forwarded_https():
            parts.append("Secure")
        self._cookies.append("; ".join(parts))

    # --------------------------------------------------------- helpers --
    def _send(self, status: int, payload, extra_headers: list | None = None) -> None:
        if isinstance(payload, (dict, list)):
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            ctype = "application/json; charset=utf-8"
        elif isinstance(payload, bytes):
            body = payload
            ctype = "application/octet-stream"
        else:
            body = str(payload).encode("utf-8")
            ctype = "text/plain; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for cookie in getattr(self, "_cookies", []):
            self.send_header("Set-Cookie", cookie)
        for key, value in self._cors_headers().items():
            self.send_header(key, value)
        for key, value in (extra_headers or []):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str, **extra):
        payload = {"error": message}
        payload.update(extra)
        self._send(status, payload)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _query(self) -> dict:
        parsed = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in parsed.items() if v}

    def _mode(self, params: dict, body: dict) -> str:
        """Resolve the workspace mode on the LOCAL surface.

        An explicitly-supplied mode that is not valid is REJECTED, not
        silently replaced with "personal". Silently falling back would hand
        a caller the wrong workspace's data - the personal profile, the
        personal projects - for a typo in a query string, and the caller
        would have no way of knowing.
        """
        raw = params.get("mode") or body.get("mode")
        if raw is None or raw == "":
            return "personal"
        mode = str(raw).lower()
        if mode not in config.MODES:
            raise ValueError(
                f"Unknown mode '{raw}'. Valid modes: {list(config.MODES)}."
            )
        return mode

    def _workspace(self) -> str:
        """The workspace this request acts in."""
        if self.LOCAL_SURFACE:
            return "personal"
        return scope.KIND_WORKSPACE.get(self.account_kind, "personal")

    def _resolve_mode(self, params: dict, body: dict) -> str:
        """The workspace for a route that works in exactly one workspace."""
        if self.LOCAL_SURFACE:
            return self._mode(params, body)
        raw = params.get("mode") or body.get("mode")
        workspace = self._workspace()
        if raw not in (None, ""):
            mode = str(raw).lower()
            if mode not in config.MODES:
                raise ValueError(
                    f"Unknown mode '{raw}'. Valid modes: {list(config.MODES)}."
                )
            if mode != workspace:
                raise PermissionError(
                    f"This account works in the {workspace} workspace, so the "
                    f"'{mode}' workspace is not available to it."
                )
        return workspace

    def _require_session(self) -> bool:
        """True when the request may act on account data."""
        if self.LOCAL_SURFACE:
            return True
        return self.account is not None

    def _check_csrf(self) -> bool:
        """Check the CSRF token on a cookie-authenticated mutation.

        The session is delivered by cookie, so a browser attaches it to a
        cross-site POST on its own. The CSRF token is what proves the
        request came from the app: it is issued with the session, it is
        not readable by another origin, and it is compared in constant
        time.
        """
        if self.LOCAL_SURFACE:
            return True
        if not self.csrf_token:
            return False
        sent = (self.headers.get("X-CSRF-Token") or "").strip()
        return bool(sent) and hmac.compare_digest(sent, self.csrf_token)

    # ----------------------------------------------------------- verbs --
    def do_OPTIONS(self):
        if self._forbidden_origin():
            return
        self.send_response(204)
        for key, value in self._cors_headers().items():
            self.send_header(key, value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self._forbidden_origin():
            return
        path = urlparse(self.path).path.rstrip("/") or "/"
        params = self._query()
        try:
            self._prepare()
            self._route_get(path, params)
        except PermissionError as exc:
            self._error(403, str(exc))
        except ValueError as exc:
            # A bad request value (an unknown mode, a malformed limit) is
            # the caller's fault, not a server fault.
            self._error(400, str(exc))
        except Exception as exc:
            traceback.print_exc()
            self._error(500, f"internal error: {exc}")
        finally:
            self._release()

    def do_POST(self):
        if self._forbidden_origin():
            return
        path = urlparse(self.path).path.rstrip("/") or "/"
        body = self._body()
        params = self._query()
        try:
            self._prepare()
            self._route_post(path, params, body)
        except PermissionError as exc:
            self._error(403, str(exc))
        except ValueError as exc:
            self._error(400, str(exc))
        except Exception as exc:
            traceback.print_exc()
            self._error(500, f"internal error: {exc}")
        finally:
            self._release()

    # --------------------------------------------------------- routing --
    def _serve_static(self, path: str):
        """Serve the surface's front-end assets, or 404.

        The requested name is resolved and then checked to be INSIDE the
        surface's own folder, so a path like /../../Windows/win.ini cannot
        escape it. The check is on the resolved path, not on the string,
        because string checks are what traversal payloads are written to
        defeat.
        """
        root = self.STATIC_ROOT.resolve()
        rel = path.lstrip("/") or "index.html"
        if rel in ("", "/"):
            rel = "index.html"
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return self._error(403, "Path outside the front-end folder.")
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            return self._error(404, f"No asset '{rel}'.")
        ctype = _STATIC_TYPES.get(target.suffix.lower())
        if ctype is None:
            return self._error(403, f"Asset type '{target.suffix}' is not served.")
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # The front-end cache-busts its own asset URLs, so the server must
        # not let a stale copy linger in the browser cache either.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _route_get(self, path: str, params: dict):
        # Invitation administration is OPERATOR-side. It exists on the
        # machine surface (loopback only, never published through the
        # tunnel) and nowhere else, so a stranger holding the public link
        # can neither mint nor list a code.
        if self.LOCAL_SURFACE and path == "/api/invites":
            return self._send(200, {"invites": invites.list_all()})
        if not self.LOCAL_SURFACE and path in ("/api/invites",
                                               "/api/invites/revoke",
                                               "/api/nodes"):
            # The node registry is operator-side: the addresses come from
            # the Mosaic desktop on THIS machine, and the API probes them
            # itself. It is not published through the public tunnel,
            # because a public caller must not be able to make this
            # machine probe hosts of their choosing. The refusal is
            # given before the session check, so a stranger learns only
            # that the route does not exist.
            return self._error(404, f"No route {path}")

        if not path.startswith("/api/"):
            return self._serve_static(path)

        if path == "/api/health":
            return self._send(200, self._health())
        if path == "/api/meta":
            return self._send(200, self._meta())

        if not self.LOCAL_SURFACE and path in ("/api/auth/session",):
            return self._auth_session()
        if not self.LOCAL_SURFACE and path in ("/api/auth/register", "/api/auth/login"):
            return self._error(405, "Use POST for that route.")

        if not self._require_session():
            return self._error(
                401,
                "Sign in to use this endpoint.",
                authenticated=False,
            )

        # -- the living-agent surfaces ---------------------------------
        #
        # Feedback, the learning loop, the roadmap signal, the research
        # note and the node catalogue are all ACCOUNT data, so they sit
        # behind the session check above and are scoped to the calling
        # account. A rating given by one account can never move another
        # account's ranking, because the tables are account-scoped.
        if path == "/api/feedback":
            limit = min(int(params.get("limit") or 100), 500)
            return self._send(200, {
                "items": learning.list_feedback(limit),
                "notice": (
                    "Ratings are stored for this account and workspace "
                    "only. Nothing is executed."
                ),
            })
        if path == "/api/learning":
            return self._send(200, learning.learning_view())
        if path == "/api/unmet":
            limit = min(int(params.get("limit") or 100), 500)
            return self._send(200, {
                "items": learning.unmet_items(limit),
                "notice": (
                    "What people asked for that the product could not "
                    "serve yet. This is the roadmap signal."
                ),
            })
        if path == "/api/research":
            request_id = (params.get("request_id") or "").strip()
            if not request_id:
                return self._error(400, "request_id is required.")
            status = llm.job_status(request_id)
            status.setdefault("source", "local_model")
            return self._send(200, status)
        if path == "/api/evidence":
            # The live evidence stored for one request. It is ACCOUNT
            # data - the trail of what was looked up on this account's
            # behalf - so it sits behind the session check and the query
            # is account-scoped: a request id belonging to somebody else
            # returns an empty list, not their rows.
            request_id = (params.get("request_id") or "").strip()
            if not request_id:
                return self._error(400, "request_id is required.")
            rows = db.live_evidence_for(request_id)
            return self._send(200, {
                "request_id": request_id,
                "evidence": rows,
                "count": len(rows),
                "evidence_classes": live.EVIDENCE_CLASSES,
                "notice": (
                    "The live findings this request published, with the "
                    "source and the URL they came from. Demonstration "
                    "values are not stored here: they have no source."
                ),
            })
        if path == "/api/nodes":
            return self._send(200, {
                "nodes": nodes.list_nodes(),
                "summary": nodes.summary(),
                "how_to_add": nodes.guide(),
                "notice": (
                    "A node that does not answer is reported as "
                    "unreachable. Nothing below came from an unreachable "
                    "node, and no node call is ever made without an "
                    "approval."
                ),
            })

        if path == "/api/agents":
            if self.LOCAL_SURFACE:
                mode = self._mode(params, {}) if params.get("mode") else None
            else:
                mode = self._workspace()
            return self._send(200, {"agents": agents.list_agents(mode),
                                    "notice": config.DEMO_NOTICE})
        if path == "/api/agents/discover":
            caps = [c.strip() for c in (params.get("capabilities") or "").split(",") if c.strip()]
            mode = self._resolve_mode(params, {})
            if not caps:
                return self._error(400, "capabilities is required, "
                                       "comma separated.")
            return self._send(200, {"agents": agents.discover(caps, mode),
                                    "capabilities": caps, "mode": mode})
        if path == "/api/profile":
            mode = self._resolve_mode(params, {})
            prof = profile.get_profile(mode)
            prof["authorised_agents"] = profile.authorised_agents(mode)
            prof["shares"] = profile.shares(mode)
            prof["permission_levels"] = config.PERMISSION_LEVELS
            prof["fields_schema"] = {
                name: {"label": spec["label"], "default": spec["default"]}
                for name, spec in profile.PROFILE_FIELDS.items()
            }
            prof["memory"] = orchestrator.recall(mode)
            prof["demo_notice"] = config.DEMO_NOTICE
            return self._send(200, prof)
        if path == "/api/projects":
            if self.LOCAL_SURFACE:
                mode = self._mode(params, {}) if params.get("mode") else None
            else:
                mode = self._workspace()
            sql = "SELECT * FROM projects WHERE account_id=@account"
            args: list = []
            if mode:
                sql += " AND mode=?"
                args.append(mode)
            sql += " ORDER BY updated_at DESC LIMIT 100"
            return self._send(200, {"projects": db.query(sql, tuple(args))})
        if path.startswith("/api/projects/"):
            project_id = path.split("/")[3]
            view = self._project_view(project_id)
            # A project that is not in THIS account's scope does not exist
            # as far as the caller is concerned. Answering 404 (not 403)
            # avoids confirming that the id belongs to somebody else.
            if view.get("error") == "not_found":
                return self._error(404, view.get("message", "No such project."))
            return self._send(200, view)
        if path == "/api/approvals":
            if self.LOCAL_SURFACE:
                mode = self._mode(params, {}) if params.get("mode") else None
            else:
                mode = self._workspace()
            status = params.get("status")
            rows = permissions.list_requests(mode, status)
            # The pending count MUST be filtered by the same mode as the
            # rows. Counting every workspace while listing one workspace
            # leaks the other workspace's volume and makes the MCP tool
            # print "4 requests. 7 pending." for the same list.
            return self._send(200, {"approvals": rows,
                                    "pending": permissions.pending_count(mode),
                                    "notice": config.NO_EXECUTION_NOTICE})
        if path == "/api/control-centre":
            mode = self._resolve_mode(params, {})
            pending = permissions.list_requests(mode, "pending")
            decided = permissions.list_requests(mode, None)
            decided = [d for d in decided if d["status"] != "pending"]
            prof = profile.get_profile(mode or "personal")
            projects = db.query(
                "SELECT * FROM projects WHERE account_id=@account AND mode=? "
                "AND status IN ('active','awaiting_approval') "
                "ORDER BY updated_at DESC LIMIT 50",
                (mode,),
            )
            # A task has no workspace of its own: it belongs to a
            # project, and the project belongs to a workspace. So a
            # task-level workspace filter has to come through the
            # project. The join is on account too, so a task cannot be
            # counted through another account's project.
            tasks = db.query(
                "SELECT t.agent_id, t.status, COUNT(*) AS n FROM tasks t "
                "JOIN projects p ON p.id = t.project_id "
                "WHERE t.account_id=@account AND p.account_id=@account "
                "AND p.mode=? GROUP BY t.agent_id, t.status",
                (mode,),
            )
            running = db.query(
                "SELECT t.* FROM tasks t JOIN projects p ON p.id = t.project_id "
                "WHERE t.account_id=@account AND p.account_id=@account "
                "AND p.mode=? AND t.status='running'",
                (mode,),
            )
            return self._send(200, {
                "active_projects": len(projects),
                "agents_working": len(running),
                "awaiting_approval": len(pending),
                "tasks_completed": db.scalar(
                    "SELECT COUNT(*) FROM tasks t "
                    "JOIN projects p ON p.id = t.project_id "
                    "WHERE t.account_id=@account AND p.account_id=@account "
                    "AND p.mode=? AND t.status='done'",
                    (mode,),
                ),
                "totals": {
                    "projects": db.scalar(
                        "SELECT COUNT(*) FROM projects "
                        "WHERE account_id=@account AND mode=?", (mode,)),
                    "tasks": db.scalar(
                        "SELECT COUNT(*) FROM tasks t "
                        "JOIN projects p ON p.id = t.project_id "
                        "WHERE t.account_id=@account AND p.account_id=@account "
                        "AND p.mode=?", (mode,)),
                    "agents_registered": db.scalar(
                        "SELECT COUNT(*) FROM agents WHERE enabled=1"),
                    "approvals_decided": len(decided),
                },
                "permission_level": prof["permission_level"],
                "pending": pending,
                "recent_decisions": decided[:20],
                "task_breakdown": tasks,
                "notice": config.NO_EXECUTION_NOTICE,
                "demo_notice": config.DEMO_NOTICE,
            })
        if path == "/api/messages":
            project_id = params.get("project_id")
            if project_id:
                rows = db.query(
                    "SELECT * FROM messages WHERE account_id=@account AND "
                    "project_id=? ORDER BY created_at",
                    (project_id,),
                )
            else:
                rows = db.query(
                    "SELECT * FROM messages WHERE account_id=@account "
                    "ORDER BY created_at DESC LIMIT 100"
                )
            return self._send(200, {"messages": rows})
        if path == "/api/audit":
            limit = min(int(params.get("limit") or 100), 500)
            rows = db.query(
                "SELECT * FROM audit WHERE account_id=@account "
                "ORDER BY id DESC LIMIT ?", (limit,))
            return self._send(200, {"audit": rows})
        return self._error(404, f"No route {path}")

    def _route_post(self, path: str, params: dict, body: dict):
        # -- operator-side invitation administration ---------------------
        # Loopback only. The plain code is returned ONCE, here, at the
        # moment it is minted; it is never stored and never listed again.
        if self.LOCAL_SURFACE and path == "/api/invites":
            return self._admin_mint_invite(body)
        if self.LOCAL_SURFACE and path == "/api/invites/revoke":
            return self._admin_revoke_invite(body)
        if not self.LOCAL_SURFACE and path in ("/api/invites",
                                               "/api/invites/revoke",
                                               "/api/nodes/register",
                                               "/api/accounts/tier"):
            # Operator-side routes. The refusal is given before the
            # session check, so a stranger learns only that the route
            # does not exist - not that it exists and needs a session.
            return self._error(404, f"No route {path}")

        # -- the auth routes are reachable without a session ------------
        if not self.LOCAL_SURFACE and path == "/api/auth/register":
            return self._auth_register(body)
        if not self.LOCAL_SURFACE and path == "/api/auth/login":
            return self._auth_login(body)
        if not self.LOCAL_SURFACE and path == "/api/auth/logout":
            return self._auth_logout()

        if not self._require_session():
            return self._error(
                401,
                "Sign in to use this endpoint.",
                authenticated=False,
            )
        if not self._check_csrf():
            return self._error(
                403,
                "Missing or invalid CSRF token. Reload the page and try again.",
            )

        if path == "/api/feedback":
            # A rating is an opinion, and nothing else. It is stored
            # against the account and the workspace it belongs to, and it
            # is what the bounded learning loop reads.
            try:
                recorded = learning.record_feedback(
                    body.get("agent_id"),
                    body.get("rating"),
                    self._resolve_mode(params, body),
                    body.get("request_id"),
                    body.get("comment") or "",
                )
            except ValueError as exc:
                return self._error(400, str(exc))
            # Recompute THIS ACCOUNT's scores now rather than waiting for
            # the periodic loop. Without this a user who gives the second
            # rating sees nothing for fifteen minutes, which reads as a
            # broken feature. The recompute is account-scoped, so it can
            # only touch this account's own rows.
            try:
                learning.recompute()
            except Exception:
                pass
            return self._send(200, {
                "ok": True,
                "accepted": True,
                "feedback_id": recorded["id"],
                "agent_id": recorded["agent_id"],
                "mode": recorded["mode"],
                "rating": recorded["rating"],
                "request_id": recorded["request_id"],
                "notice": (
                    "Your rating is stored for this account and "
                    "workspace. Nothing was executed."
                ),
            })
        if path == "/api/nodes/register":
            # The ADDRESSES of the user's own nodes, taken from the
            # Mosaic desktop. The API stores what it can use and probes
            # each address itself, so a node that is down is reported as
            # down rather than quietly answering from local data.
            incoming = body.get("nodes")
            if incoming is None:
                incoming = []
            if not isinstance(incoming, list):
                return self._error(400, "nodes must be a list.")
            result = nodes.register(incoming)
            probed = nodes.refresh()
            return self._send(200, {
                "ok": True,
                "registered": result.get("registered", 0),
                "rejected": result.get("rejected", []),
                "nodes": probed,
            })
        if path == "/api/accounts/tier":
            # Operator-side tier changes. Loopback only: an account's
            # tier is a decision of the operator, never of the person
            # signed in, and never something the client can set itself.
            account_id = (body.get("account_id") or "").strip()
            tier = (body.get("tier") or "").strip().lower()
            if not account_id:
                return self._error(400, "account_id is required.")
            if tier not in config.TIERS:
                return self._error(
                    400,
                    f"Unknown tier '{tier}'. Valid tiers: {list(config.TIERS)}.",
                )
            row = accounts.get_account(account_id)
            if row is None:
                return self._error(404, f"No account '{account_id}'.")
            accounts.set_tier(account_id, tier)
            permissions.audit(
                db.now_iso(), "operator", "account.tier",
                f"{account_id} tier={tier}",
            )
            return self._send(200, {
                "account_id": account_id,
                "tier": tier,
                "account": accounts.public_account(
                    accounts.get_account(account_id)
                ),
            })

        if path == "/api/concierge/ask":
            mode = self._resolve_mode(params, body)
            text = body.get("text") or body.get("request") or ""
            if not isinstance(text, str) or not text.strip():
                return self._error(400, "text is required and must be a non-empty string.")
            if not self.LOCAL_SURFACE:
                conflict = self._workspace_conflict(text, mode)
                if conflict:
                    return self._error(403, conflict)
            request_id = body.get("request_id")
            source = body.get("source") or ("api" if self.LOCAL_SURFACE else "web")
            result = orchestrator.ask(mode, text, request_id=request_id, source=source)
            if "error" in result:
                # The route exists and the request was understood - the
                # Concierge simply has no specialist for the capability.
                # 404 says "this endpoint does not exist", which is what
                # made the clients report an application refusal as a
                # connectivity failure. 422 says "understood, but it
                # cannot be carried out".
                status = {
                    "empty_request": 400,
                    "no_agents_found": 422,
                }.get(result["error"], 500)
                return self._send(status, result)
            return self._send(200, result)

        if path == "/api/profile":
            mode = self._resolve_mode(params, body)
            try:
                updated = profile.update_profile(mode, body)
            except ValueError as exc:
                return self._error(400, str(exc))
            updated["authorised_agents"] = profile.authorised_agents(mode)
            updated["shares"] = profile.shares(mode)
            return self._send(200, updated)

        if path == "/api/profile/authorise":
            mode = self._resolve_mode(params, body)
            agent_id = body.get("agent_id")
            if not agent_id:
                return self._error(400, "agent_id is required.")
            if agents.get_agent(agent_id) is None:
                return self._error(404, f"No agent with id '{agent_id}'.")
            authorised = bool(body.get("authorised", True))
            agents_list = profile.set_agent_authorised(mode, agent_id, authorised)
            permissions.audit(db.now_iso(), "user", "profile.authorised",
                              f"{agent_id} authorised={authorised}")
            return self._send(200, {"mode": mode, "authorised_agents": agents_list})

        if path == "/api/profile/share":
            mode = self._resolve_mode(params, body)
            field = body.get("field")
            agent_id = body.get("agent_id")
            if not field or not agent_id:
                return self._error(400, "field and agent_id are required.")
            try:
                rows = profile.set_share(mode, field, agent_id,
                                         bool(body.get("granted", True)))
            except ValueError as exc:
                return self._error(400, str(exc))
            permissions.audit(db.now_iso(), "user", "profile.share",
                              f"{field} -> {agent_id} granted={bool(body.get('granted', True))}")
            return self._send(200, {"mode": mode, "shares": rows})

        if path == "/api/approvals/decide":
            approval_id = body.get("approval_id")
            decision = body.get("decision")
            if not approval_id or not decision:
                return self._error(400, "approval_id and decision are required.")
            try:
                row = permissions.decide_request(
                    approval_id, decision,
                    decided_by=body.get("decided_by") or "owner",
                    note=body.get("note") or "",
                )
            except KeyError as exc:
                return self._error(404, str(exc))
            except ValueError as exc:
                return self._error(400, str(exc))
            return self._send(200, {"approval": row,
                                    "notice": config.NO_EXECUTION_NOTICE})

        if path == "/api/memory":
            mode = self._resolve_mode(params, body)
            key = body.get("key")
            if not key:
                return self._error(400, "key is required.")
            orchestrator.remember(mode, key, body.get("value"))
            return self._send(200, {"mode": mode, "memory": orchestrator.recall(mode)})

        return self._error(404, f"No route {path}")

    # ------------------------------------------------------------ auth --
    def _auth_register(self, body: dict):
        email = (body.get("email") or "").strip()
        password = body.get("password") or ""
        kind = (body.get("kind") or "individual").strip().lower()
        display_name = (body.get("display_name") or "").strip()
        organisation = (body.get("organisation") or "").strip()

        # The invitation gate. The web surface is reachable from the
        # internet through the tunnel, so "anyone with the link may sign
        # up" is not a gate at all. A registration must carry an
        # invitation code.
        #
        # The check happens BEFORE the account is created, and the use is
        # refunded if the account turns out to be invalid, so a typo in an
        # email address does not burn a single-use code.
        #
        # Every failure returns the SAME message. Whether the code was
        # unknown, expired, revoked or already used is not disclosed,
        # because that difference would let a stranger probe which codes
        # exist.
        spent = None
        if config.INVITE_REQUIRED:
            code = (body.get("invite_code") or body.get("invitation_code") or "").strip()
            if not code:
                return self._error(
                    400,
                    "An invitation code is required to create an account.",
                )
            spent = invites.consume(code)
            if spent is None:
                return self._error(403, "That invitation code is not valid.")

        try:
            account = accounts.create_account(
                email, password, kind=kind,
                display_name=display_name, organisation=organisation,
            )
        except accounts.AuthError as exc:
            if spent is not None:
                invites.refund(spent["id"])
            return self._error(400, str(exc))

        # Give the new account its profile row for its workspace, so the
        # account is immediately usable rather than empty.
        workspace = scope.KIND_WORKSPACE.get(account["kind"], "personal")
        token = scope.set_scope(account["id"], account["kind"])
        try:
            profile.update_profile(workspace, {
                "display_name": account["display_name"],
                "summary": (f"{account['organisation']} workspace"
                            if account.get("organisation")
                            else f"{workspace} workspace"),
            })
        finally:
            scope.reset_scope(token)

        session = accounts.create_session(
            account["id"], self.headers.get("User-Agent") or ""
        )
        self._set_session_cookie(session["token"], accounts.SESSION_TTL_HOURS * 3600)
        self._set_csrf_cookie(session["csrf_token"])
        return self._send(201, {
            "account": accounts.public_account(account),
            "csrf_token": session["csrf_token"],
            "workspace": workspace,
            "notice": config.NO_EXECUTION_NOTICE,
            "demo_notice": config.DEMO_NOTICE,
        })

    # ---------------------------------------------------------- invites --
    def _admin_mint_invite(self, body: dict):
        """Mint an invitation code. Machine surface only (loopback)."""
        try:
            max_uses = int(body.get("max_uses", 1))
        except (TypeError, ValueError):
            return self._error(400, "max_uses must be a whole number.")
        if max_uses < 0:
            return self._error(400, "max_uses cannot be negative.")
        expires_in_days = body.get("expires_in_days")
        if expires_in_days is not None:
            try:
                expires_in_days = int(expires_in_days)
            except (TypeError, ValueError):
                return self._error(400, "expires_in_days must be a whole number.")
        try:
            record = invites.mint(
                label=(body.get("label") or "").strip(),
                max_uses=max_uses,
                expires_in_days=expires_in_days,
            )
        except Exception as exc:  # pragma: no cover - defensive
            return self._error(500, f"Could not mint the invitation: {exc}")
        code = record.pop("code", "")
        record.pop("code_hash", None)
        return self._send(201, {
            "invite": record,
            "code": code,
            "notice": "This code is shown once. Store it now.",
        })

    def _admin_revoke_invite(self, body: dict):
        """Revoke an invitation. Machine surface only (loopback)."""
        invite_id = (body.get("id") or "").strip()
        if not invite_id:
            return self._error(400, "id is required.")
        if not invites.revoke(invite_id):
            return self._error(404, f"No invitation with id '{invite_id}'.")
        return self._send(200, {"revoked": invite_id})

    def _auth_login(self, body: dict):
        email = (body.get("email") or "").strip()
        password = body.get("password") or ""
        try:
            account = accounts.authenticate(email, password)
        except accounts.AuthError as exc:
            return self._error(401, str(exc))
        session = accounts.create_session(
            account["id"], self.headers.get("User-Agent") or ""
        )
        self._set_session_cookie(session["token"], accounts.SESSION_TTL_HOURS * 3600)
        self._set_csrf_cookie(session["csrf_token"])
        return self._send(200, {
            "account": accounts.public_account(account),
            "csrf_token": session["csrf_token"],
            "workspace": scope.KIND_WORKSPACE.get(account["kind"], "personal"),
            "notice": config.NO_EXECUTION_NOTICE,
            "demo_notice": config.DEMO_NOTICE,
        })

    def _auth_logout(self):
        token = self._cookie(accounts.SESSION_COOKIE)
        if token:
            accounts.revoke_session(token)
        self._clear_session_cookie()
        return self._send(200, {"ok": True, "signed_out": True})

    def _auth_session(self):
        if self.account is None:
            return self._send(200, {"authenticated": False, "account": None})
        return self._send(200, {
            "authenticated": True,
            "account": accounts.public_account(self.account),
            "csrf_token": self.csrf_token,
            "workspace": scope.KIND_WORKSPACE.get(self.account_kind, "personal"),
            "notice": config.NO_EXECUTION_NOTICE,
            "demo_notice": config.DEMO_NOTICE,
        })

    # ---------------------------------------------------------- helper --
    def _workspace_conflict(self, text: str, workspace: str) -> str | None:
        """Refuse a request that clearly belongs to the other workspace.

        An individual account lives in the personal workspace and a
        business account in the business one. A request that plainly IS
        the other kind of work is refused with an explanation rather than
        being run against agents that cannot serve it.
        """
        detected = intent.detect(text)
        if detected.get("confidence") != "high":
            return None
        other = detected.get("mode")
        if other and other != workspace:
            return (
                f"This request reads as {other} work, and this account works "
                f"in the {workspace} workspace. "
                + ("Create a business account to run company work."
                   if other == "business"
                   else "Create an individual account to run personal work.")
            )
        return None

    # ----------------------------------------------------------- views --
    def _health(self) -> dict:
        try:
            payload = {
                "status": "ok",
                "service": config.PRODUCT_NAME,
                "version": config.PRODUCT_VERSION,
                "agents": db.scalar("SELECT COUNT(*) FROM agents WHERE enabled=1"),
                "modes": list(config.MODES),
                "demo_notice": config.DEMO_NOTICE,
                "notice": config.NO_EXECUTION_NOTICE,
            }
            if self._require_session():
                workspace = self._workspace()
                payload["projects"] = db.scalar(
                    "SELECT COUNT(*) FROM projects "
                    "WHERE account_id=@account AND mode=?", (workspace,))
                payload["tasks"] = db.scalar(
                    "SELECT COUNT(*) FROM tasks t "
                    "JOIN projects p ON p.id = t.project_id "
                    "WHERE t.account_id=@account AND p.account_id=@account "
                    "AND p.mode=?", (workspace,))
                payload["pending_approvals"] = permissions.pending_count(workspace)
                payload["workspace"] = workspace
            return payload
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def _meta(self) -> dict:
        meta = {
            "product": config.PRODUCT_NAME,
            "version": config.PRODUCT_VERSION,
            "modes": [
                {"id": mode, "label": config.MODE_LABELS[mode]}
                for mode in config.MODES
            ],
            "capabilities": [
                "Intent understanding", "Context and memory", "Agent discovery",
                "Task orchestration", "Negotiation", "Permission management",
                "Results management",
            ],
            "permission_levels": config.PERMISSION_LEVELS,
            "action_levels": config.ACTION_LEVELS,
            "always_gated": list(config.ALWAYS_GATED),
            # The SUBSCRIPTION PLAN catalogue. The front-end renders these
            # cards straight from this payload - it never computes a price
            # of its own. There is no free/pro split: the catalogue is the
            # whole offer.
            "plans": config.plans_public(),
            # What is being charged right now. During the launch nothing
            # is, and the client says so rather than showing a monthly
            # figure it is not taking.
            "launch": config.launch_public(),
            "currency": config.CURRENCY,
            "currency_symbol": config.CURRENCY_SYMBOL,
            "billing_interval": config.BILLING_INTERVAL,
            "agent_count": len(agents.AGENT_SPECS),
            # The money vocabulary, published so every client renders the
            # same three kinds of money the same way.
            "price_models": list(config.PRICE_MODELS),
            "quote_types": list(config.QUOTE_TYPES),
            "billing_intervals": list(config.BILLING_INTERVALS),
            # The plan that covers each workspace. The client shows the one
            # for the workspace it is in; it never computes an amount.
            "workspace_plans": {
                mode: config.plan_amount_for(mode)
                for mode in config.MODES
            },
            "plan_labels": {
                mode: config.plan_for_mode(mode)["label"]
                for mode in config.MODES
            },
            "account_kinds": list(scope.ACCOUNT_KINDS),
            # Whether registration needs an invitation code. The flag is
            # published so the sign-up form can ask for it; the code
            # itself and the invite records are never published.
            "invitation_required": bool(config.INVITE_REQUIRED),
            # The registration gate, described for the sign-up form. The
            # codes themselves and the invite records are never published.
            "registration": {
                "invitation_required": bool(config.INVITE_REQUIRED),
                "invitation_field_label": "Invitation code",
                "help": (
                    "Registration is invitation-only. Ask the operator for "
                    "a code."
                ),
            },
            # The local model, and where a research note comes from. It
            # runs on this machine and nothing leaves it.
            "llm": llm.status(),
            # The live sources this install can reach, and the vocabulary
            # every client renders a badge from. Published so a reader
            # can see WHICH public source backs a finding and what kind
            # of evidence it is.
            "live_providers": live.catalogue(),
            "evidence_classes": dict(live.EVIDENCE_CLASSES),
            "live_bases": [
                live.BASIS_LIVE,
                live.BASIS_LIVE_PRICES,
                live.BASIS_SYNTHETIC,
            ],
            # The node factories: what a node must look like, and what
            # the Concierge does with one. Published so a user can see
            # what they could add or implement.
            "node_factories": nodes.guide(),
            "demo_notice": config.DEMO_NOTICE,
            "notice": config.NO_EXECUTION_NOTICE,
            "api_base": f"http://{self.headers.get('Host', '127.0.0.1')}",
        }
        if not self.LOCAL_SURFACE:
            meta["authenticated"] = self.account is not None
            if self.account is not None:
                meta["account"] = accounts.public_account(self.account)
                meta["workspace"] = self._workspace()
        return meta

    def _project_view(self, project_id: str) -> dict:
        project = db.query_one(
            "SELECT * FROM projects WHERE account_id=@account AND id=?",
            (project_id,),
        )
        if project is None:
            return {"error": "not_found", "message": f"No project '{project_id}'."}
        tasks = db.query(
            "SELECT * FROM tasks WHERE account_id=@account AND project_id=? "
            "ORDER BY created_at", (project_id,)
        )
        for t in tasks:
            try:
                t["output"] = json.loads(t.get("output") or "{}")
            except ValueError:
                t["output"] = {}
        approvals = db.query(
            "SELECT * FROM approvals WHERE account_id=@account AND project_id=? "
            "ORDER BY requested_at", (project_id,)
        )
        quotes = orchestrator.list_quotes(project_id)
        # The research note belongs to the PROJECT as much as it belongs to
        # the request that produced it, so a project opened later still
        # shows the note once the local model has finished.
        research = None
        request_id = project.get("research_request_id")
        if request_id:
            research = llm.job_status(request_id)
            project["research"] = research
            for t in tasks:
                t["research"] = research
        return {
            "project": project,
            "research": research,
            "tasks": tasks,
            "quotes": quotes,
            "pricing": orchestrator.pricing_for(project_id, project.get("mode")),
            "approvals": approvals,
            "messages": db.query(
                "SELECT * FROM messages WHERE account_id=@account AND "
                "project_id=? ORDER BY created_at",
                (project_id,),
            ),
        }


class LocalHandler(ConciergeHandler):
    """The local surface: the machine's owner, both workspaces."""

    LOCAL_SURFACE = True
    STATIC_ROOT = RENDERER_DIR


class WebHandler(ConciergeHandler):
    """The web surface: a signed-in individual or business."""

    LOCAL_SURFACE = False
    STATIC_ROOT = WEB_DIR


def _serve_forever(host: str, port: int, handler, label: str) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    print(f"[Concierge] {label} surface on http://{host}:{port}")
    return httpd


def serve(host: str = config.HOST, port: int = config.PORT,
          web_host: str = config.WEB_HOST, web_port: int = config.WEB_PORT):
    db.init_db()
    written = agents.seed_registry()
    # The learning loop starts with the service. It is a timed pass over
    # stored ratings - it never edits code and never touches another
    # account's data.
    learning.start()
    print(f"[Concierge] database ready: {config.DB_PATH}")
    print(f"[Concierge] {written} agents in the registry")
    print(f"[Concierge] add-on origin: {ADDON_ORIGIN}")
    _llm = llm.status()
    print(
        "[Concierge] local model: "
        f"{_llm.get('model') or 'none available'} "
        f"(mode {_llm.get('mode')}). {_llm.get('note')}"
    )
    print(f"[Concierge] {config.NO_EXECUTION_NOTICE}")
    print(f"[Concierge] {config.DEMO_NOTICE}")

    local = _serve_forever(host, port, LocalHandler, "local")
    web = _serve_forever(web_host, web_port, WebHandler, "web")

    thread = threading.Thread(target=web.serve_forever, daemon=True)
    thread.start()
    try:
        local.serve_forever()
    except KeyboardInterrupt:
        print("[Concierge] shutting down")
    finally:
        local.server_close()
        web.shutdown()
        web.server_close()
        db.close_db()


if __name__ == "__main__":
    serve()
