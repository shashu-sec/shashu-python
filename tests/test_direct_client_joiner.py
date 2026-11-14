"""The ambient retrieval path, on the DOCUMENTED client — no patching anywhere.

Before this file, the joining transport was mounted by ``patch_openai`` /
``patch_anthropic`` and by nothing else, so a customer following the lead
integration (``Shashu(base_url=..., api_key="k")``) could call ``declare_retrieval()``
and send a request that carried no ``trustgate_metadata`` at all. The product
exists to see what was bound into a prompt; the recommended integration could
not declare it.

``tests/test_retrieval_bus.py`` proves the joiner itself. This file proves the
WIRING, and it re-runs that file's two zero-cost proofs against the constructed
client rather than against a bare transport, because the claim being made here
is about the client a customer actually builds.

Nothing here patches. ``patch_openai`` is not imported.
"""

from __future__ import annotations

import json

import httpx
import pytest

from shashu import AsyncShashu, Shashu, declare_retrieval, retrieval_scope
from shashu._bus import clear as bus_clear

_BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture(autouse=True)
def _clean_bus():
    bus_clear()
    yield
    bus_clear()


def _docs(nonce: str, n: int = 2) -> list[dict]:
    return [
        {"id": f"DOC-{i}", "score": 0.9 - i * 0.01, "preview": f"{nonce} " + "x" * 40}
        for i in range(n)
    ]


# --- 1. BOTH CLIENTS REACH THE WIRE ----------------------------------------


def test_declaration_reaches_the_wire_from_the_sync_client(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="tg_sk_test") as tg:
        declare_retrieval(_docs("sync"), corpus="handbook", query="q")
        tg.chat.completions.create(**_BODY)

    context = mock_gateway.only.rag_context
    assert context is not None, "a constructed client sent no rag_context"
    assert context["corpus"] == "handbook"
    assert [d["id"] for d in context["docs"]] == ["DOC-0", "DOC-1"]


async def test_declaration_reaches_the_wire_from_the_async_client(mock_gateway):
    async with AsyncShashu(base_url=mock_gateway.url, api_key="tg_sk_test") as tg:
        declare_retrieval(_docs("async"), corpus="handbook", query="q")
        await tg.chat.completions.create(**_BODY)

    context = mock_gateway.only.rag_context
    assert context is not None, "a constructed async client sent no rag_context"
    assert context["corpus"] == "handbook"
    assert [d["id"] for d in context["docs"]] == ["DOC-0", "DOC-1"]


