"""The fleet registry: what the orchestrator and the UI need to know about the
four remote agents in order to coordinate them — their names, local ports, and
which results each one needs and produces.

The agents themselves do not use this file. Each agent is fully defined in its
own folder, agents/remote_a2a/<agent>/ (agent.py, tool.py, main.py,
agent_card.json). If you add or change an agent, update its row here too.
"""
from __future__ import annotations

import os

# Gemini runs on Vertex AI as the service's Google Cloud identity (no API key).
# Used by the orchestrator service's own agents (the Analyst chatbot).
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", os.environ.get("GEMINI_PROJECT", "qi-ai-sbx"))
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", os.environ.get("GEMINI_LOCATION", "us-central1"))

from google.adk.agents.remote_a2a_agent import AGENT_CARD_WELL_KNOWN_PATH  # noqa: E402,F401

MODEL = os.environ.get("ADK_MODEL", "gemini-2.5-flash")

# role -> (agent name, its tool, what it does)
ROLES = {
    "data-steward": ("data_steward", "intake_sheets",
                     "Validate and normalise the regional forecast sheets."),
    "forecaster": ("forecaster", "forecast_consensus",
                   "Build the consensus demand plan and forecast value added."),
    "stock-planner": ("stock_planner", "supply_risk",
                      "Project stock vs. plan and grade supply risk per SKU."),
    "cost": ("cost", "cost_plan",
             "Price the plan: goods + commute = landed cost, net margin."),
}
_BASE = int(os.environ.get("A2A_BASE_PORT", "8101"))     # local all-in-one run only; change it if the ports are taken
A2A_PORTS = {"data-steward": _BASE, "forecaster": _BASE + 1,
             "stock-planner": _BASE + 2, "cost": _BASE + 3}

# Each agent's contract: the run files it reads and the one it writes. The
# orchestrator derives the run order from these, so agents with no dependency
# on each other (stock-planner and cost) run in parallel.
PRODUCES = {"data-steward": "intake.json", "forecaster": "forecast.json",
            "stock-planner": "supply.json", "cost": "cost.json"}
NEEDS = {"data-steward": [],
         "forecaster": ["data-steward"],
         "stock-planner": ["forecaster"],
         "cost": ["data-steward", "forecaster"]}
PIPELINE_ORDER = ["data-steward", "forecaster", "stock-planner", "cost"]   # display order


def stages(roles: list[str] | None = None) -> list[list[str]]:
    """Group roles into stages: every role in a stage has all of its needs met by
    earlier stages (or by run files that already exist), so a stage's roles can
    run in parallel. Roles outside `roles` are treated as already done."""
    todo = [r for r in PIPELINE_ORDER if roles is None or r in roles]
    done = set(PIPELINE_ORDER) - set(todo)
    out: list[list[str]] = []
    while todo:
        ready = [r for r in todo if all(n in done for n in NEEDS[r])]
        if not ready:
            raise ValueError(f"dependency cycle among {todo}")
        out.append(ready)
        done.update(ready)
        todo = [r for r in todo if r not in ready]
    return out
