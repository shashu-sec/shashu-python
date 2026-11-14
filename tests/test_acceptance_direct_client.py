"""THE ACCEPTANCE TEST — the whole round trip, on the documented integration.

One customer, following the documented lead integration and nothing else:

    tg = Shashu(base_url=..., api_key=...)
    declare_retrieval(docs, corpus=...)
    tg.chat.completions.create(...)

and from that they must be able to (1) get their retrieval declared on the
wire, (2) read the gateway's decision, and (3) tell our block from the model
provider's own error.

**No patching anywhere in this file.** `patch_openai`, `patch_anthropic` and
`patch_all` are not imported, and nothing here rewires another library.

Step 4 reads what the MOCK GATEWAY ACTUALLY RECEIVED — `mock_gateway.only.body`,
the raw bytes it parsed off the socket — not an SDK internal. An assertion
against the bus, the joiner or a captured kwargs dict would pass on an SDK that
never sent anything, which is precisely the defect this pass exists to close.
"""

from __future__ import annotations

import pytest

from shashu import (
    AsyncShashu,
    Shashu,
    ShashuError,
    declare_retrieval,
    is_shashu_block,
    shashu_decision,
)
from shashu._bus import clear as bus_clear

_MESSAGES = [{"role": "user", "content": "summarise the retrieved policy"}]

#: The documents the customer's retriever returned. Their previews are what has
#: to arrive at the gateway.
_DOCS = [
    {
        "id": "POLICY-7",
        "score": 0.94,
        "preview": "Expenses over 500 need director approval.",
    },
    {
        "id": "POLICY-9",
        "score": 0.81,
        "preview": "Travel is booked through the corporate agent.",
    },
]

_SIX = ("allow", "allow_altered", "not_checked", "block", "refuse", "fail")


@pytest.fixture(autouse=True)
def _clean_bus():
    bus_clear()
    yield
    bus_clear()


def _chat_200(**extra) -> dict:
    body = {
        "id": "chatcmpl-acceptance",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Director approval is required.",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26},
    }
    body.update(extra)
    return body


def _envelope(decision: str, code: str | None = None, **extra) -> dict:
    env: dict = {
        "decision": decision,
        "retryable": False,
        "id": "046a783cddb06f717337d9e41d29c4cf",
        "inspection": {"input": "checked", "output": "checked"},
        "versions": {"contract": "2026-09-01"},
        "message": "a sentence a client must not parse",
    }
    if code is not None:
        env["code"] = code
    env.update(extra)
    return env


#: (status, body) for each of the six decisions, in the shapes
#: docs/contracts/MESSAGE-FORMAT.md captures from a running gateway.
def _response_for(decision: str) -> tuple[int, dict]:
    if decision == "allow":
        return 200, _chat_200(trustgate=_envelope("allow"))
    if decision == "allow_altered":
        return 200, _chat_200(
            trustgate=_envelope("allow_altered", "dlp", altered={"input_spans": 1})
        )
    if decision == "not_checked":
        return 200, _chat_200(
            trustgate=_envelope(
                "not_checked",
                "inspector_timeout",
                inspection={
                    "input": "checked",
                    "output": "skipped",
                    "reason": "adapter_unreachable",
                },
            )
        )
    if decision == "block":
        return 400, {
            "error": {
                "message": "I cannot fulfill this request because it violates the "
                "organization's security policy.",
                "type": "content_filter",
                "param": None,
                "code": "prompt_injection",
                "trustgate": _envelope("block", "prompt_injection"),
            },
            "choices": [],
        }
    if decision == "refuse":
        return 403, {
            "error": {
                "message": "This capability is switched off for your organization.",
                "type": "permission_error",
                "param": None,
                "code": "feature_disabled",
                "trustgate": _envelope("refuse", "feature_disabled"),
            },
            "choices": [],
        }
    return 503, {
        "error": {
            "message": "I cannot fulfill this request because it violates the "
            "organization's security policy.",
            "type": "api_error",
            "param": None,
            "code": "inspector_timeout",
            "trustgate": _envelope(
                "fail", "inspector_timeout", retryable=True, retry_after_ms=15000
            ),
        },
        "choices": [],
    }


#: A model provider's OWN error, passed through by the gateway. No Shashu
#: envelope, no content_filter — step 7's negative.
_PROVIDER_ERROR = (
    400,
    {
        "error": {
            "message": "TrustGate Provider Error: Invalid 'temperature': expected a number",
            "type": "ProviderInvalidRequestError",
            "param": "temperature",
            "code": "invalid_request",
        }
    },
)


