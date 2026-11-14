"""
Multi-model run-time patching for the Shashu gateway. DEPRECATED since
0.13.0; still supported, scheduled for removal in a future major.

DEPRECATED, and why
-------------------
Everything public in this module rebinds attributes on another company's
library inside the customer's process: openai.OpenAI.__init__,
anthropic.Anthropic.__init__, Messages.create, _make_status_error. Enterprise
security review rejects that shape - the audited artefact is no longer the
library the customer installed, and nothing at the import site says so.

The replacement already exists and is not new code: shashu.Shashu /
shashu.AsyncShashu, an injected client the caller constructs and passes
around explicitly. It is the shape the Java and .NET SDKs ship, and the one
this SDK now leads with in README.md. Nothing here changes behaviour: every
entry point below does exactly what it did, and only adds a DeprecationWarning
naming the version, the reason and the replacement.

All headers are lowercase. patch_all() runs the OpenAI, Anthropic, and Google
Gemini patches sequentially. workflow_step drives Gantt chart bars in the Agent
Intelligence dashboard.

Auth, and where your provider key goes
--------------------------------------
The patches send Authorization: Bearer <tg_sk_...> — the credential the gateway
authenticates the AGENT with — and add no provider auth header of their own.

Your provider key still reaches the gateway. Both provider SDKs build their own
auth header at REQUEST time from the api_key= you passed to the constructor,
downstream of default_headers and extra_headers, which is everything a patch
here can reach. So an anthropic client sends x-api-key: <your Anthropic key>
alongside our Bearer, on every call. Measured on the wire, not inferred:
tests/test_provider_credential_transit.py.

The gateway does not use it and does not keep it. It resolves the upstream
provider key from its own configuration (the provider record, a DB secret, or a
well-known env var) and builds the upstream request's headers from scratch, so
the key that authenticates to Anthropic or OpenAI is the operator's, not the
caller's. On the gateway side, as of 2026-09-07, nothing reads the inbound
x-api-key header at all: the audit row has no headers column, and the one place
that copies the whole inbound header set keeps only x-trustlog-* keys, each
through a redactor whose deny-list covers x-api-key and authorization.

KNOWN DEFECT, patch_openai only. openai builds "Authorization" (capital A) from
api_key= and merges our lowercase "authorization" into a plain dict, so BOTH
survive and both go out. An ASGI server lowercases them and hands the gateway
the FIRST — your OpenAI key — so a caller who passes a real OpenAI key gets 401
on every request. Passing your Shashu key as api_key= makes the two lines
identical and works. Reported 2026-09-07; fixing it changes the wire, so it is
not folded in here. openai 3.19.1 and later merge default_headers
case-insensitively, so our "authorization" replaces theirs and only the
Shashu key goes out; the defect remains on earlier openai releases.

User-Agent is set to trustgate-python/0.4.0 via context.build_shashu_headers().

Configuration is not optional. There is no default gateway address: an unset
one raises ShashuConfigError rather than resolving to a vendor host (see
shashu._config). TRUSTGATE_DISABLE=1 makes every entry point here a no-op.
Each successful patch emits ONE INFO line naming what was rebound and the
address it now points at - never a credential, never a header value - so an
operator can see from the log what a runtime patch touched.

Both transports here also carry the retrieval joiner (shashu._joiner): a
`declare_retrieval()` call made anywhere in the request's context is attached
to the next outgoing request body as `trustgate_metadata.rag_context`. With no
declaration carried the joiner returns on a single ContextVar read and the
bytes on the wire are unchanged.
"""

import logging
import sys
import warnings
from typing import Any

import httpx

from shashu._config import (
    ANTHROPIC_BASE_URL_ENV,
    ANTHROPIC_BASE_URL_ENV_LEGACY,
    BASE_URL_ENV,
    BASE_URL_ENV_LEGACY,
    is_disabled,
    require_base_url,
)
from shashu._credential import reject_key_only
from shashu._joiner import join_retrieval
from shashu._transport import _AsyncShashuTransport, _ShashuTransport
from shashu.context import build_shashu_headers
from shashu.exceptions import shashu_refusal_for_response

logger = logging.getLogger(__name__)

