"""Reading the gateway's decision — the six outcomes, from both carriers.

Every name in this module is taken from ``contracts/decision-envelope.v1.md``,
this repository's vendored copy of the gateway's
``core/app/contract/envelope.py``. Nothing here is retyped from prose.

**The one thing a client does is read ``decision``.** Not the message, which is
prose and gets reworded; not ``code``, whose vocabulary grows (it went from
fourteen values to nineteen inside a week) and which four SDKs would each have
to edit if any of them branched on a hardcoded copy of it.

Three properties this module holds, in this order:

1. **Absence is today's behaviour.** The grammar flips that emit the envelope
   have not landed on every surface, and a ``legacy`` account is served the
   headers with the body object withheld. A response carrying neither carrier
   yields ``None`` — not a synthesised ``allow``, not a ``fail``. A reader that
   required the envelope would break every request in production right now.
2. **An unrecognised ``decision`` is a BLOCK.** The gateway's own
   ``decision_of()`` fails closed and §10 binds the client libraries
   identically. The wire value is preserved on :attr:`Decision.raw_decision` so
   a caller can see what actually arrived.
3. **Both carriers are read, and a disagreement is reported.** The body is the
   richer copy and wins; :attr:`Decision.carrier_disagreement` names any field
   the two placements did not agree on rather than smoothing it away.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property
from typing import Any, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# The six decisions — contracts/decision-envelope.v1.md, "The six decisions"   #
# --------------------------------------------------------------------------- #
DECISION_ALLOW = "allow"
DECISION_ALLOW_ALTERED = "allow_altered"
DECISION_NOT_CHECKED = "not_checked"
DECISION_BLOCK = "block"
DECISION_REFUSE = "refuse"
DECISION_FAIL = "fail"

#: Every decision the wire may carry, in the contract's card order.
DECISIONS: Tuple[str, ...] = (
    DECISION_ALLOW,
    DECISION_ALLOW_ALTERED,
    DECISION_NOT_CHECKED,
    DECISION_BLOCK,
    DECISION_REFUSE,
    DECISION_FAIL,
)

#: The three where the caller is holding the provider's content.
DELIVERED_DECISIONS = frozenset(
    {DECISION_ALLOW, DECISION_ALLOW_ALTERED, DECISION_NOT_CHECKED}
)

# --------------------------------------------------------------------------- #
# The two carriers a client can read                                          #
# --------------------------------------------------------------------------- #
#: Top-level on a 200 body; nested INSIDE ``error`` on an error body — never a
#: sibling of it, which strict parsers drop.
BODY_KEY = "trustgate"

HEADER_DECISION = "x-trustgate-decision"
HEADER_CODE = "x-trustgate-code"
HEADER_INSPECTION = "x-trustgate-inspection"
HEADER_SHOULD_RETRY = "x-should-retry"
HEADER_REQUEST_ID = "x-request-id"

#: The gateway's per-REQUEST id (``core/app/middleware/trace_context.py:145``),
#: distinct on every hop of a tool loop.
#:
#: It is NOT interchangeable with :data:`HEADER_REQUEST_ID`. That one carries
#: ``Envelope.id``, which every refusal site fills from ``contract_record_id()``
#: (``core/app/proxy/helpers.py:198``) — the TRACE id, constant across a loop,
#: and chosen there precisely because the per-request id "is bound per request
#: but written to no table". So this value tells two hops apart and does NOT
#: yet resolve to an audit row; ``audit_log``'s per-request key is
#: ``transaction_id`` (``core/app/database.py:684``), which the gateway emits
#: on no header at all.
HEADER_SHASHU_REQUEST_ID = "x-trustgate-request-id"

#: The flow's trace (``core/app/middleware/trace_context.py:150``). Same value
#: as :data:`HEADER_REQUEST_ID`; surfaced under its own name so a caller can say
#: which of the two they mean.
HEADER_TRACE_ID = "x-trustgate-trace-id"

#: Counts only (``total=N;scanned=N;not_inspected=N;blocked=N``), and only when
#: one is above zero. Nothing per-file ever rides a header.
HEADER_ATTACHMENTS = "x-trustgate-attachments"
#: Counts only (``writes=N;blocked=N;recalls=N;flagged=N``), and only when one
#: is above zero.
HEADER_MEMORY = "x-trustgate-memory"


# --------------------------------------------------------------------------- #
# Files, memory, route policy -- the three optional blocks (contract          #
# 2026-10-01). Each is present only when non-empty.                           #
# --------------------------------------------------------------------------- #
class AttachmentState(str, Enum):
    """What happened to one attached file. A closed set on the gateway.

    A value this SDK does not know arrives as :attr:`UNKNOWN`, and the wire
    string is kept on :attr:`Attachment.raw_state` -- never raised on.
    """

    SCANNED = "scanned"
    SCANNED_PARTIAL = "scanned_partial"
    NOT_INSPECTED = "not_inspected"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


_ATTACHMENT_STATES = {
    s.value: s for s in AttachmentState if s is not AttachmentState.UNKNOWN
}


@dataclass(frozen=True)
class AttachmentFinding:
    """One finding inside a file. ``detector`` and ``category`` are open sets."""

    detector: Optional[str] = None
    category: Optional[str] = None
    #: The finding's reason code, passed through raw. Never branch on it.
    code: Optional[str] = None
    severity: Optional[str] = None
    locator: Optional[str] = None


@dataclass(frozen=True)
class Attachment:
    """One attached file, as the gateway reported it. Read-only."""

    state: AttachmentState = AttachmentState.UNKNOWN
    #: The verbatim wire value of ``state``, known or not.
    raw_state: Optional[str] = None
    #: A closed reason on the gateway, passed through raw: a reason this SDK
    #: has never heard of is still just a string here.
    reason: Optional[str] = None
    filename: Optional[str] = None
    declared_type: Optional[str] = None
    sniffed_type: Optional[str] = None
    sha256: Optional[str] = None
    bytes: Optional[int] = None
    source: Optional[str] = None
    index: Optional[int] = None
    path: Optional[str] = None
    findings: Tuple[AttachmentFinding, ...] = ()


@dataclass(frozen=True)
class Attachments:
    """The ``attachments`` block, or its header counts when that is all there is."""

    total: int = 0
    scanned: int = 0
    scanned_partial: int = 0
    not_inspected: int = 0
    blocked: int = 0
    #: Empty when read off the header, which never carries per-file detail.
    items: Tuple[Attachment, ...] = ()
    #: ``"body"`` or ``"header"`` -- which placement these came from.
    carrier: str = "body"


@dataclass(frozen=True)
class MemoryItem:
    """One memory write or recall. Every field is passed through raw."""

    #: ``write`` or ``recall`` today; a new kind is still just a string.
    kind: Optional[str] = None
    state: Optional[str] = None
    reason: Optional[str] = None
    tool: Optional[str] = None
    store: Optional[str] = None
    scope: Optional[str] = None
    source: Optional[str] = None
    enforcement: Optional[str] = None
    memory_ref: Optional[str] = None
    write_ref: Optional[str] = None
    seen_before: Optional[bool] = None


@dataclass(frozen=True)
class MemoryActivity:
    """The ``memory`` block, or its header counts when that is all there is."""

    writes: int = 0
    writes_blocked: int = 0
    recalls: int = 0
    recalls_flagged: int = 0
    #: ``gateway`` / ``observed`` / ``hosted`` / ``mixed``; None off a header.
    coverage: Optional[str] = None
    items: Tuple[MemoryItem, ...] = ()
    carrier: str = "body"


@dataclass(frozen=True)
class RoutePolicy:
    """Why a route was refused for the data in the request."""

    route: Optional[str] = None
    category: Optional[str] = None
    reason: Optional[str] = None
    requested_route: Optional[str] = None
    degraded_route: Optional[str] = None


def _s(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _n(value: Any) -> int:
    # bool is an int subclass; a count of True is not a count.
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else 0
    )


def _dicts(value: Any) -> Tuple[dict, ...]:
    return (
        tuple(v for v in value if isinstance(v, dict))
        if isinstance(value, list)
        else ()
    )


def _attachment(item: dict) -> Attachment:
    raw_state = _s(item.get("state"))
    size = item.get("bytes")
    index = item.get("index")
    return Attachment(
        state=_ATTACHMENT_STATES.get(raw_state, AttachmentState.UNKNOWN),
        raw_state=raw_state,
        reason=_s(item.get("reason")),
        filename=_s(item.get("filename")),
        declared_type=_s(item.get("declared_type")),
        sniffed_type=_s(item.get("sniffed_type")),
        sha256=_s(item.get("sha256")),
        bytes=size if isinstance(size, int) and not isinstance(size, bool) else None,
        source=_s(item.get("source")),
        index=index if isinstance(index, int) and not isinstance(index, bool) else None,
        path=_s(item.get("path")),
        findings=tuple(
            AttachmentFinding(
                detector=_s(f.get("detector")),
                category=_s(f.get("category")),
                code=_s(f.get("code")),
                severity=_s(f.get("severity")),
                locator=_s(f.get("locator")),
            )
            for f in _dicts(item.get("findings"))
        ),
    )


def _attachments_from_body(block: Any) -> Optional[Attachments]:
    if not isinstance(block, dict):
        return None
    return Attachments(
        total=_n(block.get("total")),
        scanned=_n(block.get("scanned")),
        scanned_partial=_n(block.get("scanned_partial")),
        not_inspected=_n(block.get("not_inspected")),
        blocked=_n(block.get("blocked")),
        items=tuple(_attachment(i) for i in _dicts(block.get("items"))),
    )


def _memory_item(item: dict) -> MemoryItem:
    seen = item.get("seen_before")
    return MemoryItem(
        kind=_s(item.get("kind")),
        state=_s(item.get("state")),
        reason=_s(item.get("reason")),
        tool=_s(item.get("tool")),
        store=_s(item.get("store")),
        scope=_s(item.get("scope")),
        source=_s(item.get("source")),
        enforcement=_s(item.get("enforcement")),
        memory_ref=_s(item.get("memory_ref")),
        write_ref=_s(item.get("write_ref")),
        seen_before=seen if isinstance(seen, bool) else None,
    )


def _memory_from_body(block: Any) -> Optional[MemoryActivity]:
    if not isinstance(block, dict):
        return None
    return MemoryActivity(
        writes=_n(block.get("writes")),
        writes_blocked=_n(block.get("writes_blocked")),
        recalls=_n(block.get("recalls")),
        recalls_flagged=_n(block.get("recalls_flagged")),
        coverage=_s(block.get("coverage")),
        items=tuple(_memory_item(i) for i in _dicts(block.get("items"))),
    )


def _route_policy_from_body(block: Any) -> Optional[RoutePolicy]:
    if not isinstance(block, dict):
        return None
    return RoutePolicy(
        route=_s(block.get("route")),
        category=_s(block.get("category")),
        reason=_s(block.get("reason")),
        requested_route=_s(block.get("requested_route")),
        degraded_route=_s(block.get("degraded_route")),
    )


def _counts_header(value: Any) -> Optional[dict]:
    """``a=1;b=2`` -> ``{"a": 1, "b": 2}``; unknown names kept, junk dropped."""
    if not isinstance(value, str):
        return None
    out = {}
    for part in value.split(";"):
        name, _, number = part.partition("=")
        name, number = name.strip(), number.strip()
        if name and number.isascii() and number.isdigit():
            out[name] = int(number)
    return out or None


def _attachments_from_header(value: Any) -> Optional[Attachments]:
    counts = _counts_header(value)
    if counts is None:
        return None
    total = counts.get("total", 0)
    scanned = counts.get("scanned", 0)
    not_inspected = counts.get("not_inspected", 0)
    blocked = counts.get("blocked", 0)
    return Attachments(
        total=total,
        scanned=scanned,
        # The header does not carry it. The four states partition `total`, so
        # the remainder is scanned_partial -- which errs, if the header is ever
        # wrong, toward counting a file as unverified rather than as checked.
        scanned_partial=max(0, total - scanned - not_inspected - blocked),
        not_inspected=not_inspected,
        blocked=blocked,
        carrier="header",
    )


def _memory_from_header(value: Any) -> Optional[MemoryActivity]:
    counts = _counts_header(value)
    if counts is None:
        return None
    return MemoryActivity(
        writes=counts.get("writes", 0),
        writes_blocked=counts.get("blocked", 0),
        recalls=counts.get("recalls", 0),
        recalls_flagged=counts.get("flagged", 0),
        carrier="header",
    )


@dataclass(frozen=True)
class _BodyBlocks:
    attachments: Optional[Attachments]
    memory: Optional[MemoryActivity]
    route_policy: Optional[RoutePolicy]


def _body_blocks(env: dict) -> Optional[_BodyBlocks]:
    # Three membership tests, not `any(...)` over a tuple: this runs on every
    # parse, and a generator costs more than the check it wraps.
    if "attachments" not in env and "memory" not in env and "route_policy" not in env:
        return None
    return _BodyBlocks(
        _attachments_from_body(env.get("attachments")),
        _memory_from_body(env.get("memory")),
        _route_policy_from_body(env.get("route_policy")),
    )


def _header(headers: Any, name: str) -> Any:
    try:
        return headers.get(name)
    except Exception:  # noqa: BLE001 - a headers object that raises carries nothing
        return None


# --------------------------------------------------------------------------- #
# The carrier that reached the wire and not the caller                        #
# --------------------------------------------------------------------------- #
#: True once a response carrying ``x-trustgate-decision`` has arrived through a
#: transport of ours in this process. Module-level rather than per-client
#: because the two observation points are in two modules: the transport sees
#: the WIRE, this module sees what the CALLER was handed, and only the two
#: together tell the one silent failure apart from ordinary absence.
_wire_carrier_seen = False

#: One warning per process, for the same reason the tracer's is (0.14.0): a
#: warning per call floods the log of exactly the long-running service that
#: most needs to read it.
_dropped_carrier_warned = False


def note_wire_carrier(headers: Any) -> None:
    """Record that a response carried a decision on the wire.

    Called by the transports, on every response, and deliberately cheap: one
    mapping lookup and, at most once, one assignment. It reads nothing else off
    the response and never raises -- a telemetry note must not be able to break
    a request.
    """
    global _wire_carrier_seen
    if _wire_carrier_seen:
        return
    try:
        if headers.get(HEADER_DECISION):
            _wire_carrier_seen = True
    except Exception:  # noqa: BLE001 - a headers object that raises carries nothing
        return


def _conveyed_nothing(headers: Any) -> bool:
    """True when the caller handed us no headers at all, as opposed to a real
    header mapping that happened to carry no envelope.

    That distinction is the whole warning. ``ChatOpenAI`` without
    ``include_response_headers=True`` puts no ``headers`` key in
    ``response_metadata``, so the customer passes ``None``; a gateway that does
    not emit yet still gives them a full mapping with no ``x-trustgate-*`` in
    it, and that is the gateway's answer rather than a wiring mistake.
    """
    if headers is None:
        return True
    try:
        return len(headers) == 0
    except TypeError:
        return False


def _warn_if_the_carrier_was_dropped(headers: Any) -> None:
    """Say, once, that a decision this process saw arrive never reached a read.

    The condition is a CONJUNCTION and each half is load-bearing:

      * ``_wire_carrier_seen`` -- this gateway does emit. Without it the
        warning would fire on the gateway that does not emit yet, which
        ``contracts/decision-envelope.v1.md`` calls today's behaviour
        everywhere; that is the one case it must never fire on.
      * ``_conveyed_nothing`` -- the caller plumbed no carrier to read. A real
        header mapping without an envelope is the gateway's answer, not a
        mistake.

    Only ``ChatOpenAI(include_response_headers=False)`` -- and its equivalents
    in the other frameworks -- satisfies both.
    """
    global _dropped_carrier_warned
    if (
        _dropped_carrier_warned
        or not _wire_carrier_seen
        or not _conveyed_nothing(headers)
    ):
        return
    _dropped_carrier_warned = True
    logger.warning(
        "SHASHU: this gateway IS sending decisions (an x-trustgate-decision "
        "header has arrived on a response in this process), but the object "
        "handed to decision_from() carried no headers at all, so every decision "
        "reads None. With LangChain, construct the model with "
        "ChatOpenAI(..., include_response_headers=True): without it the response "
        "headers are dropped before the caller sees them, and the header is the "
        "only carrier that survives that library boundary. Reported once per "
        "process."
    )


def _coerce_decision(raw: Any) -> str:
    """A wire value reduced to a known decision, failing CLOSED.

    Mirrors the gateway's ``envelope.decision_of``. Anything this cannot
    positively recognise — an unknown string, a number, ``None`` — is a block.
    """
    if isinstance(raw, str) and raw in DECISIONS:
        return raw
    return DECISION_BLOCK


def _parse_inspection_header(value: Any) -> Optional[dict]:
    """``input=checked;output=skipped;reason=...;dlp=skipped`` -> a dict.

    ``input``, ``output`` and ``reason`` are the contract's named slots; every
    other pair is a named detector and is collected under ``detectors``, which
    is the shape the body placement uses.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    out: dict = {}
    detectors: dict = {}
    for part in value.split(";"):
        if "=" not in part:
            continue
        name, _, state = part.partition("=")
        name, state = name.strip(), state.strip()
        if name in ("input", "output", "reason"):
            out[name] = state
        elif name:
            detectors[name] = state
    if detectors:
        out["detectors"] = detectors
    return out or None


