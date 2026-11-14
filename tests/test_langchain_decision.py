"""Reading the gateway's decision on the LANGCHAIN path, where our client is
never called.

``tests/test_decision.py`` proves the parser. This file proves it can be
REACHED from the shape the demo actually uses::

    llm = ChatOpenAI(base_url=..., api_key=..., http_client=shashu_http_client())

Three measurements decided the design, all made against langchain-openai 1.6.1
/ langchain-core 1.6.2 / openai 3.9.0 and re-asserted below so a version bump
that changes any of them fails here rather than at a customer:

1. **``shashu_decision(message)`` cannot work on this path.** The object the
   caller holds is an ``AIMessage``, not our dict and not our error. There is
   nothing on it for the 0.14.0 reader to read.
2. **The BODY carrier does not survive.** ``openai`` keeps the unknown
   top-level ``trustgate`` object on ``ChatCompletion.model_extra`` — asserted
   below, so the claim is measured, not assumed — but LangChain's
   ``_create_chat_result`` builds ``response_metadata`` from a fixed key list
   (``token_usage``, ``model_provider``, ``model_name``,
   ``system_fingerprint``, ``id``, ``service_tier``) and never hands that
   object to the caller. The envelope is dropped between the two libraries.
3. **The HEADER carrier DOES survive**, through ``ChatOpenAI``'s own
   ``include_response_headers=True`` option, arriving whole at
   ``response_metadata["headers"]``. So headers are the demo's carrier, and
   :func:`shashu.decision_from` — the existing parser, now exported — reads
   them.

Nothing here patches anything.
"""

from __future__ import annotations

import json

import openai
import pytest
from langchain_openai import ChatOpenAI

from shashu import decision_from, is_shashu_block, shashu_decision, shashu_http_client
from shashu.decision import DECISIONS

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

#: The three decisions that arrive on a delivered 200, and the three that
#: arrive as an HTTP error. Together they are exactly ``DECISIONS``; the
#: assertion below holds that, so a seventh decision added to the contract
#: fails this file instead of being quietly untested.
_DELIVERED = ("allow", "allow_altered", "not_checked")
_ERRORED = {"block": 400, "refuse": 400, "fail": 502}


def test_this_file_covers_every_decision_the_contract_names():
    assert sorted((*_DELIVERED, *_ERRORED)) == sorted(DECISIONS)


def _envelope_headers(
    decision: str, code: str, request_id: str = "req-1"
) -> dict[str, str]:
    return {
        "x-trustgate-decision": decision,
        "x-trustgate-code": code,
        "x-request-id": request_id,
        "x-trustgate-inspection": "input=checked;output=skipped",
    }


def _chat(gateway, **kwargs) -> ChatOpenAI:
    """A ChatOpenAI wired the way the demo wires it — our http client, no patching."""
    return ChatOpenAI(
        model="mock-model",
        base_url=f"{gateway.url}/v1",
        api_key="tg_sk_test",
        http_client=shashu_http_client(api_key="tg_sk_test"),
        include_response_headers=True,
        max_retries=0,
        **kwargs,
    )


# --- 1. WHAT DOES AND DOES NOT SURVIVE -------------------------------------


def test_openai_keeps_the_body_envelope_but_langchain_drops_it(mock_gateway):
    """The measurement behind the design. Both halves, in one test.

    If a future langchain-openai starts forwarding unknown top-level keys, the
    second assertion fails and we can simplify — which is the point of pinning
    the finding here rather than in a comment.
    """
    envelope = {
        "decision": "allow_altered",
        "code": "pii_masked",
        "altered": {"pii": 2},
    }
    body = {**_ANSWER, "trustgate": envelope}
    mock_gateway.responder = lambda request: (
        200,
        body,
        _envelope_headers("allow_altered", "pii_masked"),
    )

    # openai's own parsed object keeps it...
    raw = openai.OpenAI(
        base_url=f"{mock_gateway.url}/v1", api_key="tg_sk_test", max_retries=0
    ).chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    assert raw.model_extra["trustgate"] == envelope

    # ...and LangChain does not hand it to the caller.
    message = _chat(mock_gateway).invoke("hi")
    assert "trustgate" not in message.response_metadata
    assert "trustgate" not in message.additional_kwargs


def test_the_0_14_0_reader_cannot_read_an_aimessage(mock_gateway):
    """Why a new entry point was needed at all: the old one returns nothing here."""
    mock_gateway.responder = lambda request: (
        200,
        {**_ANSWER, "trustgate": {"decision": "allow"}},
        _envelope_headers("allow", "clean"),
    )
    message = _chat(mock_gateway).invoke("hi")
    assert shashu_decision(message) is None


