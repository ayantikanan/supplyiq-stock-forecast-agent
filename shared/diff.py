"""What changed between two plans (runs). Pure comparison, no LLM: every item and the headline are built in code.

Ported from the Stock POC's version diff (github.com/SathvikJasti/stock-forecasting-poc, branch
v2-workspaces-dashboard, services/orchestrator/diff.py) and adapted from quarterly state x drug reorder rows to
SupplyIQ's monthly plan: products (risk, need-by month), regions, Region x SKU units and freight lanes.

    diff_runs(before_run_id, after_run_id) -> {headline, kpis, items, counts, severity_counts, total_items, ...}

Item types (each item: {type, severity, region, sku, product, before, after, text}):
    new_risk        a product's supply risk rose (e.g. Low -> High)                         high | medium
    need_earlier    the month a product runs out / breaches safety stock moved earlier     high | medium
    mode_switch     the suggested freight mode on a lane changed                           high (to air) | medium
    region_removed  a region in the previous plan is not in this one                       medium
    units_change    a Region x SKU plan volume changed by more than UNITS_PCT %             medium | low
    risk_cleared    a product's supply risk fell                                            low
    region_added    a region new in this plan                                               low
"""
from __future__ import annotations

import re
from typing import Any

import pandas as pd

from engine.utils import month_name
from shared import run_store as S

TYPES = ["new_risk", "need_earlier", "mode_switch", "region_removed", "units_change", "risk_cleared", "region_added"]
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
RISK_RANK = {"Low": 0, "Medium": 1, "High": 2}
UNITS_PCT, UNITS_HIGH_PCT, NEED_HIGH_MONTHS, MAX_ITEMS = 10.0, 30.0, 2, 200
_PHRASES = {
    "new_risk": ("product at higher risk", "products at higher risk"),
    "need_earlier": ("earlier stock shortfall", "earlier stock shortfalls"),
    "mode_switch": ("freight mode switch", "freight mode switches"),
    "region_removed": ("region removed", "regions removed"),
    "units_change": ("volume change", "volume changes"),
    "risk_cleared": ("risk eased", "risks eased"),
    "region_added": ("region added", "regions added"),
}
KPI_ROWS = {"units": "Total Units (plan)", "revenue": "Total Revenue (USD)", "landed_cost": "Total Landed Cost (USD)",
            "freight": "Total Commute Cost — freight (USD)", "net_margin": "Net Margin after commute (USD)",
            "net_margin_pct": "Net Margin % after commute"}
_NEED = re.compile(r"(?:Stock-out risk|Safety-stock breach) from (\d{4}-\d{2})")


def _months(a: str, b: str) -> int:
    (ya, ma), (yb, mb) = (map(int, a.split("-")), map(int, b.split("-")))
    return (yb - ya) * 12 + (mb - ma)


# ----------------------------------------------------------------------------- snapshot of one run

def plan_months(run_id: str) -> list[str]:
    c = S.obj_to_df(S.read_json(run_id, "forecast.json").get("consensus"))
    return sorted(str(m) for m in c["Month"].unique()) if not c.empty else []


def snapshot(run_id: str, with_freight: bool = True, months: set[str] | None = None) -> dict:
    """The facts of one run that a comparison needs, from the run-store JSONs. `months` limits the
    volumes to those months (two plans made in different months overlap only partly)."""
    totals = S.obj_to_df(S.read_json(run_id, "cost.json").get("totals"))
    tv = dict(zip(totals["Metric"], totals["Value"])) if not totals.empty else {}
    kpis = {k: (float(tv[m]) if m in tv and pd.notna(tv[m]) else None) for k, m in KPI_ROWS.items()}
    risk = S.obj_to_df(S.read_json(run_id, "supply.json").get("risk"))
    skus = {}
    for _, r in risk.iterrows():
        needs = _NEED.findall(str(r.get("Issues") or ""))
        skus[str(r["SKU"])] = {"product": str(r.get("Product") or r["SKU"]), "risk": str(r.get("Risk_Level") or ""),
                               "need_by": min(needs) if needs else None, "issues": str(r.get("Issues") or "")}
    reg = S.obj_to_df(S.read_json(run_id, "forecast.json").get("regional_detail"))
    units = {}
    if not reg.empty:
        if months is not None:
            reg = reg[reg["Month"].isin(months)]
        g = reg.groupby(["Region", "SKU", "Product"], as_index=False)["Team_Forecast"].sum()
        units = {(str(r.Region), str(r.SKU)): (str(r.Product), float(r.Team_Forecast)) for r in g.itertuples()}
    lanes = {}
    if with_freight:
        try:
            from shared import freight
            lanes = {(x["region"], x["sku"]): (x["product"], x["suggested"]) for x in freight.compare(run_id)}
        except Exception:  # noqa: BLE001 - freight is optional (no lanes in the sheets)
            lanes = {}
    return {"run_id": run_id, "kpis": kpis, "skus": skus, "units": units, "lanes": lanes,
            "regions": sorted({k[0] for k in units})}


