"""
Shashu support for Google Gemini (google.generativeai / google-generativeai).

Provides patch_google_generativeai() to inject x-trustgate-* headers so the
gateway can track Google LLM calls; uses context.build_shashu_headers()
for Shadow AI detection (local_script, n8n, etc.).

patch_google_generativeai() is DEPRECATED since 0.13.0, for the same reason as
the rest of shashu.patch: it rewires another library at run time, which
enterprise security review rejects. It is unchanged and still supported;
removal is scheduled for a future major. ShashuGeminiClient below is NOT
deprecated - it is a direct client that patches nothing, and it is the
replacement for Gemini traffic you route through the gateway.

Unlike the OpenAI and Anthropic patches, this one is useful with no gateway
address at all: header injection for Shadow AI detection works against Google's
own endpoint. So the address is OPTIONAL here and no address means "headers
only" - it never means "fall back to a vendor host". Routing is applied only
when the caller named an address explicitly, exactly as before.
"""

from __future__ import annotations

import json
import os
from typing import Any

from shashu._config import (
    BASE_URL_ENV,
    BASE_URL_ENV_LEGACY,
    GEMINI_BASE_URL_ENV,
    GEMINI_BASE_URL_ENV_LEGACY,
    is_disabled,
    optional_base_url,
)
from shashu._credential import (
    CredentialResolver,
    TokenProvider,
    reject_key_only,
    retry_sync_response,
)
from shashu.context import build_shashu_headers
from shashu.exceptions import ShashuPolicyViolation


def _apply_google_generativeai_patch(
    base_url: str | None,
    workflow_step: str | None,
) -> list[tuple[str, str | None]]:
    """Patch the Gemini clients; return what was patched for the log line.

    Entries are ``(target, url)``, with ``url`` None when only headers were
    injected and the client still talks to Google directly.
    """
    gateway_url = optional_base_url(
        base_url,
        env_vars=(
            GEMINI_BASE_URL_ENV,
            GEMINI_BASE_URL_ENV_LEGACY,
            BASE_URL_ENV,
            BASE_URL_ENV_LEGACY,
        ),
    )
    trustgate_headers = build_shashu_headers(workflow_step=workflow_step)
    patched: list[tuple[str, str | None]] = []

    # Routing is applied only when the caller named a GEMINI address explicitly.
    # A bare TRUSTGATE_BASE_URL is still resolved (so it can be reported) but
    # does not re-point Gemini traffic - that was the pre-existing behaviour and
    # this change is about removing the default host, not about re-routing.
    _routed_url = (
        gateway_url if (base_url or os.environ.get(GEMINI_BASE_URL_ENV)) else None
    )

    # New package: google.genai (google-genai) — Client accepts default_headers
    try:
        from google import genai as genai_new

        if not getattr(genai_new, "_trustgate_patched", False):
            _orig_client_init = genai_new.Client.__init__

            def _patched_client_init(
                self: Any,
                *args: Any,
                **kwargs: Any,
            ) -> None:
                default_headers = kwargs.get("default_headers") or {}
                kwargs["default_headers"] = {
                    **trustgate_headers,
                    **dict(default_headers),
                }
                if _routed_url:
                    opts = kwargs.get("http_options") or {}
                    if isinstance(opts, dict):
                        opts = {**opts, "api_endpoint": _routed_url}
                        kwargs["http_options"] = opts
                _orig_client_init(self, *args, **kwargs)

            genai_new.Client.__init__ = _patched_client_init  # type: ignore[method-assign]
            genai_new._trustgate_patched = True  # type: ignore[attr-defined]
            patched.append(("google.genai.Client", _routed_url))
    except ImportError:
        pass

    # Legacy package: google.generativeai — inject headers into request (client or generate_content path)
    genai_legacy: Any = None
    try:
        import google.generativeai as genai_legacy
    except ImportError:
        pass
    if genai_legacy is not None and not getattr(
        genai_legacy, "_trustgate_legacy_patched", False
    ):
        try:
            from google.generativeai import generative_models as gm

            if hasattr(gm, "GenerativeModel"):
                _orig_gc = gm.GenerativeModel.generate_content

                def _patched_gc(self: Any, *args: Any, **kwargs: Any) -> Any:
                    # Inject x-trustgate-* into request metadata where supported
                    ro = kwargs.get("request_options")
                    if ro is None:
                        kwargs["request_options"] = {
                            "custom_headers": dict(trustgate_headers)
                        }
                    elif isinstance(ro, dict):
                        ch = ro.get("custom_headers") or ro.get("headers") or {}
                        kwargs["request_options"] = {
                            **ro,
                            "custom_headers": {**trustgate_headers, **dict(ch)},
                        }
                    return _orig_gc(self, *args, **kwargs)

                gm.GenerativeModel.generate_content = _patched_gc  # type: ignore[method-assign]
            # If the module uses a shared client with a request method, wrap it
            if hasattr(genai_legacy, "client"):
                _mod = getattr(genai_legacy, "client", None)
                if _mod and hasattr(_mod, "_http_client"):
                    _hc = getattr(_mod, "_http_client", None)
                    if _hc and callable(getattr(_hc, "request", None)):
                        _orig_req = _hc.request

                        def _wrapped_req(*a: Any, **kw: Any) -> Any:
                            kw["headers"] = {
                                **trustgate_headers,
                                **dict(kw.get("headers") or {}),
                            }
                            return _orig_req(*a, **kw)

                        _hc.request = _wrapped_req  # type: ignore[assignment]
            genai_legacy._trustgate_legacy_patched = True  # type: ignore[attr-defined]
            patched.append(
                ("google.generativeai.GenerativeModel.generate_content", None)
            )
        except Exception:
            pass  # legacy SDK structure may differ; ShashuGeminiClient still available

    return patched


