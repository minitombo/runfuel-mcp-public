"""Request-scoped RunFuel identity for authenticated MCP tool calls."""
from __future__ import annotations

from contextvars import ContextVar

_current_principal: ContextVar[str | None] = ContextVar("runfuel_principal", default=None)
_current_scopes: ContextVar[frozenset[str]] = ContextVar("runfuel_scopes", default=frozenset())


def set_principal(principal: str | None):
    """Set the authenticated principal for the current ASGI request."""
    return _current_principal.set(principal)


def reset_principal(token) -> None:
    """Restore the previous principal after the request completes."""
    _current_principal.reset(token)


def get_principal() -> str:
    """Return the principal bound to this MCP request; fail closed if absent."""
    principal = _current_principal.get()
    if not isinstance(principal, str) or not principal:
        raise RuntimeError("A valid RunFuel user identity is required.")
    return principal



def set_scopes(scopes):
    """Bind OAuth scopes to the current authenticated request."""
    clean = frozenset(scope for scope in scopes if isinstance(scope, str))
    return _current_scopes.set(clean)


def reset_scopes(token) -> None:
    _current_scopes.reset(token)


def get_scopes() -> frozenset[str]:
    return _current_scopes.get()


def require_scope(scope: str) -> None:
    if scope not in _current_scopes.get():
        raise PermissionError(f"This operation requires the OAuth scope '{scope}'. Re-authorize RunFuel with that permission.")
