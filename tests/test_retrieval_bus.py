"""The retrieval bus, the joiner, and the caps — proved against a mock gateway.

Every test here drives a real httpx transport against the in-repo mock gateway
(``tests/mock_gateway.py``) and asserts on the bytes that ARRIVED, not on the
SDK's internal state. A test that asserted `snapshot()` returned the right
events would pass even if the joiner never wrote anything to the wire, which is
the failure this file exists to make impossible.

The first test is the negative one on purpose: with no ``declare_retrieval``
call the arriving request must carry no ``trustgate_metadata`` at all. Every
other assertion in this file is worthless if that one can silently pass.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import jsonschema
import pytest

from shashu import declare_retrieval, retrieval_scope
from shashu._bus import MAX_DOCS, MAX_EVENTS, MAX_PREVIEW_CHARS
from shashu._bus import clear as bus_clear
from shashu._bus import snapshot as bus_snapshot
from shashu.patch import _AsyncShashuTransport, _ShashuTransport
from shashu.rag import COERCIONS

_SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent / "contracts" / "rag_context.v1.schema.json"
)
_SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))

_BODY = {"model": "mock-model", "messages": [{"role": "user", "content": "hi"}]}


def assert_contract_valid(rag_context: dict) -> None:
    """Hold a payload to the vendored copy of the gateway's wire contract."""
    jsonschema.validate(instance=rag_context, schema=_SCHEMA)


@pytest.fixture(autouse=True)
def _clean_bus():
    """No test inherits another test's declaration."""
    bus_clear()
    yield
    bus_clear()


@pytest.fixture
def sync_post(mock_gateway):
    """POST through the SYNC joiner transport; returns the httpx response."""

    def _post(body: dict | None = None, path: str = "/v1/chat/completions", **kwargs):
        with httpx.Client(
            base_url=mock_gateway.url, transport=_ShashuTransport()
        ) as client:
            return client.post(path, json=_BODY if body is None else body, **kwargs)

    return _post


@pytest.fixture
def async_post(mock_gateway):
    """POST through the ASYNC joiner transport; returns the httpx response."""

    async def _post(
        body: dict | None = None, path: str = "/v1/chat/completions", **kwargs
    ):
        async with httpx.AsyncClient(
            base_url=mock_gateway.url, transport=_AsyncShashuTransport()
        ) as client:
            return await client.post(
                path, json=_BODY if body is None else body, **kwargs
            )

    return _post


@pytest.fixture
def patched_openai(mock_gateway):
    """A real openai client routed at the mock gateway through the sync joiner.

    Restores ``openai.OpenAI.__init__`` AND ``_make_status_error`` afterwards:
    patch_openai rebinds both process-wide, and a leaked patch would silently
    route unrelated tests or re-type their errors.
    """
    import openai

    from shashu.patch import patch_openai

    original = openai.OpenAI.__init__
    original_status_error = openai.OpenAI._make_status_error
    try:
        patch_openai(base_url=mock_gateway.url)
        yield openai.OpenAI(api_key="tg_sk_test")
    finally:
        openai.OpenAI.__init__ = original
        openai.OpenAI._make_status_error = original_status_error


def _docs(nonce: str, n: int = 2, preview_len: int = 40) -> list[dict]:
    return [
        {
            "id": f"DOC-{i}",
            "score": 0.9 - i * 0.01,
            "preview": f"{nonce} " + ("x" * preview_len),
        }
        for i in range(n)
    ]


# --- 1. NEGATIVE: nothing declared, nothing sent ---------------------------


def test_no_declaration_sends_no_trustgate_metadata_sync(mock_gateway, sync_post):
    sync_post()
    assert mock_gateway.only.trustgate_metadata is None


async def test_no_declaration_sends_no_trustgate_metadata_async(
    mock_gateway, async_post
):
    await async_post()
    assert mock_gateway.only.trustgate_metadata is None


def test_no_declaration_sends_no_trustgate_metadata_through_openai(
    mock_gateway, patched_openai
):
    patched_openai.chat.completions.create(
        model="mock-model", messages=[{"role": "user", "content": "hi"}]
    )
    assert mock_gateway.only.trustgate_metadata is None


# --- 2. declare_retrieval reaches the gateway, schema-valid, with the canary -


