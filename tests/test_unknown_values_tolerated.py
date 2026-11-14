"""Unknown values the gateway may send tomorrow are read today, never raised on.

Written BEFORE the FILE-06 accessors, against the surface that already existed,
so it records whether the SDK tolerated a made-up ``code``, a made-up reason,
a made-up field and a made-up attachment state before anything here changed.
It uses no FILE-06 name, so it runs on either side of that change.
"""

from __future__ import annotations

import pytest

from shashu import Shashu, ShashuPolicyViolation, decision_from, shashu_decision

_REQ = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

_ENVELOPE = {
    "decision": "refuse",
    "code": "made_up_code_zz",
    "retryable": False,
    "id": "rec-1",
    "inspection": {
        "input": "checked",
        "output": "checked",
        "detectors": {"made_up_detector": "zz"},
    },
    "versions": {"contract": "2099-01-01"},
    "message": "m",
    "made_up_top_level_field": {"nested": [1, 2]},
    "attachments": {
        "total": 1,
        "blocked": 1,
        "made_up_count": 3,
        "items": [
            {
                "state": "quarantined_zz",
                "reason": "made_up_reason_zz",
                "made_up_field": True,
            }
        ],
    },
    "memory": {
        "coverage": "made_up_zz",
        "items": [{"kind": "zz", "reason": "made_up_reason_zz"}],
    },
    "route_policy": {
        "route": "r",
        "category": "zz",
        "reason": "made_up_reason_zz",
        "extra": 1,
    },
}

_HEADERS = {
    "x-trustgate-decision": "refuse",
    "x-trustgate-code": "made_up_code_zz",
    "x-trustgate-attachments": "total=1;blocked=1;made_up=2",
    "x-trustgate-memory": "writes=1;made_up=2",
    "x-trustgate-made-up-header": "zz",
}


def test_decision_from_reads_made_up_values_without_raising():
    d = decision_from({"error": {"message": "m", "trustgate": _ENVELOPE}}, _HEADERS)
    assert d is not None
    assert d.decision == "refuse"
    assert d.code == "made_up_code_zz"


def test_a_made_up_decision_is_still_a_block():
    d = decision_from(
        {"trustgate": dict(_ENVELOPE, decision="made_up_decision_zz")}, None
    )
    assert d.decision == "block"
    assert d.raw_decision == "made_up_decision_zz"


def test_the_client_raises_the_type_it_always_did(mock_gateway):
    mock_gateway.respond_with = (
        403,
        {
            "error": {
                "message": "m",
                "type": "permission_error",
                "code": "made_up_code_zz",
                "trustgate": _ENVELOPE,
            }
        },
    )
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        with pytest.raises(ShashuPolicyViolation) as excinfo:
            tg.chat.completions.create(**_REQ)
    assert shashu_decision(excinfo.value).code == "made_up_code_zz"


def test_a_200_with_made_up_values_is_delivered(mock_gateway):
    body = {
        "id": "c",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "trustgate": dict(_ENVELOPE, decision="allow"),
        "made_up_body_field": {"x": 1},
    }
    mock_gateway.respond_with = (200, body)
    with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
        result = tg.chat.completions.create(**_REQ)
    assert result["choices"][0]["message"]["content"] == "ok"
    assert shashu_decision(result).code == "made_up_code_zz"
