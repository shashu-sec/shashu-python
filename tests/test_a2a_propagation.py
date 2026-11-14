"""WP-A2A-4 / P4-a — A2A inbound-capture + outbound propagation (ADR-007 §0, §4.1).

The SDK used to MINT a fresh trace_id per process and never carry an inbound flow
forward. These tests pin the contract, with the LOCKED caller semantics (§4.1):

  * inbound capture (capture_incoming) reads x-trustgate-trace-id / -session-id /
    -hop-depth / -caller-agent-id off the served request into the contextvars Tracer;
  * the OUTBOUND gateway call (build_shashu_headers) PROPAGATES the captured trace
    (mint only at origin) + session + hop-depth (inbound+1) and FORWARDS the captured
    inbound caller (the upstream INVOKER) as caller-agent-id — NEVER this agent's own
    id (which would record a self-edge);
  * the INVOKING side (build_invocation_headers) stamps caller = THIS agent's own id —
    the one place self-id is the caller — for the message it sends to a downstream agent;
  * origin behavior (nothing captured) is byte-for-byte unchanged;
  * the client caches this agent's own id from the x-trustgate-agent-id response header
    and uses it as caller-agent-id when INVOKING a downstream agent.

All HTTP is mocked with respx — no real gateway calls.
"""

import json

import httpx
import pytest
import respx

import shashu
from shashu import AsyncShashu, Shashu, capture_incoming
from shashu.context import build_invocation_headers, build_shashu_headers
from shashu.tracer import (
    _captured_var,
    _coerce_header_map,
    _inbound_caller_var,
    _inbound_hop_depth_var,
    _parent_span_id_var,
    _parse_hop_depth,
    _session_id_var,
    _span_id_var,
    _trace_id_var,
    tracer,
)

BASE = "https://gateway.example"
CHAT_URL = f"{BASE}/v1/chat/completions"
_COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "model": "gpt-4o-mini",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hi"},
            "finish_reason": "stop",
        }
    ],
}
_MESSAGES = [{"role": "user", "content": "hello"}]

_TRACER_VARS = (
    (_trace_id_var, None),
    (_session_id_var, None),
    (_inbound_hop_depth_var, 0),
    (_inbound_caller_var, None),
    (_captured_var, False),
    (_span_id_var, None),
    (_parent_span_id_var, None),
)


@pytest.fixture(autouse=True)
def _reset_tracer_context():
    """Reset all tracer contextvars around each test so captured A2A state never
    leaks between tests (capture_incoming sets process-context vars in place)."""
    for var, default in _TRACER_VARS:
        var.set(default)
    yield
    for var, default in _TRACER_VARS:
        var.set(default)


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_parse_hop_depth():
    assert _parse_hop_depth("3") == 3
    assert _parse_hop_depth(" 4 ") == 4
    assert _parse_hop_depth(None) == 0  # absent -> origin baseline
    assert _parse_hop_depth("garbage") == 0
    assert _parse_hop_depth("-2") == 0  # negative clamps to 0


def test_coerce_header_map_lowercases_and_tolerates_junk():
    assert _coerce_header_map({"X-Foo": "1", "y": "2"}) == {"x-foo": "1", "y": "2"}
    assert _coerce_header_map(None) == {}
    assert _coerce_header_map(httpx.Headers({"X-A": "b"})) == {"x-a": "b"}


# --------------------------------------------------------------------------- #
# Inbound capture
# --------------------------------------------------------------------------- #
def test_capture_populates_store():
    captured = capture_incoming(
        {
            "x-trustgate-trace-id": "flow-1",
            "x-trustgate-session-id": "sess-1",
            "x-trustgate-hop-depth": "2",
            "x-trustgate-caller-agent-id": "agent-A",
        }
    )
    assert captured is True
    assert tracer.is_a2a_hop is True
    assert tracer.trace_id == "flow-1"
    assert tracer.session_id == "sess-1"
    assert tracer.inbound_hop_depth == 2
    assert tracer.outbound_hop_depth == 3
    assert tracer.inbound_caller_agent_id == "agent-A"  # §4.1: the upstream invoker


def test_capture_no_trace_is_origin():
    # No inbound trace -> nothing captured -> origin (header set unchanged).
    assert capture_incoming({"x-trustgate-session-id": "s"}) is False
    assert capture_incoming({}) is False
    assert capture_incoming(None) is False
    assert tracer.is_a2a_hop is False


