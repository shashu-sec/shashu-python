"""Shashu ↔ LangGraph integration for inter-node session correlation.

LangGraph runs each node as a separate function call; if each node makes its
own LLM call, the gateway sees N independent requests. This breaks the
gateway's `session` surface (which uses message-array length within a single
HTTP request to detect multi-turn drift).

This module provides three pieces that together close the gap:

  1. `ShashuAgentState` — a TypedDict mixin carrying the Shashu session
     ID through graph state so every node sees the same correlation key.
  2. `init_shashu_state(state)` — populates `shashu_session_id` with a
     fresh UUID if absent. Call this in your graph's entry node.
  3. `node_span(state, name)` — a context manager that opens a tracer span
     keyed to the session ID so all LLM calls under it share trace-id.

Recommended pattern (simplified):

    from typing import TypedDict
    from shashu.middleware.langgraph import (
        ShashuAgentState, init_shashu_state, node_span,
    )

    class State(ShashuAgentState):
        messages: list

    def planner(state: State) -> dict:
        state = init_shashu_state(state)
        with node_span(state, "planner"):
            response = llm.invoke(state["messages"])
        return {"messages": state["messages"] + [response]}

The gateway already de-dups messages and uses the last 6 for session scanning,
so passing the full `state["messages"]` array on every node call is the
intended pattern. Combine with `tracer.flush()` at the end of a graph run to
push spans to the gateway.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from typing import Iterator, TypedDict

from shashu.tracer import _session_id_var, _trace_id_var, tracer


class ShashuAgentState(TypedDict, total=False):
    """Mixin TypedDict adding a Shashu session correlation key to a
    LangGraph / CrewAI state. Compose with your own state class:

        class State(ShashuAgentState):
            messages: list
            ...
    """

    shashu_session_id: str
    shashu_trace_id: str


def init_shashu_state(state: dict) -> dict:
    """Populate `shashu_session_id` and `shashu_trace_id` if absent.

    Idempotent — safe to call from any node (e.g. defensively at the top of
    every node so a graph restarted mid-run still gets a session ID).
    """
    if not isinstance(state, dict):
        return state
    if not state.get("shashu_session_id"):
        state["shashu_session_id"] = uuid.uuid4().hex
    if not state.get("shashu_trace_id"):
        state["shashu_trace_id"] = uuid.uuid4().hex
    return state


@contextmanager
def node_span(state: dict, name: str) -> Iterator[None]:
    """Open a tracer span for a graph-node invocation.

    All Shashu SDK calls inside this `with` block inherit the same
    trace-id and parent_span_id, so the gateway can reconstruct the agent
    loop as a single trace in the Sessions tab.

    The state's `shashu_trace_id` is pinned into the tracer's contextvar
    BEFORE opening the span so every nested LLM call in this node sees the
    same trace ID. If state is missing the IDs, init_shashu_state populates
    them so subsequent nodes inherit the same trace.
    """
    resets: list = []
    if isinstance(state, dict):
        init_shashu_state(state)
        resets.append((_trace_id_var, _trace_id_var.set(state.get("shashu_trace_id"))))
        resets.append(
            (_session_id_var, _session_id_var.set(state.get("shashu_session_id")))
        )
    try:
        with tracer.span(
            name,
            metadata={
                "workflow_step": name,
                "session_id": (state or {}).get("shashu_session_id"),
            },
        ):
            yield
    finally:
        for var, token in reversed(resets):
            var.reset(token)
