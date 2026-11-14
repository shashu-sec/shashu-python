"""
Distributed Tracing for Shashu.

Manages hierarchical spans via contextvars and flushes span telemetry
to the gateway in the background. Use tracer.span() or @tracer.trace()
to create spans; x-trustgate-trace-id / span-id / parent-id are read from
here by context.build_shashu_headers() for gateway requests.
"""

import atexit
import contextvars
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, List, Optional, Union

from shashu._config import is_disabled, optional_base_url

# Thread-safe context variables for the current trace/span
_trace_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "trustgate_trace_id", default=None
)
_span_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "trustgate_span_id", default=None
)
_parent_span_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "trustgate_parent_span_id", default=None
)

# WP-A2A-4 (ADR-007 §0) — captured inbound-flow state. When the agent is SERVING a
# request, capture_incoming() stores the inbound flow here so a downstream call made
# through the SDK PROPAGATES the same flow (trace + session + hop lineage) instead of
# minting a brand-new one. All three default to "no inbound flow" => origin behavior
# (header set byte-for-byte unchanged) for non-A2A users.
_session_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "trustgate_session_id", default=None
)
_inbound_hop_depth_var: contextvars.ContextVar[int] = contextvars.ContextVar(
    "trustgate_inbound_hop_depth", default=0
)
_captured_var: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "trustgate_a2a_captured", default=False
)
# The upstream INVOKER of this hop, captured from the inbound
# x-trustgate-caller-agent-id. The SDK FORWARDS this (not its own id) on the
# outbound gateway call so the gateway records the real (invoker -> this agent)
# edge — ADR-007 §4.1 (locked). None = origin / caller-stripped.
_inbound_caller_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "trustgate_inbound_caller_agent_id", default=None
)


def _coerce_header_map(headers: Any) -> Dict[str, Any]:
    """Lowercase-keyed dict from any headers mapping (plain dict, Starlette /
    httpx / Werkzeug Headers, list of pairs). Tolerant + never raises so inbound
    capture cannot break a request."""
    if not headers:
        return {}
    try:
        items = headers.items()
    except AttributeError:
        try:
            items = dict(headers).items()
        except (TypeError, ValueError):
            return {}
    try:
        return {str(k).lower(): v for k, v in items}
    except (TypeError, ValueError):
        return {}


def _parse_hop_depth(raw: Any) -> int:
    """Inbound hop depth as a non-negative int; 0 on absent/garbage. Advisory —
    the gateway recounts authoritatively from its a2a:hop:{trace_id} counter."""
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError, AttributeError):
        return 0
    return v if v > 0 else 0


# Telemetry buffer and flush config (runtime; do not read env at import time)
_span_buffer: List[Dict[str, Any]] = []
_buffer_lock = threading.Lock()
_config: Dict[str, Optional[str]] = {
    "api_key": None,
    "gateway_url": None,
}

logger = logging.getLogger(__name__)

#: One warning per process for spans that were buffered and had nowhere to go.
#: Module-level rather than per-Tracer because the buffer is module-level too,
#: and because a warning per flush would flood the log of exactly the
#: long-running service that most needs to read it.
_unaddressed_flush_warned = False


def _get_flush_config() -> tuple[Optional[str], Optional[str]]:
    """Resolve api_key and gateway_url from _config with fallback to os.environ (at flush time).

    gateway_url is None when nothing is configured. There is no default host to
    fall back to: an unconfigured process must not post its span telemetry to a
    vendor address nobody named (see shashu._config).
    """
    from shashu._config import env_api_key

    api_key = _config.get("api_key") or env_api_key()
    gateway_url = optional_base_url(_config.get("gateway_url"))
    return api_key, gateway_url


def _flush_spans() -> None:
    """Background task to send spans to the Gateway. Reads config/env at run time.

    Silent no-op when unconfigured or when TRUSTGATE_DISABLE is set: this runs
    from atexit and from a background thread, where raising would be swallowed
    or would noise up an unrelated shutdown.
    """
    global _span_buffer, _unaddressed_flush_warned
    if is_disabled():
        # A deliberate choice by the operator, not an accident to report.
        return
    api_key, gateway_url = _get_flush_config()
    if _span_buffer and not gateway_url:
        # Silence here is what made uncollected telemetry look like healthy
        # telemetry: the no-op is CORRECT (SHASHU is self-hosted, there is
        # no address to guess) but a process buffering spans it will never send
        # looked identical to one whose spans were arriving. Say so once.
        # No hostname in the message — there is no address to suggest.
        if not _unaddressed_flush_warned:
            _unaddressed_flush_warned = True
            logger.warning(
                "SHASHU telemetry: %d span(s) were discarded because no gateway "
                "address is configured. Call shashu.tracer.configure(base_url=...) "
                "or set one of the SHASHU_BASE_URL or TRUSTGATE_BASE_URL environment "
                "variables. This is reported once per process; set SHASHU_DISABLE=1 "
                "if telemetry is off on purpose.",
                len(_span_buffer),
            )
        return
    if not _span_buffer or not api_key or not gateway_url:
        return

    with _buffer_lock:
        to_send = _span_buffer[:]
        _span_buffer.clear()

    if not to_send:
        return

    try:
        import httpx

        httpx.post(
            f"{gateway_url}/api/telemetry/spans",
            json=to_send,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=2.0,
        )
    except Exception as e:
        logger.debug("SHASHU telemetry flush failed: %s", e)


