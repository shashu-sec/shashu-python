"""The ambient retrieval bus: what was retrieved, waiting for the model call.

A customer calls :func:`shashu.declare_retrieval` where their retrieval
happens — in a repository method, a tool, a graph node — and the SDK carries
that declaration to the gateway on the next model call, wherever that call is
made from. This module is the carrier, and it is deliberately the smallest
thing that can be: a :class:`contextvars.ContextVar` holding a tuple of events.

**Why a tuple and not a list.** ``asyncio`` gives every task a *copy* of the
context, but a copy of a context still points at the same mutable objects. A
list that tasks appended to would be one shared list, and eight concurrent
requests would see each other's documents — the exact cross-contamination this
carries the most risk of. Storing an immutable tuple forces every mutation
through :func:`ContextVar.set`, which writes only into the calling task's own
context. ``tests/test_retrieval_bus.py`` proves it with eight interleaved
tasks.

**What this module will not do.** No disk, no network, no logging of document
text — not at DEBUG, not in an error path. The only place a preview ever goes
is the body of the request to the customer's own gateway.

Caps are the contract's, not the gateway's current behaviour: previews are
bound at 2048 characters (``rag_context.v1``'s ``maxLength``) rather than the
600 the gateway truncates at today, because that mismatch is a gateway-side
defect tracked separately and the SDK speaks the contract.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

#: At most this many separate declarations are carried at once. A caller that
#: retrieves in a loop would otherwise grow the bus without bound.
MAX_EVENTS = 8

#: ``rag_context.v1`` ``docs.maxItems``. Counted across ALL carried events, not
#: per event, because the joiner emits one ``docs`` array.
MAX_DOCS = 64

#: ``rag_context.v1`` ``docs.items.properties.preview.maxLength``.
MAX_PREVIEW_CHARS = 2048

#: ``rag_context.v1`` ``corpus.maxLength`` / ``query.maxLength``.
MAX_CORPUS_CHARS = 256
MAX_QUERY_CHARS = 4096

#: One retrieval declaration: ``{"corpus", "query", "source", "docs"}``.
RetrievalEvent = dict[str, Any]

_BUS: ContextVar[tuple[RetrievalEvent, ...]] = ContextVar("trustgate_retrieval_bus")


def _current() -> tuple[RetrievalEvent, ...]:
    return _BUS.get(())


def push(event: RetrievalEvent) -> None:
    """Append one declaration, then trim to the caps, newest first.

    Trimming keeps the MOST RECENT and drops the oldest, never the reverse: the
    declaration nearest the model call is the one that describes the prompt
    being sent. Applied uniformly, that means an oversized single declaration
    keeps its tail — 100 documents in one call are carried as the last 64.
    """
    if not event.get("docs"):
        return
    _BUS.set(_trim((*_current(), event)))


def snapshot() -> tuple[RetrievalEvent, ...]:
    """The declarations carried right now, already trimmed to the caps."""
    return _current()


def clear() -> None:
    """Drop everything carried. Called by the joiner once it has consumed."""
    _BUS.set(())


def has_events() -> bool:
    """Cheap emptiness check — the joiner's zero-cost guard.

    One ``ContextVar.get`` and a truthiness test. Nothing here reads a request,
    a header or a body, which is what makes the no-retrieval path free.
    """
    return bool(_current())


def checkpoint() -> tuple[RetrievalEvent, ...]:
    """Capture the current state so :func:`restore` can put it back."""
    return _current()


def restore(state: tuple[RetrievalEvent, ...]) -> None:
    """Return the bus to a captured state (``retrieval_scope``'s block exit)."""
    _BUS.set(state)


def _trim(events: tuple[RetrievalEvent, ...]) -> tuple[RetrievalEvent, ...]:
    """Enforce MAX_EVENTS then MAX_DOCS, keeping the newest of each."""
    events = events[-MAX_EVENTS:]

    budget = MAX_DOCS
    kept: list[RetrievalEvent] = []
    for event in reversed(events):
        if budget <= 0:
            break
        docs = event["docs"]
        if len(docs) > budget:
            event = {**event, "docs": docs[-budget:]}
            budget = 0
        else:
            budget -= len(docs)
        kept.append(event)
    kept.reverse()
    return tuple(kept)
