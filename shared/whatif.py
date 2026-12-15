"""What-if: rerun a finished plan's supply, reorder and cost maths with other settings.
No writes, no LLM: the same engine functions the agents use (engine/supply.py,
engine/policy.py, engine/cost.py), run in memory on the stored plan, so a scenario never
changes the real plan. With the default settings it reproduces the stored plan exactly,
which is the check that it is the same maths.

Ported in spirit from the Stock POC (github.com/SathvikJasti/stock-forecasting-poc, branch
v2-workspaces-dashboard, services/orchestrator/whatif.py): baseline vs scenario KPIs from
one function, the delta, and the rows whose decision changed.

    run_whatif(run_id, {"demand_scale": 1.2, "service_level": 0.99, "lead_time_delta_days": 14,
                        "review_days": 30})
"""
from __future__ import annotations

import time

import pandas as pd

from engine import config as C
from engine import cost, policy, supply
from engine.workbook import merge_cost_reference
from shared import run_store as S

LIMITS = {"demand_scale": (0.5, 2.0), "service_level": (0.80, 0.995), "lead_time_delta_days": (-30, 60),
          "review_days": (7, 90)}
QTY_TOLERANCE = 0.10          # an order quantity counts as changed beyond +-10%


def params(raw: dict | None) -> dict:
    """Validated settings (ValueError on a bad value), defaults = the stored plan's."""
    raw = raw or {}
    out = {"demand_scale": 1.0, "service_level": C.SERVICE_LEVEL, "lead_time_delta_days": 0.0, "review_days": C.REVIEW_DAYS}
    for k, (lo, hi) in LIMITS.items():
        if raw.get(k) is None or raw.get(k) == "":
            continue
        try:
            v = float(raw[k])
        except (TypeError, ValueError):
            raise ValueError(f"{k} must be a number") from None
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
        out[k] = v
    return out


def _inputs(run_id: str) -> dict:
    fc, intake = S.read_json(run_id, "forecast.json"), S.read_json(run_id, "intake.json")
    if not fc or not intake:
        raise LookupError("this plan has no forecast yet")
    data = S.obj_to_df(intake.get("data"))
    hist = data[(data["Horizon"] == "History") & data["Actual"].notna()] if not data.empty else data
    return {"consensus": S.obj_to_df(fc.get("consensus")), "master": S.load_master(run_id),
            "cost_ref": S.obj_to_df(intake.get("cost_reference")),
            "history": hist.groupby(["SKU", "Month"], as_index=False)["Actual"].sum() if not hist.empty else None}


def _scenario(inp: dict, p: dict) -> dict:
    cons = inp["consensus"].copy()
    cons["Consensus_Units"] = (cons["Consensus_Units"] * p["demand_scale"]).round(0)
    master = inp["master"].copy()
    if p["lead_time_delta_days"] and "Lead_Time_Months" in master.columns:
        master["Lead_Time_Months"] = (pd.to_numeric(master["Lead_Time_Months"], errors="coerce")
                                      + p["lead_time_delta_days"] / policy.DAYS_PER_MONTH).clip(lower=0)
    sp = supply.run(cons, master)
    pol = policy.plan_table(inp["consensus"], inp["master"], inp["history"], service_level=p["service_level"],
                            review_days=p["review_days"], lead_time_delta_days=p["lead_time_delta_days"],
                            demand_scale=p["demand_scale"])
    co = cost.run(cons, merge_cost_reference(master, inp["cost_ref"]))
    return {"risk": sp.risk, "policy": pol, "totals": co.totals}


def kpis(sc: dict) -> dict:
    tv = dict(zip(sc["totals"]["Metric"], sc["totals"]["Value"])) if not sc["totals"].empty else {}
    pol, risk = sc["policy"], sc["risk"]
    return {
        "units": float(tv.get("Total Units (plan)", 0)), "revenue": float(tv.get("Total Revenue (USD)", 0)),
        "landed_cost": float(tv.get("Total Landed Cost (USD)", 0)),
        "net_margin": float(tv.get("Net Margin after commute (USD)", 0)),
        "high_risk": int((risk["Risk_Level"] == "High").sum()) if not risk.empty else 0,
        "order_now": int(pol["Order_Now"].sum()) if not pol.empty else 0,
        "order_qty": float(pol["Order_Qty"].sum()) if not pol.empty else 0.0,
        "safety_stock": float(pol["Safety_Stock_Calc"].sum()) if not pol.empty else 0.0,
    }


def changed_rows(base: dict, scen: dict) -> list[dict]:
    """Products whose decision changed: risk level, order now, order quantity (beyond the
    tolerance) or the stock-out date."""
    b_pol = base["policy"].set_index("SKU") if not base["policy"].empty else pd.DataFrame()
    s_pol = scen["policy"].set_index("SKU") if not scen["policy"].empty else pd.DataFrame()
    b_risk = base["risk"].set_index("SKU")["Risk_Level"].to_dict() if not base["risk"].empty else {}
    s_risk = scen["risk"].set_index("SKU")["Risk_Level"].to_dict() if not scen["risk"].empty else {}
    out = []
    for sku in sorted(set(b_pol.index) | set(s_pol.index)):
        if sku not in b_pol.index or sku not in s_pol.index:
            continue
        b, s = b_pol.loc[sku], s_pol.loc[sku]
        what = []
        if b_risk.get(sku) != s_risk.get(sku):
            what.append(f"risk {b_risk.get(sku)} -> {s_risk.get(sku)}")
        if bool(b["Order_Now"]) != bool(s["Order_Now"]):
            what.append("now needs ordering" if s["Order_Now"] else "no longer needs ordering")
        bq, sq = float(b["Order_Qty"]), float(s["Order_Qty"])
        if (bq or sq) and abs(sq - bq) > QTY_TOLERANCE * max(bq, 1):
            what.append(f"order {bq:,.0f} -> {sq:,.0f}")
        if b["Stockout_Date_P90"] != s["Stockout_Date_P90"]:
            what.append(f"stock-out {b['Stockout_Date_P90']} -> {s['Stockout_Date_P90']}")
        if what:
            out.append({"sku": sku, "product": str(s["Product"]), "changes": what,
                        "risk": s_risk.get(sku), "order_now": bool(s["Order_Now"]), "order_qty": round(sq),
                        "safety_stock": int(s["Safety_Stock_Calc"]), "stockout": s["Stockout_Date_P90"]})
    return out


def run_whatif(run_id: str, raw: dict | None = None) -> dict:
    t0 = time.time()
    p = params(raw)
    inp = _inputs(run_id)
    defaults = params({})
    base = _scenario(inp, defaults)
    scen = base if p == defaults else _scenario(inp, p)
    kb, ks = kpis(base), kpis(scen)
    return {"run_id": run_id, "params": p, "defaults": defaults, "baseline": kb, "scenario": ks,
            "delta": {k: ks[k] - kb[k] for k in kb}, "changed": changed_rows(base, scen),
            "seconds": round(time.time() - t0, 2)}
