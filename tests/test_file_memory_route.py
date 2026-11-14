"""FILE-06: reading the file, memory and route-policy blocks off a decision.

The gateway's envelope (``contracts/decision-envelope.v1.md``, contract
``2026-10-01``) gained three optional blocks -- ``attachments``, ``memory`` and
``route_policy`` -- and two headers that carry counts only. This file holds
the read side of all three:

1. **Typed, read-only access** on :class:`shashu.Decision`, body first, with
   the header counts as the fallback for a header-only (streaming) reader and
   the carrier that was used recorded.
2. **Tolerance.** An unknown ``code``, an unknown reason, an unknown field in
   any block and an unknown attachment state are read, never raised on: the
   state becomes ``AttachmentState.UNKNOWN`` and the raw string is kept.
3. **The exceptions.** A refused memory write raises
   :class:`shashu.MemoryWriteBlocked`, a subclass of the policy-violation
   type every 403 already raises; a route-data refusal carries
   ``route_policy`` on that same type.
4. **Wire e2e** against the stdlib mock gateway, six responses.
"""

from __future__ import annotations

import copy

import pytest

from shashu import (
    AttachmentState,
    MemoryWriteBlocked,
    Shashu,
    ShashuPolicyViolation,
    decision_from,
    is_shashu_block,
    shashu_decision,
)

_REQ = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
_ID = "b510c203bcc970b9f9965ebb86b4348b"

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

_ATTACHMENTS_FLAGGED = {
    "total": 2,
    "scanned": 1,
    "scanned_partial": 0,
    "not_inspected": 1,
    "blocked": 0,
    "items": [
        {
            "index": 0,
            "path": "messages[0].content[1]",
            "filename": "q3.pdf",
            "declared_type": "application/pdf",
            "sniffed_type": "application/pdf",
            "sha256": "aa11",
            "bytes": 1834021,
            "source": "inline",
            "state": "scanned",
            "reason": None,
            "findings": [],
        },
        {
            "index": 1,
            "path": "messages[0].content[2]",
            "filename": "notes.one",
            "declared_type": "application/onenote",
            "sniffed_type": "application/onenote",
            "sha256": "bb22",
            "bytes": 92110,
            "source": "inline",
            "state": "not_inspected",
            "reason": "unsupported_type",
            "findings": [],
        },
    ],
}

_ATTACHMENTS_BLOCKED = {
    "total": 1,
    "scanned": 0,
    "scanned_partial": 0,
    "not_inspected": 0,
    "blocked": 1,
    "items": [
        {
            "index": 0,
            "path": "messages[0].content[1]",
            "filename": "a.pdf",
            "declared_type": "application/pdf",
            "sniffed_type": "application/x-msdownload",
            "sha256": "cc33",
            "bytes": 12,
            "source": "inline",
            "state": "blocked",
            "reason": "type_mismatch",
            "findings": [
                {
                    "detector": "file",
                    "category": "fair_lending.disparate_treatment",
                    "code": "file_policy",
                    "severity": "high",
                    "locator": "page[1]",
                    "snippet_redacted": "[redacted]",
                }
            ],
        }
    ],
}

_MEMORY_BLOCKED = {
    "coverage": "gateway",
    "writes": 1,
    "writes_blocked": 1,
    "recalls": 0,
    "recalls_flagged": 0,
    "items": [
        {
            "kind": "write",
            "tool": "memory.write",
            "store": "agent",
            "scope": "session",
            "source": "user",
            "enforcement": "block",
            "memory_ref": "m1",
            "seen_before": False,
            "state": "blocked",
            "reason": "memory_sink_injection",
        }
    ],
}

_ROUTE_POLICY = {
    "route": "general-chat",
    "category": "phi",
    "reason": "route_not_authorized_for_phi",
    "requested_route": "general-chat",
}