def test_retrieval_scope_reaches_the_wire_from_the_sync_client(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        with retrieval_scope(_docs("scoped"), corpus="handbook"):
            tg.chat.completions.create(**_BODY)

    assert mock_gateway.only.rag_context is not None


# --- 2. ZERO ALLOCATION WHEN THE BUS IS EMPTY ------------------------------
#
# Both proofs from tests/test_retrieval_bus.py, re-run against the constructed
# client. Neither is a weaker substitute for the other: the byte comparison
# catches a re-serialisation that happened to round-trip to the same shape, and
# the json.loads probe catches a parse that produced no change on the wire.


def test_empty_bus_sends_byte_identical_bytes_sync(mock_gateway):
    """The bytes a constructed client sends with an empty bus are the bytes a
    plain httpx client sends."""
    with httpx.Client(base_url=mock_gateway.url) as unpatched:
        unpatched.post("/v1/chat/completions", json=_BODY)
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(**_BODY)

    baseline, joined = mock_gateway.requests
    assert joined.raw_body == baseline.raw_body
    assert joined.headers["content-length"] == baseline.headers["content-length"]


async def test_empty_bus_sends_byte_identical_bytes_async(mock_gateway):
    async with httpx.AsyncClient(base_url=mock_gateway.url) as unpatched:
        await unpatched.post("/v1/chat/completions", json=_BODY)
    async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
        await tg.chat.completions.create(**_BODY)

    baseline, joined = mock_gateway.requests
    assert joined.raw_body == baseline.raw_body
    assert joined.headers["content-length"] == baseline.headers["content-length"]


def _count_joiner_parses(monkeypatch) -> list[int]:
    """Count parses THE JOINER makes, and only those.

    ``tests/test_retrieval_bus.py`` patches ``shashu._joiner.json.loads``,
    which reaches into the shared stdlib module object and so counts every
    ``json.loads`` in the process. That was exact there — the raw transport was
    the only thing parsing. It is NOT exact here: the constructed client parses
    the gateway's RESPONSE, which is not a cost the joiner imposed and which
    would make this proof fail while proving nothing. Rebinding the name
    ``json`` inside the joiner's own module narrows the count back to the
    joiner's own lookups, which is the claim being made.
    """
    calls: list[int] = []
    real = json

    class _CountingJson:
        JSONDecodeError = json.JSONDecodeError
        dumps = staticmethod(json.dumps)

        @staticmethod
        def loads(*args, **kwargs):
            calls.append(1)
            return real.loads(*args, **kwargs)

    monkeypatch.setattr("shashu._joiner.json", _CountingJson)
    return calls


def test_empty_bus_does_not_touch_the_body_sync(monkeypatch, mock_gateway):
    """The zero-cost claim at the parser, not on the bytes."""
    calls = _count_joiner_parses(monkeypatch)

    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(**_BODY)

    assert calls == [], "the joiner parsed the body with an empty bus"


async def test_empty_bus_does_not_touch_the_body_async(monkeypatch, mock_gateway):
    calls = _count_joiner_parses(monkeypatch)

    async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
        await tg.chat.completions.create(**_BODY)

    assert calls == [], "the joiner parsed the body with an empty bus"


def test_the_parse_probe_would_notice_a_parse(monkeypatch, mock_gateway):
    """The probe above asserts an ABSENCE, so prove it can see a presence.

    With something on the bus the joiner MUST parse, and the same counter that
    reads empty in the two tests above reads non-empty here. Without this, a
    probe wired to the wrong name would pass both of them forever.
    """
    calls = _count_joiner_parses(monkeypatch)

    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(_docs("present"), corpus="handbook")
        tg.chat.completions.create(**_BODY)

    assert calls == [1]


# --- 3. SNAPSHOT AND CLEAR -------------------------------------------------


def test_declaration_reaches_only_the_next_request_sync(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(_docs("once"), corpus="handbook")
        tg.chat.completions.create(**_BODY)
        tg.chat.completions.create(**_BODY)

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None, "the declaration outlived its request"


async def test_declaration_reaches_only_the_next_request_async(mock_gateway):
    async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(_docs("once"), corpus="handbook")
        await tg.chat.completions.create(**_BODY)
        await tg.chat.completions.create(**_BODY)

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None, "the declaration outlived its request"


# --- 4. EXPLICIT BEATS AMBIENT ---------------------------------------------


def test_explicit_rag_context_wins_over_the_ambient_declaration(mock_gateway):
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "EXPLICIT-1", "preview": "the caller's own document"}],
    }
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(_docs("ambient"), corpus="ambient_corpus")
        tg.chat.completions.create(rag_context=explicit, **_BODY)

    context = mock_gateway.only.rag_context
    assert context["corpus"] == "explicit_corpus"
    assert [d["id"] for d in context["docs"]] == ["EXPLICIT-1"]


def test_the_losing_ambient_declaration_is_discarded_not_deferred(mock_gateway):
    """Decided rule: the ambient value that lost is consumed, not queued."""
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "EXPLICIT-1", "preview": "the caller's own document"}],
    }
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(_docs("ambient"), corpus="ambient_corpus")
        tg.chat.completions.create(rag_context=explicit, **_BODY)
        tg.chat.completions.create(**_BODY)

    _, second = mock_gateway.requests
    assert second.trustgate_metadata is None, (
        "the ambient declaration that lost to an explicit one turned up on the next call"
    )


async def test_explicit_rag_context_wins_over_the_ambient_declaration_async(
    mock_gateway,
):
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "EXPLICIT-1", "preview": "the caller's own document"}],
    }
    async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(_docs("ambient"), corpus="ambient_corpus")
        await tg.chat.completions.create(rag_context=explicit, **_BODY)

    assert mock_gateway.only.rag_context["corpus"] == "explicit_corpus"


