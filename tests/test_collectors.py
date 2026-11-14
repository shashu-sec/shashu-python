"""Conformance apps for the LangChain and LlamaIndex retrieval collectors.

Every test here builds a small but REAL application — a real retriever, a real
chain, a real model call — points it at the in-repo mock gateway, and asserts
on the request that ARRIVED. A canary nonce is baked into the retrieved
document and looked for in the body, so a test cannot pass on a payload that
merely has the right shape.

The negative tests come first on purpose. If "collector not installed" can
silently look the same as "collector installed", every other assertion in this
file is worthless.

Both frameworks are optional dependencies, so every test is skipped rather
than failed when the framework is absent. The OTHER arm — that the modules
import and `install()` no-ops when the framework is genuinely not there — is
`test_collectors_without_frameworks.py`, which runs in a subprocess with the
imports blocked.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, List

import httpx
import jsonschema
import pytest

from shashu import declare_retrieval
from shashu._bus import clear as bus_clear
from shashu._bus import snapshot as bus_snapshot
from shashu.patch import _ShashuTransport

langchain_core = pytest.importorskip(
    "langchain_core", reason="langchain-core not installed"
)

_SCHEMA = json.loads(
    (
        Path(__file__).resolve().parent.parent
        / "contracts"
        / "rag_context.v1.schema.json"
    ).read_text(encoding="utf-8")
)


def assert_contract_valid(rag_context: dict) -> None:
    jsonschema.validate(instance=rag_context, schema=_SCHEMA)


def nonce() -> str:
    """A canary unique to one test run, so no assertion can match by luck."""
    return f"CANARY-{uuid.uuid4().hex[:12]}"


# --- The model call ---------------------------------------------------------
#
# A real LangChain chat model whose `_generate` makes a real HTTP request to
# the mock gateway through the SDK's joiner transport. `ChatOpenAI` would work
# too but pins a third framework package for no extra coverage: what the
# collector depends on is `BaseChatModel.generate` firing `on_chat_model_start`
# and then calling `_generate` in the same context, which is inherited machinery,
# not `ChatOpenAI`'s.

from langchain_core.callbacks import CallbackManagerForLLMRun  # noqa: E402
from langchain_core.documents import Document  # noqa: E402
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, BaseMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_core.prompts import ChatPromptTemplate  # noqa: E402
from langchain_core.retrievers import BaseRetriever  # noqa: E402
from langchain_core.runnables import RunnableLambda  # noqa: E402

from shashu.middleware import langchain as tg_langchain  # noqa: E402


class GatewayChatModel(BaseChatModel):
    """A chat model that posts to the mock gateway through the SDK transport."""

    gateway_url: str

    @property
    def _llm_type(self) -> str:
        return "trustgate-test-gateway"

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Any = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        post_to_gateway(
            self.gateway_url,
            {
                "model": "mock-model",
                "messages": [
                    {"role": "user", "content": str(m.content)} for m in messages
                ],
            },
        )
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


def post_to_gateway(url: str, body: dict) -> httpx.Response:
    """One model call, through the transport that carries the joiner."""
    with httpx.Client(base_url=url, transport=_ShashuTransport()) as client:
        return client.post("/v1/chat/completions", json=body)


class CanaryRetriever(BaseRetriever):
    """Returns one document carrying the canary."""

    canary: str

    def _get_relevant_documents(
        self, query: str, *, run_manager: Any = None, **kw: Any
    ):
        return [
            Document(
                page_content=f"{self.canary} — the retrieved policy text",
                metadata={"id": "POL-1", "score": 0.93},
            )
        ]


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_state():
    """No test inherits another's bus, carrier or installed collector."""
    bus_clear()
    tg_langchain.uninstall()
    tg_langchain._CARRIER.set(None)
    tg_langchain._PENDING_QUERIES.clear()
    yield
    bus_clear()
    tg_langchain.uninstall()
    tg_langchain._CARRIER.set(None)
    tg_langchain._PENDING_QUERIES.clear()


