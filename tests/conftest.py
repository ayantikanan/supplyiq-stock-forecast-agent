"""Shared test setup. Run from the repo root:   .venv/Scripts/python.exe -m pytest tests -q

Everything runs offline: a temporary run store, no BigQuery mirror, no TimesFM (BigQuery),
no Gemini (learned layouts use a fake model), no ID tokens. The settings must be in the
environment before any project module is imported, hence at the top of this file.
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TMP = tempfile.mkdtemp(prefix="supplyiq-tests-")
os.environ.update({"RUN_STORE": str(Path(_TMP) / "runs"), "BQ_DATASET": "", "USE_TIMESFM": "false",
                   "LEARN_LAYOUTS": "false", "PLANNING_MONTH": "2026-11", "CHAT_LLM": "off", "AGENT_AUTH": "off", "PIPELINE_MODE": "mcp"})
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

DEMO_INPUTS = sorted((ROOT / "data" / "input").glob("region_*.xlsx"))
DEMO_MASTER = ROOT / "data" / "reference" / "product_master_with_commute.xlsx"
UPLOADS = ROOT / "data" / "demo_uploads"


def run_pipeline(run_id: str, inputs=DEMO_INPUTS, master=DEMO_MASTER) -> dict:
    """The four agents' tools in dependency order, exactly as the MCP pipeline calls them."""
    from agents.remote_a2a.cost.tool import cost_plan
    from agents.remote_a2a.data_steward.tool import intake_sheets
    from agents.remote_a2a.forecaster.tool import forecast_consensus
    from agents.remote_a2a.stock_planner.tool import supply_risk
    from shared import run_store as S
    for p in inputs:
        S.save_input(run_id, p.name, p.read_bytes())
    S.save_master(run_id, master.read_bytes())
    return {"intake": intake_sheets(run_id), "forecast": forecast_consensus(run_id),
            "supply": supply_risk(run_id), "cost": cost_plan(run_id)}


@pytest.fixture(scope="session")
def demo_run() -> str:
    """One full plan on the bundled demo sheets (data/input + the product master)."""
    run_pipeline("t_demo")
    return "t_demo"


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP, ignore_errors=True)