def test_declared_retrieval_arrives_and_validates_sync(mock_gateway, sync_post):
    nonce = "canary-sync-8f21"
    declare_retrieval(
        _docs(nonce), corpus="policy_docs_v2", query="refinance eligibility"
    )

    sync_post()

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, "the bus was populated but nothing reached the gateway"
    assert_contract_valid(ctx)
    assert ctx["corpus"] == "policy_docs_v2"
    assert ctx["query"] == "refinance eligibility"
    assert ctx["source"] == "manual"
    assert ctx["v"] == 1
    assert all(nonce in d["preview"] for d in ctx["docs"])


async def test_declared_retrieval_arrives_and_validates_async(mock_gateway, async_post):
    nonce = "canary-async-3b90"
    declare_retrieval(_docs(nonce), corpus="policy_docs_v2")

    await async_post()

    ctx = mock_gateway.only.rag_context
    assert ctx is not None
    assert_contract_valid(ctx)
    assert all(nonce in d["preview"] for d in ctx["docs"])


def test_declared_retrieval_arrives_through_openai(mock_gateway, patched_openai):
    nonce = "canary-openai-77c2"
    declare_retrieval(_docs(nonce), corpus="handbook")

    patched_openai.chat.completions.create(
        model="mock-model", messages=[{"role": "user", "content": "hi"}]
    )

    ctx = mock_gateway.only.rag_context
    assert ctx is not None
    assert_contract_valid(ctx)
    assert nonce in ctx["docs"][0]["preview"]


def test_retrieval_scope_declares_for_the_block(mock_gateway, sync_post):
    nonce = "canary-scope-11aa"
    with retrieval_scope(_docs(nonce), corpus="handbook", query="pto"):
        sync_post()

    ctx = mock_gateway.only.rag_context
    assert ctx is not None
    assert_contract_valid(ctx)
    assert nonce in ctx["docs"][0]["preview"]


def test_retrieval_scope_does_not_outlive_the_block(mock_gateway, sync_post):
    with retrieval_scope(_docs("inside"), corpus="handbook"):
        pass
    sync_post()
    assert mock_gateway.only.trustgate_metadata is None


# --- 3. EXPLICIT WINS ------------------------------------------------------


def test_explicit_rag_context_wins_over_the_bus(mock_gateway):
    """The caller's own block arrives unmodified even with a populated bus."""
    from shashu.client import Shashu

    explicit = {
        "corpus": "explicit_corpus",
        "query": "explicit query",
        "docs": [{"id": "E-1", "score": 0.5, "preview": "explicit-canary-0c31"}],
    }
    declare_retrieval(_docs("ambient-should-lose"), corpus="ambient_corpus")

    client = Shashu(
        base_url=mock_gateway.url, api_key="k", transport=_ShashuTransport()
    )
    try:
        client.chat.completions.create(
            model="mock-model",
            messages=[{"role": "user", "content": "hi"}],
            rag_context=explicit,
        )
    finally:
        client.close()

    ctx = mock_gateway.only.rag_context
    assert ctx == explicit, "the ambient bus overwrote the caller's explicit block"


def test_explicit_rag_context_wins_on_the_raw_transport(mock_gateway, sync_post):
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "E-1", "preview": "explicit-canary"}],
    }
    declare_retrieval(_docs("ambient-should-lose"), corpus="ambient_corpus")

    sync_post({**_BODY, "trustgate_metadata": {"rag_context": explicit}})

    assert mock_gateway.only.rag_context == explicit


def test_losing_to_an_explicit_block_still_consumes_the_bus(mock_gateway, sync_post):
    """The ambient declaration is discarded, not deferred to the next call."""
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "E-1", "preview": "explicit-canary"}],
    }
    declare_retrieval(_docs("ambient-should-lose"), corpus="ambient_corpus")

    sync_post({**_BODY, "trustgate_metadata": {"rag_context": explicit}})
    mock_gateway.clear()
    sync_post()

    assert mock_gateway.only.trustgate_metadata is None


def test_explicit_block_leaves_sibling_metadata_alone(mock_gateway, sync_post):
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "E-1", "preview": "explicit-canary"}],
    }
    declare_retrieval(_docs("ambient"), corpus="ambient_corpus")

    sync_post(
        {
            **_BODY,
            "trustgate_metadata": {"rag_context": explicit, "sibling": "untouched"},
        }
    )

    assert mock_gateway.only.trustgate_metadata == {
        "rag_context": explicit,
        "sibling": "untouched",
    }


