"""Read a run's results from the run-store and build the views used by the UI,
the Analyst agent and the Excel workbook: summary, analyst context, demand vs
supply lookups, supply lanes, the consolidated row-level table, the workbook."""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from engine import config as C
from engine import cost as cost_agent
from engine import forecast as forecast_agent
from engine import intake as intake_agent
from engine import narrative as narrative_agent
from engine import supply as supply_agent
from engine.workbook import PipelineResult, build_workbook, merge_cost_reference
from shared import run_store as S


def _intake_data(run_id: str) -> pd.DataFrame:
    return S.obj_to_df(S.read_json(run_id, "intake.json").get("data"))


def lanes_table(data: pd.DataFrame) -> pd.DataFrame:
    """One row per region x product: where it ships from, the lane, unit costs."""
    if data.empty or "Supply_Source" not in data.columns:
        return pd.DataFrame()
    cols = [c for c in ["Region", "SKU", "Product", "Supply_Source", "Supply_Lane",
                        "Unit_COGS", "Unit_Commute_Cost", "Unit_Price"] if c in data.columns]
    t = (data[cols].dropna(subset=["Supply_Source"])
         .drop_duplicates(subset=["Region", "SKU"]).sort_values(["SKU", "Region"]))
    return t.rename(columns={"Unit_COGS": "Unit_Drug_Cost"}).reset_index(drop=True)


def demand_supply_monthly(data: pd.DataFrame, horizon: str | None = None) -> pd.DataFrame:
    """Network demand vs supply per product per month."""
    if data.empty or not {"Demand_Units", "Supply_Units"} <= set(data.columns):
        return pd.DataFrame()
    d = data if horizon is None else data[data["Horizon"] == horizon]
    g = (d.groupby(["Month", "SKU", "Product"], as_index=False)[["Demand_Units", "Supply_Units"]]
         .sum())
    g["Demand_Units"] = g["Demand_Units"].round(0).astype(int)
    g["Supply_Units"] = g["Supply_Units"].round(0).astype(int)
    g["Gap_Units"] = g["Demand_Units"] - g["Supply_Units"]
    g["Fill_Rate"] = [round(s / dm, 4) if dm else 1.0
                      for s, dm in zip(g["Supply_Units"], g["Demand_Units"])]
    return g.sort_values(["SKU", "Month"]).reset_index(drop=True)


def _md(df: pd.DataFrame) -> str:
    cols = [str(c) for c in df.columns]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join("" if pd.isna(v) else str(v) for v in r.tolist()) + " |")
    return "\n".join(lines)


def query_demand_supply(run_id: str, product: str = "", region: str = "",
                        month: str = "") -> str:
    """Look up demand vs supply for a run, filtered by product (SKU or name),
    region (e.g. 'North America', 'LATAM') and/or month ('YYYY-MM' or 'YYYY').
    Returns demand, supply, gap, the supply source plant, the shipping lane,
    freight (commute) cost per unit and drug cost per unit."""
    d = _intake_data(run_id)
    if d.empty or "Demand_Units" not in d.columns:
        return "The uploaded sheets do not contain Demand_Units / Supply_Units fields."
    if product:
        p = product.lower()
        d = d[d["SKU"].str.lower().str.contains(p, regex=False)
              | d["Product"].str.lower().str.contains(p, regex=False)]
    if region:
        rg = region.lower().replace("_", " ")
        d = d[d["Region"].str.lower().str.replace("_", " ").str.contains(rg, regex=False)]
    plan_months = sorted(d.loc[d["Horizon"] == "Forecast", "Month"].unique()) if "Horizon" in d.columns else []
    if month:
        d = d[d["Month"].str.startswith(month.strip()[:7])]
        scope = f"month filter '{month}'"
    elif "Horizon" in d.columns:
        # no month given: the PLAN (forecast months) — history only when a past month is asked for
        d = d[d["Horizon"] == "Forecast"]
        scope = f"the plan months {plan_months[0]}..{plan_months[-1]}" if plan_months else "the plan months"
    else:
        scope = "all months"
    if d.empty:
        if month and plan_months and not (plan_months[0][:len(month.strip()[:7])] <= month.strip()[:7] <= plan_months[-1]):
            return (f"No rows for '{month}'. The data covers history up to the plan and the plan months "
                    f"{plan_months[0]}..{plan_months[-1]}; there is no forecast beyond {plan_months[-1]}.")
        return "No rows match those filters (that product is not planned in that region / month)."

    d = d.copy()
    d["Gap_Units"] = d["Demand_Units"].fillna(0) - d["Supply_Units"].fillna(0)
    cols = [c for c in ["Region", "SKU", "Month", "Horizon", "Demand_Units", "Supply_Units",
                        "Gap_Units", "Supply_Source", "Supply_Lane", "Unit_Commute_Cost",
                        "Unit_COGS"] if c in d.columns]
    view = d[cols].rename(columns={"Unit_COGS": "Unit_Drug_Cost",
                                   "Unit_Commute_Cost": "Freight_Per_Unit"})
    for c in ("Demand_Units", "Supply_Units", "Gap_Units"):
        view[c] = view[c].round(0).astype("Int64")
    dem, sup = float(d["Demand_Units"].sum()), float(d["Supply_Units"].sum())
    short = max(0.0, dem - sup)                       # same definition as the dashboard: demand - supply
    hist = int((d["Horizon"] == "History").sum()) if "Horizon" in d.columns else 0
    totals = (f"Totals for {len(view)} row(s) over {scope}"
              + (f" ({hist} of them are HISTORY rows, i.e. past actuals, not the plan)" if hist else "")
              + f": demand={int(dem):,}, supply={int(sup):,}, covered={sup / dem:.1%} of demand, "
              f"shortfall={int(round(short)):,} units (demand - supply), "
              f"freight cost=${d['Supply_Units'].mul(d.get('Unit_Commute_Cost', 0)).sum():,.2f} (USD)." if dem else
              f"Totals for {len(view)} row(s) over {scope}: no demand.")
    if len(view) > 40:
        agg = (d.groupby(["Month"], as_index=False)[["Demand_Units", "Supply_Units", "Gap_Units"]]
               .sum().tail(18))
        for c in ("Demand_Units", "Supply_Units", "Gap_Units"):
            agg[c] = agg[c].round(0).astype(int)
        return (f"{len(view)} rows match — showing totals by month (latest 18). Narrow by "
                f"region/month/product for row detail.\n{totals}\n\n{_md(agg)}")
    return totals + "\n\n" + _md(view.sort_values(["Month", "Region"]))


