"""Any input file -> an Excel workbook, so every regional file reaches the Data Steward
the same way, whatever format a team sends.

    to_xlsx(name, data)  -> (name.xlsx, xlsx bytes, note)     raises ValueError if unreadable

Accepted:
    .xlsx .xlsm            Excel (passed through / macros dropped)
    .xls                   Excel 97-2003
    .ods                   OpenDocument spreadsheet (LibreOffice, Google Sheets export)
    .csv .tsv              delimited text: comma, semicolon, tab or pipe; any encoding
    .json                  records [{...}], {"data"/"rows"/"records": [...]}, {"columns": [...], "data": [[...]]},
                           column-oriented {"col": [...]}, or one list per sheet {"Sheet": [{...}]}
    .parquet               columnar data exports (data lakes, BigQuery / Spark exports)
    .pdf                   PDFs with TEXT tables (a report printed to PDF); tables split across pages
                           are joined. Scanned PDFs (images) are not read.

The Parquet and PDF readers follow the Stock POC's data steward (services/data-steward/readers.py).
Word files and images are not accepted.
Raw grids (delimited text, other spreadsheets) are written WITHOUT assuming where the header
is, so the Data Steward still finds title rows, cover sheets and header rows itself.
"""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

import pandas as pd

EXCEL = {".xlsx", ".xlsm"}
SPREADSHEET = {".xls", ".ods"}
TEXT = {".csv", ".tsv"}
SUPPORTED = EXCEL | SPREADSHEET | TEXT | {".json", ".parquet", ".pdf"}
PDF_MIN_ROWS = 3                 # a PDF table needs a header and at least two rows
_NUM = re.compile(r"^-?\d+(\.\d+)?$")
_EU_NUM = re.compile(r"^-?\d{1,3}(\.\d{3})*(,\d+)?$|^-?\d+,\d+$")     # 1.234,5 / 18,50 (comma decimals)


def supported(name: str) -> bool:
    return Path(name).suffix.lower() in SUPPORTED


def _cell(v):
    """Plain numbers typed as text become numbers; blanks become empty cells."""
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if _NUM.match(s):
            return float(s) if "." in s else int(s)
        return s
    return v


def _write(sheets: dict[str, pd.DataFrame], header: bool) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for i, (name, df) in enumerate(sheets.items(), 1):
            safe = re.sub(r"[\[\]:*?/\\]", " ", str(name or f"Sheet{i}"))[:31] or f"Sheet{i}"
            df.to_excel(xw, sheet_name=safe, index=False, header=header)
    return buf.getvalue()


def _decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):                 # UTF-16 only when its byte-order mark says so
        return data.decode("utf-16")
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _text(data: bytes, suffix: str) -> dict[str, pd.DataFrame]:
    text = _decode(data)
    sample = text[:20000]
    if suffix == ".tsv":
        sep = "\t"
    else:
        try:
            sep = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            sep = max([",", ";", "\t", "|"], key=sample.count)
    rows = list(csv.reader(io.StringIO(text), delimiter=sep))
    rows = [r for r in rows if any(str(v).strip() for v in r)]
    # semicolon files usually come from European Excel: comma is the decimal mark there
    eu = sep == ";" and sum(bool(_EU_NUM.match(v.strip())) and "," in v for r in rows[:200] for v in r) > 0
    def conv(v):
        s = v.strip()
        if eu and _EU_NUM.match(s):
            return float(s.replace(".", "").replace(",", "."))
        return _cell(v)
    rows = [[conv(v) for v in r] for r in rows]
    if not rows:
        raise ValueError("the file is empty")
    width = max(len(r) for r in rows)
    return {"Data": pd.DataFrame([r + [None] * (width - len(r)) for r in rows])}