# --- 4. SNAPSHOT-AND-CLEAR -------------------------------------------------


def test_declaration_reaches_only_the_next_request_sync(mock_gateway, sync_post):
    declare_retrieval(_docs("once-only-sync"), corpus="handbook")

    sync_post()
    sync_post()

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None


async def test_declaration_reaches_only_the_next_request_async(
    mock_gateway, async_post
):
    declare_retrieval(_docs("once-only-async"), corpus="handbook")

    await async_post()
    await async_post()

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None


# --- 5. CONCURRENCY --------------------------------------------------------


async def test_eight_interleaved_tasks_never_cross_contaminate(
    mock_gateway, async_post
):
    async def one(i: int) -> None:
        nonce = f"task-nonce-{i:02d}"
        declare_retrieval([f"{nonce} document body"], corpus=f"corpus-{i}")
        await asyncio.sleep(0.01 * ((i % 4) + 1))  # interleave the tasks
        await async_post({**_BODY, "metadata": {"task": i}})

    await asyncio.gather(*(one(i) for i in range(8)))

    assert len(mock_gateway.requests) == 8
    for recorded in mock_gateway.requests:
        i = recorded.body["metadata"]["task"]
        ctx = recorded.rag_context
        assert ctx is not None, f"task {i} lost its declaration"
        assert_contract_valid(ctx)
        assert ctx["corpus"] == f"corpus-{i}"
        previews = " ".join(d["preview"] for d in ctx["docs"])
        assert f"task-nonce-{i:02d}" in previews
        others = {f"task-nonce-{j:02d}" for j in range(8)} - {f"task-nonce-{i:02d}"}
        assert not any(o in previews for o in others), (
            f"task {i} saw another task's docs"
        )


# --- 6. OVERSIZE -----------------------------------------------------------


def test_oversize_declaration_is_capped_to_the_contract(mock_gateway, sync_post):
    declare_retrieval(
        [{"id": f"D-{i}", "preview": "z" * 5000} for i in range(100)],
        corpus="huge",
    )

    sync_post()

    ctx = mock_gateway.only.rag_context
    assert len(ctx["docs"]) == MAX_DOCS == 64
    assert all(len(d["preview"]) == MAX_PREVIEW_CHARS == 2048 for d in ctx["docs"])
    assert_contract_valid(ctx)


def test_more_than_eight_events_keeps_the_most_recent(mock_gateway, sync_post):
    for i in range(MAX_EVENTS + 4):
        declare_retrieval([f"event-{i:02d} body"], corpus="handbook")

    assert len(bus_snapshot()) == MAX_EVENTS

    sync_post()

    previews = " ".join(d["preview"] for d in mock_gateway.only.rag_context["docs"])
    assert "event-11 body" in previews, "the newest event was dropped"
    assert "event-00 body" not in previews, "the oldest event was kept"


def test_doc_cap_spans_events_and_keeps_the_newest(mock_gateway, sync_post):
    declare_retrieval([f"old-{i}" for i in range(40)], corpus="handbook")
    declare_retrieval([f"new-{i}" for i in range(40)], corpus="handbook")

    sync_post()

    previews = [d["preview"] for d in mock_gateway.only.rag_context["docs"]]
    assert len(previews) == MAX_DOCS
    assert "new-39" in previews
    assert "old-0" not in previews


# --- 7. ZERO COST ----------------------------------------------------------


def test_empty_bus_sends_byte_identical_bytes_sync(mock_gateway):
    """With an empty bus the joiner must not read, parse or re-serialise."""
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "z": 1,
        "a": 2,
    }

    with httpx.Client(
        base_url=mock_gateway.url, transport=httpx.HTTPTransport()
    ) as unpatched:
        unpatched.post("/v1/chat/completions", json=body)
    with httpx.Client(
        base_url=mock_gateway.url, transport=_ShashuTransport()
    ) as patched:
        patched.post("/v1/chat/completions", json=body)

    baseline, joined = mock_gateway.requests
    assert joined.raw_body == baseline.raw_body
    assert joined.headers["content-length"] == baseline.headers["content-length"]


