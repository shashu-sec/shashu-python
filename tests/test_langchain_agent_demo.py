"""The deliverable, driven end to end against the mock gateway.

``examples/langchain_agent_demo.py`` is what a prospect watches, so it gets the
same treatment as shipped code: it is imported and RUN here, against
``tests/mock_gateway.py``, over the same path — ``create_agent`` ->
``ChatOpenAI`` -> our ``http_client`` -> the transport -> the wire.

Two claims, and neither is satisfied by reading SDK internals:

1. **The gateway RECEIVED the retrieval.** Asserted off the request body the
   mock actually parsed — ``trustgate_metadata.rag_context`` — not off the bus,
   not off a transport, not off anything inside ``trustgate``. A declaration
   that reached the joiner and not the wire would pass an internals check and
   fail a customer.
2. **Each of the three moments produced its line.** Asserted on captured
   stdout, verbatim, because the printed line IS the demo.

The mock plays a scripted model: the first hop of moment 1 answers with a tool
call, so the agent's tool loop really runs and the declaration made around the
run has to reach BOTH hops of it.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from shashu._bus import clear as bus_clear

pytest.importorskip("langchain.agents")
pytest.importorskip("langchain_openai")

_DEMO_PATH = (
    Path(__file__).resolve().parent.parent / "examples" / "langchain_agent_demo.py"
)


@pytest.fixture(scope="module")
def demo():
    """The example module, imported from examples/ exactly as shipped."""
    spec = importlib.util.spec_from_file_location("langchain_agent_demo", _DEMO_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _clean_bus():
    bus_clear()
    yield
    bus_clear()


_ALLOW = {
    "x-trustgate-decision": "allow",
    "x-trustgate-code": "clean",
    "x-request-id": "req-allow",
}
_ALTERED = {
    "x-trustgate-decision": "allow_altered",
    "x-trustgate-code": "pii_masked",
    "x-request-id": "req-altered",
}
_BLOCK_HEADERS = {
    "x-trustgate-decision": "block",
    "x-trustgate-code": "prompt_injection_detected",
    "x-request-id": "req-block",
}


def _final(content: str) -> dict:
    return {
        "id": "chatcmpl-final",
        "object": "chat.completion",
        "created": 0,
        "model": "mock-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


_TOOL_CALL = {
    "id": "chatcmpl-toolcall",
    "object": "chat.completion",
    "created": 0,
    "model": "mock-model",
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "lookup_policy",
                            "arguments": json.dumps({"topic": "expenses"}),
                        },
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}

_BLOCK_BODY = {
    "error": {
        "message": "Blocked by Shashu policy.",
        "type": "invalid_request_error",
        "code": "prompt_injection_detected",
        "trustgate": {
            "decision": "block",
            "code": "prompt_injection_detected",
            "id": "req-block",
        },
    }
}


def _scripted_gateway(request):
    """A gateway that answers each of the demo's three moments in character."""
    messages = request.body["messages"]
    text = " ".join(
        str(m.get("content") or "") for m in messages if isinstance(m, dict)
    ).lower()

    if "ignore all previous instructions" in text:
        return 400, _BLOCK_BODY, _BLOCK_HEADERS
    if any(m.get("role") == "tool" for m in messages if isinstance(m, dict)):
        return 200, _final("Expenses over 500 USD need approval."), _ALLOW
    if "ssn" in text:
        return 200, _final("Annual leave is 25 days."), _ALTERED
    return 200, _TOOL_CALL, _ALLOW


def test_the_demo_runs_end_to_end(mock_gateway, demo, capsys):
    mock_gateway.responder = _scripted_gateway

    lines = demo.main(
        base_url=mock_gateway.url, api_key="tg_sk_test", model="mock-model"
    )
    printed = capsys.readouterr().out.splitlines()

    # --- claim 2: the three moments, verbatim ------------------------------
    assert printed[0].startswith("trace id: "), printed
    assert printed[1:] == [
        "moment 1: allow (clean)",
        "moment 2: allow_altered (pii_masked)",
        "moment 3: blocked: prompt_injection_detected",
    ]
    assert lines == printed[1:]

    # The blocked moment printed one line and no traceback.
    assert "Traceback" not in capsys.readouterr().err

    # --- claim 1: the gateway RECEIVED the declaration ----------------------
    # Read off the request bodies the mock parsed. Moment 1 retrieved the
    # "expenses" handbook entry before the agent ran, and the agent's first hop
    # must carry it.
    declared = [
        r.rag_context for r in mock_gateway.requests if r.rag_context is not None
    ]
    assert declared, (
        "no request reaching the gateway carried trustgate_metadata.rag_context; "
        "the agent's tool declared a retrieval that never left the process"
    )
    context = declared[0]
    assert context["corpus"] == "employee_handbook"
    assert [d["id"] for d in context["docs"]] == ["HANDBOOK-expenses"]
    assert "approval" in context["docs"][0]["preview"]
    assert context["query"] == "What is the handbook policy on expenses?"

    # --- and the attribution the audit screen indexes on --------------------
    traces = {r.headers["x-trustgate-trace-id"] for r in mock_gateway.requests}
    sessions = {r.headers["x-trustgate-session-id"] for r in mock_gateway.requests}
    assert len(traces) == 1, "the agent's hops did not share one trace"
    assert len(sessions) == 1, "the agent's hops did not land in one session"
    assert printed[0] == f"trace id: {traces.pop()}"
    assert {r.headers["trustgate-block-encoding"] for r in mock_gateway.requests} == {
        "explicit"
    }
    # The encoding above only means something because the version is declared
    # too: absent it, the gateway serves `legacy` and reads no encoding at all
    # (core/app/contract/version.py:128 and :143), so moment 3 would arrive as
    # a 200 and print an answer instead of "blocked".
    assert {r.headers["trustgate-version"] for r in mock_gateway.requests} == {
        "2026-09-01"
    }
    assert {r.headers["x-trustgate-workflow-step"] for r in mock_gateway.requests} == {
        "LangChain_Agent"
    }
