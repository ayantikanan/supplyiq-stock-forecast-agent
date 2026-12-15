"""Build the files to upload by hand during a demo  ->  data/demo_uploads/

    python scripts/make_demo_uploads.py

A_all_regions_mixed_formats/   every region + the product master, in different structured formats
    The same numbers that are in BigQuery now (data/demo_base), so uploading all seven
    reproduces today's plan exactly (177,049 units, $5,046,997): proof that every format
    is read correctly.
        North America plan.xlsx           Excel, the standard template
        Europe plan.csv                   CSV from European Excel: semicolons, comma decimals
        APAC plan.json                    JSON records, as an API / system export
        Greater China plan.xlsx           Excel with a "Read me" cover sheet; data on sheet "Plan" (no costs)
        LATAM plan.ods                    OpenDocument spreadsheet (LibreOffice / Google Sheets)
        MEA plan.tsv                      tab-separated text
        product master.csv                the product master as CSV

B_what_if_scenarios/   three changes to show the plan, BigQuery and the dashboard reacting
    1 LATAM tender update.csv         LATAM won a hospital tender: Jan-Apr 2027 forecast for Oncovex 50mg
                                      and Respiclear Inhaler +35%, supply not raised -> LATAM shortfall
    2 Japan new market.json           a brand-new region (never uploaded before), Japanese team's template
    3 Europe Cork constraint.xlsx     the Cork plant ships only 60% of the two oncology products in
                                      Jan-Mar 2027 -> Europe coverage drops; nothing else changes
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_varied_sheets as mvs  # noqa: E402  (the regional layouts used by the demo sheets)

BASE = ROOT / "data" / "demo_base"            # what is in BigQuery now, one file per region + master
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "demo_uploads"
A = OUT / "A_all_regions_mixed_formats"
B = OUT / "B_what_if_scenarios"
PLAN_2027 = ["2027-01", "2027-02", "2027-03", "2027-04"]


def base(region: str) -> pd.DataFrame:
    d = pd.read_excel(BASE / f"region_{region}.xlsx")
    if "Unit_Drug_Cost" not in d.columns and "Unit_COGS" in d.columns:
        d["Unit_Drug_Cost"] = d["Unit_COGS"]
    for c in ["Max_Usage_5Y", "Min_Usage_5Y", "Avg_Usage_5Y"]:
        if c not in d.columns:
            d[c] = None
    return d


def xlsx(sheets: dict, path: Path, title: list[str] | None = None) -> Path:
    mvs.OUT = path.parent
    tmp = mvs.write("__tmp", dict(sheets, **({"_title": title} if title else {})))
    if path.exists():
        path.unlink()
    tmp.rename(path)
    return path


# ----------------------------------------------------------------- set A
def north_america():
    return xlsx(mvs.north_america(base("North_America")), A / "North America plan.xlsx")


def europe_csv():
    d = base("Europe")
    t = mvs.europe(d)["EU Plan"].copy()
    t["Period"] = pd.to_datetime(t["Period"]).dt.strftime("%m/%Y")
    p = A / "Europe plan.csv"
    p.write_bytes(t.to_csv(index=False, sep=";", decimal=",").encode("cp1252", errors="replace"))
    return p


def apac_json():
    d = base("APAC")
    recs = [{"territory": r.Region, "product_code": r.SKU, "product_name": r.Product, "month": r.Month,
             "baseline_forecast": r.Statistical_Baseline, "team_forecast": r.Team_Forecast,
             "actual_units": None if pd.isna(r.Actual) else r.Actual, "demand_units": r.Demand_Units, "supply_units": r.Supply_Units,
             "source_site": r.Supply_Source, "trade_lane": r.Supply_Lane, "unit_cost": r.Unit_Drug_Cost,
             "freight_per_unit": r.Unit_Commute_Cost, "list_price": r.Unit_Price} for r in d.itertuples()]
    p = A / "APAC plan.json"
    p.write_text(json.dumps({"exported_by": "APAC planning system", "currency": "USD", "data": recs}, indent=1, default=str), encoding="utf-8")
    return p


def greater_china_xlsx():
    # a "Read me" cover sheet first, the data on sheet "Plan", months as "2026/11", no costs
    return xlsx(mvs.greater_china(base("Greater_China")), A / "Greater China plan.xlsx")


def latam_ods():
    t = mvs.latam(base("LATAM"))["Forecast"]
    p = A / "LATAM plan.ods"
    with pd.ExcelWriter(p, engine="odf") as xw:
        t.to_excel(xw, sheet_name="Forecast", index=False)
    return p


def mea_tsv():
    d = base("MEA")
    t = d[["Region", "SKU", "Product", "Month", "Statistical_Baseline", "Team_Forecast", "Actual", "Demand_Units", "Supply_Units",
           "Supply_Source", "Supply_Lane", "Unit_Drug_Cost", "Unit_Commute_Cost", "Unit_Price"]]
    p = A / "MEA plan.tsv"
    p.write_text(t.to_csv(index=False, sep="\t"), encoding="utf-8")
    return p


def master_csv():
    p = A / "product master.csv"
    p.write_text(pd.read_excel(BASE / "product_master.xlsx").to_csv(index=False), encoding="utf-8")
    return p


# ----------------------------------------------------------------- set B
def latam_tender():
    d = base("LATAM")
    hit = d["Month"].isin(PLAN_2027) & d["SKU"].isin(["ONCO-050", "RESP-200"])
    for c in ["Team_Forecast", "Demand_Units"]:
        d.loc[hit, c] = (d.loc[hit, c] * 1.35).round(0)
    t = mvs.latam(d)["Forecast"]                       # LATAM layout: no Region column, "11/2026" months, "$4.20" prices
    p = B / "1 LATAM tender update.csv"
    p.write_text(t.to_csv(index=False), encoding="utf-8")
    return p


def japan_new():
    d = pd.read_excel(ROOT / "data" / "canonical" / "region_APAC.xlsx")
    for c in ["Team_Forecast", "Statistical_Baseline", "Actual", "Demand_Units", "Supply_Units"]:
        d[c] = (d[c] * 0.55).round(0)
    recs = [{"Country": "Japan", "Item Code": r.SKU, "Item Name": r.Product, "Month": r.Month,
             "Statistical Forecast": r.Statistical_Baseline, "Sales Forecast": r.Team_Forecast,
             "Actual": None if pd.isna(r.Actual) else r.Actual, "Demand": r.Demand_Units, "Supply": r.Supply_Units,
             "Source Plant": r.Supply_Source, "Trade Lane": "Tuas, SG → Tokyo, JP", "Unit Cost (USD)": r.Unit_Drug_Cost,
             "Freight (USD)": round(r.Unit_Commute_Cost * 1.2, 2), "Selling Price (USD)": r.Unit_Price} for r in d.itertuples()]
    p = B / "2 Japan new market.json"
    p.write_text(json.dumps(recs, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    return p


def europe_cork():
    d = base("Europe")
    hit = d["Month"].isin(PLAN_2027[:3]) & d["SKU"].isin(["ONCO-120", "ONCO-050"])
    d.loc[hit, "Supply_Units"] = (d.loc[hit, "Supply_Units"] * 0.6).round(0)
    return xlsx(mvs.europe(d), B / "3 Europe Cork constraint.xlsx")


def main() -> int:
    for folder in (A, B):                      # clear the generated files (the folder may be open in Explorer)
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            if old.is_file():
                old.unlink()
    for build in (north_america, europe_csv, apac_json, greater_china_xlsx, latam_ods, mea_tsv, master_csv,
                  latam_tender, japan_new, europe_cork):
        p = build()
        print(f"  {p.parent.name}/{p.name}  ({p.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
