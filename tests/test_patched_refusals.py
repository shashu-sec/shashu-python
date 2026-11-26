"""What a CALLER catches when the gateway refuses a request through a PATCHED
provider client.

Everything else in this suite drives `raise_for_shashu_response` directly,
which is why the defect these tests pin survived four releases: the function
was right and no caller reached it. On a patched client the customer holds an
`openai.OpenAI`, and the exception they catch is whatever that SDK decides to
raise. So every test here goes through a real `openai` client and a real
loopback gateway, and asserts on the type the `except` clause would see.

The shipped behaviour these replace, measured in-process on 2026-09-07 against
openai 1.109.1 and anthropic 0.125.0:

    403                    -> openai.APIConnectionError  (__cause__ httpx.ResponseNotRead)
    400 + content_filter   -> openai.BadRequestError

The first is the one that matters. `patch.py` raised ShashuPolicyViolation
from inside the httpx transport, and both provider SDKs wrap that whole call in
`except Exception -> APIConnectionError`, so a policy block reached the caller
as a connectivity failure — and as the one error class those SDKs RETRY, so a
deterministic block was sent three times before anyone was told. It never even
got that far: the helper read `response.content` on a response the provider had
not read, and died with `httpx.ResponseNotRead` before it could raise.
"""

from __future__ import annotations

import pytest

from shashu.exceptions import (
    ShashuContentFilterError,
    ShashuError,
    ShashuPolicyViolation,
    shashu_refusal_for_response,
)
from tests.mock_gateway import start_mock_gateway

openai = pytest.importorskip("openai")


BLOCK_400 = {
    "error": {
        "message": "Blocked by Shashu: sensitive data detected.",
        "type": "content_filter",
        "code": "dlp",
    }
}
DENY_403 = {
    "error": {
        "message": "Model gpt-4o is not on this agent's allow-list.",
        "type": "invalid_request_error",
        "code": "403",
    }
}
MALFORMED_400 = {
    "error": {
        "message": "messages: field required",
        "type": "invalid_request_error",
        "code": "invalid_request",
    }
}
RATE_LIMIT_429 = {
    "error": {"message": "error", "type": "invalid_request_error", "code": "429"}
}


@pytest.fixture
def gateway():
    mock = start_mock_gateway()
    try:
        yield mock
    finally:
        mock.shutdown()


@pytest.fixture
def client(gateway):
    """A real openai client routed at the mock gateway by `patch_openai`.

    Restores both rebinds: `patch_openai` rewrites `__init__` and
    `_make_status_error` process-wide, and a leak would re-type errors in
    unrelated tests.
    """
    from shashu.patch import patch_openai

    original_init = openai.OpenAI.__init__
    original_status_error = openai.OpenAI._make_status_error
    try:
        patch_openai(base_url=gateway.url)
        yield openai.OpenAI(api_key="shashu_sk_test", max_retries=0)
    finally:
        openai.OpenAI.__init__ = original_init
        openai.OpenAI._make_status_error = original_status_error


def _call(client):
    return client.chat.completions.create(
        model="gpt-4o", messages=[{"role": "user", "content": "hi"}]
    )


# --- 1. the two refusals reach the caller as Shashu types ---------------


def test_403_is_caught_as_a_policy_violation(gateway, client):
    gateway.respond_with = (403, DENY_403)
    with pytest.raises(ShashuPolicyViolation) as caught:
        _call(client)
    assert caught.value.status_code == 403
    assert "allow-list" in str(caught.value)


def test_400_content_filter_is_caught_as_a_content_filter_error(gateway, client):
    gateway.respond_with = (400, BLOCK_400)
    with pytest.raises(ShashuContentFilterError) as caught:
        _call(client)
    assert caught.value.status_code == 400
    # The finding, not the status. `finish_reason` is None on this encoding —
    # there is no `choices` array to carry one.
    assert caught.value.code == "dlp"
    assert caught.value.finish_reason is None


def test_neither_refusal_surfaces_as_a_connection_error(gateway, client):
    """The shipped defect, stated as its own test.

    A block is a decision, not a network failure, and `APIConnectionError` is
    the class both provider SDKs retry.
    """
    for status, body in ((403, DENY_403), (400, BLOCK_400)):
        gateway.respond_with = (status, body)
        with pytest.raises(ShashuError) as caught:
            _call(client)
        assert not isinstance(caught.value, openai.APIConnectionError)


# --- 2. NOT widened: everything else stays the provider's error ------------


def test_a_genuinely_malformed_400_stays_a_provider_bad_request(gateway, client):
    """The reverse mistake. A caller who really did send a bad payload must not
    be told their content was blocked."""
    gateway.respond_with = (400, MALFORMED_400)
    with pytest.raises(openai.BadRequestError):
        _call(client)


def test_a_429_stays_a_provider_rate_limit_error(gateway, client):
    """`except openai.RateLimitError` is a clause callers already have; re-typing
    every status would have broken it silently."""
    gateway.respond_with = (429, RATE_LIMIT_429)
    with pytest.raises(openai.RateLimitError):
        _call(client)


def test_a_500_stays_a_provider_internal_server_error(gateway, client):
    gateway.respond_with = (500, {"error": "internal error"})
    with pytest.raises(openai.InternalServerError):
        _call(client)


def test_a_200_is_untouched(gateway, client):
    """The hook is on the error path only: a successful call still returns."""
    gateway.respond_with = None
    assert _call(client).choices[0].message.content == "ok"


# --- 3. the classifier itself, without a provider in the way ---------------


class _Response:
    """The two attributes `shashu_refusal_for_response` reads."""

    def __init__(self, status_code, payload, *, raises=None):
        self.status_code = status_code
        self._payload = payload
        self._raises = raises
        self.headers = {}

    def json(self):
        if self._raises is not None:
            raise self._raises
        return self._payload


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (_Response(403, DENY_403), ShashuPolicyViolation),
        (_Response(400, BLOCK_400), ShashuContentFilterError),
        (_Response(400, MALFORMED_400), None),
        (_Response(400, {}), None),
        (_Response(429, RATE_LIMIT_429), None),
        (_Response(200, {}), None),
        # Fails closed: an unreadable body is not a positive block signal.
        (_Response(400, None, raises=ValueError("not json")), None),
        (_Response(400, "a string, not an object"), None),
    ],
)
def test_only_the_two_refusals_are_reclaimed(response, expected):
    result = shashu_refusal_for_response(response)
    if expected is None:
        assert result is None
    else:
        assert isinstance(result, expected)


def test_an_object_that_is_not_a_response_at_all_returns_none():
    """Fails closed rather than crashing inside the provider's error path."""
    assert shashu_refusal_for_response(object()) is None