@dataclass(frozen=True)
class Decision:
    """One gateway decision, as read off a response.

    Constructed by :func:`shashu_decision`; a customer never builds one.
    """

    #: One of :data:`DECISIONS`. An unrecognised wire value arrives here as
    #: ``"block"`` — see :attr:`raw_decision` for what was actually sent.
    decision: str
    #: The verbatim wire value, whether or not it was recognised.
    raw_decision: Optional[str] = None
    #: The §3 reason code. **Never branch on it** — the vocabulary grows.
    code: Optional[str] = None
    retryable: bool = False
    #: Resolves to the stored audit record. Same value as ``x-request-id``.
    #:
    #: This is the flow's TRACE id, and it is deliberately the same on every hop
    #: of a tool loop — the gateway fills it from ``contract_record_id()``
    #: because it is the value that is actually on an audit row. To tell two
    #: hops apart use :attr:`request_id`.
    id: Optional[str] = None
    #: The per-hop request id (``x-trustgate-request-id``), or None when the
    #: gateway did not send one.
    #:
    #: **It does not resolve to an audit record**, and that is the gateway's
    #: state rather than an oversight here: the value is written to no table
    #: (``core/app/proxy/helpers.py:205``). Use it to distinguish the hops of
    #: one session; use :attr:`id` to find the record.
    request_id: Optional[str] = None
    #: The flow's trace id under its own name — the same value as :attr:`id`,
    #: named so a caller reading both is not guessing which is which.
    trace_id: Optional[str] = None
    inspection: Optional[Mapping[str, Any]] = None
    versions: Optional[Mapping[str, str]] = None
    #: Prose. Present so it can be logged, never so it can be parsed.
    message: Optional[str] = None
    retry_after_ms: Optional[int] = None
    #: Counts of what policy edited. Present only on ``allow_altered``.
    altered: Optional[Mapping[str, Any]] = None
    #: Which placements this was read from: ``("body",)``, ``("headers",)`` or
    #: both.
    carriers: Tuple[str, ...] = ()
    #: ``{field: (body_value, header_value)}`` for anything the two carriers
    #: disagreed on. Empty is the normal case.
    carrier_disagreement: Mapping[str, Any] = field(default_factory=dict)
    #: Where the file / memory / route blocks come from: a
    #: :class:`_BodyBlocks` read off the body, the raw headers when the body
    #: carried no envelope, or None when the body carried none of the three.
    #: ONE private slot rather than three public fields, and the header counts
    #: are looked up on first read rather than on every parse: a no-file
    #: response -- nearly every response -- pays one attribute for all of it.
    _blocks: Any = field(default=None, repr=False, compare=False)

    @cached_property
    def attachments(self) -> Optional[Attachments]:
        """What happened to each attached file. None when the request had none.

        Read off the body; off the ``x-trustgate-attachments`` counts when the
        body carried no envelope. ``attachments.carrier`` says which.
        """
        b = self._blocks
        if b is None:
            return None
        if isinstance(b, _BodyBlocks):
            return b.attachments
        return _attachments_from_header(_header(b, HEADER_ATTACHMENTS))

    @cached_property
    def memory(self) -> Optional[MemoryActivity]:
        """Memory writes and recalls. None when there were none. Same carrier rule."""
        b = self._blocks
        if b is None:
            return None
        if isinstance(b, _BodyBlocks):
            return b.memory
        return _memory_from_header(_header(b, HEADER_MEMORY))

    @property
    def route_policy(self) -> Optional[RoutePolicy]:
        """Why a route was refused for the data in the request. Body only."""
        b = self._blocks
        return b.route_policy if isinstance(b, _BodyBlocks) else None

    @property
    def files_unverified(self) -> int:
        """Files the model received without a complete inspection."""
        a = self.attachments
        return a.not_inspected + a.scanned_partial if a is not None else 0

    @property
    def files_blocked(self) -> int:
        a = self.attachments
        return a.blocked if a is not None else 0

    @property
    def memory_blocked(self) -> int:
        """Memory writes the gateway refused to store."""
        m = self.memory
        return m.writes_blocked if m is not None else 0

    @property
    def memory_recalls_flagged(self) -> int:
        m = self.memory
        return m.recalls_flagged if m is not None else 0

    @property
    def memory_coverage(self) -> Optional[str]:
        """``gateway`` / ``observed`` / ``hosted`` / ``mixed``, raw; None when unknown."""
        m = self.memory
        return m.coverage if m is not None else None

    @property
    def delivered(self) -> bool:
        """True when the caller is holding the provider's content."""
        return self.decision in DELIVERED_DECISIONS

    @property
    def is_block(self) -> bool:
        """Blocked on content."""
        return self.decision == DECISION_BLOCK

    @property
    def is_altered(self) -> bool:
        """Delivered, but policy edited the text. See :attr:`altered`."""
        return self.decision == DECISION_ALLOW_ALTERED

    @property
    def unverified(self) -> bool:
        """Delivered without a complete inspection (``not_checked``)."""
        return self.decision == DECISION_NOT_CHECKED