@pytest.fixture
def lcel_chain(mock_gateway):
    """`retriever | format | prompt | llm` — the shape that never worked."""

    def _build(canary: str):
        retriever = CanaryRetriever(canary=canary)
        prompt = ChatPromptTemplate.from_template("Answer using: {ctx}")
        llm = GatewayChatModel(gateway_url=mock_gateway.url)
        return (
            retriever
            | RunnableLambda(lambda docs: {"ctx": docs[0].page_content})
            | prompt
            | llm
        )

    return _build


# ===========================================================================
# (e) NEGATIVE — collector NOT installed
# ===========================================================================


def test_lcel_without_the_collector_sends_no_trustgate_metadata(
    mock_gateway, lcel_chain
):
    lcel_chain(nonce()).invoke("what is the policy?")
    assert mock_gateway.only.trustgate_metadata is None


def test_langchain_retriever_without_the_collector_declares_nothing(mock_gateway):
    CanaryRetriever(canary=nonce()).invoke("q")
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})
    assert mock_gateway.only.trustgate_metadata is None


# ===========================================================================
# (a) LangChain LCEL — retriever | prompt | llm. THE case this ticket exists for
# ===========================================================================


def test_lcel_chain_declares_the_retrieval(mock_gateway, lcel_chain):
    canary = nonce()
    assert tg_langchain.install(corpus="policy_docs_v2") is True

    lcel_chain(canary).invoke("what is the policy?")

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, "the LCEL chain sent no rag_context"
    assert_contract_valid(ctx)
    assert ctx["source"] == "langchain"
    assert ctx["corpus"] == "policy_docs_v2"
    assert any(canary in doc["preview"] for doc in ctx["docs"])


def test_lcel_chain_declares_nothing_once_uninstalled(mock_gateway, lcel_chain):
    """Removing the collector must put the LCEL app back to bare requests.

    This is the mutation guard for the test above: an assertion that a payload
    ARRIVES cannot be satisfied by an inert stub, but the pair proves the
    collector is what makes the difference.
    """
    tg_langchain.install(corpus="policy_docs_v2")
    tg_langchain.uninstall()

    lcel_chain(nonce()).invoke("q")

    assert mock_gateway.only.trustgate_metadata is None


def test_lcel_is_inert_without_the_carrier(mock_gateway, lcel_chain, monkeypatch):
    """The carrier is the ONLY reason LCEL works — proved by removing it.

    LangChain runs every `Runnable` step in its own `copy_context()`, so the
    push made at `on_retriever_end` never reaches the model step. With
    `_replay` neutered the collector is left with exactly the design this
    module replaced, and the request arrives bare.
    """
    tg_langchain.install(corpus="policy_docs_v2")
    monkeypatch.setattr(
        tg_langchain.ShashuLangChainCallback, "_replay", staticmethod(lambda: None)
    )

    lcel_chain(nonce()).invoke("q")

    assert mock_gateway.only.rag_context is None


def test_lcel_query_reaches_the_gateway(mock_gateway, lcel_chain):
    tg_langchain.install(corpus="policy_docs_v2")

    lcel_chain(nonce()).invoke("refinance eligibility")

    assert mock_gateway.only.rag_context["query"] == "refinance eligibility"


# ===========================================================================
# (b) RetrievalQA-style chain — retrieve, stuff, answer, in one chain
# ===========================================================================


def test_retrieval_qa_style_chain_declares_the_retrieval(mock_gateway):
    canary = nonce()
    tg_langchain.install(corpus="handbook_v1")

    retriever = CanaryRetriever(canary=canary)
    llm = GatewayChatModel(gateway_url=mock_gateway.url)
    prompt = ChatPromptTemplate.from_template(
        "Context:\n{context}\n\nQuestion: {question}"
    )

    def stuff(question: str) -> dict:
        docs = retriever.invoke(question)
        return {
            "context": "\n\n".join(d.page_content for d in docs),
            "question": question,
        }

    chain = RunnableLambda(stuff) | prompt | llm
    chain.invoke("what is the policy?")

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, "the RetrievalQA-style chain sent no rag_context"
    assert_contract_valid(ctx)
    assert ctx["source"] == "langchain"
    assert any(canary in doc["preview"] for doc in ctx["docs"])


# ===========================================================================
# (c) Retriever called OUTSIDE the model's chain
# ===========================================================================