def test_the_header_carrier_arrives_whole(mock_gateway):
    mock_gateway.responder = lambda request: (
        200,
        _ANSWER,
        _envelope_headers("allow", "clean"),
    )
    message = _chat(mock_gateway).invoke("hi")
    headers = message.response_metadata["headers"]
    assert headers["x-trustgate-decision"] == "allow"
    assert headers["x-request-id"] == "req-1"


# --- 2. ALL SIX DECISIONS, PRODUCED ----------------------------------------


@pytest.mark.parametrize("decision", _DELIVERED)
def test_a_delivered_decision_is_readable_from_the_message(mock_gateway, decision):
    mock_gateway.responder = lambda request: (
        200,
        _ANSWER,
        _envelope_headers(decision, "some_code", request_id="req-delivered"),
    )
    message = _chat(mock_gateway).invoke("hi")

    read = decision_from(None, message.response_metadata["headers"])
    assert read is not None
    assert read.decision == decision
    assert read.delivered is True
    assert read.code == "some_code"
    assert read.id == "req-delivered"
    assert read.carriers == ("headers",)


def test_allow_altered_is_recognised_as_altered(mock_gateway):
    """THE HIGHLIGHT: content was delivered AND policy edited it."""
    mock_gateway.responder = lambda request: (
        200,
        _ANSWER,
        _envelope_headers("allow_altered", "pii_masked"),
    )
    message = _chat(mock_gateway).invoke("my ssn is 123-45-6789")

    read = decision_from(None, message.response_metadata["headers"])
    assert read.decision == "allow_altered"
    assert read.is_altered is True
    assert read.delivered is True
    assert read.is_block is False


@pytest.mark.parametrize("decision,status", sorted(_ERRORED.items()))
def test_an_errored_decision_is_readable_from_the_raised_error(
    mock_gateway, decision, status
):
    mock_gateway.responder = lambda request: (
        status,
        {
            "error": {
                "message": "Shashu said so.",
                "type": "invalid_request_error",
                "code": "dlp_ssn_detected",
                "trustgate": {
                    "decision": decision,
                    "code": "dlp_ssn_detected",
                    "id": "req-err",
                },
            }
        },
        _envelope_headers(decision, "dlp_ssn_detected", request_id="req-err"),
    )
    with pytest.raises(openai.APIStatusError) as excinfo:
        _chat(mock_gateway).invoke("my ssn is 123-45-6789")

    read = shashu_decision(excinfo.value)
    assert read is not None
    assert read.decision == decision
    assert read.code == "dlp_ssn_detected"


# --- 3. ABSENCE BEHAVES EXACTLY AS TODAY -----------------------------------


def test_absence_yields_none_and_delivers_the_message(mock_gateway):
    """No envelope in either carrier: no decision, and nothing else changes.

    Most surfaces send nothing today. A reader that synthesised an ``allow``
    here would report a verdict the gateway never gave.
    """
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    message = _chat(mock_gateway).invoke("hi")

    assert decision_from(None, message.response_metadata["headers"]) is None
    assert decision_from(None, None) is None
    assert message.content == "ok"


def test_absence_on_an_error_yields_none_and_is_not_a_block(mock_gateway):
    """A genuine provider 400 that Shashu never spoke about stays not-a-block."""
    mock_gateway.responder = lambda request: (
        400,
        {
            "error": {
                "message": "you sent a bad model name",
                "type": "invalid_request_error",
            }
        },
        {},
    )
    with pytest.raises(openai.BadRequestError) as excinfo:
        _chat(mock_gateway).invoke("hi")

    assert shashu_decision(excinfo.value) is None
    assert is_shashu_block(excinfo.value) is False


# --- 4. is_shashu_block AGAINST THE REAL RAISED SHAPE -------------------
#
# In this shape the customer catches `openai.BadRequestError` raised THROUGH
# LangChain (langchain-openai subclasses it as OpenAIInvalidRequestError), not
# any Shashu exception type. 0.14.0's reader looked for `response_body`,
# which is OUR attribute name; `openai` calls the parsed body `body`, so a
# block whose envelope rode only in the body answered False — blocked content
# reported as delivered, the exact asymmetry the function documents.


