"""IDENTITY S1: cloud pass sign-in on the Python SDK."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.helpers_identity import mint_pass
from shashu import AsyncShashu, Shashu, shashu_async_http_client, shashu_http_client
from shashu._credential import (
    BOTH_OR_NEITHER,
    PASS_EXPIRED,
    should_retry_pass_refused,
)
from shashu.exceptions import (
    ShashuAuthenticationError,
    ShashuConfigError,
    ShashuPolicyViolation,
)
from shashu.patch import patch_anthropic, patch_openai

_CHAT = {
    "id": "chatcmpl-mock",
    "object": "chat.completion",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
}


EXPIRED_SENTENCE = "This pass has expired. Fetch a new one."


def _refusal(message: str = EXPIRED_SENTENCE, code: str = PASS_EXPIRED) -> dict:
    """The gateway's pass refusal body (identity/i13-fix): fixed code + its sentence."""
    return {
        "error": {"message": message, "type": "invalid_request_error", "code": code}
    }


class _Stub:
    def __init__(self) -> None:
        self.auths: list[str] = []
        self.paths: list[str] = []
        self._n = 0
        self.plan: list[tuple[int, dict, dict]] = []
        self.sse_first = False
        server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server = server
        host, port = server.server_address[0], server.server_address[1]
        self.url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def _handler(self):
        stub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                stub.auths.append(self.headers.get("authorization") or "")
                stub.paths.append(self.path)
                stub._n += 1
                if stub.plan:
                    status, payload, extra = stub.plan.pop(0)
                    if extra.get("sse"):
                        body = extra["sse"]
                        self.send_response(status)
                        self.send_header("content-type", "text/event-stream")
                        self.send_header("content-length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    raw = json.dumps(payload).encode()
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                raw = json.dumps(_CHAT).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: object) -> None:
                return

        return H

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def stub():
    s = _Stub()
    try:
        yield s
    finally:
        s.close()


def _create(tg: Shashu) -> dict:
    return tg.chat.completions.create(
        model="mock", messages=[{"role": "user", "content": "hi"}]
    )


def test_both_or_neither_error():
    with pytest.raises(ShashuConfigError, match=BOTH_OR_NEITHER):
        Shashu(
            base_url="http://127.0.0.1:9",
            api_key="shashu_sk_x",
            token_provider=lambda: "p",
        )
    with pytest.raises(ShashuConfigError, match=BOTH_OR_NEITHER):
        shashu_http_client(api_key="shashu_sk_x", token_provider=lambda: "p")
    with pytest.raises(ShashuConfigError, match=BOTH_OR_NEITHER):
        AsyncShashu(
            base_url="http://127.0.0.1:9",
            api_key="shashu_sk_x",
            token_provider=lambda: "p",
        )
    with pytest.raises(ShashuConfigError, match=BOTH_OR_NEITHER):
        Shashu(base_url="http://127.0.0.1:9")


def test_pass_reuse_until_skew(stub, monkeypatch):
    minted = mint_pass("aws_role", lifetime_s=300)
    calls = {"n": 0}

    def provider() -> str:
        calls["n"] += 1
        return minted["token"]

    now = minted["iat"]
    monkeypatch.setattr(time, "time", lambda: now)
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    _create(tg)
    _create(tg)
    assert calls["n"] == 1
    assert stub.auths == [f"Bearer {minted['token']}", f"Bearer {minted['token']}"]


def test_refresh_at_exp_minus_60s(stub, monkeypatch):
    first = mint_pass("entra_v2_app", lifetime_s=90)
    second = mint_pass("google_service_account", lifetime_s=300)
    tokens = [first["token"], second["token"]]
    calls = {"n": 0}

    def provider() -> str:
        token = tokens[min(calls["n"], 1)]
        calls["n"] += 1
        return token

    clock = {"t": first["iat"]}
    monkeypatch.setattr(time, "time", lambda: clock["t"])
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    _create(tg)
    clock["t"] = first["exp"] - 59
    _create(tg)
    assert calls["n"] == 2
    assert stub.auths[0] == f"Bearer {first['token']}"
    assert stub.auths[1] == f"Bearer {second['token']}"


def test_one_refresh_under_50_concurrent(stub):
    minted = mint_pass("aws_role", lifetime_s=300)
    barrier = threading.Barrier(50)
    calls = {"n": 0}
    lock = threading.Lock()

    def provider() -> str:
        with lock:
            calls["n"] += 1
        time.sleep(0.05)
        return minted["token"]

    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)

    def one() -> None:
        barrier.wait()
        _create(tg)

    with ThreadPoolExecutor(max_workers=50) as pool:
        list(pool.map(lambda _: one(), range(50)))
    assert calls["n"] == 1
    assert len(stub.auths) == 50