def test_acceptance_sync(mock_gateway):
    # 1 + 2 + 3 --------------------------------------------------------------
    with Shashu(base_url=mock_gateway.url, api_key="tg_sk_acceptance") as tg:
        declare_retrieval(_DOCS, corpus="policy_docs_v2", query="expense approval")
        tg.chat.completions.create(model="gpt-4o-mini", messages=_MESSAGES)

        # 4 — what the GATEWAY received, off the socket ----------------------
        received = mock_gateway.only.body
        assert received["model"] == "gpt-4o-mini"
        assert received["messages"] == _MESSAGES
        rag = received["trustgate_metadata"]["rag_context"]
        assert rag["corpus"] == "policy_docs_v2"
        assert rag["query"] == "expense approval"
        assert [d["id"] for d in rag["docs"]] == ["POLICY-7", "POLICY-9"]
        assert rag["docs"][0]["preview"] == "Expenses over 500 need director approval."
        assert (
            rag["docs"][1]["preview"] == "Travel is booked through the corporate agent."
        )

        # 5 — every decision, read back --------------------------------------
        for value in _SIX:
            mock_gateway.clear()
            mock_gateway.respond_with = _response_for(value)
            try:
                result = tg.chat.completions.create(
                    model="gpt-4o-mini", messages=_MESSAGES
                )
                decision = shashu_decision(result)
            except ShashuError as err:
                decision = shashu_decision(err)
            assert decision is not None, f"{value} was not readable"
            assert decision.decision == value
            assert decision.delivered is (
                value in ("allow", "allow_altered", "not_checked")
            )

        # 6 — a block is recognisable ----------------------------------------
        mock_gateway.clear()
        mock_gateway.respond_with = _response_for("block")
        with pytest.raises(ShashuError) as blocked:
            tg.chat.completions.create(model="gpt-4o-mini", messages=_MESSAGES)
        assert is_shashu_block(blocked.value) is True

        # 7 — a provider error is not ----------------------------------------
        mock_gateway.clear()
        mock_gateway.respond_with = _PROVIDER_ERROR
        with pytest.raises(ShashuError) as provider:
            tg.chat.completions.create(model="gpt-4o-mini", messages=_MESSAGES)
        assert is_shashu_block(provider.value) is False


async def test_acceptance_async(mock_gateway):
    async with AsyncShashu(base_url=mock_gateway.url, api_key="tg_sk_acceptance") as tg:
        declare_retrieval(_DOCS, corpus="policy_docs_v2", query="expense approval")
        await tg.chat.completions.create(model="gpt-4o-mini", messages=_MESSAGES)

        received = mock_gateway.only.body
        rag = received["trustgate_metadata"]["rag_context"]
        assert rag["corpus"] == "policy_docs_v2"
        assert [d["id"] for d in rag["docs"]] == ["POLICY-7", "POLICY-9"]
        assert rag["docs"][0]["preview"] == "Expenses over 500 need director approval."

        for value in _SIX:
            mock_gateway.clear()
            mock_gateway.respond_with = _response_for(value)
            try:
                result = await tg.chat.completions.create(
                    model="gpt-4o-mini", messages=_MESSAGES
                )
                decision = shashu_decision(result)
            except ShashuError as err:
                decision = shashu_decision(err)
            assert decision is not None, f"{value} was not readable"
            assert decision.decision == value

        mock_gateway.clear()
        mock_gateway.respond_with = _response_for("block")
        with pytest.raises(ShashuError) as blocked:
            await tg.chat.completions.create(model="gpt-4o-mini", messages=_MESSAGES)
        assert is_shashu_block(blocked.value) is True

        mock_gateway.clear()
        mock_gateway.respond_with = _PROVIDER_ERROR
        with pytest.raises(ShashuError) as provider:
            await tg.chat.completions.create(model="gpt-4o-mini", messages=_MESSAGES)
        assert is_shashu_block(provider.value) is False


def test_the_acceptance_test_patches_nothing():
    """A guard on this file itself: if it ever starts patching, it stops being
    the proof it was written to be."""
    from pathlib import Path

    source = Path(__file__).read_text(encoding="utf-8")
    # Everything after the module docstring and before this guard, which names
    # the very strings it is looking for.
    body = source.split('"""', 2)[2].split(
        "def test_the_acceptance_test_patches_nothing"
    )[0]
    for name in (
        "patch_" + suffix
        for suffix in ("openai", "anthropic", "all", "google_generativeai")
    ):
        assert name not in body, f"the acceptance test uses {name}"