def _from_body(body: Any) -> Optional[dict]:
    """The envelope object in a body, from either placement, or None."""
    if not isinstance(body, dict):
        return None
    top = body.get(BODY_KEY)
    if isinstance(top, dict):
        return top
    err = body.get("error")
    if isinstance(err, dict):
        nested = err.get(BODY_KEY)
        if isinstance(nested, dict):
            return nested
    return None


def _from_headers(headers: Any) -> Optional[dict]:
    """An envelope-shaped dict built from the ``x-trustgate-*`` headers, or None.

    ``x-trustgate-decision`` is the marker: it is on EVERY response the gateway
    serves under the contract, and it is the one carrier that cannot be
    switched off. Without it there is nothing here to read.
    """
    try:
        get = headers.get
    except AttributeError:
        return None
    try:
        raw = get(HEADER_DECISION)
    except Exception:  # noqa: BLE001 - a headers object that raises is "absent"
        return None
    if not isinstance(raw, str) or not raw.strip():
        return None

    env: dict = {"decision": raw.strip()}
    code = get(HEADER_CODE)
    if isinstance(code, str) and code.strip():
        env["code"] = code.strip()
    record_id = get(HEADER_REQUEST_ID)
    if isinstance(record_id, str) and record_id.strip():
        env["id"] = record_id.strip()
    hop_id = get(HEADER_SHASHU_REQUEST_ID)
    if isinstance(hop_id, str) and hop_id.strip():
        env["request_id"] = hop_id.strip()
    trace = get(HEADER_TRACE_ID)
    if isinstance(trace, str) and trace.strip():
        env["trace_id"] = trace.strip()
    should_retry = get(HEADER_SHOULD_RETRY)
    if isinstance(should_retry, str):
        env["retryable"] = should_retry.strip().lower() == "true"
    inspection = _parse_inspection_header(get(HEADER_INSPECTION))
    if inspection is not None:
        env["inspection"] = inspection
    return env