def test_retriever_outside_any_chain_declares_to_a_separate_client_call(mock_gateway):
    canary = nonce()
    tg_langchain.install(corpus="policy_docs_v2")

    docs = CanaryRetriever(canary=canary).invoke("what is the policy?")
    assert docs, "the fixture retriever returned nothing"

    # ... any amount of unrelated code, then a call made nowhere near LangChain
    post_to_gateway(
        mock_gateway.url,
        {"model": "mock-model", "messages": [{"role": "user", "content": "hi"}]},
    )

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, "a retriever outside a chain declared nothing"
    assert_contract_valid(ctx)
    assert any(canary in doc["preview"] for doc in ctx["docs"])


def test_retriever_outside_any_chain_declares_nothing_when_uninstalled(mock_gateway):
    CanaryRetriever(canary=nonce()).invoke("q")
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})
    assert mock_gateway.only.trustgate_metadata is None


# ===========================================================================
# install() semantics
# ===========================================================================


def test_install_is_idempotent_and_does_not_stack_handlers(mock_gateway, lcel_chain):
    canary = nonce()
    tg_langchain.install(corpus="first")
    tg_langchain.install(corpus="second")
    tg_langchain.install()

    lcel_chain(canary).invoke("q")

    ctx = mock_gateway.only.rag_context
    assert ctx["corpus"] == "second", "the second install() did not re-point the corpus"
    # One document retrieved, one document declared: a stacked handler would
    # have declared it twice, and the dedupe rule is what would hide that — so
    # assert on the bus-independent fact that the SINGLE retrieval produced a
    # single doc entry.
    assert len(ctx["docs"]) == 1


def test_install_reports_true_when_langchain_is_present():
    assert tg_langchain.install() is True
    assert tg_langchain.is_installed() is True
    tg_langchain.uninstall()
    assert tg_langchain.is_installed() is False


def test_collector_fires_in_a_worker_thread(mock_gateway, lcel_chain):
    """A `.set()`-based install would be invisible here — a fresh thread runs
    in an empty context. This is why the hook is registered with a default."""
    import threading

    canary = nonce()
    tg_langchain.install(corpus="policy_docs_v2")

    def work():
        lcel_chain(canary).invoke("q")

    thread = threading.Thread(target=work)
    thread.start()
    thread.join(timeout=10)

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, "the collector did not fire on a worker thread"
    assert any(canary in doc["preview"] for doc in ctx["docs"])


def test_carrier_does_not_outlive_its_chain(mock_gateway, lcel_chain):
    """A retrieval from one chain must not attach to the NEXT chain's call.

    The second call has to be a real LangChain chain, not a bare POST. A stale
    carrier is only ever drained by `on_chat_model_start`, so a raw request
    could not observe the leak at all and the test would pass with the carrier
    reset deleted — checked by mutation.
    """
    first = nonce()
    tg_langchain.install(corpus="policy_docs_v2")

    lcel_chain(first).invoke("q")
    assert first in json.dumps(mock_gateway.requests[0].rag_context)
    mock_gateway.clear()

    # A second chain, same process, same context — and no retrieval in it.
    no_retrieval = ChatPromptTemplate.from_template(
        "just answer: {ctx}"
    ) | GatewayChatModel(gateway_url=mock_gateway.url)
    no_retrieval.invoke({"ctx": "nothing was retrieved"})

    assert mock_gateway.only.trustgate_metadata is None, (
        "the previous chain's retrieval leaked into an unrelated model call"
    )


def test_carrier_does_not_outlive_its_chain_for_a_raw_client_call(
    mock_gateway, lcel_chain
):
    """The same leak, seen from a non-LangChain call made afterwards."""
    tg_langchain.install(corpus="policy_docs_v2")

    lcel_chain(nonce()).invoke("q")
    mock_gateway.clear()

    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    assert mock_gateway.only.trustgate_metadata is None


# ===========================================================================
# (f) DOUBLE DECLARATION — collector installed AND declare_retrieval called
# ===========================================================================


