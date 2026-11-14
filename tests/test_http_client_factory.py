"""The joiner's four properties, RE-PROVEN against the factory-built client.

``tests/test_direct_client_joiner.py`` proves them for
:class:`shashu.Shashu`. This file proves them for
:func:`shashu.shashu_http_client`, and it does NOT assume they are
inherited because the transport is shared.

That distinction has already cost this repository one release. Before 0.14.0
the joining transport was mounted by ``patch_openai`` and by nothing else, and
the retrieval-bus suite proved the joiner thoroughly — against the transport.
The DOCUMENTED client did not mount it, so every property the suite proved was
true of a code path a customer following the docs never took. A proof of the
mechanism is not a proof of the wiring, and the wiring is what a customer gets.

So: the same six sections, sync and async, against a client built by the
factory. Two of them are checked in a second place as well, and the mutation
notes below say where, because an absence-assertion whose probe is wired to the
wrong name passes forever.
"""

from __future__ import annotations

import json

import httpx
import pytest

from shashu import (
    attach_rag_context,
    declare_retrieval,
    retrieval_scope,
    shashu_async_http_client,
    shashu_http_client,
)
from shashu._bus import clear as bus_clear
from shashu.http_client import BLOCK_ENCODING_HEADER, DEFAULT_BLOCK_ENCODING

_BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
_PATH = "/v1/chat/completions"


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


# --- 1. THE DECLARATION REACHES THE WIRE -----------------------------------


def test_declaration_reaches_the_wire_from_a_factory_client(mock_gateway):
    with shashu_http_client(api_key="tg_sk_test") as client:
        declare_retrieval(_docs("sync"), corpus="handbook", query="q")
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    context = mock_gateway.only.rag_context
    assert context is not None, "a factory client sent no rag_context"
    assert context["corpus"] == "handbook"
    assert [d["id"] for d in context["docs"]] == ["DOC-0", "DOC-1"]


async def test_declaration_reaches_the_wire_from_a_factory_async_client(mock_gateway):
    async with shashu_async_http_client(api_key="tg_sk_test") as client:
        declare_retrieval(_docs("async"), corpus="handbook", query="q")
        await client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    context = mock_gateway.only.rag_context
    assert context is not None, "a factory async client sent no rag_context"
    assert [d["id"] for d in context["docs"]] == ["DOC-0", "DOC-1"]


def test_retrieval_scope_reaches_the_wire_from_a_factory_client(mock_gateway):
    with (
        shashu_http_client() as client,
        retrieval_scope(_docs("scoped"), corpus="handbook"),
    ):
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert mock_gateway.only.rag_context is not None


# --- 2. ZERO ALLOCATION WHEN THE BUS IS EMPTY ------------------------------
#
# Both proofs, re-run against a factory client. Neither substitutes for the
# other: the byte comparison catches a re-serialisation that round-tripped to
# the same shape, and the parse probe catches a parse that produced no change
# on the wire.
#
# The parse probe is PR #15's NARROWED one — it rebinds the name `json` inside
# the joiner's own module rather than patching `shashu._joiner.json.loads`,
# which reaches the shared stdlib module object and counts every `json.loads`
# in the process. The old, process-wide probe is not merely imprecise here: the
# factory client is handed to a provider SDK that parses the RESPONSE, so it
# would count parses the joiner never made and fail while proving nothing.


def test_empty_bus_sends_byte_identical_bytes_sync(mock_gateway):
    with httpx.Client() as plain:
        plain.post(f"{mock_gateway.url}{_PATH}", json=_BODY)
    with shashu_http_client() as client:
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    baseline, joined = mock_gateway.requests
    assert joined.raw_body == baseline.raw_body
    assert joined.headers["content-length"] == baseline.headers["content-length"]


async def test_empty_bus_sends_byte_identical_bytes_async(mock_gateway):
    async with httpx.AsyncClient() as plain:
        await plain.post(f"{mock_gateway.url}{_PATH}", json=_BODY)
    async with shashu_async_http_client() as client:
        await client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    baseline, joined = mock_gateway.requests
    assert joined.raw_body == baseline.raw_body
    assert joined.headers["content-length"] == baseline.headers["content-length"]