def _envelope(decision: str, code: str | None = None, **blocks) -> dict:
    env = {
        "decision": decision,
        "retryable": False,
        "id": _ID,
        "inspection": {"input": "checked", "output": "checked"},
        "versions": {"contract": "2026-10-01"},
        "message": "a sentence a client must not parse",
    }
    if code is not None:
        env["code"] = code
    env.update(copy.deepcopy(blocks))
    return env


def _headers(decision: str, code: str | None = None, **extra: str) -> dict[str, str]:
    out = {
        "x-request-id": _ID,
        "x-trustgate-decision": decision,
        "x-trustgate-inspection": "input=checked;output=checked",
        "x-should-retry": "false",
    }
    if code is not None:
        out["x-trustgate-code"] = code
    out.update(extra)
    return out


def _ok(decision: str, code: str | None = None, **blocks) -> dict:
    body = copy.deepcopy(_CHAT_200)
    body["trustgate"] = _envelope(decision, code, **blocks)
    return body


def _refused(code: str, message: str, **blocks) -> dict:
    return {
        "error": {
            "message": message,
            "type": "permission_error",
            "param": None,
            "code": code,
            "trustgate": _envelope("refuse", code, **blocks),
        },
        "choices": [],
    }


#: The six wire responses, as (status, body, headers). One shape per case the
#: ticket names; the e2e tests and the unit tests read the same bytes.
SCENARIOS: dict[str, tuple[int, dict, dict[str, str]]] = {
    "no_file": (200, _ok("allow"), _headers("allow")),
    "file_flagged": (
        200,
        _ok("not_checked", "attachment_uninspected", attachments=_ATTACHMENTS_FLAGGED),
        _headers(
            "not_checked",
            "attachment_uninspected",
            **{
                "x-trustgate-attachments": "total=2;scanned=1;not_inspected=1;blocked=0"
            },
        ),
    ),
    "file_blocked": (
        403,
        _refused(
            "file_policy",
            "The file a.pdf declared one type and its contents matched another, so it was not forwarded.",
            attachments=_ATTACHMENTS_BLOCKED,
        ),
        _headers(
            "refuse",
            "file_policy",
            **{
                "x-trustgate-attachments": "total=1;scanned=0;not_inspected=0;blocked=1"
            },
        ),
    ),
    "memory_blocked": (
        403,
        _refused(
            "tool_policy",
            "A write through memory.write tried to store an injection into memory, so the write was not stored.",
            memory=_MEMORY_BLOCKED,
        ),
        _headers(
            "refuse",
            "tool_policy",
            **{"x-trustgate-memory": "writes=1;blocked=1;recalls=0;flagged=0"},
        ),
    ),
    "route_blocked": (
        403,
        _refused(
            "route_data_policy",
            "This request contains patient health information and route general-chat is not "
            "approved for it. Use a BAA-covered route.",
            route_policy=_ROUTE_POLICY,
        ),
        _headers("refuse", "route_data_policy"),
    ),
    # A streaming / header-only reader: the body carries no envelope, the
    # headers carry the decision and the counts.
    "header_only": (
        200,
        copy.deepcopy(_CHAT_200),
        _headers(
            "not_checked",
            "attachment_uninspected",
            **{
                "x-trustgate-attachments": "total=3;scanned=1;not_inspected=1;blocked=0",
                "x-trustgate-memory": "writes=2;blocked=0;recalls=4;flagged=1",
            },
        ),
    ),
}


def _read(name: str):
    _, body, headers = SCENARIOS[name]
    return decision_from(body, headers)


# --- 1. ATTACHMENTS ----------------------------------------------------------


