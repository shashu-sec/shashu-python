"""
Shashu async HTTP client wrapping httpx.AsyncClient.

Async counterpart to :class:`shashu.client.Shashu`. Mirrors the same
surface so migrating a sync call site to async is mechanical::

    async with AsyncShashu(base_url="https://gw.example.com", api_key="shashu_sk_...") as tg:
        resp  = await tg.chat.completions.create(model="gpt-4o-mini", messages=[...])
        audit = await tg.audit.events(source="ms_copilot", conversation={...})

Trace/span context is shared with the sync client through the global
``shashu.tracer`` (which is ``contextvars``-based), so spans opened with
``tracer.span()`` propagate across ``await`` boundaries automatically — no
parallel tracing path is created here.

Non-2xx responses raise the typed :mod:`shashu.exceptions` hierarchy (same
dispatch as the sync client), and a 200 response with
``finish_reason="content_filter"`` raises :class:`ShashuContentFilterError`.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

import httpx

from shashu._credential import CredentialResolver, TokenProvider, retry_async_response
from shashu._joiner import freeze_body
from shashu._transport import _AsyncShashuTransport
from shashu.audit import build_audit_event_payload
from shashu.context import (
    DEFAULT_CONTRACT_VERSION,
    build_invocation_headers,
    build_shashu_headers,
    mint_session_id,
)
from shashu.decision import carry_decision, decision_from
from shashu.exceptions import (
    raise_for_shashu_response,
    raise_if_content_filtered,
)
from shashu.rag import attach_rag_context
from shashu.retry import (
    USE_DEFAULT_POLICY,
    RetryPolicy,
    execute_with_retry_async,
    resolve_policy,
)


class _AsyncChatCompletions:
    """Async chat completions resource: ``await tg.chat.completions.create(**kwargs)``."""

    def __init__(self, client: "AsyncShashu") -> None:
        self._client = client

    async def create(
        self,
        *,
        workflow_step: str | None = None,
        source_tool_override: dict | None = None,
        rag_context: dict | None = None,
        session_id: str | None = None,
        **kwargs: Any,
    ) -> dict:
        """
        Create a chat completion (OpenAI-compatible signature), async.

        Mirrors :meth:`shashu.client._ChatCompletions.create`. Forwards
        model, messages, temperature, etc. to the Shashu gateway and
        injects x-shashu-* headers automatically.

        Optional Shashu context:
            workflow_step: Set x-shashu-workflow-step for this request.
            source_tool_override: Dict merged into source_tool metadata.
            rag_context: Structured retrieval context for the gateway's
                ingress-rag scanner (convenience for attach_rag_context).
            session_id: The session THIS request joins, instead of the client's.
                Applies to this request only; see the sync client.
        """
        if rag_context is not None:
            kwargs = attach_rag_context(kwargs, rag_context)
        return await self._client._post_chat_completions(
            kwargs,
            workflow_step=workflow_step,
            source_tool_override=source_tool_override,
            session_id=session_id,
        )


class _AsyncChat:
    """Async chat resource: ``tg.chat.completions``."""

    def __init__(self, client: "AsyncShashu") -> None:
        self._client = client
        self._completions = _AsyncChatCompletions(client)

    @property
    def completions(self) -> _AsyncChatCompletions:
        return self._completions


class _AsyncAudit:
    """
    Async audit resource: ``await tg.audit.events(...)``.

    Uses the shared :func:`shashu.audit.build_audit_event_payload` so the
    request body is byte-identical to the sync :meth:`shashu.audit._Audit.events`.
    """

    def __init__(self, client: "AsyncShashu") -> None:
        self._client = client

    async def events(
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
        """POST a post-hoc audit event for scanning + audit-only logging (async).

        See :meth:`shashu.audit._Audit.events` for full argument docs and
        the response shape. Raises the typed Shashu exceptions on non-2xx.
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
        return await self._client._post_audit_event(
            payload, workflow_step=workflow_step
        )