def test_capture_is_case_insensitive():
    assert (
        capture_incoming(
            {
                "X-TrustGate-Trace-Id": "T1",
                "X-Trustgate-Session-Id": "S1",
                "X-TrustGate-Caller-Agent-Id": "A1",
            }
        )
        is True
    )
    assert tracer.trace_id == "T1"
    assert tracer.session_id == "S1"
    assert tracer.inbound_caller_agent_id == "A1"


def test_capture_accepts_httpx_headers_object():
    assert (
        capture_incoming(
            httpx.Headers({"x-trustgate-trace-id": "T2", "x-trustgate-hop-depth": "5"})
        )
        is True
    )
    assert tracer.trace_id == "T2"
    assert tracer.outbound_hop_depth == 6


def test_capture_without_hop_header_defaults_outbound_to_one():
    capture_incoming({"x-trustgate-trace-id": "f"})
    assert tracer.inbound_hop_depth == 0
    assert tracer.outbound_hop_depth == 1


def test_capture_without_caller_is_none():
    # Mid-flow but the inbound message carried no caller -> origin-of-record / caller
    # stripped: inbound_caller_agent_id is None and the gateway call omits it.
    capture_incoming({"x-trustgate-trace-id": "f", "x-trustgate-hop-depth": "1"})
    assert tracer.inbound_caller_agent_id is None


def test_capture_resets_stale_caller():
    # A second capture with no caller must NOT leak the first capture's caller.
    capture_incoming({"x-trustgate-trace-id": "f1", "x-trustgate-caller-agent-id": "A"})
    assert tracer.inbound_caller_agent_id == "A"
    capture_incoming({"x-trustgate-trace-id": "f2"})
    assert tracer.inbound_caller_agent_id is None


# --------------------------------------------------------------------------- #
# Outbound gateway call (the headline: propagate trace, FORWARD the inbound caller)
# --------------------------------------------------------------------------- #
def test_outbound_propagates_captured_trace_not_minted():
    capture_incoming(
        {
            "x-trustgate-trace-id": "flow-xyz",
            "x-trustgate-session-id": "sess-1",
            "x-trustgate-hop-depth": "2",
            "x-trustgate-caller-agent-id": "agent-A",
        }
    )
    h = build_shashu_headers()
    assert h["x-trustgate-trace-id"] == "flow-xyz"  # PROPAGATED, not a fresh uuid
    assert h["x-trustgate-session-id"] == "sess-1"
    assert h["x-trustgate-hop-depth"] == "3"  # inbound 2 + 1


def test_outbound_forwards_inbound_caller_not_self():
    # §4.1 LOCKED: on B's gateway call, caller-agent-id = the INVOKER (A), forwarded
    # from the inbound message — never B's own id (no self-edge).
    capture_incoming(
        {
            "x-trustgate-trace-id": "F",
            "x-trustgate-caller-agent-id": "agent-A",
            "x-trustgate-hop-depth": "1",
        }
    )
    h = build_shashu_headers()
    assert h["x-trustgate-caller-agent-id"] == "agent-A"


def test_origin_mints_trace_and_emits_no_lineage_headers():
    # Byte-for-byte back-compat: origin (no capture) mints a trace and emits NONE
    # of the A2A lineage headers.
    h = build_shashu_headers()
    assert "x-trustgate-trace-id" in h  # minted
    assert h["x-trustgate-trace-id"] != "flow-xyz"
    assert "x-trustgate-session-id" not in h
    assert "x-trustgate-caller-agent-id" not in h
    assert "x-trustgate-hop-depth" not in h


def test_caller_agent_id_omitted_when_no_inbound_caller():
    # Mid-flow but the inbound message carried no caller -> propagate trace/hop but
    # omit caller-agent-id (gateway treats it as caller-stripped; never self).
    capture_incoming({"x-trustgate-trace-id": "f", "x-trustgate-hop-depth": "1"})
    h = build_shashu_headers()
    assert h["x-trustgate-trace-id"] == "f"
    assert h["x-trustgate-hop-depth"] == "2"
    assert "x-trustgate-caller-agent-id" not in h


def test_session_omitted_when_not_propagated():
    capture_incoming(
        {"x-trustgate-trace-id": "f", "x-trustgate-caller-agent-id": "A"}
    )  # no inbound session
    h = build_shashu_headers()
    assert "x-trustgate-session-id" not in h
    assert h["x-trustgate-caller-agent-id"] == "A"  # forwarded invoker
    assert h["x-trustgate-hop-depth"] == "1"


