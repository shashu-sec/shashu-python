"""Shashu <-> LlamaIndex: capture the retrieval, declare it for the next model call.

One line turns it on::

    from shashu.middleware import llamaindex as tg_llamaindex

    tg_llamaindex.install(corpus="docs_v2")

Every LlamaIndex retriever in this process then declares the nodes it returned,
and the SDK's transport attaches that declaration to the model call that
follows. The collector never touches the outgoing request: it pushes to the
retrieval bus (``shashu._bus``) and the joiner does the rest.

Unlike the LangChain side, no carrier is needed. LlamaIndex dispatches its
callbacks by ordinary method call rather than inside a per-step
``contextvars.copy_context()``, so a ``ContextVar`` write made from the
RETRIEVE event is visible to the model call that follows it -- measured
against llama-index-core 0.14.24 and held by
``tests/test_collectors.py::test_llamaindex_retriever_declares_to_the_wire``.

``nodes_to_rag_context()`` is unchanged and still exported, for callers
building a ``rag_context`` block by hand.

``pop_pending_rag_context()`` still works for anyone already using it, but it
is no longer the documented path: with :func:`install` called, the declaration
reaches the gateway on its own and nothing has to be passed to
``tg.chat.completions.create``.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from shashu.rag import declare_retrieval

logger = logging.getLogger(__name__)

#: ``rag_context.v1`` ``source`` for everything this module declares.
SOURCE = "llamaindex"

#: Used when the caller names no corpus. See the LangChain module's note: the
#: RETRIEVE payload carries nodes, not the name of the index they came from.
DEFAULT_CORPUS = "llamaindex-retriever"

# mypy sets TYPE_CHECKING True, so it never type-checks the ImportError stub.
# That stub used to rebind CBEventType to None; when llama-index-core is
# installed (allowed by the optional extra, currently 0.14.24 here) mypy
# treats CBEventType as a type and reports "Cannot assign to a type [misc]".
# The else branch is what runs at runtime and is unchanged.
if TYPE_CHECKING:
    from llama_index.core.callbacks.base_handler import (
        BaseCallbackHandler as _LlamaIndexBase,
    )
    from llama_index.core.callbacks.schema import CBEventType

    LLAMAINDEX_AVAILABLE = True
else:
    try:  # llama-index-core is an optional dependency; absent is a supported state.
        from llama_index.core.callbacks.base_handler import (
            BaseCallbackHandler as _LlamaIndexBase,
        )
        from llama_index.core.callbacks.schema import CBEventType

        LLAMAINDEX_AVAILABLE = True
    except ImportError:  # pragma: no cover - covered by the absent-arm subprocess test
        CBEventType = None
        LLAMAINDEX_AVAILABLE = False

        class _LlamaIndexBase:
            """Stand-in so this module imports without llama-index-core installed."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass


_retrieved_nodes: ContextVar[List[Dict[str, Any]]] = ContextVar(
    "_trustgate_retrieved_nodes", default=[]
)


def nodes_to_rag_context(
    nodes: List[Any],
    *,
    corpus: Optional[str] = None,
    query: Optional[str] = None,
    max_docs: int = 32,
    preview_chars: int = 600,
) -> Dict[str, Any]:
    """Convert a list of LlamaIndex `NodeWithScore` (or `BaseNode`) into
    Shashu's canonical rag_context shape.
    """
    docs_payload: List[Dict[str, Any]] = []
    for nws in nodes[:max_docs]:
        node = getattr(nws, "node", nws)
        text = (
            getattr(node, "text", None)
            or getattr(node, "get_content", lambda: str(node))()
        )
        entry: Dict[str, Any] = {"preview": str(text)[:preview_chars]}
        node_id = getattr(node, "node_id", None) or getattr(node, "id_", None)
        if node_id:
            entry["id"] = str(node_id)
        score = getattr(nws, "score", None)
        if isinstance(score, (int, float)):
            entry["score"] = float(score)
        docs_payload.append(entry)

    rag: Dict[str, Any] = {"docs": docs_payload}
    if corpus is not None:
        rag["corpus"] = corpus
    if query is not None:
        rag["query"] = query
    return rag


