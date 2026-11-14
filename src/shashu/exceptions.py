"""
Shashu SDK exception hierarchy.

Every shape named below is a verbatim capture from a running gateway, taken with
``sdks/e2e/capture_error_contract.py`` in the trustgate-ai repo. That harness is
the source of truth for this module; a claim that cannot be reproduced with it
does not belong here. The previous version of this docstring was derived from an
investigation write-up and got three things wrong — see CHANGELOG 0.10.0.

    401  -> ShashuAuthenticationError      type="invalid_request_error"
    400  -> ShashuBadRequestError          type="ProviderInvalidRequestError"
    400  -> ShashuContextWindowExceeded    type="context_window_exceeded"
    400  -> ShashuContentFilterError       type="content_filter"
    429  -> ShashuRateLimitError           see "The two 429s" below
    403  -> ShashuPermissionError
              └─ ShashuPolicyViolation      (every 403; concrete back-compat type)
                   └─ MemoryWriteBlocked       (a 403 whose decision refused a memory write)
    404  -> ShashuError                    type="ProviderModelNotFoundError"
    502/503/504 -> ShashuProviderError
    2xx + finish_reason="content_filter" -> ShashuContentFilterError

**A security block has two encodings and ONE exception type.** The gateway
serialises the same block either as 200 + ``finish_reason "content_filter"``
(``compatible`` / legacy) or as 400 + ``error.type "content_filter"``
(``explicit``, the default at contract ``2026-09-01``). Which one a caller sees
is chosen by a request header or an account default, so the two must not raise
different types — see :class:`ShashuContentFilterError`.

**`error.type` is a discriminator on exactly one value.** Every OTHER 4xx the
gateway raises itself carries ``"invalid_request_error"`` — a 401, a 403 and a
422 are identical in that field — and under contract ``2026-09-01`` a refusal
carries ``authentication_error`` / ``permission_error`` / ``rate_limit_error``
by status, which restates the status rather than refining it. The two values
worth branching on are ``content_filter`` and ``context_window_exceeded``, both
on a 400, and both are read below. Everything else is dispatched on the status:
see :func:`_dispatch_code` for what ``error.code`` actually holds and why it is
not the discriminator this module once called it.

**A 401 is not always about your key.** The gateway's own auth failure sends
``type="invalid_request_error"`` with ``message`` either
``"Invalid TrustGate API Key"`` or ``"Not authenticated"`` (the latter with a
``WWW-Authenticate: Bearer`` header). A 401 carrying
``type="authentication_error"`` and a message prefixed
``"TrustGate Provider Error: "`` is a **pass-through**: the gateway's own stored
provider credential was rejected upstream. Your ``tg_sk_`` key is fine and
rotating it changes nothing — a gateway operator has to fix the provider secret.
The same is true of 403 (``ProviderPermissionError``), 404, 429 and the 5xx
family. This module used to attribute ``authentication_error`` to the gateway's
own 401, which pointed every reader at the wrong credential.

**The two 429s.** They are different responses and only one is retryable:

  * the token bucket sends ``Retry-After`` and nests its structured detail at
    ``error.details.error`` — ``type="rate_limit_exceeded"``, ``scope``,
    ``retry_after_seconds`` and the readable ``message``. The OUTER
    ``error.message`` on that body is the literal string ``"error"``, so this
    module reads the inner one.
  * the identical-request breaker sends **no** ``Retry-After``, no ``details``,
    and puts ``"Infinite Loop Detected"`` at ``error.message``. Retrying it
    re-trips the breaker and refreshes its window — see ``shashu.retry``.

**Budget-vs-policy is NOT detectable.** It used to be guessed by matching
``/budget/i`` against the message. That is gone (0.10.0): a message is prose, it
gets reworded, and it is not a contract. ``ShashuBudgetExceededError`` is
still exported so existing ``except`` clauses import, but nothing raises it —
every 403 is a ``ShashuPolicyViolation``. Catch ``ShashuPermissionError``
to cover both. It will be raised again if and when the gateway ships a real
discriminator (ticket TRUSTGATE-403-DISCRIMINATOR).

Pillar/severity are NOT in caller-facing bodies (they live in the audit log) and
are intentionally absent here.
"""

from __future__ import annotations

import email.utils
import json
from typing import Any, Optional

