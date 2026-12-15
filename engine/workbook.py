"""
Orchestrator agent
===================
Coordinates the pipeline — the role the Orchestrator plays in the reference
architecture: it hands work to each sub-agent, combines the answers, and writes
the single consolidated review pack (one Excel workbook).

    Intake  ->  Forecast  ->  Supply  ->  Cost  ->  consolidated_forecast.xlsx

Exposes `run_pipeline()` returning a `PipelineResult`, and `build_workbook()`
which renders the Excel. `run.py` is the thin CLI wrapper.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
from openpyxl import Workbook

from . import config as C
from . import excel_writer as X
from .utils import safe_div
from . import cost as cost_agent
from . import forecast as forecast_agent
from . import intake as intake_agent
from . import narrative as narrative_agent
from . import supply as supply_agent


@dataclass
class PipelineResult:
    intake: intake_agent.IntakeResult
    forecast: forecast_agent.ForecastResult
    supply: supply_agent.SupplyResult
    cost: cost_agent.CostResult
    product_master: pd.DataFrame
    narrative: narrative_agent.NarrativeResult = field(
        default_factory=narrative_agent.NarrativeResult
    )
    log: list[str] = field(default_factory=list)


def _load_product_master(path: Path | None = None) -> pd.DataFrame:
    path = path or C.PRODUCT_MASTER_FILE
    if not Path(path).exists():
        return pd.DataFrame(columns=C.PRODUCT_MASTER_COLUMNS)
    pm = pd.read_excel(path)
    pm.columns = [str(c).strip() for c in pm.columns]
    return pm


def merge_cost_reference(master: pd.DataFrame,
                         cost_reference: pd.DataFrame) -> pd.DataFrame:
    """Overlay the per-SKU cost/price the forecast SHEETS carry onto the product
    master (sheet values win, per the standard-template convention). When no
    master was uploaded, the sheet-derived cost reference becomes the master so
    costing still runs. Supply-only columns (stock/capacity) are left untouched.
    """
    if cost_reference is None or cost_reference.empty:
        return master
    if master is None or master.empty:
        return cost_reference.copy()

    out = master.copy()
    out = out.merge(cost_reference, on="SKU", how="outer", suffixes=("", "_sheet"))
    for col in C.FORECAST_COST_COLUMNS:
        sheet_col = f"{col}_sheet"
        if sheet_col in out.columns:
            # sheet value takes precedence; fall back to master where sheet is NaN
            if col in out.columns:
                out[col] = out[sheet_col].where(out[sheet_col].notna(), out[col])
            else:
                out[col] = out[sheet_col]
            out = out.drop(columns=[sheet_col])
    if "Product_sheet" in out.columns:
        out["Product"] = out.get("Product", out["Product_sheet"]).where(
            out.get("Product", out["Product_sheet"]).notna(), out["Product_sheet"])
        out = out.drop(columns=["Product_sheet"])
    return out


def run_pipeline(
    input_dir: Path | None = None,
    product_master_path: Path | None = None,
    enable_gemini: bool = False,
    gemini_project: str | None = None,
    gemini_location: str | None = None,
) -> PipelineResult:
    """Local (pandas) backend: validate the sheets and assemble the pack."""
    product_master = _load_product_master(product_master_path)
    pre_log: list[str] = []
    if product_master.empty:
        pre_log.append("[Orchestrator] WARNING: product master not found — "
                       "supply and cost views will be limited.")

    intake = intake_agent.run(input_dir)
    return run_from_intake(
        intake, product_master,
        enable_gemini=enable_gemini,
        gemini_project=gemini_project,
        gemini_location=gemini_location,
        pre_log=pre_log,
    )


def run_from_intake(
    intake: intake_agent.IntakeResult,
    product_master: pd.DataFrame,
    enable_gemini: bool = False,
    gemini_project: str | None = None,
    gemini_location: str | None = None,
    pre_log: list[str] | None = None,
) -> PipelineResult:
    """Assemble the review pack from an already-validated intake result.

    Shared by the local backend and the BigQuery backend (which loads the data
    to BigQuery, refreshes the TimesFM baseline, materialises the raw/staging/
    consensus datasets, then hands the staging frame back here). Keeping the
    forecast/supply/cost/narrative agents in one place means both backends
    produce an identical workbook.
    """
    log: list[str] = list(pre_log or [])

    def say(agent: str, lines: list[str]) -> None:
        for ln in lines:
            log.append(f"[{agent}] {ln}")

    say("Intake", intake.notes)

    forecast = forecast_agent.run(intake.data)
    say("Forecast", forecast.notes)

    supply = supply_agent.run(forecast.consensus, product_master)
    say("Supply", supply.notes)

    # Cost runs off the cost/price the forecast sheets carry (sheet values win),
    # overlaid on the master; supply keeps using the uploaded master as-is.
    pm_for_cost = merge_cost_reference(product_master, intake.cost_reference)
    cost = cost_agent.run(forecast.consensus, pm_for_cost, supply.risk)
    say("Cost", cost.notes)

    result = PipelineResult(
        intake=intake,
        forecast=forecast,
        supply=supply,
        cost=cost,
        product_master=product_master,
        log=log,
    )

    narrative = narrative_agent.run(
        result,
        enable_gemini=enable_gemini,
        project=gemini_project,
        location=gemini_location,
    )
    result.narrative = narrative
    say("Narrative", narrative.notes)

    log.append("[Orchestrator] All sub-agents complete — assembling review pack.")
    return result


# --------------------------------------------------------------------------- #
# Executive summary assembly
# --------------------------------------------------------------------------- #
def _executive_blocks(res: PipelineResult) -> list[tuple[str, pd.DataFrame]]:
    cons = res.forecast.consensus
    cost = res.cost
    supply = res.supply

    # KPI block
    total_units = int(cons["Consensus_Units"].sum()) if not cons.empty else 0
    total_baseline = int(cons["Baseline_Units"].sum()) if not cons.empty else 0
    total_adj = total_units - total_baseline
    n_regions = res.intake.data["Region"].nunique() if not res.intake.data.empty else 0
    n_skus = cons["SKU"].nunique() if not cons.empty else 0
    n_months = cons["Month"].nunique() if not cons.empty else 0
    kpis = [
        ("Regions consolidated", f"{int(n_regions):,}"),
        ("SKUs planned", f"{int(n_skus):,}"),
        ("Planning months", f"{int(n_months):,}"),
        ("Consensus demand (units)", f"{total_units:,}"),
        ("Statistical baseline (units)", f"{total_baseline:,}"),
        ("Net manual adjustment", f"{total_adj:+,} ({safe_div(total_adj, total_baseline):+.1%})"),
    ]
    if not cost.totals.empty:
        tmap = dict(zip(cost.totals["Metric"], cost.totals["Value"]))
        kpis += [
            (f"Projected revenue ({C.CURRENCY})", f"${tmap.get(f'Total Revenue ({C.CURRENCY})', 0):,.0f}"),
            (f"Goods cost — COGS ({C.CURRENCY})", f"${tmap.get(f'Total COGS — goods ({C.CURRENCY})', 0):,.0f}"),
            (f"Commute cost — freight ({C.CURRENCY})", f"${tmap.get(f'Total Commute Cost — freight ({C.CURRENCY})', 0):,.0f}"),
            (f"Landed cost ({C.CURRENCY})", f"${tmap.get(f'Total Landed Cost ({C.CURRENCY})', 0):,.0f}"),
            (f"Gross margin ({C.CURRENCY})", f"${tmap.get(f'Gross Margin ({C.CURRENCY})', 0):,.0f}"),
            ("Gross margin %", f"{tmap.get('Gross Margin %', 0):.1%}"),
            (f"Net margin after commute ({C.CURRENCY})", f"${tmap.get(f'Net Margin after commute ({C.CURRENCY})', 0):,.0f}"),
            ("Net margin % after commute", f"{tmap.get('Net Margin % after commute', 0):.1%}"),
        ]
    if not supply.risk.empty:
        kpis.append(("High supply risk SKUs",
                     f"{int((supply.risk['Risk_Level'] == 'High').sum()):,}"))
    errors = sum(1 for i in res.intake.issues if i["Severity"] == "ERROR")
    warns = sum(1 for i in res.intake.issues if i["Severity"] == "WARNING")
    kpis.append(("Data-quality issues", f"{errors} error(s), {warns} warning(s)"))

    kpi_df = pd.DataFrame(kpis, columns=["Metric", "Value"])

    # Top supply risks
    top_risk = pd.DataFrame()
    if not supply.risk.empty:
        top_risk = supply.risk[supply.risk["Risk_Level"] != "Low"][
            ["SKU", "Product", "Risk_Level", "Issues"]
        ].head(10)
        if top_risk.empty:
            top_risk = pd.DataFrame([{"SKU": "-", "Product": "No material supply risks", "Risk_Level": "Low", "Issues": "None"}])

    # Biggest adjustments to review
    big = res.forecast.explanations
    review = big[["Scope", "SKU", "Product", "Month", "Forecast_Units",
                  "Adjustment_Pct", "Explanation"]].head(8) if not big.empty else pd.DataFrame()

    blocks = [("Key metrics", kpi_df)]
    blocks.append(("Supply risks to action", top_risk))
    if not review.empty:
        blocks.append(("Forecast adjustments to review before approval", review))
    return blocks


# --------------------------------------------------------------------------- #
# Workbook rendering
# --------------------------------------------------------------------------- #
def _format_totals_for_display(totals: pd.DataFrame) -> pd.DataFrame:
    """Render the Metric/Value financial-summary table as display strings so a
    single column can mix unit counts, money and percentages cleanly (units as
    whole numbers, money with 2 decimals, percentages as x.x%). The numeric
    `cost.totals` stays untouched for the KPI/narrative lookups."""
    if totals.empty:
        return totals

    def fmt(metric: str, value) -> str:
        try:
            v = float(value)
        except (TypeError, ValueError):
            return str(value)
        if "%" in metric:
            return f"{v:.1%}"
        if "Units" in metric:
            return f"{v:,.0f}"
        return f"${v:,.2f}"

    out = totals.copy()
    out["Value"] = [fmt(m, v) for m, v in zip(out["Metric"], out["Value"])]
    return out


def build_workbook(res: PipelineResult, output_file: Path | None = None) -> Path:
    output_file = output_file or C.CONSOLIDATED_OUTPUT_FILE
    output_file.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()

    # 1) Executive Summary
    ws = wb.active
    ws.title = "Executive Summary"
    cons = res.forecast.consensus
    months = int(cons["Month"].nunique()) if not cons.empty else 0
    as_of = str(cons["Month"].min()) if not cons.empty else C.planning_month()
    subtitle = (
        f"S&OP consolidated forecast  ·  as of {as_of}  ·  "
        f"horizon {months} months  ·  currency {C.CURRENCY}"
    )
    X.write_summary_sheet(ws, "Consolidated Demand & Cost Review", subtitle,
                          _executive_blocks(res))

    # 1b) Executive Narrative (Gemini)
    ws = wb.create_sheet("Executive Narrative")
    engine = ("Gemini — " + res.narrative.model) if res.narrative.used_gemini else "deterministic summary"
    X.write_narrative_sheet(ws, "Executive Narrative", f"Generated by {engine}",
                            res.narrative.lines)

    # 2) Consolidated Forecast
    ws = wb.create_sheet("Consolidated Forecast")
    X.write_table(ws, res.forecast.consensus, title="Consensus demand plan (all regions)")
    ws.freeze_panes = "A2"

    # 3) Regional Detail
    ws = wb.create_sheet("Regional Detail")
    X.write_table(ws, res.forecast.regional_detail, title="Team forecasts by region")
    ws.freeze_panes = "A2"

    # 4) FVA Analysis
    ws = wb.create_sheet("FVA Analysis")
    X.write_table(ws, res.forecast.fva,
                  title="Forecast Value Added — did manual overrides beat the baseline?")

    # 5) Supply Risk
    ws = wb.create_sheet("Supply Risk")
    nxt = X.write_table(ws, res.supply.risk, title="Supply risk by SKU")
    X.write_table(ws, res.supply.projection, start_row=nxt + 1,
                  title="Monthly stock & capacity projection")

    # 6) Cost Estimate
    ws = wb.create_sheet("Cost Estimate")
    nxt = X.write_table(ws, _format_totals_for_display(res.cost.totals),
                        title="Financial summary (plan total)")
    nxt = X.write_table(ws, res.cost.by_sku, start_row=nxt + 1,
                        title="Cost / revenue / margin by SKU")
    nxt = X.write_table(ws, res.cost.line_items, start_row=nxt + 1,
                        title="Cost detail by SKU x month")
    if not res.cost.waste.empty:
        X.write_table(ws, res.cost.waste, start_row=nxt + 1,
                      title="Cost of expiry write-off risk")

    # 7) Data Quality
    ws = wb.create_sheet("Data Quality")
    issues_df = pd.DataFrame(res.intake.issues) if res.intake.issues else pd.DataFrame(
        [{"Source": "-", "Severity": "OK", "Message": "No issues detected."}]
    )
    nxt = X.write_table(ws, issues_df, title="Validation issues")
    log_df = pd.DataFrame({"Pipeline log": res.log})
    X.write_table(ws, log_df, start_row=nxt + 1, title="Agent run log")

    wb.save(output_file)
    return output_file