class AsyncShashu:
    """
    Async Shashu gateway client using ``httpx.AsyncClient``.

    Mirrors :class:`shashu.client.Shashu`. Use
    ``await tg.chat.completions.create()`` with the same arguments as
    ``openai.chat.completions.create()``; headers are injected automatically.
    Use as an async context manager (``async with AsyncShashu(...) as tg``)
    or call :meth:`aclose` when done.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        retry_policy: RetryPolicy | None | object = USE_DEFAULT_POLICY,
        agent_id: str | None = None,
        contract_version: str | None = DEFAULT_CONTRACT_VERSION,
        session_id: str | None = None,
        token_provider: TokenProvider | None = None,
        **kwargs: Any,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._resolver = CredentialResolver(
            api_key=api_key, token_provider=token_provider, require_one=True
        )
        self._api_key = api_key
        self._timeout = timeout
        # Which contract generation this client declares on every request. The
        # default is what makes a block arrive as a raising 400 rather than a
        # 200 nothing notices — see context.DEFAULT_CONTRACT_VERSION. `None`
        # sends no header and takes the tenant's account default.
        self._contract_version = contract_version
        # The session every request from this client joins: the one passed, or
        # one minted ONCE here. Without it an origin request carried no session,
        # the gateway derived one from agent id + first message, and every run of
        # an agent with a static system prompt merged into one Sessions row. A
        # captured inbound A2A session still wins over this one, and a per-call
        # create(session_id=) wins over both — context._resolve_session_id is the
        # one place that order is decided.
        self._session_id = session_id if session_id is not None else mint_session_id()
        # WP-A2A-4 (ADR-007 §0, §4.1): this agent's OWN id. NOT used on the gateway
        # call (that FORWARDS the captured inbound caller); used by
        # build_invocation_headers() to stamp caller = self when THIS agent invokes a
        # downstream agent. Seeded by the explicit option and refreshed from each
        # gateway response's x-shashu-agent-id header. Advisory lineage only —
        # NEVER treated as an auth credential.
        self._agent_id = agent_id
        # None disables retries; omission uses the conservative default policy.
        self._retry_policy = resolve_policy(retry_policy)
        # follow_redirects defaults False (httpx default too); use setdefault so a
        # caller can still override via kwargs without a duplicate-keyword error.
        kwargs.setdefault("follow_redirects", False)
        # See the note in shashu.client.Shashu.__init__: the joiner is
        # mounted by DEFAULT and never over a transport the caller supplied.
        kwargs.setdefault("transport", _AsyncShashuTransport())
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout or 60.0,
            **kwargs,
        )
        self.chat = _AsyncChat(self)
        self.audit = _AsyncAudit(self)

    def _headers(
        self,
        workflow_step: str | None = None,
        source_tool_override: dict | None = None,
        session_id: str | None = None,
    ) -> dict[str, str]:
        """Request headers: Shashu context + Authorization Bearer (primary auth).

        The gateway call FORWARDS the captured inbound caller (the upstream invoker)
        as x-shashu-caller-agent-id — this agent's own id is NOT sent here
        (ADR-007 §4.1). Use :meth:`build_invocation_headers` to stamp caller = self
        when invoking a downstream agent.
        """
        token = self._resolver.get()
        return build_shashu_headers(
            workflow_step=workflow_step,
            source_tool_override=source_tool_override,
            api_key=token if token is not None else "",
            contract_version=self._contract_version,
            session_id=session_id,
            origin_session_id=self._session_id,
        )

    def _frozen_sender(
        self,
        path: str,
        body: dict,
        headers: dict[str, str],
    ) -> Callable[[], Awaitable[httpx.Response]]:
        join = isinstance(
            getattr(self._client, "_transport", None), _AsyncShashuTransport
        )
        payload = freeze_body(dict(body), join=join)
        frozen = {k: v for k, v in headers.items() if k.lower() != "authorization"}

        async def _send() -> httpx.Response:
            outbound = dict(frozen)
            token = await self._resolver.aget()
            if token:
                outbound["authorization"] = f"Bearer {token}"
            return await self._client.post(path, json=payload, headers=outbound)

        return _send

    async def _async_headers(
        self,
        workflow_step: str | None = None,
        source_tool_override: dict | None = None,
        session_id: str | None = None,
    ) -> dict[str, str]:
        token = await self._resolver.aget()
        return build_shashu_headers(
            workflow_step=workflow_step,
            source_tool_override=source_tool_override,
            api_key=token if token is not None else "",
            contract_version=self._contract_version,
            session_id=session_id,
            origin_session_id=self._session_id,
        )

    def build_invocation_headers(
        self,
        *,
        trace_id: str | None = None,
        session_id: str | None = None,
        hop_depth: int | None = None,
    ) -> dict[str, str]:
        """Lineage headers to stamp on a message THIS agent sends to a DOWNSTREAM
        agent (the invoking side, ADR-007 §4.1). caller-agent-id = this client's own
        id (``agent_id`` option, refreshed from gateway responses); trace / hop / session
        default from the tracer so the served flow is propagated. The downstream agent
        calls :func:`shashu.capture_incoming` on these headers. Raises if self-id is
        not known yet — seed it via the ``agent_id`` option or one prior gateway call."""
        if not self._agent_id:
            raise ValueError(
                "self agent id is unknown — set the agent_id option or make one gateway "
                "call first so the x-shashu-agent-id response header can seed it."
            )
        return build_invocation_headers(
            caller_agent_id=self._agent_id,
            trace_id=trace_id,
            session_id=session_id,
            hop_depth=hop_depth,
        )

    def _capture_agent_id(self, response: httpx.Response) -> None:
        """Cache this agent's own id from the gateway's x-shashu-agent-id
        response header (delivered by WP-A2A-1 P3). Used to populate
        x-shashu-caller-agent-id on subsequent A2A hops. NEVER an auth
        credential — advisory lineage only. Fail-soft: never raises."""
        try:
            aid = response.headers.get("x-shashu-agent-id")
        except Exception:
            return
        if aid:
            self._agent_id = aid

    async def _post_chat_completions(
        self,
        body: dict,
        workflow_step: str | None = None,
        source_tool_override: dict | None = None,
        session_id: str | None = None,
    ) -> dict:
        """POST to /v1/chat/completions with Shashu headers. Raises ShashuPolicyViolation on 403."""

        headers = await self._async_headers(
            workflow_step=workflow_step,
            source_tool_override=source_tool_override,
            session_id=session_id,
        )
        _send = self._frozen_sender("/v1/chat/completions", body, headers)

        response = await execute_with_retry_async(_send, self._retry_policy)
        if self._resolver.uses_provider:
            response = await retry_async_response(
                response, self._resolver, _send, bytes_delivered=False
            )
        # Cache self-agent-id from the response BEFORE raising, so even a blocked
        # (non-2xx) response still seeds caller-agent-id for the next A2A hop.
        self._capture_agent_id(response)
        raise_for_shashu_response(response)
        result = response.json()
        decision = decision_from(result, response.headers)
        # 200-with-content_filter is a block path — surface it as an exception.
        raise_if_content_filtered(result, decision=decision)
        return carry_decision(result, decision)

    async def _post_audit_event(
        self,
        body: dict,
        workflow_step: str | None = None,
    ) -> dict:
        """POST to /v1/audit/events for vendor-chokepoint audit ingestion."""

        headers = await self._async_headers(workflow_step=workflow_step)
        _send = self._frozen_sender("/v1/audit/events", body, headers)

        response = await execute_with_retry_async(_send, self._retry_policy)
        if self._resolver.uses_provider:
            response = await retry_async_response(
                response, self._resolver, _send, bytes_delivered=False
            )
        self._capture_agent_id(response)
        raise_for_shashu_response(response)
        return response.json()

    async def aclose(self) -> None:
        """Close the underlying httpx.AsyncClient."""
        await self._client.aclose()

    async def __aenter__(self) -> "AsyncShashu":
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()