async def test_empty_bus_sends_byte_identical_bytes_async(mock_gateway):
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "z": 1,
        "a": 2,
    }

    async with httpx.AsyncClient(
        base_url=mock_gateway.url, transport=httpx.AsyncHTTPTransport()
    ) as unpatched:
        await unpatched.post("/v1/chat/completions", json=body)
    async with httpx.AsyncClient(
        base_url=mock_gateway.url, transport=_AsyncShashuTransport()
    ) as patched:
        await patched.post("/v1/chat/completions", json=body)

    baseline, joined = mock_gateway.requests
    assert joined.raw_body == baseline.raw_body
    assert joined.headers["content-length"] == baseline.headers["content-length"]


def test_empty_bus_does_not_touch_the_body(monkeypatch, mock_gateway, sync_post):
    """The zero-cost claim, asserted at the parser rather than on the bytes."""
    calls = []
    real_loads = json.loads
    monkeypatch.setattr(
        "shashu._joiner.json.loads",
        lambda *a, **k: (calls.append(1), real_loads(*a, **k))[1],
    )

    sync_post()

    assert calls == [], "the joiner parsed the body with an empty bus"


def test_non_json_and_streaming_bodies_are_left_alone(mock_gateway):
    declare_retrieval(["some retrieved text"], corpus="handbook")

    with httpx.Client(
        base_url=mock_gateway.url, transport=_ShashuTransport()
    ) as client:
        client.post("/v1/chat/completions", content=b"not json at all")

    recorded = mock_gateway.only
    assert recorded.raw_body == b"not json at all"


def test_streaming_upload_is_not_consumed(mock_gateway):
    declare_retrieval(["some retrieved text"], corpus="handbook")

    def chunks():
        yield b'{"model":'
        yield b'"m"}'

    with httpx.Client(
        base_url=mock_gateway.url, transport=_ShashuTransport()
    ) as client:
        client.post("/v1/chat/completions", content=chunks())

    assert mock_gateway.only.raw_body == b'{"model":"m"}'


# --- 8. COERCION -----------------------------------------------------------


class _LangChainDocument:
    def __init__(self, page_content, metadata=None):
        self.page_content = page_content
        self.metadata = metadata or {}


class _TextNode:
    def __init__(self, text, metadata=None):
        self.text = text
        self.metadata = metadata or {}


class _NodeWithScore:
    def __init__(self, node, score=None):
        self.node = node
        self.score = score


class _PreviewObject:
    def __init__(self, preview):
        self.preview = preview


_COERCION_CASES = {
    "string": (
        "a bare string document",
        {"preview": "a bare string document"},
    ),
    "mapping": (
        {"id": "M-1", "score": 0.42, "text": "mapping via text key"},
        {"id": "M-1", "score": 0.42, "preview": "mapping via text key"},
    ),
    "scored_node": (
        _NodeWithScore(_TextNode("llamaindex node body", {"id": "LI-1"}), score=0.77),
        {"id": "LI-1", "score": 0.77, "preview": "llamaindex node body"},
    ),
    "langchain_document": (
        _LangChainDocument("langchain page content", {"id": "LC-1", "score": 0.31}),
        {"id": "LC-1", "score": 0.31, "preview": "langchain page content"},
    ),
    "text_node": (
        _TextNode("bare text node body", {"id": "TN-1"}),
        {"id": "TN-1", "preview": "bare text node body"},
    ),
    "preview_object": (
        _PreviewObject("object carrying preview"),
        {"preview": "object carrying preview"},
    ),
}


def test_every_coercion_rule_has_a_case():
    """Adding a framework's document type is one table entry plus one test."""
    assert {rule.name for rule in COERCIONS} == set(_COERCION_CASES)


@pytest.mark.parametrize("rule_name", sorted(_COERCION_CASES))
def test_coercion(rule_name, mock_gateway, sync_post):
    doc, expected = _COERCION_CASES[rule_name]
    declare_retrieval([doc], corpus="handbook")

    sync_post()

    ctx = mock_gateway.only.rag_context
    assert ctx is not None, f"{rule_name} coerced to nothing"
    assert_contract_valid(ctx)
    got = ctx["docs"][0]
    for key, value in expected.items():
        assert got[key] == value, f"{rule_name}: {key}"


