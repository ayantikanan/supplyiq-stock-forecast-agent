"""Statistical forecast with TimesFM, run inside BigQuery (AI.FORECAST): no model training,
no LLM, repeatable. For every Region x SKU it forecasts the plan months from the monthly
actuals with an 80% range (P10 / P50 / P90), and backtests the model by hiding the last
BACKTEST_MONTHS of actuals, forecasting them and measuring WAPE (sum|actual - forecast| /
sum actual).

Ported from the Stock POC's forecaster (github.com/SathvikJasti/stock-forecasting-poc,
branch v2-workspaces-dashboard, services/forecaster/tools.py): the AI.FORECAST call,
quantile ordering (P10 <= P50 <= P90, flagged when the model crosses them), WAPE and the
per-series cache (a series whose history has not changed is not forecast again).
Differences: monthly Region x SKU series instead of quarterly state x drug, and the
history goes to BigQuery as a query parameter, so no staging table is needed.

    run(intake_data) -> TimesFMResult(bands, backtest, notes, ...)     best-effort: on any
    BigQuery error the result is empty and the plan uses the sheets' baselines as before.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pandas as pd

from . import config as C

CONFIDENCE = 0.8                      # P10..P90
BACKTEST_MONTHS = 6
MIN_HISTORY = 12                      # months of actuals a series needs to be forecast
CACHE_RUN = "_timesfm"                # run-store folder holding cached series forecasts


@dataclass
class TimesFMResult:
    bands: pd.DataFrame = field(default_factory=pd.DataFrame)      # Region, SKU, Month, P10, P50, P90, Quantile_Adjusted
    backtest: pd.DataFrame = field(default_factory=pd.DataFrame)   # Region, SKU, WAPE
    model: str = ""
    series: int = 0
    cache_hits: int = 0
    seconds: float = 0.0
    median_wape: float | None = None
    notes: list[str] = field(default_factory=list)


def wape(actual: list[float], forecast: list[float]) -> float | None:
    """Weighted absolute percentage error; None when the actuals are all zero."""
    if len(actual) != len(forecast):
        raise ValueError("length mismatch")
    denom = sum(abs(a) for a in actual)
    return None if denom == 0 else sum(abs(a - f) for a, f in zip(actual, forecast)) / denom


def order_quantiles(lo: float, p50: float, hi: float) -> tuple[float, float, float, bool]:
    """Enforce P10 <= P50 <= P90 (AI.FORECAST can cross them). Returns (p10, p50, p90, adjusted)."""
    p10, p90 = min(lo, p50, hi), max(lo, p50, hi)
    return p10, p50, p90, (p10, p90) != (lo, hi)


def _months_between(a: str, b: str) -> int:
    ya, ma = map(int, a.split("-")); yb, mb = map(int, b.split("-"))
    return (yb - ya) * 12 + (mb - ma)


def _key(series: list[tuple[str, float]], horizon: int) -> str:
    raw = json.dumps([C.TIMESFM_MODEL, horizon, CONFIDENCE, BACKTEST_MONTHS, series])
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


def _forecast(client, rows: list[tuple[str, str, str, float]], horizon: int) -> list[dict]:
    """One AI.FORECAST job over many series. rows = (region, sku, 'YYYY-MM', units)."""
    from google.cloud import bigquery
    sql = f"""
SELECT region, sku, FORMAT_DATE('%Y-%m', DATE(forecast_timestamp)) AS month, forecast_value AS p50,
       prediction_interval_lower_bound AS lo, prediction_interval_upper_bound AS hi
FROM AI.FORECAST((SELECT r.region, r.sku, r.month, r.units FROM UNNEST(@rows) AS r),
  data_col => 'units', timestamp_col => 'month', id_cols => ['region', 'sku'],
  horizon => {int(horizon)}, confidence_level => {CONFIDENCE}, model => '{C.TIMESFM_MODEL}')