#: Fields both carriers express, compared to detect a disagreement.
_SHARED_FIELDS = ("decision", "code", "id", "retryable")


def _build(
    body_env: Optional[dict], header_env: Optional[dict], headers: Any = None
) -> Optional[Decision]:
    """``headers`` is the raw mapping, read for the count headers only when the
    body carried no envelope -- the body's blocks are the richer copy, and a
    no-file response pays for nothing it does not have."""
    if body_env is None and header_env is None:
        return None

    blocks = _body_blocks(body_env) if body_env is not None else headers

    carriers = tuple(
        name
        for name, env in (("body", body_env), ("headers", header_env))
        if env is not None
    )

    # The body is the richer copy and wins. Header values fill only what the
    # body did not carry.
    merged: dict = dict(header_env or {})
    merged.update(body_env or {})

    disagreement = {}
    if body_env is not None and header_env is not None:
        for name in _SHARED_FIELDS:
            if (
                name in body_env
                and name in header_env
                and body_env[name] != header_env[name]
            ):
                disagreement[name] = (body_env[name], header_env[name])

    raw = merged.get("decision")
    retry_after_ms = merged.get("retry_after_ms")
    return Decision(
        decision=_coerce_decision(raw),
        raw_decision=raw if isinstance(raw, str) else None,
        code=merged.get("code") if isinstance(merged.get("code"), str) else None,
        retryable=bool(merged.get("retryable")),
        id=merged.get("id") if isinstance(merged.get("id"), str) else None,
        request_id=merged.get("request_id")
        if isinstance(merged.get("request_id"), str)
        else None,
        # The body carrier has no trace field of its own: `id` IS the trace id
        # (helpers.py:198). Falling back to it keeps `trace_id` answerable on a
        # body-only read rather than None-by-accident.
        trace_id=(
            merged.get("trace_id")
            if isinstance(merged.get("trace_id"), str)
            else (merged.get("id") if isinstance(merged.get("id"), str) else None)
        ),
        inspection=merged.get("inspection")
        if isinstance(merged.get("inspection"), dict)
        else None,
        versions=merged.get("versions")
        if isinstance(merged.get("versions"), dict)
        else None,
        message=merged.get("message")
        if isinstance(merged.get("message"), str)
        else None,
        retry_after_ms=retry_after_ms if isinstance(retry_after_ms, int) else None,
        altered=merged.get("altered")
        if isinstance(merged.get("altered"), dict)
        else None,
        carriers=carriers,
        carrier_disagreement=disagreement,
        _blocks=blocks,
    )


