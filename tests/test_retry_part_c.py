"""Part C: busy-retry capture harness (11 scenarios)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from shashu import Shashu, declare_retrieval
from shashu.retry import RetryPolicy

BASE = "https://gateway.example"
CHAT = f"{BASE}/v1/chat/completions"
MSG = [{"role": "user", "content": "hi"}]


def _ok():
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ]
        },
    )


def _busy():
    return httpx.Response(
        503,
        json={
            "error": {
                "message": "The gateway is busy. Retry after the advertised wait.",
                "code": "gateway_busy",
            }
        },
        headers={"Retry-After": "0", "x-should-retry": "true"},
    )


def _429():
    return httpx.Response(
        429,
        json={"error": {"message": "slow", "type": "rate_limit_exceeded"}},
        headers={"Retry-After": "0", "x-should-retry": "true"},
    )


def _500():
    return httpx.Response(500, json={"error": {"message": "boom"}})


@pytest.fixture
def nosleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda d: None)


def _bodies(route):
    return [c.request.content for c in route.calls]


def _header_maps(route):
    return [{k.lower(): v for k, v in c.request.headers.items()} for c in route.calls]


def _same_except_auth(h0, h1):
    skip = {"authorization", "content-length", "host"}
    return {k: v for k, v in h0.items() if k not in skip} == {
        k: v for k, v in h1.items() if k not in skip
    }


@respx.mock
def test_c1_503_then_200_byte_identical(nosleep):
    route = respx.post(CHAT).mock(side_effect=[_busy(), _ok()])
    declare_retrieval(
        [{"id": "d", "text": "CANARY", "score": 0.1}], corpus="c1", query="q"
    )
    with Shashu(base_url=BASE, api_key="shashu_sk_test") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 2
    assert _bodies(route)[0] == _bodies(route)[1]
    assert _same_except_auth(*_header_maps(route))


@respx.mock
def test_c2_429_then_200_byte_identical(nosleep):
    route = respx.post(CHAT).mock(side_effect=[_429(), _ok()])
    declare_retrieval(
        [{"id": "d", "text": "CANARY", "score": 0.1}], corpus="c2", query="q"
    )
    with Shashu(base_url=BASE, api_key="shashu_sk_test") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 2
    assert _bodies(route)[0] == _bodies(route)[1]


@respx.mock
def test_c3_503_without_invitation_does_not_retry(nosleep):
    route = respx.post(CHAT).mock(
        return_value=httpx.Response(503, json={"error": {"message": "busy"}})
    )
    with Shashu(base_url=BASE, api_key="k") as tg:
        with pytest.raises(Exception):
            tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 1


@respx.mock
def test_c4_max_retries_zero(nosleep):
    route = respx.post(CHAT).mock(return_value=_busy())
    with Shashu(
        base_url=BASE, api_key="k", retry_policy=RetryPolicy(max_retries=0)
    ) as tg:
        with pytest.raises(Exception):
            tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 1


@respx.mock
def test_c5_gives_up_after_max(nosleep):
    route = respx.post(CHAT).mock(return_value=_busy())
    with Shashu(
        base_url=BASE, api_key="k", retry_policy=RetryPolicy(max_retries=2)
    ) as tg:
        with pytest.raises(Exception):
            tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 3


@respx.mock
def test_c6_5xx_not_retried_by_default(nosleep):
    route = respx.post(CHAT).mock(return_value=_500())
    with Shashu(base_url=BASE, api_key="k") as tg:
        with pytest.raises(Exception):
            tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 1


@respx.mock
def test_c7_next_call_does_not_leak(nosleep):
    route = respx.post(CHAT).mock(side_effect=[_busy(), _ok(), _ok()])
    declare_retrieval(
        [{"id": "d", "text": "first", "score": 0.1}], corpus="only_first", query="q"
    )
    with Shashu(base_url=BASE, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
        tg.chat.completions.create(model="m", messages=MSG)
    bodies = [json.loads(b) for b in _bodies(route)]
    assert bodies[0]["shashu_metadata"]["rag_context"]["corpus"] == "only_first"
    assert bodies[1]["shashu_metadata"]["rag_context"]["corpus"] == "only_first"
    assert (
        "shashu_metadata" not in bodies[2]
        or bodies[2].get("shashu_metadata", {}).get("rag_context") is None
    )


@respx.mock
def test_c8_idempotency_key_none_sent(nosleep):
    route = respx.post(CHAT).mock(return_value=_ok())
    with Shashu(base_url=BASE, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    h = _header_maps(route)[0]
    assert not any("idempotency" in k for k in h)
    body = json.loads(_bodies(route)[0])
    assert not any("idempotency" in k for k in body)


@respx.mock
def test_c9_authorization_only_overlay_on_identical_headers(nosleep):
    route = respx.post(CHAT).mock(side_effect=[_busy(), _ok()])
    with Shashu(base_url=BASE, api_key="shashu_sk_same") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    h0, h1 = _header_maps(route)
    assert h0.get("authorization") == h1.get("authorization")
    assert _same_except_auth(h0, h1)


@respx.mock
def test_c10_hop_depth_frozen(nosleep):
    route = respx.post(CHAT).mock(side_effect=[_busy(), _ok()])
    with Shashu(base_url=BASE, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    h0, h1 = _header_maps(route)
    if "x-shashu-hop-depth" in h0 or "x-shashu-hop-depth" in h1:
        assert h0.get("x-shashu-hop-depth") == h1.get("x-shashu-hop-depth")


@respx.mock
def test_c11_trace_id_frozen(nosleep):
    route = respx.post(CHAT).mock(side_effect=[_busy(), _ok()])
    with Shashu(base_url=BASE, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    h0, h1 = _header_maps(route)
    assert h0.get("x-shashu-trace-id") == h1.get("x-shashu-trace-id")
    assert h0.get("x-shashu-session-id") == h1.get("x-shashu-session-id")
