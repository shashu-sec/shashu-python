# Changelog

All notable changes to SHASHU (Python SDK) are documented here.
This project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.3.0] — 2026-11-27

Changed: trace ids the SDK creates are now the 32-character standard form
(lowercase hex, no dashes), the form the gateway stores, so an id you read from
the SDK finds the same trace in SHASHU. A trace id you pass in is still sent
unchanged.

Docs: "One trace for a run of calls" explains how to keep several calls in one
trace with `tracer.span()`. Calls outside a span still get a trace each.

## [1.2.0] — 2026-11-26

BREAKING: framework state keys are now `shashu_session_id` / `shashu_trace_id`.
The previous names are not read.

Provider pass-through errors are recognised by `SHASHU Provider Error:` (needs a
gateway that sends it). There is no fallback to the previous prefix.

SHASHU keys start `shashu_sk_`. Metadata, docs, and package URLs no longer
carry the previous product name.

Fixed: after a request has been sent, a dropped connection is
no longer retried automatically (avoids running the same request twice).


## [1.1.1] — 2026-11-25

Fixed: when the gateway was busy and the SDK retried, the retry could be sent
without the retrieval declaration. The request (body, headers, and
`shashu_metadata`) is now built once per logical call and only re-sent.

## [1.1.0] — 2026-11-25

Wire names moved to SHASHU (requires a SHASHU gateway); key prefix `shashu_sk_` unchanged.

Retries when the gateway says busy (Retry-After + jitter, default 2 retries, configurable).

The one-shot `pass_expired` retry is unchanged and does not stack with busy-retry
(busy is 429/503 with `x-should-retry` and/or `Retry-After`; `pass_expired` is a
401 with that code). Patched OpenAI clients set `max_retries=0` so the vendor
client does not also retry.

`x-shashu-hop-ticket` is not sent (1.0.0 never sent it). Planned for a later
release.

### Breaking

- Environment variables are `SHASHU_API_KEY` / `SHASHU_BASE_URL` / `SHASHU_DISABLE`
  only. The `the old environment-variable names` fallbacks are removed.
- Request headers, response headers and body fields use SHASHU names only
  (`x-shashu-*`, `Shashu-Version`, `shashu_metadata`, body `shashu` /
  `error.shashu`). Previous header and body names are neither sent nor read.

## [1.0.0] — 2026-11-14

Rename and cloud-pass sign-in. Keys (`shashu_sk_…`) keep working exactly as before.
Published on PyPI as shashu-ai; import name is shashu.

### Fixed: the pass retry now fires (pass refusals are read by code)

The gateway refuses a cloud pass with HTTP 401, a fixed `error.code` and its own
sentence. The SDK used to look for six "Pass refused: …" sentences the gateway
never sends, so the one-time retry on an expired pass never happened.

- `pass_expired` (pass mode only): the cached pass is dropped, a new one is
  fetched, and the request is retried **once** (streaming: only before any byte
  has arrived).
- Every other pass refusal (`pass_provider_not_set_up`, `pass_not_licensed`,
  `pass_wrong_audience`, `pass_wrong_issuer`, `pass_unknown_agent`) is raised as
  `ShashuAuthenticationError` with `.code` set and the gateway's message
  unchanged. No retry.
- A 401 with no such code (an older gateway) is not retried. Key mode is
  unchanged.
- New constants: `PASS_CODES` and `PASS_PROVIDER_NOT_SET_UP`, `PASS_NOT_LICENSED`,
  `PASS_EXPIRED`, `PASS_WRONG_AUDIENCE`, `PASS_WRONG_ISSUER`, `PASS_UNKNOWN_AGENT`.

### Added: `token_provider` (cloud pass)

`Shashu`, `AsyncShashu`, `shashu_http_client` and
`shashu_async_http_client` take a callable that returns the current short-lived
pass from the customer's own cloud. The SDK never calls Entra, Google or AWS.
Give either a SHASHU key or a token provider, not both. The pass is cached until
60 seconds before JWT `exp`, refreshed under one lock, and retried once on an
HTTP 401 whose body is one of the six gateway `Pass refused:` messages. Streaming
retries only if no bytes have arrived. Policy blocks (403) are never retried.

`patch_openai`, `patch_anthropic`, `patch_google_generativeai` and `patch_all`
are key only for now.

### Changed: package name, licence, env, public names

Distribution name is `shashu-ai` (PyPI); import package is `shashu`, version `1.0.0`, Apache-2.0.
Environment variables are `SHASHU_*` first, then `the old environment-variable names` (warn once).
Public type, function and exception names are SHASHU (`Shashu`, `AsyncShashu`,
`ShashuError`, `shashu_http_client`, `shashu_decision`, …). Wire names
(`x-shashu-*`, `shashu_metadata`, `shashu_sk_`) are unchanged.

## [0.17.0] — Unreleased (dated at publish)

Everything merged since 0.16.1. Additive: no existing call changes shape.

### Fixed: a 200 block with the header switched off reports its status

With `contract_version=None` the gateway may serve the legacy 200 block, and
`Shashu` / `AsyncShashu` raise `ShashuContentFilterError` on it, as
before. The error's `status_code` was `None`; it is now `200`, as the class
documents and as the Node, Java and .NET SDKs report. `finish_reason` is still
`"content_filter"`, and the default (the header sent) is unchanged: there a
block is the 400 with `status_code` 400.

### Added: `declare_memory` / `memory_scope` (memory_context.v1)

Declare the memory items your app binds into a prompt, beside
`declare_retrieval` / `retrieval_scope`:

```python
from shashu import declare_memory, memory_scope

with memory_scope([{"id": "m1", "preview": "User prefers UTC."}], store="agent_notes"):
    client.chat.completions.create(...)
```

`declare_memory(items, *, store, scope="agent", source="sdk")` adds them to the
next request's `shashu_metadata.memory_context`; `memory_scope` does the
same for the requests inside the `with` block. `contracts/memory_context.v1.schema.json`
is vendored, and shashu AI's memory protection checks the declared items as
recalled memory. Collectors for specific memory libraries are not included.

### Added: reading file, memory and route-policy results (FILE-06)

The gateway's decision now carries per-file results, memory results and a
route-policy block (`contracts/decision-envelope.v1.md`, contract
`2026-10-01`). They are readable, read-only, off the decision:

* **Files** — `d.attachments`, `d.files_unverified`, `d.files_blocked`. Body first; on a header-only (streaming) response the
  counts come from `x-shashu-attachments` and `attachments.carrier` says
  `"header"`. `files_unverified` is `not_inspected + scanned_partial`.
* **Memory** — `d.memory`, `d.memory_blocked`, `d.memory_recalls_flagged`, `d.memory_coverage`.
* **Route policy** — `d.route_policy`, and `err.route_policy` on the refusal, so an app can
  say "route X is not approved for PHI" without parsing the message.
* **`MemoryWriteBlocked`** — a subclass of `ShashuPolicyViolation`, raised for a 403 whose
  decision reports a blocked memory write. Existing `catch` clauses for the
  parent still catch it.
* **Nothing unknown throws.** An unknown code, reason, field or attachment
  state is read, not raised on: an unknown state is `AttachmentState`
  unknown with the wire value on `raw_state`. No reason vocabulary is held.

New public names: `Attachments`, `Attachment`, `AttachmentFinding`, `AttachmentState`, `MemoryActivity`, `MemoryItem`, `RoutePolicy`, `MemoryWriteBlocked`. The block helper is unchanged — every new refusal
is `refuse`, not `block`. `contracts/sdk-surface.v1.md` is amended to match.

The gateway's memory refusals today refuse a recalled memory, a request that
relies on provider-kept history, or a suspicious instruction change. A blocked
memory *write* is stripped from a delivered reply (`d.memory_blocked` = 1)
rather than refused, so those refusals raise `ShashuPolicyViolation`, whose
decision carries the memory block and whose message is the memory sentence.

### Contracts

* `contracts/decision-envelope.v1.md` vendored from shashu-ai #1145 (#26),
  and the gateway pages re-vendored after the families and block-rule changes.
* `contracts/sdk-surface.v1.md` refreshed: every shashu AI SDK now sends
  `SHASHU-Version: 2026-09-01` by default (Python has since 0.15.2), what
  that changes for a caller, and the opt-out (`contract_version=None`).

### Tests

