"""Request-scoped authenticated principal context."""
from contextvars import ContextVar

_current_principal: ContextVar[str | None] = ContextVar("runfuel_principal", default=None)


def set_principal(principal: str | None):
    if principal is not None and (not isinstance(principal, str) or not principal or len(principal) > 256):
        raise ValueError("Invalid authenticated principal.")
    return _current_principal.set(principal)


def reset_principal(token) -> None:
    _current_principal.reset(token)


def get_principal() -> str:
    value = _current_principal.get()
    if not value:
        raise RuntimeError("No authenticated RunFuel user is bound to this MCP request.")
    return value