# Provider auth headers this SDK never ADDS, and strips if a caller passes one
# through default_headers / extra_headers. It cannot strip the one the provider
# SDK builds at request time from api_key= — see the module docstring.
_PROVIDER_AUTH_HEADERS = frozenset(
    k.lower()
    for k in (
        "x-api-key",
        "x-goog-api-key",
        "api-key",
    )
)


def _shashu_headers_only(
    trustgate_headers: dict[str, str], existing: dict[str, str] | None
) -> dict[str, str]:
    """Merge Shashu headers with existing, stripping any provider auth headers.

    Reaches only the headers a caller passed in. The provider SDK's own
    api_key= header is constructed later, on the request, and is out of scope
    here by construction — the module docstring says where it ends up.
    """
    existing = existing or {}
    merged = {**trustgate_headers, **dict(existing)}
    return {k: v for k, v in merged.items() if k.lower() not in _PROVIDER_AUTH_HEADERS}


#: The release that deprecated every public entry point in this module.
#: Named in the warning text so a customer reading a log line knows which
#: upgrade introduced it without going to the changelog.
DEPRECATED_IN = "0.13.0"

#: One sentence, and the same one everywhere: the module docstring, the four
#: warnings, README.md and the changelog. A reason that is phrased differently
#: in each place reads as four different objections.
DEPRECATION_REASON = (
    "it rewires another library at run time, which enterprise security review rejects"
)


def _warn_deprecated(entry_point: str) -> None:
    """Emit the one DeprecationWarning for a patch entry point.

    ``stacklevel=3`` puts the warning on the CALLER's line - warnings.warn, this
    helper, the patch function, the customer - which is what makes Python's
    default filter show it at all: DeprecationWarning is ignored everywhere
    except ``__main__``, and the module the filter matches is the one the
    stacklevel resolves to. Reported against this module it would be invisible
    to exactly the person who has to act on it.

    Raised BEFORE the TRUSTGATE_DISABLE check on purpose. The call site is
    deprecated whether or not the patch it asks for is currently switched off,
    and a warning that appears in one environment and not another is a warning a
    team finds at upgrade time instead of now. It is a warning, not an
    exception: TRUSTGATE_DISABLE=1 still raises nothing.
    """
    warnings.warn(
        f"shashu.{entry_point}() is deprecated since {DEPRECATED_IN} because "
        f"{DEPRECATION_REASON}. Use the direct client instead: "
        "shashu.Shashu(base_url=..., api_key=...) (or AsyncShashu), "
        "which routes and instruments explicitly and patches nothing. "
        f"{entry_point}() keeps working exactly as before and is scheduled for "
        "removal in a future major release.",
        DeprecationWarning,
        stacklevel=3,
    )


def _log_patched(patched: list[tuple[str, str | None]]) -> None:
    """Emit the one startup line naming what was rebound and where it points.

    Only symbol names and the resolved address - both already known to anyone
    who can read the log - so this can never carry a key or a header value.
    """
    if not patched:
        return
    detail = ", ".join(
        f"{target} -> {url}" if url else f"{target} (headers only)"
        for target, url in patched
    )
    logger.info("SHASHU SDK patched %s", detail)


# ---------------------------------------------------------------------------
# Where a refusal is turned into a Shashu exception, and why not in the
# transport.
#
# Before 0.12.0 the transports below raised ShashuPolicyViolation on a 403,
# and NO CALLER EVER SAW IT. Both provider SDKs wrap the whole transport call:
#
#     try:
#         response = self._client.send(request, ...)
#     except Exception as err:
#         raise APIConnectionError(request=request) from err
#
# so anything raised from `handle_request` reaches the customer as
# `openai.APIConnectionError` / `anthropic.APIConnectionError` — a policy block
# reported as a connectivity failure, which is also the one error class those
# SDKs RETRY by default: three identical blocked requests and three audit rows
# before the caller is told anything. Measured in-process on 2026-09-07 against
# openai 1.109.1 and anthropic 0.125.0.
#
# It was worse than mis-typed. `_raise_if_403` read `response.content` on a
# response the provider SDK had not read yet, so it died with
# `httpx.ResponseNotRead` BEFORE it could raise: the caller caught
# `APIConnectionError` whose `__cause__` was that read error, and
# ShashuPolicyViolation was never constructed on the patched path at all.
#
# The conversion now happens at `_make_status_error` — the one method both
# providers funnel every non-2xx through, AFTER the body has been read and
# AFTER retry classification, and outside the `except Exception` that swallowed
# the old raise. See `_install_refusal_hook`.
# ---------------------------------------------------------------------------


