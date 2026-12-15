"""Freight mode comparison: land (road or rail), sea and air for every supply lane in a plan.

    compare(run_id, product="", region="") -> list of lanes, each with the cost per unit and
                                              transit days by mode, the cheapest, the fastest
                                              and a suggested mode
    as_text(lanes)                          -> the same as a Markdown table, for the assistant

Deterministic: Python computes every figure, never the model.

How a figure is worked out
  * Distance: great-circle distance between the lane's two cities, times a route factor per mode
    (roads, sea lanes and rail lines are longer than the straight line).
  * Which modes are possible: road only within Europe or within North America; rail between
    Europe and China (the China-Europe rail corridor); sea between different land masses;
    air on every lane.
  * Cost per unit: the lane's CURRENT freight cost per unit (from the regional sheets) is taken
    as the price of the lane's usual mode (road when the lane can go by road, otherwise sea).
    Other modes are priced from it with RATE_CARD's relative cost index.
  * Transit days: fixed handling days (customs, port, airport) + route distance / daily speed.
  * Suggested mode (the rule from the Stock POC's transport agent, services/transport/shipping.py):
    when the product's stock falls below safety stock or runs out in the plan, that month is the
    need-by date. A replenishment arrives after the production lead time (product master
    Lead_Time_Months) plus the mode's transit days. Suggest the CHEAPEST mode that arrives by the
    need-by date; if none does, the FASTEST, flagged "late even by the fastest mode" (expedite with
    the plant or find stock elsewhere). No breach in the plan: the cheapest mode.

RATE_CARD is an INDICATIVE industry rate card, not carrier quotes: replace it with the
company's contracted rates and transit times to get exact figures.
"""
from __future__ import annotations

import math
import re
import unicodedata
from datetime import date

import pandas as pd

from shared import reports
from shared import run_store as S

# mode -> relative cost per unit (sea = 1.0), fixed handling days, km per day, route factor
RATE_CARD = {
    "Sea":  {"cost_index": 1.0, "fixed_days": 10, "km_per_day": 650, "route_factor": 1.35},
    "Rail": {"cost_index": 1.9, "fixed_days": 5,  "km_per_day": 900, "route_factor": 1.30},
    "Road": {"cost_index": 2.4, "fixed_days": 1,  "km_per_day": 650, "route_factor": 1.25},
    "Air":  {"cost_index": 5.5, "fixed_days": 2,  "km_per_day": 9000, "route_factor": 1.05},
}
RATE_CARD_NOTE = ("Indicative rate card (sea = 1x, rail 1.9x, road 2.4x, air 5.5x the cost per unit; "
                  "transit includes customs and handling). Replace with contracted carrier rates for exact figures.")

# city -> (latitude, longitude, land group). Land group decides where road / rail can go.
CITIES = {
    "basel": (47.56, 7.59, "Europe"), "cork": (51.90, -8.47, "Europe"), "frankfurt": (50.11, 8.68, "Europe"),
    "morris plains": (40.84, -74.48, "North America"), "memphis": (35.15, -90.05, "North America"),
    "hyderabad": (17.39, 78.49, "India"), "tuas": (1.32, 103.65, "Singapore"), "shanghai": (31.23, 121.47, "China"),
    "tokyo": (35.68, 139.69, "Japan"), "sydney": (-33.87, 151.21, "Australia"), "sao paulo": (-23.55, -46.63, "South America"),
    "dubai": (25.20, 55.27, "Middle East"),
    "mumbai": (19.08, 72.88, "India"), "toronto": (43.65, -79.38, "North America"), "seoul": (37.57, 126.98, "Korea"),
    "stockholm": (59.33, 18.07, "Europe"), "johannesburg": (-26.20, 28.05, "Africa"),
}
RAIL_PAIRS = {frozenset({"Europe", "China"})}          # China-Europe rail corridor
ROAD_GROUPS = {"Europe", "North America", "India"}
LAND_MODES = ("Road", "Rail")
MODES = ("Land", "Sea", "Air")                         # the three columns shown to users


def _city(name: str):
    key = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    key = key.split(",")[0].strip()
    return CITIES.get(key)


def _km(a, b) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(h))