def writeoff(run_id: str, co: dict | None = None, sp: dict | None = None,
             master: pd.DataFrame | None = None) -> tuple[pd.DataFrame, str]:
    """Expiry write-off cost for a run. It needs both the Stock Planner's risk
    (units at risk) and the cost data (unit COGS); those two agents run in
    parallel, so it is priced here, after both have finished."""
    co = S.read_json(run_id, "cost.json") if co is None else co
    stored = S.obj_to_df(co.get("waste"))
    if not stored.empty:
        return stored, ""
    sp = S.read_json(run_id, "supply.json") if sp is None else sp
    if master is None:
        intake = S.read_json(run_id, "intake.json")
        master = merge_cost_reference(S.load_master(run_id),
                                      S.obj_to_df(intake.get("cost_reference")))
    return cost_agent.writeoff_cost(S.obj_to_df(sp.get("risk")), master)


def _data_warnings(run_id: str, cons: pd.DataFrame, by_sku: pd.DataFrame, intake: dict) -> list[str]:
    """Plain-language notes about uploaded data the plan could not fully use, so nothing is
    silently left out: skipped files, products missing from the product master, products
    without a selling price."""
    out = []
    for i in intake.get("issues", []) or []:
        if i.get("Severity") == "ERROR":
            out.append(f"{i.get('Source')}: {i.get('Message')}")
    if not cons.empty:
        names = cons.drop_duplicates("SKU").set_index("SKU")["Product"].to_dict()
        try:
            pm = S.load_master(run_id)
            known = set(pm["SKU"].astype(str)) if "SKU" in pm.columns else set()
        except Exception:  # noqa: BLE001
            known = set()
        if known:
            miss = sorted(set(names) - known)
            if miss:
                out.append("Not in the product master, so stock, capacity and expiry are not checked: "
                           + ", ".join(f"{names[k]} ({k})" for k in miss) + ". Add them to the product master.")
    if not by_sku.empty and {"Units", "Revenue"} <= set(by_sku.columns):
        free = by_sku[(by_sku["Units"] > 0) & (by_sku["Revenue"].fillna(0) <= 0)]
        if not free.empty:
            out.append("No selling price in the sheets or the product master, so revenue counts as $0 for: "
                       + ", ".join(f"{r.Product} ({r.SKU})" for r in free.itertuples()) + ".")
    return out


def build_summary(run_id: str) -> dict:
    """Key figures from a consolidated run, for the UI summary panel."""
    co = S.read_json(run_id, "cost.json")
    fc = S.read_json(run_id, "forecast.json")
    sp = S.read_json(run_id, "supply.json")
    intake = S.read_json(run_id, "intake.json")
    cons = S.obj_to_df(fc.get("consensus"))
    totals = S.obj_to_df(co.get("totals"))
    risk = S.obj_to_df(sp.get("risk"))
    data = S.obj_to_df(intake.get("data"))

    tmap = dict(zip(totals["Metric"], totals["Value"])) if not totals.empty else {}

    def find(sub):
        for k, v in tmap.items():
            if sub.lower() in str(k).lower():
                return v
        return None

    units = int(cons["Consensus_Units"].sum()) if not cons.empty else 0
    base = int(cons["Baseline_Units"].sum()) if not cons.empty else 0
    top_risks = []
    if not risk.empty:
        for _, r in risk[risk["Risk_Level"] != "Low"].head(5).iterrows():
            top_risks.append({"sku": r.get("SKU"), "product": r.get("Product"),
                              "level": r.get("Risk_Level"), "issues": r.get("Issues")})

    def num(x, nd=2):
        try:
            return round(float(x), nd)
        except Exception:
            return 0.0

    usage = S.obj_to_df(intake.get("usage_summary"))
    usage_rows = []
    if not usage.empty:
        for _, r in usage.iterrows():
            usage_rows.append({"sku": r.get("SKU"), "product": r.get("Product"),
                               "min": int(r.get("Min_Usage_5Y") or 0),
                               "avg": int(r.get("Avg_Usage_5Y") or 0),
                               "max": int(r.get("Max_Usage_5Y") or 0)})
    ds = {}
    fut = demand_supply_monthly(data, "Forecast")
    if not fut.empty:
        dem, sup = int(fut["Demand_Units"].sum()), int(fut["Supply_Units"].sum())
        ds = {"demand": dem, "supply": sup, "gap": dem - sup,
              "fill_rate": round(sup / dem, 4) if dem else 1.0,
              "short_months": int((fut["Gap_Units"] > 0).sum())}
    lanes = lanes_table(data)
    # drug-by-drug unit economics: drug cost, freight (volume-weighted across lanes,
    # plus its min-max range by lane), landed cost and price — all per unit
    by_sku = S.obj_to_df(co.get("by_sku"))
    drug_costs = []
    if not by_sku.empty:
        for _, r in by_sku.sort_values("SKU").iterrows():
            sku_units = float(r.get("Units") or 0)   # NOT `units` — that's the plan total
            drug = float(r.get("Avg_Unit_COGS") or 0)
            fr = float(r.get("Avg_Unit_Commute") or 0)
            # freight by lane, when the sheets carry it (the column is optional)
            lf = (lanes.loc[lanes["SKU"] == r.get("SKU"), "Unit_Commute_Cost"].dropna()
                  if "Unit_Commute_Cost" in lanes.columns else pd.Series(dtype=float))
            drug_costs.append({
                "sku": r.get("SKU"), "product": r.get("Product"),
                "drug_cost": round(drug, 2), "freight": round(fr, 2),
                "freight_min": round(float(lf.min()), 2) if not lf.empty else round(fr, 2),
                "freight_max": round(float(lf.max()), 2) if not lf.empty else round(fr, 2),
                "landed": round(drug + fr, 2),
                "price": round(float(r.get("Revenue") or 0) / sku_units, 2) if sku_units else 0.0})
    regional = S.obj_to_df(fc.get("regional_detail"))
    by_region = []
    if not regional.empty and "Team_Forecast" in regional:
        g = regional.groupby("Region")["Team_Forecast"].sum().sort_values(ascending=False)
        by_region = [{"region": str(k).replace("_", " "), "units": round(float(v))} for k, v in g.items()]
    by_product = []
    if not by_sku.empty and "Revenue" in by_sku:
        rv = by_sku.groupby("Product")["Revenue"].sum().sort_values(ascending=False)
        by_product = [{"product": str(k), "revenue": round(float(v), 2)} for k, v in rv.head(5).items()]
        if len(rv) > 5:
            by_product.append({"product": f"Other ({len(rv) - 5})", "revenue": round(float(rv.iloc[5:].sum()), 2)})
    return {
        "by_region": by_region,
        "by_product": by_product,
        "drug_costs": drug_costs,
        "demand_supply": ds,
        "sources": sorted(lanes["Supply_Source"].unique().tolist()) if not lanes.empty else [],
        "lanes": int(len(lanes)),
        "usage": usage_rows,
        "history_months": int(usage["Months_Of_History"].max()) if not usage.empty else 0,
        "currency": "USD",
        "regions": int(data["Region"].nunique()) if not data.empty and "Region" in data else 0,
        "skus": int(cons["SKU"].nunique()) if not cons.empty else 0,
        "months": int(cons["Month"].nunique()) if not cons.empty else 0,
        "cycle": str(cons["Month"].min()) if not cons.empty else "",
        "consensus_units": units,
        "baseline_units": base,
        "adj_pct": round((units - base) / base, 4) if base else 0.0,
        "revenue": num(find("Total Revenue")),
        "goods": num(find("goods")),
        "commute": num(find("Commute Cost")),
        "landed": num(find("Landed Cost")),
        "gross_margin": num(find("Gross Margin (US")),
        "gross_pct": num(find("Gross Margin %"), 4),
        "net_margin": num(find("Net Margin after")),
        "net_pct": num(find("Net Margin % after"), 4),
        "high_risk": int((risk["Risk_Level"] == "High").sum()) if not risk.empty else 0,
        "data_warnings": _data_warnings(run_id, cons, by_sku, intake),
        "top_risks": top_risks,
    }


