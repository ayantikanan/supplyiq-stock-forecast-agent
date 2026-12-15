"""Turn the clean demo sheets (data/canonical/) into six regional sheets that look like
they came from six different teams — different column names, column order, extra
columns, missing columns, month formats, title rows, cover sheets and numbers typed
as text — the way real regional files arrive. The Data Steward must still read
them all correctly (see scripts/check_consolidation.py).

    python scripts/make_varied_sheets.py            # data/canonical -> data/input

Region            How it differs
North America     standard template, columns reordered, real Excel dates, extra "Sales Rep" / "Comments"
Europe            other header names (Market, Material, Brand, Period, Stat Forecast, Final Forecast …),
                  costs as "Drug Cost ($)" etc., no usage-statistics columns, sheet named "EU Plan"
APAC              two title lines + blank row above the header, months as "Nov-2026",
                  short names (Team Fcst, Demand Qty, Freight per Unit, List Price …), a "Notes" column
Greater China     a "Read me" cover sheet first, data on sheet "Plan", months as "2026/11",
                  no cost columns (costs then come from the product master)
LATAM             no Region column (taken from the file name), months as "11/2026",
                  volumes typed as text with thousands separators, prices as "$4.20", a "Channel" column
MEA               minimal sheet: Region, SKU, Product, Month as 202611, Forecast, Actual only
                  (no baseline, no demand/supply, no costs, no supply lanes)
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "data" / "canonical"
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "input"
MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _load(region: str) -> pd.DataFrame:
    return pd.read_excel(SRC / f"region_{region}.xlsx")


def _ym(m: str) -> tuple[int, int]:
    y, mo = str(m)[:7].split("-")
    return int(y), int(mo)


def _int(v):
    return None if pd.isna(v) else int(round(float(v)))


def north_america(d: pd.DataFrame) -> dict:
    d = d.copy()
    d["Month"] = pd.to_datetime(d["Month"] + "-01")                      # real Excel dates
    d["Sales Rep"] = d["SKU"].map(lambda s: {"CARD": "J. Patel", "ONCO": "M. Chen", "RESP": "A. Gomez"}.get(s[:4], "K. Lee"))
    d["Comments"] = ""
    d.loc[d["Actual"].isna(), "Comments"] = "plan"
    cols = ["Region", "Month", "SKU", "Product", "Team_Forecast", "Statistical_Baseline", "Actual", "Demand_Units",
            "Supply_Units", "Unit_Price", "Unit_Drug_Cost", "Unit_Commute_Cost", "Supply_Source", "Supply_Lane",
            "Max_Usage_5Y", "Min_Usage_5Y", "Avg_Usage_5Y", "Sales Rep", "Comments"]
    return {"Forecast": d[cols]}


def europe(d: pd.DataFrame) -> dict:
    d = d.copy()
    d["Month"] = pd.to_datetime(d["Month"] + "-01")
    t = pd.DataFrame({
        "Market": d["Region"], "Material": d["SKU"], "Brand": d["Product"], "Period": d["Month"],
        "Stat Forecast": d["Statistical_Baseline"], "Final Forecast": d["Team_Forecast"], "Actuals": d["Actual"],
        "Market Demand": d["Demand_Units"], "Shipped Units": d["Supply_Units"], "Plant": d["Supply_Source"],
        "Route": d["Supply_Lane"], "Drug Cost ($)": d["Unit_Drug_Cost"], "Freight ($)": d["Unit_Commute_Cost"],
        "Selling Price ($)": d["Unit_Price"]})
    return {"EU Plan": t.sort_values(["Period", "Material"])}


def apac(d: pd.DataFrame) -> dict:
    d = d.copy()
    d["Month"] = d["Month"].map(lambda m: f"{MON[_ym(m)[1] - 1]}-{_ym(m)[0]}")    # Nov-2026
    t = pd.DataFrame({
        "Territory": d["Region"], "Product Code": d["SKU"], "Product Name": d["Product"], "Month": d["Month"],
        "Baseline": d["Statistical_Baseline"], "Team Fcst": d["Team_Forecast"], "Actual Units": d["Actual"],
        "Demand Qty": d["Demand_Units"], "Supply Qty": d["Supply_Units"], "Source Site": d["Supply_Source"],
        "Trade Lane": d["Supply_Lane"], "Unit Cost": d["Unit_Drug_Cost"], "Freight per Unit": d["Unit_Commute_Cost"],
        "List Price": d["Unit_Price"], "Max Monthly Usage": d["Max_Usage_5Y"], "Min Monthly Usage": d["Min_Usage_5Y"],
        "Avg Monthly Usage": d["Avg_Usage_5Y"], "Notes": ""})
    return {"Demand Plan": t, "_title": ["APAC Regional Demand Plan", "Prepared by APAC planning · volumes in units, money in USD"]}


def greater_china(d: pd.DataFrame) -> dict:
    d = d.copy()
    d["Month"] = d["Month"].map(lambda m: f"{_ym(m)[0]}/{_ym(m)[1]:02d}")          # 2026/11
    cols = ["Region", "SKU", "Product", "Month", "Statistical_Baseline", "Team_Forecast", "Actual",
            "Demand_Units", "Supply_Units", "Supply_Source", "Supply_Lane"]       # no costs, no usage stats
    readme = pd.DataFrame({"Read me": ["Greater China demand plan.", "Data is on the 'Plan' sheet.",
                                       "Costs are maintained in the global product master."]})
    return {"Read me": readme, "Plan": d[cols]}


def latam(d: pd.DataFrame) -> dict:
    d = d.copy()
    d["Month"] = d["Month"].map(lambda m: f"{_ym(m)[1]:02d}/{_ym(m)[0]}")          # 11/2026
    txt = lambda s: s.map(lambda v: "" if pd.isna(v) else f"{_int(v):,}")       # "1,234"
    usd = lambda s: s.map(lambda v: "" if pd.isna(v) else f"${float(v):.2f}")   # "$4.20"
    t = pd.DataFrame({                                                           # no Region column
        "Month": d["Month"], "Product": d["Product"], "SKU": d["SKU"], "Channel": "Hospital",
        "Team Forecast": txt(d["Team_Forecast"]), "Baseline Forecast": txt(d["Statistical_Baseline"]),
        "Actual": txt(d["Actual"]), "Demand": txt(d["Demand_Units"]), "Supplied": txt(d["Supply_Units"]),
        "Unit Price (USD)": usd(d["Unit_Price"]), "Unit Cost (USD)": usd(d["Unit_Drug_Cost"]),
        "Freight (USD)": usd(d["Unit_Commute_Cost"]), "Source": d["Supply_Source"], "Lane": d["Supply_Lane"]})
    return {"Forecast": t}


def mea(d: pd.DataFrame) -> dict:
    d = d.copy()
    t = pd.DataFrame({"Region": d["Region"], "SKU": d["SKU"], "Product": d["Product"],
                      "Month": d["Month"].map(lambda m: _ym(m)[0] * 100 + _ym(m)[1]),      # 202611
                      "Forecast": d["Team_Forecast"], "Actual": d["Actual"]})
    return {"Sheet1": t}


BUILDERS = {"North_America": north_america, "Europe": europe, "APAC": apac,
            "Greater_China": greater_china, "LATAM": latam, "MEA": mea}


def write(region: str, sheets: dict) -> Path:
    path = OUT / f"region_{region}.xlsx"
    title = sheets.pop("_title", None)
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, frame in sheets.items():
            start = len(title) + 1 if (title and name != "Read me") else 0
            frame.to_excel(xw, sheet_name=name, index=False, startrow=start)
            if title and start:
                ws = xw.sheets[name]
                for i, line in enumerate(title, 1):
                    ws.cell(row=i, column=1, value=line)
    # readable widths + bold header (first table row) on each sheet
    from openpyxl import load_workbook
    from openpyxl.styles import Font
    wb = load_workbook(path)
    for ws in wb.worksheets:
        for col in ws.columns:
            width = max((len(str(c.value)) for c in col[:60] if c.value is not None), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 9), 40)
        hdr = (len(title) + 2) if (title and ws.title != "Read me") else 1
        for c in ws[hdr]:
            c.font = Font(bold=True)
    wb.save(path)
    return path


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for region, build in BUILDERS.items():
        p = write(region, build(_load(region)))
        print(f"  wrote {p.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
