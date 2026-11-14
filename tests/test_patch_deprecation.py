"""The run-time patch entry points are deprecated, and they still work.

Both halves are here on purpose. A deprecation is two claims, and each one rots
in a different direction:

* the WARNING can be lost - dropped in a refactor, or swallowed by an early
  return (``TRUSTGATE_DISABLE=1`` returns before the patch is applied, and it
  would be an easy and invisible mistake to put the warning after it), and then
  a customer upgrades through the removal release with no notice at all;
* the BEHAVIOUR can drift - a deprecated function is the one nobody re-reads,
  and "we warned about it" is not "it still does what it did". Nothing here is
  supposed to change until the removal major.

So: the warning is asserted to be raised and to say the three things it has to
say, and the entry points are asserted to still route, still instrument and
still reach a gateway.

``pytest.warns`` is used rather than ``recwarn`` because DeprecationWarning is
ignored by Python's default filter outside ``__main__``; ``pytest.warns``
installs ``always`` for the block, so these tests do not depend on the ambient
filter state left behind by whatever ran before them.
"""

from __future__ import annotations

import pytest

import shashu
from tests.mock_gateway import start_mock_gateway
from shashu.patch import DEPRECATED_IN, DEPRECATION_REASON

openai = pytest.importorskip("openai")

# NOT importorskip, for the reason tests/test_patched_construction.py gives:
# `anthropic` is optional for a customer and required for this suite, and a
# deprecation test that SKIPS is the same silent pass it exists to prevent.
import anthropic  # noqa: E402


@pytest.fixture
def gateway():
    mock = start_mock_gateway()
    try:
        yield mock
    finally:
        mock.shutdown()


#: Every public entry point in the deprecation, and how to call it. The list is
#: the point: a fifth patcher added without a warning fails nothing unless it is
#: added here too, so a new one is added here in the same change.
ENTRY_POINTS = [
    ("patch_openai", lambda url: shashu.patch_openai(base_url=url)),
    ("patch_anthropic", lambda url: shashu.patch_anthropic(base_url=url)),
    ("patch_all", lambda url: shashu.patch_all(base_url=url)),
    (
        "patch_google_generativeai",
        lambda url: shashu.patch_google_generativeai(base_url=url),
    ),
]

_ENTRY_POINT_IDS = [name for name, _ in ENTRY_POINTS]

_ADDRESS = "https://gateway.invalid"


# --- 1. the warning is raised, and says what it has to say ------------------


@pytest.mark.parametrize("name,call", ENTRY_POINTS, ids=_ENTRY_POINT_IDS)
def test_entry_point_warns_with_version_reason_and_replacement(
    name, call, pristine_providers
):
    """One DeprecationWarning naming all three, per entry point.

    The three are asserted separately rather than against the whole string, so
    a reworded sentence stays green and a DROPPED fact goes red - which is the
    only distinction worth failing on.
    """
    with pytest.warns(DeprecationWarning) as caught:
        call(_ADDRESS)

    messages = [str(w.message) for w in caught if w.category is DeprecationWarning]
    assert len(messages) == 1, (
        f"expected exactly one DeprecationWarning, got {messages}"
    )
    message = messages[0]

    assert f"shashu.{name}()" in message, message
    assert DEPRECATED_IN in message, "the warning does not name the version"
    assert DEPRECATION_REASON in message, "the warning does not give the reason"
    assert "shashu.Shashu(" in message, "the warning does not name the replacement"
    assert "removal" in message, "the warning does not say removal is scheduled"


@pytest.mark.parametrize("name,call", ENTRY_POINTS, ids=_ENTRY_POINT_IDS)
def test_the_warning_is_reported_against_the_caller(name, call, pristine_providers):
    """``stacklevel`` has to resolve to the customer's frame, not ours.

    Reported against ``trustgate/patch.py`` the warning is invisible: Python's
    default filter ignores DeprecationWarning everywhere except ``__main__``,
    and the module it matches is the one the stacklevel picks. A wrong
    stacklevel is therefore not cosmetic - it silences the whole deprecation
    for the person running a script.
    """
    with pytest.warns(DeprecationWarning) as caught:
        call(_ADDRESS)

    reported = caught[0].filename
    assert reported.endswith("test_patch_deprecation.py"), (
        f"warning reported against {reported}; it must point at the caller"
    )


