"""More input data for demos  ->  data/demo_uploads/C_new_markets and D_more_scenarios

    python scripts/make_more_sheets.py

C_new_markets/   five markets that are not in BigQuery yet, each from a different team / format.
    Each is modelled on an existing region (same products, plants and prices), scaled to the
    market's size, with its own month-to-month noise and its own destination city, so it is
    a genuinely new region in the plan (and a new lane in the freight comparison).
        India plan.xlsx            title rows above the header, months as "Nov-2026" (APAC template)
        Canada plan.csv            the standard template as CSV, real dates
        South Korea plan.json      a planning-system export, its own field names
        Nordics plan.ods           OpenDocument, European headers (Market, Material, Period …)
        South Africa plan.xlsx     a "Read me" cover sheet, data on sheet "Plan", no costs (from the master)

D_more_scenarios/   two more what-ifs on regions already in BigQuery
        4 North America flu season.xlsx   Respiclear demand +30% Dec 2026 - Feb 2027, supply not raised
        5 APAC Tuas plant outage.csv      everything shipped from Tuas -50% Jan - Feb 2027
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))
import make_varied_sheets as mvs  # noqa: E402
from make_demo_uploads import base, xlsx  # noqa: E402
from shared import freight  # noqa: E402

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "demo_uploads"
C = OUT / "C_new_markets"
D = OUT / "D_more_scenarios"
VOL = ["Statistical_Baseline", "Team_Forecast", "Actual", "Demand_Units", "Supply_Units",
       "Max_Usage_5Y", "Min_Usage_5Y", "Avg_Usage_5Y"]

# region name -> (modelled on, scale, destination as written in the lane, seed)
MARKETS = {
    "India":        ("APAC",          0.85, "Mumbai, IN",          11),
    "Canada":       ("North_America", 0.30, "Toronto, ON, CA",     12),
    "South_Korea":  ("Greater_China", 0.45, "Seoul, KR",           13),
    "Nordics":      ("Europe",        0.35, "Stockholm, SE",       14),
    "South_Africa": ("MEA",           0.60, "Johannesburg, ZA",    15),
}


def market(region: str) -> pd.DataFrame:
    src, scale, dest, seed = MARKETS[region]
    d = base(src).copy()
    rng = np.random.default_rng(seed)
    sku_f = {s: rng.uniform(0.8, 1.2) for s in d["SKU"].unique()}        # each product sells differently here
    month_f = rng.normal(1.0, 0.05, len(d)).clip(0.85, 1.15)              # month-to-month noise
    f = d["SKU"].map(sku_f).to_numpy() * scale
    for c in VOL:
        if c in d.columns:
            k = f if c.endswith("_5Y") else f * month_f
            d[c] = (pd.to_numeric(d[c], errors="coerce") * k).round(0)
    d["Supply_Units"] = d[["Supply_Units", "Demand_Units"]].min(axis=1)  # noise must not over-supply
    d["Region"] = region
    # same plant, new destination; freight per unit follows the distance
    b = freight._city(dest)
    new_lane, new_freight = [], []
    for lane, cost in zip(d["Supply_Lane"], d["Unit_Commute_Cost"]):
        origin, old_dest = (x.strip() for x in str(lane).split("→", 1))
        a, o = freight._city(origin), freight._city(old_dest)
        ratio = (max(freight._km(a, b), 300) / max(freight._km(a, o), 300)) ** 0.6 if a and o and b else 1.0
        new_lane.append(f"{origin} → {dest}")
        new_freight.append(round(float(cost) * ratio, 2))
    d["Supply_Lane"], d["Unit_Commute_Cost"] = new_lane, new_freight
    return d


# ----------------------------------------------------------------- set C
def india():
    return xlsx(mvs.apac(market("India")), C / "India plan.xlsx",
                title=["India Demand Plan", "Prepared by India commercial planning · units, USD"])


def canada():
    t = mvs.north_america(market("Canada"))["Forecast"].copy()
    t["Month"] = t["Month"].dt.strftime("%Y-%m-%d")
    p = C / "Canada plan.csv"
    p.write_text(t.to_csv(index=False), encoding="utf-8")
    return p


def south_korea():
    d = market("South_Korea")
    recs = [{"country": "South Korea", "item_code": r.SKU, "item_name": r.Product, "period": r.Month,
             "stat_forecast": r.Statistical_Baseline, "sales_forecast": r.Team_Forecast,
             "actual": None if pd.isna(r.Actual) else r.Actual, "demand": r.Demand_Units, "supply": r.Supply_Units,
             "plant": r.Supply_Source, "lane": r.Supply_Lane, "unit_cost_usd": r.Unit_Drug_Cost,
             "freight_usd": r.Unit_Commute_Cost, "price_usd": r.Unit_Price} for r in d.itertuples()]
    p = C / "South Korea plan.json"
    p.write_text(json.dumps({"source": "Korea ERP export", "currency": "USD", "rows": recs},
                            indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    return p


def nordics():
    t = mvs.europe(market("Nordics"))["EU Plan"]
    p = C / "Nordics plan.ods"
    with pd.ExcelWriter(p, engine="odf") as xw:
        t.to_excel(xw, sheet_name="Nordic Plan", index=False)
    return p


def south_africa():
    sheets = mvs.greater_china(market("South_Africa"))
    sheets["Read me"] = pd.DataFrame({"Read me": ["South Africa demand plan (new market).", "Data is on the 'Plan' sheet.",
                                                  "Costs come from the global product master."]})
    return xlsx(sheets, C / "South Africa plan.xlsx")


# ----------------------------------------------------------------- set D
def na_flu():
    d = base("North_America")
    hit = d["Month"].isin(["2026-12", "2027-01", "2027-02"]) & d["SKU"].str.startswith("RESP")
    for c in ["Team_Forecast", "Demand_Units"]:
        d.loc[hit, c] = (d.loc[hit, c] * 1.30).round(0)
    return xlsx(mvs.north_america(d), D / "4 North America flu season.xlsx")


def apac_tuas():
    d = base("APAC")
    hit = d["Month"].isin(["2027-01", "2027-02"]) & d["Supply_Source"].str.startswith("Tuas")
    d.loc[hit, "Supply_Units"] = (d.loc[hit, "Supply_Units"] * 0.5).round(0)
    t = mvs.apac(d)["Demand Plan"]
    p = D / "5 APAC Tuas plant outage.csv"
    p.write_text(t.to_csv(index=False), encoding="utf-8")
    return p


def main() -> int:
    for folder in (C, D):
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            if old.is_file():
                old.unlink()
    for build in (india, canada, south_korea, nordics, south_africa, na_flu, apac_tuas):
        p = build()
        print(f"  {p.parent.name}/{p.name}  ({p.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