* openai 3.19.1 sends one `Authorization` line, not two; the header test
  follows it (#28).

## [0.16.1] — 2026-09-15

Package metadata only. No code change from `0.16.0`.

* The PyPI page no longer lists a source repository link. Shashu is closed
  source, and the link pointed at a private repository that returned 404.

## [0.16.0] — 2026-09-13

One behaviour change. Read the first section before upgrading from `0.15.2`.

### Upgrading from 0.15.2: session limits can start firing, with no change on your side

**`Shashu()` and `AsyncShashu()` traffic now carries a client-sent
`x-shashu-session-id`.** Until now it carried none, and the gateway filled in
a *derived* id for display only. The gateway's **session-window scan** (which
inspects a session's turns together, not one request at a time) and its
**per-session scan budget** (cumulative scan time per session; when a session
exceeds it, further requests are treated as not fully inspected and handled
fail-closed under your posture) **act only on a client-sent session id, never
on a derived one.** So they never applied to this traffic. From `0.16.0` they
do.

That means an application you have not changed can, after upgrading, see
blocks or refusals that never occurred on `0.15.2` — most likely on a
long-lived client whose requests all share one session. Before rolling this
out, check the session settings in the security profiles your agents use.

**How sessions are assigned now:**

* **One session per client.** A client mints its session once, when it is
  constructed, and every request it makes joins it — unless that request passes
  `create(..., session_id=...)`.
* **A long-lived client shared across users or conversations (a web service)
  must pass `create(..., session_id=...)` on each request.** Otherwise every
  user's traffic is one session, and one session's limits are shared by all of
  them.
* **`Shashu(..., session_id=...)` at construction is a default.** A captured
  inbound A2A session (`capture_incoming` / `tracer.incoming`) still overrides
  it, so a process serving a flow keeps that flow's session.
* **`create(..., session_id=...)` is an instruction, and it wins** — over the
  client's session and over a captured A2A session — for that one request only.

There is no switch to turn this off in this release.

### The constructed client sends a session id — every run was one session

`Shashu()` and `AsyncShashu()` sent no `x-shashu-session-id` unless
they were serving a captured A2A flow. The gateway then derives a session from
the agent id and the first system-or-user message — and an agent's first
message is usually a **static system prompt**, so every run of that agent
derived the SAME id and every run merged into one row on the Sessions screen.
Found live: one agent, one `derived-…` session, nine hops from unrelated runs.

The client now mints a session id **once, at construction**, and sends it on
every request, exactly as `shashu_http_client()` already did:

* **One client is one session.** Every request the client makes — every hop of
  a tool loop — joins it. Two clients are two sessions.
* `Shashu(..., session_id="...")` / `AsyncShashu(..., session_id="...")`
  uses yours instead.
* **`create(..., session_id="...")` overrides it for that one request** and does
  not change the client's session.
* **A captured inbound A2A session still wins** over the client's own session,
  so a process serving a flow still propagates it. Only a per-request
  `session_id=` overrides that.
* Trace ids are unchanged.

**Which to use.** A client constructed per agent run (a script, a job, one
conversation) needs nothing. **A long-lived client shared across many users —
a web service — must pass `create(..., session_id=)` per request**, or every
user's traffic joins the one session the client minted at startup.

**What you may notice.** Sessions that used to be one `derived-…` row split into
one row per client — and session limits now apply (first section).

`shashu_http_client()` / `shashu_async_http_client()` behave as before;
their session is now resolved by the same code path as the constructed client's.

`build_shashu_headers()` gains two optional arguments, `session_id` and
`origin_session_id`. Called without them it sends no session at origin, as
before.

## [0.15.2] — 2026-09-08

Two fixes about which id and which contract a request declares. Behaviour
change: a block that used to arrive as a 200 now arrives as a raising 400.

### The client now declares the contract version (and a block finally raises)

`0.15.0` began asking the gateway for the `explicit` block encoding, and the
gateway was **discarding the request unread**. Encoding is resolved only within
a contract version, and with no `SHASHU-Version` header the gateway resolves
to its `legacy` contract, which has exactly one block shape: a **200** carrying
refusal prose. Through a framework we do not own, that 200 is handed to the
caller as an ordinary answer — no exception, nothing to catch. Blocked content
read like a model that had nothing to say.

Every path now sends `SHASHU-Version: 2026-09-01` by default — the direct
client, the async client, and `shashu_http_client()` /
`shashu_async_http_client()` — so a block arrives as a 400 that raises
`openai.BadRequestError` and that `is_shashu_block()` recognises.

A documented default, not a hardcode: `contract_version="..."` pins another and
`contract_version=None` sends no header, taking your tenant's account default.

**If you rely on blocks arriving as a 200**, pass `contract_version=None` (or
`"legacy"`) and nothing changes for you.

### `Decision` tells the per-hop id from the record id

On a tool loop every hop read the same `Decision.id`, so a block could not be
told from its siblings. Two new fields, and **`Decision.id` is unchanged**:

* `Decision.request_id` — the per-hop value (`x-shashu-request-id`),
  distinct on every hop. **It does not resolve to an audit record**: the
  gateway writes that value to no table. Use it to tell hops apart.
* `Decision.trace_id` — the flow's trace, the same value as `Decision.id`,
  under a name that says which it is.
* `Decision.id` still carries the value that *does* resolve to a stored
  record, so nothing reading it starts pointing at nothing.

Making a block point at its own audit row needs a gateway change first — the
per-request audit key (`transaction_id`) is on no response header today.

### LangChain: a decision read through headers is partial

Documented, not changed. On the LangChain path only the header carrier
survives, so `versions`, `message` and `altered` read `None`. On an
`allow_altered` you can say *that* text was edited and not *what*. See the
README's LangChain section.

## [0.15.1] — 2026-09-08

**This is the release PyPI gets.** The index has been serving `0.10.0`; every
version between it and this one was merged and never published, so the upgrade
in front of most readers is `0.10.0 → 0.15.1` in one step. The first section is
that upgrade and nothing else.

## Upgrading from 0.10.0

> **Upgrading past 0.15.1?** `0.16.0` changes which session a `Shashu()` /
> `AsyncShashu()` request joins — each client is now its own session. See
> the `0.16.0` entry above; a shared long-lived client should pass
> `create(..., session_id=)` per request.

### The one thing that breaks a running application

**`0.11.0` removed the default gateway hostname.** A `0.10.0` process that never
configured an address kept working, because the SDK filled one in — a
vendor-branded host nobody in your organisation chose. There is now no default
and the SDK will not guess one, so that same process raises at startup instead
of quietly sending your prompts somewhere:

```
ShashuConfigError: SHASHU gateway address is not configured, so
patch_all() has nothing to route to. Pass base_url=... to patch_all(), or set
the SHASHU_BASE_URL environment variable. SHASHU is self-hosted: the SDK
has no default address and will not guess one.
```

The fix is one line — point it at your own gateway:

```bash
export SHASHU_BASE_URL="https://your-gateway.internal"
```

or pass it explicitly: `Shashu(base_url="https://your-gateway.internal",
api_key="shashu_sk_...")`. It is raised **before** anything is patched and before
any request is sent, so a misconfigured process fails at startup rather than in
production. Three constants went with the default and have no replacement, by
design: `DEFAULT_SHASHU_BASE_URL`, `DEFAULT_shashu_ANTHROPIC_BASE_URL`,
`DEFAULT_shashu_GEMINI_BASE_URL`.

If you call `patch_all()` somewhere with no gateway — a test, a build step — set
`SHASHU_DISABLE=1` there rather than deleting the call. That switch is also
new in `0.11.0`, and makes every entry point a clean no-op.

### The second break, and it is silent

**`0.12.0` changed which exception a content block raises.** A DLP, jailbreak or
prompt-injection block arriving as HTTP 400 used to raise
`ShashuBadRequestError` — "your request was malformed" — which sent callers
to fix a payload that was never the problem. It now raises
`ShashuContentFilterError`, the same type the 200 encoding has always raised.

The two are **siblings** under `ShashuError`, not parent and child, so
`except ShashuBadRequestError` no longer catches a block and an unchanged
adapter falls through to whatever handles the base class. If you wrote error
handling against `0.10.0`, add a `ShashuContentFilterError` branch **before**
your `ShashuBadRequestError` one. Callers who catch `ShashuError`, or who
already had a content-filter branch for the 200 encoding, need no change.

### What you gain across the gap

* **Declare what you retrieved.** `declare_retrieval(docs, corpus=..., query=...)`
  and `retrieval_scope(...)` tell the gateway which documents were bound into a
  prompt, so a RAG answer is auditable against its sources instead of arriving
  as an opaque wall of text. One line for LangChain and LlamaIndex users:
  `shashu.middleware.langchain.install(corpus=...)` collects it for you.
* **Read the gateway's decision, instead of guessing from the content.**
  `shashu_decision(result_or_error)` returns all six outcomes — `allow`,
  `allow_altered`, `not_checked`, `block`, `refuse`, `fail`. **`allow_altered`
  is the one that was previously invisible**: you were delivered an answer that
  policy had EDITED, and nothing in the response said so. `decision_from(body,
  headers)` reads the same thing off plain carriers when there is no object of
  ours to hand it — which is the LangChain case.
* **Recognise a block portably.** `is_shashu_block(err)` answers yes or no
  about any exception you are holding, including a provider SDK's own error
  type. It inspects; it patches nothing and replaces nothing, and it fails
  closed.
* **Govern a framework agent with nothing patched.** `shashu_http_client()` /
  `shashu_async_http_client()` return an `httpx` client to hand to
  `ChatOpenAI`, LlamaIndex's `OpenAI`, or any OpenAI-compatible SDK's
  `http_client=`. It carries our transport and headers, so a LangChain agent is
  attributed, traced, and able to declare its retrieval.
* **Run-time patching is deprecated, and nothing breaks today.** `patch_all()`
  and friends still work, unchanged, and now emit a `DeprecationWarning` naming
  the replacement. **Removal is scheduled for a future major release.** The
  replacement is the direct `Shashu` / `AsyncShashu` client, which this
  SDK has always had. Enterprise security review rejects rewiring another
  company's library inside a customer's process; the injected-client shape is
  what the other Shashu SDKs already ship.

### Also in the gap, and worth knowing

* **`patch_anthropic()` no longer dies on a fresh install** (`0.12.1`). From
  `anthropic` 1.0.0 that package moved to the `httpx2` distribution and
  isinstance-checks its `http_client`, so `pip install shashu-ai anthropic`
  gave every new customer a `TypeError` on their first patched client.
* **A policy block on a patched client used to reach the caller as a connection
  error** (`0.12.0`). The exception was raised inside the httpx transport, where
  both provider SDKs turn anything unexpected into `APIConnectionError` — so a
  block looked like a network fault.
* **`error.code` dispatch describes what the field actually holds** (`0.12.0`).
* **A successful patch writes one `INFO` line** naming each symbol it rebound
  and the address it now points at (`0.11.0`). Symbol names and the base URL
  only — never a key, never a header value.
* **Your provider API key does leave your process** (`0.12.2`). `patch.py` used
  to say it did not. It does: both provider SDKs build their auth header at
  request time from the `api_key=` you passed their constructor, downstream of
  everything a patch can reach. No behaviour changed; the documentation was
  wrong and is now pinned by a test.
* **Uncollected span telemetry no longer looks like healthy telemetry**
  (`0.14.0`). A process buffering spans with no gateway address configured now
  says so once, instead of looking identical to one whose spans were arriving.
* **The public surface is frozen** (`0.12.0`) and a test holds it there, so a
  name cannot leak into the API by accident.

---

## Fixed — a LangChain customer could not tell "no decision" from "decision thrown away"

The only change in `0.15.1`, and the only reason it is not `0.15.0`.

`ChatOpenAI` must be constructed with `include_response_headers=True` or the
decision never reaches you. LangChain drops the body carrier on this path
(measured: `openai` keeps the top-level `shashu` object on
`ChatCompletion.model_extra`, and LangChain's `_create_chat_result` builds
`response_metadata` from a fixed key list that does not include it), and with
the flag off it drops the headers too. The result is silent: no error, no
exception, no empty answer to notice — `block` and `allow` both read `None`.

The README now leads its LangChain example with the flag and says in one
sentence what happens without it. In addition, the SDK now emits **one warning
per process** when it can see this has actually happened.

**It cannot fire on a gateway that simply does not emit a decision yet**, which
`contracts/decision-envelope.v1.md` calls today's behaviour everywhere. That is
not a claim about intent — the two states are told apart from two observation
points, because measurement showed they are not the same on the wire:

| state | carrier on the wire | carrier at the caller |
|---|---|---|
| gateway emits, flag on | yes | yes |
| gateway emits, flag OFF | **yes** | no |
| gateway silent, flag on | no | no |
| gateway silent, flag off | no | no |

Row 2 is the defect and it is the only row where this process has seen an
`x-shashu-decision` arrive AND `decision_from()` was handed nothing to read
it from. Both halves of that conjunction are required, so rows 3 and 4 stay
silent. Note that "a response carrying no decision carrier at all" is rows 3
and 4, not row 2 — warning on that condition would fire on exactly the case it
must not.

Mirrors `0.14.0`'s tracer fix rather than inventing a second pattern: one
`logger.warning` on the `shashu.decision` logger, from a module-level flag.
`tests/test_dropped_carrier_warning.py` proves the warning and all four silent
states.

## [0.15.0] — 2026-09-08

The framework path. 0.14.0 made the SDK's OWN client work end to end; this
release makes a LangChain agent work, without patching anything. Additive: no
signature changes, nothing to fix on this upgrade.

### The problem

A LangChain agent never touches `shashu.Shashu`. It uses `ChatOpenAI`,
which is `openai` underneath, so the retrieval joiner is not mounted, the
`x-shashu-*` headers are never built, and — measured, not assumed — the
decision does not reach the caller at all.

### `shashu_http_client()` / `shashu_async_http_client()`

The seam every OpenAI-compatible SDK already offers:

```python
from shashu import shashu_http_client

llm = ChatOpenAI(
    base_url=f"{GATEWAY}/v1",
    api_key=AGENT_KEY,
    http_client=shashu_http_client(api_key=AGENT_KEY),
    include_response_headers=True,
)
```

It returns an `httpx` client carrying **the same transport** `Shashu` mounts
— imported, not reimplemented — plus the header set `context.py` builds. Trace
and session ids are minted once at construction, so every hop of an agent's
tool loop lands in ONE session in the audit screen.

The joiner's four properties are re-proven against a client built by this
factory rather than assumed to be inherited
(`tests/test_http_client_factory.py`): zero allocation on an empty bus,
explicit beats ambient, snapshot-and-clear, prefer a miss over a merge. A
caller-supplied `transport=` is never replaced.

It also sends `SHASHU-Block-Encoding: explicit`, so a block comes back as a
400 naming the finding rather than a 200 whose empty content looks like a model
that had nothing to say. A **default, not a hardcode** — pass
`block_encoding="..."` or `block_encoding=None`.

### `decision_from(body, headers)` is now public

On the LangChain path there is no object of ours to read. Measured against
langchain-openai 1.6.1 / openai 3.9.0:

* `openai` keeps the top-level `shashu` object on
  `ChatCompletion.model_extra`, but LangChain's `_create_chat_result` builds
  `response_metadata` from a fixed key list, so **the body carrier never
  reaches the caller**;
* the **headers do**, whole, via `ChatOpenAI(include_response_headers=True)`.

So the existing parser is exposed over the two plain carriers:

```python
message = llm.invoke(...)
d = decision_from(None, message.response_metadata["headers"])
if d is not None and d.is_altered:
    log.warning("policy edited this response")
```

There is no second parser. Absence still returns `None` — not a synthesised
`allow`.

### Fixed: `is_shashu_block()` said "not a block" on a real provider error

`shashu_decision()` looked for the parsed body under `response_body`, which
is OUR attribute name on `ShashuError`. `openai` calls it `body`. So a block
whose envelope rode in the BODY and not in the headers — a supported state —
answered **False** when the caller was holding the `openai.BadRequestError`
that LangChain raises. That is blocked content reported as delivered, the exact
asymmetry the function documents.

Both attribute names are now read, ours first, and the `content_filter` legacy
marker is looked for at both depths `openai` may unwrap it to. Still no copy of
the block-code vocabulary anywhere: block-ness is carried by `decision`.

### `examples/langchain_agent_demo.py`

A runnable, non-streaming LangChain agent with two function tools, printing one
trace id and then three lines: an allow, an `allow_altered`, and a block named
by its finding code. Driven end to end against the mock gateway in
`tests/test_langchain_agent_demo.py`.

One thing it documents, measured against langgraph 1.2.11: a
`declare_retrieval()` made INSIDE a graph node does not reach the wire — every
node runs in its own `contextvars.copy_context()`. A copy inherits what was
already set, so **declare where you retrieve, in the flow that calls the
agent**.

## [0.14.0] — 2026-09-08

Three things a customer could not do on the documented integration, and now
can. Everything here is additive: no signature changes, no behaviour changes to
an existing call, and nothing to fix on this upgrade.

### Retrieval declarations now work on the direct client

`declare_retrieval()` and `retrieval_scope()` reached the wire from a **patched**
provider client and from nothing else. On `Shashu` / `AsyncShashu` — the
integration this SDK has recommended since 0.13.0 — a declaration was recorded
and never sent: the request body carried no `shashu_metadata` at all. So the
recommended integration could not declare the thing the product exists to see.

`Shashu` and `AsyncShashu` now mount the joining transport themselves. No
patching is involved and nothing has to be passed to the call:

```python
tg = Shashu(base_url="https://your-gateway.example", api_key="shashu_sk_...")

docs = vectorstore.similarity_search(question, k=5)
declare_retrieval(docs, corpus="policy_docs_v2", query=question)

tg.chat.completions.create(model="gpt-4o-mini", messages=build(docs, question))
```

What holds, unchanged from the patched path and proven against the constructed
client rather than assumed:

* **Nothing is allocated when nothing was declared.** With an empty bus the
  bytes on the wire are byte-for-byte a plain `httpx` client's, and the body is
  never parsed.
* **A declaration is consumed by the request that sends it**, never the next.
* **`rag_context=` always wins.** Pass it explicitly and the ambient
  declaration is discarded, not deferred to your next call.
* **An unreadable declaration sends nothing** rather than filling the gap from
  anything else. A miss is visible at the gateway and fixable; a merge would
  put another unit of work's documents on this request's audit row.
* **Caps are the contract's** — 64 documents, 2048-character previews, 8
  declarations, newest kept.
* **A transport you passed yourself is never replaced.** `Shashu(...,
  transport=yours)` keeps yours. The joiner is a default, not an override —
  such a client does not attach declarations, which shows at the gateway as an
  undeclared request rather than as somebody else's documents.

### You can read the gateway's decision

The gateway answers with a **decision**, not just content, and Python read
neither carrier it arrives on. `allow_altered` — we delivered the answer after
policy EDITED it — was invisible; on a 200 the SDK could detect only a block,
and only through `choices[0].finish_reason`.

`shashu_decision(response_or_error)` returns a `Decision` with all six
values — `allow`, `allow_altered`, `not_checked`, `block`, `refuse`, `fail` —
read from **both** carriers: the top-level `shashu` object in a 200 body
(nested inside `error` on an error) and the `x-shashu-*` response headers,
which are the one placement that is never switched off. The names come from
`contracts/decision-envelope.v1.md`, newly vendored beside the schema.

```python
d = shashu_decision(response)
if d is not None and d.is_altered:
    log.warning("policy edited this response: %s (%s)", d.altered, d.code)
```

**`None` when the gateway sent no decision, and that is common today.** The
envelope is not emitted on every surface yet, and a `legacy` account is served
the headers with the body object withheld. `None` is not a decision: it is not
`allow` and it is not a failure, and a response carrying neither carrier
behaves exactly as it did in 0.13.0. This is additive — safe now, live the day
the gateway's grammar flips land.

An **unrecognised** `decision` value is read as `block`, matching the gateway's
own rule; the wire value is kept on `Decision.raw_decision`. `Decision.code`
names the finding — log it, but do not branch on it: that vocabulary grows.

### You can recognise a block portably: `is_shashu_block(err)`

Run-time patching used to give you this. The replacement is one exported
predicate you call inside your own `except`:

```python
try:
    response = tg.chat.completions.create(...)
except Exception as err:
    if is_shashu_block(err):
        return "That request was blocked by your organization's policy."
    raise
```

It **inspects** an error and answers yes or no. It patches nothing, wraps
nothing and replaces nothing, and it is safe to call on any exception,
including one with no connection to Shashu.

It **fails closed**: a Shashu block signal it cannot fully parse — an
unrecognised decision, or a reason code newer than your SDK — answers `True`.
It holds no copy of the reason-code list, because block-ness is carried by
`decision` and by nothing else. (`_error_for_response` fails OPEN as to
block-ness, deliberately and correctly — it decides whether to REPLACE the
provider's own error, where a false positive would break `except` clauses you
already have. Both functions now carry that argument in a comment
cross-referencing the other; the two directions had already caused confusion.)

### Uncollected telemetry no longer looks like healthy telemetry

`tracer`'s span flush no-ops when no gateway address is configured. That is
correct — SHASHU is self-hosted and there is no address to guess — but it
was silent, so a process buffering spans it would never send looked identical
to one whose spans were arriving. It now emits **one** warning per process,
naming how many spans were discarded and how to configure an address. It names
no hostname (there is none to suggest), stays silent when the buffer is empty,
and stays silent under `SHASHU_DISABLE=1`, which is a deliberate choice
rather than an accident to report.

### Public surface

Three names added — `Decision`, `shashu_decision`, `is_shashu_block`.
`contracts/sdk-surface.v1.md` and `tests/test_surface.py` are updated together,
as that contract requires. **The gateway repository holds the canonical copy of
that file and needs the identical addition**; there is no cross-repo sync, so
it is a manual paired change.

## [0.13.0] — 2026-09-07

### Deprecated — run-time patching. Nothing breaks today.

`patch_all()`, `patch_openai()`, `patch_anthropic()` and
`patch_google_generativeai()` are deprecated. They keep working, unchanged, and
are still covered by the suite; each now emits a `DeprecationWarning` naming
this version, the reason and the replacement. **Removal is scheduled for a
future major release** — there is nothing to fix in a running application on
this upgrade.

**The reason, plainly.** These functions rewire another company's library at
run time, inside the customer's process: `openai.OpenAI.__init__`,
`anthropic.Anthropic.__init__`, `anthropic.resources.messages.Messages.create`
and `_make_status_error` are rebound after import. Enterprise security review
rejects that shape — after the call the audited artefact is no longer the
library the customer installed, and nothing at the import site says so. A
programme decision ruled it out for every Shashu SDK; Java and .NET already
ship the injected-client shape, and Python is the one that never satisfied it.

**The replacement is not new code.** `shashu.Shashu` and
`shashu.AsyncShashu` are the direct clients this SDK has always had — you
construct one, point it at your gateway, and pass it around. Nothing global
changes, no import is rebound, and two clients aimed at two gateways coexist in
one process:

```python
from shashu import Shashu

tg = Shashu(base_url="https://your-gateway.example", api_key="shashu_sk_...")
tg.chat.completions.create(model="gpt-4o", messages=[{"role": "user", "content": "Hello"}])
```

**README.md is re-led around it.** The direct client and explicit configuration
are now the documented integration; every example in the document — context
headers, Gantt `workflow_step`, retrieval — is written on the client and needs
no patch. The patch sections are kept, moved to the end under
*Run-time patching (deprecated)*, and the "Monkey patch existing OpenAI code"
heading is retired.

**One thing a reader should know about retrieval.** `declare_retrieval()`,
`retrieval_scope()` and the LangChain / LlamaIndex collectors are **not**
deprecated and are unchanged. The transport that attaches what they record to
an outgoing request is installed by the patchers, so today the patched path is
the one they reach the wire on — measured, not assumed: a `declare_retrieval()`
before a direct-client call produces a request body with no
`shashu_metadata`. On the direct client, pass `rag_context=`, which is the
explicit path and has always won over an ambient declaration anyway. Closing
that gap is its own change, deliberately not folded in here.

### Unchanged

No behaviour change of any kind. `patch_*` still resolves its address the same
way, still raises `ShashuConfigError` on an unset one, still emits the single
INFO line, still installs the retrieval joiner, and the refusal hook that types
a gateway block as a Shashu exception is untouched — it lives on the patched
path and keeps working for as long as that path exists. `SHASHU_DISABLE=1`
still makes every patcher a no-op that raises nothing; the deprecation warning
is emitted before that check, so the notice does not appear in one environment
and vanish in the next.

Pinned by `tests/test_patch_deprecation.py`: the warning is raised by all four
entry points and names version, reason and replacement; it is reported against
the caller's frame (a wrong `stacklevel` would silence it under Python's default
filter); and the entry points still route, still instrument and still reach a
gateway.