#: The gateway stamps this on the message of every error it passes through from
#: an upstream provider, whatever the status. Captured on 400/404 with the
#: harness; the gateway builds it in one place (``proxy/processor.py``) for the
#: whole provider-error family.
_PROVIDER_ERROR_PREFIX = "TrustGate Provider Error:"


class ShashuError(Exception):
    """Base for all Shashu SDK errors.

    Attributes:
        status_code: HTTP status of the gateway response (None for non-HTTP errors).
        type: ``error.type`` from the response body, when present.
        code: ``error.code`` from the response body, when present.
        param: ``error.param`` from the response body, when present.
        response_body: the parsed response body (dict) for debugging.
        decision: the gateway's decision envelope (:class:`shashu.Decision`)
            when the response carried one, else ``None``. ``None`` is the
            normal case today — most surfaces send no envelope and no
            ``x-trustgate-*`` headers, and that must keep behaving exactly as
            it did. Read it with :func:`shashu.shashu_decision`.
    """

    #: Populated by :func:`_error_for_response`, which is the one place both
    #: carriers are still readable. Declared here so ``err.decision`` always
    #: resolves, on every subclass, whether or not one was sent.
    decision: Any = None

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        type: Optional[str] = None,
        code: Optional[str] = None,
        param: Optional[str] = None,
        response_body: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.type = type
        self.code = code
        self.param = param
        self.response_body = response_body

    @property
    def route_policy(self) -> Any:
        """The decision's :class:`shashu.RoutePolicy`, or None.

        Set when a route was refused for the data in the request
        (``code == "route_data_policy"``), so the app can say which route is not
        approved for which category without parsing the message.
        """
        return getattr(self.decision, "route_policy", None)


class ShashuConfigError(ShashuError):
    """The SDK was asked to instrument a process it cannot address.

    Raised at patch time, never per-request, and only for configuration the
    caller can fix. It carries no ``status_code``: nothing was sent.

    SHASHU is self-hosted, so there is no address the SDK could fall back to
    — a fallback would send the operator's prompts to a host they never named.
    Resolution is: explicit ``base_url`` argument, then the environment, then
    this error. The message names the environment variable and the argument;
    it deliberately suggests no hostname.
    """


class ShashuAuthenticationError(ShashuError):
    """401 — an authentication failure. NOT necessarily yours.

    Two different producers land here and they need opposite fixes:

    * the **gateway's own** agent-key check — missing, unknown, deactivated or
      rotated ``tg_sk_`` key. ``type="invalid_request_error"``, message
      ``"Invalid TrustGate API Key"`` or ``"Not authenticated"``. Fix: your key.
    * a **provider pass-through** — the gateway's stored provider credential was
      rejected upstream. ``type="authentication_error"``, message prefixed
      ``"TrustGate Provider Error: "``. Your key is fine; rotating it changes
      nothing. Fix: a gateway operator replaces the provider secret.

    ``is_provider_passthrough`` tells them apart.
    """

    @property
    def is_provider_passthrough(self) -> bool:
        """True when the upstream provider rejected the gateway's credential.

        Reads ``error.type``, the one field the gateway populates differently
        for pass-throughs. Falls back to the message prefix the gateway stamps
        on every pass-through when the body carried no type.
        """
        if self.type == "authentication_error":
            return True
        return str(self).startswith(_PROVIDER_ERROR_PREFIX)


class ShashuBadRequestError(ShashuError):
    """400 — malformed request (``invalid_request_error``)."""


class ShashuContextWindowExceeded(ShashuBadRequestError):
    """400 — prompt exceeded the model context window (``context_window_exceeded``)."""


class ShashuRateLimitError(ShashuError):
    """429 — rate limited. ``scope`` and ``retry_after_seconds`` populated when available.

    Covers both the gateway token-bucket limiter (``type="rate_limit_exceeded"``,
    carries ``scope`` + ``retry_after_seconds``) and provider pass-through
    (``type="rate_limit_error"``).
    """

    def __init__(
        self,
        message: str,
        *,
        scope: Optional[str] = None,
        retry_after_seconds: Optional[float] = None,
        **kw: Any,
    ) -> None:
        super().__init__(message, **kw)
        self.scope = scope
        self.retry_after_seconds = retry_after_seconds


class ShashuPermissionError(ShashuError):
    """403 — request denied by an organization control (base for budget/policy)."""


