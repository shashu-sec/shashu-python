"""The public surface, frozen.

``contracts/sdk-surface.v1.md`` (canonical copy in the gateway repo, vendored
beside the schema here) says what a customer of ANY Shashu SDK types. Four
SDKs will exist; the code under the hood differs per language and that is fine,
but the surface must not.

This file exists because a name leaked -- in Node, not here. ``isolateRetrieval``
was exported from that package's root as a third public retrieval function,
doing a job ``retrievalScope`` already covered. Nothing caught it, because
nothing was watching the export list. Python already conformed, and this test is
what keeps it that way.

So the first test below is deliberately brittle in one direction: ADDING a name
to ``__all__`` fails it. That is the point. A new public name is a change to the
contract in ``contracts/sdk-surface.v1.md``, not an implementation detail, and
the way to add one is to add it there and here in the same change.

Sibling of the Node SDK's ``test/surface.test.ts``, which asserts the same three
properties against the package root's runtime exports.

Nothing here touches the network: ``conftest.py``'s ``_no_network`` (autouse)
makes any DNS lookup or socket connect an immediate failure.
"""

from __future__ import annotations

import re

import pytest

import shashu
from shashu._config import require_base_url
from shashu.exceptions import ShashuConfigError

# Every name the package promises. TWO of these are the retrieval surface:
# declare_retrieval and retrieval_scope. There is no third.
#
# 0.15.0 adds three, all in the contract's "Reading the decision" and
# "Integrating a framework's own client" sections: `decision_from`,
# `shashu_http_client`, `shashu_async_http_client`. None of them is a
# retrieval function, which `test_two_public_retrieval_functions_not_three`
# below keeps true.
EXPECTED_ALL = [
    "AsyncShashu",
    "Attachment",
    "AttachmentFinding",
    "AttachmentState",
    "Attachments",
    "Decision",
    "MemoryActivity",
    "MemoryItem",
    "MemoryWriteBlocked",
    # S1-FIX2: the gateway's six pass refusal codes (contract "Signing in with
    # a cloud pass"), the one place the contract lets a client match on `code`.
    "PASS_CODES",
    "PASS_EXPIRED",
    "PASS_NOT_LICENSED",
    "PASS_PROVIDER_NOT_SET_UP",
    "PASS_UNKNOWN_AGENT",
    "PASS_WRONG_AUDIENCE",
    "PASS_WRONG_ISSUER",
    "RetryPolicy",
    "RoutePolicy",
    "Shashu",
    "ShashuAuthenticationError",
    "ShashuBadRequestError",
    "ShashuBudgetExceededError",
    "ShashuConfigError",
    "ShashuContentFilterError",
    "ShashuContextWindowExceeded",
    "ShashuError",
    "ShashuGeminiClient",
    "ShashuPermissionError",
    "ShashuPolicyViolation",
    "ShashuProviderError",
    "ShashuRateLimitError",
    "__version__",
    "attach_rag_context",
    "build_invocation_headers",
    "build_shashu_headers",
    "capture_incoming",
    "decision_from",
    "declare_memory",
    "declare_retrieval",
    "is_shashu_block",
    "make_rag_context",
    "memory_scope",
    "patch_all",
    "patch_anthropic",
    "patch_google_generativeai",
    "patch_openai",
    "retrieval_scope",
    "shashu_async_http_client",
    "shashu_decision",
    "shashu_http_client",
    "tracer",
]

# contracts/sdk-surface.v1.md, "The frozen error message".
#
# Two substitutions and only two: the entry point the customer called, and the
# argument that would have supplied the address. Python renders the argument as
# the keyword form (`base_url=...`); Node renders the bare option name
# (`baseUrl`). That one clause is the language's calling convention showing
# through and is the documented difference -- every other byte is shared.
CONFIG_ERROR = (
    "SHASHU gateway address is not configured, so {entry_point} has "
    "nothing to route to. Pass {argument} to {entry_point}, or set one of the "
    "SHASHU_BASE_URL or TRUSTGATE_BASE_URL environment variables. SHASHU is "
    "self-hosted: the SDK has no default address and will not guess one."
)


