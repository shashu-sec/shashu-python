"""Constructing a provider client through the patches — the test that was missing.

Every other test in this suite either drives the patch's helpers directly or
constructs an ``openai`` client. Nothing constructed an ``anthropic`` one, and
CI never installed ``anthropic`` at all, so ``_apply_anthropic_patch`` returned
its "not installed" empty list on every run. The result: from ``anthropic``
1.0.0 onward ``patch_anthropic`` was completely broken for a new customer, and
the suite stayed green.

What broke, measured 2026-09-07 by constructing a client under each release in
a clean venv:

    anthropic 0.39.0   (the declared floor)  -> constructs
    anthropic 0.125.0  (highest working)     -> constructs
    anthropic 1.0.0    (lowest broken)       -> TypeError
    anthropic 1.4.0    (latest)              -> TypeError

        TypeError: Invalid `http_client` argument; `httpx.Client` is from the
        `httpx` package, but this SDK uses `httpx2`. Use `httpx2.Client`
        instead.

``anthropic`` 1.0.0 moved onto ``httpx2``, a separate distribution with the
same API and disjoint classes, and its constructor isinstance-checks
``http_client``. ``openai`` 3.0.0 moved to ``httpx2`` too but still ACCEPTS an
``httpx.Client``, so ``patch_openai`` never had this exposure — asserted below
rather than assumed, because that is the half of the pair a version bump could
quietly change.

These tests go all the way to a request against the in-repo mock gateway, so
they prove the patched client is USABLE and not merely constructible: a client
that builds but no longer carries the Shashu headers, or no longer carries
the retrieval joiner, is the same defect wearing a different face.
"""

from __future__ import annotations

import inspect

import pytest

from tests.conftest import PRISTINE_PROVIDER_METHODS
from tests.mock_gateway import start_mock_gateway

openai = pytest.importorskip("openai")

# NOT `importorskip`. `anthropic` is an optional install for a CUSTOMER, but a
# required one for this suite: an anthropic-shaped defect that SKIPS is exactly
# the green-on-broken this file exists to end. It is in the `dev` extra, and CI
# asserts these tests ran rather than skipped.
import anthropic  # noqa: E402

#: The signature `_install_refusal_hook` rebinds against. Both provider SDKs
#: funnel every non-2xx response through this one method.
EXPECTED_HOOK_PARAMS = ["self", "err_msg", "body", "response"]

#: Provider methods as they shipped, and the fixture that restores them, both
#: live in `tests/conftest.py` — this file is no longer the only one that
#: patches, and two capture points would each snapshot the other's patch.
_PRISTINE = PRISTINE_PROVIDER_METHODS


@pytest.fixture
def gateway():
    mock = start_mock_gateway()
    try:
        yield mock
    finally:
        mock.shutdown()


def _shashu_headers(recorded) -> dict[str, str]:
    return {
        key.lower(): value
        for key, value in recorded.headers.items()
        if key.lower().startswith("x-shashu-")
    }


# --- 1. the client CONSTRUCTS, on whichever httpx the provider uses ---------


def test_patched_anthropic_client_constructs(gateway, pristine_providers):
    """The reported defect. Red before the fix on anthropic >= 1.0.0 with

    TypeError: Invalid `http_client` argument ... this SDK uses `httpx2`
    """
    from shashu.patch import patch_anthropic

    patch_anthropic(base_url=gateway.url)
    client = anthropic.Anthropic(api_key="shashu_sk_test", max_retries=0)
    assert str(client.base_url).rstrip("/") == gateway.url.rstrip("/")


def test_patched_async_anthropic_client_constructs(gateway, pristine_providers):
    """The async half, which fails for the same reason and on the same versions."""
    from shashu.patch import patch_anthropic

    patch_anthropic(base_url=gateway.url)
    client = anthropic.AsyncAnthropic(api_key="shashu_sk_test", max_retries=0)
    assert str(client.base_url).rstrip("/") == gateway.url.rstrip("/")


def test_patched_openai_client_constructs(gateway, pristine_providers):
    """openai 3.x depends on `httpx2` as well. It still takes an `httpx.Client`,
    and this is the test that notices the day it stops."""
    from shashu.patch import patch_openai

    patch_openai(base_url=gateway.url)
    client = openai.OpenAI(api_key="shashu_sk_test", max_retries=0)
    assert str(client.base_url).rstrip("/").endswith("/v1")


# --- 2. and it is USABLE: a real request, carrying the Shashu headers ----


def test_patched_anthropic_client_reaches_the_gateway(gateway, pristine_providers):
    from shashu.patch import patch_anthropic

    patch_anthropic(base_url=gateway.url)
    client = anthropic.Anthropic(api_key="shashu_sk_test", max_retries=0)
    client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=16,
        messages=[{"role": "user", "content": "hi"}],
    )

    recorded = gateway.only
    assert recorded.path == "/v1/messages"
    assert "x-shashu-trace-id" in _shashu_headers(recorded)
    # `_shashu_headers_only` strips provider auth from the headers the PATCH
    # injects, which is what is asserted here.
    #
    # It does not, and cannot, strip the ones the anthropic SDK adds itself:
    # `_base_client` builds `x-api-key` from the `api_key=` argument at request
    # time, downstream of both `default_headers` and `extra_headers`. Measured
    # 2026-09-07 on anthropic 0.125.0 AND 1.4.0, with and without the httpx2
    # fix, so it is neither new here nor caused by it — but it does contradict
    # `patch.py`'s "provider headers are NOT injected" docstring, and it is
    # filed rather than fixed in this change.
    assert not {key.lower() for key in recorded.headers} & {"x-goog-api-key", "api-key"}


