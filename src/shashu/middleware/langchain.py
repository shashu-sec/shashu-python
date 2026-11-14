"""Shashu <-> LangChain: capture the retrieval, declare it for the next model call.

One line turns it on::

    from shashu.middleware import langchain as tg_langchain

    tg_langchain.install(corpus="policy_docs_v2")

From then on every LangChain retriever in this process declares what it
returned, and the SDK's transport attaches that declaration to the model call
that follows -- LCEL, a ``RetrievalQA``-shaped chain, or a retriever called
nowhere near a chain at all. Nothing needs to be passed to ``invoke``, no
``config={"callbacks": [...]}``, and the collector never touches the outgoing
request: it pushes to the retrieval bus (``shashu._bus``) and the joiner
does the rest.

``lc_documents_to_rag_context()`` is unchanged and still exported, for callers
building a ``rag_context`` block by hand.

---------------------------------------------------------------------------
Why this is not simply "push at on_retriever_end"
---------------------------------------------------------------------------

Every ``Runnable`` step LangChain executes runs inside its OWN
``contextvars.copy_context()``. Measured against langchain-core 1.6.2: in
``retriever | prompt | llm``, a ``ContextVar`` write made from
``on_retriever_end`` is invisible both to the ``llm`` step and to the caller --
the retriever's write lands in a sibling copy that is discarded when the step
returns. A collector that only pushed to the bus there would be **silently
inert for LCEL**, which is the exact shape this module exists to support.
``tests/test_collectors.py::test_lcel_is_inert_without_the_carrier`` holds that
by disabling the carrier and watching the request arrive bare.

So capture happens in two places, and each is independently correct:

* **The direct push.** ``on_retriever_end`` declares immediately. That is
  enough when the retriever is invoked on its own (``retriever.invoke(q)``
  outside any chain) -- measured to reach the wire, because a bare retriever
  invocation is not wrapped in a sequence's per-step copy.
* **The carrier.** ``on_chain_start`` seeds a plain mutable list into a
  ``ContextVar`` *before* the per-step copies are taken, so every step of the
  chain shares that one list object. ``on_retriever_end`` appends to it --
  mutating a shared object, which crosses the copy boundary that ``.set()``
  cannot -- and ``on_chat_model_start`` / ``on_llm_start`` replay it into the
  bus from inside the model step's own context, the same context the HTTP call
  is made in.

When both paths survive, the same documents are declared twice. That is not a
defect to be prevented here; it is the same double declaration a customer
creates by installing a collector *and* calling ``declare_retrieval()``, and it
is resolved in one place -- ``build_rag_context()`` de-duplicates documents by
``(id, preview)``, keeping the first occurrence.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Dict, List, Optional

from shashu._bus import MAX_EVENTS
from shashu.rag import declare_retrieval

logger = logging.getLogger(__name__)

#: ``rag_context.v1`` ``source`` for everything this module declares.
SOURCE = "langchain"

#: Used when the caller names no corpus. ``rag_context.v1`` requires a
#: non-empty ``corpus`` and the retriever callback carries no index name, so
#: the honest answer is "a LangChain retriever, index unnamed" rather than a
#: guess that would misattribute the documents to a real index.
DEFAULT_CORPUS = "langchain-retriever"

try:  # langchain-core is an optional dependency; absent is a supported state.
    from langchain_core.callbacks import BaseCallbackHandler as _LangChainBase
    from langchain_core.tracers.context import register_configure_hook

    LANGCHAIN_AVAILABLE = True
except ImportError:  # pragma: no cover - covered by the absent-arm subprocess test
    register_configure_hook = None  # type: ignore[assignment]
    LANGCHAIN_AVAILABLE = False

    class _LangChainBase:  # type: ignore[no-redef]
        """Stand-in so this module imports without langchain-core installed.

        The handler class stays importable and its document handling stays
        testable; what goes away is any way for LangChain to CALL it, which is
        correct -- LangChain is not there.
        """


def lc_documents_to_rag_context(
    documents: List[Any],
    *,
    corpus: Optional[str] = None,
    query: Optional[str] = None,
    max_docs: int = 32,
    preview_chars: int = 600,
) -> Dict[str, Any]:
    """Convert a list of LangChain `Document` objects into Shashu's canonical
    rag_context shape.

    Each Document's `page_content` becomes the `preview`; `metadata.source`
    or `metadata.id` becomes the doc `id`; `metadata.score` or `.relevance`
    becomes the doc `score` when numeric.
    """
    docs_payload: List[Dict[str, Any]] = []
    for doc in documents[:max_docs]:
        page = getattr(doc, "page_content", None)
        if page is None:
            page = str(doc)
        entry: Dict[str, Any] = {"preview": str(page)[:preview_chars]}
        metadata = getattr(doc, "metadata", None) or {}
        if isinstance(metadata, dict):
            doc_id = metadata.get("source") or metadata.get("id")
            if doc_id:
                entry["id"] = str(doc_id)
            score = metadata.get("score")
            if score is None:
                score = metadata.get("relevance")
            if isinstance(score, (int, float)):
                entry["score"] = float(score)
        docs_payload.append(entry)

    rag: Dict[str, Any] = {"docs": docs_payload}
    if corpus is not None:
        rag["corpus"] = corpus
    if query is not None:
        rag["query"] = query
    return rag


# --- The carrier -----------------------------------------------------------
#
# A list, deliberately: it is MUTATED, never re-`set()`, because mutation is
# the only write that crosses LangChain's per-step `copy_context()` boundary.
# Its lifetime is one outermost chain run -- seeded at that chain's start and
# dropped at its end, so a retrieval from one chain cannot attach itself to a
# model call in the next one.

_CARRIER: ContextVar[Optional[List[tuple]]] = ContextVar(
    "trustgate_langchain_carrier", default=None
)

#: Queries seen at ``on_retriever_start``, read back at ``on_retriever_end``,
#: which is not given the query. Keyed by the retriever's own run id and
#: removed as soon as that run ends or errors, so this never grows with
#: traffic.
_PENDING_QUERIES: Dict[str, str] = {}


def _remember_query(run_id: Any, query: Any) -> None:
    if not isinstance(query, str):
        return
    if len(_PENDING_QUERIES) >= MAX_EVENTS:
        # A start with no matching end (a crash between them) would otherwise
        # leak one entry per retrieval for the life of the process.
        _PENDING_QUERIES.clear()
    _PENDING_QUERIES[str(run_id)] = query


def _take_query(run_id: Any) -> Optional[str]:
    return _PENDING_QUERIES.pop(str(run_id), None)


class ShashuLangChainCallback(_LangChainBase):  # type: ignore[misc,valid-type]
    """Declares every retrieval it sees. Registered globally by :func:`install`.

    It can also be passed per call the ordinary way --
    ``chain.invoke(x, config={"callbacks": [ShashuLangChainCallback()]})`` --
    which is the right shape when only one chain in a process should declare.
    """

    def __init__(self, corpus: Optional[str] = None) -> None:
        self.corpus = corpus or DEFAULT_CORPUS

    # -- chain lifecycle: seed and drop the carrier --------------------------

    def on_chain_start(  # type: ignore[override]
        self,
        serialized: Dict[str, Any],
        inputs: Any,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        # Runs BEFORE the sequence takes its per-step context copies, so the
        # list seeded here is the one every step sees.
        if _ENABLED and _CARRIER.get() is None:
            _CARRIER.set([])

    def on_chain_end(  # type: ignore[override]
        self,
        outputs: Any,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        self._drop_carrier(parent_run_id)

    def on_chain_error(  # type: ignore[override]
        self,
        error: BaseException,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        self._drop_carrier(parent_run_id)

    @staticmethod
    def _drop_carrier(parent_run_id: Optional[Any]) -> None:
        """Clear the carrier the OUTERMOST chain seeded, and only that one.

        Nested chains inherit the outer list; clearing on their end would strip
        a declaration the model call still needs. ``parent_run_id is None`` is
        what identifies the run that owns the list.
        """
        if parent_run_id is None:
            _CARRIER.set(None)

    # -- retrieval ------------------------------------------------------------

    def on_retriever_start(  # type: ignore[override]
        self,
        serialized: Dict[str, Any],
        query: str,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        if _ENABLED:
            _remember_query(run_id, query)

    def on_retriever_error(  # type: ignore[override]
        self,
        error: BaseException,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        _take_query(run_id)

    def on_retriever_end(  # type: ignore[override]
        self,
        documents: Any,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        if not _ENABLED:
            return
        query = _take_query(run_id)
        docs = list(documents or ())
        if not docs:
            return
        capture = (docs, self.corpus, query)
        # Path 1: declare here. Correct when the retriever was invoked outside
        # a chain, where this context IS the caller's.
        _declare(capture)
        # Path 2: hand it to the chain's shared list for the model step to
        # replay, because path 1's write does not cross a sequence's copy.
        carrier = _CARRIER.get()
        if carrier is not None:
            carrier.append(capture)
            del carrier[:-MAX_EVENTS]

    # -- model start: replay the carrier into the model step's own context ----

    def on_chat_model_start(  # type: ignore[override]
        self,
        serialized: Dict[str, Any],
        messages: Any,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        self._replay()

    def on_llm_start(  # type: ignore[override]
        self,
        serialized: Dict[str, Any],
        prompts: Any,
        *,
        run_id: Any = None,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        self._replay()

    @staticmethod
    def _replay() -> None:
        """Declare everything the chain has retrieved so far.

        The carrier is NOT emptied: a chain that calls the model twice bound
        the same retrieved documents into both prompts, and both calls should
        say so. The bus is snapshot-and-cleared per request, so each call
        carries them exactly once.
        """
        if not _ENABLED:
            return
        for capture in _CARRIER.get() or ():
            _declare(capture)


def _declare(capture: tuple) -> None:
    """One capture onto the bus. Never raises into the customer's chain."""
    docs, corpus, query = capture
    try:
        declare_retrieval(docs, corpus=corpus, query=query, source=SOURCE)
    except Exception as exc:  # noqa: BLE001 - a collector must not break a chain
        # Type name only. Neither the documents nor the query is ever logged;
        # the one place document text goes is the request to the gateway.
        logger.warning(
            "SHASHU LangChain collector dropped a retrieval: %s", type(exc).__name__
        )


