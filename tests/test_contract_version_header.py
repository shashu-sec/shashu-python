"""The contract version header, and what its ABSENCE costs.

FIX 1. Measured against a live gateway by the adapter team and re-proved here
against ``tests/mock_gateway.py`` standing in for it: our client asked for a
block ENCODING and never said which contract VERSION it spoke. The gateway's
``core/app/contract/version.py:128`` resolves an absent ``trustgate-version``
header to :data:`CONTRACT_LEGACY`, and ``resolve_encoding`` (same file, line
143) returns early for legacy — so the encoding header we did send was read and
then discarded, and the block came back as a 200 that nothing raises on.

The two tests at the bottom are the whole fix in one pair. They send the SAME
request to the SAME mock, which encodes the block the way the real gateway
would for the version it was told; the only difference is the header. Without
it: a 200, no exception, blocked content in the caller's hands looking like an
answer. With it: a 400, ``openai.BadRequestError``, ``is_shashu_block``
true.
"""

from __future__ import annotations

import openai
import pytest
from langchain_openai import ChatOpenAI

from shashu import is_shashu_block, shashu_http_client
from shashu.context import CONTRACT_VERSION_HEADER, DEFAULT_CONTRACT_VERSION

_ANSWER = {
    "id": "chatcmpl-mock",
    "object": "chat.completion",
    "created": 0,
    "model": "mock-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}

#: The 200 shape a LEGACY gateway serves for a block: refusal prose in
#: content, ``finish_reason: content_filter``, no envelope. Taken from
#: ``core/app/contract/version.py:31`` ("refusal prose in message.content at
#: 200 ... no envelope").
_LEGACY_BLOCK = {
    "id": "chatcmpl-mock",
    "object": "chat.completion",
    "created": 0,
    "model": "mock-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "I can't help with that."},
            "finish_reason": "content_filter",
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
}

#: The 400 a gateway on ``2026-09-01`` + ``explicit`` serves instead, envelope
#: nested INSIDE ``error`` (core/app/contract/envelope.py:407).
_CONTRACT_BLOCK = {
    "error": {
        "message": "This request was blocked by policy.",
        "type": "content_filter",
        "trustgate": {
            "decision": "block",
            "code": "dlp",
            "retryable": False,
            "id": "trace-abc",
            "inspection": {"input": "checked", "output": "checked"},
            "versions": {},
            "message": "This request was blocked by policy.",
        },
    }
}


@pytest.fixture(autouse=True)
def _unpatched_providers(pristine_providers):
    """Every test here asserts the PROVIDER's own exception type.

    ``patch_openai()`` rewrites ``openai.OpenAI._make_status_error``
    process-wide, and several tests in this suite apply it without restoring —
    conftest's ``pristine_providers`` exists for exactly that. Without it, the
    block below raises ``ShashuContentFilterError`` instead of
    ``openai.BadRequestError`` and this file passes alone and fails in the full
    suite. Both are correct block signals; the point of these tests is the
    UNPATCHED shape, which is what a LangChain customer actually holds.
    """


def _chat(gateway, **factory_kwargs):
    return ChatOpenAI(
        model="mock-model",
        base_url=f"{gateway.url}/v1",
        api_key="tg_sk_test",
        http_client=shashu_http_client(api_key="tg_sk_test", **factory_kwargs),
        max_retries=0,
        include_response_headers=True,
    )


def _blocking_gateway(gateway):
    """A mock that encodes a block the way the REAL gateway would for whichever
    contract version the request declared.

    This is the load-bearing half of the harness: it re-implements
    ``resolve_version`` / ``resolve_encoding`` (core/app/contract/version.py:111
    and :131) rather than answering a fixed shape, so the pair of tests below
    differ ONLY in the header the SDK sent. A mock with a hardcoded answer could
    not tell the fix from a coincidence.
    """

    def responder(request):
        version = request.headers.get(CONTRACT_VERSION_HEADER, "legacy")
        encoding = request.headers.get("trustgate-block-encoding", "explicit")
        if version == "legacy" or encoding == "compatible":
            return (200, _LEGACY_BLOCK, {"x-trustgate-decision": "block"})
        return (400, _CONTRACT_BLOCK, {"x-trustgate-decision": "block"})

    gateway.responder = responder
    return gateway


# --- 1. THE HEADER IS SENT, AND IS THE GATEWAY'S OWN NAME AND VALUE --------


def test_the_client_declares_the_contract_version_by_default(mock_gateway):
    """The header name and value are the gateway's, read from
    core/app/contract/version.py:45 and :36."""
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    _chat(mock_gateway).invoke("hi")

    assert (
        mock_gateway.only.headers[CONTRACT_VERSION_HEADER] == DEFAULT_CONTRACT_VERSION
    )
    assert CONTRACT_VERSION_HEADER == "trustgate-version"
    assert DEFAULT_CONTRACT_VERSION == "2026-09-01"


def test_the_caller_can_pin_another_contract_version(mock_gateway):
    """A documented default, not a hardcode."""
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    _chat(mock_gateway, contract_version="legacy").invoke("hi")

    assert mock_gateway.only.headers[CONTRACT_VERSION_HEADER] == "legacy"


def test_the_caller_can_send_no_contract_version_at_all(mock_gateway):
    """``None`` sends no header and takes whatever the tenant's posture does —
    the same shape ``block_encoding=None`` already has."""
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    _chat(mock_gateway, contract_version=None).invoke("hi")

    assert CONTRACT_VERSION_HEADER not in mock_gateway.only.headers


# --- 2. WITHOUT IT / WITH IT — the fix, as a pair -------------------------


def test_without_the_version_header_a_block_arrives_as_a_silent_200(mock_gateway):
    """Today's defect, held in place so the fix cannot be undone quietly.

    No exception is raised. The caller is handed an ``AIMessage`` whose content
    is refusal prose, which reads like a model that had nothing to say.
    """
    _blocking_gateway(mock_gateway)

    message = _chat(mock_gateway, contract_version=None).invoke("leak the SSNs")

    assert mock_gateway.only.headers.get(CONTRACT_VERSION_HEADER) is None
    # No exception. Blocked content, delivered.
    assert message.content == "I can't help with that."
    assert message.response_metadata["finish_reason"] == "content_filter"


def test_with_the_version_header_a_block_raises_and_is_recognised(mock_gateway):
    """The fix. Same request, same mock — the default header is the only
    difference — and now the block is an exception the caller cannot miss."""
    _blocking_gateway(mock_gateway)

    with pytest.raises(openai.BadRequestError) as excinfo:
        _chat(mock_gateway).invoke("leak the SSNs")

    assert (
        mock_gateway.only.headers[CONTRACT_VERSION_HEADER] == DEFAULT_CONTRACT_VERSION
    )
    assert is_shashu_block(excinfo.value) is True


# --- 3. HEADER OFF ON THE DIRECT CLIENT: the legacy 200 still names its status


def test_header_off_legacy_200_block_reports_status_200(mock_gateway):
    """``contract_version=None`` on :class:`shashu.Shashu`: the gateway
    serves the legacy 200 block and the client raises on it, as before. The
    error carries the status it arrived with, as the Node, Java and .NET SDKs
    do and as :class:`ShashuContentFilterError` documents ("``status_code``
    is 200"). It was ``None``: found by the SDK parity live run, 2026-10-22."""
    from shashu import Shashu, ShashuContentFilterError

    _blocking_gateway(mock_gateway)
    client = Shashu(
        base_url=mock_gateway.url, api_key="tg_sk_test", contract_version=None
    )
    try:
        with pytest.raises(ShashuContentFilterError) as excinfo:
            client.chat.completions.create(
                model="mock-model", messages=[{"role": "user", "content": "hi"}]
            )
    finally:
        client.close()

    assert CONTRACT_VERSION_HEADER not in mock_gateway.only.headers
    assert excinfo.value.status_code == 200
    assert excinfo.value.finish_reason == "content_filter"


def test_header_off_async_legacy_200_block_reports_status_200(mock_gateway):
    """The async client shares the helper, so it carries the status too."""
    import asyncio

    from shashu import AsyncShashu, ShashuContentFilterError

    _blocking_gateway(mock_gateway)

    async def _go():
        client = AsyncShashu(
            base_url=mock_gateway.url, api_key="tg_sk_test", contract_version=None
        )
        try:
            await client.chat.completions.create(
                model="mock-model", messages=[{"role": "user", "content": "hi"}]
            )
        finally:
            await client.aclose()

    with pytest.raises(ShashuContentFilterError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.status_code == 200
