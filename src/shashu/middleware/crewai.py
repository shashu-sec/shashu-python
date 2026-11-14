"""Shashu ↔ CrewAI integration.

CrewAI runs each Agent task as a sequence of LLM calls; without correlation
the gateway sees them as N independent transactions and can't reconstruct
the crew session. This module provides a span helper analogous to the
LangGraph one and reuses the same `ShashuAgentState` schema for state
that CrewAI users compose into their crew.

Recommended pattern:

    from shashu.middleware.crewai import init_shashu_crew_state, task_span
    from crewai import Agent, Task, Crew

    state = init_shashu_crew_state({})

    def run_task(agent, task):
        with task_span(state, name=f"task:{task.description[:32]}"):
            return agent.execute_task(task)

This pins one trace ID across every LLM call the agent makes. For full
crew-level correlation, wrap the entire crew.kickoff() invocation in
`crew_span(state, name="crew:research")`.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from typing import Iterator

from shashu.middleware.langgraph import (
    ShashuAgentState as ShashuCrewState,
    init_shashu_state as _init_state,
    node_span,
)

__all__ = [
    "ShashuCrewState",
    "init_shashu_crew_state",
    "task_span",
    "crew_span",
]


def init_shashu_crew_state(state: dict) -> dict:
    """Populate `trustgate_session_id` and `trustgate_trace_id` on a CrewAI
    state dict. Idempotent."""
    return _init_state(state)


@contextmanager
def task_span(state: dict, name: str) -> Iterator[None]:
    """Open a tracer span for a CrewAI task invocation. Aliases `node_span`."""
    with node_span(state, name):
        yield


@contextmanager
def crew_span(state: dict, name: str) -> Iterator[None]:
    """Open a top-level tracer span around an entire crew.kickoff() invocation.

    Generates a fresh session ID for this crew run if state has none, then
    pins the trace ID via node_span. All nested task_span calls inherit it.
    """
    if isinstance(state, dict) and not state.get("trustgate_session_id"):
        state["trustgate_session_id"] = uuid.uuid4().hex
    with node_span(state, name):
        yield
