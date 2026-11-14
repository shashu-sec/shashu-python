"""
Audit-event ingestion for vendor-controlled SaaS chokepoints.

Mirrors the gateway's `POST /v1/audit/events` endpoint. Use this when you
have a connector (Microsoft Purview, Salesforce Event Bus, custom webhook)
that consumes vendor LLM events and needs to push them through Shashu's
scanner pipeline for audit-only logging — verdicts feed the audit log and
alerting but never block the originating request (the user already saw the
vendor's response).

Example:

    from shashu import Shashu

    tg = Shashu(base_url="https://gw.example.com", api_key="tg_sk_...")
    result = tg.audit.events(
        source="ms_copilot",
        external_event_id="evt_abc123",
        occurred_at="2026-05-02T14:00:00Z",
        conversation={
            "messages": [{"role": "user", "content": "summarize Q3 board minutes"}],
            "response": "Q3 minutes summary: ...",
        },
        user_context={"user_id": "alice@example.com"},
    )
    if result["is_threat"]:
        my_alert_pipeline(result)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:  # pragma: no cover
    # `_Audit.__init__`'s `client: "Shashu"` had no import behind it at
    # all. It never raised at runtime -- `from __future__ import annotations`
    # keeps the annotation a string -- but nothing could resolve it, which is
    # what ruff's F821 was reporting.
    #
    # The import is guarded because a plain module-level one is a real cycle:
    # client.py line 16 imports _Audit from here, so `import shashu` fails
    # with ImportError (partially initialized module).
    #
    # This resolves the name for ruff and for type checkers. It does NOT make
    # typing.get_type_hints(_Audit.__init__) work -- the name is still absent
    # from module globals at runtime, and callers need localns. Nothing in
    # this repository introspects these hints; if something ever does, the
    # cycle has to be broken for real rather than annotated around.
    from shashu.client import Shashu


def build_audit_event_payload(
    *,
    source: str,
    conversation: dict,
    external_event_id: Optional[str] = None,
    occurred_at: Optional[str] = None,
    user_context: Optional[dict] = None,
    trace_id: Optional[str] = None,
    parent_span_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> dict:
    """Build the POST body for /v1/audit/events.

    Pure function — single source of truth for both the sync ``_Audit`` and the
    async ``_AsyncAudit`` resources, so the two cannot drift. Only non-None
    optional fields are included.
    """
    payload: dict[str, Any] = {
        "source": source,
        "conversation": conversation,
    }
    if external_event_id is not None:
        payload["external_event_id"] = external_event_id
    if occurred_at is not None:
        payload["occurred_at"] = occurred_at
    if user_context is not None:
        payload["user_context"] = user_context
    if trace_id is not None:
        payload["trace_id"] = trace_id
    if parent_span_id is not None:
        payload["parent_span_id"] = parent_span_id
    if session_id is not None:
        payload["session_id"] = session_id
    return payload


class _Audit:
    """Audit resource: tg.audit.events(...)."""

    def __init__(self, client: "Shashu") -> None:
        self._client = client

    def events(
        self,
        *,
        source: str,
        conversation: dict,
        external_event_id: Optional[str] = None,
        occurred_at: Optional[str] = None,
        user_context: Optional[dict] = None,
        trace_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        session_id: Optional[str] = None,
        workflow_step: Optional[str] = None,
    ) -> dict:
        """POST a post-hoc audit event for scanning + audit-only logging.

        Args:
            source: Connector identifier (e.g. "salesforce_einstein", "ms_copilot",
                "purview_dlp", or any custom string). Stored on the AuditLog row
                so operators can filter by connector.
            conversation: dict with at minimum one of `messages` (OpenAI shape)
                or `response` (final assistant text). Optionally include
                `trustgate_metadata.rag_context` to enable rag-surface scanning.
            external_event_id: Vendor's event/transaction ID for cross-system
                correlation (shows up in the AuditLog metadata).
            occurred_at: ISO-8601 timestamp of the original LLM interaction.
            user_context: Optional dict with vendor-side user/tenant attribution.
            trace_id: Distributed trace ID linking related connector events.
                If absent, falls back to x-trustgate-trace-id from headers
                (auto-detected from env / tracer context); without either,
                the AuditLog row will only have transaction_id.
            parent_span_id: Optional parent span ID for hierarchy reconstruction.
            session_id: Vendor session/conversation ID grouping multi-turn
                events. Connectors should pass the vendor's session ID here
                so multi-turn flows cluster correctly in the dashboard.
            workflow_step: Optional x-trustgate-workflow-step value for this call.

        Returns:
            Response body: {transaction_id, mode, audit_action, severity,
            is_threat, ingress_verdict, egress_verdict, surface_verdicts}.

        Raises:
            ShashuPolicyViolation: if the gateway returns 403 (e.g. the
                connector agent's API key is invalid or revoked).
            httpx.HTTPStatusError: for other non-2xx responses.
        """
        payload = build_audit_event_payload(
            source=source,
            conversation=conversation,
            external_event_id=external_event_id,
            occurred_at=occurred_at,
            user_context=user_context,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            session_id=session_id,
        )
        return self._client._post_audit_event(payload, workflow_step=workflow_step)
