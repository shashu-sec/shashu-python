"""Tests for the typed exception hierarchy + content_filter detection (Phase 2).

All HTTP mocked with respx. Dispatch is exercised through the real clients so
the wiring (sync + async) is covered, not just the helper in isolation.

Bodies come from ``tests/captured.py`` -- verbatim recordings from a live
gateway. Mocked HTTP returns whatever it is handed, so a hand-written body here
proves nothing; three of the tests in this file used to assert shapes the
gateway has never sent and passed anyway. See that module's header.
"""

import json

import httpx
import pytest
import respx

from tests.captured import (
    ACCESS_403_MESSAGES_WIRE,
    ACCESS_403_MODEL_NOT_ALLOWED,
    AUTH_401_INVALID_KEY,
    AUTH_401_NO_HEADER,
    CRASH_500,
    LOOP_BREAKER_429,
    POLICY_403_EGRESS_DENIED,
    PROVIDER_404,
    RATE_LIMIT_429,
    SCHEMA_INVALID_400,
    SECURITY_BLOCK_200,
    SECURITY_BLOCK_400_DLP,
    SECURITY_BLOCK_400_JAILBREAK,
)
from shashu import (
    AsyncShashu,
    Shashu,
    ShashuAuthenticationError,
    ShashuBadRequestError,
    ShashuBudgetExceededError,
    ShashuContentFilterError,
    ShashuContextWindowExceeded,
    ShashuError,
    ShashuPermissionError,
    ShashuPolicyViolation,
    ShashuProviderError,
    ShashuRateLimitError,
)

BASE = "https://gateway.example"
CHAT_URL = f"{BASE}/v1/chat/completions"
AUDIT_URL = f"{BASE}/v1/audit/events"
MESSAGES = [{"role": "user", "content": "hi"}]


def _err(
    status,
    *,
    type=None,
    code=None,
    message="boom",
    param=None,
    extra=None,
    headers=None,
):
    body = {
        "error": {"message": message, "type": type, "param": param, "code": code},
        "choices": [],
    }
    if extra:
        body["error"].update(extra)
    return httpx.Response(status, json=body, headers=headers or {})


def _captured(status, body, headers=None):
    """A response the gateway actually served (see tests/captured.py)."""
    return httpx.Response(status, json=body, headers=headers or {})


def _call(response):
    """Drive the sync client against a single mocked chat response; return the raised exc."""
    respx.post(CHAT_URL).mock(return_value=response)
    tg = Shashu(base_url=BASE, api_key="k", retry_policy=None)
    try:
        tg.chat.completions.create(model="m", messages=MESSAGES)
    finally:
        tg.close()


@respx.mock
def test_401_invalid_agent_key_is_the_gateways_own_auth_failure():
    with pytest.raises(ShashuAuthenticationError) as ei:
        _call(_captured(401, AUTH_401_INVALID_KEY))
    assert isinstance(ei.value, ShashuError)
    assert ei.value.status_code == 401
    assert str(ei.value) == "Invalid TrustGate API Key"
    # The gateway's OWN 401 carries invalid_request_error. It does NOT carry
    # "authentication_error" -- that value belongs to a provider pass-through,
    # and this module used to document the opposite.
    assert ei.value.type == "invalid_request_error"
    assert ei.value.is_provider_passthrough is False


@respx.mock
def test_401_missing_header_is_also_the_gateways_own():
    with pytest.raises(ShashuAuthenticationError) as ei:
        _call(_captured(401, AUTH_401_NO_HEADER, {"WWW-Authenticate": "Bearer"}))
    assert str(ei.value) == "Not authenticated"
    assert ei.value.is_provider_passthrough is False


@respx.mock
def test_400_bad_request():
    with pytest.raises(ShashuBadRequestError) as ei:
        _call(_err(400, type="invalid_request_error", code="400", message="bad field"))
    assert not isinstance(ei.value, ShashuContextWindowExceeded)
    assert ei.value.status_code == 400


@respx.mock
def test_400_context_window():
    with pytest.raises(ShashuContextWindowExceeded) as ei:
        _call(_err(400, type="context_window_exceeded", code="400", message="too long"))
    assert isinstance(ei.value, ShashuBadRequestError)  # subclass relationship