# --- 5. PREFER A MISS OVER A MERGE -----------------------------------------


def test_ambiguous_ambient_state_sends_nothing_rather_than_merging(mock_gateway):
    """A declaration whose documents cannot be read sends NOTHING.

    A miss shows at the gateway as an undeclared request, which a customer can
    see and fix. A merge — filling the gap from whatever else is on the bus —
    would put another unit of work's documents on this request's audit row, and
    nothing downstream could tell.
    """

    class _Unreadable:
        """No text, no page_content, no get() — nothing the coercer recognises."""

        __slots__ = ()

    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval([_Unreadable(), _Unreadable()], corpus="handbook")
        tg.chat.completions.create(**_BODY)

    assert mock_gateway.only.trustgate_metadata is None, (
        "an unreadable declaration was merged into something sendable"
    )


def test_an_unreadable_declaration_does_not_borrow_the_previous_one(mock_gateway):
    """The miss must not be filled from an earlier, already-consumed declaration."""

    class _Unreadable:
        __slots__ = ()

    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(_docs("first"), corpus="handbook")
        tg.chat.completions.create(**_BODY)
        declare_retrieval([_Unreadable()], corpus="handbook")
        tg.chat.completions.create(**_BODY)

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None


# --- 6. THE CONTRACT'S CAPS ------------------------------------------------


def test_preview_is_capped_at_2048_characters(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(["y" * 5000], corpus="handbook")
        tg.chat.completions.create(**_BODY)

    docs = mock_gateway.only.rag_context["docs"]
    assert len(docs) == 1
    assert len(docs[0]["preview"]) == 2048


def test_docs_are_capped_at_64_newest_kept(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        declare_retrieval(
            [{"id": f"DOC-{i}", "preview": f"doc {i}"} for i in range(100)],
            corpus="handbook",
        )
        tg.chat.completions.create(**_BODY)

    docs = mock_gateway.only.rag_context["docs"]
    assert len(docs) == 64
    assert docs[0]["id"] == "DOC-36", "the OLDEST documents were kept, not the newest"
    assert docs[-1]["id"] == "DOC-99"


def test_events_are_capped_at_8_newest_kept(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        for i in range(12):
            declare_retrieval(
                [{"id": f"E{i}", "preview": f"event {i}"}], corpus="handbook"
            )
        tg.chat.completions.create(**_BODY)

    ids = [d["id"] for d in mock_gateway.only.rag_context["docs"]]
    assert ids == [f"E{i}" for i in range(4, 12)], "the oldest events were kept"


# --- 7. A CALLER-SUPPLIED TRANSPORT STILL WINS -----------------------------


def test_a_caller_supplied_transport_is_not_overridden(mock_gateway):
    """We mount the joiner by DEFAULT, never over something the customer passed.

    A customer with their own transport (a proxy, a recorder, a corporate CA
    bundle wrapper) must keep it. Silently replacing it would break the reason
    they wrote it.
    """
    seen: list[str] = []

    class _CallerTransport(httpx.HTTPTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return super().handle_request(request)

    caller = _CallerTransport()
    with Shashu(base_url=mock_gateway.url, transport=caller, api_key="k") as tg:
        assert tg._client._transport is caller
        declare_retrieval(_docs("theirs"), corpus="handbook")
        tg.chat.completions.create(**_BODY)

    assert seen, "the caller's transport was replaced"
    # Their transport does not join, so nothing is attached — and the bus is
    # NOT consumed by a transport that never ran the joiner.
    assert mock_gateway.only.trustgate_metadata is None


async def test_a_caller_supplied_async_transport_is_not_overridden(mock_gateway):
    seen: list[str] = []

    class _CallerTransport(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return await super().handle_async_request(request)

    caller = _CallerTransport()
    async with AsyncShashu(
        base_url=mock_gateway.url, transport=caller, api_key="k"
    ) as tg:
        assert tg._client._transport is caller
        await tg.chat.completions.create(**_BODY)

    assert seen, "the caller's async transport was replaced"