def narrative_for(run_id: str) -> dict:
    """The run's executive narrative (Gemini) as text: narrative.json, or for runs made
    before it was saved there, the workbook's "Executive Narrative" sheet."""
    n = S.read_json(run_id, "narrative.json")
    if n.get("text"):
        return n
    try:
        data = S.read_output(run_id)
        if not data:
            return {}
        import io
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True)
        if "Executive Narrative" not in wb.sheetnames:
            return {}
        lines = [" ".join(str(c) for c in row if c not in (None, "")).strip()
                 for row in wb["Executive Narrative"].iter_rows(values_only=True)]
        lines = [ln for ln in lines if ln]
        by = next((ln for ln in lines if ln.startswith("Generated by")), "")
        body = [ln for ln in lines if ln != "Executive Narrative" and not ln.startswith("Generated by")]
        return {"text": "\n".join(body), "used_gemini": "Gemini" in by,
                "model": by.split("—")[-1].strip() if "—" in by else ""}
    except Exception:  # noqa: BLE001
        return {}


def build_report(run_id: str) -> dict:
    """The Plan summary as a written report: the key figures plus the executive narrative,
    what each agent reported, the largest planner adjustments and data-quality notes.
    (The Dashboard has the charts; this is the text.)"""
    out = build_summary(run_id)
    intake = S.read_json(run_id, "intake.json")
    fc = S.read_json(run_id, "forecast.json")
    sp = S.read_json(run_id, "supply.json")
    co = S.read_json(run_id, "cost.json")
    out["narrative"] = narrative_for(run_id)
    out["files"] = intake.get("files_loaded") or []
    out["issues"] = [i for i in (intake.get("issues") or []) if i.get("Severity") in ("ERROR", "WARNING", "INFO")]
    first = lambda notes: [n for n in (notes or []) if n and ": loaded " not in n][:2]   # noqa: E731 - headline notes, not per-file lines
    out["agent_notes"] = [{"agent": a, "notes": first(d.get("notes"))} for a, d in
                          (("Data Steward", intake), ("Forecaster", fc), ("Stock Planner", sp), ("Cost", co))]
    ex = S.obj_to_df(fc.get("explanations"))
    adj = []
    if not ex.empty and "Adjustment_Pct" in ex:
        ex = ex.reindex(ex["Adjustment_Pct"].abs().sort_values(ascending=False).index).head(6)
        for _, r in ex.iterrows():
            adj.append({"region": str(r.get("Scope", "")).replace("_", " "), "product": r.get("Product"),
                        "month": str(r.get("Month", "")), "baseline": int(r.get("Baseline_Units") or 0),
                        "forecast": int(r.get("Forecast_Units") or 0), "pct": round(float(r.get("Adjustment_Pct") or 0), 4)})
    out["adjustments"] = adj
    try:
        waste, _ = writeoff(run_id, co=co, sp=sp)
        out["writeoff"] = round(float(waste["Writeoff_Cost"].sum()), 2) if not waste.empty else 0.0
    except Exception:  # noqa: BLE001
        out["writeoff"] = 0.0
    return out