class TestExportedNames:
    def test_all_is_exactly_the_expected_set(self):
        """A new export fails this on purpose -- see the module docstring."""
        assert sorted(shashu.__all__) == EXPECTED_ALL

    def test_every_promised_name_actually_resolves(self):
        """`__all__` is a promise; an entry that does not import is a broken one."""
        missing = [name for name in shashu.__all__ if not hasattr(shashu, name)]
        assert missing == []

    def test_star_import_yields_exactly_all(self):
        namespace: dict = {}
        exec("from shashu import *", namespace)  # noqa: S102 - the surface under test
        assert sorted(n for n in namespace if not n.startswith("__")) == sorted(
            n for n in EXPECTED_ALL if not n.startswith("__")
        )

    def test_two_public_retrieval_functions_not_three(self):
        retrieval = sorted(n for n in shashu.__all__ if "retrieval" in n)
        assert retrieval == ["declare_retrieval", "retrieval_scope"]

    def test_two_public_memory_functions_not_three(self):
        memory = sorted(
            n
            for n in shashu.__all__
            if "memory" in n
            and n not in ("MemoryActivity", "MemoryItem", "MemoryWriteBlocked")
        )
        assert memory == ["declare_memory", "memory_scope"]

    def test_no_isolate_retrieval(self):
        """Node's leaked third function has no Python equivalent, and must not gain one."""
        assert not [n for n in dir(shashu) if "isolate" in n.lower()]

    def test_no_public_export_name_contains_trustgate(self):
        """IDENTITY S1-FIX: 1.0.0 public names are SHASHU, not Shashu."""
        leaked = [n for n in shashu.__all__ if "trustgate" in n.lower()]
        assert leaked == []


