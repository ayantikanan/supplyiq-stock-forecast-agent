"""Reorder policy from forecast uncertainty: pure functions, no I/O, no LLM.

Ported from the Stock POC's stock planner (github.com/SathvikJasti/stock-forecasting-poc,
branch v2-workspaces-dashboard, services/stock-planner/policy.py; textbook formulas),
with the forecast period as a parameter (a month here, a quarter in the POC):

  d      = P50_period / period_days            d90 = P90_period / period_days
  sigma_period = (P90 - P10) / (2 * 1.2816);   sigma_day = sigma_period / sqrt(period_days)
  SS     = z * sigma_day * sqrt(L)             (L = lead time in days, z from the service level)
  ROP    = d * L + SS
  S      = ROP + d * review_days               (order-up-to level)
  order_now = on_hand <= ROP (and something to order);  order_qty = max(0, S - on_hand)
  stockout_date = as_of + on_hand / d90        (the high-demand case: cautious)

plan_table() applies it to every product of a SupplyIQ plan: network P10/P50/P90 for the
first plan month from TimesFM (or, without TimesFM, the consensus with a range from the
history's month-to-month volatility), stock and lead time from the product master.
"""
from __future__ import annotations

from datetime import date, timedelta
from math import floor, sqrt
from statistics import NormalDist
from typing import Optional

import pandas as pd

DAYS_PER_MONTH = 30.4
Z_P10_P90 = 1.2816


def z_for_service_level(service_level: float) -> float:
    if not 0.5 <= service_level < 1:
        raise ValueError("service_level must be in [0.5, 1)")
    return NormalDist().inv_cdf(service_level)


def daily_rate(period_total: float, period_days: float = DAYS_PER_MONTH) -> float:
    if period_total < 0:
        raise ValueError("forecast cannot be negative")
    return period_total / period_days


def sigma_day(p10: float, p90: float, period_days: float = DAYS_PER_MONTH, z_p10_p90: float = Z_P10_P90) -> float:
    if p90 < p10:
        raise ValueError("p90 below p10")
    return (p90 - p10) / (2 * z_p10_p90) / sqrt(period_days)


def safety_stock(z: float, sigma_d: float, lead_time_days: float) -> float:
    if lead_time_days < 0:
        raise ValueError("lead time cannot be negative")
    return z * sigma_d * sqrt(lead_time_days)


def reorder_point(d: float, lead_time_days: float, ss: float) -> float:
    return d * lead_time_days + ss


def order_up_to(rop: float, d: float, review_days: float) -> float:
    return rop + d * review_days


def stockout_date(as_of: date, on_hand: float, d90: float) -> Optional[date]:
    """Date the stock runs out at the P90 (high) demand rate; None when demand is zero."""
    if on_hand < 0:
        raise ValueError("on_hand cannot be negative")
    if d90 <= 0:
        return None
    return as_of + timedelta(days=floor(on_hand / d90))


def plan_for(on_hand: float, lead_time_days: float, p10: float, p50: float, p90: float, as_of: date, *,
             service_level: float = 0.95, review_days: float = 30, period_days: float = DAYS_PER_MONTH,
             z_p10_p90: float = Z_P10_P90) -> dict:
    """Full plan for one product from next-period P10/P50/P90 and current stock."""
    if on_hand < 0:
        raise ValueError("on_hand cannot be negative")
    z = z_for_service_level(service_level)
    d, d90 = daily_rate(p50, period_days), daily_rate(p90, period_days)
    ss = safety_stock(z, sigma_day(p10, p90, period_days, z_p10_p90), lead_time_days)
    rop = reorder_point(d, lead_time_days, ss)
    s = order_up_to(rop, d, review_days)
    qty = max(0.0, s - on_hand)
    return {
        "avg_monthly_use": d * DAYS_PER_MONTH,
        "safety_stock": ss,
        "reorder_point": rop,
        "order_now": on_hand <= rop and qty > 0,   # nothing to buy (zero demand, no stock) is not an order
        "order_qty": qty if on_hand <= rop else 0.0,
        "stockout_date": stockout_date(as_of, on_hand, d90),
        "order_up_to": s,
    }


