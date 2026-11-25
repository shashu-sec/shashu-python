"""IDENTITY S1 step 0 — prove today's SDK cannot take a cloud pass.

These tests describe the behaviour this branch must grow. They fail on
origin/main: there is no ``token_provider`` option, and
``shashu_http_client`` bakes ``Authorization`` into the client's default
headers at construction.
"""

from __future__ import annotations

import inspect

from shashu import AsyncShashu, Shashu, shashu_http_client


def test_trustgate_accepts_token_provider_option():
    """Sync and async clients take token_provider (fails until S1)."""
    assert "token_provider" in inspect.signature(Shashu.__init__).parameters
    assert "token_provider" in inspect.signature(AsyncShashu.__init__).parameters
    assert "token_provider" in inspect.signature(shashu_http_client).parameters


def test_http_client_does_not_bake_authorization_at_construction():
    """A client built with a token provider must not freeze the pass into default headers."""
    calls = {"n": 0}

    def provider() -> str:
        calls["n"] += 1
        return f"pass-{calls['n']}"

    with shashu_http_client(token_provider=provider) as client:
        baked = client.headers.get("authorization")
        assert baked in (
            None,
            b"",
        ), f"authorization was baked at construction: {baked!r}"
