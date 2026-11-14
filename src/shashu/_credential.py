"""SHASHU key vs cloud-pass credentials.

The SDK never talks to Entra, Google or AWS. A ``token_provider`` callable
returns the current pass; this module caches it, refreshes it 60 seconds
before ``exp``, and retries a request ONCE -- after fetching a new pass --
when the gateway refuses the pass as expired.

The gateway names every pass refusal with a fixed ``error.code`` (one of
:data:`PASS_CODES`) on an HTTP 401, beside its own sentence. Only
``pass_expired`` is worth a retry: a fresh pass fixes it. Every other code is
raised as :class:`~shashu.exceptions.ShashuAuthenticationError` carrying
``.code`` and the gateway's message unchanged. A 401 with no such code (an
older gateway) is never retried.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import threading
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from shashu._config import env_api_key
from shashu.exceptions import ShashuConfigError

TokenProvider = Callable[[], str | Awaitable[str]]

BOTH_OR_NEITHER = "Give either a SHASHU key or a token provider, not both."
KEY_ONLY_FOR_NOW = (
    "{name} is key only for now: pass a SHASHU key, not a token provider."
)
REFRESH_SKEW_SECONDS = 60

#: The gateway's pass refusal codes (``contracts/sdk-surface.v1.md``, "Signing
#: in with a cloud pass — the six refusal codes"). Arrive in ``error.code`` on
#: an HTTP 401, on the legacy body and every contract version.
PASS_PROVIDER_NOT_SET_UP = "pass_provider_not_set_up"
PASS_NOT_LICENSED = "pass_not_licensed"
PASS_EXPIRED = "pass_expired"
PASS_WRONG_AUDIENCE = "pass_wrong_audience"
PASS_WRONG_ISSUER = "pass_wrong_issuer"
PASS_UNKNOWN_AGENT = "pass_unknown_agent"
PASS_CODES = (
    PASS_PROVIDER_NOT_SET_UP,
    PASS_NOT_LICENSED,
    PASS_EXPIRED,
    PASS_WRONG_AUDIENCE,
    PASS_WRONG_ISSUER,
    PASS_UNKNOWN_AGENT,
)
#: The one refusal a fresh pass fixes.
RETRY_CODES = frozenset({PASS_EXPIRED})


def reject_key_only(name: str, token_provider: Any) -> None:
    if token_provider is not None:
        raise ShashuConfigError(KEY_ONLY_FOR_NOW.format(name=name))


def jwt_exp_unverified(token: str) -> int | None:
    """Read ``exp`` from a JWT payload without verifying the signature."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1]
    pad = "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + pad))
    except Exception:
        return None
    if not isinstance(data, dict) or "exp" not in data:
        return None
    try:
        return int(data["exp"])
    except (TypeError, ValueError):
        return None


def _code_from_body(body: Any) -> str | None:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("code"), str):
            return err["code"]
    return None


def pass_refusal_code(response: httpx.Response) -> str | None:
    """The gateway's pass refusal code on a 401 (one of PASS_CODES), else None."""
    if response.status_code != 401:
        return None
    try:
        if not getattr(response, "is_stream_consumed", True):
            response.read()
        code = _code_from_body(response.json())
    except Exception:
        return None
    return code if code in PASS_CODES else None


def should_retry_pass_refused(
    *,
    uses_provider: bool,
    status_code: int,
    code: str | None,
    bytes_delivered: bool,
) -> bool:
    """Retry once only for an expired pass, in pass mode, before any byte."""
    if not uses_provider or bytes_delivered or status_code != 401:
        return False
    return code in RETRY_CODES