class ShashuLlamaIndexCallback(_LlamaIndexBase):  # type: ignore[misc,valid-type]
    """Declares every RETRIEVE it sees. Registered globally by :func:`install`.

    It can also be wired by hand into a ``CallbackManager`` when only part of a
    process should declare.
    """

    def __init__(self, corpus: Optional[str] = None) -> None:
        super().__init__(event_starts_to_ignore=[], event_ends_to_ignore=[])
        self.corpus = corpus or DEFAULT_CORPUS

    def on_event_start(  # type: ignore[override]
        self,
        event_type: Any,
        payload: Optional[Dict[str, Any]] = None,
        event_id: str = "",
        parent_id: str = "",
        **kwargs: Any,
    ) -> str:
        return event_id

    def on_event_end(  # type: ignore[override]
        self,
        event_type: Any,
        payload: Optional[Dict[str, Any]] = None,
        event_id: str = "",
        **kwargs: Any,
    ) -> None:
        if not _ENABLED or event_type != CBEventType.RETRIEVE or not payload:
            return
        # `EventPayload` is a str enum, so the plain "nodes" key finds
        # `EventPayload.NODES` -- checked by test_llamaindex_payload_key.
        nodes = payload.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            return

        # Kept for `pop_pending_rag_context()`, which predates the bus.
        _retrieved_nodes.set(nodes_to_rag_context(nodes, corpus=self.corpus)["docs"])

        query = payload.get("query_str")
        try:
            declare_retrieval(
                nodes,
                corpus=self.corpus,
                query=query if isinstance(query, str) else None,
                source=SOURCE,
            )
        except Exception as exc:  # noqa: BLE001 - a collector must not break a query
            # Type name only; node text is never logged.
            logger.warning(
                "SHASHU LlamaIndex collector dropped a retrieval: %s",
                type(exc).__name__,
            )

    def start_trace(self, trace_id: Optional[str] = None) -> None:  # type: ignore[override]
        return None

    def end_trace(  # type: ignore[override]
        self,
        trace_id: Optional[str] = None,
        trace_map: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        return None

    def pop_pending_rag_context(
        self,
        *,
        corpus: Optional[str] = None,
        query: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Pop the most recently captured retrieval result. Returns None when
        no retrieval has fired since the last pop.

        Superseded by :func:`install`, which gets the declaration to the
        gateway without the caller passing anything. Kept working because
        callers already depend on it.
        """
        docs = _retrieved_nodes.get()
        if not docs:
            return None
        _retrieved_nodes.set([])
        rag: Dict[str, Any] = {"docs": docs}
        if corpus is not None or self.corpus is not None:
            rag["corpus"] = corpus or self.corpus
        if query is not None:
            rag["query"] = query
        return rag


# --- install() -------------------------------------------------------------
#
# LlamaIndex's global handler registry is `Settings.callback_manager`. The
# handler is APPENDED to whatever is already there rather than replacing it:
# an operator who has their own tracing handler installed should not lose it by
# turning Shashu on.

_HANDLER: Optional[ShashuLlamaIndexCallback] = None
_ENABLED = False


def install(*, corpus: Optional[str] = None) -> bool:
    """Register the collector for every LlamaIndex retriever in this process.

    Returns True when the collector is live, False when llama-index-core is
    not installed -- a clean no-op, not an error.

    Idempotent: calling it again re-points the corpus and does not stack a
    second handler.
    """
    global _HANDLER, _ENABLED

    if not LLAMAINDEX_AVAILABLE:
        return False

    from llama_index.core import Settings
    from llama_index.core.callbacks import CallbackManager

    if _HANDLER is None:
        _HANDLER = ShashuLlamaIndexCallback(corpus=corpus)
    elif corpus is not None:
        _HANDLER.corpus = corpus

    manager = Settings.callback_manager
    if manager is None:
        manager = CallbackManager([])
        Settings.callback_manager = manager
    if not any(handler is _HANDLER for handler in manager.handlers):
        manager.add_handler(_HANDLER)

    _ENABLED = True
    return True


def uninstall() -> None:
    """Stop declaring, and take the handler back out of the callback manager."""
    global _ENABLED
    _ENABLED = False

    if not LLAMAINDEX_AVAILABLE or _HANDLER is None:
        return
    from llama_index.core import Settings

    manager = Settings.callback_manager
    if manager is not None and any(handler is _HANDLER for handler in manager.handlers):
        manager.remove_handler(_HANDLER)


def is_installed() -> bool:
    """True when retrievals in this process are being declared."""
    return _ENABLED
