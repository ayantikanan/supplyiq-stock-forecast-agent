"""BigQuery as the data store for the plan's inputs.

Every run's cleaned regional rows land in BigQuery (table `demand`, written by the
Data Steward) and its product master in `product_master`. The CURRENT data is,
for each region, the rows of its newest upload — so uploading one region's sheet
updates that region and the others keep their latest data. The product master is
the newest one uploaded.

    current_inputs()  -> the current data as regional sheets + product master (bytes),
                         ready for a full run ("Run analysis on BigQuery data")
    summary()         -> what is in BigQuery, per region, for the Data page
"""
from __future__ import annotations

import io
import os

import pandas as pd

from engine import config as C
from shared import bq_store

_LATEST = """
  WITH latest AS (
    SELECT Region, ARRAY_AGG(STRUCT(run_id, loaded_at) ORDER BY loaded_at DESC LIMIT 1)[OFFSET(0)] AS l
    FROM {demand} GROUP BY Region)"""

CURRENT_SQL = _LATEST + """
  SELECT d.* EXCEPT (loaded_at) FROM {demand} d JOIN latest ON d.Region = latest.Region AND d.run_id = latest.l.run_id"""

SUMMARY_SQL = _LATEST + """
  SELECT d.Region AS region, latest.l.run_id AS run_id, latest.l.loaded_at AS updated, COUNT(*) AS row_count,
         COUNT(DISTINCT d.SKU) AS products, MIN(d.Month) AS first_month, MAX(d.Month) AS last_month,
         COUNTIF(d.Actual IS NULL) AS forecast_rows, ANY_VALUE(d.source_file) AS source_file
  FROM {demand} d JOIN latest ON d.Region = latest.Region AND d.run_id = latest.l.run_id
  GROUP BY region, run_id, updated ORDER BY region"""

MASTER_SQL = """
  SELECT * EXCEPT (loaded_at) FROM {product_master}
  WHERE run_id = (SELECT run_id FROM {product_master} ORDER BY loaded_at DESC LIMIT 1)"""

MASTER_INFO_SQL = """
  SELECT run_id, MAX(loaded_at) AS updated, COUNT(*) AS products FROM {product_master}
  GROUP BY run_id ORDER BY updated DESC LIMIT 1"""

_DROP = {"run_id", "loaded_at", "Horizon", "source_file"}