## [0.12.2] — 2026-09-07

### Documentation — where your provider API key actually goes

No behaviour change. `patch.py` said provider headers "are NOT injected — the
gateway injects them server-side". That reads as *your Anthropic/OpenAI key
never leaves your process*, and it is not true. This release corrects the
record; a test now pins the behaviour so the docstring cannot drift from it
again.

**What actually happens.** Both provider SDKs build their auth header at
**request** time from the `api_key=` you pass to the constructor — downstream of
`default_headers` and `extra_headers`, which is everything our patch can reach.
So a patched `anthropic` client sends `x-api-key: <your Anthropic key>`
alongside our `Authorization: Bearer <shashu_sk_...>` on every call. Measured on the
wire against a real HTTP hop, on anthropic 0.125.0 and 1.4.0, with and without
0.12.1's httpx2 fix — this is pre-existing, not new.

**What the gateway does with it: nothing.** It resolves the upstream provider
key from its own configuration (the provider record, a DB secret, or a
well-known env var) and builds the upstream request's headers from scratch, so
the key that authenticates to Anthropic or OpenAI is the operator's, not yours.
Traced in the gateway on 2026-09-07: nothing reads the inbound `x-api-key`
header at all, the audit row has no headers column, and the single place that
copies the whole inbound header set keeps only `x-trustlog-*` keys, each through
a redactor whose deny-list covers `x-api-key` and `authorization`. Your provider
key is not written to an audit row, to `metadata_payload`, to the ClickHouse
mirror, to a log line, or into an exception message.