def test_patched_openai_client_reaches_the_gateway(gateway, pristine_providers):
    from shashu.patch import patch_openai

    patch_openai(base_url=gateway.url)
    client = openai.OpenAI(api_key="shashu_sk_test", max_retries=0)
    client.chat.completions.create(
        model="gpt-4o", messages=[{"role": "user", "content": "hi"}]
    )

    recorded = gateway.only
    assert recorded.path == "/v1/chat/completions"
    assert "x-shashu-trace-id" in _shashu_headers(recorded)


# --- 3. the retrieval joiner survives the flavour switch --------------------


def test_the_joiner_still_attaches_on_a_patched_anthropic_client(
    gateway, pristine_providers
):
    """The joiner replaces ``request.stream`` with a byte-stream class, and the
    two httpx distributions have disjoint stream base classes. A client built
    from one and a body built from the other is this same defect one layer
    down, and it would show up as a dropped declaration rather than a crash."""
    from shashu import declare_retrieval
    from shashu.patch import patch_anthropic

    patch_anthropic(base_url=gateway.url)
    client = anthropic.Anthropic(api_key="shashu_sk_test", max_retries=0)
    declare_retrieval(["a confidential paragraph"], corpus="handbook")
    client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=16,
        messages=[{"role": "user", "content": "hi"}],
    )

    context = gateway.only.rag_context
    assert context is not None, "the retrieval declaration never reached the wire"
    assert context["corpus"] == "handbook"


def test_the_joiner_still_attaches_on_a_patched_openai_client(
    gateway, pristine_providers
):
    """The openai counterpart, and it is not redundant.

    `test_retrieval_bus.py` drives `_ShashuTransport` directly, so it stays
    green even if `patch_openai` stops installing the transport on the client
    it builds. Measured 2026-09-07: deleting that assignment killed no test in
    the suite until this one existed.
    """
    from shashu import declare_retrieval
    from shashu.patch import patch_openai

    patch_openai(base_url=gateway.url)
    client = openai.OpenAI(api_key="shashu_sk_test", max_retries=0)
    declare_retrieval(["a confidential paragraph"], corpus="handbook")
    client.chat.completions.create(
        model="gpt-4o", messages=[{"role": "user", "content": "hi"}]
    )

    context = gateway.only.rag_context
    assert context is not None, "the retrieval declaration never reached the wire"
    assert context["corpus"] == "handbook"


# --- 4. the refusal hook is INSTALLED, not silently skipped -----------------
#
# `_install_refusal_hook` degrades quietly by design: a provider release that
# renames `_make_status_error` gets one DEBUG line, and the caller falls back
# to the provider's own error types. That is the right RUNTIME behaviour and
# the wrong CI behaviour — a silent fallback is indistinguishable from a
# working hook. These two tests are what turns it into a red build on the
# versions we support.
#
# Measured 2026-09-07: present with this exact signature on anthropic 0.39.0,
# 0.125.0, 1.0.0 and 1.4.0, and on openai 1.0.0, 2.54.0, 3.0.0 and 3.8.0 — so
# no supported version needs a fallback, and none is accepted here.


@pytest.mark.parametrize(
    "provider_class",
    [openai.OpenAI, anthropic.Anthropic, anthropic.AsyncAnthropic],
    ids=["openai.OpenAI", "anthropic.Anthropic", "anthropic.AsyncAnthropic"],
)
def test_make_status_error_exists_with_the_signature_the_hook_rebinds(provider_class):
    """Read from `_PRISTINE`, captured at import, so this is the provider's own
    method and not one of ours — see the note on that constant."""
    original = _PRISTINE[(provider_class, "_make_status_error")]
    assert original is not None, (
        f"{provider_class.__module__}.{provider_class.__qualname__} has no "
        "_make_status_error; the refusal hook would silently not install and "
        "gateway blocks would reach the caller as the provider's own error type"
    )
    params = list(inspect.signature(original).parameters)[:4]
    assert params == EXPECTED_HOOK_PARAMS, (
        f"_make_status_error signature moved to {params}; the rebind in "
        "_install_refusal_hook would break at call time, not at install time"
    )


def test_the_hook_actually_installs_on_every_client_the_patches_touch(
    gateway, pristine_providers
):
    from shashu.patch import patch_anthropic, patch_openai

    patch_openai(base_url=gateway.url)
    patch_anthropic(base_url=gateway.url)

    for cls in (openai.OpenAI, anthropic.Anthropic, anthropic.AsyncAnthropic):
        bound = cls.__dict__.get("_make_status_error")
        assert getattr(bound, "__name__", None) == "_patched", (
            f"the refusal hook is not installed on {cls.__qualname__}; a gateway "
            "block would reach the caller as the provider's own error type"
        )
