"""
Conservative client-side retry policy for the Shashu SDK.

The gateway already retries upstream providers (3 attempts, exponential backoff
+ jitter, per-provider circuit breakers, honoring provider Retry-After). So the
SDK deliberately does NOT retry provider 5xx by default — stacking SDK retries on
top of the gateway's would amplify load during an incident.

**A status code is not a retry signal.** The gateway returns 429 for two
unrelated reasons and only one of them clears on its own:

  * the **token bucket** (tenant/agent RPS, tenant TPM) sends ``Retry-After``
    and ``error.details.error.retry_after_seconds``. It is telling you when to
    come back. Retryable, at that time.
  * the **identical-request breaker** — the same request body repeated inside
    one trace id — sends **no** ``Retry-After`` and no structured detail.
    Retrying is worse than useless: the counter is incremented by the retry and
    its 60-second window is refreshed from the last hit, so a client that
    retries holds itself in the block it is trying to escape.

So the rule this module enforces is: **retry a refusal only when the gateway
named a time to come back.** No ``Retry-After`` and no
``retry_after_seconds`` means the gateway is not inviting a retry, whatever the
status says — see :func:`shashu.exceptions.gateway_retry_after`.

That also declines to retry a provider rate-limit passed through from upstream,
which carries no retry time either. Deliberate, and consistent with the 5xx
default above: by the time a provider error reaches you the gateway has already
spent its own three attempts on it.

By default the SDK retries:

  * transport failures **before any request byte is sent** (connect refused,
    DNS, TLS handshake, connect timeout), and
  * HTTP 429 **that carries a retry time**, honoring it.

A dropped connection after the request has left is raised to the caller, not
retried — the gateway may already have run the call.

401 / 400 / 403 / 404, a 429 with no retry time, and 200-with-``content_filter``
are never retried — they are decisions, not transient failures.

Pass ``retry_policy=RetryPolicy(...)`` to a client to customize, or
``retry_policy=None`` to disable retries entirely.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Tuple

import httpx

from shashu.exceptions import gateway_retry_after


def _truthy_header(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def gateway_says_busy_retry(response: httpx.Response) -> bool:
    """True when the gateway invited a retry on a busy 429 or 503.

    Invitation is ``x-should-retry: true`` and/or a ``Retry-After`` (or body
    ``retry_after_seconds``). Other statuses are never busy-retries. This is
    independent of the one-shot ``pass_expired`` retry in
    :mod:`shashu._credential`: that path only sees HTTP 401 with that code,
    so the two cannot stack.
    """
    if response.status_code not in (429, 503):
        return False
    if _truthy_header(response.headers.get("x-should-retry")):
        return True
    return gateway_retry_after(response) is not None


# Transport errors that mean the request never left this process.
_UNSENT_TRANSPORT: Tuple[type[BaseException], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
)


@dataclass
class RetryPolicy:
    """Conservative retry configuration. Defaults: connection errors + 429 only."""

    max_retries: int = 2
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 30.0
    retry_on_connection_errors: bool = True
    retry_on_429: bool = True
    # Off by default — the gateway already retries provider 5xx. A 503 that
    # carries a busy invitation is retried separately (see
    # :meth:`should_retry_response`).
    retry_on_5xx: bool = False
    # Hard exclusions — never retry these, even if a flag above would allow it.
    never_retry_status: Tuple[int, ...] = (400, 401, 403, 404)
    # If True, ignore the Retry-After header on 429/503 and use exponential backoff.
    ignore_retry_after: bool = False
    # Extra wait as a fraction of the chosen delay (0–20% by default).
    jitter_fraction: float = 0.2

    def should_retry_status(self, status: int) -> bool:
        """Whether an HTTP status is retryable under this policy.

        Status-level gate ONLY. It cannot see whether the gateway marked this
        particular refusal permanent, so it is not the whole decision — the
        retry loop calls :meth:`should_retry_response`. Kept public and
        unchanged in meaning for callers that already override it.
        """
        if status in self.never_retry_status:
            return False
        if status == 429:
            return self.retry_on_429
        if status == 503:
            return True
        if 500 <= status <= 599:
            return self.retry_on_5xx
        return False

    def should_retry_response(self, response: httpx.Response) -> bool:
        """Whether this specific response may be retried.

        Busy 429/503: only when the gateway invited the retry. Other 5xx: only
        when ``retry_on_5xx`` is on. A 429 with no invitation is the
        identical-request breaker — retrying it refreshes the window.
        """
        status = response.status_code
        if status in self.never_retry_status:
            return False
        if status in (429, 503):
            if status == 429 and not self.retry_on_429:
                return False
            return gateway_says_busy_retry(response)
        if not self.should_retry_status(status):
            return False
        return True

    def _exponential(self, attempt: int) -> float:
        return min(self.backoff_max_seconds, self.backoff_base_seconds * (2**attempt))

    def _with_jitter(self, seconds: float) -> float:
        capped = min(self.backoff_max_seconds, seconds)
        if self.jitter_fraction <= 0:
            return capped
        return min(
            self.backoff_max_seconds,
            capped * (1.0 + random.random() * self.jitter_fraction),
        )

    def delay_for(self, attempt: int, response: Optional[httpx.Response]) -> float:
        """Seconds to wait before the next attempt (``attempt`` is 0-indexed).

        On a busy 429/503 with ``Retry-After`` (and ``ignore_retry_after``
        False), honors that value plus jitter, capped at
        ``backoff_max_seconds``. Otherwise exponential backoff with jitter.
        """
        if (
            response is not None
            and response.status_code in (429, 503)
            and not self.ignore_retry_after
        ):
            retry_after = gateway_retry_after(response)
            if retry_after is not None:
                return self._with_jitter(retry_after)
        return self._with_jitter(self._exponential(attempt))


class _UseDefault:
    """Sentinel type — distinguishes 'arg not passed' from explicit None."""


# Constructors default ``retry_policy`` to this sentinel so callers can pass
# ``retry_policy=None`` to disable retries while omission yields the default policy.
USE_DEFAULT_POLICY = _UseDefault()


def resolve_policy(retry_policy: object) -> Optional[RetryPolicy]:
    """Resolve a constructor's ``retry_policy`` argument to a policy or None."""
    if isinstance(retry_policy, _UseDefault):
        return RetryPolicy()
    return retry_policy  # type: ignore[return-value]  # RetryPolicy | None