def _modes_for(a, b, km: float) -> dict[str, str]:
    """mode -> carrier type for each possible mode ('Land' is road or rail)."""
    out = {}
    if a[2] == b[2] and a[2] in ROAD_GROUPS:
        out["Land"] = "Road"
    elif frozenset({a[2], b[2]}) in RAIL_PAIRS:
        out["Land"] = "Rail"
    if a[2] != b[2]:                                   # same land mass (e.g. within Europe / the US) = no sea leg
        out["Sea"] = "Sea"
    out["Air"] = "Air"
    return out


def _lane_rows(run_id: str) -> pd.DataFrame:
    """Region x product lanes with their current freight per unit and planned units."""
    data = reports._intake_data(run_id)
    lanes = reports.lanes_table(data)
    if lanes.empty or "Supply_Lane" not in lanes.columns:
        return pd.DataFrame()
    f = data[data["Horizon"] == "Forecast"] if "Horizon" in data.columns else data
    qty = "Supply_Units" if "Supply_Units" in f.columns else "Demand_Units"
    units = f.groupby(["Region", "SKU"])[qty].sum().rename("Units").reset_index() if qty in f.columns else None
    out = lanes.merge(units, on=["Region", "SKU"], how="left") if units is not None else lanes.assign(Units=0)
    out["Units"] = out["Units"].fillna(0)
    return out


DAYS_PER_MONTH = 30.4
_NEED = re.compile(r"(?:Stock-out risk|Safety-stock breach) from (\d{4})-(\d{2})")


def need_by(issues: str) -> date | None:
    """The first month the product runs out or falls below safety stock, from the supply risk issues."""
    months = [date(int(y), int(m), 1) for y, m in _NEED.findall(issues or "")]
    return min(months) if months else None


def _lead_days(run_id: str) -> dict[str, int]:
    """SKU -> production lead time in days (product master Lead_Time_Months)."""
    pm = S.load_master(run_id)
    if pm.empty or "Lead_Time_Months" not in pm.columns:
        return {}
    lt = pd.to_numeric(pm["Lead_Time_Months"], errors="coerce")
    return {str(k): round(float(v) * DAYS_PER_MONTH) for k, v in zip(pm["SKU"], lt) if pd.notna(v)}


def _plan_start(rows: pd.DataFrame, run_id: str) -> date | None:
    data = reports._intake_data(run_id)
    f = data[data["Horizon"] == "Forecast"] if "Horizon" in data.columns else data
    if f.empty or "Month" not in f.columns:
        return None
    y, m = str(f["Month"].min())[:7].split("-")
    return date(int(y), int(m), 1)


def _risk(run_id: str) -> dict[str, tuple[str, str]]:
    risk = S.obj_to_df(S.read_json(run_id, "supply.json").get("risk"))
    if risk.empty:
        return {}
    return {str(r["SKU"]): (str(r.get("Risk_Level") or ""), str(r.get("Issues") or "")) for _, r in risk.iterrows()}


