"""Config guards: no default gateway address, fail loud, kill switch.

SHASHU is self-hosted. An SDK that quietly falls back to a vendor-branded
hostname when the operator forgot to configure one sends that operator's
prompts to a host they never named. These tests pin the three behaviours that
make that impossible: resolution order, the loud failure, and the off switch.

Nothing here may touch the network. ``_no_network`` (autouse) makes any DNS
lookup or socket connect an immediate failure, so a regression that reaches
out is a test error rather than a slow test.
"""

from __future__ import annotations

import importlib.util
import logging
import socket
from importlib import import_module

import pytest

from shashu.exceptions import ShashuConfigError, ShashuError
from shashu.patch import patch_all, patch_anthropic, patch_openai

_ENV_VARS = (
    "SHASHU_BASE_URL",
    "SHASHU_ANTHROPIC_BASE_URL",
    "SHASHU_GEMINI_BASE_URL",
    "SHASHU_DISABLE",
    "SHASHU_API_KEY",
    "TRUSTGATE_BASE_URL",
    "TRUSTGATE_ANTHROPIC_BASE_URL",
    "TRUSTGATE_GEMINI_BASE_URL",
    "TRUSTGATE_DISABLE",
    "TRUSTGATE_API_KEY",
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any attempt to resolve or connect to a host fails the test outright."""

    def _refuse(*args: object, **kwargs: object):
        raise AssertionError("test attempted to reach the network")

    monkeypatch.setattr(socket, "getaddrinfo", _refuse)
    monkeypatch.setattr(socket.socket, "connect", _refuse)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test sees only the configuration it sets itself."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def openai_init(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Record the kwargs the patched ``openai.OpenAI.__init__`` applies.

    Installs a recording stand-in as the *original* __init__ before patching,
    so constructing a client runs no real OpenAI code and opens no socket. The
    module attribute is restored afterwards — ``patch_openai`` rebinds it
    globally and never puts it back.
    """
    import openai

    recorded: dict = {}

    def _recording_init(self: object, *args: object, **kwargs: object) -> None:
        recorded.clear()
        recorded.update(kwargs)

    monkeypatch.setattr(openai.OpenAI, "__init__", _recording_init, raising=True)
    return recorded


def _construct_openai() -> None:
    import openai

    openai.OpenAI(api_key="tg_sk_not_a_real_key")


# --------------------------------------------------------------------------- #
# 1. Unset address + no argument -> loud failure that names the env var
# --------------------------------------------------------------------------- #


def test_unset_address_raises_config_error(openai_init: dict) -> None:
    with pytest.raises(ShashuConfigError) as exc:
        patch_openai()

    message = str(exc.value)
    assert "TRUSTGATE_BASE_URL" in message
    assert "base_url" in message


def test_config_error_is_a_trustgate_error() -> None:
    assert issubclass(ShashuConfigError, ShashuError)


def test_config_error_message_names_no_hostname(openai_init: dict) -> None:
    """The message must not hand the operator a host to copy-paste."""
    with pytest.raises(ShashuConfigError) as exc:
        patch_openai()

    message = str(exc.value)
    assert "shashu.ai" not in message
    assert "://" not in message


def test_patch_all_raises_when_nothing_is_configured(openai_init: dict) -> None:
    with pytest.raises(ShashuConfigError):
        patch_all()


def test_patch_anthropic_raises_and_names_the_env_var() -> None:
    """anthropic is an optional dependency; its absence is not a config error,
    so this can only be asserted where the package is actually installed."""
    pytest.importorskip("anthropic")

    with pytest.raises(ShashuConfigError) as exc:
        patch_anthropic()

    assert "TRUSTGATE_BASE_URL" in str(exc.value)
    assert "TRUSTGATE_ANTHROPIC_BASE_URL" in str(exc.value)


def test_patch_anthropic_is_a_noop_without_the_package() -> None:
    """The other half of the pair: a missing optional dependency must stay a
    clean no-op and must NOT be reported as misconfiguration."""
    if importlib.util.find_spec("anthropic") is not None:
        pytest.skip("anthropic is installed; the raising case covers this")

    assert patch_anthropic() is None


def test_blank_env_var_is_not_an_address(
    monkeypatch: pytest.MonkeyPatch, openai_init: dict
) -> None:
    monkeypatch.setenv("TRUSTGATE_BASE_URL", "   ")
    with pytest.raises(ShashuConfigError):
        patch_openai()


# --------------------------------------------------------------------------- #
# 2 + 3. Resolution order: explicit argument -> env -> raise
# --------------------------------------------------------------------------- #


def test_explicit_argument_wins_over_env(
    monkeypatch: pytest.MonkeyPatch, openai_init: dict
) -> None:
    monkeypatch.setenv("TRUSTGATE_BASE_URL", "https://from-env.invalid")
    patch_openai(base_url="https://from-argument.invalid")
    _construct_openai()

    assert openai_init["base_url"] == "https://from-argument.invalid/v1"


def test_env_var_used_when_no_argument(
    monkeypatch: pytest.MonkeyPatch, openai_init: dict
) -> None:
    monkeypatch.setenv("TRUSTGATE_BASE_URL", "https://from-env.invalid")
    patch_openai()
    _construct_openai()

    assert openai_init["base_url"] == "https://from-env.invalid/v1"


# --------------------------------------------------------------------------- #
# 4. TRUSTGATE_DISABLE=1 — the kill switch
# --------------------------------------------------------------------------- #


def test_disable_makes_patch_all_a_noop(
    monkeypatch: pytest.MonkeyPatch, openai_init: dict
) -> None:
    """No address configured at all, yet patch_all() returns cleanly and the
    client is left exactly as it was."""
    import openai

    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    before = openai.OpenAI.__init__

    assert patch_all() is None

    assert openai.OpenAI.__init__ is before
    _construct_openai()
    assert "base_url" not in openai_init
    assert "default_headers" not in openai_init


def test_disable_also_no_ops_the_individual_patchers(
    monkeypatch: pytest.MonkeyPatch, openai_init: dict
) -> None:
    import openai

    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    before = openai.OpenAI.__init__

    patch_openai(base_url="https://explicit.invalid")
    patch_anthropic(base_url="https://explicit.invalid")

    assert openai.OpenAI.__init__ is before


def test_disable_emits_no_startup_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, openai_init: dict
) -> None:
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    with caplog.at_level(logging.INFO, logger="shashu"):
        patch_all()

    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []


# --------------------------------------------------------------------------- #
# 5. The startup line — one line, what was patched, no credentials
# --------------------------------------------------------------------------- #


def test_startup_line_is_emitted_once_and_carries_no_credential(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, openai_init: dict
) -> None:
    monkeypatch.setenv("TRUSTGATE_API_KEY", "tg_sk_secret_value_do_not_log")
    monkeypatch.setenv("TRUSTGATE_BASE_URL", "https://gw.invalid")

    with caplog.at_level(logging.INFO, logger="shashu"):
        patch_all()

    records = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert len(records) == 1

    line = records[0].getMessage()
    assert "openai.OpenAI" in line
    assert "https://gw.invalid/v1" in line
    assert "tg_sk_secret_value_do_not_log" not in line
    assert "authorization" not in line.lower()
    assert "\n" not in line


def test_startup_line_is_info_not_print(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture,
    openai_init: dict,
) -> None:
    monkeypatch.setenv("TRUSTGATE_BASE_URL", "https://gw.invalid")
    with caplog.at_level(logging.INFO, logger="shashu"):
        patch_openai()

    assert capsys.readouterr().out == ""
    assert len(caplog.records) == 1
    assert caplog.records[0].name.startswith("shashu")


# --------------------------------------------------------------------------- #
# The same two rules on the telemetry path
# --------------------------------------------------------------------------- #


def test_telemetry_has_no_default_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unconfigured span flush resolves to no address, so it cannot post."""
    # NOT `from shashu import tracer` — that name is rebound in
    # trustgate/__init__.py to the Tracer *instance*, so it has none of
    # the module globals this test reaches for.
    tracer_mod = import_module("shashu.tracer")

    monkeypatch.setitem(tracer_mod._config, "gateway_url", None)
    monkeypatch.setenv("TRUSTGATE_API_KEY", "tg_sk_not_a_real_key")

    _api_key, gateway_url = tracer_mod._get_flush_config()
    assert gateway_url is None

    # ...and the flush is a clean no-op rather than a post to a guessed host.
    monkeypatch.setattr(tracer_mod, "_span_buffer", [{"span_id": "s1"}])
    tracer_mod._flush_spans()


def test_telemetry_flush_is_disabled_by_the_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # NOT `from shashu import tracer` — that name is rebound in
    # trustgate/__init__.py to the Tracer *instance*, so it has none of
    # the module globals this test reaches for.
    tracer_mod = import_module("shashu.tracer")

    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    monkeypatch.setenv("TRUSTGATE_API_KEY", "tg_sk_not_a_real_key")
    monkeypatch.setenv("TRUSTGATE_BASE_URL", "https://gw.invalid")
    monkeypatch.setattr(tracer_mod, "_span_buffer", [{"span_id": "s1"}])

    tracer_mod._flush_spans()

    # The buffer is untouched: nothing was drained, so nothing was sent.
    assert tracer_mod._span_buffer == [{"span_id": "s1"}]


def test_disabled_tracer_records_no_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    # NOT `from shashu import tracer` — that name is rebound in
    # trustgate/__init__.py to the Tracer *instance*, so it has none of
    # the module globals this test reaches for.
    tracer_mod = import_module("shashu.tracer")

    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")
    monkeypatch.setattr(tracer_mod, "_span_buffer", [])

    with tracer_mod.tracer.span("unit-test-span"):
        pass

    assert tracer_mod._span_buffer == []