def _count_joiner_parses(monkeypatch) -> list[int]:
    """Count parses THE JOINER makes, and only those. See the section note."""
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
    calls = _count_joiner_parses(monkeypatch)

    with shashu_http_client() as client:
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert calls == [], "the joiner parsed the body with an empty bus"


async def test_empty_bus_does_not_touch_the_body_async(monkeypatch, mock_gateway):
    calls = _count_joiner_parses(monkeypatch)

    async with shashu_async_http_client() as client:
        await client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert calls == [], "the joiner parsed the body with an empty bus"


def test_the_parse_probe_would_notice_a_parse(monkeypatch, mock_gateway):
    """The two tests above assert an ABSENCE, so prove the probe sees a presence."""
    calls = _count_joiner_parses(monkeypatch)

    with shashu_http_client() as client:
        declare_retrieval(_docs("present"), corpus="handbook")
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert calls == [1]


# --- 3. SNAPSHOT AND CLEAR -------------------------------------------------


def test_declaration_reaches_only_the_next_request_sync(mock_gateway):
    with shashu_http_client() as client:
        declare_retrieval(_docs("once"), corpus="handbook")
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None, "the declaration outlived its request"


async def test_declaration_reaches_only_the_next_request_async(mock_gateway):
    async with shashu_async_http_client() as client:
        declare_retrieval(_docs("once"), corpus="handbook")
        await client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)
        await client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None, "the declaration outlived its request"


# --- 4. EXPLICIT BEATS AMBIENT ---------------------------------------------
#
# There is no `rag_context=` kwarg on a raw httpx client, so "explicit" here is
# what a caller building the body themselves writes: attach_rag_context() onto
# the body they POST. That IS the shape this factory serves — the caller drives
# a provider SDK, not our client.


def test_explicit_rag_context_wins_over_the_ambient_declaration(mock_gateway):
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "EXPLICIT-1", "preview": "the caller's own document"}],
    }
    body = attach_rag_context(dict(_BODY), explicit)
    with shashu_http_client() as client:
        declare_retrieval(_docs("ambient"), corpus="ambient_corpus")
        client.post(f"{mock_gateway.url}{_PATH}", json=body)

    context = mock_gateway.only.rag_context
    assert context["corpus"] == "explicit_corpus"
    assert [d["id"] for d in context["docs"]] == ["EXPLICIT-1"]


def test_the_losing_ambient_declaration_is_discarded_not_deferred(mock_gateway):
    """Decided rule: the ambient value that lost is consumed, not queued."""
    explicit = {
        "corpus": "explicit_corpus",
        "docs": [{"id": "EXPLICIT-1", "preview": "the caller's own document"}],
    }
    with shashu_http_client() as client:
        declare_retrieval(_docs("ambient"), corpus="ambient_corpus")
        client.post(
            f"{mock_gateway.url}{_PATH}", json=attach_rag_context(dict(_BODY), explicit)
        )
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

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
    async with shashu_async_http_client() as client:
        declare_retrieval(_docs("ambient"), corpus="ambient_corpus")
        await client.post(
            f"{mock_gateway.url}{_PATH}", json=attach_rag_context(dict(_BODY), explicit)
        )

    assert mock_gateway.only.rag_context["corpus"] == "explicit_corpus"


# --- 5. PREFER A MISS OVER A MERGE -----------------------------------------
#
# ⚠️ MUTATION NOTE. Prefer-a-miss is enforced in THREE places, not two, and
# reddening fewer than all three leaves the tests below green:
#
#   1. `shashu._bus.push`            — `if not event.get("docs"): return`
#   2. `shashu.rag.build_rag_context`— `if not docs: return None`
#   3. `shashu._joiner.join_retrieval` — `if context is None: return`
#
# (1) is the one that actually decides, and it was NOT in the two the ticket
# named. An unreadable declaration produces an event with an empty `docs`, and
# `push` drops it, so the bus stays empty and `join_retrieval` returns at its
# zero-cost guard before either of the other two gates is reached.
#
# Measured, running the two tests below against each mutant:
#
#   mutate (3) alone .................. 2 passed  (silent — proves nothing)
#   mutate (2) and (3) ................ 2 passed  (still silent)
#   mutate (1), (2) and (3) ........... 2 failed  (the honest redden)
#
# So anyone re-checking these assertions must mutate all three. Mutating the
# two the joiner is built out of is exactly the check that would report a
# working probe while the assertion was in fact unfalsifiable.