def build_analyst_context(run_id: str) -> str:
    """Compact text view of the consolidated data for the supply-chain analyst
    chatbot: cost/margin, on-hand inventory, months of cover, stock-out timing,
    reorder guidance, expiry, and freight/commute cost."""
    co = S.read_json(run_id, "cost.json")
    sp = S.read_json(run_id, "supply.json")
    fc = S.read_json(run_id, "forecast.json")
    by_sku = S.obj_to_df(co.get("by_sku"))
    totals = S.obj_to_df(co.get("totals"))
    risk = S.obj_to_df(sp.get("risk"))
    proj = S.obj_to_df(sp.get("projection"))
    reg = S.obj_to_df(fc.get("regional_detail"))
    master = merge_cost_reference(S.load_master(run_id),
                                  S.obj_to_df(S.read_json(run_id, "intake.json").get("cost_reference")))
    m = master.set_index("SKU") if not master.empty and "SKU" in master.columns else None

    def mget(sku, col, default="n/a"):
        try:
            return m.loc[sku, col] if m is not None and sku in m.index and col in m.columns else default
        except Exception:
            return default

    L = ["CONSOLIDATED S&OP DATA (currency USD, planning horizon 6 months). "
         "'Commute' cost = freight/transport (export) cost; tracked per unit and "
         "per product, not as point-to-point lane rates. 'Months cover' = how many "
         "months of demand current stock covers. Reorder guidance: place an order "
         "before projected stock falls below safety stock within the lead time."]

    if not totals.empty:
        L.append("\nPLAN TOTALS:")
        for _, r in totals.iterrows():
            L.append(f"  {r['Metric']}: {r['Value']}")

    if not by_sku.empty:
        L.append("\nCOST / MARGIN BY PRODUCT (SKU | product | units | goods/COGS | "
                 "commute/freight total | avg freight per unit | revenue | gross margin | net margin):")
        for _, r in by_sku.iterrows():
            L.append(f"  {r.get('SKU')} | {r.get('Product')} | {r.get('Units')} | {r.get('COGS')} | "
                     f"{r.get('Commute_Cost')} | {r.get('Avg_Unit_Commute')} | {r.get('Revenue')} | "
                     f"{r.get('Gross_Margin')} | {r.get('Net_Margin')}")

    if not risk.empty:
        L.append("\nINVENTORY & SUPPLY BY PRODUCT (on-hand units | safety stock | monthly capacity | "
                 "lead time (months) | total demand (horizon) | min months cover | risk | issues):")
        for _, r in risk.iterrows():
            sku = r.get("SKU")
            L.append(f"  {sku} {r.get('Product')}: on_hand={r.get('On_Hand_Units')} | "
                     f"safety={mget(sku,'Safety_Stock_Units')} | capacity/mo={mget(sku,'Monthly_Capacity_Units')} | "
                     f"lead_time={mget(sku,'Lead_Time_Months')} | demand={r.get('Total_Demand_Units')} | "
                     f"min_cover={r.get('Min_Months_Cover')} | risk={r.get('Risk_Level')} | {r.get('Issues')}")

    if not proj.empty and "Closing_Stock" in proj.columns:
        L.append("\nMONTHLY STOCK PROJECTION (SKU: month=closing_stock(cover) …) — "
                 "watch where closing stock trends toward safety/zero (stock running out):")
        for sku, g in proj.groupby("SKU"):
            cells = " ".join(f"{row['Month']}={int(row['Closing_Stock'])}({row['Months_Cover']})"
                             for _, row in g.iterrows())
            L.append(f"  {sku}: {cells}")

    # Expiry
    exp_lines = []
    if m is not None and "Batch_Expiry_Month" in master.columns:
        for sku in master["SKU"]:
            bm = mget(sku, "Batch_Expiry_Month"); eu = mget(sku, "Expiring_Units")
            if bm not in ("n/a", None):
                exp_lines.append(f"  {sku}: batch expires {bm}, expiring_units={eu}")
    waste, _ = writeoff(run_id, co=co, sp=sp, master=master)
    if not waste.empty:
        for _, r in waste.iterrows():
            exp_lines.append(f"  {r.get('SKU')} {r.get('Product')}: write-off risk "
                             f"{r.get('Expiry_Writeoff_Units')} units = USD {r.get('Writeoff_Cost')}")
    if exp_lines:
        L.append("\nEXPIRY / BATCH:")
        L.extend(exp_lines)

    intake_j = S.read_json(run_id, "intake.json")
    data_all = S.obj_to_df(intake_j.get("data"))
    lanes = lanes_table(data_all)
    if not lanes.empty:
        L.append("\nSUPPLY LANES (region | product | supplied from | lane | freight per unit | "
                 "drug cost per unit | price):")
        for _, r in lanes.iterrows():
            L.append(f"  {r.get('Region')} | {r.get('SKU')} {r.get('Product')} | "
                     f"{r.get('Supply_Source')} | {r.get('Supply_Lane')} | "
                     f"{r.get('Unit_Commute_Cost')} | {r.get('Unit_Drug_Cost')} | {r.get('Unit_Price')}")
    fut = demand_supply_monthly(data_all, "Forecast")
    if not fut.empty:
        L.append("\nDEMAND vs SUPPLY — FORECAST HORIZON, NETWORK (product: month=demand/supply …). "
                 "For region- or month-specific detail call query_demand_supply:")
        for sku, g in fut.groupby("SKU"):
            L.append(f"  {sku}: " + " ".join(f"{m}={dm}/{sp}" for m, dm, sp in
                                             zip(g["Month"], g["Demand_Units"], g["Supply_Units"])))
    usage = S.obj_to_df(intake_j.get("usage_summary"))
    if not usage.empty:
        L.append("\n5-YEAR USAGE HISTORY BY PRODUCT (network monthly usage in units: "
                 "min | avg | max | peak month | lowest month | total over 5y):")
        for _, r in usage.iterrows():
            L.append(f"  {r.get('SKU')} {r.get('Product')}: min={r.get('Min_Usage_5Y')} | "
                     f"avg={r.get('Avg_Usage_5Y')} | max={r.get('Max_Usage_5Y')} | "
                     f"peak={r.get('Peak_Month')} | low={r.get('Low_Month')} | "
                     f"total={r.get('Total_Usage_5Y')}")
    yearly = S.obj_to_df(intake_j.get("usage_by_year"))
    if not yearly.empty:
        L.append("\nANNUAL USAGE BY PRODUCT (units per year):")
        for sku, g in yearly.groupby("SKU"):
            L.append(f"  {sku}: " + ", ".join(f"{y}={u}" for y, u in zip(g["Year"], g["Usage_Units"])))

    if not reg.empty and "Region" in reg.columns:
        L.append(f"\nREGIONS/MARKETS in the plan: {', '.join(sorted(map(str, reg['Region'].unique())))}")
    # demand by region: planned units (the regions' team forecasts) for the plan months,
    # share, change vs the statistical forecast and vs the same months last year, and coverage
    data = S.obj_to_df(intake_j.get("data"))
    if not data.empty and {"Region", "Month", "Horizon", "Team_Forecast"} <= set(data.columns):
        fut_d = data[data["Horizon"] == "Forecast"]
        months = sorted(fut_d["Month"].unique())
        last_year = {f"{int(m[:4]) - 1}{m[4:]}" for m in months}
        hist = data[(data["Horizon"] == "History") & data["Month"].isin(last_year)]
        total = float(fut_d["Team_Forecast"].sum()) or 1.0
        L.append(f"\nPLANNED DEMAND BY REGION, {months[0]}..{months[-1]} (units = the regions' team forecasts; "
                 "share | vs statistical forecast | vs same months last year (actual use) | supply coverage | peak month):")
        for region, g in fut_d.groupby("Region"):
            u = float(g["Team_Forecast"].sum())
            b = float(g["Statistical_Baseline"].sum()) if "Statistical_Baseline" in g else 0.0
            ly = float(hist.loc[hist["Region"] == region, "Actual"].sum()) if "Actual" in hist else 0.0
            dem = float(g["Demand_Units"].sum()) if "Demand_Units" in g else 0.0
            sup = float(g["Supply_Units"].sum()) if "Supply_Units" in g else 0.0
            by_m = g.groupby("Month")["Team_Forecast"].sum()
            L.append(f"  {region}: {u:,.0f} units | {u / total:.1%} | "
                     f"{(u / b - 1):+.1%} vs statistical | " if b else f"  {region}: {u:,.0f} units | {u / total:.1%} | n/a | ")
            L[-1] += (f"{(u / ly - 1):+.1%} vs last year | " if ly else "n/a | ") \
                + (f"{sup / dem:.1%} covered ({max(0.0, dem - sup):,.0f} short) | " if dem else "n/a | ") \
                + f"peak {by_m.idxmax()} ({by_m.max():,.0f}); by month: " + ", ".join(f"{m}={v:,.0f}" for m, v in by_m.items())
        if {"Demand_Units", "Supply_Units"} <= set(fut_d.columns):
            dem, sup = float(fut_d["Demand_Units"].sum()), float(fut_d["Supply_Units"].sum())
            pm = fut_d.groupby(["SKU", "Month"])[["Demand_Units", "Supply_Units"]].sum()
            L.append(f"\nPLAN-WIDE DEMAND COVERAGE ({months[0]}..{months[-1]}, all regions and products): demand {dem:,.0f} units, "
                     f"planned supply {sup:,.0f}, covered {sup / dem:.1%}, shortfall {max(0.0, dem - sup):,.0f} units, "
                     f"in {int((pm['Demand_Units'] > pm['Supply_Units'] + 0.5).sum())} product-months. "
                     "Use THIS for 'how much demand can supply cover' (not history).")
    fva = S.obj_to_df(fc.get("fva"))
    if not fva.empty and {"Region", "FVA_Pct"} <= set(fva.columns):
        g = fva.groupby("Region")["FVA_Pct"].mean().sort_values()
        L.append("\nFORECAST ACCURACY BY REGION (forecast value added on past months: positive = the region's manual "
                 "changes made the forecast MORE accurate than the statistical forecast, negative = LESS accurate; points of error): "
                 + "; ".join(f"{k}: {v * 100:+.2f} pts" for k, v in g.items()))
    tf = fc.get("timesfm") or {}
    if tf.get("median_wape") is not None:
        bt = S.obj_to_df(tf.get("backtest"))
        worst = bt.dropna().sort_values("WAPE", ascending=False).head(3) if not bt.empty else bt
        L.append(f"\nSTATISTICAL FORECAST (TimesFM): {tf.get('model')} in BigQuery AI.FORECAST for {tf.get('series')} Region x SKU "
                 f"series with an 80% range (P10-P90); backtest on the last 6 months of actuals: median WAPE {tf['median_wape']:.1%}"
                 + ("; least accurate: " + ", ".join(f"{r.SKU} {str(r.Region).replace('_', ' ')} {r.WAPE:.1%}" for r in worst.itertuples())
                    if not worst.empty else "") + ".")
    pol = S.obj_to_df(sp.get("policy"))
    if not pol.empty:
        st = sp.get("policy_settings") or {}
        L.append(f"\nREORDER PLAN (safety stock from the forecast range, {st.get('service_level', 0.95):.0%} service level, "
                 f"{st.get('review_days', 30):.0f}-day review; stock-out date assumes high (P90) demand and no new supply). "
                 "SKU | product | on hand | lead days | safety stock (calc vs master) | reorder point | order now | order qty | stock-out date:")
        for r in pol.itertuples():
            L.append(f"  {r.SKU} | {r.Product} | {r.On_Hand_Units:,} | {r.Lead_Time_Days} | {r.Safety_Stock_Calc:,} vs {r.Safety_Stock_Master:,} | "
                     f"{r.Reorder_Point:,} | {'YES' if r.Order_Now else 'no'} | {r.Order_Qty:,} | {r.Stockout_Date_P90 or 'never'}")
    return "\n".join(L)[:26000]


