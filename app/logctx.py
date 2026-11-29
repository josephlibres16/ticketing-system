"""Per-request / per-job logging context (SPEC 11.5).

ContextVars are copied per asyncio task and start empty in APScheduler worker threads, so
one job or request never sees another's ids. `bind()` always resets its tokens in `finally`.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
job: ContextVar[str | None] = ContextVar("job", default=None)
ticket_id: ContextVar[int | None] = ContextVar("ticket_id", default=None)
ticket: ContextVar[str | None] = ContextVar("ticket", default=None)

_VARS = {"request_id": request_id, "job": job, "ticket_id": ticket_id, "ticket": ticket}


@contextmanager
def bind(**kw):
    """Set the named context variables for the duration of the block."""
    unknown = set(kw) - set(_VARS)
    if unknown:
        raise TypeError(f"unknown log context keys: {sorted(unknown)}")
    tokens = [(_VARS[k], _VARS[k].set(v)) for k, v in kw.items()]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def bind_ticket(t):
    """Shortcut: bind ticket_id and ticket (number) from a Ticket row."""
    return bind(ticket_id=t.id, ticket=t.number)


def set_ticket(t) -> tuple:
    """Bind a ticket mid-function (intake only learns the ticket part-way). Undo with reset_ticket."""
    return ticket_id.set(t.id), ticket.set(t.number)


def reset_ticket(tokens: tuple) -> None:
    ticket_id.reset(tokens[0])
    ticket.reset(tokens[1])


def current() -> dict:
    """The bound, non-empty context values."""
    return {k: v.get() for k, v in _VARS.items() if v.get() is not None}
