"""
Universal Context Brain for Shashu (Node.js parity).

Detects n8n, GitHub Actions, and GitLab CI via environment variables.
If no managed environment is detected, source is always "local_script" for
Shadow AI identification. All header keys are lowercase for consistent gateway parsing.

Primary auth: Authorization: Bearer <shashu_sk_...> (from SHASHU_API_KEY).
Provider-specific headers (e.g. x-api-key) are NOT set here; the gateway injects them server-side.
"""

import json
import os
import platform
import uuid

from shashu._metadata import get_source_tool_metadata
from shashu._version import __version__ as _sdk_version
from shashu.tracer import tracer


def _detect_source() -> str:
    """Detect execution environment from env vars. Always returns local_script if no managed env (Shadow AI)."""
    if os.environ.get("N8N_EXECUTION_ID"):
        return "n8n"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return "github_actions"
    if os.environ.get("GITLAB_CI") == "true":
        return "gitlab_ci"
    return "local_script"


def _get_trace_id() -> str:
    """Resolve trace id from environment or generate one."""
    if os.environ.get("N8N_EXECUTION_ID"):
        return os.environ["N8N_EXECUTION_ID"]
    if os.environ.get("GITHUB_RUN_ID"):
        return os.environ["GITHUB_RUN_ID"]
    if os.environ.get("GITLAB_CI") and os.environ.get("CI_PIPELINE_ID"):
        return os.environ["CI_PIPELINE_ID"]
    # The standard trace-id form: 32 lowercase hex characters, no dashes.
    return uuid.uuid4().hex


def _get_workflow_name() -> str | None:
    """Resolve workflow/pipeline name from environment."""
    if os.environ.get("N8N_EXECUTION_ID"):
        return (
            os.environ.get("N8N_WORKFLOW_NAME")
            or os.environ.get("N8N_WORKFLOW_ID")
            or "n8n"
        )
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return os.environ.get("GITHUB_WORKFLOW") or "github_actions"
    if os.environ.get("GITLAB_CI") == "true":
        return (
            os.environ.get("CI_JOB_NAME")
            or os.environ.get("CI_PIPELINE_SOURCE")
            or "gitlab_ci"
        )
    return None


def _get_workflow_step_from_n8n() -> str | None:
    """
    Shadow AI / n8n: resolve workflow step from node context when running in n8n.
    Uses N8N_NODE_ID or N8N_NODE_NAME so the gateway can show granular steps
    (e.g. 'Data_Extraction' vs 'Final_Summary') in the Agent Intelligence Gantt.
    """
    if not os.environ.get("N8N_EXECUTION_ID"):
        return None
    return os.environ.get("N8N_NODE_NAME") or os.environ.get("N8N_NODE_ID") or None


#: The contract generation this SDK speaks, declared on every request.
#:
#: The gateway resolves an ABSENT ``shashu-version`` header to its
#: ``CONTRACT_LEGACY`` (``core/app/contract/version.py:128``), and legacy has
#: exactly one block shape: refusal prose in ``message.content`` at HTTP 200,
#: no envelope. ``resolve_encoding`` returns early for legacy (same file, line
#: 143), so the ``shashu-block-encoding`` header we have sent since 0.15.0
#: was READ AND DISCARDED — we asked for a 400 and got a 200, and through a
#: framework we do not own that 200 is handed to the caller as an ordinary
#: answer with no exception anywhere.
#:
#: Declaring the version is what makes the encoding request mean anything.
#:
#: It is a **documented default, not a hardcode**, exactly like
#: :data:`shashu.http_client.DEFAULT_BLOCK_ENCODING`: pass
#: ``contract_version=`` to pin another, or ``contract_version=None`` to send
#: no such header and take whatever the tenant's account default already does.
DEFAULT_CONTRACT_VERSION = "2026-09-01"

#: The header :data:`DEFAULT_CONTRACT_VERSION` is sent under —
#: ``core/app/contract/version.py:45``. Lowercase, like every other header this
#: SDK builds; the gateway parses it case-insensitively (``version._get``).
CONTRACT_VERSION_HEADER = "shashu-version"


def mint_session_id() -> str:
    """A fresh session id, minted ONCE by a client at construction.

    Every client — :class:`shashu.Shashu`, :class:`shashu.AsyncShashu`
    and both http-client factories — mints here and hands the result to
    :func:`build_shashu_headers` as ``origin_session_id``, so there is one
    definition of "a session", not one per client.
    """
    return str(uuid.uuid4())