# The two plain-`httpx` transports moved to `shashu._transport` in 0.14.0 so
# the DIRECT client can mount them without importing this module. They are
# re-exported here unchanged: this file is deprecated and the recommended path
# must not depend on it, but the retrieval-bus suite imports both names from
# here and `_TRANSPORTS` below is keyed on them.


# ---------------------------------------------------------------------------
# Two httpx distributions, and why the client we build has to match the one the
# provider was compiled against.
#
# `anthropic` 1.0.0 moved off `httpx` onto `httpx2` — a SEPARATE distribution
# with the same API and disjoint classes. Its constructor isinstance-checks the
# `http_client` argument, so handing it the `httpx.Client` built above raises
# before the client exists at all:
#
#     TypeError: Invalid `http_client` argument; `httpx.Client` is from the
#     `httpx` package, but this SDK uses `httpx2`. Use `httpx2.Client` instead.
#
# Measured 2026-09-07 by constructing a client under each release in a clean
# venv: anthropic 0.125.0 is the highest that takes an `httpx.Client`, 1.0.0 the
# lowest that refuses one. `openai` 3.0.0 also depends on `httpx2`, but its
# client still ACCEPTS an `httpx.Client` — verified on openai 3.8.0 end to end,
# our transport in use and `rag_context` on the wire — so `patch_openai` never
# had this exposure and needs no version gate either way.
#
# The flavour is read off the provider's own `DefaultHttpxClient`, a public
# export of both SDKs whose base class IS the client class the SDK checks
# against. Reading it there rather than from a version comparison means this
# cannot drift from what the constructor will actually accept: the day a
# provider switches again, the base changes with it and so does what we build.
# ---------------------------------------------------------------------------

# Keyed by httpx distribution name; `httpx` maps to the two classes above so the
# common path builds nothing and stays identical to what it was.
_TRANSPORTS: dict[str, tuple[type, type]] = {
    "httpx": (_ShashuTransport, _AsyncShashuTransport),
}


def _provider_httpx(provider: Any) -> Any:
    """The httpx distribution ``provider``'s client type-checks ``http_client`` against.

    Falls back to the ``httpx`` this SDK imports when the provider exports no
    ``DefaultHttpxClient`` — that is the pre-0.26 shape of both SDKs, which is
    also httpx-1 only, so the fallback is the right answer there rather than a
    guess.
    """
    default = getattr(provider, "DefaultHttpxClient", None)
    for base in getattr(default, "__mro__", ())[1:]:
        module = sys.modules.get(base.__module__.split(".")[0])
        if module is not None and hasattr(module, "HTTPTransport"):
            return module
    return httpx


def _transports_for(httpx_mod: Any) -> tuple[type, type]:
    """The (sync, async) joining transports for one httpx distribution, cached.

    Subclassing is deferred to first use because the second distribution is only
    importable when a provider that needs it is installed.
    """
    name = httpx_mod.__name__
    cached = _TRANSPORTS.get(name)
    if cached is not None:
        return cached

    class _Sync(httpx_mod.HTTPTransport):  # type: ignore[misc, name-defined]
        def handle_request(self, request: Any) -> Any:
            join_retrieval(request)
            return super().handle_request(request)

    class _Async(httpx_mod.AsyncHTTPTransport):  # type: ignore[misc, name-defined]
        async def handle_async_request(self, request: Any) -> Any:
            join_retrieval(request)
            return await super().handle_async_request(request)

    _Sync.__name__ = _Sync.__qualname__ = f"_ShashuTransport[{name}]"
    _Async.__name__ = _Async.__qualname__ = f"_AsyncShashuTransport[{name}]"
    _TRANSPORTS[name] = (_Sync, _Async)
    return _Sync, _Async


def _joining_client(provider: Any, *, is_async: bool = False) -> Any:
    """An http client carrying the retrieval joiner, in ``provider``'s httpx flavour.

    One client per patched construction, and only the one asked for: building
    both and discarding one would leak an unclosed connection pool on every
    client a customer creates.
    """
    httpx_mod = _provider_httpx(provider)
    sync_transport, async_transport = _transports_for(httpx_mod)
    if is_async:
        return httpx_mod.AsyncClient(transport=async_transport())
    return httpx_mod.Client(transport=sync_transport())