def _block_gateway(mock_gateway, *, headers: bool):
    envelope = {
        "decision": "block",
        "code": "dlp_ssn_detected",
        "id": "req-blk",
        "message": "Blocked by Shashu policy.",
    }
    mock_gateway.responder = lambda request: (
        400,
        {
            "error": {
                "message": "Blocked by Shashu policy.",
                "type": "invalid_request_error",
                "code": "dlp_ssn_detected",
                "trustgate": envelope,
            }
        },
        _envelope_headers("block", "dlp_ssn_detected", request_id="req-blk")
        if headers
        else {},
    )


def test_is_trustgate_block_on_the_real_error_with_both_carriers(mock_gateway):
    _block_gateway(mock_gateway, headers=True)
    with pytest.raises(openai.BadRequestError) as excinfo:
        _chat(mock_gateway).invoke("my ssn is 123-45-6789")

    err = excinfo.value
    assert isinstance(err, openai.BadRequestError)
    assert is_shashu_block(err) is True
    assert shashu_decision(err).code == "dlp_ssn_detected"


def test_is_trustgate_block_on_the_real_error_with_the_body_carrier_alone(mock_gateway):
    """The failing-first case. A gateway that sends the envelope in the body
    and not in the headers is a supported state (§ the envelope's placements),
    and this is the one a customer's ``except`` branch has to survive."""
    _block_gateway(mock_gateway, headers=False)
    with pytest.raises(openai.BadRequestError) as excinfo:
        _chat(mock_gateway).invoke("my ssn is 123-45-6789")

    err = excinfo.value
    assert err.body["trustgate"]["decision"] == "block", "the harness sent no envelope"
    assert is_shashu_block(err) is True
    read = shashu_decision(err)
    assert read is not None and read.decision == "block"
    assert read.code == "dlp_ssn_detected"


def test_an_unrecognised_decision_on_the_real_error_is_still_a_block(mock_gateway):
    """Fails closed, on this path too — the contract's rule 2."""
    mock_gateway.responder = lambda request: (
        400,
        {
            "error": {
                "message": "?",
                "trustgate": {"decision": "quarantined_pending_review"},
            }
        },
        {},
    )
    with pytest.raises(openai.BadRequestError) as excinfo:
        _chat(mock_gateway).invoke("hi")

    read = shashu_decision(excinfo.value)
    assert read.decision == "block"
    assert read.raw_decision == "quarantined_pending_review"
    assert is_shashu_block(excinfo.value) is True


# --- 5. THE BLOCK-ENCODING REQUEST HEADER ----------------------------------


def test_the_client_asks_for_the_explicit_block_encoding(mock_gateway):
    """Documented default: a block comes back as a 400 naming the finding,
    not as a 200 whose empty content looks like a quiet model."""
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    _chat(mock_gateway).invoke("hi")

    assert mock_gateway.only.headers["trustgate-block-encoding"] == "explicit"


def test_the_caller_can_override_the_block_encoding(mock_gateway):
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    llm = ChatOpenAI(
        model="mock-model",
        base_url=f"{mock_gateway.url}/v1",
        api_key="tg_sk_test",
        http_client=shashu_http_client(api_key="tg_sk_test", block_encoding="legacy"),
        max_retries=0,
    )
    llm.invoke("hi")
    assert mock_gateway.only.headers["trustgate-block-encoding"] == "legacy"


def test_the_caller_can_send_no_block_encoding_at_all(mock_gateway):
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    llm = ChatOpenAI(
        model="mock-model",
        base_url=f"{mock_gateway.url}/v1",
        api_key="tg_sk_test",
        http_client=shashu_http_client(api_key="tg_sk_test", block_encoding=None),
        max_retries=0,
    )
    llm.invoke("hi")
    assert "trustgate-block-encoding" not in mock_gateway.only.headers


# --- 6. THE REQUEST IS ATTRIBUTED ------------------------------------------


def test_every_hop_carries_one_trace_and_one_session(mock_gateway):
    """Two calls through ONE factory client land in one session in the audit
    screen — which is the whole reason the ids are minted at construction."""
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    llm = _chat(mock_gateway)
    llm.invoke("first")
    llm.invoke("second")

    first, second = mock_gateway.requests
    assert (
        first.headers["x-trustgate-trace-id"] == second.headers["x-trustgate-trace-id"]
    )
    assert (
        first.headers["x-trustgate-session-id"]
        == second.headers["x-trustgate-session-id"]
    )
    assert first.headers["x-trustgate-source"] == "local_script"
    assert json.loads(first.headers["x-trustgate-source-tool"])
