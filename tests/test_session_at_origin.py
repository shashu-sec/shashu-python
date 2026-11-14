"""A constructed client puts a session id on the wire at ORIGIN.

Measured live before this file existed: ``Shashu()`` sent no
``x-trustgate-session-id`` unless it was serving a captured A2A flow. The
gateway then derives ``derived-`` + sha256(agent id + first system-or-user
message)[:24] (``core/app/proxy/session_correlation.py``), and a Shashu()
agent's first message is typically a STATIC system prompt — so every run of
that agent hashed to the same id and every run merged into ONE Sessions row.

The factory (``shashu_http_client``) already minted a session, and its tests
(``tests/test_http_client_factory.py``) are what everyone read as proof of
"one client, one session". They never pointed at ``Shashu``. These do, and
at ``AsyncShashu``, and they read what the MOCK GATEWAY received off the
socket rather than an SDK internal.

Mutation notes — each assertion here was reddened by a named mutation:

* ``_resolve_session_id`` returns ``None`` instead of ``origin_session_id`` —
  every origin/one-session test, sync and async, goes red.
* ``mint_session_id`` returns a constant — both two-clients tests.
* ``create(session_id=)`` stores the override on the client (sync, then async)
  — the matching does-not-leak test.
* ``origin_session_id`` checked ahead of the captured session — both A2A tests
  and the captured-beats-constructor test.
* the client passes its own session as ``session_id`` rather than
  ``origin_session_id`` (sync, then async) — the A2A tests.
* ``create(session_id=)`` copied into the body — the not-in-the-body test.
* ``_resolve_session_id`` mints when given nothing — the bare-builder test.
"""

from __future__ import annotations

import pytest

from shashu import AsyncShashu, Shashu
from shashu.tracer import tracer

_MESSAGES = [
    {"role": "system", "content": "You are the static pre-auth agent."},
    {"role": "user", "content": "hi"},
]
_SESSION = "x-trustgate-session-id"


def _sessions(gateway) -> list[str | None]:
    return [r.headers.get(_SESSION) for r in gateway.requests]


# --- sync ---------------------------------------------------------------------


def test_an_origin_create_sends_the_header(mock_gateway):
    """The defect itself: nothing captured, nothing passed, and still a session."""
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES)

    assert mock_gateway.only.headers.get(_SESSION), (
        "an origin create() sent no session id"
    )


def test_one_client_many_creates_is_one_session(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        for _ in range(3):
            tg.chat.completions.create(model="m", messages=_MESSAGES)

    sessions = _sessions(mock_gateway)
    assert len(sessions) == 3
    assert len(set(sessions)) == 1
    assert sessions[0]


def test_two_clients_are_two_sessions(mock_gateway):
    """Same agent, same static system prompt — the collision the gateway's
    derived id produced. Two runs must be two sessions."""
    with (
        Shashu(base_url=mock_gateway.url, api_key="k") as a,
        Shashu(base_url=mock_gateway.url, api_key="k") as b,
    ):
        a.chat.completions.create(model="m", messages=_MESSAGES)
        b.chat.completions.create(model="m", messages=_MESSAGES)

    first, second = _sessions(mock_gateway)
    assert first and second
    assert first != second


def test_an_explicit_session_id_is_used_verbatim(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k", session_id="sess-abc") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES)
        tg.chat.completions.create(model="m", messages=_MESSAGES)

    assert _sessions(mock_gateway) == ["sess-abc", "sess-abc"]


def test_a_per_call_override_does_not_leak_to_the_next_call(mock_gateway):
    """A long-lived client shared by a web service: each user's request names
    its own session, and the next request is back on the client's."""
    with Shashu(base_url=mock_gateway.url, api_key="k", session_id="client-sess") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES, session_id="user-1")
        tg.chat.completions.create(model="m", messages=_MESSAGES)

    assert _sessions(mock_gateway) == ["user-1", "client-sess"]


def test_a_per_call_override_is_not_sent_in_the_body(mock_gateway):
    """It is a Shashu header, not a provider argument."""
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES, session_id="user-1")

    assert "session_id" not in mock_gateway.only.body