### Known — `patch_openai()` sends two `Authorization` headers

Found while establishing the above, **not fixed here** because the fix changes
the wire. `openai` builds `Authorization` (capital A) from `api_key=` and merges
our lowercase `authorization` into a plain dict, so both keys survive and both
lines go out. An ASGI server lowercases them and the gateway reads the **first**
— your OpenAI key — so:

- `openai.OpenAI(api_key="<your OpenAI key>")` → **401 on every request**, and
  your OpenAI key is what the gateway hashes for the agent lookup (a SHA-256
  lookup that stores nothing; the 401 audit row's reason is the constant string
  `"Invalid SHASHU key"`).
- `openai.OpenAI(api_key="<your shashu_sk_ key>")` → both lines carry the same value
  and everything works. This is the working pattern today.

Pinned by `test_openai_sends_two_authorization_headers_callers_key_first` so a
change to it has to be deliberate.

## [0.12.1] — 2026-09-07

### Fixed — `patch_anthropic()` raised `TypeError` on every anthropic >= 1.0.0

`pip install shashu-ai anthropic` resolves to the latest `anthropic`, and from
**1.0.0** that package depends on **`httpx2`** — a separate distribution with
the same API and disjoint classes — whose client constructor isinstance-checks
its `http_client` argument. `patch_anthropic()` handed it an `httpx.Client`, so
a new customer's **first** patched client died before it existed:

