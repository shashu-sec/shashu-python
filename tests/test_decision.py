"""Reading the gateway's decision — both carriers, all six values, and absence.

The gateway emits ONE decision object into three placements. A client sees two
of them: the body (top-level ``trustgate`` on a 200, nested at
``error.trustgate`` on an error) and the ``x-trustgate-*`` response headers.
Before this file Python read NEITHER, so ``allow_altered`` — we edited the
customer's content and delivered it — was invisible, and a block was detectable
only through ``choices[0].finish_reason``.

Names in this file are taken from ``contracts/decision-envelope.v1.md``, this
repo's vendored copy of the gateway's ``core/app/contract/envelope.py``.

**The most important test in this file is the ABSENT one.** The grammar flips
that emit the envelope have not landed everywhere; a legacy account is served
headers with the body object withheld, and some surfaces send neither. A reader
that requires the envelope would break every request in production today, so
absence must behave exactly as it did before this feature existed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shashu import (
    AsyncShashu,
    Shashu,
    ShashuError,
    shashu_decision,
)
from shashu.decision import (
    DECISION_ALLOW,
    DECISION_ALLOW_ALTERED,
    DECISION_BLOCK,
    DECISION_FAIL,
    DECISION_NOT_CHECKED,
    DECISION_REFUSE,
    DECISIONS,
    DELIVERED_DECISIONS,
)

_CONTRACT = (
    Path(__file__).resolve().parent.parent / "contracts" / "decision-envelope.v1.md"
)

_BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

_CHAT_200 = {
    "id": "chatcmpl-mock",
    "object": "chat.completion",
    "created": 0,
    "model": "mock-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _envelope(decision: str, code: str | None = None, **extra) -> dict:
    env: dict = {
        "decision": decision,
        "retryable": False,
        "id": "b510c203bcc970b9f9965ebb86b4348b",
        "inspection": {"input": "checked", "output": "checked"},
        "versions": {"contract": "2026-09-01"},
        "message": "a sentence a client must not parse",
    }
    if code is not None:
        env["code"] = code
    env.update(extra)
    return env


def _headers(decision: str, code: str | None = None, **extra) -> dict[str, str]:
    out = {
        "x-request-id": "b510c203bcc970b9f9965ebb86b4348b",
        "x-trustgate-decision": decision,
        "x-trustgate-inspection": "input=checked;output=checked",
        "x-should-retry": "false",
    }
    if code is not None:
        out["x-trustgate-code"] = code
    out.update(extra)
    return out


def _success_body(decision: str, code: str | None = None, **extra) -> dict:
    body = json.loads(json.dumps(_CHAT_200))
    body["trustgate"] = _envelope(decision, code, **extra)
    return body


def _error_body(decision: str, code: str, message: str, etype: str) -> dict:
    return {
        "error": {
            "message": message,
            "type": etype,
            "param": None,
            "code": code,
            "trustgate": _envelope(decision, code),
        },
        "choices": [],
    }


# --- 0. THE NAMES COME FROM THE VENDORED CONTRACT --------------------------


class TestNamesAreTheContractsNames:
    def test_the_vendored_contract_is_present(self):
        assert _CONTRACT.is_file()

    def test_every_decision_value_is_named_in_the_contract(self):
        text = _CONTRACT.read_text(encoding="utf-8")
        for value in DECISIONS:
            assert f"`{value}`" in text, f"{value} is not in the vendored contract"

    def test_every_header_name_is_named_in_the_contract(self):
        from shashu.decision import (
            HEADER_CODE,
            HEADER_DECISION,
            HEADER_INSPECTION,
            HEADER_REQUEST_ID,
            HEADER_SHOULD_RETRY,
        )

        text = _CONTRACT.read_text(encoding="utf-8")
        for header in (
            HEADER_DECISION,
            HEADER_CODE,
            HEADER_INSPECTION,
            HEADER_SHOULD_RETRY,
            HEADER_REQUEST_ID,
        ):
            assert f"`{header}`" in text, f"{header} is not in the vendored contract"

    def test_the_body_key_is_the_contracts_body_key(self):
        from shashu.decision import BODY_KEY

        assert BODY_KEY == "trustgate"
        assert f"`{BODY_KEY}`" in _CONTRACT.read_text(encoding="utf-8")

    def test_the_six_values_and_the_three_delivered_ones(self):
        assert DECISIONS == (
            DECISION_ALLOW,
            DECISION_ALLOW_ALTERED,
            DECISION_NOT_CHECKED,
            DECISION_BLOCK,
            DECISION_REFUSE,
            DECISION_FAIL,
        )
        assert DELIVERED_DECISIONS == frozenset(
            {DECISION_ALLOW, DECISION_ALLOW_ALTERED, DECISION_NOT_CHECKED}
        )


# --- 1. ABSENCE IS TODAY'S BEHAVIOUR ---------------------------------------


class TestAbsence:
    def test_a_response_with_no_envelope_and_no_headers_is_unchanged(
        self, mock_gateway
    ):
        """The gateway as it behaves TODAY on most surfaces. Nothing added."""
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            result = tg.chat.completions.create(**_BODY)

        assert "trustgate" not in result, (
            "the SDK invented a decision on a response that carried none"
        )
        assert shashu_decision(result) is None
        assert result["choices"][0]["message"]["content"] == "ok"

    async def test_absence_on_the_async_client_too(self, mock_gateway):
        async with AsyncShashu(base_url=mock_gateway.url, api_key="k") as tg:
            result = await tg.chat.completions.create(**_BODY)

        assert "trustgate" not in result
        assert shashu_decision(result) is None

    def test_an_error_with_no_envelope_still_raises_what_it_raised_before(
        self, mock_gateway
    ):
        mock_gateway.respond_with = (
            403,
            {
                "error": {
                    "message": "denied",
                    "type": "invalid_request_error",
                    "code": "403",
                }
            },
        )
        from shashu import ShashuPolicyViolation

        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuPolicyViolation) as excinfo:
                tg.chat.completions.create(**_BODY)

        assert excinfo.value.decision is None
        assert shashu_decision(excinfo.value) is None

    def test_no_envelope_means_none_not_a_default(self):
        """A dict, a None, a string, an int — none of them is a decision."""
        assert shashu_decision({}) is None
        assert shashu_decision(None) is None
        assert shashu_decision("nope") is None
        assert shashu_decision(_CHAT_200) is None


# --- 2. ALL SIX VALUES, ONE TEST EACH --------------------------------------


class TestTheSixDecisionsFromTheBody:
    def test_allow(self, mock_gateway):
        mock_gateway.respond_with = (200, _success_body(DECISION_ALLOW))
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.decision == DECISION_ALLOW
        assert d.delivered is True
        assert d.is_altered is False

    def test_allow_altered(self, mock_gateway):
        """The case a customer today cannot see at all."""
        mock_gateway.respond_with = (
            200,
            _success_body(DECISION_ALLOW_ALTERED, "dlp", altered={"input_spans": 1}),
        )
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.decision == DECISION_ALLOW_ALTERED
        assert d.is_altered is True
        assert d.delivered is True
        assert d.code == "dlp"
        assert d.altered == {"input_spans": 1}

    def test_not_checked(self, mock_gateway):
        mock_gateway.respond_with = (
            200,
            _success_body(
                DECISION_NOT_CHECKED,
                "inspector_timeout",
                inspection={
                    "input": "checked",
                    "output": "skipped",
                    "reason": "adapter_unreachable",
                },
            ),
        )
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.decision == DECISION_NOT_CHECKED
        assert d.delivered is True
        assert d.unverified is True
        assert d.inspection["reason"] == "adapter_unreachable"

    def test_block(self, mock_gateway):
        from shashu import ShashuContentFilterError

        mock_gateway.respond_with = (
            400,
            _error_body(
                DECISION_BLOCK,
                "prompt_injection",
                "I cannot fulfill this request because it violates the organization's security policy.",
                "content_filter",
            ),
        )
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuContentFilterError) as excinfo:
                tg.chat.completions.create(**_BODY)
        d = shashu_decision(excinfo.value)
        assert d.decision == DECISION_BLOCK
        assert d.delivered is False
        assert d.code == "prompt_injection"

    def test_refuse(self, mock_gateway):
        from shashu import ShashuPolicyViolation

        mock_gateway.respond_with = (
            403,
            _error_body(
                DECISION_REFUSE,
                "feature_disabled",
                "This capability is switched off for your organization.",
                "permission_error",
            ),
        )
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuPolicyViolation) as excinfo:
                tg.chat.completions.create(**_BODY)
        d = shashu_decision(excinfo.value)
        assert d.decision == DECISION_REFUSE
        assert d.delivered is False
        assert d.code == "feature_disabled"

    def test_fail(self, mock_gateway):
        body = _error_body(
            DECISION_FAIL,
            "inspector_timeout",
            "I cannot fulfill this request because it violates the organization's security policy.",
            "api_error",
        )
        body["error"]["trustgate"]["retryable"] = True
        body["error"]["trustgate"]["retry_after_ms"] = 15000
        mock_gateway.respond_with = (503, body)
        with Shashu(base_url=mock_gateway.url, retry_policy=None, api_key="k") as tg:
            with pytest.raises(ShashuError) as excinfo:
                tg.chat.completions.create(**_BODY)
        d = shashu_decision(excinfo.value)
        assert d.decision == DECISION_FAIL
        assert d.delivered is False
        assert d.retryable is True
        assert d.retry_after_ms == 15000


class TestTheSixDecisionsFromTheHeadersAlone:
    """A `legacy` account is served the headers with the body object WITHHELD.

    That is the carrier the four SDKs measured at 0-of-4, and it is the only
    one that is never switched off.
    """

    @pytest.mark.parametrize(
        ("value", "code"),
        [
            (DECISION_ALLOW, None),
            (DECISION_ALLOW_ALTERED, "dlp"),
            (DECISION_NOT_CHECKED, "inspector_timeout"),
        ],
    )
    def test_delivered_decisions_on_a_200(self, mock_gateway, value, code):
        mock_gateway.respond_with = (200, _CHAT_200)
        mock_gateway.respond_with_headers = _headers(value, code)
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.decision == value
        assert d.code == code
        assert d.carriers == ("headers",)

    def test_block_from_headers_on_a_400(self, mock_gateway):
        from shashu import ShashuContentFilterError

        mock_gateway.respond_with = (
            400,
            {
                "error": {
                    "message": "blocked",
                    "type": "content_filter",
                    "code": "jailbreak",
                }
            },
        )
        mock_gateway.respond_with_headers = _headers(DECISION_BLOCK, "jailbreak")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuContentFilterError) as excinfo:
                tg.chat.completions.create(**_BODY)
        d = shashu_decision(excinfo.value)
        assert d.decision == DECISION_BLOCK
        assert d.carriers == ("headers",)

    def test_refuse_from_headers_on_a_403(self, mock_gateway):
        from shashu import ShashuPolicyViolation

        mock_gateway.respond_with = (
            403,
            {"error": {"message": "off", "type": "permission_error", "code": "403"}},
        )
        mock_gateway.respond_with_headers = _headers(
            DECISION_REFUSE, "feature_disabled"
        )
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuPolicyViolation) as excinfo:
                tg.chat.completions.create(**_BODY)
        assert shashu_decision(excinfo.value).decision == DECISION_REFUSE

    def test_fail_from_headers_on_a_503(self, mock_gateway):
        mock_gateway.respond_with = (503, {"error": {"message": "nobody decided"}})
        mock_gateway.respond_with_headers = _headers(
            DECISION_FAIL, "inspector_timeout", **{"x-should-retry": "true"}
        )
        with Shashu(base_url=mock_gateway.url, retry_policy=None, api_key="k") as tg:
            with pytest.raises(ShashuError) as excinfo:
                tg.chat.completions.create(**_BODY)
        d = shashu_decision(excinfo.value)
        assert d.decision == DECISION_FAIL
        assert d.retryable is True


class TestBothCarriers:
    def test_the_body_is_authoritative_and_both_carriers_are_recorded(
        self, mock_gateway
    ):
        mock_gateway.respond_with = (
            200,
            _success_body(DECISION_ALLOW_ALTERED, "dlp", altered={"input_spans": 2}),
        )
        mock_gateway.respond_with_headers = _headers(DECISION_ALLOW_ALTERED, "dlp")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.carriers == ("body", "headers")
        assert d.altered == {"input_spans": 2}, (
            "the header-only reading won over the body"
        )

    def test_a_disagreement_is_reported_not_silently_resolved(self, mock_gateway):
        """One object, three placements — if two disagree, something is wrong.

        The body wins because it is the richer copy, but the disagreement is
        recorded rather than smoothed away.
        """
        mock_gateway.respond_with = (200, _success_body(DECISION_ALLOW_ALTERED, "dlp"))
        mock_gateway.respond_with_headers = _headers(DECISION_ALLOW)
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.decision == DECISION_ALLOW_ALTERED
        assert d.carrier_disagreement == {
            "decision": (DECISION_ALLOW_ALTERED, DECISION_ALLOW)
        }


class TestFailClosed:
    def test_an_unrecognised_decision_value_is_a_block(self, mock_gateway):
        """The gateway's own `decision_of` rule, mirrored: unrecognised = block."""
        mock_gateway.respond_with = (
            200,
            _success_body("quarantined_pending_review", "dlp"),
        )
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.decision == DECISION_BLOCK
        assert d.raw_decision == "quarantined_pending_review"
        assert d.delivered is False

    def test_an_unrecognised_code_does_not_change_the_decision(self, mock_gateway):
        """`code` is a growing vocabulary and is NEVER the discriminator."""
        mock_gateway.respond_with = (
            200,
            _success_body(DECISION_ALLOW_ALTERED, "provider_guardrail"),
        )
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_BODY))
        assert d.decision == DECISION_ALLOW_ALTERED
        assert d.code == "provider_guardrail"

    def test_a_non_object_envelope_is_ignored_not_crashed_on(self, mock_gateway):
        body = json.loads(json.dumps(_CHAT_200))
        body["trustgate"] = "not an object"
        mock_gateway.respond_with = (200, body)
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            result = tg.chat.completions.create(**_BODY)
        assert shashu_decision(result) is None