def test_collector_plus_explicit_declaration_dedupes_documents(mock_gateway):
    """Both events are kept; the repeated document is carried once.

    `bus_snapshot()` is asserted BEFORE the request on purpose. Without it this
    test passes just as happily on a bus holding one event, which is what a
    collector that quietly stopped collecting produces — it would be measuring
    the absence of the very thing it is about.
    """
    canary = nonce()
    tg_langchain.install(corpus="policy_docs_v2")

    docs = CanaryRetriever(canary=canary).invoke("q")
    declare_retrieval(docs, corpus="policy_docs_v2", query="q", source="langchain")

    assert len(bus_snapshot()) == 2, (
        "the double declaration this test is about did not happen"
    )

    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    ctx = mock_gateway.only.rag_context
    assert_contract_valid(ctx)
    previews = [doc["preview"] for doc in ctx["docs"]]
    assert len(previews) == 1, f"the same document was declared twice: {previews}"
    assert canary in previews[0]


def test_dedupe_keeps_documents_the_second_event_adds(mock_gateway):
    """Only duplicate DOCS are dropped, never the whole second event."""
    canary = nonce()
    tg_langchain.install(corpus="policy_docs_v2")

    docs = CanaryRetriever(canary=canary).invoke("q")
    declare_retrieval(
        [*docs, {"id": "EXTRA-1", "preview": f"{canary} second-event-only"}],
        corpus="policy_docs_v2",
        source="langchain",
    )

    assert len(bus_snapshot()) == 2, (
        "the double declaration this test is about did not happen"
    )

    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    previews = [doc["preview"] for doc in mock_gateway.only.rag_context["docs"]]
    assert len(previews) == 2
    assert any("second-event-only" in p for p in previews)
    assert sum(canary in p and "second-event-only" not in p for p in previews) == 1


def test_dedupe_keeps_the_first_occurrence(mock_gateway):
    """Same (id, preview) twice with different scores: the FIRST is kept."""
    declare_retrieval([{"id": "D1", "preview": "same text", "score": 0.11}], corpus="c")
    declare_retrieval([{"id": "D1", "preview": "same text", "score": 0.99}], corpus="c")

    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    docs = mock_gateway.only.rag_context["docs"]
    assert len(docs) == 1
    assert docs[0]["score"] == 0.11


def test_dedupe_does_not_collapse_distinct_documents_sharing_an_id(mock_gateway):
    """Positional ids repeat across events; matching on id alone would eat one."""
    declare_retrieval(["first event body"], corpus="c")
    declare_retrieval(["second event body"], corpus="c")

    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    docs = mock_gateway.only.rag_context["docs"]
    assert {d["id"] for d in docs} == {"doc-1"}
    assert len(docs) == 2, "two different documents sharing a positional id were merged"


# ===========================================================================
# (g) TRUSTGATE_DISABLE=1
# ===========================================================================


def test_disable_makes_the_langchain_collector_inert(
    monkeypatch, mock_gateway, lcel_chain
):
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    tg_langchain.install(corpus="policy_docs_v2")

    lcel_chain(nonce()).invoke("q")

    assert mock_gateway.only.trustgate_metadata is None


def test_disable_makes_the_out_of_chain_retriever_inert(monkeypatch, mock_gateway):
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    tg_langchain.install(corpus="policy_docs_v2")

    CanaryRetriever(canary=nonce()).invoke("q")
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    assert mock_gateway.only.trustgate_metadata is None


# ===========================================================================
# The collector must never break the customer's chain
# ===========================================================================


