"""Make the repo's own `src/shashu` win over any installed `shashu`.

Without this, `pytest tests/` on a machine that has `pip install shashu-ai`
imports the **published wheel** from site-packages and the suite silently
reports on code that is not in this working tree. Measured on 2026-09-01: a
run that should have failed three tests reported 50 passed, because it never
loaded the edits.

This is the same class of defect the 0.10.0 changes are about — a green suite
that proves nothing — so it is fixed here rather than left as folklore.
"""

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "src"
if _SRC.is_dir():
    sys.path.insert(0, str(_SRC))


# Every variable _detect_source(), _get_trace_id() and _get_workflow_name() read
# to decide which managed runtime it is in (src/shashu/context.py). Clearing
# all of them before each test means a test sees only the environment it sets up
# itself.
_SHASHU_ENV = (
    "SHASHU_BASE_URL",
    "SHASHU_ANTHROPIC_BASE_URL",
    "SHASHU_GEMINI_BASE_URL",
    "SHASHU_DISABLE",
    "SHASHU_API_KEY",
)

_MANAGED_RUNTIME_ENV = (
    "N8N_EXECUTION_ID",
    "N8N_WORKFLOW_ID",
    "N8N_WORKFLOW_NAME",
    "N8N_NODE_ID",
    "N8N_NODE_NAME",
    "GITHUB_ACTIONS",
    "GITHUB_RUN_ID",
    "GITHUB_WORKFLOW",
    "GITLAB_CI",
    "CI_PIPELINE_ID",
    "CI_PIPELINE_SOURCE",
    "CI_JOB_NAME",
)


@pytest.fixture(autouse=True)
def _isolate_managed_runtime_env(monkeypatch):
    """Stop the ambient environment leaking into the source-detection tests.

    Detection is ordered n8n -> GitHub -> GitLab, so on a GitHub Actions runner
    the already-set GITHUB_ACTIONS won every test that did not explicitly clear
    it: `test_headers_detect_gitlab_ci` asserted "gitlab_ci" and got
    "github_actions". Clearing only that one then exposed the next layer,
    because `_get_trace_id()` reads GITHUB_RUN_ID as well. Fixing them one at a
    time is whack-a-mole — the tests were never isolated, they just happened to
    run somewhere clean.

    Measured 2026-09-01: the suite passed on a laptop and failed on the first CI
    run this repository ever had, which is the whole argument for adding CI.
    """
    for name in _MANAGED_RUNTIME_ENV:
        monkeypatch.delenv(name, raising=False)
    # SHASHU_* wins over the old environment-variable names. An ambient SHASHU_BASE_URL from the
    # operator box (or a leftover bench) would bypass every test that only
    # sets the old environment-variable names and send traffic at the wrong host.
    for name in _SHASHU_ENV:
        monkeypatch.delenv(name, raising=False)


# --- Suite-wide network guard ----------------------------------------------
#
# These tests must never reach a real host. The retrieval bus carries document
# text, so a test that silently talked to something outside this repo would be
# exfiltrating the very thing the feature exists to control — and it would look
# green while doing it.
#
# The guard is DESTINATION-AWARE rather than a blanket socket block, for the
# same reason the gateway repo's is: on Windows the asyncio ProactorEventLoop
# builds its self-pipe with socket.socketpair(), which connects over loopback,
# so blocking sockets outright kills every asyncio.run() before a test body
# starts. Loopback is allowed; everything else raises.
#
# Both chokepoints are hooked: socket.getaddrinfo (the only one a hostname
# passes through) and socket.socket.connect (the only one a literal-IP connect
# passes through).

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "localhost.", ""})


class NetworkAccessBlocked(RuntimeError):
    """A test tried to open a connection outside loopback."""


def _is_loopback(host: object) -> bool:
    if not isinstance(host, str):
        return False
    return host.strip("[]").lower() in _LOOPBACK_HOSTS


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch):
    """Fail any connection that is not to the in-repo mock gateway."""
    import socket

    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if not _is_loopback(host):
            raise NetworkAccessBlocked(
                f"test attempted a real network connection to {host!r}:{port!r}; "
                "only the in-repo mock gateway on loopback is allowed"
            )
        return real_getaddrinfo(host, port, *args, **kwargs)

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if not _is_loopback(host):
            raise NetworkAccessBlocked(
                f"test attempted a real network connection to {host!r}; "
                "only the in-repo mock gateway on loopback is allowed"
            )
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


@pytest.fixture
def mock_gateway():
    """A running mock gateway, torn down after the test."""
    from tests.mock_gateway import start_mock_gateway

    gateway = start_mock_gateway()
    try:
        yield gateway
    finally:
        gateway.shutdown()


# --- Provider-patch isolation ----------------------------------------------
#
# `patch_openai` / `patch_anthropic` rewrite `__init__`, `_make_status_error`
# and `Messages.create` on the provider classes themselves, PROCESS-WIDE, and
# several tests apply them without restoring. Any file that patches needs the
# same restore, so it lives here rather than in one of them.
#
# Imports are guarded: the provider packages are a `dev` extra, and a conftest
# that cannot import is a suite that cannot collect. A file with a hard
# requirement on one of them states it itself (test_patched_construction.py
# does, deliberately).

_PATCH_TARGETS: list[tuple[type, str]] = []

try:  # pragma: no cover - import shape, not logic
    import openai as _openai

    _PATCH_TARGETS += [
        (_openai.OpenAI, name) for name in ("__init__", "_make_status_error")
    ]
except ImportError:
    pass

try:  # pragma: no cover - import shape, not logic
    import anthropic as _anthropic
    from anthropic.resources.messages import AsyncMessages as _AsyncMessages
    from anthropic.resources.messages import Messages as _Messages

    _PATCH_TARGETS += [
        (cls, name)
        for cls in (_anthropic.Anthropic, _anthropic.AsyncAnthropic)
        for name in ("__init__", "_make_status_error")
    ] + [(cls, "create") for cls in (_Messages, _AsyncMessages)]
except ImportError:
    pass

#: Captured at CONFTEST IMPORT — before any test body runs, and before any test
#: module is imported — so these are the providers' own methods.
#:
#: They have to be captured at import rather than in the fixture, because the
#: patches are process-wide and `tests/test_config_guards.py` applies several
#: without restoring them. A fixture that snapshotted at setup time would
#: snapshot somebody else's patch: `patch_anthropic` would then wrap the stale
#: one, whose `__init__` overwrites `base_url` with the address that test used,
#: and `test_patched_construction.py` failed in the full suite while passing
#: alone. Worse, its signature assertion would read OUR `_patched` — whose
#: first four parameters are deliberately identical — and pass without ever
#: looking at the provider's method.
PRISTINE_PROVIDER_METHODS = {
    (cls, name): cls.__dict__.get(name, getattr(cls, name))
    for cls, name in _PATCH_TARGETS
}


@pytest.fixture
def pristine_providers():
    """Provider classes as they shipped, before the test and after it.

    Restoring BOTH ways is the point: after, so this file does not become the
    next leak; before, so a leak from a test that ran earlier cannot be wrapped
    by the patch under test and silently win.
    """
    for (cls, name), value in PRISTINE_PROVIDER_METHODS.items():
        setattr(cls, name, value)
    try:
        yield
    finally:
        for (cls, name), value in PRISTINE_PROVIDER_METHODS.items():
            setattr(cls, name, value)
