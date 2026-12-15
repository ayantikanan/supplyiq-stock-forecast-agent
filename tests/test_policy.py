"""Reorder maths (engine/policy.py). Ported from the Stock POC's
services/stock-planner/tests/test_policy.py: the POC plans by quarter (91 days), SupplyIQ by
month (30.4 days), so the hand-worked example passes period_days=91 and the monthly default is
checked separately."""
from datetime import date

import pytest

from engine import policy

AS_OF = date(2026, 1, 1)
Q = 91                                   # the POC's quarter, for its worked example


def test_z_for_95_percent():
    assert policy.z_for_service_level(0.95) == pytest.approx(1.6449, abs=1e-3)
    assert policy.z_for_service_level(0.5) == 0


@pytest.mark.parametrize("sl", [0.4, 1.0, 1.2])
def test_z_rejects_bad_service_level(sl):
    with pytest.raises(ValueError):
        policy.z_for_service_level(sl)


def test_daily_rate_and_sigma():
    assert policy.daily_rate(910, Q) == 10
    assert policy.daily_rate(304) == pytest.approx(10)              # monthly default 30.4 days
    assert policy.sigma_day(800, 1200, Q) == pytest.approx(16.360, abs=1e-2)
    assert policy.sigma_day(1000, 1000) == 0


def test_sigma_rejects_inverted_band():
    with pytest.raises(ValueError):
        policy.sigma_day(10, 5)


def test_worked_example_by_hand():
    # P10=800, P50=1000, P90=1200 per quarter, L=9 days, on_hand=100, service 95%
    r = policy.plan_for(100, 9, 800, 1000, 1200, AS_OF, period_days=Q)
    d = 1000 / Q
    sigma = 400 / (2 * 1.2816) / Q ** 0.5
    ss = 1.6449 * sigma * 3
    rop = d * 9 + ss
    assert r["safety_stock"] == pytest.approx(ss, rel=1e-3)
    assert r["reorder_point"] == pytest.approx(rop, rel=1e-3)
    assert r["order_up_to"] == pytest.approx(rop + d * 30, rel=1e-3)
    assert r["order_now"] is True
    assert r["order_qty"] == pytest.approx(rop + d * 30 - 100, rel=1e-3)
    assert r["avg_monthly_use"] == pytest.approx(d * policy.DAYS_PER_MONTH)
    assert r["stockout_date"] == date(2026, 1, 8)                  # 100 / (1200/91) = 7.58 days


def test_monthly_period_default():
    r = policy.plan_for(0, 30.4, 2736, 3040, 3344, AS_OF)          # 100 a day +-10%
    assert r["avg_monthly_use"] == pytest.approx(3040)
    assert r["reorder_point"] == pytest.approx(3040 + r["safety_stock"], rel=1e-6)


def test_boundary_on_hand_equal_to_rop_orders():
    r = policy.plan_for(0, 9, 800, 1000, 1200, AS_OF, period_days=Q)
    again = policy.plan_for(r["reorder_point"], 9, 800, 1000, 1200, AS_OF, period_days=Q)
    assert again["order_now"] is True and again["order_qty"] == pytest.approx(r["order_up_to"] - r["reorder_point"])


def test_on_hand_above_reorder_point_no_order():
    r = policy.plan_for(10_000, 9, 800, 1000, 1200, AS_OF, period_days=Q)
    assert r["order_now"] is False and r["order_qty"] == 0.0


def test_zero_demand():
    r = policy.plan_for(500, 7, 0, 0, 0, AS_OF)
    assert (r["safety_stock"], r["reorder_point"], r["order_qty"], r["order_now"]) == (0, 0, 0, False)
    assert r["stockout_date"] is None
    assert policy.plan_for(0, 7, 0, 0, 0, AS_OF)["order_now"] is False


def test_very_high_variance_raises_safety_stock():
    calm = policy.plan_for(0, 9, 990, 1000, 1010, AS_OF)
    wild = policy.plan_for(0, 9, 0, 1000, 5000, AS_OF)
    assert wild["safety_stock"] > 50 * calm["safety_stock"]
    assert wild["reorder_point"] > calm["reorder_point"]


def test_zero_lead_time():
    r = policy.plan_for(0, 0, 800, 1000, 1200, AS_OF, period_days=Q)
    assert r["safety_stock"] == 0 and r["reorder_point"] == 0
    assert r["order_qty"] == pytest.approx(1000 / Q * 30)


def test_higher_service_level_means_more_safety_stock():
    lo = policy.plan_for(0, 9, 800, 1000, 1200, AS_OF, service_level=0.90)
    hi = policy.plan_for(0, 9, 800, 1000, 1200, AS_OF, service_level=0.99)
    assert hi["safety_stock"] > lo["safety_stock"]


def test_stockout_date_floors_days():
    assert policy.stockout_date(AS_OF, 100, 10) == date(2026, 1, 11)
    assert policy.stockout_date(AS_OF, 99, 10) == date(2026, 1, 10)
    assert policy.stockout_date(AS_OF, 0, 10) == AS_OF
    assert policy.stockout_date(AS_OF, 5, 0) is None


def test_negative_inputs_rejected():
    with pytest.raises(ValueError):
        policy.plan_for(-1, 5, 1, 2, 3, AS_OF)
    with pytest.raises(ValueError):
        policy.safety_stock(1.6, 1, -2)
    with pytest.raises(ValueError):
        policy.daily_rate(-5)


def test_plan_table_on_demo_plan(demo_run):
    """The stored reorder plan has one row per product with consistent arithmetic."""
    from shared import run_store as S
    pol = S.obj_to_df(S.read_json(demo_run, "supply.json")["policy"])
    assert not pol.empty and pol["SKU"].is_unique
    assert (pol["Next_Month_P10"] <= pol["Next_Month_P50"]).all() and (pol["Next_Month_P50"] <= pol["Next_Month_P90"]).all()
    assert (pol["Order_Up_To"] >= pol["Reorder_Point"]).all()
    ordered = pol[pol["Order_Now"]]
    assert (ordered["On_Hand_Units"] <= ordered["Reorder_Point"]).all()
    assert (pol.loc[~pol["Order_Now"], "Order_Qty"] == 0).all()
    # TimesFM is off in the tests, so every range comes from the last 12 months' volatility
    assert set(pol["Range_Source"]) == {"history volatility"}
    assert (pol["Next_Month_P90"] > pol["Next_Month_P50"]).all()
