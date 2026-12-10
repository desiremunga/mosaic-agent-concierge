"""The account scope: whose data the current request is allowed to touch.

Every row that belongs to a person or a business - profiles, projects,
tasks, messages, quotes, approvals, the audit trail, the memory - carries
an `account_id`. This module holds the account the CURRENT request is
acting as, and the data layer reads it from here.

Why a context variable rather than a parameter on every function:

  The danger in a multi-user service is not that scoping is forgotten
  while writing a new function. It is that scoping is forgotten while
  writing a new function and the query then silently returns ANOTHER
  ACCOUNT'S ROWS. A parameter with a default has exactly that failure
  mode: the default is a valid account, so the omission is invisible.

  A context variable has the opposite failure mode. There is no default
  account. A function that touches user data while no scope is set
  RAISES. So the mistake is loud, not quiet, and it cannot be introduced
  by forgetting an argument at a call site.

The scope also carries the account's ENTITLEMENT LEVEL. The level decides
which capabilities the account may use - a paid node call is a paid
capability - and it is bound here rather than passed around, so a route
that forgets to check it sees the level of the account it is actually
serving.

Thread safety: `contextvars.ContextVar` values are per-thread. The HTTP
server handles each request on its own thread, so a scope set while
serving one request is invisible to every other request. A thread that
never sets a scope sees no scope at all, and therefore cannot read
another request's data.
"""
from __future__ import annotations

import contextvars
from dataclasses import dataclass

from . import config

# The account that owns the local install - the person running the service
# on this machine, whose data the Mosaic add-on and the MCP server work
# with. It is NOT loginable through the web sign-in: it has no usable
# password, and the public web surface never resolves a session to it.
LOCAL_ACCOUNT_ID = "local"

# The workspace kinds an account can have.
KIND_INDIVIDUAL = "individual"
KIND_BUSINESS = "business"
ACCOUNT_KINDS = (KIND_INDIVIDUAL, KIND_BUSINESS)

# Which workspace each account kind operates in.
KIND_WORKSPACE = {
    KIND_INDIVIDUAL: "personal",
    KIND_BUSINESS: "business",
}

# The local install owns BOTH workspaces - it is the person running the
# service, and the Mosaic add-on switches between them. A web account gets
# the one workspace its kind implies, and cannot reach the other.
KIND_MODES = {
    "local": ("personal", "business"),
    KIND_INDIVIDUAL: ("personal",),
    KIND_BUSINESS: ("business",),
}


def allowed_modes(kind: str) -> tuple[str, ...]:
    """The workspaces an account of this kind may use."""
    return KIND_MODES.get(kind, (KIND_WORKSPACE.get(kind, "personal"),))


def mode_allowed(kind: str, mode: str) -> bool:
    return mode in allowed_modes(kind)


@dataclass(frozen=True)
class Scope:
    """Who the current request is acting as."""

    account_id: str
    kind: str = "local"
    tier: str = config.TIER_FREE

    @property
    def workspace(self) -> str:
        return KIND_WORKSPACE.get(self.kind, "personal")

    @property
    def is_pro(self) -> bool:
        """Does this account get the paid capabilities?

        During the launch NOTHING is charged, so nothing is withheld:
        every account gets the full entitlement. The level stored on the
        account row is kept for when charging switches on.
        """
        if config.LAUNCH_FREE:
            return True
        return self.tier == config.TIER_PRO


_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar(
    "ac_account_scope", default=None
)


def default_tier(account_id: str) -> str:
    """The entitlement level an account gets when nothing else says so.

    The LOCAL account is the machine's owner running the whole product, so
    it holds the full entitlement. A newly registered web account starts on
    the default level - and during the launch, when nothing is charged,
    that level carries the full entitlement for everyone.
    """
    if account_id == LOCAL_ACCOUNT_ID:
        return config.TIER_PRO
    return config.DEFAULT_TIER


def set_scope(account_id: str, kind: str = "local",
              tier: str | None = None) -> contextvars.Token:
    """Bind the current thread to an account. Returns a token for reset."""
    if tier not in config.TIERS:
        tier = default_tier(account_id)
    return _scope.set(Scope(account_id=account_id, kind=kind, tier=tier))


def reset_scope(token: contextvars.Token) -> None:
    _scope.reset(token)


def current() -> Scope:
    """The active scope. Raises if there is none.

    Raising is the point. A caller that reaches user data without a
    scope has a bug, and the correct behaviour is to fail rather than
    guess whose data it was meant to be.
    """
    scope = _scope.get()
    if scope is None:
        raise RuntimeError(
            "No account scope is bound to this request. User-owned data "
            "must never be read or written without one."
        )
    return scope


def current_or_none() -> Scope | None:
    return _scope.get()


def account_id() -> str:
    return current().account_id


def tier() -> str:
    return current().tier


def is_pro() -> bool:
    return current().is_pro
