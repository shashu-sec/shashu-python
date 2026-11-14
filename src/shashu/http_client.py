"""An httpx client carrying Shashu's transport and headers, for a provider
SDK we do not own.

0.14.0 gave :class:`shashu.Shashu` the retrieval joiner, so a customer
following the lead integration could finally declare what they had retrieved.
It did nothing for the customer who does not call our client at all — and the
LangChain integration is exactly that customer::

    llm = ChatOpenAI(base_url=f"{GATEWAY}/v1", api_key=AGENT_KEY)

That constructs an ``openai`` client under the hood. Our joiner is not mounted,
so ``declare_retrieval()`` reaches nothing; our ``x-trustgate-*`` headers are
not built, so the gateway sees an unattributed request with no trace, no
session and no source tool. The product exists to show what an agent bound into
a prompt, and the framework most agents are written in could not tell it.

The seam every OpenAI-compatible SDK already offers is a caller-supplied httpx
client. So that is what this module returns — no patching, no wrapper class, no
subclass of anybody's client::

    from shashu import shashu_http_client

    llm = ChatOpenAI(
        base_url=f"{GATEWAY}/v1",
        api_key=AGENT_KEY,
        http_client=shashu_http_client(api_key=AGENT_KEY),
    )

Two things ride on it, and they are the two halves of the problem above:

1. **The transport** — the SAME :class:`shashu._transport._ShashuTransport`
   :class:`shashu.Shashu` mounts, imported, not reimplemented. A second
   copy of the joiner mount is a second thing to keep correct, and the joiner's
   four properties (zero cost on an empty bus, explicit beats ambient, snapshot
   and clear, prefer a miss over a merge) would then hold on one path and be
   assumed on the other. ``tests/test_http_client_factory.py`` re-proves all
   four against a client built HERE rather than assuming inheritance.
2. **The headers** — whatever :func:`shashu.context.build_shashu_headers`
   builds, as client DEFAULT headers, so every request the provider SDK makes
   carries them without the provider SDK knowing about them.

Two header notes, both measured rather than assumed:

* **Session and trace are minted once, here.** They are baked into the client
  at construction, so every hop of a tool loop — the model call, the call after
  each tool result, the final answer — carries the same
  ``x-trustgate-trace-id`` and ``x-trustgate-session-id`` and lands in ONE
  session in the audit screen. The session is resolved by
  ``build_shashu_headers`` — the same resolution :class:`shashu.Shashu`
  uses — from ``session_id=``, a captured inbound A2A session, or an id minted
  here with ``mint_session_id``.
* **The provider SDK's own per-request headers win.** httpx merges request
  headers over client headers, and ``openai`` sets ``authorization`` and
  ``user-agent`` on every request. Ours are the defaults underneath: the
  ``x-trustgate-*`` set arrives untouched, and the two the provider also sets
  are the provider's. That is why the demo passes ``api_key=`` to
  ``ChatOpenAI`` as well — it is the copy that reaches the wire.
"""

from __future__ import annotations

from typing import Any, Mapping

import httpx

from shashu._credential import (
    CredentialResolver,
    TokenProvider,
    wrap_async_transport,
    wrap_transport,
)
from shashu._transport import _AsyncShashuTransport, _ShashuTransport
from shashu.context import (
    DEFAULT_CONTRACT_VERSION,
    build_shashu_headers,
    mint_session_id,
)

#: How the gateway should encode a block, asked for on every request this
#: client makes.
#:
#: ``explicit`` means: return a **400 whose body names the finding code**,
#: rather than a 200 whose ``finish_reason`` is ``content_filter``. Through a
#: framework we do not own, the 200 shape is the dangerous one — LangChain
#: hands the caller an ``AIMessage`` with empty content and no exception, so a
#: block looks like a model that had nothing to say. The 400 raises
#: ``openai.BadRequestError`` through the framework, which a customer can
#: ``except``, and :func:`shashu.is_shashu_block` recognises.
#:
#: It is a **documented default, not a hardcode**: pass ``block_encoding=`` to
#: choose another encoding, or ``block_encoding=None`` to send no such header
#: and take whatever the tenant's posture already does.
DEFAULT_BLOCK_ENCODING = "explicit"

#: The header :data:`DEFAULT_BLOCK_ENCODING` is sent under. Lowercase, like
#: every other header this SDK builds; HTTP header names are case-insensitive
#: and the gateway parses them lowercased.
BLOCK_ENCODING_HEADER = "trustgate-block-encoding"


def _client_headers(
    *,
    api_key: str | None,
    workflow_step: str | None,
    source_tool_override: dict | None,
    session_id: str | None,
    block_encoding: str | None,
    contract_version: str | None,
    caller_headers: Any,
) -> dict[str, str]:
    """The default header set for a factory-built client.

    Built from :func:`build_shashu_headers` — the same function the direct
    client uses — plus the session id and the block encoding, with anything the
    caller passed in ``headers=`` layered on top so an explicit value always
    wins.
    """
    # One session for the whole tool loop: resolved by the same function the
    # constructed clients use, once, here, because these headers are baked into
    # the client as defaults.
    headers = build_shashu_headers(
        workflow_step=workflow_step,
        source_tool_override=source_tool_override,
        api_key=api_key,
        contract_version=contract_version,
        session_id=session_id,
        origin_session_id=mint_session_id(),
    )

    if block_encoding is not None:
        headers[BLOCK_ENCODING_HEADER] = block_encoding

    if isinstance(caller_headers, Mapping):
        headers.update({str(k).lower(): str(v) for k, v in caller_headers.items()})
    elif caller_headers is not None:
        headers.update(
            {str(k).lower(): str(v) for k, v in httpx.Headers(caller_headers).items()}
        )

    return headers


