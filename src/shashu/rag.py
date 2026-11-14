"""
Helpers for attaching structured RAG context to a chat-completion request.

The Shashu gateway scans retrieved documents on a dedicated `ingress-rag`
surface when the request body carries `trustgate_metadata.rag_context`.
This is materially better than letting retrieved documents be scanned as
plain user text — the rag scanner has access to corpus + per-doc scores +
per-doc previews, which dramatically reduces false-positives on legitimate
RAG flows.

The gateway pops `trustgate_metadata` from the body before forwarding to
the LLM provider, so the upstream model never sees the control plane.

Two ways to use:

1. Inline kwarg on `tg.chat.completions.create(rag_context=...)` — easiest:

    tg.chat.completions.create(
        model="gpt-4o-mini",
        messages=[...],
        rag_context={
            "corpus": "policy_docs_v2",
            "query": "refinance eligibility",
            "docs": [{"id": "POL-1", "score": 0.92, "preview": "..."}],
        },
    )

2. Manual via `attach_rag_context(body, ...)` for users wrapping calls
   through a different client (LangChain `ChatOpenAI`, raw httpx, etc.):

    body = {"model": "gpt-4o-mini", "messages": [...]}
    body = attach_rag_context(body, rag_context={...})
    # POST `body` through your existing client

3. Ambient, via `declare_retrieval()` where the retrieval actually happens —
   not at the model call:

    docs = vectorstore.similarity_search(question, k=5)
    declare_retrieval(docs, corpus="policy_docs_v2", query=question)
    ...                                    # any amount of unrelated code
    openai_client.chat.completions.create(...)   # the SDK attaches it here

   The declaration rides a contextvar (`shashu._bus`) and is joined onto the
   next outgoing request by the transports in `shashu.patch`. Nothing is
   sent until a model call happens, and a declaration no model call follows is
   discarded when the context ends.

The explicit paths always win: a body that already carries
`trustgate_metadata.rag_context` is never rewritten by the ambient one.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from typing import Any, Callable, NamedTuple

from shashu._bus import (
    MAX_CORPUS_CHARS,
    MAX_DOCS,
    MAX_PREVIEW_CHARS,
    MAX_QUERY_CHARS,
)
from shashu._bus import checkpoint as _bus_checkpoint
from shashu._bus import push as _bus_push
from shashu._bus import restore as _bus_restore
from shashu._config import is_disabled


def make_rag_context(
    *,
    corpus: str | None = None,
    query: str | None = None,
    docs: list[dict] | None = None,
) -> dict:
    """Build a canonical rag_context dict suitable for `attach_rag_context`.

    All fields are optional; the gateway falls back gracefully if any are missing.
    Each doc should have at minimum a `preview` (or `content` / `text`) field;
    `id` and `score` are recorded for audit/citation.
    """
    out: dict[str, Any] = {}
    if corpus is not None:
        out["corpus"] = corpus
    if query is not None:
        out["query"] = query
    if docs is not None:
        out["docs"] = docs
    return out


def attach_rag_context(body: dict, rag_context: dict) -> dict:
    """Merge a rag_context dict into `body.trustgate_metadata.rag_context`
    without clobbering other trustgate_metadata fields the caller may have set.

    Returns the same body dict (mutated) for chaining convenience.
    """
    if not isinstance(body, dict):
        raise TypeError("body must be a dict")
    if not isinstance(rag_context, dict):
        raise TypeError("rag_context must be a dict")
    meta = body.get("trustgate_metadata")
    if not isinstance(meta, dict):
        meta = {}
        body["trustgate_metadata"] = meta
    meta["rag_context"] = rag_context
    return body


# ---------------------------------------------------------------------------
# The ambient path: declare_retrieval() / retrieval_scope()
# ---------------------------------------------------------------------------

#: ``rag_context.v1`` ``source.enum``. Restated here rather than read from the
#: vendored schema at import time: the SDK must not need a JSON file on disk to
#: make a call. ``tests/test_retrieval_bus.py`` holds this tuple to the
#: schema's enum, so the two cannot drift apart unnoticed.
SOURCES = (
    "manual",
    "langchain",
    "llamaindex",
    "tool",
    "otel",
    "n8n",
    "provider",
    "other",
)

#: ``rag_context.v1`` ``docs.items.properties.hash.pattern``.
_HEX = re.compile(r"^[0-9a-fA-F]{8,64}$")

#: ``docs.items.properties.score`` bounds. A store reporting a distance below
#: -1 or a score above a million is not describable in v1, so the score is
#: dropped rather than the whole document.
_SCORE_MIN = -1.0
_SCORE_MAX = 1000000.0

#: ``docs.items.properties.id.maxLength``.
_MAX_ID_CHARS = 512

#: ``docs.items.properties.source_uri`` has no maximum; this one is ours, so a
#: retriever that puts a whole document in a URI field cannot bloat the body.
_MAX_SOURCE_URI_CHARS = 2048

# --- The coercion table ----------------------------------------------------
#
# Every framework's document type is ONE entry in COERCIONS plus one case in
# the tests' _COERCION_CASES; test_every_coercion_rule_has_a_case fails if an
# entry is added without one. Field names come from the shared key tables
# below, so a type that spells its fields the usual way needs no new reader
# function at all.
#
# Order is specificity, not preference: a LlamaIndex NodeWithScore carries both
# `.node` and a delegated `.text`, so the unwrapping rule has to be tried
# before the plain-text one or the score is lost.

_PREVIEW_KEYS = ("preview", "text", "content", "page_content", "body")
_ID_KEYS = ("id", "doc_id", "document_id", "node_id", "ref_doc_id", "_id")
_SCORE_KEYS = ("score", "similarity", "relevance")
_SOURCE_URI_KEYS = ("source_uri", "url", "uri", "source", "file_path", "file_name")
_HASH_KEYS = ("hash", "sha256", "digest")

_FIELD_KEYS = (
    ("preview", _PREVIEW_KEYS),
    ("id", _ID_KEYS),
    ("score", _SCORE_KEYS),
    ("source_uri", _SOURCE_URI_KEYS),
    ("hash", _HASH_KEYS),
)


class _Coercion(NamedTuple):
    """One recognised document shape: how to spot it and how to read it."""

    name: str
    matches: Callable[[Any], bool]
    read: Callable[[Any], dict]


def _has(*attrs: str) -> Callable[[Any], bool]:
    """Match any object carrying all of ``attrs`` — the framework-shape probe."""
    return lambda doc: all(hasattr(doc, a) for a in attrs)


def _gather(get: Callable[[str], Any], metadata: Any) -> dict:
    """Read the five fields through ``get``, filling gaps from ``.metadata``."""
    found: dict[str, Any] = {}
    for field, keys in _FIELD_KEYS:
        for key in keys:
            value = get(key)
            if value is not None:
                found[field] = value
                break
    if isinstance(metadata, Mapping):
        for field, keys in _FIELD_KEYS:
            # Metadata never supplies the text; a retriever that put the body
            # in metadata would double it into the payload.
            if field in found or field == "preview":
                continue
            for key in keys:
                if metadata.get(key) is not None:
                    found[field] = metadata[key]
                    break
    return found


def _from_string(doc: Any) -> dict:
    return {"preview": doc}


def _from_mapping(doc: Any) -> dict:
    return _gather(doc.get, doc.get("metadata"))


def _from_attrs(doc: Any) -> dict:
    return _gather(lambda key: getattr(doc, key, None), getattr(doc, "metadata", None))


def _from_scored_node(doc: Any) -> dict:
    """LlamaIndex ``NodeWithScore``: read the wrapped node, keep the outer score."""
    inner = _read_document(doc.node)
    score = getattr(doc, "score", None)
    if score is not None:
        inner = {**inner, "score": score}
    return inner


COERCIONS: tuple[_Coercion, ...] = (
    _Coercion("string", lambda d: isinstance(d, str), _from_string),
    _Coercion("mapping", lambda d: isinstance(d, Mapping), _from_mapping),
    _Coercion("scored_node", _has("node"), _from_scored_node),
    _Coercion("langchain_document", _has("page_content"), _from_attrs),
    _Coercion("preview_object", _has("preview"), _from_attrs),
    _Coercion("text_node", _has("text"), _from_attrs),
)


def _read_document(doc: Any) -> dict:
    """The first matching rule's reading of ``doc``; ``{}`` when none matches."""
    for rule in COERCIONS:
        if rule.matches(doc):
            return rule.read(doc)
    return {}