class TestAttachments:
    def test_no_file_response_has_no_attachments_and_zero_counts(self):
        d = _read("no_file")
        assert d.attachments is None
        assert d.files_unverified == 0
        assert d.files_blocked == 0

    def test_flagged_file_is_read_off_the_body(self):
        d = _read("file_flagged")
        att = d.attachments
        assert att.carrier == "body"
        assert (
            att.total,
            att.scanned,
            att.scanned_partial,
            att.not_inspected,
            att.blocked,
        ) == (
            2,
            1,
            0,
            1,
            0,
        )
        assert d.files_unverified == 1
        assert d.files_blocked == 0
        first, second = att.items
        assert first.filename == "q3.pdf"
        assert first.state is AttachmentState.SCANNED
        assert first.reason is None
        assert first.bytes == 1834021
        assert first.sha256 == "aa11"
        assert first.source == "inline"
        assert second.state is AttachmentState.NOT_INSPECTED
        assert second.raw_state == "not_inspected"
        assert second.reason == "unsupported_type"
        assert second.declared_type == "application/onenote"
        assert second.sniffed_type == "application/onenote"

    def test_scanned_partial_counts_as_unverified(self):
        block = copy.deepcopy(_ATTACHMENTS_FLAGGED)
        block["scanned_partial"] = 2
        d = decision_from(
            {"trustgate": _envelope("not_checked", attachments=block)}, None
        )
        assert d.files_unverified == 3

    def test_blocked_file_and_its_findings(self):
        d = _read("file_blocked")
        assert d.files_blocked == 1
        (item,) = d.attachments.items
        assert item.state is AttachmentState.BLOCKED
        assert item.reason == "type_mismatch"
        (finding,) = item.findings
        assert finding.detector == "file"
        assert finding.category == "fair_lending.disparate_treatment"
        assert finding.code == "file_policy"
        assert finding.severity == "high"
        assert finding.locator == "page[1]"

    def test_header_only_falls_back_to_the_counts_and_says_so(self):
        d = _read("header_only")
        att = d.attachments
        assert att.carrier == "header"
        assert att.items == ()
        assert (att.total, att.scanned, att.not_inspected, att.blocked) == (3, 1, 1, 0)
        # The header does not carry scanned_partial; the four states partition
        # `total`, so the remainder is what it must be.
        assert att.scanned_partial == 1
        assert d.files_unverified == 2
        assert d.files_blocked == 0

    def test_the_body_wins_over_the_header(self):
        _, body, headers = SCENARIOS["file_flagged"]
        headers = dict(
            headers,
            **{
                "x-trustgate-attachments": "total=9;scanned=9;not_inspected=0;blocked=0"
            },
        )
        d = decision_from(body, headers)
        assert d.attachments.carrier == "body"
        assert d.attachments.total == 2

    def test_items_are_read_only(self):
        d = _read("file_flagged")
        with pytest.raises(AttributeError):
            d.attachments.items[0].state = AttachmentState.BLOCKED  # type: ignore[misc]
        with pytest.raises(AttributeError):
            d.attachments.total = 0  # type: ignore[misc]


# --- 2. MEMORY ---------------------------------------------------------------


class TestMemory:
    def test_no_memory_on_a_plain_response(self):
        d = _read("no_file")
        assert d.memory is None
        assert d.memory_blocked == 0
        assert d.memory_recalls_flagged == 0
        assert d.memory_coverage is None

    def test_blocked_write_is_read_off_the_body(self):
        d = _read("memory_blocked")
        mem = d.memory
        assert mem.carrier == "body"
        assert (mem.writes, mem.writes_blocked, mem.recalls, mem.recalls_flagged) == (
            1,
            1,
            0,
            0,
        )
        assert d.memory_blocked == 1
        assert d.memory_coverage == "gateway"
        (item,) = mem.items
        assert item.kind == "write"
        assert item.tool == "memory.write"
        assert item.store == "agent"
        assert item.scope == "session"
        assert item.source == "user"
        assert item.memory_ref == "m1"
        assert item.seen_before is False
        assert item.state == "blocked"
        assert item.reason == "memory_sink_injection"

    def test_header_only_memory_counts(self):
        d = _read("header_only")
        mem = d.memory
        assert mem.carrier == "header"
        assert mem.items == ()
        assert (mem.writes, mem.writes_blocked, mem.recalls, mem.recalls_flagged) == (
            2,
            0,
            4,
            1,
        )
        assert d.memory_blocked == 0
        assert d.memory_recalls_flagged == 1
        # Coverage is a body-only field; a header reader cannot know it.
        assert d.memory_coverage is None


