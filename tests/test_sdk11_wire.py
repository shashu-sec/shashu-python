"""SDK 1.1.0: SHASHU wire names, ignored SHASHU names, busy-retry."""

from __future__ import annotations

import httpx
import pytest
import respx

from shashu import RetryPolicy, Shashu
from shashu._credential import BOTH_OR_NEITHER, CredentialResolver
from shashu.exceptions import ShashuConfigError, ShashuProviderError
from shashu.retry import gateway_says_busy_retry

BASE = "https://gateway.example"
CHAT_URL = f"{BASE}/v1/chat/completions"
MSG = [{"role": "user", "content": "hi"}]
BUSY_SENTENCE = "The gateway is busy. Retry after the advertised wait."


def _ok(*, extra_headers: dict | None = None, extra_body: dict | None = None):
    body = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ]
    }
    if extra_body:
        body.update(extra_body)
    return httpx.Response(200, json=body, headers=extra_headers or {})


def _busy(*, retry_after: str | None = "1", should_retry: str | None = "true"):
    headers = {}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    if should_retry is not None:
        headers["x-should-retry"] = should_retry
    return httpx.Response(
        503,
        json={"error": {"message": BUSY_SENTENCE, "code": "gateway_busy"}},
        headers=headers,
    )


@pytest.fixture
def sleeps(monkeypatch):
    rec: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: rec.append(d))
    return rec


def test_a_only_shashu_names_are_sent(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="shashu_sk_test") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    headers = {k.lower(): v for k, v in mock_gateway.only.headers.items()}
    sent = [
        k for k in headers if k.startswith("x-trustgate-") or k.startswith("trustgate-")
    ]
    assert sent == []
    assert not any(k.lower() == "trustgate-version" for k in mock_gateway.only.headers)
    assert "x-shashu-trace-id" in headers or "x-shashu-session-id" in headers
    assert headers.get("shashu-version") == "2026-09-01"


@respx.mock
def test_b_shashu_response_headers_and_body_are_read():
    route = respx.post(CHAT_URL).mock(
        return_value=_ok(
            extra_headers={
                "x-shashu-decision": "allow",
                "x-shashu-code": "ok",
                "Shashu-Version": "2026-09-01",
            },
            extra_body={"shashu": {"decision": "allow", "code": "ok"}},
        )
    )
    with Shashu(base_url=BASE, api_key="k") as tg:
        out = tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 1
    from shashu import shashu_decision

    d = shashu_decision(out)
    assert d is not None
    assert d.raw_decision == "allow"


@respx.mock
def test_c_old_response_names_are_ignored():
    respx.post(CHAT_URL).mock(
        return_value=_ok(
            extra_headers={
                "x-trustgate-decision": "block",
                "x-trustgate-code": "jailbreak",
                "SHASHU-Version": "2026-09-01",
            },
            extra_body={"trustgate": {"decision": "block", "code": "jailbreak"}},
        )
    )
    with Shashu(base_url=BASE, api_key="k") as tg:
        out = tg.chat.completions.create(model="m", messages=MSG)
    from shashu import shashu_decision

    assert shashu_decision(out) is None
    assert "shashu" not in out


def test_d_shashu_metadata_is_sent_for_rag(mock_gateway):
    rag = {"v": 1, "corpus": "handbook", "docs": [{"id": "D", "preview": "p"}]}
    with Shashu(base_url=mock_gateway.url, api_key="shashu_sk_test") as tg:
        tg.chat.completions.create(model="m", messages=MSG, rag_context=rag)
    meta = mock_gateway.only.shashu_metadata
    assert meta is not None
    assert meta["rag_context"]["corpus"] == "handbook"
    assert "trustgate_metadata" not in mock_gateway.only.body


def test_e_shashu_sk_and_token_provider_error_text():
    with pytest.raises(ShashuConfigError) as ei:
        CredentialResolver(
            api_key="shashu_sk_x", token_provider=lambda: "p", require_one=True
        )
    assert str(ei.value) == BOTH_OR_NEITHER
    assert BOTH_OR_NEITHER == "Give either a SHASHU key or a token provider, not both."
    r = CredentialResolver(api_key="shashu_sk_x", require_one=True)
    assert r.get() == "shashu_sk_x"


@respx.mock
def test_f_busy_retry_waits_then_succeeds(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_busy(), _ok()])
    with Shashu(base_url=BASE, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 2
    assert 1.0 <= sleeps[0] <= 1.2


@respx.mock
def test_f_busy_gives_up_after_max_and_keeps_gateway_sentence(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_busy(), _busy(), _busy()])
    with Shashu(base_url=BASE, api_key="k") as tg:
        with pytest.raises(ShashuProviderError) as ei:
            tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 3
    assert ei.value.code == "gateway_busy"
    assert str(ei.value) == BUSY_SENTENCE


@respx.mock
def test_f_no_retry_without_invitation(sleeps):
    route = respx.post(CHAT_URL).mock(
        side_effect=[_busy(retry_after=None, should_retry=None)]
    )
    with Shashu(base_url=BASE, api_key="k") as tg:
        with pytest.raises(ShashuProviderError):
            tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_f_max_retries_zero_disables(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_busy(), _ok()])
    with Shashu(
        base_url=BASE, api_key="k", retry_policy=RetryPolicy(max_retries=0)
    ) as tg:
        with pytest.raises(ShashuProviderError):
            tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 1
    assert sleeps == []


def test_f_jitter_is_bounded():
    response = _busy(retry_after="10")
    policy = RetryPolicy(jitter_fraction=0.2)
    delays = [policy.delay_for(0, response) for _ in range(50)]
    assert min(delays) >= 10.0
    assert max(delays) <= 12.0


def test_f_503_without_invitation_is_not_busy():
    response = httpx.Response(503, json={"error": {"message": "down", "code": "502"}})
    assert gateway_says_busy_retry(response) is False


def test_f_openai_patch_owns_retries_vendor_max_retries_zero(monkeypatch):
    """Patched OpenAI clients get max_retries=0 so only SHASHU retries 429/503."""
    import openai

    from shashu.patch import patch_openai

    recorded: dict = {}

    def _recording_init(self, *args, **kwargs):
        recorded.clear()
        recorded.update(kwargs)

    monkeypatch.setattr(openai.OpenAI, "__init__", _recording_init, raising=True)
    patch_openai(base_url=BASE)
    openai.OpenAI(api_key="shashu_sk_x")
    assert recorded.get("max_retries") == 0