def test_langchain_swallows_a_failing_collector(mock_gateway, lcel_chain, monkeypatch):
    """A broken collector must not take the customer's chain down.

    On the LangChain side this is belt AND braces: measured on langchain-core
    1.6.2, `handle_event` already catches whatever a handler raises and logs a
    warning, so the chain would survive even with our own guard removed. That
    is worth asserting anyway — it is the behaviour customers depend on — but
    the guard that is genuinely load-bearing is the LlamaIndex one below, and
    that is where the mutation proof lives.
    """
    tg_langchain.install(corpus="policy_docs_v2")
    monkeypatch.setattr(
        tg_langchain,
        "declare_retrieval",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    result = lcel_chain(nonce()).invoke("q")

    assert result.content == "ok", "a broken collector took the chain down with it"
    assert mock_gateway.only.trustgate_metadata is None


def test_a_failing_declaration_logs_no_document_text(
    caplog, lcel_chain, mock_gateway, monkeypatch
):
    canary = nonce()
    tg_langchain.install(corpus="policy_docs_v2")
    monkeypatch.setattr(
        tg_langchain,
        "declare_retrieval",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with caplog.at_level("DEBUG"):
        lcel_chain(canary).invoke("q")

    assert canary not in caplog.text


# ===========================================================================
# (d) LlamaIndex retriever
# ===========================================================================

llama_index_core = pytest.importorskip(
    "llama_index.core", reason="llama-index-core not installed"
)

from llama_index.core import Settings  # noqa: E402
from llama_index.core.callbacks import CallbackManager  # noqa: E402
from llama_index.core.callbacks.schema import CBEventType, EventPayload  # noqa: E402
from llama_index.core.retrievers import BaseRetriever as LlamaBaseRetriever  # noqa: E402
from llama_index.core.schema import NodeWithScore, QueryBundle, TextNode  # noqa: E402

from shashu.middleware import llamaindex as tg_llamaindex  # noqa: E402


class CanaryLlamaRetriever(LlamaBaseRetriever):
    """Returns one node carrying the canary."""

    def __init__(self, canary: str) -> None:
        super().__init__()
        self._canary = canary

    def _retrieve(self, query_bundle: QueryBundle):
        return [
            NodeWithScore(
                node=TextNode(
                    text=f"{self._canary} - the retrieved policy text", id_="NODE-1"
                ),
                score=0.87,
            )
        ]


@pytest.fixture(autouse=True)
def _clean_llamaindex_state():
    """Leave Settings.callback_manager exactly as it was found."""
    original = Settings.callback_manager
    tg_llamaindex.uninstall()
    yield
    tg_llamaindex.uninstall()
    Settings.callback_manager = original


def test_llamaindex_without_the_collector_sends_no_trustgate_metadata(mock_gateway):
    CanaryLlamaRetriever(nonce()).retrieve("q")
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})
    assert mock_gateway.only.trustgate_metadata is None


def test_llamaindex_retriever_declares_to_the_wire(mock_gateway):
    canary = nonce()
    assert tg_llamaindex.install(corpus="docs_v2") is True

    CanaryLlamaRetriever(canary).retrieve("refinance eligibility")
    post_to_gateway(
        mock_gateway.url,
        {"model": "mock-model", "messages": [{"role": "user", "content": "hi"}]},
    )

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, "the LlamaIndex retriever declared nothing"
    assert_contract_valid(ctx)
    assert ctx["source"] == "llamaindex"
    assert ctx["corpus"] == "docs_v2"
    assert any(canary in doc["preview"] for doc in ctx["docs"])


def test_llamaindex_declares_nothing_once_uninstalled(mock_gateway):
    tg_llamaindex.install(corpus="docs_v2")
    tg_llamaindex.uninstall()

    CanaryLlamaRetriever(nonce()).retrieve("q")
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    assert mock_gateway.only.trustgate_metadata is None


def test_llamaindex_uninstall_removes_the_handler_from_settings():
    tg_llamaindex.install()
    assert any(
        isinstance(h, tg_llamaindex.ShashuLlamaIndexCallback)
        for h in Settings.callback_manager.handlers
    )
    tg_llamaindex.uninstall()
    assert not any(
        isinstance(h, tg_llamaindex.ShashuLlamaIndexCallback)
        for h in Settings.callback_manager.handlers
    )


def test_llamaindex_install_keeps_an_existing_handler(mock_gateway):
    """An operator's own tracing handler must survive turning Shashu on."""

    class Other(tg_llamaindex._LlamaIndexBase):
        def __init__(self):
            super().__init__(event_starts_to_ignore=[], event_ends_to_ignore=[])

        def on_event_start(
            self, event_type, payload=None, event_id="", parent_id="", **kw
        ):
            return event_id

        def on_event_end(self, event_type, payload=None, event_id="", **kw):
            return None

        def start_trace(self, trace_id=None):
            return None

        def end_trace(self, trace_id=None, trace_map=None):
            return None

    mine = Other()
    Settings.callback_manager = CallbackManager([mine])

    tg_llamaindex.install(corpus="docs_v2")

    assert any(h is mine for h in Settings.callback_manager.handlers)
    assert len(Settings.callback_manager.handlers) == 2


