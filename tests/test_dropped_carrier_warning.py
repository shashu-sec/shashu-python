"""The decision carrier that reached the wire and not the caller.

**The defect.** A customer wiring ``ChatOpenAI`` the way the README shows must
also pass ``include_response_headers=True``. Without it LangChain hands back an
``AIMessage`` with no ``headers`` in ``response_metadata`` at all, so the only
carrier that survives that library boundary is gone and every decision the
customer reads is ``None`` -- no error, no warning, nothing. The gateway said
``block``; the application saw silence.

**Why the warning is not in the transport.** Measured against langchain-openai
1.6.1 / openai 3.9.0, and re-measured by
``test_the_wire_still_carries_the_decision_without_the_flag`` below, the four
states are:

| state                     | carrier ON THE WIRE | carrier AT THE CALLER |
|---------------------------|---------------------|-----------------------|
| gateway emits, flag on    | yes                 | yes                   |
| gateway emits, flag OFF   | **yes**             | no                    |
| gateway silent, flag on   | no                  | no                    |
| gateway silent, flag off  | no                  | no                    |

So "a response arrived carrying no decision carrier at all" is NOT the defect --
it is rows 3 and 4, the gateway that does not emit yet, which
``contracts/decision-envelope.v1.md`` calls today's behaviour everywhere and
which must stay silent. A warning on that condition would fire on exactly the
case it must not, and never on the case it must.

The two ARE distinguishable, from two observation points taken together:

  * the transport sees the wire, and rows 1-2 carry ``x-trustgate-decision``
    there while rows 3-4 do not;
  * :func:`shashu.decision_from` sees what the caller was actually handed.

Row 2 is the only state where this process has seen a carrier arrive AND the
caller hands the parser nothing to read. That conjunction is the warning's
condition, and it is why the transport records what it saw.

Mirrors 0.14.0's ``tracer`` fix -- one ``logger.warning`` per process, from a
module-level flag -- rather than inventing a second pattern.
"""

from __future__ import annotations

import logging

import pytest
from langchain_openai import ChatOpenAI

import shashu.decision as decision_module
from shashu import decision_from, shashu_http_client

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

_HEADERS = {
    "x-trustgate-decision": "allow_altered",
    "x-trustgate-code": "pii_output",
    "x-request-id": "req-1",
    "x-trustgate-inspection": "input=checked;output=checked",
}


@pytest.fixture(autouse=True)
def _fresh_process_state():
    """Both flags are module-level and once-per-PROCESS, so a suite sharing one
    interpreter would let an earlier test decide a later one's outcome."""
    decision_module.reset_carrier_state_for_tests()
    yield
    decision_module.reset_carrier_state_for_tests()


def _chat(gateway, *, include_headers: bool) -> ChatOpenAI:
    return ChatOpenAI(
        model="mock-model",
        base_url=f"{gateway.url}/v1",
        api_key="tg_sk_test",
        http_client=shashu_http_client(api_key="tg_sk_test"),
        include_response_headers=include_headers,
        max_retries=0,
    )


def _warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == "shashu.decision"
    ]


# --- the measurement the design rests on -----------------------------------


def test_the_wire_still_carries_the_decision_without_the_flag(mock_gateway):
    """Rows 1 and 2 of the table above, asserted rather than assumed.

    If a future langchain-openai starts forwarding headers unconditionally,
    this fails and the warning can be deleted -- which is the point of pinning
    the finding here rather than in a comment.
    """
    mock_gateway.responder = lambda request: (200, _ANSWER, _HEADERS)

    with_flag = _chat(mock_gateway, include_headers=True).invoke("hi")
    assert (
        with_flag.response_metadata["headers"]["x-trustgate-decision"]
        == "allow_altered"
    )

    without_flag = _chat(mock_gateway, include_headers=False).invoke("hi")
    assert "headers" not in without_flag.response_metadata

    # ...and yet the gateway sent it. Both requests were answered identically.
    assert len(mock_gateway.requests) == 2


# --- the warning -----------------------------------------------------------


def test_a_dropped_carrier_is_reported(mock_gateway, caplog):
    """THE DEFECT. The gateway decided; the caller reads None; say so once."""
    mock_gateway.responder = lambda request: (200, _ANSWER, _HEADERS)
    message = _chat(mock_gateway, include_headers=False).invoke("hi")

    with caplog.at_level(logging.WARNING, logger="shashu.decision"):
        read = decision_from(None, message.response_metadata.get("headers"))

    assert read is None
    assert len(_warnings(caplog)) == 1
    assert "include_response_headers" in _warnings(caplog)[0]


def test_it_is_reported_once_per_process(mock_gateway, caplog):
    """A warning per call would flood the log of the long-running service that
    most needs to read it -- the tracer's reason, unchanged."""
    mock_gateway.responder = lambda request: (200, _ANSWER, _HEADERS)
    message = _chat(mock_gateway, include_headers=False).invoke("hi")

    with caplog.at_level(logging.WARNING, logger="shashu.decision"):
        for _ in range(5):
            decision_from(None, message.response_metadata.get("headers"))

    assert len(_warnings(caplog)) == 1


# --- and the four states it must stay silent in ----------------------------


def test_silent_when_the_gateway_does_not_emit_a_decision(mock_gateway, caplog):
    """Rows 3 and 4 -- today's behaviour on most surfaces. The envelope's
    "Absence" section: a reader that treated this as a problem would report one
    on every request currently in production."""
    mock_gateway.responder = lambda request: (200, _ANSWER, {})
    message = _chat(mock_gateway, include_headers=False).invoke("hi")

    with caplog.at_level(logging.WARNING, logger="shashu.decision"):
        assert decision_from(None, message.response_metadata.get("headers")) is None
        assert decision_from(None, None) is None

    assert _warnings(caplog) == []


def test_silent_when_the_caller_did_plumb_headers_that_carried_nothing(
    mock_gateway, caplog
):
    """A real header mapping with no envelope in it is the gateway's answer,
    not a wiring mistake -- even in a process that HAS seen a carrier."""
    mock_gateway.responder = lambda request: (200, _ANSWER, _HEADERS)
    _chat(mock_gateway, include_headers=True).invoke("hi")  # arms the wire flag

    with caplog.at_level(logging.WARNING, logger="shashu.decision"):
        assert decision_from(None, {"content-type": "application/json"}) is None

    assert _warnings(caplog) == []


def test_silent_when_the_decision_was_actually_read(mock_gateway, caplog):
    mock_gateway.responder = lambda request: (200, _ANSWER, _HEADERS)
    message = _chat(mock_gateway, include_headers=True).invoke("hi")

    with caplog.at_level(logging.WARNING, logger="shashu.decision"):
        read = decision_from(None, message.response_metadata["headers"])

    assert read is not None and read.decision == "allow_altered"
    assert _warnings(caplog) == []


def test_silent_when_the_body_carried_the_decision(mock_gateway, caplog):
    """The body is a carrier too. A decision read off it is a decision read."""
    mock_gateway.responder = lambda request: (
        200,
        {**_ANSWER, "trustgate": {"decision": "allow"}},
        _HEADERS,
    )
    _chat(mock_gateway, include_headers=False).invoke("hi")  # arms the wire flag

    with caplog.at_level(logging.WARNING, logger="shashu.decision"):
        read = decision_from({"trustgate": {"decision": "allow"}}, None)

    assert read is not None
    assert _warnings(caplog) == []
