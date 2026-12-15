"""
Formatting layer for the consolidated workbook.

Keeps all openpyxl styling in one place so the orchestrator stays about the
business logic. Applies header styling, sensible number/percent/currency
formats (inferred from column names), column widths, freeze panes, autofilter
and conditional fills for risk / flag columns.
"""
from __future__ import annotations

import pandas as pd
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from . import config as C

# Palette
HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
TITLE_FONT = Font(color="1F3864", bold=True, size=16)
SUB_FONT = Font(color="595959", italic=True, size=10)
SECTION_FONT = Font(color="1F3864", bold=True, size=12)

FILL_HIGH = PatternFill("solid", fgColor="F4CCCC")    # red-ish
FILL_MED = PatternFill("solid", fgColor="FCE5CD")     # orange-ish
FILL_LOW = PatternFill("solid", fgColor="D9EAD3")     # green-ish
FILL_POS = PatternFill("solid", fgColor="D9EAD3")
FILL_NEG = PatternFill("solid", fgColor="F4CCCC")

THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

PCT_COLS = {"Adjustment_Pct", "Margin_Pct", "Net_Margin_Pct", "Fill_Rate", "Capacity_Utilisation",
            "Peak_Capacity_Utilisation", "FVA_Pct", "Baseline_MAPE", "Team_MAPE"}
MONEY_HINTS = ("COGS", "Revenue", "Margin", "Price", "Cost", "Value")
INT_HINTS = ("Units", "Stock", "Capacity", "Baseline", "Forecast", "Demand",
             "On_Hand", "Writeoff", "Consensus")


def _number_format(col: str) -> str | None:
    if col in PCT_COLS:
        return "0.0%"
    if col in ("Avg_Unit_COGS", "Avg_Unit_Commute"):
        return '"$"#,##0.00'
    if col == "Months_Cover" or col == "Min_Months_Cover":
        return "0.00"
    if any(h in col for h in MONEY_HINTS):
        return '"$"#,##0.00'
    if any(h in col for h in INT_HINTS):
        return "#,##0"
    return None


def write_table(
    ws: Worksheet,
    df: pd.DataFrame,
    start_row: int = 1,
    title: str | None = None,
) -> int:
    """Write a dataframe as a styled table; return the next free row."""
    row = start_row
    if title:
        ws.cell(row=row, column=1, value=title).font = SECTION_FONT
        row += 1

    if df is None or df.empty:
        ws.cell(row=row, column=1, value="(no rows)").font = SUB_FONT
        return row + 2

    header_row = row
    for j, col in enumerate(df.columns, start=1):
        c = ws.cell(row=header_row, column=j, value=str(col).replace("_", " "))
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BORDER

    for i, (_, record) in enumerate(df.iterrows(), start=1):
        r = header_row + i
        for j, col in enumerate(df.columns, start=1):
            val = record[col]
            if pd.isna(val):
                val = None
            c = ws.cell(row=r, column=j, value=val)
            c.border = BORDER
            fmt = _number_format(str(col))
            if fmt and isinstance(val, (int, float)):
                c.number_format = fmt
        _apply_conditional(ws, df, header_row + i, i - 1)

    # column widths
    for j, col in enumerate(df.columns, start=1):
        width = max(len(str(col)) + 2, 12)
        # empty cells count as 0 characters (newer pandas keeps them empty even after astype(str))
        sample = df[col].head(40).map(lambda v: 0 if v is None or v != v else len(str(v)))
        if len(sample):
            width = max(width, int(sample.max()) + 2)
        ws.column_dimensions[get_column_letter(j)].width = min(width, 42)

    ws.auto_filter.ref = (
        f"{get_column_letter(1)}{header_row}:"
        f"{get_column_letter(len(df.columns))}{header_row + len(df)}"
    )
    return header_row + len(df) + 2


def _apply_conditional(ws: Worksheet, df: pd.DataFrame, excel_row: int, df_pos: int) -> None:
    """Colour whole rows / cells based on risk, flags and sign."""
    cols = list(df.columns)
    record = df.iloc[df_pos]

    def fill_row(fill):
        for j in range(1, len(cols) + 1):
            ws.cell(row=excel_row, column=j).fill = fill

    if "Risk_Level" in cols:
        level = str(record["Risk_Level"])
        fill_row({"High": FILL_HIGH, "Medium": FILL_MED, "Low": FILL_LOW}.get(level))
    elif "Flags" in cols and str(record["Flags"]).strip():
        flags = str(record["Flags"])
        if "STOCK-OUT" in flags or "CAPACITY-BREACH" in flags:
            fill_row(FILL_HIGH)
        elif "SAFETY-BREACH" in flags or "CAPACITY-WATCH" in flags:
            fill_row(FILL_MED)
    elif "Verdict" in cols:
        v = str(record["Verdict"])
        if v == "Added value":
            fill_row(FILL_POS)
        elif v == "Hurt accuracy":
            fill_row(FILL_NEG)
    elif "Low_Margin_Flag" in cols and bool(record["Low_Margin_Flag"]):
        fill_row(FILL_MED)
    elif "Severity" in cols:
        sev = str(record["Severity"])
        fill_row(FILL_HIGH if sev == "ERROR" else FILL_MED)


def write_narrative_sheet(ws: Worksheet, title: str, subtitle: str, lines: list[str]) -> None:
    """Render the Gemini narrative as readable prose with bold section headings."""
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 110
    ws.cell(row=1, column=1, value=title).font = TITLE_FONT
    ws.cell(row=2, column=1, value=subtitle).font = SUB_FONT

    row = 4
    heading_words = {"DEMAND", "FORECAST", "SUPPLY", "FINANCIALS", "RECOMMENDED"}
    for raw in lines:
        text = raw.strip()
        c = ws.cell(row=row, column=1, value=text if text else None)
        c.alignment = Alignment(wrap_text=True, vertical="top")
        stripped = text.rstrip(":")
        is_heading = stripped.isupper() and (stripped.split(" ")[0] in heading_words)
        if is_heading:
            c.font = SECTION_FONT
        row += 1


def write_summary_sheet(ws: Worksheet, title: str, subtitle: str, blocks: list) -> None:
    """blocks: list of ('title', dataframe) rendered top to bottom."""
    ws.cell(row=1, column=1, value=title).font = TITLE_FONT
    ws.cell(row=2, column=1, value=subtitle).font = SUB_FONT
    row = 4
    for block_title, df in blocks:
        row = write_table(ws, df, start_row=row, title=block_title)
    ws.sheet_view.showGridLines = False