```
TypeError: Invalid `http_client` argument; `httpx.Client` is from the `httpx`
package, but this SDK uses `httpx2`. Use `httpx2.Client` instead.
```

Measured 2026-09-07 by constructing a client under each release in a clean venv
— not read off a changelog:

| anthropic | 0.12.0 | 0.12.1 |
| --- | --- | --- |
| 0.39.0 (the declared floor) | constructs | constructs |
| 0.125.0 (**highest working**) | constructs | constructs |
| 1.0.0 (**lowest broken**) | `TypeError` | constructs |
| 1.4.0 (latest) | `TypeError` | constructs |

**`anthropic` is not pinned below 1.0, and `anthropic>=0.39.0` is unchanged.**
The patch now builds its http client in whichever distribution the provider
type-checks against, read off that SDK's own public `DefaultHttpxClient` rather
than from a version comparison — so it cannot drift from what the constructor
will actually accept, and a customer who needs `anthropic` 1.x is not held on an
old provider SDK to get Shashu. The retrieval joiner moved with it: the two
distributions have disjoint byte-stream base classes, so the rewritten request
body is now built in the same flavour as the request it rewrites.

**`patch_openai()` was never affected.** `openai` 3.0.0 depends on `httpx2` too,
but its client still accepts an `httpx.Client` — verified end to end on openai
3.8.0: our transport in use, `x-shashu-*` headers on the wire, `rag_context`
in the body. No `openai` pin changes either.

The `_make_status_error` refusal hook added in 0.12.0 is present with the
signature it rebinds on every version above, and on openai 1.0.0 / 2.54.0 /
3.0.0 / 3.8.0, so its quiet fallback is never taken in the supported range.

### Fixed — the tests that would have caught it

The real defect is that a **broken install passed CI**. No test constructed an
`anthropic` client, and CI never installed `anthropic` at all, so
`_apply_anthropic_patch` took its "package not installed" early return on every
run. `tests/test_patched_construction.py` now constructs an `openai` client and
a sync and async `anthropic` client through the patches and drives each to a
real request against the in-repo mock gateway; `anthropic` moved into the `dev`
extra; and the required `Test suite` job runs that file twice, once under each
httpx distribution, failing if either pass **skips** rather than runs.

## [0.12.0] — 2026-09-07

### Fixed — BREAKING for adapters: a 400 content block is no longer a `ShashuBadRequestError`

Under the gateway's `explicit` block encoding (the default at contract version
`2026-09-01`) a DLP, jailbreak or prompt-injection block arrives as **HTTP 400**
with `error.type: "content_filter"`. This SDK raised `ShashuBadRequestError`
for it — "your request was malformed" — so a caller with correct code was sent
to fix a payload that was never the problem, and the block never reached
whatever handles blocks.

It now raises **`ShashuContentFilterError`**: the same type the 200 +
`finish_reason: "content_filter"` encoding has always raised.

**`except ShashuBadRequestError` no longer catches a content block.** That is
the point of the change and it is the thing that breaks: an adapter written
against 0.10.0 or 0.11.0 that funnels blocks through its bad-request branch
stops seeing them there, and — because `ShashuContentFilterError` and
`ShashuBadRequestError` are siblings under `ShashuError`, not parent and
child — an unchanged adapter falls through to whatever handles the base class.
Adapters must add a `ShashuContentFilterError` branch **before** their
`ShashuBadRequestError` one. Callers who already catch `ShashuError`, or
who already have a content-filter branch for the 200 encoding, need no change.

The two encodings raise one type on purpose: which one a caller sees is chosen
by a request header or an account default the calling code may not control, so
raising different types would break an `except` clause on the day an operator
moved the default, with no change on the customer's side. `finish_reason` is now
optional on that exception (`None` on the 400 encoding) and `error.code` carries
the finding: `jailbreak`, `dlp`, `pii_output`, `secret`, `prompt_injection`.

`context_window_exceeded` is unchanged.

### Fixed — a policy block on a PATCHED client reached the caller as a connection error

`patch_openai()` / `patch_anthropic()` raised `ShashuPolicyViolation` from
inside the httpx transport, and **no caller ever saw it**. Both provider SDKs
wrap the whole transport call in `except Exception -> APIConnectionError`, so a
403 arrived as `openai.APIConnectionError` / `anthropic.APIConnectionError` — a
policy decision reported as a connectivity failure, and the one error class
those SDKs *retry* by default, so a deterministic block was sent three times and
wrote three audit rows before the caller was told anything.

It never got that far. The helper read `response.content` on a response the
provider SDK had not read yet and died with `httpx.ResponseNotRead` **before** it
could raise, so `ShashuPolicyViolation` was never constructed on that path at
all. Measured in-process on 2026-09-07 against openai 1.109.1 and
anthropic 0.125.0:

| through a patched client | 0.11.0 | 0.12.0 |
| --- | --- | --- |
| 403 | `openai.APIConnectionError` (`__cause__` `httpx.ResponseNotRead`) | `ShashuPolicyViolation` |
| 400 + `content_filter` | `openai.BadRequestError` | `ShashuContentFilterError` |

The conversion moved out of the transport and onto `_make_status_error`, the one
method both providers funnel every non-2xx through — after the body is read,
after retry classification, and outside the `except Exception` that swallowed the
old raise. **Only those two refusals are re-typed**: a genuinely malformed 400
stays `openai.BadRequestError`, a 429 stays `openai.RateLimitError`, a 500 stays
`openai.InternalServerError`, so an `except` clause a caller already has around a
patched client still works. `tests/test_patched_refusals.py` pins every row of
that table plus the four not-widened cases.

The transports no longer classify responses at all; they carry the retrieval
joiner and nothing else.

### Fixed — `error.code` dispatch describes, and accepts, what the field holds