def execute_with_retry_sync(
    send: Callable[[], httpx.Response],
    policy: Optional[RetryPolicy],
    sleep: Optional[Callable[[float], None]] = None,
) -> httpx.Response:
    """Run ``send`` with retries per ``policy``; returns the final response.

    Retry decisions are made on raw status/connection errors BEFORE typed-exception
    dispatch, so the caller still maps the final response to the exception hierarchy.
    """
    if policy is None:
        return send()
    _sleep = sleep or time.sleep
    attempt = 0
    while True:
        try:
            response = send()
        except _UNSENT_TRANSPORT:
            if policy.retry_on_connection_errors and attempt < policy.max_retries:
                _sleep(policy.delay_for(attempt, None))
                attempt += 1
                continue
            raise
        if attempt < policy.max_retries and policy.should_retry_response(response):
            _sleep(policy.delay_for(attempt, response))
            attempt += 1
            continue
        return response


async def execute_with_retry_async(
    send: Callable[[], Awaitable[httpx.Response]],
    policy: Optional[RetryPolicy],
    sleep: Optional[Callable[[float], Awaitable[None]]] = None,
) -> httpx.Response:
    """Async counterpart of :func:`execute_with_retry_sync` (shared decision logic)."""
    if policy is None:
        return await send()
    _sleep = sleep or asyncio.sleep
    attempt = 0
    while True:
        try:
            response = await send()
        except _UNSENT_TRANSPORT:
            if policy.retry_on_connection_errors and attempt < policy.max_retries:
                await _sleep(policy.delay_for(attempt, None))
                attempt += 1
                continue
            raise
        if attempt < policy.max_retries and policy.should_retry_response(response):
            await _sleep(policy.delay_for(attempt, response))
            attempt += 1
            continue
        return response