# --- 3. ROUTE POLICY -----------------------------------------------------------


class TestRoutePolicy:
    def test_absent_on_a_plain_response(self):
        assert _read("no_file").route_policy is None

    def test_read_off_the_body(self):
        rp = _read("route_blocked").route_policy
        assert rp.route == "general-chat"
        assert rp.category == "phi"
        assert rp.reason == "route_not_authorized_for_phi"
        assert rp.requested_route == "general-chat"
        assert rp.degraded_route is None


# --- 4. TOLERANCE ----------------------------------------------------------------


def _made_up_envelope() -> dict:
    """A made-up code, reason, field and state in every block."""
    att = copy.deepcopy(_ATTACHMENTS_FLAGGED)
    att["made_up_block_field"] = {"x": 1}
    att["items"][0]["state"] = "quarantined_zz"
    att["items"][0]["reason"] = "made_up_reason_zz"
    att["items"][0]["made_up_item_field"] = [1, 2]
    att["items"][0]["findings"] = [
        {"detector": "zz", "category": "zz.new", "made_up": True}
    ]
    mem = copy.deepcopy(_MEMORY_BLOCKED)
    mem["coverage"] = "made_up_coverage_zz"
    mem["items"][0]["reason"] = "made_up_memory_reason_zz"
    mem["items"][0]["kind"] = "made_up_kind_zz"
    mem["items"][0]["made_up_item_field"] = "x"
    route = dict(_ROUTE_POLICY, reason="made_up_route_reason_zz", made_up_field=7)
    env = _envelope(
        "refuse",
        "made_up_code_zz",
        attachments=att,
        memory=mem,
        route_policy=route,
    )
    env["made_up_top_level_field"] = {"nested": ["x"]}
    return env


class TestTolerance:
    def test_unknown_code_reason_field_and_state_are_read_not_raised(self):
        d = decision_from(
            {
                "error": {
                    "message": "m",
                    "type": "permission_error",
                    "code": "made_up_code_zz",
                    "trustgate": _made_up_envelope(),
                }
            },
            _headers(
                "refuse",
                "made_up_code_zz",
                **{
                    "x-trustgate-attachments": "total=2;scanned=1;not_inspected=1;blocked=0;made_up=4",
                    "x-trustgate-memory": "writes=1;blocked=1;made_up=9",
                },
            ),
        )
        assert d.decision == "refuse"
        assert d.code == "made_up_code_zz"
        item = d.attachments.items[0]
        assert item.state is AttachmentState.UNKNOWN
        assert item.raw_state == "quarantined_zz"
        assert item.reason == "made_up_reason_zz"
        assert item.findings[0].category == "zz.new"
        assert d.memory.items[0].reason == "made_up_memory_reason_zz"
        assert d.memory.items[0].kind == "made_up_kind_zz"
        assert d.memory_coverage == "made_up_coverage_zz"
        assert d.route_policy.reason == "made_up_route_reason_zz"

    def test_wrongly_typed_blocks_are_ignored_not_raised(self):
        env = _envelope(
            "allow", attachments="not-a-dict", memory=[1, 2], route_policy=5
        )
        d = decision_from({"trustgate": env}, None)
        assert d.attachments is None
        assert d.memory is None
        assert d.route_policy is None
        env = _envelope(
            "allow", attachments={"total": "two", "items": ["x", None, {"state": 3}]}
        )
        d = decision_from({"trustgate": env}, None)
        assert d.attachments.total == 0
        (item,) = d.attachments.items
        assert item.state is AttachmentState.UNKNOWN
        assert item.raw_state is None

    def test_garbage_count_headers_are_ignored(self):
        d = decision_from(
            None,
            _headers(
                "allow",
                **{
                    "x-trustgate-attachments": "total=;scanned=x;;=3",
                    "x-trustgate-memory": "nonsense",
                },
            ),
        )
        assert d.decision == "allow"
        assert d.attachments is None
        assert d.memory is None

    def test_unknown_code_over_the_wire_still_raises_the_type_it_always_did(
        self, mock_gateway
    ):
        body = {
            "error": {
                "message": "m",
                "type": "permission_error",
                "code": "made_up_code_zz",
                "trustgate": _made_up_envelope(),
            }
        }
        mock_gateway.respond_with = (403, body)
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuPolicyViolation) as excinfo:
                tg.chat.completions.create(**_REQ)
        d = shashu_decision(excinfo.value)
        assert d.code == "made_up_code_zz"
        assert d.attachments.items[0].state is AttachmentState.UNKNOWN