def _resolve_session_id(
    session_id: str | None, origin_session_id: str | None
) -> str | None:
    """The ONE place the outbound session id is decided. Most specific wins:

    1. ``session_id`` — named for THIS request: ``create(session_id=)`` on a
       constructed client, or the factory's ``session_id=`` (whose headers are
       fixed at construction, so construction is its request). Used verbatim.
    2. The captured inbound A2A session — this process is serving a flow
       (``tracer.capture_incoming`` / ``tracer.incoming``), so it PROPAGATES the
       upstream session rather than starting its own.
    3. ``origin_session_id`` — the client's own session: the ``session_id=`` a
       constructed client was built with, or the id it minted at construction.

    Without step 3 an origin request carried no session, the gateway derived one
    from agent id + first system-or-user message, and every run of an agent with a
    static system prompt collapsed into one Sessions row.
    """
    if session_id is not None:
        return session_id
    if tracer.session_id:
        return tracer.session_id
    return origin_session_id


def build_shashu_headers(
    include_metadata: bool = True,
    workflow_step: str | None = None,
    source_tool_override: dict | None = None,
    api_key: str | None = None,
    contract_version: str | None = DEFAULT_CONTRACT_VERSION,
    session_id: str | None = None,
    origin_session_id: str | None = None,
) -> dict[str, str]:
    """
    Build headers for THIS agent's gateway call (the LLM request). All keys are
    lowercase for Node.js SDK and gateway parity.

    Primary auth: Authorization: Bearer <shashu_sk_...> (api_key arg or SHASHU_API_KEY env).
    contract_version is sent as shashu-version and defaults to
    DEFAULT_CONTRACT_VERSION; None sends no such header. Without it the gateway
    serves its legacy contract, in which a block is a 200 nothing raises on.
    workflow_step is sent as x-shashu-workflow-step.
    System metadata is sent with x-trustlog- prefix (os, arch, python_version).
    User-Agent is set to shashu-python/<version> so the gateway can infer the source tool.

    x-shashu-session-id is resolved by :func:`_resolve_session_id`: ``session_id``
    (caller-named) wins, then a captured inbound A2A session, then
    ``origin_session_id`` (the id a client minted at construction with
    :func:`mint_session_id`). Called with neither argument outside a captured flow,
    no session header is sent — this function does not mint per call, because a
    per-call id would split one tool loop into one session per request.

    A2A propagation (WP-A2A-4 / ADR-007 §0, §4.1 caller semantics LOCKED): when the
    tracer captured an inbound flow (tracer.capture_incoming() was called while serving a
    request), the captured trace is PROPAGATED (not re-minted) and the cross-agent lineage
    headers are attached:
      - x-shashu-session-id   = the captured session (unless the caller named one);
      - x-shashu-caller-agent-id = the captured inbound caller — the upstream agent that
        INVOKED this hop, FORWARDED unchanged (NOT this agent's own id). This forms the real
        (invoker -> this agent) edge. Omitted at origin / when the inbound caller is absent;
      - x-shashu-hop-depth    = inbound + 1 (advisory; the gateway recounts).
    At origin (nothing captured) no caller or hop-depth header is sent. To stamp caller =
    THIS agent when INVOKING a downstream agent, use :func:`build_invocation_headers`
    (the invoking side), not this function.
    """
    source = _detect_source()
    trace_id = _get_trace_id()
    workflow_name = _get_workflow_name()

    headers: dict[str, str] = {
        "x-shashu-source": source,
        "x-shashu-trace-id": trace_id,
        "user-agent": f"shashu-python/{_sdk_version}",
    }

    # Which contract generation we speak. Absent, the gateway serves `legacy`
    # and the block-encoding header below is discarded unread — see
    # DEFAULT_CONTRACT_VERSION.
    if contract_version is not None:
        headers[CONTRACT_VERSION_HEADER] = contract_version

    # Primary auth: Bearer token (gateway injects provider keys server-side)
    from shashu._config import env_api_key

    key = api_key if api_key is not None else env_api_key()
    if key:
        headers["authorization"] = f"Bearer {key}"

    if workflow_name:
        headers["x-shashu-workflow-name"] = workflow_name

    # workflow_step -> x-shashu-workflow-step (Gantt / Agent Intelligence)
    step = workflow_step if workflow_step is not None else _get_workflow_step_from_n8n()
    if step:
        headers["x-shashu-workflow-step"] = step

    # System metadata with x-trustlog- prefix
    headers["x-trustlog-os"] = platform.system().lower()
    headers["x-trustlog-arch"] = platform.machine().lower()
    headers["x-trustlog-python-version"] = platform.python_version()

    if include_metadata:
        metadata = dict(get_source_tool_metadata())
        if source_tool_override:
            metadata.update(source_tool_override)
        headers["x-shashu-source-tool"] = json.dumps(metadata)

    # --- TRACING INJECTION ---
    # If the user is inside a 'with tracer.span():' block, use that context.
    # LangGraph/CrewAI pin shashu_trace_id onto _trace_id_var before opening
    # the span, so tracer.trace_id is the framework state's id.
    if tracer.is_active:
        headers["x-shashu-trace-id"] = tracer.trace_id
        headers["x-shashu-span-id"] = tracer.current_span_id or ""
        # Parent of the current span (so gateway can build hierarchy; empty when in root span)
        headers["x-shashu-parent-id"] = tracer.parent_span_id or ""
    elif tracer.is_a2a_hop:
        # WP-A2A-4 (ADR-007 §0): serving a captured inbound flow — PROPAGATE the
        # captured trace id (do NOT mint a new one) so cross-agent lineage forms.
        headers["x-shashu-trace-id"] = tracer.trace_id
    else:
        if "x-shashu-trace-id" not in headers:
            headers["x-shashu-trace-id"] = _get_trace_id()

    # --- SESSION (one resolution, every client) ---
    resolved_session = _resolve_session_id(session_id, origin_session_id)
    if resolved_session:
        headers["x-shashu-session-id"] = str(resolved_session)

    # --- A2A OUTBOUND PROPAGATION (WP-A2A-4 / ADR-007 §0, §4.1 locked) ---
    # ONLY when this process captured an inbound flow (it is a mid-flow hop) do we
    # attach the cross-agent lineage headers. The captured session rides the
    # resolution above.
    #   - caller-agent-id: the FORWARDED inbound caller (the upstream INVOKER of this
    #                      hop), NEVER this agent's own id. Origin / caller-stripped ->
    #                      omit, so the gateway records (invoker -> this agent), not a
    #                      self-edge. Advisory lineage, never an auth credential.
    #   - hop-depth:       inbound + 1 (advisory; the gateway recounts authoritatively).
    if tracer.is_a2a_hop:
        inbound_caller = tracer.inbound_caller_agent_id
        if inbound_caller:
            headers["x-shashu-caller-agent-id"] = str(inbound_caller)
        headers["x-shashu-hop-depth"] = str(tracer.outbound_hop_depth)

    # All keys lowercase for consistent gateway parsing (design constraint)
    return {k.lower(): v for k, v in headers.items()}