class CredentialResolver:
    """Resolve the Bearer credential for one client.

    Key mode (``uses_provider`` False): ``get()`` returns the static key with
    no JWT work. Pass mode: cache until ``exp - 60s``; no ``exp`` means every
    call hits the provider. One lock so concurrent callers share a refresh.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        token_provider: TokenProvider | None = None,
        require_one: bool = False,
    ) -> None:
        env_key = env_api_key()
        has_key_arg = api_key is not None
        has_provider = token_provider is not None
        if has_key_arg and has_provider:
            raise ShashuConfigError(BOTH_OR_NEITHER)
        if has_provider and env_key and not has_key_arg:
            raise ShashuConfigError(BOTH_OR_NEITHER)
        if require_one and not has_provider and not has_key_arg and not env_key:
            raise ShashuConfigError(BOTH_OR_NEITHER)
        self._provider = token_provider
        self._static = None if has_provider else (api_key if has_key_arg else env_key)
        self._cached: str | None = None
        self._lock = threading.Lock()
        self._alock: asyncio.Lock | None = None

    @property
    def uses_provider(self) -> bool:
        return self._provider is not None

    def get(self) -> str | None:
        if self._provider is None:
            return self._static
        with self._lock:
            if self._cached is not None and not self._needs_refresh(self._cached):
                return self._cached
            token = self._provider()
            if inspect.isawaitable(token):
                raise ShashuConfigError(
                    "token_provider returned an awaitable; use AsyncShashu "
                    "for an async token provider."
                )
            self._cached = str(token)
            return self._cached

    async def aget(self) -> str | None:
        if self._provider is None:
            return self._static
        if self._alock is None:
            self._alock = asyncio.Lock()
        async with self._alock:
            if self._cached is not None and not self._needs_refresh(self._cached):
                return self._cached
            token = self._provider()
            if inspect.isawaitable(token):
                token = await token
            self._cached = str(token)
            return self._cached

    def invalidate(self) -> None:
        with self._lock:
            self._cached = None

    def _needs_refresh(self, token: str) -> bool:
        exp = jwt_exp_unverified(token)
        if exp is None:
            return True
        import time

        return time.time() >= (exp - REFRESH_SKEW_SECONDS)


def apply_bearer(headers: dict[str, str], token: str | None) -> dict[str, str]:
    if token:
        headers["authorization"] = f"Bearer {token}"
    return headers


class _CredentialTransport(httpx.BaseTransport):
    """Set the pass per request; retry once, with a new pass, on ``pass_expired``."""

    def __init__(
        self, inner: httpx.BaseTransport, resolver: CredentialResolver
    ) -> None:
        self._inner = inner
        self._resolver = resolver

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        token = self._resolver.get()
        if token:
            request.headers["authorization"] = f"Bearer {token}"
        response = self._inner.handle_request(request)
        if not self._resolver.uses_provider:
            return response
        if not should_retry_pass_refused(
            uses_provider=True,
            status_code=response.status_code,
            code=pass_refusal_code(response),
            bytes_delivered=False,
        ):
            return response
        response.close()
        self._resolver.invalidate()
        token = self._resolver.get()
        if token:
            request.headers["authorization"] = f"Bearer {token}"
        return self._inner.handle_request(request)


class _AsyncCredentialTransport(httpx.AsyncBaseTransport):
    def __init__(
        self, inner: httpx.AsyncBaseTransport, resolver: CredentialResolver
    ) -> None:
        self._inner = inner
        self._resolver = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        token = await self._resolver.aget()
        if token:
            request.headers["authorization"] = f"Bearer {token}"
        response = await self._inner.handle_async_request(request)
        if not self._resolver.uses_provider:
            return response
        if not should_retry_pass_refused(
            uses_provider=True,
            status_code=response.status_code,
            code=pass_refusal_code(response),
            bytes_delivered=False,
        ):
            return response
        await response.aclose()
        self._resolver.invalidate()
        token = await self._resolver.aget()
        if token:
            request.headers["authorization"] = f"Bearer {token}"
        return await self._inner.handle_async_request(request)


def wrap_transport(
    inner: httpx.BaseTransport, resolver: CredentialResolver
) -> httpx.BaseTransport:
    if not resolver.uses_provider:
        return inner
    return _CredentialTransport(inner, resolver)


def wrap_async_transport(
    inner: httpx.AsyncBaseTransport, resolver: CredentialResolver
) -> httpx.AsyncBaseTransport:
    if not resolver.uses_provider:
        return inner
    return _AsyncCredentialTransport(inner, resolver)


def retry_sync_response(
    response: httpx.Response,
    resolver: CredentialResolver,
    send_again: Callable[[], httpx.Response],
    *,
    bytes_delivered: bool = False,
) -> httpx.Response:
    if not should_retry_pass_refused(
        uses_provider=resolver.uses_provider,
        status_code=response.status_code,
        code=pass_refusal_code(response),
        bytes_delivered=bytes_delivered,
    ):
        return response
    resolver.invalidate()
    return send_again()


async def retry_async_response(
    response: httpx.Response,
    resolver: CredentialResolver,
    send_again: Callable[[], Awaitable[httpx.Response]],
    *,
    bytes_delivered: bool = False,
) -> httpx.Response:
    if not should_retry_pass_refused(
        uses_provider=resolver.uses_provider,
        status_code=response.status_code,
        code=pass_refusal_code(response),
        bytes_delivered=bytes_delivered,
    ):
        return response
    resolver.invalidate()
    return await send_again()