def test_span_and_capture_propagate_trace_and_lineage_together():
    capture_incoming(
        {
            "x-trustgate-trace-id": "FLOW",
            "x-trustgate-session-id": "S",
            "x-trustgate-hop-depth": "1",
            "x-trustgate-caller-agent-id": "A",
        }
    )
    with tracer.span("work"):
        h = build_shashu_headers()
    assert h["x-trustgate-trace-id"] == "FLOW"  # span inherits captured trace
    assert "x-trustgate-span-id" in h
    assert h["x-trustgate-session-id"] == "S"
    assert h["x-trustgate-caller-agent-id"] == "A"  # forwarded invoker, not self
    assert h["x-trustgate-hop-depth"] == "2"


def test_all_header_keys_lowercase_when_midflow():
    capture_incoming(
        {
            "x-trustgate-trace-id": "t",
            "x-trustgate-session-id": "s",
            "x-trustgate-hop-depth": "1",
            "x-trustgate-caller-agent-id": "a",
        }
    )
    h = build_shashu_headers()
    for k in h:
        assert k == k.lower(), "header keys must stay lowercase for gateway parity"


# --------------------------------------------------------------------------- #
# Invoking side — build_invocation_headers stamps caller = SELF (§4.1)
# --------------------------------------------------------------------------- #
def test_build_invocation_headers_stamps_caller_self_at_origin():
    # At origin A invokes B: A stamps caller = A (self), trace minted as the flow root,
    # hop-depth = 1, no session.
    h = build_invocation_headers(caller_agent_id="agent-A")
    assert h["x-trustgate-caller-agent-id"] == "agent-A"
    assert "x-trustgate-trace-id" in h
    assert h["x-trustgate-hop-depth"] == "1"
    assert "x-trustgate-session-id" not in h


def test_build_invocation_headers_propagates_served_flow():
    # Mid-flow: B (serving flow F at inbound depth 1) invokes C. B stamps caller = B
    # (self), propagates F + session, hop-depth = inbound+1 = 2.
    capture_incoming(
        {
            "x-trustgate-trace-id": "F",
            "x-trustgate-session-id": "S",
            "x-trustgate-hop-depth": "1",
            "x-trustgate-caller-agent-id": "agent-A",
        }
    )
    h = build_invocation_headers(caller_agent_id="agent-B")
    assert h["x-trustgate-trace-id"] == "F"  # served flow propagated
    assert (
        h["x-trustgate-caller-agent-id"] == "agent-B"
    )  # B stamps ITSELF as the invoker of C
    assert h["x-trustgate-session-id"] == "S"
    assert h["x-trustgate-hop-depth"] == "2"


def test_build_invocation_headers_explicit_overrides():
    h = build_invocation_headers(
        caller_agent_id="me", trace_id="T", session_id="S", hop_depth=5
    )
    assert h == {
        "x-trustgate-trace-id": "T",
        "x-trustgate-caller-agent-id": "me",
        "x-trustgate-hop-depth": "5",
        "x-trustgate-session-id": "S",
    }


def test_a2a_caller_chain_end_to_end():
    # The full §4.1 chain, header-level: A(origin) invokes B; B captures + invokes C.
    # A->B edge: B's gateway call forwards caller = A.
    a_to_b = build_invocation_headers(caller_agent_id="agent-A", trace_id="FLOW")
    capture_incoming(a_to_b)
    b_gateway = build_shashu_headers()
    assert b_gateway["x-trustgate-trace-id"] == "FLOW"
    assert (
        b_gateway["x-trustgate-caller-agent-id"] == "agent-A"
    )  # B forwards A (A->B edge)
    assert b_gateway["x-trustgate-hop-depth"] == "2"  # inbound 1 + 1

    # B->C edge: B stamps ITSELF when invoking C; C's gateway call forwards caller = B.
    b_to_c = build_invocation_headers(caller_agent_id="agent-B")
    assert b_to_c["x-trustgate-caller-agent-id"] == "agent-B"
    assert b_to_c["x-trustgate-trace-id"] == "FLOW"  # same flow
    capture_incoming(b_to_c)
    c_gateway = build_shashu_headers()
    assert (
        c_gateway["x-trustgate-caller-agent-id"] == "agent-B"
    )  # C forwards B (B->C edge)
    assert c_gateway["x-trustgate-hop-depth"] == "3"