@respx.mock
def test_429_token_bucket_reads_the_nested_detail():
    """scope and retry_after_seconds live at error.details.error, not on error.

    Reading them off `error` (what this SDK did before 0.9.2) left `scope` None
    on every rate-limit rejection, and surfaced the outer message -- which the
    gateway sets to the literal string "error".
    """
    with pytest.raises(ShashuRateLimitError) as ei:
        _call(_captured(429, RATE_LIMIT_429, {"Retry-After": "1"}))
    assert ei.value.scope == "agent"
    assert ei.value.retry_after_seconds == 1
    assert ei.value.status_code == 429
    assert str(ei.value) == "Rate limit exceeded (agent). Retry after 1 second(s)."
    assert str(ei.value) != "error"


@respx.mock
def test_429_loop_breaker_has_no_scope_and_no_retry_time():
    """The other 429. No details, no Retry-After -- and that absence is the signal."""
    with pytest.raises(ShashuRateLimitError) as ei:
        _call(_captured(429, LOOP_BREAKER_429))
    assert ei.value.scope is None
    assert ei.value.retry_after_seconds is None
    assert str(ei.value) == "Infinite Loop Detected"


@respx.mock
def test_403_access_denial_is_a_policy_violation():
    with pytest.raises(ShashuPolicyViolation) as ei:
        _call(_captured(403, ACCESS_403_MODEL_NOT_ALLOWED))
    assert isinstance(ei.value, ShashuPermissionError)
    assert ei.value.status_code == 403
    assert "not in the allowed routes" in str(ei.value)


@respx.mock
def test_403_is_never_split_by_words_in_the_message():
    """A message mentioning a budget is still just a 403.

    Until 0.9.2 a `/budget/i` match raised ShashuBudgetExceededError. The
    gateway sends no discriminator -- every 403 is
    `{type: "invalid_request_error", code: "403"}` -- so the split was guessing
    from prose. It is gone; nothing raises the budget subclass today.
    """
    body = {
        "error": {
            **ACCESS_403_MODEL_NOT_ALLOWED["error"],
            "message": "Access Denied: this agent has no budget headroom for that route.",
        },
        "choices": [],
    }
    with pytest.raises(ShashuPolicyViolation) as ei:
        _call(_captured(403, body))
    assert not isinstance(ei.value, ShashuBudgetExceededError)


@respx.mock
def test_403_on_the_messages_wire_still_dispatches():
    """Anthropic-shaped envelope: no error.code, so dispatch falls back to the status."""
    with pytest.raises(ShashuPolicyViolation) as ei:
        _call(_captured(403, ACCESS_403_MESSAGES_WIRE))
    assert ei.value.status_code == 403
    assert "not in the allowed routes" in str(ei.value)


@respx.mock
def test_404_provider_passthrough_is_not_a_permission_error():
    with pytest.raises(ShashuError) as ei:
        _call(_captured(404, PROVIDER_404))
    assert not isinstance(ei.value, ShashuPermissionError)
    assert ei.value.status_code == 404
    assert ei.value.type == "ProviderModelNotFoundError"


@respx.mock
def test_403_caught_by_legacy_except():
    """Existing customer code: except ShashuPolicyViolation must still catch 403 policy blocks."""
    caught = False
    respx.post(CHAT_URL).mock(
        return_value=_err(
            403, type="invalid_request_error", code="403", message="blocked"
        )
    )
    tg = Shashu(base_url=BASE, api_key="k", retry_policy=None)
    try:
        tg.chat.completions.create(model="m", messages=MESSAGES)
    except ShashuPolicyViolation:
        caught = True
    finally:
        tg.close()
    assert caught


def test_legacy_policy_violation_constructor():
    """The pre-existing (message, status_code=403) constructor is preserved."""
    exc = ShashuPolicyViolation("denied", status_code=403)
    assert exc.status_code == 403
    assert str(exc) == "denied"
    assert isinstance(exc, ShashuError)


@respx.mock
def test_502_provider_error():
    with pytest.raises(ShashuProviderError) as ei:
        _call(_err(502, type="provider_error", code="502", message="upstream down"))
    assert ei.value.status_code == 502


@respx.mock
def test_200_content_filter_raises():
    body = {
        "id": "chatcmpl-x",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": ""},
                "finish_reason": "content_filter",
            }
        ],
    }
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))
    tg = Shashu(base_url=BASE, api_key="k", retry_policy=None)
    with pytest.raises(ShashuContentFilterError) as ei:
        tg.chat.completions.create(model="m", messages=MESSAGES)
    tg.close()
    assert ei.value.finish_reason == "content_filter"
    assert ei.value.response_body == body


