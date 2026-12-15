"""The two Excel templates the agent offers in chat: a regional forecast sheet and the product
master. Built from the column lists in engine/config.py, so they can't drift from what the Data
Steward reads. Each has example rows on the data sheet and a "How to fill this in" sheet."""
from __future__ import annotations

import io
from functools import lru_cache

import pandas as pd

from engine import config as C

REGION = "region_template.xlsx"
MASTER = "product_master_template.xlsx"

REGION_COLUMNS = [                                  # (column, needed?, what it is)
    ("Region", "Optional", "Region name. If left out, it is taken from the file name."),
    ("SKU", "Required", "Product code."),
    ("Product", "Required", "Product name."),
    ("Month", "Required", "YYYY-MM. Nov-2026 and 2026/11 also work."),
    ("Team_Forecast", "Required*", "The regional team's forecast, in units."),
    ("Statistical_Baseline", "Required*", "The system's statistical forecast, in units. *One of the two forecast columns is enough."),
    ("Actual", "Recommended", "Units actually used, for past months. 12 months or more allows a statistical forecast."),
    ("Demand_Units", "Optional", "Demand. Default: actual usage (past) or the team forecast (future)."),
    ("Supply_Units", "Optional", "Planned supply. Default: supply meets demand, so shortfalls cannot be seen."),
    ("Supply_Source", "Optional", "Plant the product ships from."),
    ("Supply_Lane", "Optional", "Origin city → destination city, with the arrow. Needed to compare sea, air and land freight."),
    ("Unit_COGS", "Optional", "Drug cost per unit, US dollars."),
    ("Unit_Commute_Cost", "Optional", "Freight cost per unit, US dollars."),
    ("Unit_Price", "Optional", "Selling price per unit, US dollars."),
]
MASTER_COLUMNS = [
    ("SKU", "Required", "Product code, as in the regional files."),
    ("Product", "Required", "Product name."),
    ("Unit_COGS", "Recommended", "Drug cost per unit, US dollars."),
    ("Unit_Commute_Cost", "Recommended", "Freight cost per unit, US dollars."),
    ("Unit_Price", "Recommended", "Selling price per unit, US dollars."),
    ("On_Hand_Units", "Recommended", "Stock on hand now. Needed to see when stock runs out."),
    ("Monthly_Capacity_Units", "Recommended", "Most units that can be supplied in a month."),
    ("Safety_Stock_Units", "Recommended", "Target buffer stock."),
    ("Lead_Time_Months", "Recommended", "Months from order to delivery. Needed for reorder dates."),
    ("Batch_Expiry_Month", "Optional", "YYYY-MM when the batch expires."),
    ("Expiring_Units", "Optional", "Units in that batch."),
]


def _months(n_past: int, n_next: int) -> list[str]:
    return [str(pd.Period(C.planning_month(), "M") + i) for i in range(-n_past, n_next)]


def _region_rows() -> list[dict]:
    rows = []
    for i, m in enumerate(_months(3, 3)):
        past = i < 3
        rows.append({"Region": "Europe", "SKU": "DEMO-001", "Product": "Example product 50mg", "Month": m,
                     "Team_Forecast": 1050 + 10 * i, "Statistical_Baseline": 1000 + 10 * i,
                     "Actual": 1020 + 10 * i if past else None, "Demand_Units": None, "Supply_Units": 1100,
                     "Supply_Source": "Cork", "Supply_Lane": "Cork → Frankfurt", "Unit_COGS": 3.2,
                     "Unit_Commute_Cost": 0.4, "Unit_Price": 12.5})
    return rows


_MASTER_ROW = {"SKU": "DEMO-001", "Product": "Example product 50mg", "Unit_COGS": 3.2, "Unit_Commute_Cost": 0.4,
               "Unit_Price": 12.5, "On_Hand_Units": 4000, "Monthly_Capacity_Units": 2500, "Safety_Stock_Units": 800,
               "Lead_Time_Months": 2, "Batch_Expiry_Month": None, "Expiring_Units": None}


def build(name: str) -> bytes | None:
    """The template's bytes, or None for an unknown name. Its example months follow the planning month."""
    return _build(name, C.planning_month())


@lru_cache(maxsize=4)
def _build(name: str, first_month: str) -> bytes | None:
    if name == REGION:
        cols, rows, sheet = REGION_COLUMNS, _region_rows(), "Forecast"
    elif name == MASTER:
        cols, rows, sheet = MASTER_COLUMNS, [_MASTER_ROW], "Product master"
    else:
        return None
    from openpyxl.styles import Alignment, Font, PatternFill
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        pd.DataFrame(rows, columns=[c for c, _, _ in cols]).to_excel(xw, sheet_name=sheet, index=False)
        pd.DataFrame(cols, columns=["Column", "Needed", "What to enter"]).to_excel(xw, sheet_name="How to fill this in", index=False)
        for ws in xw.book.worksheets:
            for c in ws[1]:
                c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="16325F")
                c.alignment = Alignment(vertical="center")
            ws.freeze_panes = "A2"
            for col in ws.columns:
                width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(width + 3, 12), 90)
    return buf.getvalue()


def columns_text() -> str:
    """The columns in words, for replies and for the model."""
    line = lambda cols: "\n".join(f"- `{c}` ({need.lower().rstrip('*')}): {what}" for c, need, what in cols)     # noqa: E731
    return f"**Regional file**\n{line(REGION_COLUMNS)}\n\n**Product master**\n{line(MASTER_COLUMNS)}"