def test_unrecognisable_documents_are_dropped_not_stringified(mock_gateway, sync_post):
    declare_retrieval(
        [object(), 42, {"id": "K-1", "preview": "kept"}], corpus="handbook"
    )

    sync_post()

    docs = mock_gateway.only.rag_context["docs"]
    assert [d["preview"] for d in docs] == ["kept"]


def test_a_declaration_with_nothing_coercible_sends_nothing(mock_gateway, sync_post):
    declare_retrieval([object(), 42], corpus="handbook")

    sync_post()

    assert mock_gateway.only.trustgate_metadata is None


# --- 9. LEAK GUARD ---------------------------------------------------------


def test_declaration_without_a_model_call_sends_nothing(mock_gateway):
    declare_retrieval(
        [{"id": "SECRET-1", "preview": "patient ssn 123-45-6789"}], corpus="ehr"
    )
    assert mock_gateway.requests == [], "declare_retrieval made an outbound request"


def test_declaration_without_a_model_call_touches_no_file(tmp_path, monkeypatch):
    """No disk either: the bus is memory-only."""
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.rglob("*"))
    declare_retrieval(
        [{"id": "S-1", "preview": "patient ssn 123-45-6789"}], corpus="ehr"
    )
    assert set(tmp_path.rglob("*")) == before


def test_declaration_logs_no_document_text(caplog):
    import logging

    with caplog.at_level(logging.DEBUG):
        declare_retrieval(
            [{"id": "S-1", "preview": "patient ssn 123-45-6789"}], corpus="ehr"
        )
    assert "123-45-6789" not in caplog.text


# --- 10. TRUSTGATE_DISABLE=1 -----------------------------------------------


def test_disable_makes_declare_retrieval_a_noop(monkeypatch, mock_gateway, sync_post):
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")

    declare_retrieval(_docs("must-not-appear"), corpus="handbook")
    assert bus_snapshot() == ()

    sync_post()
    assert mock_gateway.only.trustgate_metadata is None


def test_disable_makes_the_joiner_inert(monkeypatch, mock_gateway, sync_post):
    """A bus populated BEFORE the kill switch flipped is still not sent."""
    declare_retrieval(_docs("declared-before-disable"), corpus="handbook")
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")

    sync_post()

    assert mock_gateway.only.trustgate_metadata is None


def test_disable_makes_retrieval_scope_a_noop(monkeypatch, mock_gateway, sync_post):
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")

    with retrieval_scope(_docs("must-not-appear"), corpus="handbook"):
        sync_post()

    assert mock_gateway.only.trustgate_metadata is None


# --- API-boundary errors ---------------------------------------------------


def test_blank_corpus_is_a_call_site_error():
    with pytest.raises(ValueError, match="corpus"):
        declare_retrieval(["doc"], corpus="")


def test_unknown_source_is_a_call_site_error():
    with pytest.raises(ValueError, match="source"):
        declare_retrieval(["doc"], corpus="handbook", source="my_framework")


def test_sources_tuple_matches_the_contract_enum():
    """rag.SOURCES restates the schema's enum; this is what stops it drifting."""
    from shashu.rag import SOURCES

    assert list(SOURCES) == _SCHEMA["properties"]["source"]["enum"]


def test_vendored_schema_is_the_copy_we_took():
    """The vendored copy is not edited locally — see contracts/README.md.

    Nothing here can reach the gateway repo, so this cannot prove the copy is
    CURRENT. It proves it is UNMODIFIED, which is the half that is checkable:
    a hand-widened schema would otherwise let this suite bless a payload the
    gateway rejects.
    """
    import hashlib

    digest = hashlib.sha256(_SCHEMA_PATH.read_bytes()).hexdigest()
    assert digest == "8c9729f6c243061710387d63f8f43301bb2472abffdf3aa2808979dce6305b26"


def test_every_contract_source_value_is_accepted(mock_gateway, sync_post):
    for source in _SCHEMA["properties"]["source"]["enum"]:
        bus_clear()
        mock_gateway.clear()
        declare_retrieval(["doc"], corpus="handbook", source=source)
        sync_post()
        assert_contract_valid(mock_gateway.only.rag_context)
