"""Shared run-store. Works two ways by the RUN_STORE setting:

  * local path (default)  -> files on the container's disk (single-container run)
  * gs://bucket/prefix    -> Google Cloud Storage (separate-container run, so the
                             orchestrator and each agent service share the data)

Heavy data (uploaded sheets + agent JSON artifacts) lives in the store keyed by
run_id; the A2A messages only carry the small run_id + a summary.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pandas as pd

RUN_STORE = os.environ.get("RUN_STORE", str(Path(__file__).resolve().parent.parent / ".runs"))
_IS_GCS = RUN_STORE.startswith("gs://")


# --------------------------------------------------------------------------- #
# GCS helpers (lazy client)
# --------------------------------------------------------------------------- #
def _gcs_split() -> tuple[str, str]:
    rest = RUN_STORE[len("gs://"):]
    bucket, _, prefix = rest.partition("/")
    return bucket, prefix.strip("/")


_client = None


def _bucket():
    global _client
    from google.cloud import storage
    if _client is None:
        _client = storage.Client()
    name, _ = _gcs_split()
    return _client.bucket(name)


def _blob(run_id: str, *parts: str):
    _, prefix = _gcs_split()
    key = "/".join([p for p in [prefix, run_id, *parts] if p])
    return _bucket().blob(key)


# --------------------------------------------------------------------------- #
# Local dir (single-container) helpers
# --------------------------------------------------------------------------- #
def _local_run_dir(run_id: str) -> Path:
    d = Path(RUN_STORE) / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# Inputs (uploaded sheets + product master)
# --------------------------------------------------------------------------- #
def save_input(run_id: str, filename: str, data: bytes) -> None:
    if _IS_GCS:
        _blob(run_id, "input", filename).upload_from_string(data)
    else:
        d = _local_run_dir(run_id) / "input"
        d.mkdir(parents=True, exist_ok=True)
        (d / filename).write_bytes(data)


def save_master(run_id: str, data: bytes) -> None:
    if _IS_GCS:
        _blob(run_id, "product_master.xlsx").upload_from_string(data)
    else:
        (_local_run_dir(run_id) / "product_master.xlsx").write_bytes(data)


def local_input_dir(run_id: str) -> Path:
    """A local directory holding this run's input sheets (downloaded if on GCS)."""
    if not _IS_GCS:
        d = _local_run_dir(run_id) / "input"
        d.mkdir(parents=True, exist_ok=True)
        return d
    tmp = Path(tempfile.mkdtemp(prefix=f"in_{run_id}_"))
    _, prefix = _gcs_split()
    base = "/".join([p for p in [prefix, run_id, "input"] if p])
    for b in _bucket().list_blobs(prefix=base + "/"):
        name = b.name.rsplit("/", 1)[-1]
        if name:
            b.download_to_filename(str(tmp / name))
    return tmp


def local_master_path(run_id: str) -> Path | None:
    if not _IS_GCS:
        p = _local_run_dir(run_id) / "product_master.xlsx"
        return p if p.exists() else None
    blob = _blob(run_id, "product_master.xlsx")
    if not blob.exists():
        return None
    tmp = Path(tempfile.mkdtemp(prefix=f"pm_{run_id}_")) / "product_master.xlsx"
    blob.download_to_filename(str(tmp))
    return tmp


# --------------------------------------------------------------------------- #
# JSON artifacts
# --------------------------------------------------------------------------- #
def write_json(run_id: str, name: str, payload: dict) -> None:
    body = json.dumps(payload)
    if _IS_GCS:
        _blob(run_id, name).upload_from_string(body, content_type="application/json")
    else:
        (_local_run_dir(run_id) / name).write_text(body, encoding="utf-8")
    # also copy the result's tables to BigQuery (only when BQ_DATASET is set)
    from shared import bq_store
    bq_store.mirror_file(run_id, name, payload)


def read_json(run_id: str, name: str) -> dict:
    if _IS_GCS:
        blob = _blob(run_id, name)
        if not blob.exists():
            return {}
        return json.loads(blob.download_as_text())
    p = _local_run_dir(run_id) / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def has_json(run_id: str, name: str) -> bool:
    """True when this run already has the result file `name` (e.g. forecast.json)."""
    if _IS_GCS:
        return _blob(run_id, name).exists()
    return (_local_run_dir(run_id) / name).exists()


def has_inputs(run_id: str) -> bool:
    """True when at least one regional sheet was uploaded for this run."""
    if _IS_GCS:
        _, prefix = _gcs_split()
        base = "/".join([p for p in [prefix, run_id, "input"] if p])
        return any(True for _ in _bucket().list_blobs(prefix=base + "/", max_results=1))
    d = _local_run_dir(run_id) / "input"
    return d.exists() and any(d.iterdir())


def updated(run_id: str, name: str) -> float | None:
    """When this run's file `name` was last written (epoch seconds), or None."""
    if _IS_GCS:
        blob = _bucket().get_blob(_blob(run_id, name).name)
        return blob.updated.timestamp() if blob is not None and blob.updated else None
    p = _local_run_dir(run_id) / name
    return p.stat().st_mtime if p.exists() else None


def not_ready(run_id: str, needs: dict[str, str]) -> str:
    """Check a tool's inputs. `needs` maps a run file to the agent that makes it.
    Returns "" when everything is there, else a one-line 'cannot run yet' reply."""
    missing = [agent for f, agent in needs.items() if not has_json(run_id, f)]
    if not missing:
        return ""
    return ("Cannot run yet: this step needs the output of the "
            + " and ".join(missing) + " agent" + ("s" if len(missing) > 1 else "")
            + " for run " + run_id + ". Run that first.")


OUTPUT_NAME = _OUT_NAME = "consolidated_forecast.xlsx"


def save_output(run_id: str, data: bytes) -> None:
    """Persist the consolidated workbook so it can be re-downloaded later."""
    if _IS_GCS:
        _blob(run_id, _OUT_NAME).upload_from_string(
            data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    else:
        (_local_run_dir(run_id) / _OUT_NAME).write_bytes(data)


def read_output(run_id: str) -> bytes | None:
    if _IS_GCS:
        blob = _blob(run_id, _OUT_NAME)
        return blob.download_as_bytes() if blob.exists() else None
    p = _local_run_dir(run_id) / _OUT_NAME
    return p.read_bytes() if p.exists() else None


def run_dir(run_id: str) -> Path:
    """A local working dir for building the output workbook."""
    return _local_run_dir(run_id) if not _IS_GCS else Path(
        tempfile.mkdtemp(prefix=f"out_{run_id}_"))


# --------------------------------------------------------------------------- #
# DataFrame <-> JSON (orient='split' without index)
# --------------------------------------------------------------------------- #
def df_to_obj(df: pd.DataFrame | None) -> dict:
    if df is None:
        return {"columns": [], "data": []}
    df = df.reset_index(drop=True)
    return {"columns": [str(c) for c in df.columns],
            "data": df.astype(object).where(pd.notnull(df), None).values.tolist()}


def obj_to_df(obj: dict | None) -> pd.DataFrame:
    if not obj or not obj.get("columns"):
        return pd.DataFrame(columns=(obj or {}).get("columns", []))
    return pd.DataFrame(data=obj.get("data", []), columns=obj["columns"])


def load_master(run_id: str):
    """The run's product master as a DataFrame (empty if none was uploaded)."""
    from engine import config as C
    p = local_master_path(run_id)
    if p is not None:
        pm = pd.read_excel(p)
        pm.columns = [str(c).strip() for c in pm.columns]
        return pm
    return pd.DataFrame(columns=C.PRODUCT_MASTER_COLUMNS)