def _json_frames(obj) -> dict[str, pd.DataFrame]:
    if isinstance(obj, list):
        if obj and all(isinstance(r, dict) for r in obj):
            return {"Data": pd.json_normalize(obj)}
        if obj and all(isinstance(r, list) for r in obj):            # a grid: first row may be the header
            return {"Data": pd.DataFrame(obj[1:], columns=[str(c) for c in obj[0]])}
        raise ValueError("JSON list must hold records (objects) or rows (lists)")
    if isinstance(obj, dict):
        if isinstance(obj.get("columns"), list) and isinstance(obj.get("data"), list):
            return {"Data": pd.DataFrame(obj["data"], columns=obj["columns"])}
        for key in ("data", "rows", "records", "items", "values", "forecast", "plan"):
            if key in obj and isinstance(obj[key], (list, dict)):
                return _json_frames(obj[key])
        lists = {k: v for k, v in obj.items() if isinstance(v, list)}
        if lists and all(v and all(isinstance(r, dict) for r in v) for v in lists.values()):
            return {k: pd.json_normalize(v) for k, v in lists.items()}          # one sheet per key
        if lists and len({len(v) for v in lists.values()}) == 1:
            return {"Data": pd.DataFrame(lists)}                                 # column-oriented
    raise ValueError("no table found in the JSON (expected a list of records)")


def _parquet(data: bytes) -> dict[str, pd.DataFrame]:
    import pyarrow.parquet as pq
    return {"Data": pq.read_table(io.BytesIO(data)).to_pandas()}


def _norm_row(r) -> tuple:
    return tuple(" ".join(str(c).split()).lower() if c is not None else "" for c in r)


def _pdf(data: bytes) -> dict[str, pd.DataFrame]:
    """Text tables per page (pdfplumber). A table continues the previous one when it repeats its header,
    or when it starts a page right after a table that ended the previous page with the same column count;
    repeated header rows are dropped. Each resulting table becomes a sheet."""
    import pdfplumber

    merged: list[dict] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            tables = [t for t in (page.extract_tables() or []) if t and any(any(c not in (None, "") for c in r) for r in t)]
            for tno, t in enumerate(tables, start=1):
                rows = [[c.replace("\n", " ") if isinstance(c, str) else c for c in r] for r in t]
                prev = merged[-1] if merged else None
                same = prev is not None and _norm_row(rows[0]) == prev["header"]
                cont = (prev is not None and tno == 1 and prev["last_page"] == pno - 1 and prev["ended_page"]
                        and len(rows[0]) == len(prev["header"]))
                if same or cont:
                    prev["rows"] += [r for r in rows if _norm_row(r) != prev["header"]]
                    prev["last_page"], prev["ended_page"] = pno, tno == len(tables)
                    continue
                merged.append({"sheet": f"p{pno}-t{tno}", "header": _norm_row(rows[0]), "rows": rows,
                               "last_page": pno, "ended_page": tno == len(tables)})
    out = {}
    for m in merged:
        if len(m["rows"]) >= PDF_MIN_ROWS:
            width = max(len(r) for r in m["rows"])
            out[m["sheet"]] = pd.DataFrame([[_cell(v) for v in r] + [None] * (width - len(r)) for r in m["rows"]])
    if not out:
        raise ValueError("no text table found (scanned PDFs are not supported)")
    return out


def to_xlsx(name: str, data: bytes) -> tuple[str, bytes, str]:
    """Convert one uploaded file. Returns (new file name, xlsx bytes, note for the user)."""
    p = Path(name)
    suffix = p.suffix.lower()
    out = p.stem + ".xlsx"
    if suffix == ".xlsx":
        return name, data, ""
    if suffix not in SUPPORTED:
        raise ValueError(f"{p.name}: {suffix or 'no extension'} files are not supported; upload structured data "
                         f"({', '.join(sorted(SUPPORTED))})")
    try:
        if suffix in EXCEL | SPREADSHEET:
            engine = {".xls": "xlrd", ".ods": "odf"}.get(suffix, "openpyxl")
            raw = pd.read_excel(io.BytesIO(data), sheet_name=None, header=None, engine=engine)
            sheets, header = {k: v.map(_cell) for k, v in raw.items()}, False
        elif suffix in TEXT:
            sheets, header = _text(data, suffix), False
        elif suffix == ".parquet":
            sheets, header = _parquet(data), True
        elif suffix == ".pdf":
            sheets, header = _pdf(data), False
        else:
            sheets, header = _json_frames(json.loads(_decode(data))), True
    except ValueError as exc:
        raise ValueError(f"{p.name}: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - a broken file must not stop the other uploads
        raise ValueError(f"{p.name}: could not read it as {suffix} ({type(exc).__name__})") from exc
    rows = sum(len(df) for df in sheets.values())
    return out, _write(sheets, header), f"{p.name} ({suffix[1:].upper()}, {rows} rows) converted to Excel"
