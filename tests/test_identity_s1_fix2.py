"""IDENTITY S1-FIX2: pass refusals are recognised by the gateway's fixed code.

The gateway (identity/i13-fix) refuses a pass with HTTP 401, a fixed
``error.code`` and its approved sentence. The SDK retries ONCE, after fetching a
new pass, only for ``pass_expired``; every other code raises with ``.code`` and
the gateway's message unchanged. The old "Pass refused: ..." sentence list is
gone -- the gateway never sent those sentences, so the retry never fired.
"""

from __future__ import annotations

import pytest

from tests.helpers_identity import mint_pass
from tests.test_identity_s1 import _CHAT, _create, _Stub
from shashu import Shashu, shashu_http_client
from shashu.exceptions import ShashuAuthenticationError

#: The gateway's approved sentences (core/app/contract/messages.py on identity/i13-fix).
SENTENCE = {
    "pass_provider_not_set_up": "No identity provider is set up for agents.",
    "pass_not_licensed": "Pass sign-in needs the Enterprise plan.",
    "pass_expired": "This pass has expired. Fetch a new one.",
    "pass_wrong_audience": "This pass is meant for a different audience.",
    "pass_wrong_issuer": "This pass comes from an unknown issuer.",
    "pass_unknown_agent": "No agent matches this pass.",
}


@pytest.fixture
def stub():
    s = _Stub()
    try:
        yield s
    finally:
        s.close()


def _gateway_refusal(code: str) -> dict:
    return {
        "error": {
            "message": SENTENCE[code],
            "type": "invalid_request_error",
            "param": None,
            "code": code,
        }
    }


def _two_pass_provider():
    tokens = [
        mint_pass("aws_role", lifetime_s=300)["token"],
        mint_pass("entra_v2_app", lifetime_s=300)["token"],
    ]
    n = {"i": 0}

    def provider() -> str:
        token = tokens[min(n["i"], 1)]
        n["i"] += 1
        return token

    return provider, n


def test_pass_expired_code_refreshes_and_retries_once(stub):
    provider, n = _two_pass_provider()
    stub.plan = [(401, _gateway_refusal("pass_expired"), {}), (200, _CHAT, {})]
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    out = _create(tg)
    assert out["choices"][0]["message"]["content"] == "ok"
    assert n["i"] == 2, "a new pass must be fetched once"
    assert len(stub.auths) == 2 and stub.auths[0] != stub.auths[1]


@pytest.mark.parametrize("code", [c for c in SENTENCE if c != "pass_expired"])
def test_other_pass_codes_raise_with_code_and_exact_message_no_retry(stub, code):
    provider, n = _two_pass_provider()
    stub.plan = [(401, _gateway_refusal(code), {}), (200, _CHAT, {})]
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    with pytest.raises(ShashuAuthenticationError) as exc:
        _create(tg)
    assert exc.value.code == code
    assert str(exc.value) == SENTENCE[code]
    assert n["i"] == 1 and len(stub.auths) == 1


def test_expired_twice_retries_only_once(stub):
    provider, n = _two_pass_provider()
    stub.plan = [
        (401, _gateway_refusal("pass_expired"), {}),
        (401, _gateway_refusal("pass_expired"), {}),
    ]
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    with pytest.raises(ShashuAuthenticationError) as exc:
        _create(tg)
    assert exc.value.code == "pass_expired"
    assert str(exc.value) == SENTENCE["pass_expired"]
    assert n["i"] == 2 and len(stub.auths) == 2


def test_older_gateway_without_code_is_not_retried(stub):
    provider, n = _two_pass_provider()
    stub.plan = [
        (
            401,
            {
                "error": {
                    "message": "This pass has expired. Fetch a new one.",
                    "type": "invalid_request_error",
                }
            },
            {},
        )
    ]
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    with pytest.raises(ShashuAuthenticationError) as exc:
        _create(tg)
    assert str(exc.value) == "This pass has expired. Fetch a new one."
    assert n["i"] == 1 and len(stub.auths) == 1


def test_legacy_status_code_body_is_not_retried(stub):
    provider, n = _two_pass_provider()
    stub.plan = [
        (
            401,
            {
                "error": {
                    "message": SENTENCE["pass_expired"],
                    "type": "invalid_request_error",
                    "code": "401",
                }
            },
            {},
        )
    ]
    tg = Shashu(base_url=stub.url, token_provider=provider, retry_policy=None)
    with pytest.raises(ShashuAuthenticationError):
        _create(tg)
    assert n["i"] == 1


def test_key_mode_never_retries_even_on_pass_expired(stub):
    stub.plan = [(401, _gateway_refusal("pass_expired"), {}), (200, _CHAT, {})]
    tg = Shashu(base_url=stub.url, api_key="shashu_sk_test", retry_policy=None)
    with pytest.raises(ShashuAuthenticationError) as exc:
        _create(tg)
    assert exc.value.code == "pass_expired"
    assert len(stub.auths) == 1


def test_streaming_retries_on_pass_expired_before_any_byte(stub):
    provider, n = _two_pass_provider()
    sse = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
    stub.plan = [(401, _gateway_refusal("pass_expired"), {}), (200, {}, {"sse": sse})]
    with shashu_http_client(token_provider=provider) as client:
        with client.stream(
            "POST", f"{stub.url}/v1/chat/completions", json={"model": "m"}
        ) as resp:
            assert resp.status_code == 200
            assert b"delta" in b"".join(resp.iter_bytes())
    assert n["i"] == 2


def test_no_retry_once_bytes_have_arrived():
    from shashu._credential import should_retry_pass_refused

    assert (
        should_retry_pass_refused(
            uses_provider=True,
            status_code=401,
            code="pass_expired",
            bytes_delivered=True,
        )
        is False
    )
    assert (
        should_retry_pass_refused(
            uses_provider=True,
            status_code=401,
            code="pass_expired",
            bytes_delivered=False,
        )
        is True
    )


def test_the_six_codes_are_named_constants():
    import shashu

    assert shashu.PASS_CODES == tuple(SENTENCE)
    assert shashu.PASS_EXPIRED == "pass_expired"
    assert {
        getattr(shashu, n)
        for n in (
            "PASS_PROVIDER_NOT_SET_UP",
            "PASS_NOT_LICENSED",
            "PASS_EXPIRED",
            "PASS_WRONG_AUDIENCE",
            "PASS_WRONG_ISSUER",
            "PASS_UNKNOWN_AGENT",
        )
    } == set(SENTENCE)


def test_old_sentence_list_is_gone():
    import shashu._credential as cred

    assert not hasattr(cred, "PASS_REFUSED_MESSAGES")