`_dispatch_code` preferred `error.code` over the transport status "a string like
`"403"`". That is no longer the only thing the field can hold. Measured against
the gateway on 2026-09-07 it is one of four:

* a §3 **reason** — `jailbreak`, `dlp`, `egress_denied`, `auth_expired`, … — on
  every path served under contract `2026-09-01`;
* the **HTTP status as a string** — still live, and still the default: an
  account that sets no `SHASHU-Version` is served `legacy`, and every refusal
  the gateway's `HTTPException` handler renders carries `str(status_code)`
  whatever the version;
* the literal `"invalid_request"`, on a schema-invalid body on the LLM wire;
* **absent** — the 500 crash handler sends `error` as a bare string, and the
  Anthropic-shaped envelope on `/v1/messages` drops the field.

The preference is **kept**, because the second case is the default path. What
changed is that it is now honoured only for a value that is exactly three ASCII
digits in 100–599, instead of anything `int()` would swallow. `int()` accepts
`"4_0_3"` (PEP 515 separators), `" 403 "` and `"+403"`, so a reason code that
merely looked numeric would have been dispatched as somebody else's status —
`int("4_0_3") == 403` turned a content block on a 400 into a policy violation
nobody raised. The fail-closed property now belongs to the function rather than
to what `int()` happens to reject, and `tests/test_exceptions.py` pins all five
cases: content-filter 400, an unrecognised code on a 403, an unrecognised code
on a 400, no code at all, and a numeric-looking one.


### Added -- the public surface is frozen, and a test holds it there

`contracts/sdk-surface.v1.md` in the gateway repo now freezes the
customer-facing surface of all four Shashu SDKs: **two** public retrieval
functions and no third, `docs` first with `corpus` required and `query` /
`source` optional, and the config surface -- `SHASHU_BASE_URL`,
`SHASHU_DISABLE`, `ShashuConfigError` and its message verbatim.

Four SDKs will exist and two do. The code under the hood differs per language
and that is fine, but what a customer types must not, and the cheapest moment
to write that down is before Java and .NET are written rather than after.

**Nothing here changed** -- Python already conformed; Node was the SDK that had
drifted, and its third retrieval function is removed in `@shashu-ai/sdk`
3.0.0. What is new is `tests/test_surface.py`, which fails if the surface moves:
it asserts `__all__` is exactly the expected set (so a leaked export breaks the
build -- the defect this exists for), that every promised name resolves, that
`declare_retrieval` / `retrieval_scope` keep the documented argument order and
the `source="manual"` default, and that the config error matches the frozen
text, names `SHASHU_BASE_URL`, and contains no hostname.

One difference between the two SDKs is documented rather than "fixed": Python
renders the argument as the keyword form (`Pass base_url=... to patch_all()`)
where Node renders the option name (`Pass baseUrl to new Shashu()`). Every
other byte of that message is shared. It is the language's own calling
convention showing through, so the contract freezes it as a substitution with
both renderings quoted.


### Added — `declare_retrieval()`: retrieval declared where it happens

Until now, telling the gateway what a RAG application retrieved meant building
a metadata block and attaching it to the exact model call — so the declaration
had to be written at a place in the code that often knows nothing about the
retrieval, and every framework in between had to be threaded through by hand.

`declare_retrieval(docs, corpus=..., query=...)` is called right after the
retriever returns, anywhere. The declaration rides a `contextvars.ContextVar`
and the SDK's transports attach it to the next outgoing request as
`shashu_metadata.rag_context`. `retrieval_scope(...)` is the same thing
bounded to a `with` block.

It takes what retrievers already return — plain strings, dicts, LangChain
`Document`s, LlamaIndex nodes and `NodeWithScore`s, anything with a `.metadata`
— and normalises to the wire contract. Unreadable documents are dropped, never
stringified.

Guarantees, each with a test that has been seen to fail without it:

* Memory only. No disk, no logs, no spans. A preview's only destination is the
  body of the request to your own gateway.
* Consumed by the request it rides: retrieval declared for one call never
  reaches the next, and a declaration with no model call after it is discarded.
* Capped at the contract's 64 documents and 2048 preview characters, keeping
  the most recent.
* Explicit always wins: a body already carrying
  `shashu_metadata.rag_context` — from `rag_context=` or
  `attach_rag_context()` — is never rewritten.
* Nothing retrieved costs nothing: with an empty bus the transport returns on a
  single ContextVar read and the bytes on the wire are byte-for-byte what the
  unpatched client would have sent.
* `SHASHU_DISABLE=1` no-ops both the declaration and the attachment.

The wire shape is the gateway's `rag_context.v1` contract, vendored at
`contracts/rag_context.v1.schema.json` and validated against in the suite. That
copy is taken by hand today; `contracts/README.md` says so and pins its digest.

### Added — LangChain and LlamaIndex collectors: one line, no declaration

`shashu.middleware.langchain.install()` and
`shashu.middleware.llamaindex.install()` make `declare_retrieval()`
unnecessary for the two frameworks most RAG applications use. Every retriever
in the process declares what it returned, and the SDK attaches it to the model
call that follows. The collectors push to the same bus and never touch the
outgoing request.

What now works that did not before:

* **LCEL** (`retriever | prompt | llm`) — the previous callback handler
  re-injected documents into `invocation_params["extra_body"]` keyed by
  `parent_run_id`, which required the retriever and the model to share a run.
  Its own docstring told LCEL users to declare by hand instead. That keying,
  the `_inject` method and the `extra_body` mutation are gone.
* **A retriever called outside the model's chain** — retrieve here, call the
  model somewhere else entirely.
* **A worker thread.** The handler is registered through langchain-core's
  `register_configure_hook` with a ContextVar *default* rather than a `.set()`:
  a `.set()` at install time is invisible to any thread spawned afterwards,
  which would make the collector silently inert on a threaded server.

`install()` returns `False` — a clean no-op, not an ImportError — when the
framework is absent. Both arms are exercised: the conformance apps run against
real framework installs, and a subprocess suite runs the modules with the
imports blocked.

`lc_documents_to_rag_context()`, `nodes_to_rag_context()` and
`pop_pending_rag_context()` still work.

### Changed — double declarations de-duplicate

Installing a collector *and* calling `declare_retrieval()` for the same
retrieval no longer sends the documents twice. `build_rag_context()` drops
repeats of `(id, preview)`, keeping the first occurrence. Both events are
still merged — only the duplicate documents go, so a second event carrying
anything new still contributes it.

### Added — CI on pull requests

`.github/workflows/pr.yml` runs the suite and ruff on a bare `pull_request:`
trigger. Until now the only workflow ran the tests at publish time, so nothing
gated a merge. The jobs are deliberately unmarked and not required yet.

### Unchanged

`make_rag_context`, `attach_rag_context` and the `rag_context=` keyword behave
exactly as before.

## [0.11.0] — 2026-09-05

> **Breaking, deliberately.** A process that used to patch itself successfully
> with nothing configured now raises at startup. That is the point: it was
> never patching itself onto *your* gateway.

### Removed — the default gateway address

`DEFAULT_SHASHU_BASE_URL`, `DEFAULT_shashu_ANTHROPIC_BASE_URL` and
`DEFAULT_shashu_GEMINI_BASE_URL` are gone, along with the inline default in
the tracer's telemetry flush. All four resolved to a vendor-branded host.

Shashu is a **self-hosted** product. An operator's gateway is on their own
network; there is no address the SDK could correctly guess. What the fallback
actually did was take a process whose `SHASHU_BASE_URL` was misspelled,
unexported, or simply not yet set, and point its prompts — the ones the product
exists to keep inside the perimeter — at a host nobody in that organisation
chose. Silently, with a 200 back, and no line in any log saying where the
traffic went.

Resolution is now: **explicit `base_url` argument → `SHASHU_BASE_URL` →
raise**. Provider-specific overrides (`shashu_ANTHROPIC_BASE_URL`,
`shashu_GEMINI_BASE_URL`) still take precedence over `SHASHU_BASE_URL`.

### Added — `ShashuConfigError`

Raised when no address resolves, at patch time, before anything is rebound. It
subclasses `ShashuError` and carries no `status_code`, because nothing was
sent. The message names the environment variable and the constructor argument,
and deliberately names no hostname — there is no default to suggest.

```python
from shashu import ShashuConfigError
```

A missing *optional dependency* is still not a configuration error:
`patch_anthropic()` with the `anthropic` package absent remains a clean no-op,
as before, and is decided before the address is required.