# --- 5. EXCEPTIONS AND is_shashu_block --------------------------------------------


class TestExceptions:
    def test_memory_write_blocked_is_a_policy_violation(self):
        assert issubclass(MemoryWriteBlocked, ShashuPolicyViolation)

    def test_is_trustgate_block_is_unchanged_for_the_new_refusals(self):
        # All three new refusals are `refuse`, not `block`: the helper means
        # `decision == "block"` and nothing else (sdk-surface.v1.md).
        for name in ("file_blocked", "memory_blocked", "route_blocked"):
            _, body, headers = SCENARIOS[name]
            assert decision_from(body, headers).is_block is False


# --- 6. WIRE E2E: the six responses, through the real client ------------------------


def _serve(mock_gateway, name: str) -> None:
    status, body, headers = SCENARIOS[name]
    mock_gateway.responder = lambda _req: (status, body, headers)


class TestWireE2E:
    def test_no_file(self, mock_gateway):
        _serve(mock_gateway, "no_file")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_REQ))
        assert d.decision == "allow"
        assert d.attachments is None and d.memory is None and d.route_policy is None
        assert (d.files_unverified, d.files_blocked, d.memory_blocked) == (0, 0, 0)

    def test_file_flagged(self, mock_gateway):
        _serve(mock_gateway, "file_flagged")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_REQ))
        assert d.decision == "not_checked"
        assert d.attachments.carrier == "body"
        assert d.files_unverified == 1
        assert [i.state for i in d.attachments.items] == [
            AttachmentState.SCANNED,
            AttachmentState.NOT_INSPECTED,
        ]

    def test_file_blocked(self, mock_gateway):
        _serve(mock_gateway, "file_blocked")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuPolicyViolation) as excinfo:
                tg.chat.completions.create(**_REQ)
        err = excinfo.value
        assert not isinstance(err, MemoryWriteBlocked)
        assert err.decision.files_blocked == 1
        assert err.decision.attachments.items[0].reason == "type_mismatch"
        assert is_shashu_block(err) is False

    def test_memory_blocked(self, mock_gateway):
        _serve(mock_gateway, "memory_blocked")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(MemoryWriteBlocked) as excinfo:
                tg.chat.completions.create(**_REQ)
        err = excinfo.value
        assert isinstance(err, ShashuPolicyViolation)
        assert err.status_code == 403
        assert err.decision.memory_blocked == 1
        assert err.memory.items[0].reason == "memory_sink_injection"
        assert is_shashu_block(err) is False

    def test_route_data_policy(self, mock_gateway):
        _serve(mock_gateway, "route_blocked")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            with pytest.raises(ShashuPolicyViolation) as excinfo:
                tg.chat.completions.create(**_REQ)
        err = excinfo.value
        assert not isinstance(err, MemoryWriteBlocked)
        assert err.route_policy.route == "general-chat"
        assert err.route_policy.category == "phi"
        assert is_shashu_block(err) is False

    def test_header_only(self, mock_gateway):
        _serve(mock_gateway, "header_only")
        with Shashu(base_url=mock_gateway.url, api_key="k") as tg:
            d = shashu_decision(tg.chat.completions.create(**_REQ))
        assert d.carriers == ("headers",)
        assert d.attachments.carrier == "header"
        assert d.memory.carrier == "header"
        assert d.files_unverified == 2
        assert d.memory_recalls_flagged == 1