class ShashuBudgetExceededError(ShashuPermissionError):
    """403 — the agent's monthly budget is exhausted.

    **Never raised today.** It used to be raised when ``/budget/i`` matched the
    403 message, which is guessing from prose: it misfired on any policy denial
    whose wording mentioned a budget, and missed a real budget denial the moment
    someone reworded the message. The gateway sends no discriminator — every 403
    carries an identical ``{type: "invalid_request_error", code: "403"}``
    envelope — so the honest answer is that this cannot be detected.

    Kept exported so existing ``except ShashuBudgetExceededError`` clauses
    still import. Catch :class:`ShashuPermissionError` to cover budget and
    policy together. This class becomes reachable again if the gateway ships a
    real discriminator (ticket TRUSTGATE-403-DISCRIMINATOR,
    https://github.com/aisquad001/trustgate-ai/issues/736).
    """


class ShashuPolicyViolation(ShashuPermissionError):
    """403 — request blocked by a security/DLP/governance policy.

    Pre-existing class, preserved at the same import path and now rooted in the
    typed hierarchy so existing ``except ShashuPolicyViolation`` catches keep
    working. The original positional ``(message, status_code=403)`` signature is
    retained for backward compatibility.
    """

    def __init__(
        self,
        message: str,
        status_code: int = 403,
        *,
        type: Optional[str] = None,
        code: Optional[str] = None,
        param: Optional[str] = None,
        response_body: Any = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            type=type,
            code=code,
            param=param,
            response_body=response_body,
        )


class MemoryWriteBlocked(ShashuPolicyViolation):
    """403 -- the gateway refused to store a memory write.

    A :class:`ShashuPolicyViolation`, so every existing ``except`` for that
    type still catches it. Raised when the decision's ``memory`` block reports a
    blocked write; which write, and why, is on :attr:`memory`. The type is
    chosen from that block, never from a copy of the ``code`` or reason
    vocabulary.
    """

    @property
    def memory(self) -> Any:
        """The decision's :class:`shashu.MemoryActivity`."""
        return getattr(self.decision, "memory", None)


class ShashuProviderError(ShashuError):
    """502/503/504 — upstream LLM provider error surfaced by the gateway.

    ``error.type`` on these is the gateway's own provider-error class name
    (``ProviderServerError``, ``ProviderConnectionError``,
    ``ProviderTimeoutError``, …). There is no ``"provider_error"`` type; this
    module used to claim there was.

    The gateway already retries providers (3 attempts, backoff+jitter, circuit
    breakers), so this means the gateway exhausted its own retries — SDK-level
    retries on 5xx are OFF by default (see shashu.retry, Phase 3).
    """


class ShashuContentFilterError(ShashuError):
    """The gateway blocked the content. ONE type, both encodings.

    A security block reaches the caller in one of two shapes, and which one
    depends on a request header (``TrustGate-Block-Encoding``) or an account
    default the caller may not control:

      * ``compatible`` / legacy — **HTTP 200**, ``finish_reason
        "content_filter"``. :attr:`finish_reason` is that string;
        ``status_code`` is 200.
      * ``explicit`` (the default at contract ``2026-09-01``) — **HTTP 400**,
        ``error.type "content_filter"`` and ``error.code`` naming the finding
        (``jailbreak``, ``dlp``, ``pii_output``, ``secret``,
        ``prompt_injection``). :attr:`finish_reason` is ``None``; ``code``
        carries the finding.

    They are the same event, so they raise the same type. Splitting them would
    mean a caller's ``except ShashuContentFilterError`` silently stopped
    working on the day an operator moved the account default — a client-side
    break with no client-side change, which is the failure the gateway's own
    versioning exists to prevent. Callers that must tell the encodings apart
    read ``status_code`` or :attr:`finish_reason`.
    """

    def __init__(
        self,
        message: str,
        *,
        response_body: Any,
        finish_reason: Optional[str] = None,
        **kw: Any,
    ) -> None:
        super().__init__(message, response_body=response_body, **kw)
        #: ``"content_filter"`` on the 200 encoding; ``None`` on the 400 one,
        #: where there is no ``choices`` array to carry a finish reason.
        self.finish_reason = finish_reason


# ---------------------------------------------------------------------------
# Dispatch helpers — shared by the sync and async clients (single source of truth)
# ---------------------------------------------------------------------------

