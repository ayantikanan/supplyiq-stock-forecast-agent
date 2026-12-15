"""
Central configuration for the S&OP consolidated-forecast system.

Everything that the agents need to agree on — column names, the planning
horizon, business thresholds and file locations — lives here so the pipeline
has a single source of truth.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------- #
# Folder layout
# --------------------------------------------------------------------------- #
ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
INPUT_DIR = DATA_DIR / "input"            # the 5-6 regional Excel sheets land here
REFERENCE_DIR = DATA_DIR / "reference"    # product master (cost, price, stock)
OUTPUT_DIR = ROOT / "output"              # the single consolidated workbook

PRODUCT_MASTER_FILE = REFERENCE_DIR / "product_master.xlsx"
CONSOLIDATED_OUTPUT_FILE = OUTPUT_DIR / "consolidated_forecast.xlsx"

# --------------------------------------------------------------------------- #
# Planning horizon
# --------------------------------------------------------------------------- #
def planning_month() -> str:
    """The first month a new plan covers, 'YYYY-MM': the current calendar month (UTC), or
    PLANNING_MONTH when it is set (demos and tests, so their figures stay the same). Earlier months
    are history. Only the intake step and the upload checks ask for it: a finished plan keeps its own months."""
    fixed = os.environ.get("PLANNING_MONTH", "").strip()
    if not fixed:
        return f"{datetime.now(timezone.utc):%Y-%m}"
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", fixed):
        raise ValueError(f"PLANNING_MONTH must look like 2026-11, not '{fixed}'. Leave it empty to follow the calendar.")
    return fixed


planning_month()       # a wrong setting stops the service at start, not in the middle of a plan

CURRENCY = "USD"

# --------------------------------------------------------------------------- #
# Expected columns in each regional forecast sheet
# --------------------------------------------------------------------------- #
# The intake agent accepts common header variants (case / spacing / aliases)
# and maps them onto these canonical names.
REQUIRED_FORECAST_COLUMNS = [
    "Region",
    "SKU",
    "Product",
    "Month",                # YYYY-MM
    "Statistical_Baseline",  # system-generated statistical forecast (units)
    "Team_Forecast",         # the regional team's final number (units)
    # "Actual" is optional: present for history, blank for future months
]

# Standard forecast sheets also carry the per-unit cost/price fields on each row
# (COGS, freight/commute, selling price). These are OPTIONAL in an uploaded
# sheet; when present the intake agent derives the SKU cost reference from them
# so costing works even without a separate product master.
FORECAST_COST_COLUMNS = [
    "Unit_COGS",             # cost of goods per unit
    "Unit_Commute_Cost",     # freight / transport ("commute") cost per unit
    "Unit_Price",            # net selling price per unit
]

# 5-year usage summary carried on each row: monthly consumption stats over the
# last 5 years for that region/SKU. Optional in an uploaded sheet.
USAGE_COLUMNS = [
    "Max_Usage_5Y",          # highest monthly usage in the last 5 years
    "Min_Usage_5Y",          # lowest monthly usage in the last 5 years
    "Avg_Usage_5Y",          # average monthly usage over the last 5 years
]
USAGE_YEARS = 5

# Demand vs supply per row: what the market needs that month, what is supplied,
# from which plant (source) and on which lane (origin -> destination region).
DEMAND_SUPPLY_NUMERIC = ["Demand_Units", "Supply_Units"]
DEMAND_SUPPLY_TEXT = ["Supply_Source", "Supply_Lane"]

COLUMN_ALIASES = {
    # --- extra variants seen in real regional sheets
    "team_fcst": "Team_Forecast", "fcst": "Team_Forecast", "final_fcst": "Team_Forecast",
    "sales_forecast": "Team_Forecast", "regional_forecast": "Team_Forecast", "demand_plan": "Team_Forecast",
    "stat_fcst": "Statistical_Baseline", "baseline_forecast": "Statistical_Baseline",
    "statistical_forecast": "Statistical_Baseline", "system_fcst": "Statistical_Baseline",
    "actual_usage": "Actual", "usage": "Actual", "consumption": "Actual", "actual_qty": "Actual", "sales": "Actual",
    "demand_qty": "Demand_Units", "required_units": "Demand_Units",
    "shipped": "Supply_Units", "supplied": "Supply_Units", "supply_qty": "Supply_Units", "allocated_units": "Supply_Units",
    "source_site": "Supply_Source", "ship_from": "Supply_Source", "manufacturing_site": "Supply_Source",
    "ship_route": "Supply_Lane", "trade_lane": "Supply_Lane",
    "freight_per_unit": "Unit_Commute_Cost", "freight_unit": "Unit_Commute_Cost", "unit_freight": "Unit_Commute_Cost",
    "price_per_unit": "Unit_Price", "list_price": "Unit_Price", "asp": "Unit_Price",
    "sku_code": "SKU", "item_code": "SKU", "item": "SKU", "product_id": "SKU",
    "product_description": "Product", "description": "Product", "item_name": "Product", "product_name_": "Product",
    "country": "Region", "geo": "Region", "region_name": "Region",
    "month_year": "Month", "fiscal_month": "Month", "forecast_month": "Month", "yyyymm": "Month", "year_month": "Month",
    "max_monthly_usage": "Max_Usage_5Y", "min_monthly_usage": "Min_Usage_5Y", "avg_monthly_usage": "Avg_Usage_5Y",

    "demand": "Demand_Units",
    "demand_units": "Demand_Units",
    "market_demand": "Demand_Units",
    "supply": "Supply_Units",
    "supply_units": "Supply_Units",
    "supplied_units": "Supply_Units",
    "shipped_units": "Supply_Units",
    "supply_source": "Supply_Source",
    "source": "Supply_Source",
    "source_plant": "Supply_Source",
    "plant": "Supply_Source",
    "origin": "Supply_Source",
    "supplied_from": "Supply_Source",
    "supply_lane": "Supply_Lane",
    "lane": "Supply_Lane",
    "route": "Supply_Lane",
    "shipping_lane": "Supply_Lane",
    "unit_drug_cost": "Unit_COGS",
    "drug_cost": "Unit_COGS",
    "drug_cost_per_unit": "Unit_COGS",
    "cost_per_unit": "Unit_COGS",
    "max_usage": "Max_Usage_5Y",
    "maximum_usage": "Max_Usage_5Y",
    "max_usage_5y": "Max_Usage_5Y",
    "peak_usage": "Max_Usage_5Y",
    "min_usage": "Min_Usage_5Y",
    "minimum_usage": "Min_Usage_5Y",
    "min_usage_5y": "Min_Usage_5Y",
    "avg_usage": "Avg_Usage_5Y",
    "average_usage": "Avg_Usage_5Y",
    "avg_usage_5y": "Avg_Usage_5Y",
    "region": "Region",
    "market": "Region",
    "territory": "Region",
    "sku": "SKU",
    "product_code": "SKU",
    "material": "SKU",
    "product": "Product",
    "product_name": "Product",
    "brand": "Product",
    "month": "Month",
    "period": "Month",
    "date": "Month",
    "statistical_baseline": "Statistical_Baseline",
    "baseline": "Statistical_Baseline",
    "stat_forecast": "Statistical_Baseline",
    "system_forecast": "Statistical_Baseline",
    "team_forecast": "Team_Forecast",
    "final_forecast": "Team_Forecast",
    "consensus": "Team_Forecast",
    "forecast": "Team_Forecast",
    "actual": "Actual",
    "actuals": "Actual",
    "actual_units": "Actual",
    # per-unit cost / price fields carried on standard forecast sheet rows
    "unit_cogs": "Unit_COGS",
    "cogs": "Unit_COGS",
    "unit_cost": "Unit_COGS",
    "cost": "Unit_COGS",
    "cost_of_goods": "Unit_COGS",
    "unit_commute_cost": "Unit_Commute_Cost",
    "commute_cost": "Unit_Commute_Cost",
    "commute": "Unit_Commute_Cost",
    "freight": "Unit_Commute_Cost",
    "freight_cost": "Unit_Commute_Cost",
    "unit_freight_cost": "Unit_Commute_Cost",
    "transport_cost": "Unit_Commute_Cost",
    "logistics_cost": "Unit_Commute_Cost",
    "unit_price": "Unit_Price",
    "price": "Unit_Price",
    "selling_price": "Unit_Price",
    "net_price": "Unit_Price",
}

# --------------------------------------------------------------------------- #
# Product-master columns (cost / price / supply reference data)
# --------------------------------------------------------------------------- #
PRODUCT_MASTER_COLUMNS = [
    "SKU",
    "Product",
    "Unit_COGS",             # cost of goods per unit
    "Unit_Commute_Cost",     # per-unit freight / transport ("commute") cost
    "Unit_Price",            # net selling price per unit
    "On_Hand_Units",         # current inventory
    "Monthly_Capacity_Units",  # max we can produce/supply per month
    "Safety_Stock_Units",    # target buffer
    "Lead_Time_Months",
    "Batch_Expiry_Month",    # YYYY-MM when a batch expires
    "Expiring_Units",        # units in that expiring batch
]

# --------------------------------------------------------------------------- #
# Business thresholds used by the agents when raising flags
# --------------------------------------------------------------------------- #
# Forecast agent: a manual override larger than this (vs baseline) gets explained
LARGE_ADJUSTMENT_PCT = 0.15          # 15%

# Supply agent
CAPACITY_WARN_UTILISATION = 0.90     # >90% capacity -> watch
CAPACITY_BREACH_UTILISATION = 1.00   # >100% capacity -> shortage
LOW_COVERAGE_MONTHS = 1.0            # projected stock cover below this = risk

# Cost agent
LOW_MARGIN_PCT = 0.30                # gross margin below 30% gets flagged

# --------------------------------------------------------------------------- #
# GCP / cloud settings (all overridable by environment variables)
# --------------------------------------------------------------------------- #
# Which engine the Cloud Run app uses: "local" (pandas) or "bigquery".
PROCESSING_BACKEND = os.environ.get("PROCESSING_BACKEND", "local").lower()

GCP_PROJECT = os.environ.get("GEMINI_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT")
GCP_REGION = os.environ.get("GCP_REGION", "us-central1")

# Cloud Storage: a single bucket with raw/ and output/ prefixes.
GCS_BUCKET = os.environ.get("GCS_BUCKET")            # e.g. qi-ai-sbx-sop-forecast
GCS_RAW_PREFIX = os.environ.get("GCS_RAW_PREFIX", "raw")
GCS_OUTPUT_PREFIX = os.environ.get("GCS_OUTPUT_PREFIX", "output")

# BigQuery datasets (the diagram's raw -> staging -> consensus flow).
BQ_DATASET_RAW = os.environ.get("BQ_DATASET_RAW", "sop_raw")
BQ_DATASET_STAGING = os.environ.get("BQ_DATASET_STAGING", "sop_staging")
BQ_DATASET_CONSENSUS = os.environ.get("BQ_DATASET_CONSENSUS", "sop_consensus")
BQ_LOCATION = os.environ.get("BQ_LOCATION", "US")

# Reorder policy (engine/policy.py): service level (z) and review period for safety stock,
# reorder point and order quantity. The What-if panel can change both per scenario.
SERVICE_LEVEL = float(os.environ.get("SERVICE_LEVEL", "0.95"))
REVIEW_DAYS = float(os.environ.get("REVIEW_DAYS", "30"))

# Learned layouts: Gemini proposes a column mapping for headers the aliases don't know,
# code checks it, and it is remembered (engine/layouts.py). LEARN_LAYOUTS=false turns it off.
LEARN_LAYOUTS = os.environ.get("LEARN_LAYOUTS", "true").lower() in {"1", "true", "yes", "on"}

# TimesFM forecasting via BigQuery AI.FORECAST (built-in model).
USE_TIMESFM = os.environ.get("USE_TIMESFM", "true").lower() in {"1", "true", "yes", "on"}
TIMESFM_MODEL = os.environ.get("TIMESFM_MODEL", "TimesFM 3.0")      # 2.0, 2.5 and 3.0 all run in qi-ai-sbx
BQ_LOCATION_FORECAST = os.environ.get("BQ_LOCATION", "us-central1")    # where the AI.FORECAST job runs

# openFDA drug-shortage feed (public, no key required).
OPENFDA_SHORTAGE_URL = os.environ.get(
    "OPENFDA_SHORTAGE_URL", "https://api.fda.gov/drug/shortages.json"
)