# ----------------------------------------------------------------------------- SupplyIQ plan

def _first(month: str) -> date:
    y, m = str(month)[:7].split("-")
    return date(int(y), int(m), 1)


def plan_table(consensus: pd.DataFrame, master: pd.DataFrame, history: pd.DataFrame | None = None, *,
               service_level: float = 0.95, review_days: float = 30, lead_time_delta_days: float = 0,
               demand_scale: float = 1.0) -> pd.DataFrame:
    """One row per product: reorder point, order now / quantity and the P90 stock-out date.

    consensus: SKU x Month with Consensus_Units and, when TimesFM ran, TimesFM_P10/P50/P90.
    master: SKU, On_Hand_Units, Lead_Time_Months (and Safety_Stock_Units, shown for comparison).
    history: SKU x Month network actuals, for the range when TimesFM is not available."""
    if consensus is None or consensus.empty or master is None or master.empty:
        return pd.DataFrame()
    first = sorted(consensus["Month"].unique())[0]
    as_of = _first(first)
    pm = master.set_index("SKU")
    rows = []
    for sku, g in consensus[consensus["Month"] == first].groupby("SKU"):
        if sku not in pm.index:
            continue
        info = pm.loc[sku]
        r = g.iloc[0]
        tf = all(c in g.columns and pd.notna(r.get(c)) for c in ("TimesFM_P10", "TimesFM_P50", "TimesFM_P90"))
        p50 = float(r["Consensus_Units"])                       # the agreed plan sets the rate
        if tf and float(r["TimesFM_P50"]) > 0:                   # the model's range, re-centred on the plan
            k = p50 / float(r["TimesFM_P50"])
            p10, p90, source = float(r["TimesFM_P10"]) * k, float(r["TimesFM_P90"]) * k, "TimesFM P10-P90"
        else:
            vol = 0.0
            if history is not None and not history.empty:
                h = history[history["SKU"] == sku].sort_values("Month")["Actual"].tail(12)
                vol = float(h.std()) if len(h) > 2 else 0.0
            p10, p90, source = max(0.0, p50 - Z_P10_P90 * vol), p50 + Z_P10_P90 * vol, "history volatility"
        p10, p50, p90 = (max(0.0, x * demand_scale) for x in (p10, p50, p90))
        lead = max(0.0, float(info.get("Lead_Time_Months") or 0) * DAYS_PER_MONTH + lead_time_delta_days)
        on_hand = float(info.get("On_Hand_Units") or 0)
        pl = plan_for(on_hand, lead, p10, p50, p90, as_of, service_level=service_level, review_days=review_days)
        rows.append({
            "SKU": sku, "Product": info.get("Product", r.get("Product", sku)), "On_Hand_Units": round(on_hand),
            "Lead_Time_Days": round(lead), "Next_Month_P10": round(p10), "Next_Month_P50": round(p50),
            "Next_Month_P90": round(p90), "Range_Source": source,
            "Safety_Stock_Calc": round(pl["safety_stock"]), "Safety_Stock_Master": round(float(info.get("Safety_Stock_Units") or 0)),
            "Reorder_Point": round(pl["reorder_point"]), "Order_Up_To": round(pl["order_up_to"]),
            "Order_Now": bool(pl["order_now"]), "Order_Qty": round(pl["order_qty"]),
            "Stockout_Date_P90": pl["stockout_date"].isoformat() if pl["stockout_date"] else None,
        })
    out = pd.DataFrame(rows)
    if not out.empty:
        out = out.sort_values(["Order_Now", "Stockout_Date_P90"], ascending=[False, True], na_position="last")
    return out.reset_index(drop=True)