def assemble_workbook(run_id: str, enable_gemini: bool = True,
                      project: str | None = None, location: str | None = None) -> Path:
    intake = S.read_json(run_id, "intake.json")
    fc = S.read_json(run_id, "forecast.json")
    sp = S.read_json(run_id, "supply.json")
    co = S.read_json(run_id, "cost.json")

    ir = intake_agent.IntakeResult(
        data=S.obj_to_df(intake.get("data")),
        issues=intake.get("issues", []),
        files_loaded=intake.get("files_loaded", []),
        notes=intake.get("notes", []),
        cost_reference=S.obj_to_df(intake.get("cost_reference")),
    )
    fr = forecast_agent.ForecastResult(
        consensus=S.obj_to_df(fc.get("consensus")),
        regional_detail=S.obj_to_df(fc.get("regional_detail")),
        fva=S.obj_to_df(fc.get("fva")),
        explanations=S.obj_to_df(fc.get("explanations")),
        notes=fc.get("notes", []),
    )
    sr = supply_agent.SupplyResult(
        projection=S.obj_to_df(sp.get("projection")),
        risk=S.obj_to_df(sp.get("risk")),
        notes=sp.get("notes", []),
    )
    cr = cost_agent.CostResult(
        line_items=S.obj_to_df(co.get("line_items")),
        by_sku=S.obj_to_df(co.get("by_sku")),
        totals=S.obj_to_df(co.get("totals")),
        notes=list(co.get("notes", [])),
    )
    master = merge_cost_reference(S.load_master(run_id), ir.cost_reference)
    cr.waste, waste_note = writeoff(run_id, co=co, sp=sp, master=master)
    if waste_note:
        cr.notes.append(waste_note)
    log = ["[ADK Orchestrator] Ran intake -> forecast -> (supply || cost) as direct MCP tool calls (A2A if an agent's /mcp is unreachable); "
           "Stock Planner and Cost ran in parallel."]
    for tag, notes in (("Data Steward", ir.notes), ("Forecaster", fr.notes),
                       ("Stock Planner", sr.notes), ("Cost", cr.notes)):
        log += [f"[{tag}] {n}" for n in notes]

    result = PipelineResult(intake=ir, forecast=fr, supply=sr, cost=cr,
                            product_master=master,
                            log=log)
    narrative = narrative_agent.run(result, enable_gemini=enable_gemini,
                                    project=project, location=location)
    result.narrative = narrative
    log += [f"[Narrative] {n}" for n in narrative.notes]
    try:   # keep the narrative with the run, so the Plan summary can show it as text
        S.write_json(run_id, "narrative.json", {"text": narrative.text, "used_gemini": narrative.used_gemini,
                                                "model": narrative.model})
    except Exception:  # noqa: BLE001 - the workbook still carries it
        pass

    out = S.run_dir(run_id) / "consolidated_forecast.xlsx"
    build_workbook(result, out)

    # 5-year usage history sheet (min / avg / max monthly usage + annual totals)
    usage = S.obj_to_df(intake.get("usage_summary"))
    yearly = S.obj_to_df(intake.get("usage_by_year"))
    if not usage.empty:
        from openpyxl import load_workbook
        from engine import excel_writer as X
        wb = load_workbook(out)
        ws = wb.create_sheet("Usage History (5Y)", index=2)
        nxt = X.write_table(ws, usage,
                            title="5-year usage summary by product (network monthly units)")
        if not yearly.empty:
            pivot = (yearly.pivot_table(index=["SKU", "Product"], columns="Year",
                                        values="Usage_Units", aggfunc="sum").reset_index())
            pivot.columns = [str(c) for c in pivot.columns]
            X.write_table(ws, pivot, start_row=nxt + 1, title="Annual usage by product (units)")
        wb.save(out)

    # Demand vs supply + supply lanes sheets
    data_all = S.obj_to_df(intake.get("data"))
    dsm = demand_supply_monthly(data_all)                  # split by the plan's own months, not today's date
    lanes = lanes_table(data_all)
    if not dsm.empty or not lanes.empty:
        from openpyxl import load_workbook
        from engine import excel_writer as X
        wb = load_workbook(out)
        if not dsm.empty:
            ws = wb.create_sheet("Demand vs Supply", index=3)
            fut = demand_supply_monthly(data_all, "Forecast")
            nxt = X.write_table(ws, fut, title="Demand vs supply — forecast horizon (network, units)")
            X.write_table(ws, demand_supply_monthly(data_all, "History"), start_row=nxt + 1,
                          title="Demand vs supply — 5-year history (network, units)")
        if not lanes.empty:
            ws = wb.create_sheet("Supply Lanes", index=4)
            X.write_table(ws, lanes, title="Where each product is supplied from, lane, and unit costs")
        wb.save(out)

    # Reorder plan (engine/policy.py) and the TimesFM statistical forecast
    pol = S.obj_to_df(sp.get("policy"))
    reg_tf = S.obj_to_df(fc.get("regional_detail"))
    if not pol.empty or "TimesFM_P50" in reg_tf.columns:
        from openpyxl import load_workbook
        from engine import excel_writer as X
        wb = load_workbook(out)
        if not pol.empty:
            st = sp.get("policy_settings") or {}
            ws = wb.create_sheet("Reorder Plan", index=3)
            X.write_table(ws, pol, title=f"Reorder plan: safety stock from the forecast range ({st.get('service_level', 0.95):.0%} "
                                         f"service level, {st.get('review_days', 30):.0f}-day review). Stock-out date = high (P90) "
                                         "demand with no new supply.")
        if "TimesFM_P50" in reg_tf.columns:
            ws = wb.create_sheet("Statistical Forecast", index=4)
            cols = [c for c in ["Region", "SKU", "Product", "Month", "TimesFM_P10", "TimesFM_P50", "TimesFM_P90",
                                "Statistical_Baseline", "Team_Forecast"] if c in reg_tf.columns]
            tf = fc.get("timesfm") or {}
            nxt = X.write_table(ws, reg_tf[cols], title=f"TimesFM ({tf.get('model')}, BigQuery AI.FORECAST): P10 / P50 / P90 "
                                                        "per region and product, next to the sheets' baseline and the team forecast")
            bt = S.obj_to_df(tf.get("backtest"))
            if not bt.empty:
                X.write_table(ws, bt, start_row=nxt + 1, title="Backtest: WAPE on the last 6 months of actuals (lower is better)")
        wb.save(out)

    # Consolidated Data: every region stacked, with ALL input columns kept
    full = consolidated_rows(data_all)
    if not full.empty:
        from openpyxl import load_workbook
        from engine import excel_writer as X
        wb = load_workbook(out)
        ws = wb.create_sheet("Consolidated Data", index=2)
        X.write_table(ws, full, title=f"Consolidated data — all regions, all fields "
                                      f"({len(full):,} rows)")
        ws.freeze_panes = "E3"
        wb.save(out)
    return out


