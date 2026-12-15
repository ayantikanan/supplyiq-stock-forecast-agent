"""
Intake agent
============
Reads the 5-6 regional forecast sheets, validates them, normalises headers to
the canonical schema, and stacks everything into one tidy long DataFrame.

Returns an `IntakeResult` carrying the clean data plus a data-quality issue log
(errors block a region's rows; warnings are kept but flagged).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from pathlib import Path

import pandas as pd

from . import config as C
from .utils import month_name, parse_month


@dataclass
class IntakeResult:
    data: pd.DataFrame                       # normalised long table
    issues: list[dict] = field(default_factory=list)
    files_loaded: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    cost_reference: pd.DataFrame = field(default_factory=pd.DataFrame)  # per-SKU cost/price from the sheets
    usage_summary: pd.DataFrame = field(default_factory=pd.DataFrame)   # per-SKU 5-year usage stats
    usage_by_year: pd.DataFrame = field(default_factory=pd.DataFrame)   # per-SKU yearly actual usage
    llm_calls: int = 0                       # Gemini calls made to learn new file layouts (usually 0)

    def add_issue(self, source: str, severity: str, message: str) -> None:
        self.issues.append({"Source": source, "Severity": severity, "Message": message})


def _key(col) -> str:
    """'Unit Price ($)' -> 'unit_price', 'Team Fcst.' -> 'team_fcst', 'Product Name ' -> 'product_name'."""
    import re
    k = re.sub(r"\([^)]*\)", " ", str(col).strip().lower())          # drop "(USD)", "($)", "(units)"
    k = re.sub(r"[^0-9a-z]+", "_", k).strip("_")
    for suffix in ("_usd", "_inr", "_eur", "_units", "_qty_units"):
        if k.endswith(suffix) and k[: -len(suffix)] in C.COLUMN_ALIASES:
            k = k[: -len(suffix)]
    return k


_CANON = {c.lower(): c for c in (C.REQUIRED_FORECAST_COLUMNS + ["Actual"] + C.FORECAST_COST_COLUMNS
                                  + C.USAGE_COLUMNS + C.DEMAND_SUPPLY_NUMERIC + C.DEMAND_SUPPLY_TEXT)}


def _canonical(col) -> str | None:
    k = _key(col)
    return C.COLUMN_ALIASES.get(k) or _CANON.get(k)


def _normalise_columns(df: pd.DataFrame) -> pd.DataFrame:
    rename, used = {}, set()
    for col in df.columns:
        target = _canonical(col)
        if target and target not in used:              # first column wins if two map to the same name
            rename[col] = target
            used.add(target)
        else:
            rename[col] = str(col).strip()
    return df.rename(columns=rename)


def _read_table(path: Path) -> tuple[pd.DataFrame, str]:
    """Find the forecast table in a workbook: the sheet and header row with the most
    recognisable column names (skips title rows and cover/notes sheets)."""
    import io
    xl = pd.ExcelFile(io.BytesIO(Path(path).read_bytes()))      # in memory: the file is never left open
    best = (0, xl.sheet_names[0], 0)
    for sheet in xl.sheet_names:
        top = xl.parse(sheet, header=None, nrows=15)
        for i, row in top.iterrows():
            hits = sum(1 for v in row.tolist() if pd.notna(v) and _canonical(v))
            if hits > best[0]:
                best = (hits, sheet, i)
    hits, sheet, header = best
    note = "" if (sheet == xl.sheet_names[0] and header == 0) else f"table found on sheet '{sheet}', row {header + 1}"
    return xl.parse(sheet, header=header), note


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _to_month(v) -> str | None:
    """Any common month format -> 'YYYY-MM' (None if it can't be read).
    2026-11 · 2026-11-01 · 2026/11 · 11/2026 · Nov-2026 · Nov 2026 · November 2026 · Nov-26 · 202611 ·
    Excel dates and Excel serial numbers."""
    import datetime as _dt
    import re
    if v is None or (isinstance(v, float) and pd.isna(v)) or v is pd.NaT:
        return None
    if isinstance(v, (_dt.date, _dt.datetime, pd.Timestamp)):
        return f"{v.year:04d}-{v.month:02d}"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        n = int(v)
        if 190001 <= n <= 210012 and 1 <= n % 100 <= 12:             # 202611
            return f"{n // 100:04d}-{n % 100:02d}"
        if 20000 <= n <= 80000:                                        # Excel serial date
            d = _dt.date(1899, 12, 30) + _dt.timedelta(days=n)
            return f"{d.year:04d}-{d.month:02d}"
        return None
    s = str(v).strip().lower()
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})(?:[-/.]\d{1,2})?(?:[ t].*)?", s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
    elif (m := re.fullmatch(r"(\d{1,2})[-/.](\d{4})", s)):
        y, mo = int(m.group(2)), int(m.group(1))
    elif (m := re.fullmatch(r"([a-z]{3})[a-z]*[-\s/']*(\d{2}|\d{4})", s)) and m.group(1) in _MONTHS:
        y, mo = int(m.group(2)), _MONTHS[m.group(1)]
        y += 2000 if y < 100 else 0
    elif (m := re.fullmatch(r"(\d{4})(\d{2})", s)):
        y, mo = int(m.group(1)), int(m.group(2))
    else:
        return None
    return f"{y:04d}-{mo:02d}" if 1900 <= y <= 2100 and 1 <= mo <= 12 else None


def _to_number(series: pd.Series) -> pd.Series:
    """'1,234' / '$4.20' / ' 56 ' -> numbers; anything else -> blank."""
    if not pd.api.types.is_numeric_dtype(series):
        series = series.astype(str).str.replace(r"[,$€£₹\s]", "", regex=True).replace({"": None, "nan": None, "None": None, "-": None})
    return pd.to_numeric(series, errors="coerce")


# Region names (and common short forms) recognised inside a file name, e.g.
# "LATAM_Dec_plan.xlsx" or "Q4 plan - Greater China.xlsx". Longest first so
# "north america" wins over a shorter match.
KNOWN_REGIONS = {
    "north america": "North_America", "northamerica": "North_America", "namerica": "North_America",
    "greater china": "Greater_China", "greaterchina": "Greater_China", "china": "Greater_China",
    "europe": "Europe", "emea": "Europe", "eu": "Europe",
    "latam": "LATAM", "latin america": "LATAM", "apac": "APAC", "asia pacific": "APAC",
    "mea": "MEA", "middle east": "MEA", "na": "North_America", "gc": "Greater_China",
}


def _region_from_file(name: str) -> str:
    """The region a sheet without a Region column belongs to, from its file name:
    a known region name anywhere in it ("LATAM_Dec_plan.xlsx" -> LATAM), else the
    name itself without the "region_" / upload-order prefix."""
    stem = Path(name).stem
    stem = re.sub(r"^region_", "", stem, flags=re.I)
    stem = re.sub(r"^\d{1,3}_", "", stem)                       # "01_..." added when uploads are saved
    words = " " + re.sub(r"[^a-z0-9]+", " ", stem.lower()).strip() + " "
    for key in sorted(KNOWN_REGIONS, key=len, reverse=True):
        if f" {key} " in words:
            return KNOWN_REGIONS[key]
    return stem.strip().replace(" ", "_")


def _validate_month(value) -> bool:
    try:
        parse_month(value)
        return True
    except Exception:
        return False


def _recognised(df: pd.DataFrame) -> bool:
    """The aliases found the core columns (Region may come from the file name)."""
    cols = set(df.columns)
    return {"SKU", "Product", "Month"} <= cols and bool({"Statistical_Baseline", "Team_Forecast"} & cols)


def _check_months(data: pd.DataFrame, first: str, result: IntakeResult) -> None:
    """Say what the planning month does to the sheets: regions whose months are all past, and past
    months that were a forecast when the sheet was made and have no actual usage yet."""
    for region, g in data.groupby("Region"):
        file, name = str(g["__source_file"].iloc[0]), str(region).replace("_", " ")
        if g["Month"].max() < first:
            result.add_issue(file, "WARNING", f"{name} has no months from {month_name(first)} on, so it is not in the plan.")
            continue
        past = g[g["Month"] < first]
        known = past.loc[past["Actual"].notna(), "Month"]
        late = sorted(past.loc[past["Month"] > known.max(), "Month"].unique()) if not known.empty else []
        if late:
            span = month_name(late[0]) + (f" to {month_name(late[-1])}" if len(late) > 1 else "")
            result.add_issue(file, "WARNING", f"{name}: {span} {'have' if len(late) > 1 else 'has'} no actual usage yet. The plan starts "
                                              f"in {month_name(first)}; add the actuals for a better forecast.")


def run(input_dir: Path | None = None) -> IntakeResult:
    input_dir = input_dir or C.INPUT_DIR
    files = sorted(input_dir.glob("region_*.xlsx")) + sorted(input_dir.glob("*.xlsx"))
    # de-duplicate while preserving order
    seen, ordered = set(), []
    for f in files:
        if f.name not in seen:
            seen.add(f.name)
            ordered.append(f)

    result = IntakeResult(data=pd.DataFrame())
    frames: list[pd.DataFrame] = []

    if not ordered:
        result.add_issue(str(input_dir), "ERROR", "No regional forecast files found.")
        return result

    for path in ordered:
        try:
            raw, where = _read_table(path)
        except Exception as exc:  # pragma: no cover - defensive
            result.add_issue(path.name, "ERROR", f"Could not read file: {exc}")
            continue
        if where:
            result.add_issue(path.name, "INFO", f"Layout: {where}.")

        df = _normalise_columns(raw)
        if C.LEARN_LAYOUTS and not _recognised(df):
            # headers the aliases don't know: Gemini proposes a mapping, code checks it (engine/layouts.py)
            try:
                from . import layouts
                learned, msg, calls = layouts.learn_table(path)
            except Exception as exc:  # noqa: BLE001 - no model access: the file is reported below
                learned, msg, calls = None, f"layout could not be learned ({type(exc).__name__}: {exc})", 0
            result.llm_calls += calls
            result.add_issue(path.name, "INFO" if learned is not None else "WARNING", f"Layout: {msg}.")
            if learned is not None:
                df = learned
        df = df.dropna(how="all")                          # blank spacer rows
        if "Region" not in df.columns and {"SKU", "Month"} <= set(df.columns):
            df["Region"] = _region_from_file(path.name)
            result.add_issue(path.name, "INFO", f"No Region column; region taken from the file name ({df['Region'].iloc[0] if len(df) else ''}).")

        # Core identity columns are mandatory; for the forecast number we accept
        # EITHER a statistical baseline OR a team/final forecast (or both). This
        # lets real sheets with a single forecast column flow through.
        core = ["Region", "SKU", "Product", "Month"]
        missing_core = [c for c in core if c not in df.columns]
        has_baseline = "Statistical_Baseline" in df.columns
        has_team = "Team_Forecast" in df.columns
        if missing_core or not (has_baseline or has_team):
            need = list(missing_core)
            if not (has_baseline or has_team):
                need.append("a forecast column (Statistical_Baseline or Team_Forecast)")
            result.add_issue(
                path.name, "ERROR",
                f"Missing required column(s): {', '.join(need)} — file skipped.",
            )
            continue

        # Fill in whichever forecast column is absent from the one present.
        df["Baseline_Source"] = "sheet" if has_baseline else "team"
        if not has_baseline:
            df["Statistical_Baseline"] = df["Team_Forecast"]
            result.add_issue(
                path.name, "WARNING",
                "No statistical baseline column; the plan months use TimesFM's statistical forecast "
                "as the baseline (the team forecast if TimesFM is unavailable).",
            )
        if not has_team:
            df["Team_Forecast"] = df["Statistical_Baseline"]
            result.add_issue(
                path.name, "WARNING",
                "No team/final forecast column; using the statistical baseline as the "
                "team number.",
            )

        if "Actual" not in df.columns:
            df["Actual"] = pd.NA

        # numbers may arrive as text ("1,234", "$4.20")
        for c in ["Statistical_Baseline", "Team_Forecast", "Actual"] + [
                x for x in C.FORECAST_COST_COLUMNS + C.USAGE_COLUMNS + C.DEMAND_SUPPLY_NUMERIC if x in df.columns]:
            df[c] = _to_number(df[c])

        # a sheet without demand / supply columns: demand = actual usage (past) or the
        # team forecast (future); supply = demand (nothing known to be short)
        if "Demand_Units" not in df.columns:
            df["Demand_Units"] = df["Actual"].where(df["Actual"].notna(), df["Team_Forecast"])
            result.add_issue(path.name, "INFO", "No demand column; demand = actual usage (past) / team forecast (future).")
        if "Supply_Units" not in df.columns:
            df["Supply_Units"] = df["Demand_Units"]
            result.add_issue(path.name, "WARNING", "No supply column; supply assumed to meet demand for this region.")

        # Standard forecast sheets may carry per-unit cost/price columns on each
        # row (Unit_COGS, Unit_Commute_Cost, Unit_Price). Keep whichever exist.
        present_cost = [c for c in C.FORECAST_COST_COLUMNS + C.USAGE_COLUMNS
                        + C.DEMAND_SUPPLY_NUMERIC if c in df.columns]
        present_text = [c for c in C.DEMAND_SUPPLY_TEXT if c in df.columns]
        keep = C.REQUIRED_FORECAST_COLUMNS + ["Actual"] + present_cost + present_text
        df = df[keep].copy()
        for c in present_cost:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        for c in present_text:
            df[c] = df[c].where(df[c].isna(), df[c].astype(str).str.strip())
        for c in ["Region", "SKU", "Product"]:
            df[c] = df[c].astype(str).str.strip()
        df["Region"] = df["Region"].str.replace(" ", "_")
        df["__source_file"] = path.name

        # --- type coercion & validation -----------------------------------
        before = len(df)
        df["Month"] = df["Month"].apply(_to_month)
        bad_month = df["Month"].isna()
        if bad_month.any():
            result.add_issue(
                path.name, "WARNING",
                f"{int(bad_month.sum())} row(s) have an unparseable Month and were dropped.",
            )
            df = df[~bad_month]

        # negative volumes are invalid -> clip to 0 with a warning
        for num_col in ["Statistical_Baseline", "Team_Forecast"]:
            neg = df[num_col] < 0
            if neg.any():
                result.add_issue(
                    path.name, "WARNING",
                    f"{int(neg.sum())} negative value(s) in {num_col} set to 0.",
                )
                df.loc[neg, num_col] = 0

        # rows with no usable forecast number at all are dropped
        empty = df["Statistical_Baseline"].isna() & df["Team_Forecast"].isna()
        if empty.any():
            result.add_issue(
                path.name, "WARNING",
                f"{int(empty.sum())} row(s) had no forecast values and were dropped.",
            )
            df = df[~empty]
        df["Statistical_Baseline"] = df["Statistical_Baseline"].fillna(0)
        df["Team_Forecast"] = df["Team_Forecast"].fillna(df["Statistical_Baseline"])

        # duplicate (Region, SKU, Month) -> keep last, warn
        dup = df.duplicated(subset=["Region", "SKU", "Month"], keep="last")
        if dup.any():
            result.add_issue(
                path.name, "WARNING",
                f"{int(dup.sum())} duplicate Region/SKU/Month row(s) — last kept.",
            )
            df = df[~dup]

        dropped = before - len(df)
        result.notes.append(
            f"{path.name}: loaded {len(df)} rows"
            + (f" ({dropped} dropped)" if dropped else "")
        )
        result.files_loaded.append(path.name)
        frames.append(df)

    if frames:
        data = pd.concat(frames, ignore_index=True)
        # the same Region/SKU/Month in two files would be counted twice: keep the later file's row
        twice = data.duplicated(subset=["Region", "SKU", "Month"], keep="last")
        if twice.any():
            result.add_issue(str(data.loc[twice, "__source_file"].iloc[0]), "WARNING",
                             f"{int(twice.sum())} duplicate Region/SKU/Month row(s) also in a later file; the later file is used.")
            data = data[~twice].reset_index(drop=True)
        # tag history vs forecast horizon
        first = C.planning_month()
        data["Horizon"] = ["History" if m < first else "Forecast" for m in data["Month"]]
        result.data = data
        _check_months(data, first, result)

        # Derive a per-SKU cost reference from the cost columns the sheets carry.
        # This lets costing run off the forecast sheets themselves (standard
        # template) even when no separate product master is uploaded.
        present_cost = [c for c in C.FORECAST_COST_COLUMNS if c in data.columns]
        if present_cost:
            # Weight each region's rate by its forecast volume, so lane-specific
            # freight (and any regional cost differences) blend correctly.
            w = data["Team_Forecast"].where(data["Horizon"] == "Forecast", 0).fillna(0)
            recs = []
            for sku, g in data.groupby("SKU"):
                wg = w.loc[g.index]
                rec = {"SKU": sku, "Product": g["Product"].iloc[0]}
                for c in present_cost:
                    v = g[c]
                    m = v.notna() & (wg > 0)
                    rec[c] = (float((v[m] * wg[m]).sum() / wg[m].sum()) if m.any()
                              else float(v.mean()))
                recs.append(rec)
            ref = pd.DataFrame(recs)
            for c in present_cost:
                ref[c] = ref[c].round(2)
            result.cost_reference = ref
            result.notes.append(
                f"Cost reference derived from sheet columns {present_cost} for "
                f"{len(ref)} SKU(s)."
            )

        # 5-year usage summary per SKU (network total across regions). Prefer the
        # actual monthly history; fall back to the sheet's usage columns.
        hist = data[(data["Horizon"] == "History") & data["Actual"].notna()]
        if not hist.empty:
            monthly = (hist.groupby(["SKU", "Product", "Month"], as_index=False)["Actual"]
                       .sum())
            us = (monthly.groupby(["SKU", "Product"], as_index=False)
                  .agg(Max_Usage_5Y=("Actual", "max"), Min_Usage_5Y=("Actual", "min"),
                       Avg_Usage_5Y=("Actual", "mean"), Months_Of_History=("Month", "nunique"),
                       Total_Usage_5Y=("Actual", "sum")))
            peak = monthly.loc[monthly.groupby("SKU")["Actual"].idxmax(), ["SKU", "Month"]]
            low = monthly.loc[monthly.groupby("SKU")["Actual"].idxmin(), ["SKU", "Month"]]
            us = (us.merge(peak.rename(columns={"Month": "Peak_Month"}), on="SKU")
                    .merge(low.rename(columns={"Month": "Low_Month"}), on="SKU"))
            for c in ("Max_Usage_5Y", "Min_Usage_5Y", "Avg_Usage_5Y", "Total_Usage_5Y"):
                us[c] = us[c].round(0).astype(int)
            result.usage_summary = us

            monthly["Year"] = monthly["Month"].str[:4]
            yearly = (monthly.groupby(["SKU", "Product", "Year"], as_index=False)["Actual"]
                      .sum().rename(columns={"Actual": "Usage_Units"}))
            yearly["Usage_Units"] = yearly["Usage_Units"].round(0).astype(int)
            result.usage_by_year = yearly
            result.notes.append(
                f"Usage history: {us['Months_Of_History'].max()} months "
                f"({monthly['Year'].nunique()} years) summarised for {len(us)} SKU(s).")

    n_regions = result.data["Region"].nunique() if not result.data.empty else 0
    result.notes.insert(
        0,
        f"Intake complete: {len(result.files_loaded)} file(s), "
        f"{n_regions} region(s), {len(result.data)} rows.",
    )
    return result