atexit.register(_flush_spans)


class Tracer:
    """
    Manages Distributed Tracing context via contextvars.

    Use span() as a context manager or trace() as a decorator to create
    hierarchical spans. The current trace_id, span_id, and parent_span_id
    are available for injection into gateway request headers.

    Call configure(base_url=..., api_key=...) after load_dotenv() (or once
    env is set) so telemetry flush uses the correct gateway and key instead
    of import-time env values.
    """

    def configure(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> None:
        """
        Set gateway URL and API key for telemetry flush at runtime.

        Use after load_dotenv() so values from .env are applied. Falls back
        to TRUSTGATE_BASE_URL and TRUSTGATE_API_KEY env when not set here.
        """
        if base_url is not None:
            _config["gateway_url"] = base_url.rstrip("/")
        if api_key is not None:
            _config["api_key"] = api_key

    @property
    def is_active(self) -> bool:
        """True if we are currently inside a span context."""
        return _span_id_var.get() is not None

    @property
    def trace_id(self) -> str:
        """Returns the current Trace ID. Generates one if missing."""
        tid = _trace_id_var.get()
        if not tid:
            tid = str(uuid.uuid4())
            _trace_id_var.set(tid)
        return tid

    @property
    def current_span_id(self) -> Optional[str]:
        """Current span ID, or None if not inside a span."""
        return _span_id_var.get()

    @property
    def parent_span_id(self) -> Optional[str]:
        """Parent of the current span (None when in the root span)."""
        return _parent_span_id_var.get()

    # ------------------------------------------------------------------ #
    # WP-A2A-4 (ADR-007 §0) — inbound capture + outbound propagation state
    # ------------------------------------------------------------------ #
    @property
    def is_a2a_hop(self) -> bool:
        """True when this context CAPTURED an inbound flow — so a downstream call
        should PROPAGATE the trace and attach caller/session/hop lineage rather
        than originate a new flow. False = origin (header set unchanged)."""
        return _captured_var.get()

    @property
    def session_id(self) -> Optional[str]:
        """The captured inbound session id, or None when none was propagated."""
        return _session_id_var.get()

    @property
    def inbound_hop_depth(self) -> int:
        """Advisory inbound hop depth captured from x-trustgate-hop-depth (0 if absent)."""
        return _inbound_hop_depth_var.get()

    @property
    def outbound_hop_depth(self) -> int:
        """Hop depth to advertise on the next downstream call = inbound + 1
        (advisory; the gateway recounts authoritatively)."""
        return self.inbound_hop_depth + 1

    @property
    def inbound_caller_agent_id(self) -> Optional[str]:
        """The captured inbound x-trustgate-caller-agent-id — the upstream agent that
        INVOKED this hop. The SDK FORWARDS this on the outbound gateway call so the
        gateway records the real (invoker -> this agent) edge, NEVER this agent's own
        id (ADR-007 §4.1, locked). None at origin / caller-stripped."""
        return _inbound_caller_var.get()

    def capture_incoming(self, headers: Any) -> bool:
        """Capture an inbound flow from the headers of a request this agent is
        SERVING, into the contextvars store, so a downstream call made through the
        SDK propagates the SAME flow (WP-A2A-4 / ADR-007 §0).

        Reads (case-insensitively): ``x-trustgate-trace-id`` (the flow id),
        ``x-trustgate-session-id``, ``x-trustgate-hop-depth``, and
        ``x-trustgate-caller-agent-id`` (the upstream INVOKER of this hop). The captured
        trace is PROPAGATED on the next outbound call (never re-minted); the session, the
        inbound hop depth, and the inbound caller ride along. The captured caller is
        FORWARDED on the outbound gateway call (ADR-007 §4.1) so the gateway sees the real
        (invoker -> this agent) edge — never this agent's own id.

        Returns True when a trace was captured (this process is now a mid-flow hop);
        False when no inbound trace was present (origin — nothing changes, so non-A2A
        users are unaffected). Never raises — telemetry must not break a request.
        """
        h = _coerce_header_map(headers)
        trace = h.get("x-trustgate-trace-id")
        if isinstance(trace, str):
            trace = trace.strip()
        if not trace:
            return False  # no inbound flow -> origin behavior, byte-for-byte unchanged
        _trace_id_var.set(str(trace))
        session = h.get("x-trustgate-session-id")
        if isinstance(session, str) and session.strip():
            _session_id_var.set(session.strip())
        _inbound_hop_depth_var.set(_parse_hop_depth(h.get("x-trustgate-hop-depth")))
        # Capture the upstream invoker so the outbound gateway call FORWARDS it (set
        # fresh each capture so a prior flow's caller never leaks; None when absent).
        caller = h.get("x-trustgate-caller-agent-id")
        _inbound_caller_var.set(
            caller.strip() if isinstance(caller, str) and caller.strip() else None
        )
        _captured_var.set(True)
        return True

    @contextmanager
    def incoming(self, headers: Any):
        """Scoped inbound capture: capture for the duration of serving ONE request,
        then restore the prior context on exit — so a long-lived worker thread/task
        does not leak one flow's lineage into the next. Yields True if a trace was
        captured. Prefer this in servers that handle many requests;
        :meth:`capture_incoming` is the one-shot for a script that serves a single
        inbound call before making its downstream calls.

        Usage::

            with tracer.incoming(request.headers):
                tg.chat.completions.create(...)   # propagates the captured flow
        """
        tok_trace = _trace_id_var.set(_trace_id_var.get())
        tok_session = _session_id_var.set(_session_id_var.get())
        tok_hop = _inbound_hop_depth_var.set(_inbound_hop_depth_var.get())
        tok_caller = _inbound_caller_var.set(_inbound_caller_var.get())
        tok_captured = _captured_var.set(_captured_var.get())
        try:
            yield self.capture_incoming(headers)
        finally:
            _captured_var.reset(tok_captured)
            _inbound_caller_var.reset(tok_caller)
            _inbound_hop_depth_var.reset(tok_hop)
            _session_id_var.reset(tok_session)
            _trace_id_var.reset(tok_trace)

    @contextmanager
    def span(self, name: str, metadata: Optional[Dict[str, Any]] = None):
        """
        Start a new span in the trace hierarchy.

        Usage::

            with tracer.span("tool:calculator"):
                do_work()
        """
        parent_id = self.current_span_id
        new_span_id = str(uuid.uuid4())
        trace_id = self.trace_id

        token = _span_id_var.set(new_span_id)
        token_parent = _parent_span_id_var.set(parent_id)
        start_time = time.time()

        try:
            yield new_span_id
        finally:
            duration = time.time() - start_time
            span_data: Dict[str, Any] = {
                "trace_id": trace_id,
                "span_id": new_span_id,
                "parent_span_id": parent_id,
                "name": name,
                "start_time": start_time,
                "end_time": time.time(),
                "duration": duration,
                "metadata": metadata or {},
            }

            # Buffering is gated too, not just the flush: with the SDK switched
            # off nothing drains the buffer, so appending would grow it for the
            # life of the process. Trace context (contextvars, above) is still
            # maintained so a disabled SDK does not break an app that reads it.
            if not is_disabled():
                with _buffer_lock:
                    _span_buffer.append(span_data)
                    should_flush = len(_span_buffer) >= 10

                if should_flush:
                    threading.Thread(target=_flush_spans, daemon=True).start()

            _parent_span_id_var.reset(token_parent)
            _span_id_var.reset(token)

    def trace(
        self, name_or_func: Optional[Union[str, Callable[..., Any]]] = None
    ) -> Union[Callable[..., Any], Callable[[Callable[..., Any]], Callable[..., Any]]]:
        """
        Decorator to run a function inside a span.

        Usage::

            @tracer.trace
            def my_tool(): ...

            @tracer.trace("tool:calculator")
            def calc(): ...
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                span_name = (
                    name_or_func
                    if isinstance(name_or_func, str)
                    else getattr(func, "__name__", "unknown")
                )
                with self.span(span_name):
                    return func(*args, **kwargs)

            return wrapper

        # @tracer.trace (no parens): first arg is the function
        if name_or_func is not None and callable(name_or_func):
            return decorator(name_or_func)
        return decorator


# Global instance for drop-in use
tracer = Tracer()


def capture_incoming(headers: Any) -> bool:
    """Module-level convenience for :meth:`Tracer.capture_incoming` on the global
    tracer (WP-A2A-4 / ADR-007 §0). Call at the start of serving an inbound request
    so a downstream call made through the SDK propagates the same flow::

        import shashu
        shashu.capture_incoming(request.headers)   # this agent is now mid-flow
        tg.chat.completions.create(...)               # propagates trace + lineage

    Returns True if a trace was captured (mid-flow hop), False at origin.
    """
    return tracer.capture_incoming(headers)