WHERE IFNULL(ai_forecast_status, '') = ''"""
    param = bigquery.ArrayQueryParameter("rows", "STRUCT", [bigquery.StructQueryParameter(
        None, bigquery.ScalarQueryParameter("region", "STRING", r), bigquery.ScalarQueryParameter("sku", "STRING", s),
        bigquery.ScalarQueryParameter("month", "TIMESTAMP", f"{m}-01 00:00:00"),
        bigquery.ScalarQueryParameter("units", "FLOAT64", float(u))) for r, s, m, u in rows])
    job = client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=[param]), location=C.BQ_LOCATION_FORECAST)
    return [dict(r) for r in job.result()]


def _store():
    from shared import run_store as S
    return S


def run(intake_data: pd.DataFrame) -> TimesFMResult:
    res = TimesFMResult(model=C.TIMESFM_MODEL)
    if not C.USE_TIMESFM or intake_data is None or intake_data.empty:
        res.notes.append("TimesFM: off.")
        return res
    t0 = time.time()
    d = intake_data
    hist = d[(d["Horizon"] == "History") & d["Actual"].notna()]
    plan_months = sorted(d.loc[d["Horizon"] == "Forecast", "Month"].unique())
    if hist.empty or not plan_months:
        res.notes.append("TimesFM: no history or no plan months.")
        return res
    series = {}
    for (rg, sku), g in hist.groupby(["Region", "SKU"]):
        g = g.groupby("Month")["Actual"].sum().sort_index()
        if len(g) >= MIN_HISTORY:
            series[(str(rg), str(sku))] = [(m, float(v)) for m, v in g.items()]
    if not series:
        res.notes.append(f"TimesFM: no series with {MIN_HISTORY}+ months of actuals.")
        return res
    last_hist = max(s[-1][0] for s in series.values())
    horizon = _months_between(last_hist, plan_months[-1])
    res.series = len(series)

    # cache: one file per series, keyed by its history and the model settings
    S = _store()
    keys = {k: _key(v, horizon) for k, v in series.items()}
    with ThreadPoolExecutor(max_workers=16) as ex:
        cached = dict(zip(keys, ex.map(lambda k: S.read_json(CACHE_RUN, f"{keys[k]}.json"), keys)))
    todo = [k for k in series if not cached[k].get("bands")]
    res.cache_hits = len(series) - len(todo)

    fresh: dict = {}
    if todo:
        try:
            from google.cloud import bigquery
            client = bigquery.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GEMINI_PROJECT"))
            full = [(r, s, m, u) for (r, s) in todo for m, u in series[(r, s)]]
            train = [(r, s, m, u) for (r, s) in todo for m, u in series[(r, s)][:-BACKTEST_MONTHS]
                     if len(series[(r, s)]) - BACKTEST_MONTHS >= MIN_HISTORY]
            with ThreadPoolExecutor(max_workers=2) as ex:          # forecast and backtest at the same time
                f_job = ex.submit(_forecast, client, full, horizon)
                b_job = ex.submit(_forecast, client, train, BACKTEST_MONTHS) if train else None
                f_rows, b_rows = f_job.result(), (b_job.result() if b_job else [])
        except Exception as exc:  # noqa: BLE001 - BigQuery unavailable: keep the sheets' baselines
            res.notes.append(f"TimesFM unavailable ({type(exc).__name__}: {str(exc)[:200]}); the sheets' baselines are used.")
            return res
        for r in f_rows:
            fresh.setdefault((r["region"], r["sku"]), {"bands": [], "wape": None})["bands"].append(
                [r["month"], r["lo"], r["p50"], r["hi"]])
        bt: dict = {}
        for r in b_rows:
            bt.setdefault((r["region"], r["sku"]), {})[r["month"]] = r["p50"]
        for k, fc in bt.items():
            actual = dict(series[k])
            months = [m for m in fc if m in actual]
            if months and k in fresh:
                fresh[k]["wape"] = wape([actual[m] for m in months], [fc[m] for m in months])
        with ThreadPoolExecutor(max_workers=16) as ex:
            list(ex.map(lambda k: S.write_json(CACHE_RUN, f"{keys[k]}.json", fresh[k]), [k for k in fresh]))

    band_rows, bt_rows = [], []
    for k in series:
        entry = fresh.get(k) or cached.get(k) or {}
        for m, lo, p50, hi in entry.get("bands", []):
            if m in plan_months:
                p10, p50, p90, adj = order_quantiles(max(lo, 0.0), max(p50, 0.0), max(hi, 0.0))
                band_rows.append({"Region": k[0], "SKU": k[1], "Month": m, "P10": round(p10, 1), "P50": round(p50, 1),
                                  "P90": round(p90, 1), "Quantile_Adjusted": adj})
        bt_rows.append({"Region": k[0], "SKU": k[1], "WAPE": entry.get("wape")})
    res.bands = pd.DataFrame(band_rows)
    res.backtest = pd.DataFrame(bt_rows)
    w = res.backtest["WAPE"].dropna() if not res.backtest.empty else pd.Series(dtype=float)
    res.median_wape = float(w.median()) if len(w) else None
    res.seconds = round(time.time() - t0, 1)
    res.notes.append(
        f"TimesFM ({C.TIMESFM_MODEL}, BigQuery AI.FORECAST): {res.series} Region x SKU series, {len(plan_months)} plan months, "
        f"P10-P90 range; {res.cache_hits} from cache, {len(todo)} forecast; backtest on the last {BACKTEST_MONTHS} months: "
        f"median WAPE {res.median_wape:.1%}" if res.median_wape is not None else
        f"TimesFM ({C.TIMESFM_MODEL}): {res.series} series; no backtest (history too short).")
    return res