def _install_refusal_hook(*clients: Any) -> None:
    """Make a gateway refusal reach the caller as a Shashu exception.

    Rebinds ``_make_status_error`` on each provider client class. That method is
    the single funnel every non-2xx passes through on every endpoint, sync and
    async, streaming and not — it is handed the already-read response and asked
    to RETURN the exception the SDK will raise, so returning a Shashu type
    puts it in the caller's ``except`` clause instead of the provider's.

    Only Shashu's own two refusals are re-typed (403, and 400 with
    ``error.type "content_filter"``); every other status keeps the provider's
    error, so an ``except openai.RateLimitError`` a caller already has still
    works. See :func:`shashu.exceptions.shashu_refusal_for_response`.

    A provider release that renames the method is survivable: the hook is not
    installed, one DEBUG line says so, and the caller is back to the provider's
    own error rather than a crash.
    """
    for client in clients:
        original = getattr(client, "_make_status_error", None)
        if original is None:
            logger.debug(
                "SHASHU: %s has no _make_status_error; refusals will surface "
                "as the provider's own error type",
                getattr(client, "__name__", client),
            )
            continue

        def _patched(
            self: Any,
            err_msg: str,
            *,
            body: Any,
            response: Any,
            _original: Any = original,
        ) -> Any:
            refusal = shashu_refusal_for_response(response)
            if refusal is not None:
                return refusal
            return _original(self, err_msg, body=body, response=response)

        client._make_status_error = _patched  # type: ignore[method-assign]