def patch_google_generativeai(
    base_url: str | None = None,
    workflow_step: str | None = None,
    token_provider: object | None = None,
) -> None:
    """
    Patch the Google Generative AI client (legacy google.generativeai or new
    google.genai) so that requests include x-trustgate-* headers from
    context.build_shashu_headers() (Shadow AI detection).

    Call once at startup. If the legacy package (google-generativeai) is
    installed, patches the module's client to add our headers. If the new
    package (google-genai) is installed, patches the Client to add headers.
    Traffic can be sent to the gateway via base_url when the gateway proxies Gemini.

    A no-op when TRUSTGATE_DISABLE=1.

    .. deprecated:: 0.13.0
       It rewires another library at run time, which enterprise security review
       rejects. Use :class:`ShashuGeminiClient` for traffic you route through
       the gateway. Behaviour is unchanged; removal is scheduled for a future
       major.

    Args:
        base_url: Optional gateway base URL for Gemini. If set, the patched
                  client will use this URL instead of the default Google
                  endpoint. There is no Shashu default: unset means the
                  client keeps talking to Google and only gains headers.
        workflow_step: Default x-trustgate-workflow-step for every request.
    """
    # Imported here rather than at module scope: shashu.patch imports this
    # module (lazily, inside patch_all), so a top-level import back would be a
    # cycle. Same reason _log_patched has always been imported here.
    from shashu.patch import _log_patched, _warn_deprecated

    reject_key_only("patch_google_generativeai", token_provider)
    _warn_deprecated("patch_google_generativeai")
    if is_disabled():
        return
    _log_patched(_apply_google_generativeai_patch(base_url, workflow_step))


class ShashuGeminiClient:
    """
    Wrapper that sends Gemini-style requests to the Shashu gateway with
    x-trustgate-* headers (from context.build_shashu_headers()) so the
    gateway can track and proxy Google LLM calls.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        token_provider: TokenProvider | None = None,
        workflow_step: str | None = None,
        source_tool_override: dict | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._resolver = CredentialResolver(
            api_key=api_key, token_provider=token_provider, require_one=True
        )
        self._api_key = api_key
        self._workflow_step = workflow_step
        self._source_tool_override = source_tool_override

    def _headers(self) -> dict[str, str]:
        token = self._resolver.get()
        h = build_shashu_headers(
            workflow_step=self._workflow_step,
            source_tool_override=self._source_tool_override,
            api_key=token if token is not None else "",
        )
        # Auth: Bearer only; gateway injects provider keys (e.g. x-goog-api-key) server-side
        return h

    def generate_content(
        self,
        model: str,
        contents: str | list[Any],
        **kwargs: Any,
    ) -> Any:
        """
        Generate content via the Shashu gateway (gateway must proxy to Gemini).
        Uses the same context headers as other Shashu patches (local_script, etc.).
        """
        import httpx

        if isinstance(contents, list):
            contents_payload = contents
        else:
            contents_payload = [{"role": "user", "parts": [{"text": contents}]}]
        payload = {"contents": contents_payload, **kwargs}
        url = f"{self._base_url}/v1beta/models/{model}:generateContent"
        with httpx.Client() as client:

            def _send() -> Any:
                return client.post(
                    url, json=payload, headers=self._headers(), timeout=60.0
                )

            r = _send()
            if self._resolver.uses_provider:
                r = retry_sync_response(r, self._resolver, _send, bytes_delivered=False)
            if r.status_code == 403:
                msg = "Policy violation (403)"
                try:
                    data = r.json()
                    err = (
                        data.get("error")
                        if isinstance(data.get("error"), dict)
                        else None
                    )
                    if err and isinstance(err.get("message"), str):
                        msg = err["message"]
                    elif isinstance(data.get("message"), str):
                        msg = data["message"]
                except (json.JSONDecodeError, TypeError):
                    pass
                raise ShashuPolicyViolation(msg, status_code=403)
            r.raise_for_status()
            return r.json()
