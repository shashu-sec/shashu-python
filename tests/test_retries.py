"""Tests for the conservative retry policy (Phase 3).

HTTP is mocked with respx; time.sleep / asyncio.sleep are patched so no real
delays occur and backoff durations can be asserted.

The 429 bodies are verbatim captures (``tests/captured.py``). The gateway sends
two unrelated 429s and only one of them is retryable, which is the whole point
of the permanence rule these tests pin.

The 5xx bodies are NOT captures -- the harness cannot make a provider return
5xx without breaking a credential -- so those tests assert the retry POLICY
(counts and sleeps), never the envelope.
"""

import httpx
import pytest
import respx

from tests.captured import (
    ACCESS_403_MODEL_NOT_ALLOWED,
    LOOP_BREAKER_429,
    RATE_LIMIT_429,
)
from shashu import AsyncShashu, RetryPolicy, Shashu
from shashu.exceptions import (
    ShashuContentFilterError,
    ShashuPolicyViolation,
    ShashuProviderError,
    ShashuRateLimitError,
)

BASE = "https://gateway.example"
CHAT_URL = f"{BASE}/v1/chat/completions"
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


def _rate_limited():
    """Token bucket: names a retry time, in the header and in the body."""
    return httpx.Response(429, json=RATE_LIMIT_429, headers={"Retry-After": "1"})


def _loop_breaker():
    """Identical-request breaker: names no retry time. Permanent for this body.

    The gateway increments the breaker's counter on every hit and refreshes its
    60-second window from the last one, so a client that retries holds itself
    inside the block it is trying to escape.
    """
    return httpx.Response(429, json=LOOP_BREAKER_429)


def _502():
    """Status-level fixture only -- the harness cannot produce a provider 5xx."""
    return httpx.Response(502, json={"error": {"message": "down", "code": "502"}})


@pytest.fixture
def sleeps(monkeypatch):
    """Capture (and no-op) time.sleep durations."""
    rec: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: rec.append(d))
    return rec


@respx.mock
def test_retry_connection_error_then_success(sleeps):
    route = respx.post(CHAT_URL).mock(
        side_effect=[httpx.ConnectError("boom"), httpx.ConnectError("boom"), _ok()]
    )
    tg = Shashu(base_url=BASE, api_key="k")
    out = tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert out["choices"][0]["finish_reason"] == "stop"
    assert route.call_count == 3
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] <= 0.6
    assert 1.0 <= sleeps[1] <= 1.2  # exponential + jitter


@respx.mock
def test_connection_error_exhausts_then_raises(sleeps):
    route = respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.ConnectError("x"),
            httpx.ConnectError("x"),
            httpx.ConnectError("x"),
        ]
    )
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(httpx.ConnectError):
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 3  # 1 + max_retries(2)
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] <= 0.6
    assert 1.0 <= sleeps[1] <= 1.2


@respx.mock
def test_429_with_a_retry_time_is_retried_at_that_time(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_rate_limited(), _ok()])
    tg = Shashu(base_url=BASE, api_key="k")
    tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 2
    assert 1.0 <= sleeps[0] <= 1.2  # Retry-After plus jitter, not exponential 0.5


@respx.mock
def test_429_without_a_retry_time_is_not_retried_at_all(sleeps):
    """The permanence rule: no retry time means the gateway is not inviting one.

    Before 0.9.2 this was retried on exponential backoff, which re-trips the
    identical-request breaker and refreshes the window blocking the caller.
    """
    route = respx.post(CHAT_URL).mock(side_effect=[_loop_breaker(), _ok()])
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(ShashuRateLimitError) as ei:
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert str(ei.value) == "Infinite Loop Detected"
    assert route.call_count == 1  # the _ok() second response is never reached
    assert sleeps == []


@respx.mock
def test_502_not_retried_by_default(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_502()])
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(ShashuProviderError):
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 1  # 5xx off by default — gateway already retries
    assert sleeps == []


@respx.mock
def test_502_retried_when_enabled(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_502(), _ok()])
    tg = Shashu(base_url=BASE, api_key="k", retry_policy=RetryPolicy(retry_on_5xx=True))
    out = tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert out["choices"][0]["finish_reason"] == "stop"
    assert route.call_count == 2
    assert 0.5 <= sleeps[0] <= 0.6


@respx.mock
def test_403_not_retried(sleeps):
    route = respx.post(CHAT_URL).mock(
        side_effect=[httpx.Response(403, json=ACCESS_403_MODEL_NOT_ALLOWED)]
    )
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(ShashuPolicyViolation):
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_200_content_filter_not_retried(sleeps):
    body = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": ""},
                "finish_reason": "content_filter",
            }
        ]
    }
    route = respx.post(CHAT_URL).mock(side_effect=[httpx.Response(200, json=body)])
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(ShashuContentFilterError):
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_read_error_after_send_is_not_retried(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[httpx.ReadError("drop"), _ok()])
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(httpx.ReadError):
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_remote_protocol_error_after_send_is_not_retried(sleeps):
    route = respx.post(CHAT_URL).mock(
        side_effect=[httpx.RemoteProtocolError("cut"), _ok()]
    )
    tg = Shashu(base_url=BASE, api_key="k")
    with pytest.raises(httpx.RemoteProtocolError):
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_retries_disabled_with_none(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[httpx.ConnectError("x")])
    tg = Shashu(base_url=BASE, api_key="k", retry_policy=None)
    with pytest.raises(httpx.ConnectError):
        tg.chat.completions.create(model="m", messages=MSG)
    tg.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
async def test_async_retry_connection_error_then_success(monkeypatch):
    rec: list[float] = []

    async def fake_sleep(d):
        rec.append(d)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)
    route = respx.post(CHAT_URL).mock(side_effect=[httpx.ConnectError("boom"), _ok()])
    atg = AsyncShashu(base_url=BASE, api_key="k")
    out = await atg.chat.completions.create(model="m", messages=MSG)
    await atg.aclose()
    assert out["choices"][0]["finish_reason"] == "stop"
    assert route.call_count == 2
    assert 0.5 <= rec[0] <= 0.6