def _apply_openai_patch(
    base_url: str | None,
    workflow_step: str | None,
    entry_point: str,
) -> list[tuple[str, str | None]]:
    """Rebind openai.OpenAI.__init__; return what was patched for the log line."""
    import openai

    gateway_url = require_base_url(base_url, entry_point=entry_point)
    if not gateway_url.endswith("/v1"):
        gateway_url = f"{gateway_url}/v1"

    # build_shashu_headers returns lowercase keys (gateway requirement). We add
    # no provider auth header; openai still builds its own from api_key= later.
    trustgate_headers = build_shashu_headers(workflow_step=workflow_step)

    _original_init = openai.OpenAI.__init__

    def _patched_init(
        self: Any,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        kwargs["base_url"] = gateway_url
        existing = kwargs.get("default_headers") or {}
        kwargs["default_headers"] = _shashu_headers_only(trustgate_headers, existing)
        # Carries the retrieval joiner. Response classification is NOT here —
        # see the note above _ShashuTransport.
        if kwargs.get("http_client") is None:
            kwargs["http_client"] = _joining_client(openai)
        _original_init(self, *args, **kwargs)

    openai.OpenAI.__init__ = _patched_init  # type: ignore[method-assign]
    # Only the sync client is routed at the gateway, so only the sync client's
    # refusals are re-typed. Hooking AsyncOpenAI too would re-type errors from
    # requests that never went through Shashu.
    _install_refusal_hook(openai.OpenAI)
    return [("openai.OpenAI", gateway_url)]


def patch_openai(
    base_url: str | None = None,
    workflow_step: str | None = None,
    token_provider: object | None = None,
) -> None:
    """
    Intercept openai.OpenAI so that requests use the Shashu gateway and
    include lowercase x-trustgate-* headers in default_headers.

    .. deprecated:: 0.13.0
       It rewires another library at run time, which enterprise security review
       rejects. Use ``shashu.Shashu`` / ``shashu.AsyncShashu``.
       Behaviour is unchanged; removal is scheduled for a future major.

    Args:
        base_url: Shashu gateway base URL. Required - pass it here or set
                  TRUSTGATE_BASE_URL. There is no default; an unset address
                  raises ShashuConfigError.
        workflow_step: x-trustgate-workflow-step for every request; key for
                       Gantt chart bars in the Agent Intelligence dashboard.
                       In n8n, step can also be auto-set from N8N_NODE_ID/N8N_NODE_NAME.

    Raises:
        ShashuConfigError: no address resolved from the argument or the
            environment.
    """
    reject_key_only("patch_openai", token_provider)
    _warn_deprecated("patch_openai")
    if is_disabled():
        return
    _log_patched(_apply_openai_patch(base_url, workflow_step, "patch_openai()"))


def _apply_anthropic_patch(
    base_url: str | None,
    workflow_step: str | None,
    entry_point: str,
) -> list[tuple[str, str | None]]:
    """Rebind the Anthropic client and create() paths; return what was patched.

    Returns an empty list when the anthropic package is not installed - the
    dependency is optional, so its absence is not a configuration error and is
    decided BEFORE the address is required.
    """
    try:
        import anthropic
    except ImportError:
        return []  # optional: anthropic not installed
    try:
        from anthropic.resources.messages import Messages, AsyncMessages
    except ImportError:
        Messages = AsyncMessages = None  # type: ignore[assignment,misc]
    try:
        from anthropic.resources.completions import Completions, AsyncCompletions
    except ImportError:
        Completions = AsyncCompletions = None  # type: ignore[assignment,misc]

    gateway_url = require_base_url(
        base_url,
        entry_point=entry_point,
        env_vars=(
            ANTHROPIC_BASE_URL_ENV,
            ANTHROPIC_BASE_URL_ENV_LEGACY,
            BASE_URL_ENV,
            BASE_URL_ENV_LEGACY,
        ),
    )

    _workflow_step = workflow_step
    trustgate_headers = build_shashu_headers(workflow_step=_workflow_step)
    patched: list[tuple[str, str | None]] = []

    # Patch client __init__: set base_url and merge Shashu headers. No provider
    # auth header is added here; anthropic builds x-api-key from api_key= later.
    _orig_sync = anthropic.Anthropic.__init__
    _orig_async = anthropic.AsyncAnthropic.__init__

    def _patched_sync_init(
        self: Any,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        kwargs["base_url"] = gateway_url
        existing = kwargs.get("default_headers") or {}
        kwargs["default_headers"] = _shashu_headers_only(trustgate_headers, existing)
        if kwargs.get("http_client") is None:
            kwargs["http_client"] = _joining_client(anthropic)
        _orig_sync(self, *args, **kwargs)

    def _patched_async_init(
        self: Any,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        kwargs["base_url"] = gateway_url
        existing = kwargs.get("default_headers") or {}
        kwargs["default_headers"] = _shashu_headers_only(trustgate_headers, existing)
        if kwargs.get("http_client") is None:
            kwargs["http_client"] = _joining_client(anthropic, is_async=True)
        _orig_async(self, *args, **kwargs)

    anthropic.Anthropic.__init__ = _patched_sync_init  # type: ignore[method-assign]
    anthropic.AsyncAnthropic.__init__ = _patched_async_init  # type: ignore[method-assign]
    _install_refusal_hook(anthropic.Anthropic, anthropic.AsyncAnthropic)
    patched.append(("anthropic.Anthropic", gateway_url))
    patched.append(("anthropic.AsyncAnthropic", gateway_url))

    def _inject_extra_headers(kwargs: dict, workflow_step: str | None) -> None:
        """Merge x-trustgate-* into extra_headers; strip a caller-supplied provider auth header.

        Does not — and cannot — remove the x-api-key anthropic builds from
        api_key= at request time. See the module docstring.
        """
        headers = build_shashu_headers(workflow_step=workflow_step)
        extra = kwargs.get("extra_headers") or {}
        kwargs["extra_headers"] = _shashu_headers_only(headers, extra)

    # Intercept Messages.create (sync + async). extra_headers apply to the same request
    # used for both non-streaming and streaming, so headers are sent for streams too.
    if Messages is not None and AsyncMessages is not None:
        _orig_messages_create = Messages.create
        _orig_async_messages_create = AsyncMessages.create

        def _patched_messages_create(self: Any, *args: Any, **kwargs: Any) -> Any:
            _inject_extra_headers(kwargs, _workflow_step)
            return _orig_messages_create(self, *args, **kwargs)

        async def _patched_async_messages_create(
            self: Any, *args: Any, **kwargs: Any
        ) -> Any:
            _inject_extra_headers(kwargs, _workflow_step)
            return await _orig_async_messages_create(self, *args, **kwargs)

        Messages.create = _patched_messages_create  # type: ignore[method-assign]
        AsyncMessages.create = _patched_async_messages_create  # type: ignore[method-assign]
        patched.append(("anthropic.resources.messages.Messages.create", None))
        patched.append(("anthropic.resources.messages.AsyncMessages.create", None))

    # Intercept Completions.create (sync + async) for legacy Text Completions API.
    if Completions is not None and AsyncCompletions is not None:
        _orig_completions_create = Completions.create
        _orig_async_completions_create = AsyncCompletions.create

        def _patched_completions_create(self: Any, *args: Any, **kwargs: Any) -> Any:
            _inject_extra_headers(kwargs, _workflow_step)
            return _orig_completions_create(self, *args, **kwargs)

        async def _patched_async_completions_create(
            self: Any, *args: Any, **kwargs: Any
        ) -> Any:
            _inject_extra_headers(kwargs, _workflow_step)
            return await _orig_async_completions_create(self, *args, **kwargs)

        Completions.create = _patched_completions_create  # type: ignore[method-assign]
        AsyncCompletions.create = _patched_async_completions_create  # type: ignore[method-assign]
        patched.append(("anthropic.resources.completions.Completions.create", None))
        patched.append(
            ("anthropic.resources.completions.AsyncCompletions.create", None)
        )

    return patched


def patch_anthropic(
    base_url: str | None = None,
    workflow_step: str | None = None,
    token_provider: object | None = None,
) -> None:
    """
    Patch anthropic.Anthropic (and AsyncAnthropic) and intercept
    Messages.create and Completions.create to inject lowercase x-trustgate-*
    headers. Headers apply to both non-streaming and streaming requests.

    .. deprecated:: 0.13.0
       It rewires another library at run time, which enterprise security review
       rejects. Use ``shashu.Shashu`` / ``shashu.AsyncShashu``.
       Behaviour is unchanged; removal is scheduled for a future major.

    Auth: we send Authorization: Bearer <tg_sk_...> and add no provider auth
    header. Your Anthropic key still travels — anthropic builds x-api-key from
    api_key= at request time, downstream of everything this patch can reach —
    but the gateway neither authenticates with it nor records it; it uses its
    own configured provider key upstream. The module docstring has the full
    account and the measurement behind it.

    Args:
        base_url: Shashu gateway base URL. Required - pass it here or set
                  TRUSTGATE_ANTHROPIC_BASE_URL / TRUSTGATE_BASE_URL. There is
                  no default; an unset address raises ShashuConfigError.
        workflow_step: x-trustgate-workflow-step; drives Gantt chart bars in
                       the Agent Intelligence dashboard.

    Raises:
        ShashuConfigError: no address resolved from the argument or the
            environment. Not raised when the anthropic package is absent -
            that stays a no-op, as before.
    """
    reject_key_only("patch_anthropic", token_provider)
    _warn_deprecated("patch_anthropic")
    if is_disabled():
        return
    _log_patched(_apply_anthropic_patch(base_url, workflow_step, "patch_anthropic()"))


def patch_all(
    base_url: str | None = None,
    workflow_step: str | None = None,
    token_provider: object | None = None,
) -> None:
    """
    Run the OpenAI, Anthropic, and Google Gemini patches sequentially, then emit
    ONE line naming everything that was patched. All patches inject lowercase
    x-trustgate-* headers; workflow_step drives Gantt chart bars in the Agent
    Intelligence dashboard.

    .. deprecated:: 0.13.0
       It rewires another library at run time, which enterprise security review
       rejects. Use ``shashu.Shashu`` / ``shashu.AsyncShashu``.
       Behaviour is unchanged; removal is scheduled for a future major.

    Args:
        base_url: Shashu gateway base URL. Required - pass it here or set
                  TRUSTGATE_BASE_URL.
        workflow_step: x-trustgate-workflow-step for every request.

    Raises:
        ShashuConfigError: no address resolved from the argument or the
            environment. OpenAI is patched first, so nothing after it is
            patched when it raises.
    """
    reject_key_only("patch_all", token_provider)
    _warn_deprecated("patch_all")
    if is_disabled():
        return

    from shashu.gemini import _apply_google_generativeai_patch

    patched = _apply_openai_patch(base_url, workflow_step, "patch_all()")
    patched += _apply_anthropic_patch(base_url, workflow_step, "patch_all()")
    patched += _apply_google_generativeai_patch(base_url, workflow_step)
    _log_patched(patched)
