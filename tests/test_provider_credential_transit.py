"""Where the caller's PROVIDER credential ends up, pinned against the wire.

`patch.py` used to say provider headers "are NOT injected — the gateway injects
them server-side". Half of that is true and half of it is not, and the false
half is the half a customer cares about:

  * the gateway DOES inject the provider credential server-side. It resolves the
    upstream key from its own configuration (provider `api_key_env_var`, the
    provider record, the DB `secret:{provider}` entry, or a well-known env var)
    and builds the upstream request's headers from scratch. The caller's key is
    not what authenticates to Anthropic or OpenAI;
  * but the SDK does not, and cannot, keep the caller's key off the wire. Both
    provider SDKs build their auth header at REQUEST time from the `api_key=`
    the caller passed to the constructor — downstream of `default_headers` and
    of `extra_headers`, which is everything `_shashu_headers_only` can reach.
    So the caller's provider key travels to the gateway on every request.

Measured through a real HTTP hop (the mock gateway), not by inspecting a
built-request object: `RecordedRequest.headers` is a dict and would collapse
the two `Authorization` lines a patched `openai` client sends, which is exactly
the case that matters. These assertions read `raw_headers`.

Reproduced on anthropic 0.125.0 and 1.4.0, with and without the 0.12.1 httpx2
fix — the behaviour is pre-existing and unrelated to it.
"""

from __future__ import annotations

import pytest

from tests.mock_gateway import start_mock_gateway

openai = pytest.importorskip("openai")

# NOT `importorskip` — same reasoning as tests/test_patched_construction.py: an
# anthropic-shaped claim that SKIPS is green-on-unproven.
import anthropic  # noqa: E402

TRUSTGATE_KEY = "tg_sk_TRUSTGATE"
ANTHROPIC_KEY = "sk-ant-CUSTOMERSECRET"
OPENAI_KEY = "sk-proj-CUSTOMERSECRET"


@pytest.fixture()
def gateway(monkeypatch, pristine_providers):
    """A mock gateway, with the provider classes restored around the test.

    `pristine_providers` (tests/conftest.py) is not optional here: these patches
    are process-wide, so without it this file would wrap whatever the previous
    test left behind and assert against someone else's `base_url`.
    """
    gw = start_mock_gateway()
    monkeypatch.setenv("TRUSTGATE_BASE_URL", gw.url)
    monkeypatch.setenv("TRUSTGATE_API_KEY", TRUSTGATE_KEY)
    try:
        yield gw
    finally:
        gw.shutdown()


def _values(recorded, name: str) -> list[str]:
    """Every value sent under `name`, in wire order. Duplicates preserved."""
    return [v for k, v in recorded.raw_headers if k == name]


def test_anthropic_sends_the_callers_provider_key_alongside_the_trustgate_one(gateway):
    """`authorization` is Shashu's. On anthropic 1.x `x-api-key` (the caller's) travels too.

    The two do not collide, so the gateway authenticates the AGENT off
    `authorization` exactly as intended, and simply never reads `x-api-key`.
    """
    from shashu.patch import patch_anthropic

    patch_anthropic()
    anthropic.Anthropic(api_key=ANTHROPIC_KEY).messages.create(
        model="m", max_tokens=1, messages=[{"role": "user", "content": "hi"}]
    )

    # The agent is authenticated off Shashu's key on every anthropic major.
    assert _values(gateway.only, "authorization") == [f"Bearer {TRUSTGATE_KEY}"]
    if int(anthropic.__version__.split(".")[0]) < 2:
        assert _values(gateway.only, "x-api-key") == [ANTHROPIC_KEY]
    else:
        # anthropic 2.x builds `Authorization: Bearer <api_key>` instead of
        # `x-api-key`. The merged `authorization` keeps Shashu's value
        # (measured with anthropic 2.1.0, 2026-10-22), so the caller's
        # Anthropic key does not travel at all, on either header.
        assert _values(gateway.only, "x-api-key") == []
        assert all(ANTHROPIC_KEY not in v for _, v in gateway.only.raw_headers)


def test_openai_sends_two_authorization_headers_callers_key_first(gateway):
    """The caller's key does not merely travel — it DISPLACES Shashu's.

    `openai`'s `_base_client` builds `Authorization` (capital A) from `api_key=`
    and merges `default_headers` (our lowercase `authorization`) into a plain
    dict, so both keys survive and BOTH lines go out. An ASGI server lowercases
    both, and `Headers.get("authorization")` then returns the FIRST — the
    caller's OpenAI key — so that is what the gateway hashes and looks up.

    This is pinned rather than asserted-as-correct: it is a defect, reported
    2026-09-07 and fixed separately, because closing it changes behaviour for
    anyone currently passing their Shashu key as `api_key=` (for whom both
    lines are the same value and everything works). Changing the wire here must
    be a deliberate act that turns this test red, not a silent drift.

    openai 3.19.1 closed it upstream: `default_headers` now replaces a header
    of the same name case-insensitively, so our `authorization` REPLACES the
    one built from `api_key=` and exactly one line goes out, carrying Shashu's
    key. The caller's OpenAI key no longer reaches the gateway at all. Measured
    against 3.19.0 (two lines) and 3.19.1 / 3.19.2 (one). Both are pinned: CI
    installs the latest `openai`, and customers still run older releases.
    """
    from shashu.patch import patch_openai

    patch_openai()
    openai.OpenAI(api_key=OPENAI_KEY).chat.completions.create(
        model="m", messages=[{"role": "user", "content": "hi"}]
    )

    if _openai_version() >= (3, 19, 1):
        assert _values(gateway.only, "authorization") == [f"Bearer {TRUSTGATE_KEY}"]
    else:
        assert _values(gateway.only, "authorization") == [
            f"Bearer {OPENAI_KEY}",
            f"Bearer {TRUSTGATE_KEY}",
        ]


def _openai_version() -> tuple[int, ...]:
    """`openai.__version__` as an int tuple. Its releases are plain X.Y.Z."""
    return tuple(int(p) for p in openai.__version__.split(".")[:3])


def test_no_provider_credential_is_written_to_a_log_line(gateway, caplog):
    """The one line each patch emits names symbols and an address. Never a key.

    `_log_patched` is the SDK's only INFO output, and it is the last place a
    credential could leak on the client side.
    """
    import logging

    from shashu.patch import patch_all

    with caplog.at_level(logging.DEBUG, logger="shashu.patch"):
        patch_all()
        anthropic.Anthropic(api_key=ANTHROPIC_KEY).messages.create(
            model="m", max_tokens=1, messages=[{"role": "user", "content": "hi"}]
        )

    emitted = "\n".join(r.getMessage() for r in caplog.records)
    assert ANTHROPIC_KEY not in emitted
    assert TRUSTGATE_KEY not in emitted
    assert gateway.url in emitted  # the address IS logged — proves we looked