def compare(run_id: str, product: str = "", region: str = "") -> list[dict]:
    rows = _lane_rows(run_id)
    if rows.empty:
        return []
    if product:
        p = product.lower()
        rows = rows[rows["SKU"].str.lower().str.contains(p, regex=False) | rows["Product"].str.lower().str.contains(p, regex=False)]
    if region:
        rg = region.lower().replace("_", " ")
        rows = rows[rows["Region"].str.lower().str.replace("_", " ").str.contains(rg, regex=False)]
    risk = _risk(run_id)
    lead = _lead_days(run_id)
    start = _plan_start(rows, run_id)
    out = []
    for _, r in rows.iterrows():
        try:
            origin, dest = (x.strip() for x in str(r["Supply_Lane"]).split("→", 1))
        except ValueError:
            continue
        a, b = _city(origin), _city(dest)
        cur = r.get("Unit_Commute_Cost")
        if not a or not b or cur is None or pd.isna(cur):
            continue
        km = _km(a, b)
        possible = _modes_for(a, b, km)
        usual = possible.get("Land") if possible.get("Land") == "Road" else "Sea"
        base_per_index = float(cur) / RATE_CARD[usual]["cost_index"]
        units = float(r["Units"] or 0)
        modes = {}
        for m in MODES:
            if m not in possible:
                modes[m] = None
                continue
            kind = possible[m]
            rc = RATE_CARD[kind]
            cost = round(base_per_index * rc["cost_index"], 2)
            days = math.ceil(rc["fixed_days"] + km * rc["route_factor"] / rc["km_per_day"])
            modes[m] = {"kind": kind, "cost": cost, "days": days, "total": round(cost * units, 2),
                        "current": kind == usual}
        avail = {m: v for m, v in modes.items() if v}
        cheapest = min(avail, key=lambda m: (avail[m]["cost"], avail[m]["days"]))
        fastest = min(avail, key=lambda m: (avail[m]["days"], avail[m]["cost"]))
        level, issues = risk.get(str(r["SKU"]), ("", ""))
        lead_days = lead.get(str(r["SKU"]), 0)
        need = need_by(issues)
        days_left = (need - start).days if need and start else None
        for v in avail.values():
            v["arrival_days"] = lead_days + v["days"]
            v["in_time"] = None if days_left is None else v["arrival_days"] <= days_left
        late_all = False
        if days_left is None:
            suggested, reason = cheapest, "lowest cost (no stock-out or safety-stock breach in the plan)"
        else:
            ok = [m for m, v in avail.items() if v["in_time"]]
            if ok:
                suggested = min(ok, key=lambda m: (avail[m]["cost"], avail[m]["days"]))
                reason = (f"cheapest mode that arrives by {need:%b %Y}" if suggested != cheapest
                          else f"lowest cost, arrives by {need:%b %Y}")
            else:
                suggested, late_all = fastest, True
                reason = f"late even by the fastest mode: needed by {need:%b %Y}, expedite with the plant"
        current = next(m for m, v in avail.items() if v["current"])
        out.append({
            "region": str(r["Region"]).replace("_", " "), "sku": str(r["SKU"]), "product": r["Product"],
            "lane": str(r["Supply_Lane"]), "source": str(r.get("Supply_Source") or ""), "km": round(km),
            "units": round(units), "modes": modes, "current": current, "cheapest": cheapest, "fastest": fastest,
            "suggested": suggested, "reason": reason,
            "lead_days": lead_days, "need_by": need.isoformat()[:7] if need else None,
            "days_until_need": days_left, "late_even_fastest": late_all,
            "change_cost": round(avail[suggested]["total"] - avail[current]["total"], 2),
        })
    return sorted(out, key=lambda x: (x["product"], x["region"]))


def _cell(v) -> str:
    return "not possible" if not v else f"${v['cost']:,.2f} · {v['days']} days" + (f" ({v['kind'].lower()})" if v["kind"] in LAND_MODES else "")


def as_text(lanes: list[dict]) -> str:
    """Markdown for the assistant: one row per lane, then plain-language totals."""
    if not lanes:
        return ("No matching supply lanes: that product is not shipped to that region in this plan, "
                "or the sheets have no lane / freight data.")
    lines = ["| Product | Region | Lane | Land | Sea | Air | Cheapest | Fastest | Suggested | Plan units | Cost change vs today |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for x in lanes[:60]:
        m = x["modes"]
        lines.append(f"| {x['product']} | {x['region']} | {x['lane']} ({x['km']:,} km) | {_cell(m['Land'])} | {_cell(m['Sea'])} | "
                     f"{_cell(m['Air'])} | {x['cheapest']} | {x['fastest']} | {x['suggested']}"
                     + (f" ({x['reason']})" if x["reason"] else "") + f" | {x['units']:,} | ${x['change_cost']:,.2f} |")
    if len(lanes) > 60:
        lines.append(f"(showing 60 of {len(lanes)} lanes; filter by product or region for the rest)")
    exp = [x for x in lanes if x["suggested"] != x["current"]]
    lines.append("")
    late = [x for x in lanes if x.get("late_even_fastest")]
    if late:
        lines.append("Late even by the fastest mode (expedite with the plant or move stock): "
                     + "; ".join(f"{x['product']} / {x['region']} (needed by {x['need_by']})" for x in late[:10]))
    lines.append("Suggestion rule: the cheapest mode that arrives (production lead time + transit) before the month "
                 "the product runs out or falls below safety stock; no such month: the cheapest mode.")
    lines.append(f"Today's mode on every lane is the usual one (road within a continent, otherwise sea); "
                 f"'Cost change vs today' = extra freight over the plan months if the suggested mode is used.")
    if exp:
        lines.append(f"{len(exp)} lane(s) are suggested to change mode, adding ${sum(x['change_cost'] for x in exp):,.2f} "
                     f"of freight over the plan months.")
    lines.append(RATE_CARD_NOTE)
    return "\n".join(lines)