def build_invocation_headers(
    *,
    caller_agent_id: str,
    trace_id: str | None = None,
    session_id: str | None = None,
    hop_depth: int | None = None,
) -> dict[str, str]:
    """Build the Shashu lineage headers to stamp on an INTER-AGENT INVOCATION —
    the message THIS agent sends to a DOWNSTREAM agent it is calling (the invoking
    side, ADR-007 §4.1 locked). The downstream agent then calls
    :func:`shashu.capture_incoming` on these headers, and FORWARDS this caller on
    its own gateway call — forming the (this agent -> downstream agent) edge.

    ``caller_agent_id`` is THIS agent's own id (the invoker stamps itself) — the one
    case where the SDK sets caller = self. It is advisory lineage, NEVER an auth
    credential; authenticate to the downstream service by its own means.

    Defaults pull from the tracer so the flow this agent is serving is propagated:
      - ``trace_id``   -> the flow id (``tracer.trace_id``; mints a fresh root at origin,
        propagates the captured flow mid-flow);
      - ``hop_depth``  -> ``tracer.outbound_hop_depth`` (inbound + 1; advisory);
      - ``session_id`` -> ``tracer.session_id`` (the captured session, if any).
    Returns a lowercase-keyed header dict to merge into the downstream request.
    """
    resolved_trace = trace_id if trace_id is not None else tracer.trace_id
    resolved_hop = hop_depth if hop_depth is not None else tracer.outbound_hop_depth
    resolved_session = session_id if session_id is not None else tracer.session_id

    headers: dict[str, str] = {
        "x-shashu-trace-id": str(resolved_trace),
        "x-shashu-caller-agent-id": str(caller_agent_id),
        "x-shashu-hop-depth": str(resolved_hop),
    }
    if resolved_session:
        headers["x-shashu-session-id"] = str(resolved_session)
    return {k.lower(): v for k, v in headers.items()}