def test_ambiguous_ambient_state_sends_nothing_rather_than_merging(mock_gateway):
    """A declaration whose documents cannot be read sends NOTHING.

    A miss shows at the gateway as an undeclared request, which a customer can
    see and fix. A merge would put another unit of work's documents on this
    request's audit row, and nothing downstream could tell.
    """

    class _Unreadable:
        """No text, no page_content, no get() — nothing the coercer recognises."""

        __slots__ = ()

    with shashu_http_client() as client:
        declare_retrieval([_Unreadable(), _Unreadable()], corpus="handbook")
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert mock_gateway.only.trustgate_metadata is None, (
        "an unreadable declaration was merged into something sendable"
    )


def test_an_unreadable_declaration_does_not_borrow_the_previous_one(mock_gateway):
    """The miss must not be filled from an earlier, already-consumed declaration."""

    class _Unreadable:
        __slots__ = ()

    with shashu_http_client() as client:
        declare_retrieval(_docs("first"), corpus="handbook")
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)
        declare_retrieval([_Unreadable()], corpus="handbook")
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    first, second = mock_gateway.requests
    assert first.rag_context is not None
    assert second.trustgate_metadata is None


# --- 6. THE HEADERS, AND A CALLER-SUPPLIED TRANSPORT ------------------------


def test_the_factory_client_carries_the_context_headers(mock_gateway):
    with shashu_http_client(api_key="tg_sk_test", workflow_step="Research") as client:
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    headers = mock_gateway.only.headers
    assert headers["x-trustgate-source"] == "local_script"
    assert headers["x-trustgate-trace-id"]
    assert headers["x-trustgate-session-id"]
    assert headers["x-trustgate-workflow-step"] == "Research"
    assert headers["authorization"] == "Bearer tg_sk_test"
    assert json.loads(headers["x-trustgate-source-tool"])
    assert headers[BLOCK_ENCODING_HEADER] == DEFAULT_BLOCK_ENCODING


def test_one_client_is_one_session_and_one_trace(mock_gateway):
    """Every hop of a tool loop lands in ONE session — the ids are minted at
    construction, not per request."""
    with shashu_http_client() as client:
        for _ in range(3):
            client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    traces = {r.headers["x-trustgate-trace-id"] for r in mock_gateway.requests}
    sessions = {r.headers["x-trustgate-session-id"] for r in mock_gateway.requests}
    assert len(mock_gateway.requests) == 3
    assert len(traces) == 1
    assert len(sessions) == 1


def test_two_clients_are_two_sessions(mock_gateway):
    """The absence-assertion above would also pass if the id were a constant."""
    with shashu_http_client() as a, shashu_http_client() as b:
        a.post(f"{mock_gateway.url}{_PATH}", json=_BODY)
        b.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    first, second = mock_gateway.requests
    assert (
        first.headers["x-trustgate-session-id"]
        != second.headers["x-trustgate-session-id"]
    )


def test_an_explicit_session_id_is_used_verbatim(mock_gateway):
    with shashu_http_client(session_id="sess-abc") as client:
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert mock_gateway.only.headers["x-trustgate-session-id"] == "sess-abc"


def test_caller_headers_win_over_the_factory_defaults(mock_gateway):
    with shashu_http_client(
        headers={"x-trustgate-trace-id": "trace-of-mine"}
    ) as client:
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert mock_gateway.only.headers["x-trustgate-trace-id"] == "trace-of-mine"


def test_a_caller_supplied_transport_is_not_overridden(mock_gateway):
    """We mount the joiner by DEFAULT, never over something the customer passed."""
    seen: list[str] = []

    class _CallerTransport(httpx.HTTPTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return super().handle_request(request)

    caller = _CallerTransport()
    with shashu_http_client(transport=caller) as client:
        assert client._transport is caller
        declare_retrieval(_docs("theirs"), corpus="handbook")
        client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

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
    async with shashu_async_http_client(transport=caller) as client:
        assert client._transport is caller
        await client.post(f"{mock_gateway.url}{_PATH}", json=_BODY)

    assert seen, "the caller's async transport was replaced"
