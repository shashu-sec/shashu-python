"""
Shashu HTTP client wrapping httpx.

Provides tg.chat.completions.create() mirroring the OpenAI signature
with automatic Shashu header injection. Non-2xx responses raise the typed
shashu.exceptions hierarchy (auth / bad-request / context-window / rate-limit
/ permission / policy-violation / provider). A 200 response with
finish_reason="content_filter" raises ShashuContentFilterError so a blocked
response can't be mistaken for a normal one.
"""

from __future__ import annotations

from typing import Any, Callable

import httpx

from shashu._credential import CredentialResolver, TokenProvider, retry_sync_response
from shashu._joiner import freeze_body
from shashu._transport import _ShashuTransport
from shashu.audit import _Audit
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
    execute_with_retry_sync,
    resolve_policy,
)


class _ChatCompletions:
    """Chat completions resource: tg.chat.completions.create(**kwargs)."""

    def __init__(self, client: Shashu) -> None:
        self._client = client

    def create(
        self,
        *,
        workflow_step: str | None = None,
        source_tool_override: dict | None = None,
        rag_context: dict | None = None,
        session_id: str | None = None,
        **kwargs,
    ) -> dict:
        """
        Create a chat completion (OpenAI-compatible signature).

        Forwards model, messages, temperature, etc. to the Shashu gateway
        and injects x-shashu-* headers automatically.

        Optional Shashu context:
            workflow_step: Set x-shashu-workflow-step for this request
                (e.g. 'Data_Extraction', 'Final_Summary' for Gantt visibility).
            source_tool_override: Dict merged into source_tool metadata
                (e.g. {"step_name": "extract"}).
            rag_context: Structured retrieval context (corpus + query + docs)
                for the gateway's ingress-rag scanner. Convenience for
                attach_rag_context(kwargs, ...). The gateway strips this from
                the body before forwarding to the LLM provider.
            session_id: The session THIS request joins, instead of the client's.
                For a long-lived client shared across users or conversations;
                applies to this request only. Wins over a captured inbound A2A
                session.
        """
        if rag_context is not None:
            kwargs = attach_rag_context(kwargs, rag_context)
        return self._client._post_chat_completions(
            kwargs,
            workflow_step=workflow_step,
            source_tool_override=source_tool_override,
            session_id=session_id,
        )


class _Chat:
    """Chat resource: tg.chat.completions."""

    def __init__(self, client: Shashu) -> None:
        self._client = client
        self._completions = _ChatCompletions(client)

    @property
    def completions(self) -> _ChatCompletions:
        return self._completions


class Shashu:
    """
    Shashu gateway client using httpx.

    Use tg.chat.completions.create() with the same arguments as
    openai.chat.completions.create(); headers are injected automatically.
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
        # The retrieval joiner, on the DOCUMENTED integration. Until 0.14.0 the
        # only thing that mounted it was `patch_openai` / `patch_anthropic`, so
        # `declare_retrieval()` reached the wire from a patched provider client
        # and from nothing else — the recommended client could not declare what
        # it had retrieved. `setdefault`, never assignment: a caller who passed
        # their own transport (a proxy, a recorder, a corporate CA wrapper)
        # keeps it, because silently replacing it would break the reason they
        # wrote it. Such a client does not join, which is visible at the gateway
        # as an undeclared request rather than as somebody else's documents.
        kwargs.setdefault("transport", _ShashuTransport())
        self._client = httpx.Client(
            base_url=self._base_url,
            timeout=timeout or 60.0,
            **kwargs,
        )
        self.chat = _Chat(self)
        self.audit = _Audit(self)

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

    def _frozen_sender(
        self,
        path: str,
        body: dict,
        headers: dict[str, str],
    ) -> Callable[[], httpx.Response]:
        """Build body and headers ONCE; the retry loop only re-sends them.

        Authorization is overlaid from the resolver so a pass_expired refresh
        is the only allowed difference across attempts.
        """
        join = isinstance(getattr(self._client, "_transport", None), _ShashuTransport)
        payload = freeze_body(dict(body), join=join)
        frozen = {k: v for k, v in headers.items() if k.lower() != "authorization"}

        def _send() -> httpx.Response:
            outbound = dict(frozen)
            token = self._resolver.get()
            if token:
                outbound["authorization"] = f"Bearer {token}"
            return self._client.post(path, json=payload, headers=outbound)

        return _send

    def _post_chat_completions(
        self,
        body: dict,
        workflow_step: str | None = None,
        source_tool_override: dict | None = None,
        session_id: str | None = None,
    ) -> dict:
        """POST to /v1/chat/completions with Shashu headers.

        Raises the typed shashu.exceptions hierarchy on non-2xx, and
        ShashuContentFilterError on a 200 with finish_reason=content_filter.
        """
        _send = self._frozen_sender(
            "/v1/chat/completions",
            body,
            self._headers(
                workflow_step=workflow_step,
                source_tool_override=source_tool_override,
                session_id=session_id,
            ),
        )

        response = execute_with_retry_sync(_send, self._retry_policy)
        if self._resolver.uses_provider:
            # Transport already retries a refused pass once. Do not retry again
            # here: a second 401 is the answer, and key mode never retries.
            response = retry_sync_response(
                response, self._resolver, _send, bytes_delivered=False
            )
        # Cache self-agent-id from the response BEFORE raising, so even a blocked
        # (non-2xx) response still seeds caller-agent-id for the next A2A hop.
        self._capture_agent_id(response)
        raise_for_shashu_response(response)
        result = response.json()
        # The gateway's decision, from BOTH carriers, at the one point the
        # headers are still in hand. None when the response carried neither —
        # which is what most surfaces send today, and it is handed back
        # untouched.
        decision = decision_from(result, response.headers)
        # 200-with-content_filter is a block path — surface it as an exception.
        raise_if_content_filtered(result, decision=decision)
        return carry_decision(result, decision)

    def _post_audit_event(
        self,
        body: dict,
        workflow_step: str | None = None,
    ) -> dict:
        """POST to /v1/audit/events for vendor-chokepoint audit ingestion."""

        _send = self._frozen_sender(
            "/v1/audit/events",
            body,
            self._headers(workflow_step=workflow_step),
        )

        response = execute_with_retry_sync(_send, self._retry_policy)
        if self._resolver.uses_provider:
            response = retry_sync_response(
                response, self._resolver, _send, bytes_delivered=False
            )
        self._capture_agent_id(response)
        raise_for_shashu_response(response)
        return response.json()

    def close(self) -> None:
        """Close the underlying httpx client."""
        self._client.close()

    def __enter__(self) -> Shashu:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