class TestDocumentedArgumentOrder:
    """docs first, corpus required, query optional, source optional ("manual")."""

    @pytest.fixture(autouse=True)
    def _disabled(self, monkeypatch):
        # The bus is a no-op when disabled, which is what lets these assert the
        # SIGNATURE without standing up a gateway or reaching the network.
        monkeypatch.setenv("TRUSTGATE_DISABLE", "1")

    def test_declare_retrieval_signature(self):
        import inspect

        params = inspect.signature(shashu.declare_retrieval).parameters
        assert list(params) == ["docs", "corpus", "query", "source"]
        assert params["docs"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert params["corpus"].default is inspect.Parameter.empty
        assert params["query"].default is None
        assert params["source"].default == "manual"

    def test_declare_retrieval_accepts_the_documented_call(self):
        shashu.declare_retrieval(
            ["a doc"], corpus="policy_docs_v2", query="q", source="manual"
        )
        shashu.declare_retrieval(["a doc"], corpus="policy_docs_v2")

    def test_retrieval_scope_signature(self):
        import inspect

        # @contextmanager wraps it; __wrapped__ is the function the customer calls.
        func = getattr(shashu.retrieval_scope, "__wrapped__", shashu.retrieval_scope)
        params = inspect.signature(func).parameters
        assert list(params) == ["docs", "corpus", "query", "source"]
        assert params["corpus"].default is inspect.Parameter.empty
        assert params["query"].default is None
        assert params["source"].default == "manual"

    def test_retrieval_scope_is_the_unit_of_work(self):
        with shashu.retrieval_scope(["a doc"], corpus="policy_docs_v2"):
            ran = True
        assert ran


_CHAT = "/v1/chat/completions"
_CHAT_BODY = {"model": "m", "messages": [{"role": "system", "content": "static"}]}


def _send_sync_factory(url, n, **kw):
    with shashu.shashu_http_client(**kw) as c:
        for _ in range(n):
            c.post(f"{url}{_CHAT}", json=_CHAT_BODY)


async def _send_async_factory(url, n, **kw):
    async with shashu.shashu_async_http_client(**kw) as c:
        for _ in range(n):
            await c.post(f"{url}{_CHAT}", json=_CHAT_BODY)


def _send_sync_client(url, n, **kw):
    with shashu.Shashu(base_url=url, api_key="k", **kw) as tg:
        for _ in range(n):
            tg.chat.completions.create(**_CHAT_BODY)


async def _send_async_client(url, n, **kw):
    async with shashu.AsyncShashu(base_url=url, api_key="k", **kw) as tg:
        for _ in range(n):
            await tg.chat.completions.create(**_CHAT_BODY)


#: EVERY shape the contract's session claims cover. Until 0.16.0 the claim
#: "minted ONCE, at construction" was held by tests pointed at the factory
#: only, while the documented lead client sent no session at origin at all.
_SHAPES = {
    "shashu_http_client": _send_sync_factory,
    "shashu_async_http_client": _send_async_factory,
    "Shashu": _send_sync_client,
    "AsyncShashu": _send_async_client,
}


async def _send(shape, url, n, **kw):
    result = _SHAPES[shape](url, n, **kw)
    if result is not None:
        await result


class TestSessionClaims:
    """contracts/sdk-surface.v1.md: "Trace and session are minted ONCE, at
    construction" (factory section) and "Which session a request joins"."""

    @pytest.mark.parametrize("shape", sorted(_SHAPES))
    async def test_one_client_is_one_session(self, shape, mock_gateway):
        await _send(shape, mock_gateway.url, 3)
        sessions = [
            r.headers.get("x-trustgate-session-id") for r in mock_gateway.requests
        ]
        assert len(sessions) == 3
        assert sessions[0], f"{shape} sent no session id at origin"
        assert len(set(sessions)) == 1

    @pytest.mark.parametrize("shape", sorted(_SHAPES))
    async def test_two_clients_are_two_sessions(self, shape, mock_gateway):
        await _send(shape, mock_gateway.url, 1)
        await _send(shape, mock_gateway.url, 1)
        first, second = (
            r.headers["x-trustgate-session-id"] for r in mock_gateway.requests
        )
        assert first != second

    @pytest.mark.parametrize("shape", sorted(_SHAPES))
    async def test_a_passed_session_is_used_verbatim(self, shape, mock_gateway):
        await _send(shape, mock_gateway.url, 2, session_id="sess-given")
        assert {r.headers["x-trustgate-session-id"] for r in mock_gateway.requests} == {
            "sess-given"
        }

    @pytest.mark.parametrize("shape", sorted(_SHAPES))
    async def test_a_captured_inbound_session_wins_over_the_clients_own(
        self, shape, mock_gateway
    ):
        from shashu.tracer import tracer

        with tracer.incoming(
            {"x-trustgate-trace-id": "T-in", "x-trustgate-session-id": "S-in"}
        ):
            await _send(shape, mock_gateway.url, 2)
        assert {r.headers["x-trustgate-session-id"] for r in mock_gateway.requests} == {
            "S-in"
        }

    @pytest.mark.parametrize("shape", sorted(_SHAPES))
    async def test_a_per_request_session_overrides_a_captured_one(
        self, shape, mock_gateway
    ):
        """For the factories, construction IS the request (headers are fixed
        then), so their ``session_id=`` is the per-request form."""
        from shashu.tracer import tracer

        with tracer.incoming(
            {"x-trustgate-trace-id": "T-in", "x-trustgate-session-id": "S-in"}
        ):
            if shape in ("Shashu", "AsyncShashu"):
                cls = getattr(shashu, shape)
                tg = cls(base_url=mock_gateway.url, api_key="k")
                result = tg.chat.completions.create(
                    **_CHAT_BODY, session_id="per-request"
                )
                if shape == "AsyncShashu":
                    await result
                    await tg.aclose()
                else:
                    tg.close()
            else:
                await _send(shape, mock_gateway.url, 1, session_id="per-request")
        assert mock_gateway.only.headers["x-trustgate-session-id"] == "per-request"

    @pytest.mark.parametrize("shape", ["Shashu", "AsyncShashu"])
    async def test_the_constructed_client_trace_is_per_request(
        self, shape, mock_gateway
    ):
        """Unchanged by 0.16.0, and pinned so the contract's statement holds."""
        await _send(shape, mock_gateway.url, 2)
        assert (
            len({r.headers["x-trustgate-trace-id"] for r in mock_gateway.requests}) == 2
        )

    @pytest.mark.parametrize(
        "shape", ["shashu_http_client", "shashu_async_http_client"]
    )
    async def test_the_factory_trace_is_minted_once(self, shape, mock_gateway):
        """The trace half of the claim holds for the factory shapes only — the
        constructed client resolves its trace per request, and the contract
        says so."""
        await _send(shape, mock_gateway.url, 3)
        assert (
            len({r.headers["x-trustgate-trace-id"] for r in mock_gateway.requests}) == 1
        )

    @pytest.mark.parametrize("cls", [shashu.Shashu, shashu.AsyncShashu])
    def test_session_id_is_an_optional_argument(self, cls):
        import inspect

        assert inspect.signature(cls.__init__).parameters["session_id"].default is None
        create = cls(base_url="http://127.0.0.1:9", api_key="k").chat.completions.create
        assert inspect.signature(create).parameters["session_id"].default is None


class TestFrozenConfigError:
    def _message(self) -> str:
        with pytest.raises(ShashuConfigError) as excinfo:
            require_base_url(None, entry_point="patch_all()", argument="base_url")
        return str(excinfo.value)

    def test_matches_the_frozen_text_verbatim(self, monkeypatch):
        monkeypatch.delenv("TRUSTGATE_BASE_URL", raising=False)
        monkeypatch.delenv("SHASHU_BASE_URL", raising=False)
        monkeypatch.delenv("SHASHU_BASE_URL", raising=False)
        assert self._message() == CONFIG_ERROR.format(
            entry_point="patch_all()", argument="base_url=..."
        )

    def test_names_the_environment_variable(self, monkeypatch):
        monkeypatch.delenv("TRUSTGATE_BASE_URL", raising=False)
        monkeypatch.delenv("SHASHU_BASE_URL", raising=False)
        monkeypatch.delenv("SHASHU_BASE_URL", raising=False)
        assert "TRUSTGATE_BASE_URL" in self._message()
        assert "SHASHU_BASE_URL" in self._message()

    def test_contains_no_hostname(self, monkeypatch):
        """There is no address to suggest, so suggesting one is a bug."""
        monkeypatch.delenv("TRUSTGATE_BASE_URL", raising=False)
        monkeypatch.delenv("SHASHU_BASE_URL", raising=False)
        message = self._message()
        assert not re.search(r"https?://", message)
        assert not re.search(
            r"\b[a-z0-9-]+\.(io|com|net|ai|dev|local)\b", message, re.I
        )
        assert not re.search(r"localhost|127\.0\.0\.1", message)