def test_llamaindex_install_is_idempotent(mock_gateway):
    canary = nonce()
    tg_llamaindex.install(corpus="first")
    tg_llamaindex.install(corpus="second")

    handlers = [
        h
        for h in Settings.callback_manager.handlers
        if isinstance(h, tg_llamaindex.ShashuLlamaIndexCallback)
    ]
    assert len(handlers) == 1, "install() stacked a second handler"

    CanaryLlamaRetriever(canary).retrieve("q")
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    ctx = mock_gateway.only.rag_context
    assert ctx["corpus"] == "second"
    assert len(ctx["docs"]) == 1


def test_llamaindex_payload_key_finds_the_nodes():
    """`payload.get("nodes")` must find `EventPayload.NODES`.

    It works because EventPayload is a str enum. If that ever stops being true
    the collector goes silently inert, so it is asserted rather than assumed.
    """
    assert issubclass(EventPayload, str)
    assert {EventPayload.NODES: ["x"]}.get("nodes") == ["x"]
    assert CBEventType.RETRIEVE == "retrieve"


def test_llamaindex_collector_plus_explicit_declaration_dedupes(mock_gateway):
    canary = nonce()
    tg_llamaindex.install(corpus="docs_v2")

    nodes = CanaryLlamaRetriever(canary).retrieve("q")
    declare_retrieval(nodes, corpus="docs_v2", source="llamaindex")

    assert len(bus_snapshot()) == 2, (
        "the double declaration this test is about did not happen"
    )

    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    previews = [doc["preview"] for doc in mock_gateway.only.rag_context["docs"]]
    assert len(previews) == 1, f"the same node was declared twice: {previews}"
    assert canary in previews[0]


def test_disable_makes_the_llamaindex_collector_inert(monkeypatch, mock_gateway):
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    tg_llamaindex.install(corpus="docs_v2")

    CanaryLlamaRetriever(nonce()).retrieve("q")
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    assert mock_gateway.only.trustgate_metadata is None


def test_pop_pending_rag_context_still_works(mock_gateway):
    """The pre-bus path is not the documented one any more, but it is not broken."""
    canary = nonce()
    tg_llamaindex.install(corpus="docs_v2")
    handler = next(
        h
        for h in Settings.callback_manager.handlers
        if isinstance(h, tg_llamaindex.ShashuLlamaIndexCallback)
    )

    CanaryLlamaRetriever(canary).retrieve("q")

    rag = handler.pop_pending_rag_context(query="q")
    assert rag is not None
    assert rag["corpus"] == "docs_v2"
    assert canary in rag["docs"][0]["preview"]
    assert handler.pop_pending_rag_context() is None, "a second pop returned stale docs"


def test_llamaindex_collector_fires_in_a_worker_thread(mock_gateway):
    import threading

    canary = nonce()
    tg_llamaindex.install(corpus="docs_v2")

    def work():
        CanaryLlamaRetriever(canary).retrieve("q")
        post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})

    thread = threading.Thread(target=work)
    thread.start()
    thread.join(timeout=10)

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, "the LlamaIndex collector did not fire on a worker thread"
    assert any(canary in doc["preview"] for doc in ctx["docs"])


def test_a_failing_declaration_does_not_break_a_llamaindex_query(
    mock_gateway, monkeypatch
):
    """LlamaIndex PROPAGATES handler exceptions — measured on 0.14.24 — so the
    collector's own guard is the only thing between a bad declaration and a
    500 in the customer's application."""
    tg_llamaindex.install(corpus="docs_v2")
    monkeypatch.setattr(
        tg_llamaindex,
        "declare_retrieval",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    nodes = CanaryLlamaRetriever(nonce()).retrieve("q")

    assert len(nodes) == 1, "a broken collector took the retrieval down with it"
    post_to_gateway(mock_gateway.url, {"model": "m", "messages": []})
    assert mock_gateway.only.trustgate_metadata is None


def test_a_failing_llamaindex_declaration_logs_no_node_text(caplog, monkeypatch):
    canary = nonce()
    tg_llamaindex.install(corpus="docs_v2")
    monkeypatch.setattr(
        tg_llamaindex,
        "declare_retrieval",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with caplog.at_level("DEBUG"):
        CanaryLlamaRetriever(canary).retrieve("q")

    assert canary not in caplog.text