def test_the_kill_switch_does_not_swallow_the_warning(monkeypatch, pristine_providers):
    """TRUSTGATE_DISABLE=1 returns before anything is patched. The call site is
    still deprecated, so the warning is raised before that check - otherwise the
    notice appears in one environment and not the next."""
    monkeypatch.setenv("TRUSTGATE_DISABLE", "1")

    with pytest.warns(DeprecationWarning):
        shashu.patch_all(base_url=_ADDRESS)

    # ...and it is still a no-op: a warning, not an exception, and nothing
    # rebound - a patched __init__ would have overwritten base_url and added the
    # context headers to this client.
    client = openai.OpenAI(api_key="tg_sk_test", base_url=_ADDRESS, max_retries=0)
    assert str(client.base_url).rstrip("/") == _ADDRESS
    assert "x-trustgate-trace-id" not in {k.lower() for k in client.default_headers}


# --- 2. and they still work, unchanged --------------------------------------


def test_patch_openai_still_routes_and_instruments(gateway, pristine_providers):
    """Deprecated is not disabled: a patched openai client still points at the
    gateway and still carries the context headers."""
    with pytest.warns(DeprecationWarning):
        shashu.patch_openai(base_url=gateway.url)

    client = openai.OpenAI(api_key="tg_sk_test", max_retries=0)
    assert str(client.base_url).rstrip("/").endswith("/v1")
    client.chat.completions.create(
        model="gpt-4o", messages=[{"role": "user", "content": "hi"}]
    )

    recorded = gateway.only
    assert recorded.path == "/v1/chat/completions"
    assert "x-trustgate-trace-id" in {k.lower() for k in recorded.headers}


def test_patch_anthropic_still_routes_and_instruments(gateway, pristine_providers):
    with pytest.warns(DeprecationWarning):
        shashu.patch_anthropic(base_url=gateway.url)

    client = anthropic.Anthropic(api_key="tg_sk_test", max_retries=0)
    assert str(client.base_url).rstrip("/") == gateway.url.rstrip("/")
    client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=16,
        messages=[{"role": "user", "content": "hi"}],
    )

    recorded = gateway.only
    assert recorded.path == "/v1/messages"
    assert "x-trustgate-trace-id" in {k.lower() for k in recorded.headers}


def test_patch_all_still_patches_both_providers(gateway, pristine_providers):
    """One call, both providers, and the retrieval joiner still on the client -
    a warning added in front of a body that no longer runs would pass every
    assertion above this one."""
    with pytest.warns(DeprecationWarning):
        shashu.patch_all(base_url=gateway.url)

    shashu.declare_retrieval(["a confidential paragraph"], corpus="handbook")
    openai.OpenAI(api_key="tg_sk_test", max_retries=0).chat.completions.create(
        model="gpt-4o", messages=[{"role": "user", "content": "hi"}]
    )
    assert gateway.only.rag_context["corpus"] == "handbook"
    gateway.clear()

    anthropic.Anthropic(api_key="tg_sk_test", max_retries=0).messages.create(
        model="claude-sonnet-4-5",
        max_tokens=16,
        messages=[{"role": "user", "content": "hi"}],
    )
    assert gateway.only.path == "/v1/messages"


def test_patch_google_generativeai_still_applies_and_logs(monkeypatch):
    """The Gemini half, asserted at the seam rather than through the package.

    ``google-genai`` is an optional extra and is NOT installed in CI, so an
    end-to-end assertion here would skip on every run - the silent pass this
    repository's conftest exists to stop. What is asserted instead holds either
    way: the entry point still forwards the caller's arguments to the patcher
    and still hands the result to the one startup log line. A warning that had
    displaced the body would fail this.
    """
    import shashu.gemini as gemini
    import shashu.patch as patch

    seen: dict[str, object] = {}

    def _spy_apply(base_url, workflow_step):
        seen["args"] = (base_url, workflow_step)
        return [("google.genai.Client", base_url)]

    def _spy_log(patched):
        seen["logged"] = patched

    monkeypatch.setattr(gemini, "_apply_google_generativeai_patch", _spy_apply)
    monkeypatch.setattr(patch, "_log_patched", _spy_log)

    with pytest.warns(DeprecationWarning):
        gemini.patch_google_generativeai(base_url=_ADDRESS, workflow_step="Step_1")

    assert seen["args"] == (_ADDRESS, "Step_1")
    assert seen["logged"] == [("google.genai.Client", _ADDRESS)]