# ----------------------------------------------------------------------------- comparison

def _item(typ: str, sev: str, region: str | None, sku: str | None, product: str | None,
          before: Any, after: Any, text: str) -> dict:
    who = " / ".join(x for x in (product, (region or "").replace("_", " ")) if x)
    return {"type": typ, "severity": sev, "region": region, "sku": sku, "product": product,
            "before": before, "after": after, "text": f"{who}: {text}" if who else text}


def _region_name(r: str) -> str:
    return r.replace("_", " ")


def compute(before: dict, after: dict) -> dict:
    items: list[dict] = []
    # regions
    for r in sorted(set(after["regions"]) - set(before["regions"])):
        n = sum(u for (rg, _), (_, u) in after["units"].items() if rg == r)
        items.append(_item("region_added", "low", r, None, None, None, round(n),
                           f"new in this plan ({n:,.0f} units)"))
    for r in sorted(set(before["regions"]) - set(after["regions"])):
        n = sum(u for (rg, _), (_, u) in before["units"].items() if rg == r)
        items.append(_item("region_removed", "medium", r, None, None, round(n), None,
                           f"no longer in this plan (was {n:,.0f} units)"))
    # products: risk and need-by month
    for sku in sorted(set(before["skus"]) & set(after["skus"])):
        b, a = before["skus"][sku], after["skus"][sku]
        rb, ra = RISK_RANK.get(b["risk"], 0), RISK_RANK.get(a["risk"], 0)
        if ra > rb:
            items.append(_item("new_risk", "high" if a["risk"] == "High" else "medium", None, sku, a["product"],
                               b["risk"], a["risk"], f"supply risk {b['risk']} -> {a['risk']} ({a['issues']})"))
        elif ra < rb:
            items.append(_item("risk_cleared", "low", None, sku, a["product"], b["risk"], a["risk"],
                               f"supply risk {b['risk']} -> {a['risk']}"))
        if a["need_by"] and (not b["need_by"] or a["need_by"] < b["need_by"]):
            gap = _months(a["need_by"], b["need_by"]) if b["need_by"] else None
            sev = "high" if gap is None or gap >= NEED_HIGH_MONTHS else "medium"
            was = f"was {b['need_by']}" if b["need_by"] else "no shortfall before"
            items.append(_item("need_earlier", sev, None, sku, a["product"], b["need_by"], a["need_by"],
                               f"stock runs short from {a['need_by']} ({was})"))
    # Region x SKU volumes
    for key in sorted(set(before["units"]) & set(after["units"])):
        (_, ub), (prod, ua) = before["units"][key], after["units"][key]
        if ub and abs(ua - ub) / ub * 100 > UNITS_PCT:
            pct = (ua - ub) / ub * 100
            items.append(_item("units_change", "medium" if abs(pct) > UNITS_HIGH_PCT else "low", key[0], key[1], prod,
                               round(ub), round(ua), f"plan volume {ub:,.0f} -> {ua:,.0f} units ({pct:+.0f}%)"))
    # freight
    for key in sorted(set(before["lanes"]) & set(after["lanes"])):
        (_, mb), (prod, ma) = before["lanes"][key], after["lanes"][key]
        if mb != ma:
            items.append(_item("mode_switch", "high" if ma == "Air" else "medium", key[0], key[1], prod, mb, ma,
                               f"suggested freight {mb} -> {ma}"))
    items.sort(key=lambda i: (SEVERITY_RANK[i["severity"]], TYPES.index(i["type"]), i["product"] or "", i["region"] or ""))
    counts = {t: sum(1 for i in items if i["type"] == t) for t in TYPES}
    kb, ka = before["kpis"], after["kpis"]
    kpis = {k: {"before": kb.get(k), "after": ka.get(k),
                "delta": (ka[k] - kb[k]) if ka.get(k) is not None and kb.get(k) is not None else None} for k in KPI_ROWS}
    return {"from_run": before["run_id"], "to_run": after["run_id"], "kpis": kpis, "items": items[:MAX_ITEMS],
            "counts": counts, "severity_counts": {s: sum(1 for i in items if i["severity"] == s) for s in SEVERITY_RANK},
            "total_items": len(items), "truncated": len(items) > MAX_ITEMS, "headline": headline(counts, kpis)}


