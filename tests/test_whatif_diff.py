"""What-if (shared/whatif.py) and what-changed (shared/diff.py)."""
import pytest

from shared import diff, whatif
from shared import run_store as S


# ----------------------------------------------------------------------------- what-if

def test_whatif_defaults_reproduce_the_plan(demo_run):
    w = whatif.run_whatif(demo_run)
    assert all(abs(v) < 1e-6 for v in w["delta"].values())
    assert w["changed"] == []
    totals = S.obj_to_df(S.read_json(demo_run, "cost.json")["totals"])
    tv = dict(zip(totals["Metric"], totals["Value"]))
    assert w["baseline"]["revenue"] == pytest.approx(tv["Total Revenue (USD)"])
    assert w["baseline"]["net_margin"] == pytest.approx(tv["Net Margin after commute (USD)"])
    pol = S.obj_to_df(S.read_json(demo_run, "supply.json")["policy"])
    assert w["baseline"]["order_now"] == int(pol["Order_Now"].sum())
    assert w["baseline"]["order_qty"] == pytest.approx(float(pol["Order_Qty"].sum()))


def test_whatif_more_demand_means_more_units_and_orders(demo_run):
    w = whatif.run_whatif(demo_run, {"demand_scale": 1.2})
    assert w["scenario"]["units"] == pytest.approx(w["baseline"]["units"] * 1.2, rel=0.01)
    assert w["delta"]["order_qty"] > 0 and w["delta"]["safety_stock"] > 0
    assert w["changed"]


def test_whatif_higher_service_level_only_moves_stock(demo_run):
    w = whatif.run_whatif(demo_run, {"service_level": 0.99})
    assert w["delta"]["units"] == 0 and w["delta"]["revenue"] == 0
    assert w["delta"]["safety_stock"] > 0


def test_whatif_saves_nothing(demo_run):
    before = S.read_json(demo_run, "supply.json")
    whatif.run_whatif(demo_run, {"demand_scale": 1.5, "lead_time_delta_days": 30})
    assert S.read_json(demo_run, "supply.json") == before


@pytest.mark.parametrize("bad", [{"demand_scale": 5}, {"service_level": 1.0}, {"review_days": "x"}, {"lead_time_delta_days": -90}])
def test_whatif_rejects_bad_settings(bad):
    with pytest.raises(ValueError):
        whatif.params(bad)


# ----------------------------------------------------------------------------- what changed

def _snap(run_id, regions, skus, units, lanes=None, units_total=100.0, revenue=1000.0):
    kpis = {k: None for k in diff.KPI_ROWS}
    kpis.update(units=units_total, revenue=revenue)
    return {"run_id": run_id, "kpis": kpis, "skus": skus, "units": units, "lanes": lanes or {}, "regions": regions}


def test_diff_same_plan_has_no_changes(demo_run):
    d = diff.diff_runs(demo_run, demo_run)
    assert d["total_items"] == 0
    assert d["headline"].startswith("No changes")


def test_diff_finds_each_kind_of_change():
    sku = lambda risk, need: {"product": "Drug A", "risk": risk, "need_by": need, "issues": ""}  # noqa: E731
    before = _snap("a", ["Europe", "MEA"], {"A": sku("Low", None), "B": sku("High", "2026-12")},
                   {("Europe", "A"): ("Drug A", 100.0), ("MEA", "A"): ("Drug A", 50.0)},
                   {("Europe", "A"): ("Drug A", "Sea")})
    after = _snap("b", ["Europe", "India"], {"A": sku("High", "2026-11"), "B": sku("Low", None)},
                  {("Europe", "A"): ("Drug A", 160.0), ("India", "A"): ("Drug A", 70.0)},
                  {("Europe", "A"): ("Drug A", "Air")}, units_total=230.0, revenue=2300.0)
    d = diff.compute(before, after)
    c = d["counts"]
    assert (c["new_risk"], c["need_earlier"], c["risk_cleared"], c["region_added"], c["region_removed"],
            c["units_change"], c["mode_switch"]) == (1, 1, 1, 1, 1, 1, 1)
    assert d["items"][0]["severity"] == "high"                    # most severe first
    assert d["kpis"]["units"]["delta"] == 130
    assert "revenue +$1,300" in d["headline"]