# --------------------------------------------------------------------------- #
# incoming() context manager scopes capture
# --------------------------------------------------------------------------- #
def test_incoming_context_manager_scopes_capture():
    with tracer.incoming(
        {
            "x-trustgate-trace-id": "T",
            "x-trustgate-session-id": "S",
            "x-trustgate-caller-agent-id": "A",
        }
    ) as captured:
        assert captured is True
        assert tracer.is_a2a_hop is True
        assert tracer.inbound_caller_agent_id == "A"
        assert build_shashu_headers()["x-trustgate-trace-id"] == "T"
    # Restored on exit -> origin again, no lineage leakage into the next request.
    assert tracer.is_a2a_hop is False
    assert tracer.inbound_caller_agent_id is None
    h = build_shashu_headers()
    assert h["x-trustgate-trace-id"] != "T"  # minted fresh
    assert "x-trustgate-session-id" not in h
    assert "x-trustgate-caller-agent-id" not in h


# --------------------------------------------------------------------------- #
# Self-agent-id acquisition + caching (sync + async) — used to stamp INVOCATIONS
# --------------------------------------------------------------------------- #
@respx.mock
def test_self_agent_id_cached_from_response_and_used_for_invocation():
    route = respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, json=_COMPLETION, headers={"x-trustgate-agent-id": "gw-reported"}
        )
    )
    tg = Shashu(base_url=BASE, api_key="k", agent_id="explicit-seed")
    # Mid-flow: the gateway call FORWARDS the captured inbound caller (A), not self.
    capture_incoming(
        {
            "x-trustgate-trace-id": "flow-A",
            "x-trustgate-hop-depth": "1",
            "x-trustgate-caller-agent-id": "upstream-A",
        }
    )

    tg.chat.completions.create(model="m", messages=_MESSAGES)
    first = route.calls[0].request.headers
    assert first["x-trustgate-trace-id"] == "flow-A"  # propagated, not minted
    assert (
        first["x-trustgate-caller-agent-id"] == "upstream-A"
    )  # forwarded invoker, NOT self
    assert tg._agent_id == "gw-reported"  # response refreshed self-id cache

    # The cached self-id is what THIS agent stamps when it invokes a downstream agent.
    inv = tg.build_invocation_headers()
    assert (
        inv["x-trustgate-caller-agent-id"] == "gw-reported"
    )  # caller = self (invoking side)
    assert inv["x-trustgate-trace-id"] == "flow-A"  # served flow propagated
    assert inv["x-trustgate-hop-depth"] == "2"
    tg.close()


def test_client_invocation_headers_raises_when_self_unknown():
    tg = Shashu(base_url=BASE, api_key="k")  # no agent_id seed
    with pytest.raises(ValueError):
        tg.build_invocation_headers()
    tg.close()


@respx.mock
def test_self_agent_id_cached_even_on_blocked_response():
    # A 403 still carries x-trustgate-agent-id; cache it before raising.
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            403,
            json={"error": {"message": "blocked", "code": "403"}, "choices": []},
            headers={"x-trustgate-agent-id": "gw-reported"},
        )
    )
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(shashu.ShashuPolicyViolation):
        tg.chat.completions.create(model="m", messages=_MESSAGES)
    assert tg._agent_id == "gw-reported"
    tg.close()


@respx.mock
async def test_async_self_agent_id_cached_from_response():
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, json=_COMPLETION, headers={"x-trustgate-agent-id": "gw-async"}
        )
    )
    async with AsyncShashu(base_url=BASE, api_key="k") as atg:
        await atg.chat.completions.create(model="m", messages=_MESSAGES)
        assert atg._agent_id == "gw-async"
        # Async client also exposes the invoking-side helper (caller = self).
        inv = atg.build_invocation_headers()
        assert inv["x-trustgate-caller-agent-id"] == "gw-async"


@respx.mock
def test_origin_client_call_emits_no_lineage_headers():
    # At the client layer with no capture, the request carries none of the A2A
    # LINEAGE headers. It does carry a session: until 0.16.0 this test asserted the
    # session was absent too, which pinned the defect where every run of an agent
    # merged into one gateway-derived session (tests/test_session_at_origin.py).
    route = respx.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=_COMPLETION)
    )
    tg = Shashu(base_url=BASE, api_key="k", agent_id="seeded")
    tg.chat.completions.create(model="m", messages=_MESSAGES)
    sent = route.calls.last.request.headers
    assert (
        "x-trustgate-caller-agent-id" not in sent
    )  # origin: no caller even with self-id seeded
    assert (
        sent["x-trustgate-session-id"] == tg._session_id
    )  # the client's own, minted at construction
    assert "x-trustgate-hop-depth" not in sent
    assert "x-trustgate-trace-id" in sent  # still minted
    tg.close()


def test_exports():
    for name in (
        "capture_incoming",
        "build_shashu_headers",
        "build_invocation_headers",
    ):
        assert hasattr(shashu, name)
        assert name in shashu.__all__
    assert json.loads(json.dumps("ok"))  # sanity: module import path is clean