def decision_from(body: Any, headers: Any) -> Optional[Decision]:
    """The decision carried by a parsed body and a headers mapping, or None.

    Both carriers, one call, from the two plain things — a dict and a mapping.

    Our own clients call it at the one point where the headers are still in
    hand. It is PUBLIC (0.15.0) because on a path we do not own there is
    nothing else to call: through LangChain the caller holds an ``AIMessage``,
    which :func:`shashu_decision` cannot read, and the only carrier that
    survives that library boundary is the headers::

        message = llm.invoke(...)          # ChatOpenAI(include_response_headers=True)
        d = decision_from(None, message.response_metadata["headers"])
        if d is not None and d.is_altered:
            log.warning("policy edited this response")

    Either argument may be ``None``. Absence in both is ``None``, never a
    synthesised ``allow``.

    When it finds nothing AND this process has already seen a decision arrive
    on the wire, it says so once -- see
    :func:`_warn_if_the_carrier_was_dropped`. Absence still returns ``None``;
    nothing about the answer changes.
    """
    found = _build(_from_body(body), _from_headers(headers), headers)
    if found is None:
        _warn_if_the_carrier_was_dropped(headers)
    return found


def decision_from_response(response: Any) -> Optional[Decision]:
    """:func:`decision_from`, given an httpx response to read both carriers off."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - an unparseable body carries no envelope
        body = None
    return decision_from(body, getattr(response, "headers", None))


class _ResponseWithDecision(dict):
    """A gateway 200 body, carrying the decision its HEADERS also expressed.

    A plain ``dict`` cannot hold the header carrier, and the header carrier is
    the one placement that is never switched off — on a ``legacy`` account the
    body object is withheld and the headers still go. Mutating the body to add
    a ``trustgate`` key the gateway did not send would make the SDK's own
    addition indistinguishable from the gateway's, so the decision rides
    alongside instead.

    It is a ``dict`` subclass and equal to the plain body, so every existing
    call site keeps working. **It is only ever used when a decision was
    actually present** — a response carrying neither carrier is handed back as
    the plain ``dict`` it has always been.
    """

    __slots__ = ("_trustgate_decision",)
    _trustgate_decision: Optional["Decision"]


def carry_decision(body: Any, decision: Optional[Decision]) -> Any:
    """``body`` with ``decision`` attached, or ``body`` untouched when there is none."""
    if decision is None or not isinstance(body, dict):
        return body
    carried = _ResponseWithDecision(body)
    carried._trustgate_decision = decision
    return carried


def shashu_decision(obj: Any) -> Optional[Decision]:
    """The gateway's decision about a request, or ``None`` if it did not say one.

    Give it either of the two things a customer holds:

      * the dict returned by ``tg.chat.completions.create(...)``;
      * a :class:`shashu.ShashuError` caught from that call;
      * a provider SDK's own status error — ``openai.BadRequestError`` and the
        rest — which is what a customer catches when the call went through
        LangChain or a bare ``openai`` client. Both carriers are read off it:
        the parsed body under ``.body`` and the headers under
        ``.response.headers``.

    For the one shape it CANNOT read — a LangChain ``AIMessage``, which carries
    neither — use :func:`decision_from` on the message's headers.

    ``None`` means the response carried no envelope and no ``x-trustgate-*``
    headers — which is what most surfaces send today. It is not a decision, and
    it must not be treated as one::

        d = shashu_decision(result)
        if d is not None and d.is_altered:
            log.warning("policy edited this response: %s", d.altered)

    Never raises. Anything it cannot read is ``None``.
    """
    try:
        if isinstance(obj, dict):
            carried = getattr(obj, "_trustgate_decision", None)
            if isinstance(carried, Decision):
                return carried
            return _build(_from_body(obj), None)

        cached = getattr(obj, "decision", None)
        if isinstance(cached, Decision):
            return cached

        body_env = _parsed_body_envelope(obj)
        headers = getattr(getattr(obj, "response", None), "headers", None)
        return _build(body_env, _from_headers(headers), headers)
    except Exception:  # noqa: BLE001 - an inspector must not raise on its subject
        return None


#: Where an error object keeps its parsed response body. ``response_body`` is
#: OUR name, on :class:`shashu.ShashuError`. ``body`` is ``openai``'s, on
#: every ``APIStatusError`` — which is the type a customer catches when the
#: call went through LangChain, ``ChatOpenAI`` or a bare ``openai`` client, and
#: none of those ever construct one of ours.
#:
#: Reading only the first name is how a block whose envelope rode in the BODY
#: and not in the headers answered "not a block" through LangChain: the caller
#: was holding an ``openai.BadRequestError`` whose ``.body`` said
#: ``decision: "block"``, and nothing looked there. That is the asymmetry
#: :func:`is_shashu_block` documents — blocked content treated as
#: delivered — so both names are read, ours first.
_BODY_ATTRIBUTES = ("response_body", "body")


def _parsed_body_envelope(obj: Any) -> Optional[dict]:
    """The envelope in whichever attribute this error keeps its body under."""
    for attribute in _BODY_ATTRIBUTES:
        found = _from_body(getattr(obj, attribute, None))
        if found is not None:
            return found
    return None


def is_shashu_block(err: Any) -> bool:
    """True when ``err`` is Shashu blocking content. Inspects; changes nothing.

    Call it inside your own ``except``::

        try:
            resp = tg.chat.completions.create(...)
        except Exception as err:
            if is_shashu_block(err):
                ...        # our policy stopped this
            raise

    It patches nothing, wraps nothing and replaces nothing — run-time patching
    is deprecated (0.13.0) and this is the replacement for the one thing it
    gave a customer that they could not otherwise get.

    **It FAILS CLOSED, and that is the opposite direction to
    :func:`shashu.exceptions._error_for_response`. Both are correct, because
    they are answering different questions:**

      * ``_error_for_response`` decides whether to REPLACE the provider's own
        error with a Shashu type. Turning a genuine provider 400 into a fake
        block would break ``except`` clauses a customer already has, so it needs
        a positive signal to act and fails OPEN as to block-ness — silence
        leaves the provider's error alone.
      * ``is_shashu_block`` is called on an error the customer already holds
        and replaces nothing. The cost of a wrong answer is asymmetric: calling
        a block "not a block" sends blocked content down a path that assumes it
        was delivered, while calling a non-block a block costs one unnecessary
        trip through a review branch. So a Shashu block signal we cannot
        fully parse — an unrecognised ``decision``, an unrecognised ``code`` —
        answers True.

    **There is no copy of the block-code list here, deliberately.** ``code`` is
    a growing vocabulary; block-ness is carried by ``decision`` and by nothing
    else, so a new code needs no edit in any SDK.
    """
    try:
        found = shashu_decision(err)
        if found is not None:
            return found.is_block

        # No envelope: the legacy encodings, which are what most surfaces send
        # today. Both are positive signals; anything else is not a block.
        from shashu.exceptions import ShashuContentFilterError

        if isinstance(err, ShashuContentFilterError):
            return True

        for attribute in _BODY_ATTRIBUTES:
            body = getattr(err, attribute, None)
            if not isinstance(body, dict):
                continue
            # `openai` unwraps the envelope: its `.body` IS the contents of the
            # response's `error` object, so the marker can be at either depth.
            for candidate in (body, body.get("error")):
                if (
                    isinstance(candidate, dict)
                    and candidate.get("type") == "content_filter"
                ):
                    return True
            choices = body.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                if choices[0].get("finish_reason") == "content_filter":
                    return True
    except Exception:  # noqa: BLE001 - a predicate on someone's error must not raise
        return False
    return False


def reset_carrier_state_for_tests() -> None:
    """Clear both once-per-process flags. Test seam, and named as one.

    The flags exist to make the warning once-per-PROCESS, and a pytest run is
    one process for the whole suite -- so without this an earlier test would
    decide a later one's outcome.
    """
    global _wire_carrier_seen, _dropped_carrier_warned
    _wire_carrier_seen = False
    _dropped_carrier_warned = False


__all__ = [
    "BODY_KEY",
    "DECISIONS",
    "DECISION_ALLOW",
    "DECISION_ALLOW_ALTERED",
    "DECISION_BLOCK",
    "DECISION_FAIL",
    "DECISION_NOT_CHECKED",
    "DECISION_REFUSE",
    "DELIVERED_DECISIONS",
    "HEADER_ATTACHMENTS",
    "HEADER_CODE",
    "HEADER_DECISION",
    "HEADER_INSPECTION",
    "HEADER_MEMORY",
    "HEADER_REQUEST_ID",
    "HEADER_TRACE_ID",
    "HEADER_SHASHU_REQUEST_ID",
    "HEADER_SHOULD_RETRY",
    "Attachment",
    "AttachmentFinding",
    "AttachmentState",
    "Attachments",
    "Decision",
    "MemoryActivity",
    "MemoryItem",
    "RoutePolicy",
    "carry_decision",
    "decision_from",
    "decision_from_response",
    "is_shashu_block",
    "note_wire_carrier",
    "shashu_decision",
]
