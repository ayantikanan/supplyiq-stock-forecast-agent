"""What the Data Steward will make of an uploaded file, before anything runs. Used by the web
app's /api/preview (several files at once) and by the chat agent (one file at a time, so the
reply can say what each file holds, or why it can't be used)."""
from __future__ import annotations

import io
import re
import tempfile
from pathlib import Path

import pandas as pd

from engine import config as C
from engine import intake
from engine.utils import month_name

_MASTER_NAME = re.compile(r"(product[\s_-]*master|master[\s_-]*data|^master|reference)", re.I)
_MASTER_ONLY = {"On_Hand_Units", "Monthly_Capacity_Units", "Safety_Stock_Units", "Lead_Time_Months", "Expiring_Units"}


def _intake(files: list[tuple[str, bytes]]):
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in files:
            (Path(tmp) / name).write_bytes(data)
        return intake.run(Path(tmp))


def preview(files: list[tuple[str, bytes]]) -> dict:
    """The files together: regions, products, months and the checks they raise."""
    res = _intake(files)
    d = res.data
    errors = sum(1 for x in res.issues if x.get("Severity") == "ERROR")
    warnings = sum(1 for x in res.issues if x.get("Severity") == "WARNING")
    if d.empty:
        return {"ok": False, "errors": errors, "warnings": warnings, "issues": [x["Message"] for x in res.issues][:4]}
    fut = d[d["Horizon"] == "Forecast"] if "Horizon" in d else d
    return {"ok": True, "files": len(res.files_loaded), "regions": int(d["Region"].nunique()),
            "skus": int(d["SKU"].nunique()), "rows": int(len(d)),
            "first": str(d["Month"].min()), "last": str(d["Month"].max()),
            "cycle": str(fut["Month"].min()) if not fut.empty else "",
            "forecast_months": int(fut["Month"].nunique()) if not fut.empty else 0,
            "errors": errors, "warnings": warnings, "issues": [x["Message"] for x in res.issues][:4]}


def _master(xlsx: bytes) -> dict | None:
    """The product-master check, or None when the sheet is not one. The columns are read as the
    agents read them: header in the first row, exact names (shared/run_store.load_master)."""
    df = pd.read_excel(io.BytesIO(xlsx))
    cols = {str(c).strip() for c in df.columns}
    if "SKU" not in cols:
        return None
    missing = [c for c in C.PRODUCT_MASTER_COLUMNS if c not in cols]
    warn = []
    important = [c for c in missing if c not in ("Batch_Expiry_Month", "Expiring_Units")]
    if important:
        warn.append("No column " + ", ".join(important) + ": the checks that need it are limited.")
    return {"role": "master", "products": int(df["SKU"].nunique()), "warnings": warn,
            "has_stock": bool(cols & _MASTER_ONLY), "has_month": "Month" in cols}


def check_file(name: str, xlsx: bytes) -> dict:
    """One converted upload: {"role": "region", regions, skus, products, first, last,
    forecast_months, rows, warnings} or {"role": "master", products, warnings}.
    Raises ValueError, worded for the user, when the file can't be used."""
    named_master = bool(_MASTER_NAME.search(name))
    try:
        pm = _master(xlsx)
    except Exception:  # noqa: BLE001 - not readable as a plain table; intake may still find its header
        pm = None
    if pm and not pm.pop("has_month") and (pm.pop("has_stock") or named_master):
        return pm
    stem = re.sub(r"^region_", "", Path(name).stem, flags=re.I)
    res = _intake([(f"region_01_{stem}.xlsx", xlsx)])
    d = res.data
    if d.empty:
        if named_master:
            raise ValueError(f"{name}: no SKU column in the first row, so it can't be used as the product master")
        why = next((str(i["Message"]).replace(" — file skipped.", "") for i in res.issues if i.get("Severity") == "ERROR"),
                   "no usable rows found")
        raise ValueError(f"{name}: {why[:1].lower() + why[1:]}")
    fut = d[d["Horizon"] == "Forecast"]
    if fut.empty:
        raise ValueError(f"{name}: every month is before {month_name(C.planning_month())}, so there is nothing to plan")
    return {"role": "region", "regions": sorted(str(r) for r in d["Region"].unique()),
            "skus": sorted(str(s) for s in d["SKU"].unique()), "products": int(d["SKU"].nunique()), "rows": int(len(d)),
            "first": str(d["Month"].min()), "last": str(d["Month"].max()), "forecast_months": int(fut["Month"].nunique()),
            "warnings": [str(i["Message"]) for i in res.issues if i.get("Severity") == "WARNING"][:5]}