def test_a2a_capture_still_propagates_the_inbound_session(mock_gateway):
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        with tracer.incoming(
            {
                "x-trustgate-trace-id": "T-in",
                _SESSION: "S-in",
                "x-trustgate-hop-depth": "1",
            }
        ):
            tg.chat.completions.create(model="m", messages=_MESSAGES)
        tg.chat.completions.create(model="m", messages=_MESSAGES)

    inbound, after = mock_gateway.requests
    assert inbound.headers[_SESSION] == "S-in"
    assert inbound.headers["x-trustgate-trace-id"] == "T-in"
    # Out of the served flow, the client is back on its own minted session.
    assert after.headers[_SESSION] and after.headers[_SESSION] != "S-in"


def test_trace_behaviour_is_unchanged(mock_gateway):
    """Out of scope for this fix, and pinned so it stays out of scope: at
    origin, outside a span, the constructed client mints a trace PER REQUEST."""
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        tg.chat.completions.create(model="m", messages=_MESSAGES)
        tg.chat.completions.create(model="m", messages=_MESSAGES)

    traces = {r.headers["x-trustgate-trace-id"] for r in mock_gateway.requests}
    assert len(traces) == 2


# --- async --------------------------------------------------------------------


async def test_async_an_origin_create_sends_the_header(mock_gateway):
    async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
        await tg.chat.completions.create(model="m", messages=_MESSAGES)

    assert mock_gateway.only.headers.get(_SESSION), (
        "an origin async create() sent no session id"
    )


async def test_async_one_client_many_creates_is_one_session(mock_gateway):
    async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
        for _ in range(3):
            await tg.chat.completions.create(model="m", messages=_MESSAGES)

    sessions = _sessions(mock_gateway)
    assert len(sessions) == 3
    assert len(set(sessions)) == 1
    assert sessions[0]


async def test_async_two_clients_are_two_sessions(mock_gateway):
    async with (
        AsyncShashu(base_url=mock_gateway.url, api_key="k") as a,
        AsyncShashu(base_url=mock_gateway.url, api_key="k") as b,
    ):
        await a.chat.completions.create(model="m", messages=_MESSAGES)
        await b.chat.completions.create(model="m", messages=_MESSAGES)

    first, second = _sessions(mock_gateway)
    assert first and second
    assert first != second


async def test_async_an_explicit_session_id_is_used_verbatim(mock_gateway):
    async with AsyncShashu(
        base_url=mock_gateway.url, api_key="k", session_id="sess-abc"
    ) as tg:
        await tg.chat.completions.create(model="m", messages=_MESSAGES)

    assert _sessions(mock_gateway) == ["sess-abc"]


async def test_async_a_per_call_override_does_not_leak_to_the_next_call(mock_gateway):
    async with AsyncShashu(
        base_url=mock_gateway.url, api_key="k", session_id="client-sess"
    ) as tg:
        await tg.chat.completions.create(
            model="m", messages=_MESSAGES, session_id="user-1"
        )
        await tg.chat.completions.create(model="m", messages=_MESSAGES)

    assert _sessions(mock_gateway) == ["user-1", "client-sess"]


async def test_async_a2a_capture_still_propagates_the_inbound_session(mock_gateway):
    async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
        with tracer.incoming({"x-trustgate-trace-id": "T-in", _SESSION: "S-in"}):
            await tg.chat.completions.create(model="m", messages=_MESSAGES)
        await tg.chat.completions.create(model="m", messages=_MESSAGES)

    inbound, after = mock_gateway.requests
    assert inbound.headers[_SESSION] == "S-in"
    assert after.headers[_SESSION] and after.headers[_SESSION] != "S-in"


@pytest.mark.parametrize("value", [None, "caller-chosen"])
def test_the_bare_header_builder_is_unchanged_at_origin(value):
    """``build_shashu_headers()`` called with no session inputs still emits
    no session at origin — the public helper does not start minting per call,
    which would split one tool loop into one session per request."""
    from shashu import build_shashu_headers

    headers = build_shashu_headers(session_id=value)
    assert headers.get(_SESSION) == value


def test_a_captured_session_wins_over_the_constructor_session(mock_gateway):
    """A long-lived client built with its own session_id= must not overwrite
    the session of a flow it is serving: that would break A2A lineage."""
    with Shashu(base_url=mock_gateway.url, api_key="k", session_id="client-sess") as tg:
        with tracer.incoming({"x-trustgate-trace-id": "T-in", _SESSION: "S-in"}):
            tg.chat.completions.create(model="m", messages=_MESSAGES)
            tg.chat.completions.create(
                model="m", messages=_MESSAGES, session_id="per-call"
            )

    assert _sessions(mock_gateway) == ["S-in", "per-call"]