CONSOLIDATED_ORDER = [
    "Region", "SKU", "Product", "Month", "Horizon",
    "Statistical_Baseline", "Team_Forecast", "Actual",
    "Demand_Units", "Supply_Units", "Gap_Units",
    "Supply_Source", "Supply_Lane",
    "Unit_Drug_Cost", "Unit_Commute_Cost", "Unit_Price",
    "Freight_Cost", "Landed_Cost",
    "Max_Usage_5Y", "Min_Usage_5Y", "Avg_Usage_5Y", "Source_File",
]


def consolidated_rows(data: pd.DataFrame) -> pd.DataFrame:
    """All regional rows stacked with every input field kept, plus per-row
    gap, freight cost and landed cost."""
    if data is None or data.empty:
        return pd.DataFrame()
    d = data.rename(columns={"Unit_COGS": "Unit_Drug_Cost", "__source_file": "Source_File"}).copy()
    if {"Demand_Units", "Supply_Units"} <= set(d.columns):
        d["Gap_Units"] = (d["Demand_Units"].fillna(0) - d["Supply_Units"].fillna(0)).round(0)
    if {"Supply_Units", "Unit_Commute_Cost"} <= set(d.columns):
        d["Freight_Cost"] = (d["Supply_Units"].fillna(0) * d["Unit_Commute_Cost"].fillna(0)).round(2)
    if {"Supply_Units", "Unit_Drug_Cost", "Unit_Commute_Cost"} <= set(d.columns):
        d["Landed_Cost"] = (d["Supply_Units"].fillna(0)
                            * (d["Unit_Drug_Cost"].fillna(0) + d["Unit_Commute_Cost"].fillna(0))).round(2)
    cols = [c for c in CONSOLIDATED_ORDER if c in d.columns]
    cols += [c for c in d.columns if c not in cols]          # keep any extra input columns
    return d[cols].sort_values(["Region", "SKU", "Month"]).reset_index(drop=True)