### Added — `SHASHU_DISABLE=1`, a kill switch

Set it and every entry point returns cleanly having done nothing: `patch_all()`,
`patch_openai()`, `patch_anthropic()` and `patch_google_generativeai()` patch
nothing, the tracer buffers and flushes no spans, and no address is required.
`1`, `true`, `yes`, `on` (case-insensitive) all count.

It is for a platform team that needs to switch the instrumentation off in a
deployed service from the environment, without editing or redeploying that
service. It does not disable the direct `Shashu` / `AsyncShashu` client:
that is your own explicit call to your own gateway, not instrumentation.

### Added — one log line saying what was patched

A successful patch now emits a single `INFO` record on the `shashu` logger
naming each symbol it rebound and the address it now points at. A monkey-patch
that rewrites the base URL of a third-party client is exactly the kind of thing
a regulated buyer is entitled to see in a log, and until now it left no trace at
all.

It carries symbol names and the resolved base URL only — never an API key,
never a header value. `patch_all()` emits **one** line covering all three
patchers, not one per patcher.

### If you built against the old behaviour

- **You relied on the default host.** You were sending to a host you did not
  configure. Set `SHASHU_BASE_URL` to your gateway.
- **You imported `DEFAULT_SHASHU_BASE_URL`.** It is gone; there is no
  replacement constant, by design.
- **You call `patch_all()` in a test or a build step that has no gateway.** Set
  `SHASHU_DISABLE=1` there rather than deleting the call.
- **Your log volume matters.** The new line is `INFO` on `shashu.patch`; set
  that logger to `WARNING` to silence it.

## [0.10.0] — 2026-09-01

> **Why a minor bump and not a patch.** A patch release announces "nothing
> observable changed", and that is not true here: `ShashuBudgetExceededError`
> is no longer raised, the 401 documentation was inverted, and the retry policy
> now declines a status it used to accept. One `except` clause can stop firing.
> The version number says so.

