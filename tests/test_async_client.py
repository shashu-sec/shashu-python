"""Tests for AsyncShashu (Phase 1 — async client, sync untouched).

All HTTP is mocked with respx; no real provider/gateway calls.
"""

import asyncio
import json

import httpx
import pytest
import respx

from shashu import AsyncShashu, Shashu
from shashu.exceptions import ShashuPolicyViolation
from shashu.tracer import tracer

BASE = "https://gateway.example"
CHAT_URL = f"{BASE}/v1/chat/completions"
AUDIT_URL = f"{BASE}/v1/audit/events"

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


def _tg_headers_subset(headers: httpx.Headers) -> dict:
    """Only the Shashu-controlled headers (ignore httpx transport headers
    like host/accept-encoding/content-length which are identical anyway)."""
    keep = ("authorization", "user-agent")
    return {
        k.lower(): v
        for k, v in headers.items()
        if k.lower().startswith("x-trustgate-")
        or k.lower().startswith("x-trustlog-")
        or k.lower() in keep
    }


@respx.mock
async def test_async_headers_match_sync():
    """AsyncShashu emits the same Shashu headers as the sync client.

    Both calls run inside one tracer.span() so trace_id/span_id are
    deterministic and directly comparable. Both clients are given the same
    session_id: since 0.16.0 each client mints its own session, so two clients
    are two sessions by design.
    """
    route = respx.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=_COMPLETION)
    )

    with tracer.span("parity"):
        tg = Shashu(base_url=BASE, api_key="tg_sk_test", session_id="parity")
        tg.chat.completions.create(model="m", messages=_MESSAGES)
        sync_headers = _tg_headers_subset(route.calls.last.request.headers)
        tg.close()

        atg = AsyncShashu(base_url=BASE, api_key="tg_sk_test", session_id="parity")
        await atg.chat.completions.create(model="m", messages=_MESSAGES)
        async_headers = _tg_headers_subset(route.calls.last.request.headers)
        await atg.aclose()

    assert async_headers == sync_headers
    assert async_headers["authorization"] == "Bearer tg_sk_test"
    assert async_headers["user-agent"].startswith("trustgate-python/")


@respx.mock
async def test_async_tracer_propagates_across_await():
    """tracer.span() context (contextvars) survives await boundaries."""
    route = respx.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=_COMPLETION)
    )

    async def nested(tg: AsyncShashu):
        await asyncio.sleep(0)  # force a real await/scheduler hop
        await tg.chat.completions.create(model="m", messages=_MESSAGES)

    atg = AsyncShashu(base_url=BASE, api_key="k")
    with tracer.span("outer") as span_id:
        trace_id = tracer.trace_id
        await nested(atg)
    await atg.aclose()

    req = route.calls.last.request
    assert req.headers["x-trustgate-trace-id"] == trace_id
    assert req.headers["x-trustgate-span-id"] == span_id


@respx.mock
async def test_async_chat_returns_body():
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_COMPLETION))
    async with AsyncShashu(base_url=BASE, api_key="k") as atg:
        resp = await atg.chat.completions.create(model="m", messages=_MESSAGES)
    assert resp == _COMPLETION


@respx.mock
async def test_async_403_raises_policy_violation():
    """403 parity with the sync client: raises ShashuPolicyViolation with error.message."""
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            403,
            json={
                "error": {
                    "message": "blocked by policy",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "403",
                },
                "choices": [],
            },
        )
    )
    atg = AsyncShashu(base_url=BASE, api_key="k")
    with pytest.raises(ShashuPolicyViolation) as ei:
        await atg.chat.completions.create(model="m", messages=_MESSAGES)
    await atg.aclose()
    assert "blocked by policy" in str(ei.value)
    assert ei.value.status_code == 403


@respx.mock
async def test_async_audit_events():
    audit_resp = {"transaction_id": "t1", "is_threat": False, "audit_action": "log"}
    route = respx.post(AUDIT_URL).mock(
        return_value=httpx.Response(200, json=audit_resp)
    )

    async with AsyncShashu(base_url=BASE, api_key="k") as atg:
        out = await atg.audit.events(
            source="ms_copilot",
            conversation={"response": "hi"},
            external_event_id="e1",
            session_id="s1",
        )

    assert out == audit_resp
    sent = json.loads(route.calls.last.request.content)
    assert sent["source"] == "ms_copilot"
    assert sent["external_event_id"] == "e1"
    assert sent["session_id"] == "s1"
    assert sent["conversation"] == {"response": "hi"}


async def test_async_context_manager_closes():
    atg = AsyncShashu(base_url=BASE, api_key="k")
    async with atg:
        assert not atg._client.is_closed
    assert atg._client.is_closed