# httpx is imported lazily inside the helpers so this module stays import-light
# and usable without httpx for pure exception handling.


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Parse a Retry-After header (integer seconds or HTTP-date) to seconds, or None."""
    if not value:
        return None
    value = value.strip()
    try:
        return float(int(value))
    except (ValueError, TypeError):
        pass
    try:
        import datetime as _dt

        dt = email.utils.parsedate_to_datetime(value)
        if dt is not None:
            now = _dt.datetime.now(dt.tzinfo) if dt.tzinfo else _dt.datetime.now()
            return max(0.0, (dt - now).total_seconds())
    except (TypeError, ValueError, IndexError):
        pass
    return None


def _rate_limit_detail(err: dict) -> dict:
    """The token bucket's structured detail, at ``error.details.error``.

    ``RateLimitException`` hands FastAPI a **dict** detail and the gateway's
    HTTPException handler repackages any dict detail under ``error.details`` —
    so ``scope``, ``retry_after_seconds`` and the readable ``message`` are two
    levels down, not siblings of ``error.message``. Reading them off ``error``
    directly (what this SDK did before 0.10.0) yields None for both.

    Returns ``{}`` for the identical-request breaker, which carries no
    ``details`` at all.
    """
    details = err.get("details")
    if not isinstance(details, dict):
        return {}
    inner = details.get("error")
    return inner if isinstance(inner, dict) else {}


def gateway_retry_after(response: Any) -> Optional[float]:
    """Seconds the gateway asked the caller to wait, or None if it did not ask.

    **None is a decision, not a missing value.** The gateway names a retry time
    when it is throttling you and stays silent when the refusal will not clear
    on its own — see :mod:`shashu.retry`, which uses exactly this to decide
    whether a 429 may be retried at all.

    Header first: ``Retry-After`` is present on every token-bucket rejection and
    costs nothing to read. The body's ``error.details.error.retry_after_seconds``
    is the same number and is consulted only as a fallback, guarded because a
    body may be unread or unparseable at this point.
    """
    from_header = _parse_retry_after(
        getattr(response, "headers", {}).get("retry-after")
    )
    if from_header is not None:
        return from_header
    try:
        body = response.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    if not isinstance(err, dict):
        return None
    value = _rate_limit_detail(err).get("retry_after_seconds")
    return float(value) if isinstance(value, (int, float)) else None


def _with_decision(error: ShashuError, decision: Any) -> ShashuError:
    """Attach the gateway's decision to an error, if the response carried one.

    ``None`` is left alone rather than written, so an error from a response
    with no envelope is indistinguishable from one raised before this feature
    existed.
    """
    if decision is not None:
        error.decision = decision
    return error


def _error_envelope(response: Any) -> tuple[dict, dict, str]:
    """Return (body, error_obj, message) parsed from a gateway error response."""
    try:
        body = response.json()
    except (json.JSONDecodeError, ValueError, TypeError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    raw_err = body.get("error")
    err: dict[Any, Any] = raw_err if isinstance(raw_err, dict) else {}
    raw_msg = err.get("message")
    body_msg = body.get("message")
    message = (
        raw_msg
        if isinstance(raw_msg, str)
        else body_msg
        if isinstance(body_msg, str)
        else f"SHASHU error (HTTP {getattr(response, 'status_code', '???')})"
    )
    return body, err, message


#: ``error.code`` values that are the HTTP status restated, rather than a
#: reason. Exactly three ASCII digits in the range the gateway may emit — see
#: :func:`_dispatch_code` for why the shape is checked this precisely.
_HTTP_SHAPED_CODE_RANGE = range(100, 600)


def _dispatch_code(code: Any, status: int) -> int:
    """The status this response should be dispatched on.

    **What ``error.code`` actually holds**, measured against the gateway on
    2026-09-07 — it is one of four things, and only the second is a status:

      1. a §3 **reason code**: ``jailbreak``, ``dlp``, ``pii_output``,
         ``secret``, ``prompt_injection``, ``egress_denied``, ``tool_policy``,
         ``retrieval_policy``, ``agent_depth_exceeded``, ``plan_limit``,
         ``feature_disabled``, ``quota_exceeded``, ``inspector_timeout``,
         ``upstream_error``, ``internal_error``, ``auth_missing``,
         ``auth_invalid``, ``auth_expired``, ``auth_revoked``. Sent on every
         path served under contract version ``2026-09-01`` or later;
      2. the **HTTP status as a string** — ``"401"``, ``"403"``, ``"429"``.
         Still live, and still the DEFAULT: an account that has set no
         ``TrustGate-Version`` header and no account default is served
         ``legacy``, and every refusal the gateway's ``HTTPException`` handler
         renders carries ``str(status_code)`` whatever the version;
      3. the literal ``"invalid_request"``, on a schema-invalid body on the
         LLM wire — neither a reason nor a status;
      4. **absent** — the 500 crash handler sends ``error`` as a bare string,
         and the Anthropic-shaped envelope on ``/v1/messages`` drops the field.

    The preference for ``error.code`` is kept because of (2), not because it
    discriminates: wherever it is HTTP-shaped it *equals* the transport status,
    so honouring it is a compatibility affordance for the legacy encoding
    rather than a second source of truth. Everything else falls back to the
    transport status, which is what routes cases (1), (3) and (4).

    The shape check is deliberately stricter than ``int()``. ``int()`` accepts
    ``"4_0_3"`` (PEP 515 separators), ``" 403 "`` and ``"+403"``, so a reason
    code that merely *looked* numeric would be dispatched as an HTTP status —
    a block silently answered as somebody else's status. Requiring exactly
    three digits in 100-599 makes "an unrecognised code falls back" a property
    of this function rather than an accident of what ``int()`` happens to
    reject.
    """
    if not isinstance(code, str):
        # An int would already be a status; the gateway never sends one, and
        # accepting it would re-open the coercion hole from the other side.
        return status
    # No `.strip()`, deliberately. The gateway sends `"403"`, never `" 403 "`,
    # and falling back to the transport status is always safe — it IS the real
    # status. Accepting padded or signed forms would widen the coercion hole
    # this guard exists to close, in exchange for tolerating a body no gateway
    # sends.
    if len(code) != 3 or not code.isascii() or not code.isdigit():
        return status
    value = int(code)
    return value if value in _HTTP_SHAPED_CODE_RANGE else status


def raise_for_shashu_response(response: Any) -> None:
    """Raise the appropriate ShashuError for a non-2xx gateway response.

    No-op for 2xx (use :func:`raise_if_content_filtered` for the 200 block path).
    """
    error = _error_for_response(response)
    if error is not None:
        raise error


def _error_for_response(response: Any) -> Optional[ShashuError]:
    """The ShashuError this response deserves, or None for a 2xx.

    Split out of :func:`raise_for_shashu_response` so the dispatch table
    below exists exactly once: :func:`shashu_refusal_for_response` needs the
    *object* rather than the raise, because on a patched provider client the
    exception is handed back to the provider SDK to throw rather than thrown
    here.

    **This function FAILS OPEN as to block-ness, deliberately, and that is the
    opposite direction to :func:`shashu.decision.is_shashu_block`. Both
    are correct because they answer different questions.** This one decides
    whether to REPLACE the provider's own error with a Shashu type: turning a
    genuine provider 400 into a fake block would break ``except`` clauses a
    customer already has, so it needs a positive signal (a 403, or a 400 whose
    ``error.type`` is ``content_filter``) before it acts, and anything
    unreadable stays the provider's error. ``is_shashu_block`` is called on
    an error the customer already holds, replaces nothing, and therefore fails
    CLOSED — an unparseable Shashu block signal answers True there. See the
    docstring on that function for the full argument.
    """
    status = response.status_code
    if status < 400:
        return None

    body, err, message = _error_envelope(response)
    etype = err.get("type")
    code = err.get("code")
    param = err.get("param")
    common: dict[str, Any] = {
        "status_code": status,
        "type": etype,
        "code": code,
        "param": param,
        "response_body": body,
    }

    # `error.code` is a §3 REASON on the contract versions and the HTTP status
    # as a string on legacy; see `_dispatch_code`, which honours it only in the
    # second shape and otherwise dispatches on the transport status.
    kind = _dispatch_code(code, status)
    # Read ONCE, here, because this is the last point at which both carriers
    # are in hand: the caller holds an exception, not a response, and the
    # x-trustgate-* headers do not survive to it any other way.
    from shashu.decision import decision_from

    decision = decision_from(body, getattr(response, "headers", None))

    if kind == 401:
        return _with_decision(ShashuAuthenticationError(message, **common), decision)

    if kind == 429:
        # The structured detail is at error.details.error, not on error. The
        # OUTER message on a token-bucket rejection is the literal string
        # "error", so the readable one comes from the detail too.
        detail = _rate_limit_detail(err)
        retry_after = detail.get("retry_after_seconds")
        if retry_after is None:
            retry_after = _parse_retry_after(response.headers.get("retry-after"))
        return _with_decision(
            ShashuRateLimitError(
                detail.get("message") or message,
                scope=detail.get("scope"),
                retry_after_seconds=retry_after,
                **common,
            ),
            decision,
        )

    if kind == 403:
        # One type for every 403. Budget-vs-policy was guessed from the message
        # text until 0.10.0; the gateway sends nothing to tell them apart, so the
        # guess is gone rather than dressed up. See ShashuBudgetExceededError.
        # A refused memory write is the one 403 with its own type, and it is
        # read off the decision's memory block rather than off `code`.
        policy_type = (
            MemoryWriteBlocked
            if decision is not None and decision.memory_blocked > 0
            else ShashuPolicyViolation
        )
        return _with_decision(
            policy_type(
                message,
                status_code=status,
                type=etype,
                code=code,
                param=param,
                response_body=body,
            ),
            decision,
        )

    if kind == 400:
        if etype == "context_window_exceeded":
            return _with_decision(
                ShashuContextWindowExceeded(message, **common), decision
            )
        if etype == "content_filter":
            # A security block under the `explicit` encoding — the SAME event
            # as the 200 + finish_reason shape, on a different serialisation.
            # It was raised as ShashuBadRequestError, which told every
            # caller their request was malformed and sent the well-behaved
            # ones off to fix a payload that was never the problem.
            # `error.code` names the finding (`jailbreak`, `dlp`, ...) and is
            # carried through on `.code`.
            return _with_decision(
                ShashuContentFilterError(message, finish_reason=None, **common),
                decision,
            )
        return _with_decision(ShashuBadRequestError(message, **common), decision)

    if kind in (502, 503, 504):
        return _with_decision(ShashuProviderError(message, **common), decision)

    # Any other non-2xx (404, 409, 422, 5xx not covered above, …) → base error.
    return _with_decision(ShashuError(message, **common), decision)


#: The two decisions the gateway makes about a request that a patched PROVIDER
#: client must surface as a Shashu type rather than as the provider's own
#: error. Deliberately narrower than :func:`raise_for_shashu_response`: on
#: that path the caller is holding an ``openai``/``anthropic`` client and still
#: expects ``except openai.RateLimitError`` to work, so only Shashu's own
#: refusals are re-typed.
def shashu_refusal_for_response(response: Any) -> Optional[ShashuError]:
    """The Shashu exception for a gateway REFUSAL, or None if this is not one.

    A refusal is one of exactly two responses:

      * **403** — an access decision (model allow-list, budget, tool, loop
        guardrail) → :class:`ShashuPolicyViolation`;
      * **400 with ``error.type "content_filter"``** — a security block under
        the ``explicit`` encoding → :class:`ShashuContentFilterError`.

    Everything else returns None so the provider SDK raises its own error: a
    genuine 400 stays ``openai.BadRequestError``, a 429 stays
    ``openai.RateLimitError``, a provider 500 stays ``openai.InternalServerError``.
    Widening this to every status would silently break every ``except``
    clause a caller already has around a patched client.

    **Fails CLOSED in the direction that matters.** Anything unreadable — a
    body that is not JSON, an object with no ``error``, a response-like thing
    with no ``.json()`` — returns None and leaves the provider's error alone.
    Reporting a malformed request as a block is the mistake this function must
    not make; it needs a positive signal to act.
    """
    try:
        status = response.status_code
        if status == 403:
            return _error_for_response(response)
        if status == 400:
            _, err, _ = _error_envelope(response)
            if err.get("type") == "content_filter":
                return _error_for_response(response)
    except Exception:  # noqa: BLE001 - any failure means "not a refusal"
        return None
    return None


def raise_if_content_filtered(body: Any, *, decision: Any = None) -> None:
    """Raise ShashuContentFilterError if a 200 body was content-filtered.

    ``decision`` is the envelope the caller already read off the response, so
    the exception carries it too; ``None`` (no envelope was sent) leaves
    ``.decision`` at its class default and changes nothing.
    """
    if not isinstance(body, dict):
        return
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return
    first = choices[0]
    finish_reason = first.get("finish_reason") if isinstance(first, dict) else None
    if finish_reason == "content_filter":
        raise _with_decision(
            ShashuContentFilterError(
                "Response was blocked by the gateway content filter "
                "(finish_reason='content_filter').",
                response_body=body,
                finish_reason=finish_reason,
                # The 200 encoding arrived at HTTP 200; say so, as the class
                # docstring promises and the Node, Java and .NET SDKs do.
                status_code=200,
            ),
            decision,
        )
