"""Join the carried retrieval declaration onto the outgoing request.

This runs inside ``_ShashuTransport.handle_request`` and
``_AsyncShashuTransport.handle_async_request`` — one implementation, both
transports, because a joiner that behaved differently on the async path is a
joiner that would be found to behave differently in production.

Four properties it has to hold, in this order:

1. **Zero cost when nothing was retrieved.** The first thing it does is a
   single ``ContextVar`` read. With an empty bus it returns before touching the
   request's headers or body at all, so the bytes on the wire are the bytes the
   unpatched client produced — asserted byte-for-byte in
   ``test_empty_bus_sends_byte_identical_bytes_sync`` and again at the parser
   in ``test_empty_bus_does_not_touch_the_body``.
2. **Explicit always wins.** A body already carrying
   ``shashu_metadata.rag_context`` is left exactly as the caller built it.
   The ambient declaration is consumed and discarded, not deferred: a
   declaration that lost this call must not turn up on the next one.
3. **Snapshot and clear.** The bus is emptied the moment it is written to a
   request. Retrieval declared for request N never reaches request N+1.
4. **Never corrupt a body it does not understand.** A non-JSON body, a
   non-object JSON body, or a streaming upload is passed through untouched and
   does NOT consume the bus — the next real model call still carries the
   declaration, and a multi-gigabyte file upload does not eat it.
"""

from __future__ import annotations

import json
import sys
from json import loads as _stdlib_loads
from typing import Any

import httpx

from shashu._bus import clear, has_events, snapshot
from shashu._config import is_disabled
from shashu.memory import attach_memory_context, build_memory_context
from shashu.rag import attach_rag_context, build_rag_context


class _ReplacementBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    """The rewritten body, as a stream both transports can send.

    ``httpx`` sends ``request.stream``, not ``request.content``, so replacing
    the bytes means replacing the stream. Implementing both protocols keeps one
    class for the sync and async paths.
    """

    def __init__(self, data: bytes) -> None:
        self._data = data

    def __iter__(self):
        yield self._data

    async def __aiter__(self):
        yield self._data


# There are two httpx distributions in play — `httpx` and the API-identical
# `httpx2` that anthropic 1.x depends on — and their stream base classes are
# disjoint. A request built by one is rewritten with a body built from the same
# one, so the stream we hand back is a type its own client will send. Keyed by
# distribution name and built once; `httpx` is seeded with the class above so
# the common path stays exactly what it was.
_REPLACEMENT_BODIES: dict[str, type] = {"httpx": _ReplacementBody}


def _replacement_body_for(request: Any) -> type:
    """The ``_ReplacementBody`` class in the httpx flavour that built ``request``."""
    name = type(request).__module__.split(".")[0]
    cached = _REPLACEMENT_BODIES.get(name)
    if cached is not None:
        return cached

    module = sys.modules.get(name)
    if module is None or not hasattr(module, "SyncByteStream"):
        return _ReplacementBody

    built = type(
        "_ReplacementBody",
        (module.SyncByteStream, module.AsyncByteStream),
        {
            "__doc__": _ReplacementBody.__doc__,
            "__init__": _ReplacementBody.__init__,
            "__iter__": _ReplacementBody.__iter__,
            "__aiter__": _ReplacementBody.__aiter__,
        },
    )
    _REPLACEMENT_BODIES[name] = built
    return built


def _readable_json_body(request: httpx.Request) -> bytes | None:
    """The request's in-memory JSON bytes, or None to leave the request alone.

    Reads ``_content`` directly rather than the ``content`` property, which
    raises ``RequestNotRead`` on a streaming upload. Consuming such a stream to
    find out whether it is JSON would break the upload.
    """
    raw = getattr(request, "_content", None)
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if raw[:1] not in (b"{", b" ", b"\t", b"\r", b"\n"):
        return None
    return bytes(raw)


def freeze_body(body: dict, *, join: bool) -> dict:
    """Join the declaration once (when the default transport is in use) and
    return the dict the retry loop will send with httpx ``json=``.

    ``join`` is false when the caller supplied their own transport.
    """
    payload = dict(body)
    if not join:
        return payload
    content = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    request = httpx.Request("POST", "https://join.invalid/", content=content)
    join_retrieval(request)
    raw = getattr(request, "_content", None)
    if isinstance(raw, (bytes, bytearray)):
        parsed = _stdlib_loads(bytes(raw))
        if isinstance(parsed, dict):
            return parsed
    return payload


def apply_declaration_to_body(body: dict) -> bool:
    """Attach the carried declaration to ``body`` once. Consumes the bus.

    Returns True when ``body`` was mutated. Called by the transport joiner and
    by the client *before* the retry loop, so every attempt of one logical
    call sends the same bytes.
    """
    if not has_events():
        return False
    if is_disabled():
        clear()
        return False
    metadata = (
        body.get("shashu_metadata")
        if isinstance(body.get("shashu_metadata"), dict)
        else {}
    )
    explicit_rag = (
        isinstance(metadata, dict) and metadata.get("rag_context") is not None
    )
    explicit_mem = (
        isinstance(metadata, dict) and metadata.get("memory_context") is not None
    )
    events = snapshot()
    clear()
    rag_events = (
        [] if explicit_rag else [e for e in events if e.get("kind") != "memory"]
    )
    mem_events = (
        [] if explicit_mem else [e for e in events if e.get("kind") == "memory"]
    )
    context = build_rag_context(rag_events) if rag_events else None
    memory_context = build_memory_context(mem_events) if mem_events else None
    if context is None and memory_context is None:
        return False
    if context is not None:
        attach_rag_context(body, context)
    if memory_context is not None:
        attach_memory_context(body, memory_context)
    return True


def join_retrieval(request: httpx.Request) -> None:
    """Attach the carried declaration to ``request``, in place. Never raises."""
    # Zero-cost guard: one ContextVar read, before the body is touched.
    if not has_events():
        return
    raw = _readable_json_body(request)
    if raw is None:
        return
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    if not isinstance(body, dict):
        return
    if not apply_declaration_to_body(body):
        return
    encoded = json.dumps(body).encode("utf-8")
    request._content = encoded
    request.stream = _replacement_body_for(request)(encoded)
    request.headers["content-length"] = str(len(encoded))
