"""Which id a Decision carries, and which one points at what.

FIX 2, and it does NOT do what the ticket asked, because the gateway cannot
support it yet. What was established, from the gateway repo:

* ``Envelope.headers()`` (``core/app/contract/envelope.py:420-447``) emits four
  headers and exactly one id among them: ``x-request-id``.
* Its value is ``Envelope.id``, which every refusal site fills from
  ``contract_record_id()`` (``core/app/proxy/helpers.py:198-220``). That
  function returns the TRACE id, deliberately and with its reasoning written
  out: the gateway's own per-request ``request_id`` "is bound per request but
  written to no table". So ``x-request-id`` is constant across a tool loop.
* The one per-request header the gateway does send is
  ``x-trustgate-request-id`` (``core/app/middleware/trace_context.py:145``) —
  and it is the value helpers.py names as resolving to nothing. ``audit_log``
  confirms it: no ``request_id`` column, and the per-request key is
  ``transaction_id`` (``core/app/database.py:684``), which is emitted on NO
  response header at all.

So "a block points at its own audit row" is not reachable from the wire today;
it needs the gateway to put ``transaction_id`` on a header. What IS reachable,
and is what this file proves, is telling the two ids apart:

* :attr:`Decision.id` keeps its meaning — the value that RESOLVES to a stored
  record. Unchanged, so nothing that reads it starts pointing at nothing.
* :attr:`Decision.trace_id` names that same value as what it is.
* :attr:`Decision.request_id` is the per-hop value, distinct on every hop of a
  tool loop, and documented as NOT resolving to a record yet.
"""

from __future__ import annotations

from langchain_openai import ChatOpenAI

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


def test_two_hops_of_one_session_differ_by_request_id_and_share_the_trace(mock_gateway):
    """The ticket's test, against the ids the gateway actually sends.

    Two calls through ONE factory client — the shape of an agent's tool loop,
    which is why they share a session and a trace. Before this, both hops read
    the same Decision.id and a block could not be told from its sibling.
    """
    hops = iter(("req-hop-1", "req-hop-2"))

    def responder(request):
        # The gateway echoes the SDK's own trace header (trace_context.py:150)
        # and mints a per-request id (line 145). x-request-id is the envelope's
        # id, which is the TRACE id (helpers.py:198) — constant, on purpose.
        trace = request.headers["x-trustgate-trace-id"]
        return (
            200,
            _ANSWER,
            {
                "x-trustgate-decision": "allow",
                "x-trustgate-inspection": "input=checked;output=checked",
                "x-trustgate-request-id": next(hops),
                "x-trustgate-trace-id": trace,
                "x-request-id": trace,
            },
        )

    mock_gateway.responder = responder
    llm = ChatOpenAI(
        model="mock-model",
        base_url=f"{mock_gateway.url}/v1",
        api_key="tg_sk_test",
        http_client=shashu_http_client(api_key="tg_sk_test"),
        max_retries=0,
        include_response_headers=True,
    )

    first = decision_from(None, llm.invoke("hop one").response_metadata["headers"])
    second = decision_from(None, llm.invoke("hop two").response_metadata["headers"])

    assert len(mock_gateway.requests) == 2

    # The fix: two hops, two request ids.
    assert first.request_id == "req-hop-1"
    assert second.request_id == "req-hop-2"
    assert first.request_id != second.request_id

    # And one trace across both, under its own name.
    assert first.trace_id == second.trace_id
    assert first.trace_id is not None

    # `id` is unchanged and is still the value that resolves to a record.
    assert first.id == first.trace_id
    assert first.id == second.id


def test_request_id_is_absent_rather_than_invented_when_the_header_is_not_sent(
    mock_gateway,
):
    """A gateway that does not send it yields None — never the trace id
    silently standing in for it, which would make the two ids look distinct
    when they are not."""
    mock_gateway.responder = lambda request: (
        200,
        _ANSWER,
        {
            "x-trustgate-decision": "allow",
            "x-trustgate-inspection": "input=checked;output=checked",
            "x-request-id": "trace-only",
        },
    )
    llm = ChatOpenAI(
        model="mock-model",
        base_url=f"{mock_gateway.url}/v1",
        api_key="tg_sk_test",
        http_client=shashu_http_client(api_key="tg_sk_test"),
        max_retries=0,
        include_response_headers=True,
    )
    read = decision_from(None, llm.invoke("hi").response_metadata["headers"])

    assert read.id == "trace-only"
    assert read.request_id is None
    assert read.trace_id == "trace-only"
