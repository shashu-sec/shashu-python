"""Trace ids the SDK mints are the standard form: 32 lowercase hex characters.

The gateway stores a trace id without dashes, so a dashed id handed back to a
caller could not be looked up by that spelling. A trace id the caller (or the
environment) supplies is passed through unchanged.

A call outside a span gets its own trace; calls inside one ``tracer.span()``
share it.
"""

from __future__ import annotations

import re

from shashu import Shashu
from shashu.context import build_shashu_headers
from shashu.tracer import tracer

HEX32 = re.compile(r"^[0-9a-f]{32}$")
_TRACE = "x-shashu-trace-id"
_MESSAGES = [{"role": "user", "content": "hi"}]


def _clean_env(monkeypatch) -> None:
    for name in ("N8N_EXECUTION_ID", "GITHUB_RUN_ID", "GITLAB_CI", "CI_PIPELINE_ID"):
        monkeypatch.delenv(name, raising=False)


def _traces(gateway) -> list[str]:
    return [r.headers.get(_TRACE) for r in gateway.requests]


def test_a_call_outside_a_span_sends_a_32_hex_trace_id(mock_gateway, monkeypatch):
    _clean_env(monkeypatch)
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES)
    assert HEX32.match(mock_gateway.only.headers[_TRACE])


def test_the_header_builder_mints_32_hex(monkeypatch):
    _clean_env(monkeypatch)
    assert HEX32.match(build_shashu_headers(api_key="k")[_TRACE])


def test_a_span_trace_id_is_32_hex(mock_gateway, monkeypatch):
    _clean_env(monkeypatch)
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        with tracer.span("run") as span_id:
            assert HEX32.match(tracer.trace_id)
            assert span_id
            tg.chat.completions.create(model="m", messages=_MESSAGES)
    assert HEX32.match(mock_gateway.only.headers[_TRACE])


def test_build_invocation_headers_mints_32_hex(monkeypatch):
    _clean_env(monkeypatch)
    with Shashu(base_url="http://127.0.0.1:9", api_key="k", agent_id="a") as tg:
        assert HEX32.match(tg.build_invocation_headers()[_TRACE])


def test_two_calls_without_a_span_are_two_traces(mock_gateway, monkeypatch):
    _clean_env(monkeypatch)
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES)
        tg.chat.completions.create(model="m", messages=_MESSAGES)
    first, second = _traces(mock_gateway)
    assert first != second


def test_calls_inside_one_span_share_one_trace(mock_gateway, monkeypatch):
    _clean_env(monkeypatch)
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        with tracer.span("conversation"):
            for _ in range(3):
                tg.chat.completions.create(model="m", messages=_MESSAGES)
    traces = _traces(mock_gateway)
    assert len(traces) == 3
    assert len(set(traces)) == 1
    assert HEX32.match(traces[0])


def test_a_trace_id_the_caller_supplies_is_sent_unchanged(mock_gateway, monkeypatch):
    _clean_env(monkeypatch)
    given = "0F713837-1218-4EFB-ABCD-000000000001"
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        with tracer.incoming({"x-shashu-trace-id": given}):
            tg.chat.completions.create(model="m", messages=_MESSAGES)
    assert mock_gateway.only.headers[_TRACE] == given


def test_an_environment_run_id_is_used_unchanged(mock_gateway, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("GITHUB_RUN_ID", "1234567890")
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES)
    assert mock_gateway.only.headers[_TRACE] == "1234567890"