# --- install() -------------------------------------------------------------
#
# langchain-core's supported global-handler mechanism is
# `register_configure_hook(context_var, inheritable)`: `_configure` adds
# `context_var.get()` to every callback manager it builds.
#
# The ContextVar is registered with `default=<the handler>` rather than being
# `.set()` at install time, and that difference is the whole point. `.set()`
# writes into the CALLING context only: measured on langchain-core 1.6.2, an
# install done that way is invisible to a `threading.Thread` target, because a
# fresh thread runs in an empty context -- so the collector would be silently
# inert on any threaded server. A `default=` answers `.get()` in every context,
# including one that inherited nothing.
#
# `register_configure_hook` has no counterpart that unregisters, and reaching
# into langchain's private `_configure_hooks` list to do it would break on any
# release that reshapes it. `uninstall()` therefore flips `_ENABLED` instead:
# the handler stays attached to callback managers and does nothing.

_HANDLER: Optional[ShashuLangChainCallback] = None
_HOOK_REGISTERED = False
_ENABLED = False


def install(*, corpus: Optional[str] = None) -> bool:
    """Register the collector for every LangChain retriever in this process.

    Returns True when the collector is live, False when langchain-core is not
    installed -- in which case this is a clean no-op, not an error. A library
    that made ``import shashu`` fail on a machine without LangChain would be
    worse than one that quietly has nothing to collect.

    Idempotent: calling it again re-points the corpus and does not stack a
    second handler.
    """
    global _HANDLER, _HOOK_REGISTERED, _ENABLED

    if not LANGCHAIN_AVAILABLE:
        return False

    if _HANDLER is None:
        _HANDLER = ShashuLangChainCallback(corpus=corpus)
    elif corpus is not None:
        _HANDLER.corpus = corpus

    if not _HOOK_REGISTERED:
        handler_var: ContextVar = ContextVar(
            "trustgate_langchain_handler", default=_HANDLER
        )
        register_configure_hook(handler_var, True)
        _HOOK_REGISTERED = True

    _ENABLED = True
    return True


def uninstall() -> None:
    """Stop declaring: every capture point becomes a no-op.

    The handler stays registered with langchain-core, because that registration
    is one-way. What stops is the collecting.
    """
    global _ENABLED
    _ENABLED = False


def is_installed() -> bool:
    """True when retrievals in this process are being declared."""
    return _ENABLED
