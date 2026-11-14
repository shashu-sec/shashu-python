"""Uncollected telemetry must not look like healthy telemetry.

`_flush_spans` no-ops when no gateway address is configured. That is the right
behaviour — SHASHU is self-hosted and there is no address to guess — but it
was SILENT, so a process buffering spans it would never send looked exactly
like one whose telemetry was arriving. One warning, once per process.
"""

from __future__ import annotations

import logging
import sys

import pytest

import shashu.tracer  # noqa: F401 - imported for the side effect below

#: `trustgate/__init__.py` binds the Tracer SINGLETON to the package attribute
#: `tracer`, which shadows the submodule of the same name — so
#: `import shashu.tracer as m` hands back the OBJECT, not the module, and
#: every `setattr` on it lands on an instance nothing reads. Reach for the
#: module through sys.modules, which the shadowing does not touch.
tracer_module = sys.modules["shashu.tracer"]


@pytest.fixture(autouse=True)
def _clean_tracer_state(monkeypatch):
    monkeypatch.delenv("SHASHU_BASE_URL", raising=False)
    monkeypatch.delenv("SHASHU_API_KEY", raising=False)
    monkeypatch.delenv("SHASHU_DISABLE", raising=False)
    monkeypatch.delenv("TRUSTGATE_BASE_URL", raising=False)
    monkeypatch.delenv("TRUSTGATE_API_KEY", raising=False)
    monkeypatch.delenv("TRUSTGATE_DISABLE", raising=False)
    monkeypatch.setattr(
        tracer_module, "_config", {"api_key": None, "gateway_url": None}
    )
    monkeypatch.setattr(tracer_module, "_span_buffer", [])
    monkeypatch.setattr(
        tracer_module, "_unaddressed_flush_warned", False, raising=False
    )
    yield


def _buffer_one_span():
    tracer_module._span_buffer.append({"name": "s", "trace_id": "t"})


def test_an_unaddressed_flush_warns(caplog):
    _buffer_one_span()
    with caplog.at_level(logging.WARNING, logger="shashu.tracer"):
        tracer_module._flush_spans()

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(messages) == 1, f"expected exactly one warning, got {messages}"
    assert "SHASHU_BASE_URL" in messages[0]
    assert "TRUSTGATE_BASE_URL" in messages[0]
    assert "1" in messages[0], "the warning does not say how many spans were dropped"


def test_it_warns_only_once_per_process(caplog):
    with caplog.at_level(logging.WARNING, logger="shashu.tracer"):
        for _ in range(5):
            _buffer_one_span()
            tracer_module._flush_spans()

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, f"a per-flush warning would flood a log: {len(warnings)}"


def test_a_configured_flush_does_not_warn(caplog, mock_gateway):
    tracer_module._config["gateway_url"] = mock_gateway.url
    tracer_module._config["api_key"] = "tg_sk_test"
    _buffer_one_span()
    with caplog.at_level(logging.WARNING, logger="shashu.tracer"):
        tracer_module._flush_spans()

    assert [
        r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
    ] == []


def test_an_empty_buffer_does_not_warn(caplog):
    """Nothing was uncollected, so there is nothing to be honest about."""
    with caplog.at_level(logging.WARNING, logger="shashu.tracer"):
        tracer_module._flush_spans()

    assert [
        r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
    ] == []


def test_the_kill_switch_does_not_warn(caplog, monkeypatch):
    """TRUSTGATE_DISABLE=1 is a deliberate choice, not an accident to report."""
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    _buffer_one_span()
    with caplog.at_level(logging.WARNING, logger="shashu.tracer"):
        tracer_module._flush_spans()

    assert [
        r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
    ] == []


def test_the_warning_names_no_hostname(caplog):
    """Same rule as the config error: there is no address to suggest."""
    import re

    _buffer_one_span()
    with caplog.at_level(logging.WARNING, logger="shashu.tracer"):
        tracer_module._flush_spans()

    message = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING][
        0
    ]
    assert not re.search(r"https?://", message)
    assert not re.search(r"\b[a-z0-9-]+\.(io|com|net|ai|dev|local)\b", message, re.I)