@respx.mock
def test_200_normal_does_not_raise():
    body = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ]
    }
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))
    tg = Shashu(base_url=BASE, api_key="k", retry_policy=None)
    out = tg.chat.completions.create(model="m", messages=MESSAGES)
    tg.close()
    assert out == body


@respx.mock
async def test_async_dispatch_parity():
    """Async client raises the same typed exception as sync for the same response."""
    respx.post(CHAT_URL).mock(
        return_value=_err(
            401, type="authentication_error", code="401", message="bad key"
        )
    )
    atg = AsyncShashu(base_url=BASE, api_key="k", retry_policy=None)
    with pytest.raises(ShashuAuthenticationError):
        await atg.chat.completions.create(model="m", messages=MESSAGES)
    await atg.aclose()


@respx.mock
async def test_audit_payload_byte_identical_sync_vs_async():
    """The shared build_audit_event_payload makes sync and async emit identical bodies."""
    route = respx.post(AUDIT_URL).mock(
        return_value=httpx.Response(200, json={"transaction_id": "t"})
    )
    kwargs = dict(
        source="ms_copilot",
        conversation={"messages": [{"role": "user", "content": "q"}], "response": "a"},
        external_event_id="e1",
        occurred_at="2026-05-28T00:00:00Z",
        user_context={"user_id": "alice"},
        session_id="s1",
    )

    tg = Shashu(base_url=BASE, api_key="k", retry_policy=None)
    tg.audit.events(**kwargs)
    sync_body = route.calls.last.request.content
    tg.close()

    atg = AsyncShashu(base_url=BASE, api_key="k", retry_policy=None)
    await atg.audit.events(**kwargs)
    async_body = route.calls.last.request.content
    await atg.aclose()

    assert json.loads(sync_body) == json.loads(async_body)


# ---------------------------------------------------------------------------
# Contract 2026-09-01 dispatch — the five properties, pinned
# ---------------------------------------------------------------------------
# `error.code` stopped being "the HTTP status as a string" on every path when
# the gateway shipped its §3 reason vocabulary, and the dispatcher's fail-closed
# behaviour was left resting on the fact that `int("jailbreak")` happens to
# raise. These five make each property structural instead: (a) the block that
# was answered as a client error, (b) an unrecognised code on a 403, (c) an
# unrecognised code on a 400, (d) no code at all, (e) a code that merely looks
# numeric.


@respx.mock
def test_400_content_filter_is_a_content_filter_not_a_bad_request():
    """THE defect. Under the `explicit` encoding a security block is a 400.

    It was raised as ShashuBadRequestError, which tells the caller their
    request was malformed — so the well-behaved integration goes and "fixes" a
    payload that was never the problem, and the block never reaches whatever
    handles blocks.
    """
    with pytest.raises(ShashuContentFilterError) as ei:
        _call(_captured(400, SECURITY_BLOCK_400_JAILBREAK))
    exc = ei.value
    assert not isinstance(exc, ShashuBadRequestError), (
        "a content block must not be catchable as a malformed request"
    )
    assert exc.status_code == 400
    assert exc.type == "content_filter"
    # The finding survives to the caller — this is the field that says WHICH
    # detector refused, and it is the reason `error.code` is no longer a status.
    assert exc.code == "jailbreak"
    # No choices array on this encoding, so nothing carries a finish reason.
    assert exc.finish_reason is None


@respx.mock
def test_400_content_filter_carries_each_finding_code():
    """Every §3 content code lands on the same type, not just `jailbreak`."""
    with pytest.raises(ShashuContentFilterError) as ei:
        _call(_captured(400, SECURITY_BLOCK_400_DLP))
    assert ei.value.code == "dlp"


@respx.mock
def test_the_two_block_encodings_raise_the_same_type():
    """200 + finish_reason and 400 + error.type are ONE event, two shapes.

    Which one a caller sees is chosen by a request header or an account
    default — neither of which the calling code necessarily controls. If the
    two raised different types, an operator moving the account default would
    break a customer's `except` clause with no change on the customer's side.
    """
    with pytest.raises(ShashuContentFilterError) as compat:
        _call(_captured(200, SECURITY_BLOCK_200))
    with pytest.raises(ShashuContentFilterError) as explicit:
        _call(_captured(400, SECURITY_BLOCK_400_JAILBREAK))
    assert type(compat.value) is type(explicit.value)
    # ...and the caller can still tell them apart when it needs to.
    assert compat.value.finish_reason == "content_filter"
    assert (
        compat.value.status_code == 200
    )  # the status the 200 encoding arrived with (0.17.0)
    assert explicit.value.finish_reason is None
    assert explicit.value.status_code == 400