def test_retry_once_on_pass_expired(stub):
    first = mint_pass("aws_role", lifetime_s=300)
    second = mint_pass("entra_v2_app", lifetime_s=300)
    tokens = [first["token"], second["token"]]
    n = {"i": 0}

    def provider() -> str:
        token = tokens[min(n["i"], 1)]
        n["i"] += 1
        return token

    stub.plan = [(401, _refusal(), {}), (200, _CHAT, {})]
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    out = _create(tg)
    assert out["choices"][0]["message"]["content"] == "ok"
    assert n["i"] == 2
    assert len(stub.auths) == 2


def test_no_retry_on_403(stub):
    minted = mint_pass("google_service_account", lifetime_s=300)
    calls = {"n": 0}

    def provider() -> str:
        calls["n"] += 1
        return minted["token"]

    stub.plan = [
        (403, {"error": {"message": "blocked", "type": "invalid_request_error"}}, {})
    ]
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    with pytest.raises(ShashuPolicyViolation):
        _create(tg)
    assert calls["n"] == 1
    assert len(stub.auths) == 1


def test_key_mode_no_retry_on_pass_refused(stub):
    stub.plan = [(401, _refusal(), {})]
    tg = Shashu(base_url=stub.url, api_key="shashu_sk_test", retry_policy=None)
    with pytest.raises(ShashuAuthenticationError) as exc:
        _create(tg)
    assert str(exc.value) == EXPIRED_SENTENCE
    assert len(stub.auths) == 1


def test_streaming_retries_if_no_bytes_then_not_after(stub):
    first = mint_pass("aws_role", lifetime_s=300)
    second = mint_pass("entra_v2_app", lifetime_s=300)
    tokens = [first["token"], second["token"]]
    n = {"i": 0}

    def provider() -> str:
        token = tokens[min(n["i"], 1)]
        n["i"] += 1
        return token

    sse = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
    stub.plan = [(401, _refusal(), {}), (200, {}, {"sse": sse})]
    with shashu_http_client(token_provider=provider) as client:
        with client.stream(
            "POST", f"{stub.url}/v1/chat/completions", json={"model": "m"}
        ) as resp:
            assert resp.status_code == 200
            chunks = b"".join(resp.iter_bytes())
    assert b"delta" in chunks
    assert n["i"] == 2

    assert (
        should_retry_pass_refused(
            uses_provider=True,
            status_code=401,
            code=PASS_EXPIRED,
            bytes_delivered=True,
        )
        is False
    )


def test_http_client_sets_credential_per_request(stub):
    a = mint_pass("aws_role", lifetime_s=50)
    b = mint_pass("entra_v2_app", lifetime_s=300)
    # 50s lifetime: already inside the 60s skew, so every get() refreshes.
    tokens = [a["token"], b["token"]]
    n = {"i": 0}

    def provider() -> str:
        token = tokens[min(n["i"], 1)]
        n["i"] += 1
        return token

    with shashu_http_client(token_provider=provider) as client:
        assert "authorization" not in {k.lower() for k in client.headers}
        client.post(f"{stub.url}/v1/chat/completions", json={"model": "m"})
        client.post(f"{stub.url}/v1/chat/completions", json={"model": "m"})
    assert stub.auths[0] != stub.auths[1]


@pytest.mark.asyncio
async def test_async_token_provider(stub):
    minted = mint_pass("google_service_account", lifetime_s=300)

    async def provider() -> str:
        return minted["token"]

    async with AsyncShashu(
        base_url=stub.url, token_provider=provider, retry_policy=None
    ) as tg:
        out = await tg.chat.completions.create(
            model="mock", messages=[{"role": "user", "content": "hi"}]
        )
    assert out["choices"][0]["message"]["content"] == "ok"
    assert stub.auths == [f"Bearer {minted['token']}"]


@pytest.mark.asyncio
async def test_async_http_client_pass(stub):
    minted = mint_pass("aws_role", lifetime_s=300)

    async with shashu_async_http_client(
        token_provider=lambda: minted["token"]
    ) as client:
        r = await client.post(f"{stub.url}/v1/chat/completions", json={"model": "m"})
    assert r.status_code == 200
    assert stub.auths == [f"Bearer {minted['token']}"]


def test_patch_openai_is_key_only():
    with pytest.raises(ShashuConfigError, match="key only for now"):
        patch_openai(base_url="http://127.0.0.1:9", token_provider=lambda: "p")


def test_patch_anthropic_is_key_only():
    with pytest.raises(ShashuConfigError, match="key only for now"):
        patch_anthropic(base_url="http://127.0.0.1:9", token_provider=lambda: "p")


def test_key_mode_unchanged(stub):
    tg = Shashu(base_url=stub.url, api_key="shashu_sk_test", retry_policy=None)
    _create(tg)
    assert stub.auths == ["Bearer shashu_sk_test"]