def headline(counts: dict, kpis: dict, moved: str = "") -> str:
    parts = []
    for t in TYPES:
        n = counts.get(t, 0)
        if n:
            one, many = _PHRASES[t]
            parts.append(f"{n} {one if n == 1 else many}")
    u, rev = kpis["units"], kpis["revenue"]
    money = ""
    if u["delta"] is not None and rev["delta"] is not None and (u["delta"] or rev["delta"]):
        money = f" Units {u['delta']:+,.0f}, revenue {'+' if rev['delta'] >= 0 else '-'}${abs(rev['delta']):,.0f}."
    if moved:                                              # totals over different months: no misleading difference
        money = " " + moved
    if not parts:
        return "No changes to the plan's risks, regions, volumes or freight." + money
    return "Changes: " + ", ".join(parts) + "." + money


def diff_runs(before_run_id: str, after_run_id: str) -> dict:
    mb, ma = plan_months(before_run_id), plan_months(after_run_id)
    if mb == ma or not mb or not ma:
        return compute(snapshot(before_run_id), snapshot(after_run_id))
    # the plans cover different months (the planning month moved on): compare volumes over the shared months
    both = set(mb) & set(ma)
    d = compute(snapshot(before_run_id, months=both), snapshot(after_run_id, months=both))
    span = lambda m: f"{month_name(m[0])} to {month_name(m[-1])}"                                # noqa: E731
    d["months"] = {"before": mb, "after": ma}
    d["moved"] = (f"This plan covers {span(ma)}; the last one covered {span(mb)}. "
                  + ("Volumes are compared over the months in both, and the totals are not compared."
                     if both else "They share no months, so volumes and totals are not compared."))
    d["headline"] = headline(d["counts"], d["kpis"], d["moved"])
    return d


def as_text(d: dict, limit: int = 25) -> str:
    """Markdown for the assistant."""
    k = d["kpis"]

    def f(key, money=True, pct=False):
        v = k[key]
        if v["before"] is None or v["after"] is None:
            return "n/a"
        if pct:
            return f"{v['before']:.1%} -> {v['after']:.1%}"
        p = "$" if money else ""
        if d.get("moved"):
            return f"{p}{v['before']:,.0f} (last plan), {p}{v['after']:,.0f} (this plan); different months, not comparable"
        return f"{p}{v['before']:,.0f} -> {p}{v['after']:,.0f} ({'+' if v['delta'] >= 0 else '-'}{p}{abs(v['delta']):,.0f})"

    lines = [f"Comparing plan {d['from_run']} (before) with plan {d['to_run']} (after).", d["headline"], "",
             f"- Units: {f('units', money=False)}", f"- Revenue: {f('revenue')}", f"- Landed cost: {f('landed_cost')}",
             f"- Freight: {f('freight')}", f"- Net margin: {f('net_margin')} ({f('net_margin_pct', pct=True)})", ""]
    for i in d["items"][:limit]:
        lines.append(f"- [{i['severity']}] {i['text']}")
    if d["total_items"] > limit:
        lines.append(f"(showing {limit} of {d['total_items']} changes)")
    return "\n".join(lines)