def dashboard(run_id: str) -> dict:
    """Numbers for the Dashboard page: headline tiles + the series behind each chart."""
    s = build_summary(run_id)
    data = _intake_data(run_id)
    fc = S.read_json(run_id, "forecast.json")
    co = S.read_json(run_id, "cost.json")
    sp = S.read_json(run_id, "supply.json")
    cons = S.obj_to_df(fc.get("consensus"))
    regional = S.obj_to_df(fc.get("regional_detail"))
    fva = S.obj_to_df(fc.get("fva"))
    by_sku = S.obj_to_df(co.get("by_sku"))
    risk = S.obj_to_df(sp.get("risk"))

    # demand trend: actual usage (last 24 months of history) then the agreed plan
    trend = []
    if not data.empty and "Actual" in data.columns:
        hist = data[(data["Horizon"] == "History") & data["Actual"].notna()].groupby("Month")["Actual"].sum()
        trend += [{"month": m, "actual": round(float(v))} for m, v in hist.tail(24).items()]
    if not cons.empty:
        plan = cons.groupby("Month")["Consensus_Units"].sum()
        trend += [{"month": m, "plan": round(float(v))} for m, v in plan.items()]

    # demand vs supply per forecast month (network)
    dvs = []
    if not data.empty and {"Demand_Units", "Supply_Units"} <= set(data.columns):
        f = data[data["Horizon"] == "Forecast"].groupby("Month")[["Demand_Units", "Supply_Units"]].sum()
        dvs = [{"month": m, "demand": round(float(r.Demand_Units)), "supply": round(float(r.Supply_Units))}
               for m, r in f.iterrows()]

    region = []
    if not regional.empty:
        g = regional.groupby("Region")["Team_Forecast"].sum().sort_values(ascending=False)
        region = [{"region": str(k).replace("_", " "), "units": round(float(v))} for k, v in g.items()]

    margin = []
    if not by_sku.empty:
        for _, r in by_sku.sort_values("Net_Margin", ascending=False).iterrows():
            margin.append({"product": r["Product"], "net_margin": round(float(r["Net_Margin"]), 2),
                           "net_pct": round(float(r["Net_Margin_Pct"]), 4), "revenue": round(float(r["Revenue"]), 2)})

    cover = []
    if not risk.empty:
        for _, r in risk.sort_values("Min_Months_Cover").iterrows():
            mc = r["Min_Months_Cover"]
            cover.append({"product": r["Product"], "months": None if pd.isna(mc) else round(float(mc), 2),
                          "level": r["Risk_Level"], "issues": r["Issues"] if isinstance(r["Issues"], str) else ""})

    accuracy = []
    if not fva.empty and "FVA_Pct" in fva.columns:
        g = fva.groupby("Region")["FVA_Pct"].mean().sort_values()
        accuracy = [{"region": str(k).replace("_", " "), "fva": round(float(v), 4)} for k, v in g.items()]

    try:
        waste, _ = writeoff(run_id, co=co, sp=sp)
        writeoff_usd = round(float(waste["Writeoff_Cost"].sum()), 2) if not waste.empty else 0.0
    except Exception:  # noqa: BLE001
        writeoff_usd = 0.0

    ds = s.get("demand_supply") or {}

    # row-level facts so the page can filter by region / product and every number still adds up:
    # the cost engine prices a product the same in every region (units x unit rate), so revenue and
    # margin for any slice = that slice's planned units x the product's unit rates below.
    facts = {"cols": ["region", "sku", "month", "fc", "actual", "base", "demand", "supply", "tf10", "tf50", "tf90"], "rows": []}
    if not data.empty and {"TimesFM_P10", "TimesFM_P50", "TimesFM_P90"} <= set(regional.columns):
        data = data.merge(regional[["Region", "SKU", "Month", "TimesFM_P10", "TimesFM_P50", "TimesFM_P90"]],
                          on=["Region", "SKU", "Month"], how="left")
    if not data.empty:
        def col(name):
            return data[name] if name in data.columns else pd.Series([None] * len(data), index=data.index)
        fcst = col("Team_Forecast").where(col("Horizon") == "Forecast")
        base = col("Statistical_Baseline").where(col("Horizon") == "Forecast")
        def v(x):
            return None if x is None or pd.isna(x) else round(float(x), 1)
        for reg, sku, m, f_, a_, b_, d_, s_, t1, t5, t9 in zip(
                data["Region"].astype(str).str.replace("_", " "), data["SKU"], data["Month"],
                fcst, col("Actual"), base, col("Demand_Units").where(col("Horizon") == "Forecast"),
                col("Supply_Units").where(col("Horizon") == "Forecast"),
                col("TimesFM_P10"), col("TimesFM_P50"), col("TimesFM_P90")):
            facts["rows"].append([reg, sku, str(m), v(f_), v(a_), v(b_), v(d_), v(s_), v(t1), v(t5), v(t9)])
    products = {}
    if not by_sku.empty:
        for _, r in by_sku.iterrows():
            u = float(r.get("Units") or 0)
            products[str(r["SKU"])] = {"product": r["Product"],
                                       "price": round(float(r.get("Revenue") or 0) / u, 4) if u else 0.0,
                                       "cogs": round(float(r.get("COGS") or 0) / u, 4) if u else 0.0,
                                       "freight": round(float(r.get("Commute_Cost") or 0) / u, 4) if u else 0.0}
    if not risk.empty:
        for _, r in risk.iterrows():
            p_ = products.setdefault(str(r["SKU"]), {"product": r.get("Product"), "price": 0.0, "cogs": 0.0, "freight": 0.0})
            mc = r.get("Min_Months_Cover")
            p_.update({"risk": r.get("Risk_Level"), "cover": None if mc is None or pd.isna(mc) else round(float(mc), 2),
                       "issues": r["Issues"] if isinstance(r.get("Issues"), str) else ""})
    return {
        "facts": facts, "products": products,
        "run_id": run_id, "cycle": s.get("cycle"), "regions": s.get("regions"), "skus": s.get("skus"),
        "kpis": {"demand": s.get("consensus_units"), "adj_pct": s.get("adj_pct"), "revenue": s.get("revenue"),
                 "net_pct": s.get("net_pct"), "net_margin": s.get("net_margin"), "fill_rate": ds.get("fill_rate"),
                 "shortfall": ds.get("gap"), "high_risk": s.get("high_risk"), "writeoff": writeoff_usd},
        "trend": trend, "demand_supply": dvs, "region": region, "margin": margin, "cover": cover,
        "accuracy": accuracy,
        # moved here from the Plan summary: per-unit economics, usage volatility, supply sources
        "drug_costs": s.get("drug_costs") or [], "usage": s.get("usage") or [],
        "history_months": s.get("history_months") or 0,
        "sources": s.get("sources") or [], "lanes": s.get("lanes") or 0,
        "freight_modes": _freight_modes(run_id),
        "timesfm": _timesfm_info(fc),
        "policy": {"rows": S.obj_to_df(sp.get("policy")).to_dict("records"),
                   "settings": sp.get("policy_settings") or {}},
    }


