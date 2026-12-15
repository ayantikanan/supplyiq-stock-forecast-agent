"""The whole deterministic pipeline (the four agents' tools, as the MCP pipeline calls them):
it runs on the demo sheets, the numbers add up, and a rerun on the same inputs is identical
row for row (the POC's rerun-diff check)."""
import json

from shared import run_store as S
from tests.conftest import run_pipeline

PARTS = ["intake.json", "forecast.json", "supply.json", "cost.json"]


def test_demo_pipeline_runs(demo_run):
    for f in PARTS:
        assert S.has_json(demo_run, f), f
    intake = S.read_json(demo_run, "intake.json")
    assert not [i for i in intake["issues"] if i["Severity"] == "ERROR"]
    assert len(intake["files_loaded"]) == 6


def test_totals_add_up(demo_run):
    fc = S.read_json(demo_run, "forecast.json")
    cons, reg = S.obj_to_df(fc["consensus"]), S.obj_to_df(fc["regional_detail"])
    assert cons["Consensus_Units"].sum() == reg["Team_Forecast"].sum()
    totals = S.obj_to_df(S.read_json(demo_run, "cost.json")["totals"])
    tv = dict(zip(totals["Metric"], totals["Value"]))
    assert tv["Total Units (plan)"] == cons["Consensus_Units"].sum()
    assert tv["Net Margin after commute (USD)"] < tv["Total Revenue (USD)"]


def test_rerun_is_identical(demo_run):
    run_pipeline("t_rerun")
    for f in PARTS:
        a, b = S.read_json(demo_run, f), S.read_json("t_rerun", f)
        a.pop("notes", None), b.pop("notes", None)
        assert json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str), f