# --- Normalisation to the wire shape ---------------------------------------


def _as_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return value[:limit] or None


def _as_id(value: Any, position: int) -> str:
    """A stable id, else a positional one. Never derived from document text."""
    if isinstance(value, str):
        cleaned = value.strip()[:_MAX_ID_CHARS]
        if cleaned:
            return cleaned
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return f"doc-{position}"


def _as_score(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    score = float(value)
    if not math.isfinite(score) or not (_SCORE_MIN <= score <= _SCORE_MAX):
        return None
    return score


def _normalise(raw: dict, position: int) -> dict | None:
    """One coerced document as ``rag_context.v1`` ``docs[]``, or None to drop.

    A document with no readable text is dropped rather than sent: ``preview``
    has ``minLength: 1``, and text the SDK cannot read is text the gateway
    cannot scan. Optional fields are omitted unless they are valid, because
    ``additionalProperties: false`` makes a malformed one reject the whole
    payload.
    """
    preview = _as_text(raw.get("preview"), MAX_PREVIEW_CHARS)
    if preview is None:
        return None
    out: dict[str, Any] = {"id": _as_id(raw.get("id"), position), "preview": preview}
    score = _as_score(raw.get("score"))
    if score is not None:
        out["score"] = score
    source_uri = _as_text(raw.get("source_uri"), _MAX_SOURCE_URI_CHARS)
    if source_uri is not None:
        out["source_uri"] = source_uri
    digest = raw.get("hash")
    if isinstance(digest, str) and _HEX.match(digest):
        out["hash"] = digest
    return out


def _as_document_list(docs: Any) -> list:
    """Treat a single document as a one-element list.

    A bare string is iterable, and iterating it would declare one document per
    CHARACTER — a wall of single-letter previews instead of one document.
    """
    if isinstance(docs, (str, bytes, bytearray, Mapping)):
        return [docs]
    if isinstance(docs, Iterable):
        return list(docs)
    return [docs]


def _coerce_docs(docs: Any) -> list[dict]:
    out = []
    for position, doc in enumerate(_as_document_list(docs), start=1):
        normalised = _normalise(_read_document(doc), position)
        if normalised is not None:
            out.append(normalised)
    return out


def _require_corpus(corpus: Any) -> str:
    if not isinstance(corpus, str) or not corpus.strip():
        raise ValueError(
            "declare_retrieval() needs a non-empty corpus: it is what the "
            "gateway records the documents as having come from, and "
            "rag_context.v1 requires it."
        )
    return corpus.strip()[:MAX_CORPUS_CHARS]


def _require_source(source: Any) -> str:
    if source not in SOURCES:
        raise ValueError(
            f"declare_retrieval() source={source!r} is not a rag_context.v1 "
            f"value. Use one of: {', '.join(SOURCES)}. A new integration adds "
            f"its value to the contract first."
        )
    return source


def declare_retrieval(
    docs: Any,
    *,
    corpus: str,
    query: str | None = None,
    source: str = "manual",
) -> None:
    """Declare what was retrieved, wherever the retrieval happened.

    The declaration rides a contextvar and is attached to the NEXT outgoing
    model call from this context, whatever client makes it — you do not have to
    be anywhere near that call.

        docs = vectorstore.similarity_search(question, k=5)
        declare_retrieval(docs, corpus="policy_docs_v2", query=question)

    Args:
        docs: the documents bound into the prompt — plain strings, dicts, or
            LangChain / LlamaIndex document objects (see :data:`COERCIONS`). A
            single document may be passed unwrapped. Anything the table cannot
            read is dropped rather than stringified.
        corpus: the index the documents came from. Required by the contract.
        query: the retrieval query, for the gateway's audit record.
        source: what produced the declaration; a ``rag_context.v1`` enum value.

    Raises:
        ValueError: a blank ``corpus``, or a ``source`` outside the contract's
            enum. Both are call-site mistakes, and raising here is the only
            place they can be seen — the alternative is a payload the gateway
            rejects at the far end of a customer's stack.

    A no-op when ``TRUSTGATE_DISABLE=1``.
    """
    if is_disabled():
        return
    _bus_push(
        {
            "corpus": _require_corpus(corpus),
            "query": _as_text(query, MAX_QUERY_CHARS),
            "source": _require_source(source),
            "docs": _coerce_docs(docs),
        }
    )


@contextmanager
def retrieval_scope(
    docs: Any,
    *,
    corpus: str,
    query: str | None = None,
    source: str = "manual",
):
    """:func:`declare_retrieval` bounded to a block.

    The declaration applies to model calls made inside the ``with``, and the
    bus is returned to its prior state on the way out — so a retrieval that
    ended up not being used cannot attach itself to a later, unrelated call.

        with retrieval_scope(docs, corpus="policy_docs_v2", query=question):
            answer = chain.invoke(question)

    A no-op when ``TRUSTGATE_DISABLE=1``.
    """
    if is_disabled():
        yield
        return
    before = _bus_checkpoint()
    declare_retrieval(docs, corpus=corpus, query=query, source=source)
    try:
        yield
    finally:
        _bus_restore(before)


def _dedupe(docs: list[dict]) -> list[dict]:
    """Drop repeats of ``(id, preview)``, keeping the first one seen.

    The pair, not the id alone: a positional id (``doc-1``) is assigned per
    event, so two unrelated retrievals both produce a ``doc-1`` and matching on
    the id would silently discard the second one's first document.
    """
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for doc in docs:
        key = (doc["id"], doc["preview"])
        if key in seen:
            continue
        seen.add(key)
        out.append(doc)
    return out


def build_rag_context(events: Any) -> dict | None:
    """Fold carried declarations into one ``rag_context.v1`` block.

    The contract carries a single ``corpus``, ``query`` and ``source`` for the
    whole declaration, so multiple events have to be reconciled:

    * ``corpus`` — the one they share, or the distinct ids joined with ``+``. A
      hybrid retrieval across two indexes is a real shape, and naming only one
      of them would misattribute the other's documents.
    * ``source`` — the one they share, else ``other``, the enum value that
      exists for exactly this.
    * ``query`` — the most recent non-empty one: the query nearest the call.

    Documents are de-duplicated by ``(id, preview)``, first occurrence kept.
    Two events CAN legitimately describe the same retrieval: a customer who
    installs a framework collector and also calls :func:`declare_retrieval` for
    the same documents produces both, and so does the LangChain collector,
    which declares once where the retrieval happened and again from the model
    step because a LangChain ``Runnable`` isolates every step in its own
    context copy. Both events are kept — only the repeated documents go, so a
    second event carrying anything new still contributes it.

    Returns None when nothing survived, so the joiner never writes an empty
    ``docs`` array (``minItems: 1``).
    """
    events = [event for event in events if event.get("kind") != "memory"]
    docs = _dedupe([doc for event in events for doc in event["docs"]])[-MAX_DOCS:]
    if not docs:
        return None

    corpora = list(dict.fromkeys(event["corpus"] for event in events))
    corpus = (
        corpora[0]
        if len(corpora) == 1
        else "+".join(corpora)[:MAX_CORPUS_CHARS].rstrip("+")
    )

    sources = {event["source"] for event in events}
    queries = [event["query"] for event in events if event.get("query")]

    context: dict[str, Any] = {
        "v": 1,
        "corpus": corpus,
        "source": sources.pop() if len(sources) == 1 else "other",
        "docs": docs,
    }
    if queries:
        context["query"] = queries[-1]
    return context
