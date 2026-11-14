"""The httpx transports that carry the retrieval joiner.

These used to live in :mod:`shashu.patch`, and that is exactly why the
documented integration could not declare its retrieval: the ONLY place they
were mounted was a patcher, so a customer who followed the lead integration and
constructed a :class:`shashu.Shashu` sent requests with no
``trustgate_metadata`` on them, however many times they called
``declare_retrieval()``.

They are here, in a leaf module, so the direct client can mount them WITHOUT
importing the deprecated patcher — the dependency would have pointed the
recommended path at the path being removed. :mod:`shashu.patch` imports them
from here and its behaviour is unchanged; the two names are still importable
from it, because the retrieval-bus suite reaches for them there.

The joiner itself (:mod:`shashu._joiner`) is untouched. These classes add
one call and nothing else.
"""

from __future__ import annotations

import httpx

from shashu._joiner import join_retrieval
from shashu.decision import note_wire_carrier


class _ShashuTransport(httpx.HTTPTransport):
    """Sync transport: joins the carried retrieval declaration onto the outgoing
    request. It does not classify the response — see the note in
    :mod:`shashu.patch` above ``_install_refusal_hook``."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        join_retrieval(request)
        response = super().handle_request(request)
        # One mapping lookup: records that THIS gateway emits decisions, which
        # is half of what tells a dropped carrier from a gateway that has not
        # started sending one. See shashu.decision.note_wire_carrier.
        note_wire_carrier(response.headers)
        return response


class _AsyncShashuTransport(httpx.AsyncHTTPTransport):
    """Async transport: joins the carried retrieval declaration onto the outgoing
    request. It does not classify the response."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        join_retrieval(request)
        response = await super().handle_async_request(request)
        note_wire_carrier(response.headers)
        return response