@respx.mock
def test_403_with_an_unrecognised_code_is_still_a_policy_violation():
    """Fail closed. A §3 reason on a 403 must not fall out of the 403 branch.

    This is the property that used to hold only because `int("egress_denied")`
    raises. It is asserted here so it survives any future change to how the
    code field is read.
    """
    with pytest.raises(ShashuPolicyViolation) as ei:
        _call(_captured(403, POLICY_403_EGRESS_DENIED))
    assert isinstance(ei.value, ShashuPermissionError)
    assert ei.value.status_code == 403
    assert ei.value.code == "egress_denied"


@respx.mock
def test_400_with_an_unrecognised_code_is_a_bad_request():
    """A schema-invalid body sends `code: "invalid_request"` — neither a §3
    reason nor a status. It must stay a bad request and must NOT be swallowed
    into the content-filter branch just because it is a 400 with a code the
    dispatcher does not know.
    """
    with pytest.raises(ShashuBadRequestError) as ei:
        _call(_captured(400, SCHEMA_INVALID_400))
    assert not isinstance(ei.value, ShashuContentFilterError)
    assert not isinstance(ei.value, ShashuContextWindowExceeded)
    assert ei.value.status_code == 400
    assert ei.value.code == "invalid_request"


@respx.mock
def test_absent_code_dispatches_on_the_transport_status():
    """The 500 crash handler sends `error` as a bare STRING, so there is no
    error.code and no error.message. Dispatch falls back to the status."""
    with pytest.raises(ShashuError) as ei:
        _call(_captured(500, CRASH_500))
    exc = ei.value
    assert exc.status_code == 500
    assert exc.code is None
    # 500 is not in the 502/503/504 provider family and must not be typed as one.
    assert not isinstance(exc, ShashuProviderError)


@respx.mock
def test_anthropic_envelope_has_no_code_and_dispatches_on_the_status():
    """`/v1/messages` under the enforced Messages wire drops `code` entirely —
    the body is `{"type": "error", "error": {"type", "message"}}`. The 403 must
    still be a policy violation."""
    with pytest.raises(ShashuPolicyViolation) as ei:
        _call(_captured(403, ACCESS_403_MESSAGES_WIRE))
    assert ei.value.code is None
    assert ei.value.status_code == 403


@respx.mock
@pytest.mark.parametrize(
    "numeric_looking",
    [
        "4_0_3",  # PEP 515 separators: int() reads this as 403
        "403_policy",  # a prefix int() rejects but a lenient parser takes
        " 403 ",  # int() strips whitespace
        "+403",  # int() accepts a sign
        "0403",  # leading zero
    ],
)
def test_a_numeric_looking_code_is_not_dispatched_as_a_status(numeric_looking):
    """A reason code that merely LOOKS numeric must not become an HTTP status.

    No §3 code is numeric today, so this is a guard rather than a bug report —
    but the guard is the whole point: the dispatcher used to accept anything
    `int()` would take, and `int("4_0_3") == 403` would have turned a content
    block on a 400 into a policy violation nobody raised.
    """
    body = dict(SECURITY_BLOCK_400_JAILBREAK)
    body["error"] = {**body["error"], "code": numeric_looking}
    with pytest.raises(ShashuContentFilterError) as ei:
        _call(_captured(400, body))
    assert ei.value.status_code == 400
    assert ei.value.code == numeric_looking


@respx.mock
def test_legacy_http_shaped_code_is_still_honoured():
    """The preference for `error.code` is KEPT, and this is why.

    An account that has set no TrustGate-Version header is served `legacy`,
    where every refusal still carries the status as a string. Reading it
    changes no outcome today — it always equals the transport status — but it
    is the shape the field holds on the default path, so the dispatcher is
    written to accept it rather than to pretend it is gone.
    """
    from shashu.exceptions import _dispatch_code

    assert _dispatch_code("403", 403) == 403
    assert _dispatch_code("429", 429) == 429
    assert _dispatch_code("jailbreak", 400) == 400
    assert _dispatch_code(None, 500) == 500
    assert _dispatch_code("invalid_request", 400) == 400
