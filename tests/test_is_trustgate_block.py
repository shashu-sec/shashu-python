"""`is_shashu_block(err)` — one helper, called inside the customer's catch.

Run-time patching used to give a customer a portable way to recognise our
block: they caught the provider's exception type and we had re-typed it.
Patching is deprecated (0.13.0) and going away, and the replacement is not a
bigger patcher — it is this: a predicate they call on an error they already
hold.

It patches nothing, wraps nothing and replaces nothing.
"""

from __future__ import annotations

import pytest

from shashu import (
    AsyncShashu,
    Shashu,
    ShashuContentFilterError,
    ShashuError,
    is_shashu_block,
)

_BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


def _envelope(decision: str, code: str | None) -> dict:
    env: dict = {
        "decision": decision,
        "retryable": False,
        "id": "e6e20e1aeb51b21ba679bd4f6d354b2d",
        "inspection": {"input": "checked", "output": "checked"},
        "versions": {"contract": "2026-09-01"},
        "message": "a sentence a client must not parse",
    }
    if code is not None:
        env["code"] = code
    return env


def _error_body(decision: str, code: str, etype: str) -> dict:
    return {
        "error": {
            "message": "I cannot fulfill this request because it violates the "
            "organization's security policy.",
            "type": etype,
            "param": None,
            "code": code,
            "trustgate": _envelope(decision, code),
        },
        "choices": [],
    }


def _raised(gateway, status: int, payload: dict, headers: dict | None = None):
    gateway.respond_with = (status, payload)
    gateway.respond_with_headers = headers
    with Shashu(base_url=gateway.url, retry_policy=None, api_key="k") as tg:
        with pytest.raises(ShashuError) as excinfo:
            tg.chat.completions.create(**_BODY)
    return excinfo.value


# --- TRUE: it is our block -------------------------------------------------


def test_a_block_envelope_is_a_block(mock_gateway):
    err = _raised(
        mock_gateway, 400, _error_body("block", "prompt_injection", "content_filter")
    )
    assert is_shashu_block(err) is True


def test_a_block_from_the_headers_alone_is_a_block(mock_gateway):
    err = _raised(
        mock_gateway,
        400,
        {
            "error": {
                "message": "blocked",
                "type": "content_filter",
                "code": "jailbreak",
            }
        },
        headers={"x-trustgate-decision": "block", "x-trustgate-code": "jailbreak"},
    )
    assert is_shashu_block(err) is True


def test_the_legacy_200_encoding_is_a_block(mock_gateway):
    """No envelope at all — the shape a customer gets from a gateway today."""
    mock_gateway.respond_with = (
        200,
        {
            "id": "chatcmpl-mock",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None},
                    "finish_reason": "content_filter",
                }
            ],
        },
    )
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        with pytest.raises(ShashuContentFilterError) as excinfo:
            tg.chat.completions.create(**_BODY)
    assert is_shashu_block(excinfo.value) is True


def test_the_explicit_400_encoding_without_an_envelope_is_a_block(mock_gateway):
    err = _raised(
        mock_gateway,
        400,
        {"error": {"message": "blocked", "type": "content_filter", "code": "dlp"}},
    )
    assert is_shashu_block(err) is True


async def test_it_works_on_an_error_from_the_async_client(mock_gateway):
    mock_gateway.respond_with = (400, _error_body("block", "dlp", "content_filter"))
    async with AsyncShashu(
        base_url=mock_gateway.url, retry_policy=None, api_key="k"
    ) as tg:
        with pytest.raises(ShashuError) as excinfo:
            await tg.chat.completions.create(**_BODY)
    assert is_shashu_block(excinfo.value) is True


# --- FAIL CLOSED -----------------------------------------------------------


def test_a_block_with_a_code_this_sdk_does_not_recognise_is_still_a_block(mock_gateway):
    """The whole reason this helper does not hold a copy of the code list.

    `provider_guardrail` is not one of the nineteen values in the vendored
    contract. Four SDKs each holding their own hardcoded list would all have
    had to ship an edit for it. Block-ness is carried by `decision`, so this
    helper reads `decision` and never `code`.
    """
    err = _raised(
        mock_gateway, 400, _error_body("block", "provider_guardrail", "content_filter")
    )
    assert is_shashu_block(err) is True


def test_an_unrecognised_decision_carrying_a_block_signal_is_a_block(mock_gateway):
    """An envelope we cannot positively recognise fails CLOSED — the gateway's
    own `decision_of` rule, and §10's rule for the client libraries."""
    err = _raised(
        mock_gateway,
        400,
        _error_body(
            "quarantined_pending_review", "provider_guardrail", "content_filter"
        ),
    )
    assert is_shashu_block(err) is True


# --- FALSE: it is not our block --------------------------------------------


def test_a_plain_provider_error_is_not_a_block(mock_gateway):
    """A genuine provider 400. Answering True here would send a customer to
    look for a policy that never fired."""
    err = _raised(
        mock_gateway,
        400,
        {
            "error": {
                "message": "Invalid 'temperature': expected a number",
                "type": "ProviderInvalidRequestError",
                "code": "invalid_request",
            }
        },
    )
    assert is_shashu_block(err) is False


def test_a_refusal_is_not_a_block(mock_gateway):
    """`refuse` is a policy decision, not a content one. §2 keeps them apart
    and so does this predicate — a customer routing 'blocked content' to a
    review queue must not receive 'this feature is switched off'."""
    err = _raised(
        mock_gateway, 403, _error_body("refuse", "feature_disabled", "permission_error")
    )
    assert is_shashu_block(err) is False


def test_a_delivered_altered_response_is_not_a_block(mock_gateway):
    from shashu import shashu_decision

    mock_gateway.respond_with = (
        200,
        {
            "id": "chatcmpl-mock",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "trustgate": _envelope("allow_altered", "dlp"),
        },
    )
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        result = tg.chat.completions.create(**_BODY)
    assert shashu_decision(result).decision == "allow_altered"


def test_a_rate_limit_is_not_a_block(mock_gateway):
    err = _raised(
        mock_gateway,
        429,
        {"error": {"message": "error", "type": "invalid_request_error", "code": "429"}},
    )
    assert is_shashu_block(err) is False


def test_an_auth_failure_is_not_a_block(mock_gateway):
    err = _raised(
        mock_gateway,
        401,
        {
            "error": {
                "message": "Invalid TrustGate API Key",
                "type": "invalid_request_error",
                "code": "401",
            }
        },
    )
    assert is_shashu_block(err) is False


@pytest.mark.parametrize(
    "value",
    [None, "a string", 42, ValueError("something else entirely"), Exception()],
)
def test_a_non_trustgate_object_is_not_a_block(value):
    """It inspects an error and answers yes or no. It never raises."""
    assert is_shashu_block(value) is False


def test_it_never_raises_on_a_hostile_error_object():
    class _Hostile(Exception):
        @property
        def response_body(self):
            raise RuntimeError("boom")

        @property
        def response(self):
            raise RuntimeError("boom")

    assert is_shashu_block(_Hostile()) is False


# --- IT REPLACES NOTHING ---------------------------------------------------


def test_it_patches_nothing(mock_gateway):
    """Calling it does not alter the error, the client, or any provider class."""
    err = _raised(mock_gateway, 400, _error_body("block", "dlp", "content_filter"))
    before = (type(err), err.status_code, err.type, err.code, str(err))
    is_shashu_block(err)
    is_shashu_block(err)
    assert (type(err), err.status_code, err.type, err.code, str(err)) == before