def _xlsx(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.to_excel(buf, index=False, sheet_name="Forecast")
    return buf.getvalue()


def current_inputs() -> tuple[list[tuple[str, bytes]], bytes | None]:
    """The current data in BigQuery as regional .xlsx files and a product master .xlsx.
    ([], None) when BigQuery is off or empty."""
    rows = bq_store.query(CURRENT_SQL)
    if not rows:
        return [], None
    data = pd.DataFrame(rows)
    data = data[[c for c in data.columns if c not in _DROP]]
    files = []
    for region, part in data.groupby("Region"):
        part = part.sort_values(["SKU", "Month"])
        files.append((f"region_{region}.xlsx", _xlsx(part)))
    master = bq_store.query(MASTER_SQL)
    pm = None
    if master:
        m = pd.DataFrame(master)
        pm = _xlsx(m[[c for c in m.columns if c not in _DROP]])
    return files, pm


def summary() -> dict:
    regions = bq_store.query(SUMMARY_SQL)
    for r in regions:
        r["updated"] = r["updated"].isoformat() if r.get("updated") else None
    info = bq_store.query(MASTER_INFO_SQL)
    master = None
    if info:
        master = {"products": info[0]["products"], "run_id": info[0]["run_id"],
                  "updated": info[0]["updated"].isoformat() if info[0].get("updated") else None}
    return {"enabled": bq_store.enabled(), "dataset": bq_store.DATASET, "regions": regions, "product_master": master,
            "rows": sum(r["row_count"] for r in regions)}


def _usable(df: pd.DataFrame) -> bool:
    """The Data Steward's own rule: SKU, Product, Month and a forecast column are required
    (Region may come from the file name). A file failing it is skipped by the Data Steward."""
    return {"SKU", "Product", "Month"} <= set(df.columns) and bool({"Statistical_Baseline", "Team_Forecast"} & set(df.columns))


def regions_in(files: list[tuple[str, bytes]]) -> set[str]:
    """The regions that USABLE uploaded sheets provide (Region column, else the file name).
    A file the Data Steward would skip (unreadable, or missing a required column) provides
    no region, so that region still comes from BigQuery instead of dropping out of the plan."""
    import tempfile
    from pathlib import Path

    from engine import intake
    found: set[str] = set()
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in files:
            p = Path(tmp) / Path(name).name
            p.write_bytes(data)
            try:
                df, _ = intake._read_table(p)
                df = intake._normalise_columns(df)
            except Exception:  # noqa: BLE001 - unreadable: the Data Steward reports it; BigQuery covers the region
                continue
            if not _usable(df):
                continue
            if "Region" in df.columns:
                found |= {str(r).strip().replace(" ", "_") for r in df["Region"].dropna().unique()}
            else:
                found.add(intake._region_from_file(name))
    return found


def with_current_data(files: list[tuple[str, bytes]], pm_bytes: bytes | None):
    """Uploaded sheets + the current BigQuery data for every region NOT uploaded
    (and BigQuery's product master if none was uploaded). Returns
    (files, pm_bytes, regions_added_from_bigquery, master_from_bigquery)."""
    bq_files, bq_pm = current_inputs()
    if not bq_files:
        return files, pm_bytes, [], False
    have = regions_in(files)
    region_of = lambda n: n[len("region_"):-len(".xlsx")]
    missing = [(n, b) for n, b in bq_files if region_of(n) not in have]
    names = {n for n, _ in files}
    added = [("bq_" + n if n in names else n, b) for n, b in missing]   # never clash with an upload's name
    use_pm = pm_bytes is None and bq_pm is not None
    return files + added, (bq_pm if use_pm else pm_bytes), [region_of(n) for n, _ in missing], use_pm


# --------------------------------------------------------------------------- #
# The chat agent's inputs: the files of this message, then this chat's earlier plan, then the
# shared company data (only with SHARED_DATA=on)
# --------------------------------------------------------------------------- #
def sharing_on() -> bool:
    """SHARED_DATA=on lets a chat's plan use the newest data ANY user uploaded. Off by default: a plan
    then uses only the user's own files and the earlier plan in that chat."""
    return os.environ.get("SHARED_DATA", "off").lower() in ("on", "1", "true")


def plan_regions(run_id: str) -> dict[str, pd.DataFrame]:
    """A finished plan's cleaned rows, per region (what the Data Steward kept of its inputs)."""
    from shared import run_store as S
    data = S.obj_to_df(S.read_json(run_id, "intake.json").get("data"))
    if data.empty or "Region" not in data:
        return {}
    data = data[[c for c in data.columns if c not in _DROP and c != "__source_file"]]
    return {str(r): part for r, part in data.groupby("Region")}


def has_plan_months(part: pd.DataFrame) -> bool:
    return "Month" not in part or str(part["Month"].astype(str).str[:7].max()) >= C.planning_month()


def _sheet_has_plan_months(xlsx: bytes) -> bool:
    try:
        return has_plan_months(pd.read_excel(io.BytesIO(xlsx)))
    except Exception:  # noqa: BLE001 - unreadable here: the Data Steward reports it
        return True


def fill_gaps(files: list[tuple[str, bytes]], have: set[str], pm: bytes | None, prior_run: str | None = None):
    """Complete an upload. `have` = the regions `files` already cover. Returns (files, product
    master, sources) with sources = {"regions": {region: "upload" | "previous_plan" | "shared_data"},
    "master": the same or None, and, only when there are any,
    "outdated": [regions left out because all their months are past]}."""
    from shared import run_store as S
    files, regions = list(files), {r: "upload" for r in sorted(have)}
    pm_from, outdated = "upload" if pm else None, set()
    if prior_run:
        for region, part in plan_regions(prior_run).items():
            if region in regions:
                continue
            if not has_plan_months(part):
                outdated.add(region)                       # the shared company data may have newer months
                continue
            files.append((f"region_{region}.xlsx", _xlsx(part)))
            regions[region] = "previous_plan"
        path = None if pm else S.local_master_path(prior_run)
        if path is not None:
            pm, pm_from = path.read_bytes(), "previous_plan"
    shared, shared_pm = current_inputs() if sharing_on() else ([], None)
    for name, data in shared:
        region = name[len("region_"):-len(".xlsx")]
        if region in regions:
            continue
        if not _sheet_has_plan_months(data):
            outdated.add(region)
            continue
        files.append((name, data))
        regions[region] = "shared_data"
    if pm is None and shared_pm is not None:
        pm, pm_from = shared_pm, "shared_data"
    sources = {"regions": regions, "master": pm_from}
    if outdated - set(regions):
        sources["outdated"] = sorted(outdated - set(regions))
    return files, pm, sources
