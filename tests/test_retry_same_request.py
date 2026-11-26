"""Busy-retry must resend the SAME built request (SDK 1.1.1).

The successful attempt must carry the same shashu_metadata as the first.
Headers must match except Authorization after a pass_expired refresh.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import respx

from shashu import Shashu, declare_retrieval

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


def _busy():
    return httpx.Response(
        503,
        json={
            "error": {
                "message": "The gateway is busy. Retry after the advertised wait.",
                "code": "gateway_busy",
            }
        },
        headers={"Retry-After": "1", "x-should-retry": "true"},
    )


@pytest.fixture
def sleeps(monkeypatch):
    rec: list[float] = []
    monkeypatch.setattr("time.sleep", lambda d: rec.append(d))
    return rec


def _bodies(route):
    return [json.loads(c.request.content.decode("utf-8")) for c in route.calls]


def _header_maps(route):
    return [{k.lower(): v for k, v in c.request.headers.items()} for c in route.calls]


@respx.mock
def test_busy_retry_successful_attempt_carries_the_same_declaration(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_busy(), _ok()])
    declare_retrieval(
        [{"id": "d1", "score": 0.9, "text": "retention policy CANARY-retry"}],
        corpus="policy_docs_v2",
        query="backups",
    )
    with Shashu(base_url=BASE, api_key="shashu_sk_test") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 2
    b0, b1 = _bodies(route)
    rag0 = (b0.get("shashu_metadata") or {}).get("rag_context")
    rag1 = (b1.get("shashu_metadata") or {}).get("rag_context")
    assert rag0 is not None
    assert rag0.get("corpus") == "policy_docs_v2"
    assert "CANARY-retry" in json.dumps(rag0)
    assert b0 == b1
    assert rag1 == rag0
    h0, h1 = _header_maps(route)
    for name in (
        "x-shashu-trace-id",
        "x-shashu-session-id",
        "x-shashu-hop-depth",
        "shashu-version",
        "shashu-block-encoding",
    ):
        if name in h0 or name in h1:
            assert h0.get(name) == h1.get(name), name
    skip = {"authorization", "content-length", "host"}
    assert {k: v for k, v in h0.items() if k not in skip} == {
        k: v for k, v in h1.items() if k not in skip
    }


@respx.mock
def test_next_call_does_not_leak_the_previous_declaration(sleeps):
    route = respx.post(CHAT_URL).mock(side_effect=[_busy(), _ok(), _ok()])
    declare_retrieval(
        [{"id": "d1", "score": 0.9, "text": "first call only"}],
        corpus="corpus_a",
        query="q1",
    )
    with Shashu(base_url=BASE, api_key="shashu_sk_test") as tg:
        tg.chat.completions.create(model="m", messages=MSG)
        tg.chat.completions.create(model="m", messages=MSG)
    assert route.call_count == 3
    bodies = _bodies(route)
    assert (bodies[0].get("shashu_metadata") or {}).get("rag_context", {}).get(
        "corpus"
    ) == "corpus_a"
    assert (bodies[1].get("shashu_metadata") or {}).get("rag_context", {}).get(
        "corpus"
    ) == "corpus_a"
    assert (
        "shashu_metadata" not in bodies[2]
        or bodies[2].get("shashu_metadata", {}).get("rag_context") is None
    )


@respx.mock
def test_two_threads_keep_their_own_declaration(sleeps):
    barrier = threading.Barrier(2)
    per_corpus: dict[str, list] = {}

    def handler(request):
        body = json.loads(request.content.decode("utf-8"))
        corpus = ((body.get("shashu_metadata") or {}).get("rag_context") or {}).get(
            "corpus"
        )
        bucket = per_corpus.setdefault(str(corpus), [])
        bucket.append(body)
        if len(bucket) == 1:
            return _busy()
        return _ok()

    respx.post(CHAT_URL).mock(side_effect=handler)

    def worker(corpus: str, canary: str):
        declare_retrieval(
            [{"id": "d", "score": 0.5, "text": canary}],
            corpus=corpus,
            query=canary,
        )
        barrier.wait()
        with Shashu(base_url=BASE, api_key="shashu_sk_test") as tg:
            tg.chat.completions.create(model="m", messages=MSG)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, "corpus_left", "LEFT")
        f2 = pool.submit(worker, "corpus_right", "RIGHT")
        f1.result()
        f2.result()

    for corpus, canary in (("corpus_left", "LEFT"), ("corpus_right", "RIGHT")):
        bodies = per_corpus[corpus]
        assert len(bodies) == 2
        for body in bodies:
            rag = (body.get("shashu_metadata") or {}).get("rag_context") or {}
            assert rag.get("corpus") == corpus
            assert canary in json.dumps(rag)
        assert bodies[0] == bodies[1]