def shashu_http_client(
    *,
    api_key: str | None = None,
    token_provider: TokenProvider | None = None,
    workflow_step: str | None = None,
    source_tool_override: dict | None = None,
    session_id: str | None = None,
    block_encoding: str | None = DEFAULT_BLOCK_ENCODING,
    contract_version: str | None = DEFAULT_CONTRACT_VERSION,
    **kwargs: Any,
) -> httpx.Client:
    """An :class:`httpx.Client` to hand to a provider SDK's ``http_client=``.

    Carries the retrieval joiner and the ``x-trustgate-*`` header set, so a
    LangChain / LlamaIndex / raw-``openai`` call made through it is attributed,
    traced and able to declare its retrieval — with nothing patched.

        llm = ChatOpenAI(
            base_url=f"{GATEWAY}/v1",
            api_key=AGENT_KEY,
            http_client=shashu_http_client(api_key=AGENT_KEY),
        )

    Args:
        api_key: the Shashu agent key, for the ``authorization`` default.
            The provider SDK sets its own per request, which wins — pass the
            key to the provider SDK as well (see the module docstring).
        workflow_step: ``x-trustgate-workflow-step`` for every request this
            client makes.
        source_tool_override: merged into the ``x-trustgate-source-tool``
            metadata.
        session_id: the session every request joins. Minted once when omitted,
            which is what puts a whole tool loop in one session.
        block_encoding: :data:`DEFAULT_BLOCK_ENCODING`; ``None`` sends no
            encoding header at all.
        contract_version: :data:`shashu.context.DEFAULT_CONTRACT_VERSION`;
            ``None`` sends no version header. It is what makes
            ``block_encoding`` mean anything — without it the gateway serves
            its legacy contract, in which a block is a 200 that raises nothing
            and reads, through a framework, like an ordinary answer.
        token_provider: callable returning the current cloud pass. Mutually
            exclusive with ``api_key``. Authorization is set per request, never
            baked into default headers.
        **kwargs: passed to :class:`httpx.Client`. ``transport`` is set to the
            joining transport by ``setdefault``, never by assignment — a caller
            who brought their own (a proxy, a recorder, a corporate CA wrapper)
            keeps it, exactly as :class:`shashu.Shashu` does. Such a
            client does not join, which shows at the gateway as an undeclared
            request rather than as somebody else's documents.
    """
    resolver = CredentialResolver(api_key=api_key, token_provider=token_provider)
    header_key = None if resolver.uses_provider else api_key
    kwargs["headers"] = _client_headers(
        api_key=header_key,
        workflow_step=workflow_step,
        source_tool_override=source_tool_override,
        session_id=session_id,
        block_encoding=block_encoding,
        contract_version=contract_version,
        caller_headers=kwargs.get("headers"),
    )
    if resolver.uses_provider:
        kwargs["headers"].pop("authorization", None)
    kwargs.setdefault("transport", _ShashuTransport())
    kwargs["transport"] = wrap_transport(kwargs["transport"], resolver)
    return httpx.Client(**kwargs)


def shashu_async_http_client(
    *,
    api_key: str | None = None,
    token_provider: TokenProvider | None = None,
    workflow_step: str | None = None,
    source_tool_override: dict | None = None,
    session_id: str | None = None,
    block_encoding: str | None = DEFAULT_BLOCK_ENCODING,
    contract_version: str | None = DEFAULT_CONTRACT_VERSION,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """:func:`shashu_http_client`, for a provider SDK's ``http_async_client=``.

    Same transport family, same headers, same rules. It exists because
    ``ChatOpenAI`` takes the sync and async clients under two different
    arguments and an agent that awaits gets the async one.
    """
    resolver = CredentialResolver(api_key=api_key, token_provider=token_provider)
    header_key = None if resolver.uses_provider else api_key
    kwargs["headers"] = _client_headers(
        api_key=header_key,
        workflow_step=workflow_step,
        source_tool_override=source_tool_override,
        session_id=session_id,
        block_encoding=block_encoding,
        contract_version=contract_version,
        caller_headers=kwargs.get("headers"),
    )
    if resolver.uses_provider:
        kwargs["headers"].pop("authorization", None)
    kwargs.setdefault("transport", _AsyncShashuTransport())
    kwargs["transport"] = wrap_async_transport(kwargs["transport"], resolver)
    return httpx.AsyncClient(**kwargs)


__all__ = [
    "BLOCK_ENCODING_HEADER",
    "DEFAULT_BLOCK_ENCODING",
    "shashu_async_http_client",
    "shashu_http_client",
]
