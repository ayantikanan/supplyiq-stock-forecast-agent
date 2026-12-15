"""BigQuery copy of every run — the queryable history of SupplyIQ.

Turned on by the BQ_DATASET setting, e.g. BQ_DATASET=qi-ai-sbx.supplyiq
(off when it is empty, e.g. on a laptop).

The Cloud Storage run-store (shared/run_store.py) stays the working copy that
the agents read and write during a run. Every time a result file is written,
its tables are copied here too, so all runs can be queried with SQL:

    table               one row per                         filled by
    ------------------  ----------------------------------  ---------------------
    runs                run (uploaded files, time)          UI, on upload
    run_events          agent step (running / done / error) UI, during a run
    product_master      product in the uploaded master      UI, on upload
    demand              region x product x month input row  Data Steward  (intake.json)
    forecast            product x month consensus           Forecaster    (forecast.json)
    forecast_regional   region x product x month forecast   Forecaster
    forecast_fva        region x product accuracy check     Forecaster
    supply_projection   product x month stock projection    Stock Planner (supply.json)
    supply_risk         product risk level and issues       Stock Planner
    cost_lines          product x month cost and margin     Cost          (cost.json)
    cost_by_sku         product cost and margin roll-up     Cost
    cost_totals         plan-level money totals             Cost
    workbooks           consolidated workbook produced      UI, end of a run
    chat_messages       planning-assistant question/answer  UI, on each answer

Every row carries run_id and loaded_at. Re-running an agent replaces that
run's rows in its tables (no duplicates). Writing to BigQuery never stops a
run: any error is logged and skipped.
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from shared.cloud_log import get_logger

log = get_logger("supplyiq.bq")

DATASET = os.environ.get("BQ_DATASET", "").strip()          # "project.dataset"
LOCATION = os.environ.get("BQ_LOCATION", "us-central1")

# result file -> {BigQuery table: key of the table inside that JSON file}
FROM_FILE = {
    "intake.json": {"demand": "data"},
    "forecast.json": {"forecast": "consensus", "forecast_regional": "regional_detail",
                      "forecast_fva": "fva"},
    "supply.json": {"supply_projection": "projection", "supply_risk": "risk"},
    "cost.json": {"cost_lines": "line_items", "cost_by_sku": "by_sku", "cost_totals": "totals"},
}

# Record tables have a fixed schema (name, type, mode, description), like the
# chat_messages example: run_id + time are REQUIRED on every row.
FIXED = {
    "runs": [("run_id", "STRING", "REQUIRED", "Run identifier (one folder in the run-store)"),
             ("created_at", "TIMESTAMP", "REQUIRED", "When the files were uploaded"),
             ("region_files", "STRING", "NULLABLE", "Regional sheet file names, comma separated"),
             ("region_file_count", "INTEGER", "REQUIRED", "Number of regional sheets"),
             ("has_product_master", "BOOL", "REQUIRED", "Whether a product master was attached")],
    "run_events": [("run_id", "STRING", "REQUIRED", "Run identifier"),
                   ("ts", "TIMESTAMP", "REQUIRED", "When the event happened"),
                   ("event", "STRING", "REQUIRED", "step, done or error"),
                   ("agent", "STRING", "NULLABLE", "data_steward, forecaster, stock_planner, cost or workbook"),
                   ("state", "STRING", "NULLABLE", "running, done or error"),
                   ("message", "STRING", "NULLABLE", "The agent's one-line report")],
    "chat_messages": [("run_id", "STRING", "REQUIRED", "Run the question was about"),
                      ("conversation_id", "STRING", "NULLABLE", "Chat thread the message belongs to"),
                      ("ts", "TIMESTAMP", "REQUIRED", "When the message was sent"),
                      ("role", "STRING", "REQUIRED", "user or assistant"),
                      ("content", "STRING", "REQUIRED", "The message text"),
                      ("tools", "STRING", "NULLABLE", "Data tools the assistant used (assistant rows)")],
    "workbooks": [("run_id", "STRING", "REQUIRED", "Run identifier"),
                  ("created_at", "TIMESTAMP", "REQUIRED", "When the workbook was built"),
                  ("file", "STRING", "REQUIRED", "Workbook file name in the run-store"),
                  ("size_bytes", "INTEGER", "NULLABLE", "Workbook size"),
                  ("note", "STRING", "NULLABLE", "What triggered it (full run or which agents)")],
}

_client = None
_lock = threading.Lock()
_dataset_ready = False
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bq")


def enabled() -> bool:
    return bool(DATASET)


def _bq():
    global _client, _dataset_ready
    with _lock:
        if _client is None:
            from google.cloud import bigquery
            project = DATASET.split(".")[0] if "." in DATASET else None
            _client = bigquery.Client(project=project, location=LOCATION)
        if not _dataset_ready:
            from google.cloud import bigquery
            ds = bigquery.Dataset(DATASET if "." in DATASET else f"{_client.project}.{DATASET}")
            ds.location = LOCATION
            _client.create_dataset(ds, exists_ok=True)
            _dataset_ready = True
    return _client


def _table(name: str) -> str:
    return f"{DATASET}.{name}" if "." in DATASET else f"{_bq().project}.{DATASET}.{name}"


# --------------------------------------------------------------------------- #
# rows and schema
# --------------------------------------------------------------------------- #
def _col(name) -> str:
    c = re.sub(r"[^0-9A-Za-z_]", "_", str(name)).strip("_") or "col"
    return f"c_{c}" if c[0].isdigit() else c


def _value(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return None if isinstance(v, float) and (math.isnan(v) or math.isinf(v)) else v
    if hasattr(v, "item"):                       # numpy scalars
        return _value(v.item())
    return str(v)


def _kind(values) -> str:
    seen = [v for v in values if v is not None]
    if seen and all(isinstance(v, bool) for v in seen):
        return "BOOL"
    if seen and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in seen):
        return "FLOAT64"                         # one numeric type: no clashes between runs
    return "STRING"


def _existing_types(table: str | None) -> dict:
    """Column types the table already has (so every run stays compatible)."""
    if not table:
        return {}
    from google.api_core.exceptions import NotFound
    try:
        return {f.name: f.field_type for f in _bq().get_table(_table(table)).schema}
    except NotFound:
        return {}


def _prepare(run_id: str, columns: list, data: list, table: str | None = None) -> tuple[list, list[dict]]:
    from google.cloud import bigquery
    cols = []
    for c in columns:                            # unique, BigQuery-safe column names
        n, k = _col(c), 2
        while n in cols or n in ("run_id", "loaded_at"):
            n, k = f"{_col(c)}_{k}", k + 1
        cols.append(n)
    rows_v = [[_value(v) for v in r] for r in data]
    # leave out columns that are empty in this run, so they can't fix a wrong type
    keep = [i for i in range(len(cols)) if any(r[i] is not None for r in rows_v)]
    cols = [cols[i] for i in keep]
    rows_v = [[r[i] for i in keep] for r in rows_v]
    have = _existing_types(table)
    kinds = [{"FLOAT": "FLOAT64", "BOOLEAN": "BOOL"}.get(have.get(c, ""), have.get(c)) or _kind([r[i] for r in rows_v])
             for i, c in enumerate(cols)]
    for r in rows_v:                             # each column keeps one type
        for i, k in enumerate(kinds):
            v = r[i]
            if v is None:
                continue
            if k == "STRING":
                r[i] = str(v)
            elif k in ("FLOAT64", "INTEGER", "INT64", "NUMERIC"):
                try:
                    r[i] = float(v) if k == "FLOAT64" else int(float(v))
                except (TypeError, ValueError):
                    r[i] = None
            elif k == "BOOL":
                r[i] = v if isinstance(v, bool) else None
    schema = ([bigquery.SchemaField("run_id", "STRING", mode="REQUIRED", description="Run identifier"),
               bigquery.SchemaField("loaded_at", "TIMESTAMP", mode="REQUIRED", description="When this row was written")]
              + [bigquery.SchemaField(n, k) for n, k in zip(cols, kinds)])
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    rows = [{"run_id": run_id, "loaded_at": now, **dict(zip(cols, r))} for r in rows_v]
    return schema, rows


def _load(table: str, schema: list, rows: list[dict]) -> None:
    from google.cloud import bigquery
    cfg = bigquery.LoadJobConfig(
        schema=schema,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        create_disposition=bigquery.CreateDisposition.CREATE_IF_NEEDED,
        schema_update_options=[bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION,
                               bigquery.SchemaUpdateOption.ALLOW_FIELD_RELAXATION],
        ignore_unknown_values=False,
    )
    _bq().load_table_from_json(rows, _table(table), job_config=cfg).result()


def _delete_run(table: str, run_id: str) -> None:
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery
    try:
        cfg = bigquery.QueryJobConfig(query_parameters=[bigquery.ScalarQueryParameter("r", "STRING", run_id)])
        _bq().query(f"DELETE FROM `{_table(table)}` WHERE run_id = @r", job_config=cfg).result()
    except NotFound:
        pass                                     # first time: the table does not exist yet


# --------------------------------------------------------------------------- #
# public API (all safe: errors are logged, never raised)
# --------------------------------------------------------------------------- #
def replace_table(table: str, run_id: str, columns: list, data: list) -> None:
    """This run's rows in `table` become exactly `data` (re-runs don't duplicate)."""
    if not enabled():
        return
    try:
        _delete_run(table, run_id)
        if data:
            schema, rows = _prepare(run_id, columns, data, table)
            _load(table, schema, rows)
    except Exception as exc:  # noqa: BLE001
        log.warning("BigQuery: could not write %s for run %s: %s", table, run_id, exc,
                    extra={"run_id": run_id, "table": table})


def append(table: str, run_id: str, record: dict) -> None:
    """Add one row to a record table (runs, run_events, chat_messages, workbooks)."""
    if not enabled():
        return
    try:
        if table in FIXED:
            from google.cloud import bigquery
            schema = [bigquery.SchemaField(n, t, mode=m, description=d) for n, t, m, d in FIXED[table]]
            row = {"run_id": run_id, **{k: _value(v) for k, v in record.items()}}
            _load(table, schema, [{n: row.get(n) for n, *_ in FIXED[table]}])
            return
        schema, rows = _prepare(run_id, list(record), [list(record.values())], table)
        _load(table, schema, rows)
    except Exception as exc:  # noqa: BLE001
        log.warning("BigQuery: could not add a row to %s for run %s: %s", table, run_id, exc,
                    extra={"run_id": run_id, "table": table})


def append_later(table: str, run_id: str, record: dict) -> None:
    """Same as append(), in the background, so the UI is never slowed down."""
    if enabled():
        _pool.submit(append, table, run_id, record)


def latest_run() -> str | None:
    """The newest run that produced a workbook (any Cloud Run instance can answer)."""
    if not enabled():
        return None
    try:
        rows = list(_bq().query(f"SELECT run_id FROM `{_table('workbooks')}` "
                                "ORDER BY created_at DESC LIMIT 1").result())
        return rows[0]["run_id"] if rows else None
    except Exception as exc:  # noqa: BLE001
        log.warning("BigQuery: could not look up the latest run: %s", exc)
        return None


def replace_later(table: str, run_id: str, columns: list, data: list) -> None:
    """Same as replace_table(), in the background."""
    if enabled():
        _pool.submit(replace_table, table, run_id, columns, data)


def mirror_file(run_id: str, name: str, payload: dict) -> None:
    """Copy the tables inside a run result file (intake/forecast/supply/cost.json)."""
    targets = FROM_FILE.get(name)
    if not enabled() or not targets:
        return
    jobs = []
    for table, key in targets.items():
        part = payload.get(key) or {}
        jobs.append(_pool.submit(replace_table, table, run_id, part.get("columns", []), part.get("data", [])))
    for j in jobs:                               # finish before the agent replies
        j.result()


def query(sql: str) -> list[dict]:
    """Run a read query (tables written as {t}, e.g. {runs}); [] when off or on error."""
    if not enabled():
        return []
    try:
        names = {t: f"`{_table(t)}`" for t in list(FIXED) + [x for v in FROM_FILE.values() for x in v] + ["product_master"]}
        return [dict(r) for r in _bq().query(sql.format(**names)).result()]
    except Exception as exc:  # noqa: BLE001
        log.warning("BigQuery: query failed: %s", exc)
        return []
