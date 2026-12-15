"""Inputs: every demo upload converts (shared/convert.py) and passes intake (engine/intake.py)
without errors, PDF / Parquet keep every unit, and an unknown layout is learned once (fake
model, checked in code) and then reused at 0 AI calls (engine/layouts.py)."""
import functools
from pathlib import Path

import pandas as pd
import pytest

from engine import intake, layouts
from shared import convert
from tests.conftest import UPLOADS

FILES = [p for p in sorted(UPLOADS.glob("[A-E]_*/*")) if convert.supported(p.name)
         and "product master" not in p.name and "Spanish" not in p.name]


def _intake_one(path: Path, tmp_path: Path):
    new, data, _ = convert.to_xlsx(path.name, path.read_bytes())
    d = tmp_path / "in"
    d.mkdir()
    (d / ("region_" + Path(new).name)).write_bytes(data)
    return intake.run(d)


@pytest.mark.parametrize("path", FILES, ids=lambda p: f"{p.parent.name[:1]}/{p.name}")
def test_demo_upload_passes_intake(path, tmp_path):
    res = _intake_one(path, tmp_path)
    errors = [i for i in res.issues if i["Severity"] == "ERROR"]
    assert not errors, errors
    assert len(res.data) > 0


@pytest.mark.parametrize("name", ["MEA plan (report).pdf", "North America plan.parquet"])
def test_pdf_and_parquet_keep_every_unit(name, tmp_path):
    src = UPLOADS / "E_more_formats" / name
    res = _intake_one(src, tmp_path)
    if name.endswith(".parquet"):
        raw = pd.read_parquet(src)
        col = next(c for c in raw.columns if "team" in c.lower())
        assert res.data["Team_Forecast"].sum() == pytest.approx(pd.to_numeric(raw[col], errors="coerce").sum())
    else:
        assert res.data["Team_Forecast"].sum() > 0 and res.data["Month"].nunique() >= 12


def test_unsupported_format_is_refused():
    assert not convert.supported("plan.docx")


# ----------------------------------------------------------------------------- learned layouts

SPANISH = UPLOADS / "E_more_formats" / "LATAM plan (Spanish headers).xlsx"
GOOD = {"Region": "Mercado", "SKU": "Código de material", "Product": "Medicamento", "Month": "Periodo",
        "Statistical_Baseline": "Pronóstico del sistema", "Team_Forecast": "Pronóstico comercial", "Actual": "Venta real",
        "Supply_Source": "Planta de origen", "Supply_Lane": "Ruta", "Unit_COGS": "Costo unitario",
        "Unit_Commute_Cost": "Flete por unidad", "Unit_Price": "Precio de lista"}


def fake_llm(mapping, calls):
    def llm(prompt):
        calls.append(prompt)
        return {"fields": [{"field": f, "source_header": h, "confidence": 0.95} for f, h in mapping.items()]}
    return llm


def test_check_mapping_rejects_bad_proposals():
    headers = ["Code", "Name", "Period", "Fcst"]
    ok = {"SKU": {"source": "Code", "confidence": .9}, "Product": {"source": "Name", "confidence": .9},
          "Month": {"source": "Period", "confidence": .9}, "Team_Forecast": {"source": "Fcst", "confidence": .9}}
    mapping, problems = layouts.check_mapping(ok, headers)
    assert not problems and mapping["Fcst"] == "Team_Forecast"
    bad = dict(ok, Product={"source": "Brand", "confidence": .9})            # header does not exist
    assert any("does not exist" in p for p in layouts.check_mapping(bad, headers)[1])
    dup = dict(ok, Product={"source": "Code", "confidence": .9})             # one header, two fields
    assert any("both" in p for p in layouts.check_mapping(dup, headers)[1])
    low = dict(ok, Month={"source": "Period", "confidence": .3})             # unsure about a required field
    assert any("low confidence" in p for p in layouts.check_mapping(low, headers)[1])
    nofc = {k: v for k, v in ok.items() if k != "Team_Forecast"}
    assert any("forecast column" in p for p in layouts.check_mapping(nofc, headers)[1])


def test_detect_header_row_and_fingerprint():
    rows = [["LATAM plan", None, None], [None, None, None], ["SKU", "Month", "Units"], ["A", "2026-01", 5]]
    assert layouts.detect_header_row(rows) == 2
    assert layouts.fingerprint(["SKU", "Month"]) == layouts.fingerprint([" sku ", "MONTH"])


def test_learned_layout_once_then_cached():
    calls = []
    df, msg, n = layouts.learn_table(SPANISH, llm=fake_llm(GOOD, calls))
    assert n == 1 and len(calls) == 1 and "learned" in msg
    assert {"SKU", "Month", "Team_Forecast"} <= set(df.columns)
    df2, msg2, n2 = layouts.learn_table(SPANISH, llm=fake_llm(GOOD, calls))
    assert n2 == 0 and len(calls) == 1 and "0 AI calls" in msg2
    assert df2.equals(df)


def test_rejected_layout_is_not_cached(tmp_path):
    other = tmp_path / "other.xlsx"
    pd.DataFrame({"Artículo": ["A"], "Mes": ["2026-01"], "Cantidad": [5]}).to_excel(other, index=False)
    calls = []
    df, msg, n = layouts.learn_table(other, llm=fake_llm({"SKU": "Artículo", "Month": "No existe"}, calls))
    assert df is None and n == 1 and "rejected" in msg
    layouts.learn_table(other, llm=fake_llm({"SKU": "Artículo", "Month": "No existe"}, calls))
    assert len(calls) == 2                                                    # asked again: nothing was stored


def test_intake_uses_learned_layout(tmp_path, monkeypatch):
    from engine import config as C
    monkeypatch.setattr(C, "LEARN_LAYOUTS", True)
    monkeypatch.setattr(layouts, "learn_table", functools.partial(layouts.learn_table, llm=fake_llm(GOOD, [])))
    d = tmp_path / "in"
    d.mkdir()
    (d / "region_LATAM.xlsx").write_bytes(SPANISH.read_bytes())
    res = intake.run(d)
    assert not [i for i in res.issues if i["Severity"] == "ERROR"]
    raw = pd.read_excel(SPANISH, header=2)
    assert res.data["Team_Forecast"].sum() == pytest.approx(raw["Pronóstico comercial"].sum())