def _timesfm_info(fc: dict) -> dict:
    """TimesFM run facts and backtest error per Region x SKU (empty when TimesFM did not run)."""
    t = fc.get("timesfm") or {}
    bt = S.obj_to_df(t.get("backtest"))
    return {"model": t.get("model"), "series": t.get("series") or 0, "median_wape": t.get("median_wape"),
            "cache_hits": t.get("cache_hits") or 0,
            "backtest": [{"region": str(r.Region).replace("_", " "), "sku": r.SKU,
                          "wape": None if pd.isna(r.WAPE) else round(float(r.WAPE), 4)} for r in bt.itertuples()] if not bt.empty else []}


def _freight_modes(run_id: str) -> dict:
    """Land / sea / air comparison per lane for the Dashboard (best-effort)."""
    try:
        from shared import freight
        return {"lanes": freight.compare(run_id), "note": freight.RATE_CARD_NOTE}
    except Exception:  # noqa: BLE001
        return {"lanes": [], "note": ""}


def data_quality(run_id: str) -> dict:
    """The Data Steward's report for a plan: per file, rows loaded, rows set aside and every check raised."""
    import re
    intake = S.read_json(run_id, "intake.json")
    files: dict[str, dict] = {}
    for f in intake.get("files_loaded", []):
        files[f] = {"file": f, "rows_loaded": 0, "rows_set_aside": 0, "issues": []}
    for n in intake.get("notes", []):
        m = re.match(r"^(.+?): loaded (\d+) rows", str(n))
        if m and m.group(1) in files:
            files[m.group(1)]["rows_loaded"] = int(m.group(2))
    for i in intake.get("issues", []):
        f = files.setdefault(i.get("Source", ""), {"file": i.get("Source", ""), "rows_loaded": 0, "rows_set_aside": 0, "issues": []})
        f["issues"].append({"severity": i.get("Severity", ""), "message": i.get("Message", "")})
        m = re.match(r"^(\d+) (?:row\(s\)|duplicate)", str(i.get("Message", "")))
        if m and ("dropped" in i["Message"] or "duplicate" in i["Message"]):
            f["rows_set_aside"] += int(m.group(1))
    out = sorted(files.values(), key=lambda f: f["file"])
    for f in out:
        f["file"] = re.sub(r"^region_(\d+_)?", "", f["file"])
        f["errors"] = sum(1 for x in f["issues"] if x["severity"] == "ERROR")
        f["warnings"] = sum(1 for x in f["issues"] if x["severity"] == "WARNING")
    return {"run_id": run_id, "files": out,
            "rows_loaded": sum(f["rows_loaded"] for f in out), "rows_set_aside": sum(f["rows_set_aside"] for f in out),
            "errors": sum(f["errors"] for f in out), "warnings": sum(f["warnings"] for f in out)}
