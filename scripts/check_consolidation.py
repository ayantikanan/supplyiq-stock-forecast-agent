"""Check that the Data Steward reads the varied regional sheets correctly: consolidate
data/input and compare it, number by number, with the clean originals in data/canonical.

    python scripts/check_consolidation.py [input_dir]

Exits 1 if anything that must match does not.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import forecast, intake  # noqa: E402

CANON = ROOT / "data" / "canonical"


def main(input_dir: Path) -> int:
    res = intake.run(input_dir)
    got = res.data
    want = pd.concat([pd.read_excel(p) for p in sorted(CANON.glob("region_*.xlsx"))], ignore_index=True)
    want["Region"] = want["Region"].astype(str)
    fails = []

    def check(name, ok, detail=""):
        print(("  PASS  " if ok else "  FAIL  ") + name + (f"   {detail}" if detail else ""))
        if not ok:
            fails.append(name)

    print(f"Files read: {len(res.files_loaded)}  |  rows: {len(got)} (expected {len(want)})")
    check("every file read", len(res.files_loaded) == 6, ", ".join(res.files_loaded))
    check("no ERROR issues", not any(i["Severity"] == "ERROR" for i in res.issues))
    check("total rows", len(got) == len(want), f"{len(got)} vs {len(want)}")

    rows_got = got.groupby("Region").size()
    rows_want = want.groupby("Region").size()
    check("rows per region", rows_got.sort_index().to_dict() == rows_want.sort_index().to_dict(),
          str(rows_got.to_dict()))
    check("products per region", got.groupby("Region")["SKU"].nunique().to_dict()
          == want.groupby("Region")["SKU"].nunique().to_dict())
    check("months covered", (got["Month"].min(), got["Month"].max()) == (want["Month"].min(), want["Month"].max()),
          f"{got['Month'].min()} .. {got['Month'].max()}")

    def total(df, col, by=("Region",)):
        return df.groupby(list(by))[col].sum().round(0).astype("int64").sort_index()

    for col in ["Team_Forecast", "Actual"]:
        check(f"{col} per region", total(got, col).equals(total(want, col)))
    # every team forecast number per region x product x month
    k = ["Region", "SKU", "Month"]
    m = want[k + ["Team_Forecast"]].merge(got[k + ["Team_Forecast"]], on=k, suffixes=("_want", "_got"), how="outer")
    check("team forecast, cell by cell", (m["Team_Forecast_want"].round(0) == m["Team_Forecast_got"].round(0)).all(),
          f"{len(m)} cells")
    # demand / supply match wherever the sheet carried them (MEA has none: filled from forecast/actual)
    carries = got["Region"] != "MEA"
    for col in ["Demand_Units", "Supply_Units"]:
        check(f"{col} (regions that send it)", total(got[carries], col).equals(total(want[want["Region"] != "MEA"], col)))
    # costs/prices per product: same as the originals wherever the sheet had them
    for col in ["Unit_COGS", "Unit_Price"]:
        src = "Unit_Drug_Cost" if col == "Unit_COGS" else col
        g = got.dropna(subset=[col]).groupby(["Region", "SKU"])[col].first().round(2)
        w = want.groupby(["Region", "SKU"])[src].first().round(2).reindex(g.index)
        check(f"{col} per region x product", (g == w).all(), f"{len(g)} region-products carry it")

    # the consensus plan: sum of the regions' team forecasts per product and month
    fc = forecast.run(got)
    plan = fc.consensus.groupby(["SKU", "Month"])["Consensus_Units"].sum()
    fut = want[want["Actual"].isna()].groupby(["SKU", "Month"])["Team_Forecast"].sum()
    check("consensus plan = sum of regional forecasts", (plan.round(0) == fut.reindex(plan.index).round(0)).all(),
          f"{int(plan.sum()):,} units")

    print("\nData-quality notes the Data Steward raised:")
    for i in res.issues:
        print(f"  [{i['Severity']}] {i['Source']}: {i['Message']}")
    print("\n" + ("ALL CHECKS PASSED" if not fails else f"{len(fails)} CHECK(S) FAILED: {', '.join(fails)}"))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "input"))
