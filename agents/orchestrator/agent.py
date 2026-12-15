"""Orchestrator agent: drives the four remote A2A agents by their dependencies,
not by a fixed list.

Each agent declares what it needs (agents.common.NEEDS). The orchestrator groups
them into stages: a stage starts once everything it needs is done, and the agents
within a stage run in parallel:

    Data Steward  ->  Forecaster  ->  [ Stock Planner || Cost ]

It can also run any subset of agents (build_orchestrator(roles)), reusing
earlier results already in the run-store for agents left out.
It makes no LLM decisions itself, so a given request always runs the same plan.
"""
from __future__ import annotations

import os

import httpx

from google.adk.agents import BaseAgent, ParallelAgent, SequentialAgent
from google.adk.agents.remote_a2a_agent import AGENT_CARD_WELL_KNOWN_PATH, RemoteA2aAgent

from agents.common import A2A_PORTS, ROLES, stages
from shared.auth import IdTokenAuth


def remote_agent(role: str) -> RemoteA2aAgent:
    """A client for one remote agent, found through its A2A agent card."""
    name, _, what = ROLES[role]
    base = os.environ.get("A2A_BASE", "http://localhost")
    url = os.environ.get(
        f"{role.upper().replace('-', '_')}_URL",
        f"{base}:{A2A_PORTS[role]}",
    ).rstrip("/") + AGENT_CARD_WELL_KNOWN_PATH
    # ID token on every call, so the agent services can be private (shared/auth.py)
    return RemoteA2aAgent(name=name, agent_card=url, description=what, httpx_client=_client())


_CLIENT: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    """One shared HTTP client for the A2A calls (build_orchestrator runs per request)."""
    global _CLIENT
    if _CLIENT is None or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(auth=IdTokenAuth(), timeout=httpx.Timeout(600.0))
    return _CLIENT


def build_orchestrator(roles: list[str] | None = None) -> SequentialAgent:
    """Orchestrator for `roles` (default: all four). Builds a fresh agent tree on
    each call, since an ADK agent can only belong to one parent."""
    plan = stages(roles)
    steps: list[BaseAgent] = []
    for i, stage in enumerate(plan, 1):
        if len(stage) == 1:
            steps.append(remote_agent(stage[0]))
        else:
            steps.append(ParallelAgent(
                name=f"stage_{i}_parallel",
                description="Runs " + " and ".join(stage) + " at the same time.",
                sub_agents=[remote_agent(r) for r in stage]))
    return SequentialAgent(
        name="sop_orchestrator",
        description="Runs the S&OP agents by dependency: "
                    + " -> ".join(" || ".join(s) for s in plan) + ", over A2A.",
        sub_agents=steps,
    )


root_agent = build_orchestrator()