**Three of these are wrong-since-`0.8.0`, published to PyPI on 2026-05-29** —
95 days. One field the SDK advertised has been empty that whole time, one class
of refusal has been misclassified, and one kind of 429 has been retried in a way
that made it worse. If you wrote error handling against this SDK, read
*[If you built against the old behaviour](#if-you-built-against-the-old-behaviour)*
below.

> **Baseline.** This release builds on `0.9.1`, whose A2A propagation work was
> published to PyPI on 2026-06-23 but lived only on an unmerged branch until it
> was landed on `main` (PR #2). Nothing from 0.9.1 is removed here — `capture_incoming`,
> `build_invocation_headers` and the clients' `agent_id` option all carry forward.

Everything below was verified against `sdks/e2e/capture_error_contract.py` in the
shashu repo, which drives a live gateway and records what it actually
sends. Nothing here is asserted from reading gateway source.

### Fixed — `scope` and `retry_after_seconds` were read one level too shallow

The 429 dispatch read `error.scope` and `error.retry_after_seconds`. The gateway
nests both under **`error.details.error`**: `RateLimitException` hands FastAPI a
dict detail, and the gateway's `HTTPException` handler repackages any dict detail
under `error.details`. Captured body:

```json
{"error": {"message": "error", "type": "invalid_request_error", "param": null, "code": "429",
           "details": {"error": {"type": "rate_limit_exceeded", "scope": "agent",
                                 "retry_after_seconds": 1,
                                 "message": "Rate limit exceeded (agent). Retry after 1 second(s)."}}},
 "choices": []}
```

Consequences of the old read, both now fixed:

- **`ShashuRateLimitError.scope` was `None` on every rate-limit rejection.**
  Nothing else populated it, so the attribute was permanently empty — a field the
  SDK advertised and never filled.
- `retry_after_seconds` looked correct only by luck: the body read returned
  `None` and the `Retry-After` header fallback supplied the value. It now comes
  from the captured field, with the header still used as a fallback.
- **`str(exc)` was the literal string `"error"`.** The outer `error.message` on a
  token-bucket rejection is that literal; the readable sentence is inside the
  detail. The exception message is now the readable one.

### Changed — 403 is no longer split by matching words in the message

`ShashuBudgetExceededError` was raised when `/budget/i` matched the 403
message. That is guessing from prose: it misfired on any policy denial whose
wording mentioned a budget, and would miss a real budget denial the moment
someone reworded the message. The gateway sends **no** discriminator — every 403
it raises carries an identical `{type: "invalid_request_error", code: "403"}`
envelope — so the split cannot be made correctly and is gone.

Dispatch now keys on **`error.code`**, the one field the gateway populates
consistently (the HTTP status as a string), falling back to the transport status
when the body omits it — which the 500 crash handler and the Anthropic-shaped
`/v1/messages` envelope both do.

**Breaking for one narrow case.** `ShashuBudgetExceededError` is still
exported and still a subclass of `ShashuPermissionError`, so imports and
`except ShashuPermissionError` are unaffected — but nothing raises it any
more. Code that catches *only* the budget subclass will now fall through to
`ShashuPolicyViolation`. Catch `ShashuPermissionError` to cover both. The
class becomes reachable again if the gateway ships a real discriminator
(ticket [`SHASHU-403-DISCRIMINATOR`](https://github.com/shashu-sec/shashu/issues/736)).

### Fixed — a 401 was documented as the gateway's own auth failure

The module docstring mapped `401 -> type="authentication_error"`. That is
backwards. The gateway's own agent-key failure sends
`type="invalid_request_error"` with message `"Invalid SHASHU key"` (or
`"Not authenticated"`, plus a `WWW-Authenticate: Bearer` header). Both captured.

`authentication_error` is what a **provider pass-through** carries: the gateway's
own stored provider credential was rejected upstream, and the message is prefixed
`SHASHU Provider Error:`. The caller's `shashu_sk_` key is fine in that case and
rotating it fixes nothing — a gateway operator has to replace the provider
secret. The old docstring pointed every reader at the wrong credential.

The same applies to 403 (`ProviderPermissionError`), 404, 429 and the 5xx family:
those statuses are not always about the caller.

- New: **`ShashuAuthenticationError.is_provider_passthrough`** — reads
  `error.type`, falling back to the message prefix, so the two cases can be told
  apart in code rather than by eye.
- Also corrected: there is no `"provider_error"` error type. Provider failures
  carry the gateway's own provider-error class name
  (`ProviderServerError`, `ProviderModelNotFoundError`, …). The dead
  `etype == "provider_error"` dispatch condition is removed.

### Fixed — a 429 the gateway marked permanent was retried, and made worse

The retry policy treated 429 as categorically retryable. The gateway returns 429
for two unrelated reasons:

- the **token bucket** sends `Retry-After` and `retry_after_seconds`. It is
  telling you when to come back — retryable, at that time.
- the **identical-request breaker** (the same body repeated inside one trace id)
  sends **no** `Retry-After` and no detail. Retrying it was actively harmful: the
  gateway increments the breaker's counter on every hit and refreshes its
  60-second window from the last one, so the SDK's exponential-backoff retries
  held the caller inside the block it was trying to escape.

The rule is now **retry a refusal only when the gateway named a time to come
back** — `shashu.exceptions.gateway_retry_after` returns `None` when it did
not, and `None` is a decision, not a missing value. Status alone no longer
authorizes a retry.

- New: `RetryPolicy.should_retry_response(response)` — the status gate plus the
  permanence check. The retry loops call it. `should_retry_status(status)` is
  unchanged and still public for anyone overriding it; it is now documented as a
  status-level gate only.
- This also declines to retry a provider rate limit passed through from upstream,
  which carries no retry time either. Deliberate, and consistent with 5xx being
  off by default: by the time a provider error reaches you, the gateway has
  already spent its own three attempts on it.

### Fixed — the test suite could silently test the installed wheel

`tests/conftest.py` now puts `src/` at the front of `sys.path`. Without it,
`pytest tests/` on a machine with `pip install shashu-ai` imported the published
package from site-packages and reported on code that was not in the working tree.
Measured 2026-09-01: a run that should have failed three tests reported 50
passed, because it never loaded the edits.

Test bodies now come from `tests/captured.py` — verbatim harness recordings, one
constant per captured scenario. Mocked HTTP returns whatever it is handed, which
is exactly how the three wrong shapes above stayed green for months.

**Not covered, and deliberately so:** provider pass-throughs for 401 / 403 / 429
and the whole 5xx family. The harness cannot produce them without a deliberately
broken or throttled provider credential, so there is no captured body to assert
and no test pretending otherwise. `is_provider_passthrough` therefore has
negative coverage only (captured gateway 401s, asserting `False`).

### If you built against the old behaviour

**1. Stop catching `ShashuBudgetExceededError` on its own.** It is still
exported and still subclasses `ShashuPermissionError`, so imports keep
working — but nothing raises it any more. Since 0.8.0 it was raised whenever the
403 message happened to contain the word "budget", which caught ordinary policy
denials and would have missed a reworded budget denial. Catch the parent:

```python
except ShashuPermissionError as exc:   # covers policy AND budget
    ...
```

This is the one source-compatible break in the release. If you have an
`except ShashuBudgetExceededError:` clause, it will stop firing.

**2. `err.scope` works now — and if you logged it, your logs say `None`.**
It was read from `error.scope`, which the gateway has never populated; the real
value is at `error.details.error.scope`. Every rate-limit rejection your SDK
raised since 0.8.0 carried `scope=None`, so any dashboard or alert keyed on
tenant-vs-agent rate limiting has been blind. It now reports `"tenant"`,
`"agent"` or `"tpm"`. Nothing to change in your code — but re-read any
conclusion you drew from that field.

**3. `str(exc)` on a 429 was the literal string `"error"`.** The readable
sentence lives in the nested detail and is now what the exception carries.
If you matched on the message text, that match was against `"error"`.

**4. If you disabled retries because they made 429s worse, re-enable them.**
The gateway sends two unrelated 429s. The token bucket names a retry time; the
identical-request breaker does not, and refreshes its 60-second window on every
hit — so the old policy's backoff retries held you inside the block. Retry now
happens only when the gateway named a time to come back, via the new
`gateway_retry_after()`. Measured: 3 gateway calls for one caller request
before, 1 after.

**5. A 401 does not mean your API key is wrong.** The docs said `401` implies
`type="authentication_error"`; backwards. Your own key failing sends
`type="invalid_request_error"` with `"Invalid SHASHU key"`.
`authentication_error` means the **gateway's stored provider credential** was
rejected upstream — rotating your `shashu_sk_` key fixes nothing, an operator has to
replace the provider secret. Use the new
`ShashuAuthenticationError.is_provider_passthrough` to tell them apart before
sending a user to regenerate a key that was never the problem.

## [0.9.1] — 2026-06-22

### Fixed
- **A2A caller semantics corrected (ADR-007 §4.1, locked after live validation).**
  On agent **B**'s gateway call, `x-shashu-caller-agent-id` is now the **upstream
  invoker (A)** — captured from the inbound message and **forwarded** — not B's own id.
  0.9.0 stamped the gateway call with this agent's own id, which recorded a useless
  **self-edge (B→B)** instead of the real **A→B** edge.
  - `capture_incoming()` / `tracer.incoming()` now also capture the inbound
    `x-shashu-caller-agent-id` (exposed as `tracer.inbound_caller_agent_id`), and the
    outbound gateway call forwards it. Origin / caller-stripped ⇒ the header is omitted.
  - New `build_invocation_headers(caller_agent_id=…)` (and `Shashu` /
    `AsyncShashu.build_invocation_headers()`, which use the client's cached self-id)
    build the lineage headers for the **invoking** side — the one place caller = self:
    the message this agent sends to a downstream agent it is calling. The downstream
    agent's `capture_incoming()` then forwards that caller on its own gateway call,
    forming A→B→C correctly.
  - `build_shashu_headers()` no longer accepts `agent_id` (the gateway call forwards
    the captured caller; it never sends self). The `agent_id` option on the clients is
    retained and is used only by `build_invocation_headers()`.

### Backwards compatibility
- **Origin (non-A2A) behavior remains byte-for-byte unchanged** — no A2A headers, trace
  minted as before. The behavior change is confined to the A2A `caller-agent-id` value
  and the removed `build_shashu_headers(agent_id=…)` keyword (internal call path).

## [0.9.0] — 2026-06-22

### Added
- **Agent-to-agent (A2A) flow propagation** (ADR-007 §0). The SDK now CAPTURES an
  inbound flow when your agent is serving a request and PROPAGATES it on the
  downstream calls it makes — so a multi-agent flow forms ONE lineage and shares
  ONE session instead of fragmenting into a fresh trace per process.
  - `shashu.capture_incoming(headers)` — and the scoped
    `tracer.incoming(headers)` context manager — read `x-shashu-trace-id` /
    `x-shashu-session-id` / `x-shashu-hop-depth` off the request your agent
    is serving into the existing `contextvars` tracer (no parallel store).
  - Outbound requests then propagate the **captured** `trace_id` (a fresh one is
    minted only at flow origin), plus `x-shashu-session-id`,
    `x-shashu-caller-agent-id` (this agent's own id), and `x-shashu-hop-depth`
    (inbound + 1; the gateway recounts authoritatively).
  - `Shashu` / `AsyncShashu` gained an `agent_id=` option and now cache this
    agent's id from the gateway's `x-shashu-agent-id` response header, then use
    it as `caller-agent-id` on subsequent hops. Advisory lineage only — **never an
    auth credential**.

### Backwards compatibility
- **Origin behavior is byte-for-byte unchanged.** With nothing captured (the
  non-A2A path), no A2A headers are emitted and the trace is minted exactly as
  before. The `agent_id` option and the `caller-agent-id` / `session-id` /
  `hop-depth` headers appear ONLY when an inbound flow was captured.

## [0.8.0] — 2026-05-28

### Added
- **`AsyncShashu`** — async client over `httpx.AsyncClient`, mirroring the sync
  `Shashu` surface (`await tg.chat.completions.create(...)`,
  `await tg.audit.events(...)`, `aclose()`, `async with`). Reuses the global
  `contextvars`-based `tracer`, so spans propagate across `await` boundaries.
- **Typed exception hierarchy** (`shashu.exceptions`), mapped to the error
  bodies the gateway actually returns:
  - `ShashuError` (base) — carries `status_code`, `type`, `code`, `param`, `response_body`.
  - `ShashuAuthenticationError` (401), `ShashuBadRequestError` (400),
    `ShashuContextWindowExceeded` (400/`context_window_exceeded`),
    `ShashuRateLimitError` (429 — with `.scope` and `.retry_after_seconds`),
    `ShashuPermissionError` (403 base) with `ShashuBudgetExceededError` and
    `ShashuPolicyViolation` (concrete) under it, and `ShashuProviderError`
    (502/503/504).
  - `ShashuContentFilterError` — see Changed.
- **Conservative client-side retries** (`shashu.RetryPolicy`, `shashu.retry`),
  wired into both `Shashu` and `AsyncShashu`. Defaults: retry connection
  errors and HTTP 429 (honoring `Retry-After`), `max_retries=2`, exponential
  backoff. **5xx retries are OFF by default** — the gateway already retries
  providers, so SDK 5xx retries would amplify load. 401/400/403/404 and
  200-`content_filter` are never retried. Pass `retry_policy=RetryPolicy(...)` to
  customize or `retry_policy=None` to disable.

### Changed (behavior — why this is a minor bump, not a patch)
- **`finish_reason == "content_filter"` now raises `ShashuContentFilterError`.**
  Previously a 200 response with a content-filtered body was returned silently
  and most agent loops never noticed the block. Callers that need the raw
  response can read `err.response_body`. **Action:** wrap `create(...)` in a
  `try/except ShashuContentFilterError` if you previously inspected
  `finish_reason` manually.
- Non-2xx responses now raise specific typed exceptions instead of a bare
  `requests`/`httpx` error (403 still raises `ShashuPolicyViolation`).

### Backwards compatibility
- `ShashuPolicyViolation` keeps its import path and its
  `(message, status_code=403)` constructor; it is now a subclass of
  `ShashuPermissionError` → `ShashuError`, so existing
  `except ShashuPolicyViolation` and `except Exception` catches keep working.

### Known limitations
- **403 budget-vs-policy split is best-effort.** Every soft-block 403 the gateway
  emits today carries an identical `{type:"invalid_request_error", code:"403"}`
  envelope, so `ShashuBudgetExceededError` is detected by matching `/budget/i`
  in the message. This is brittle to message rewording and will be replaced once
  the gateway emits a stable discriminator (ticket `SHASHU-403-DISCRIMINATOR`).

### Dev
- Added `respx` and `pytest-asyncio` dev dependencies; `asyncio_mode = "auto"`.
