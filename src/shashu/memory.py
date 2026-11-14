"""declare_memory / memory_scope — sibling of declare_retrieval. Collectors parked."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from shashu._bus import MAX_CORPUS_CHARS, MAX_DOCS, checkpoint as _bus_checkpoint
from shashu._bus import push as _bus_push
from shashu._bus import restore as _bus_restore
from shashu._config import is_disabled
from shashu.rag import _coerce_docs

MEMORY_SOURCES = (
    "sdk",
    "manual",
    "langchain",
    "llamaindex",
    "tool",
    "otel",
    "n8n",
    "provider",
    "hosted",
    "other",
)
MEMORY_SCOPES = ("agent", "crew", "tenant")


def _require_store(store: Any) -> str:
    if not isinstance(store, str) or not store.strip():
        raise ValueError(
            "declare_memory() needs a non-empty store: it is what the gateway "
            "records the items as having come from, and memory_context.v1 requires it."
        )
    return store.strip()[:MAX_CORPUS_CHARS]


def _require_scope(scope: Any) -> str:
    value = "agent" if not scope else str(scope)
    if value not in MEMORY_SCOPES:
        raise ValueError(
            f"declare_memory() scope={scope!r} is not a memory_context.v1 value. "
            f"Use one of: {', '.join(MEMORY_SCOPES)}."
        )
    return value


def _require_source(source: Any) -> str:
    if source not in MEMORY_SOURCES:
        raise ValueError(
            f"declare_memory() source={source!r} is not a memory_context.v1 value. "
            f"Use one of: {', '.join(MEMORY_SOURCES)}."
        )
    return source


def declare_memory(
    items: Any,
    *,
    store: str,
    scope: str = "agent",
    source: str = "sdk",
) -> None:
    """Declare memory items bound into the prompt. No-op when TRUSTGATE_DISABLE=1."""
    if is_disabled():
        return
    docs = [{"id": d["id"], "preview": d["preview"]} for d in _coerce_docs(items)]
    if not docs:
        return
    _bus_push(
        {
            "kind": "memory",
            "corpus": _require_store(store),
            "query": _require_scope(scope),
            "source": _require_source(source),
            "docs": docs,
        }
    )


@contextmanager
def memory_scope(
    items: Any,
    *,
    store: str,
    scope: str = "agent",
    source: str = "sdk",
):
    if is_disabled():
        yield
        return
    before = _bus_checkpoint()
    declare_memory(items, store=store, scope=scope, source=source)
    try:
        yield
    finally:
        _bus_restore(before)


def build_memory_context(events: Any) -> dict | None:
    mem = [e for e in events if e.get("kind") == "memory"]
    items = []
    seen: set[tuple[str, str]] = set()
    for event in mem:
        for doc in event.get("docs") or []:
            key = (doc["id"], doc["preview"])
            if key in seen:
                continue
            seen.add(key)
            items.append({"id": doc["id"], "preview": doc["preview"]})
    items = items[-MAX_DOCS:]
    if not items:
        return None
    stores = list(dict.fromkeys(e["corpus"] for e in mem))
    sources = {e["source"] for e in mem}
    scope = mem[-1].get("query") or "agent"
    if scope not in MEMORY_SCOPES:
        scope = "agent"
    return {
        "v": 1,
        "store": stores[0] if len(stores) == 1 else "+".join(stores)[:MAX_CORPUS_CHARS],
        "scope": scope,
        "source": sources.pop() if len(sources) == 1 else "other",
        "items": items,
    }


def attach_memory_context(body: dict, memory_context: dict) -> dict:
    if not isinstance(body, dict):
        raise TypeError("body must be a dict")
    meta = body.get("trustgate_metadata")
    if not isinstance(meta, dict):
        meta = {}
        body["trustgate_metadata"] = meta
    meta["memory_context"] = memory_context
    return body
