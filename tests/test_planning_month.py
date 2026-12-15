"""The planning month follows the calendar (engine/config.planning_month), and finished plans keep their own months."""
import io
from datetime import datetime

import pandas as pd
import pytest

from engine import config as C
from tests.conftest import run_pipeline


def _clock(monkeypatch, year, month, day=15):
    class Fake(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(year, month, day, tzinfo=tz)
    monkeypatch.delenv("PLANNING_MONTH", raising=False)
    monkeypatch.setattr(C, "datetime", Fake)


def _plan(run_id):
    from shared import reports
    return reports.build_summary(run_id)


def test_follows_the_calendar_unless_fixed(monkeypatch):
    _clock(monkeypatch, 2026, 12, 31)
    assert C.planning_month() == "2026-12"
    _clock(monkeypatch, 2027, 1, 1)                      # a running server moves on by itself
    assert C.planning_month() == "2027-01"
    monkeypatch.setenv("PLANNING_MONTH", "2026-11")
    assert C.planning_month() == "2026-11"
    for bad in ("2026-13", "Nov 2026", "2026-1"):
        monkeypatch.setenv("PLANNING_MONTH", bad)
        with pytest.raises(ValueError, match="PLANNING_MONTH"):
            C.planning_month()


def test_plan_starts_in_the_current_month(monkeypatch):
    _clock(monkeypatch, 2026, 12)
    run_pipeline("t_dec")
    s = _plan("t_dec")
    assert (s["cycle"], s["months"], s["regions"]) == ("2026-12", 5, 6)
    from shared import run_store as S
    data = S.obj_to_df(S.read_json("t_dec", "intake.json")["data"])
    assert s["consensus_units"] == round(data.loc[data["Month"] >= "2026-12", "Team_Forecast"].sum())
    notes = [i["Message"] for i in S.read_json("t_dec", "intake.json")["issues"]]
    assert any("Nov 2026 has no actual usage yet" in n and "starts in Dec 2026" in n for n in notes)


def test_templates_move_with_the_month(monkeypatch):
    from shared import templates
    for y, m, last in ((2026, 12, "2027-02"), (2027, 3, "2027-05")):
        _clock(monkeypatch, y, m)
        assert pd.read_excel(io.BytesIO(templates.build(templates.REGION)))["Month"].max() == last


def test_old_files_are_refused_with_the_reason(monkeypatch):
    from shared import precheck
    from tests.conftest import DEMO_INPUTS
    _clock(monkeypatch, 2027, 5)
    with pytest.raises(ValueError, match="before May 2027"):
        precheck.check_file(DEMO_INPUTS[0].name, DEMO_INPUTS[0].read_bytes())


def test_outdated_regions_are_left_out_and_named(monkeypatch, demo_run):
    from shared import bq_data
    from ui import askai
    _clock(monkeypatch, 2027, 5)                          # the demo plan ends in April
    files, pm, src = bq_data.fill_gaps([("region_01_Japan.xlsx", b"x")], {"Japan"}, None, demo_run)
    assert [n for n, _ in files] == ["region_01_Japan.xlsx"] and len(src["outdated"]) == 6 and pm
    assert "Left out: " in askai._sources_text(src) and "from May 2027 on" in askai._sources_text(src)


def test_comparison_across_months_is_fair(monkeypatch, demo_run):
    from shared import diff
    _clock(monkeypatch, 2026, 12)
    run_pipeline("t_dec2")
    d = diff.diff_runs(demo_run, "t_dec2")
    assert d["counts"]["units_change"] == 0               # same forecasts: the missing November is not a drop
    assert "Dec 2026 to Apr 2027" in d["headline"] and "Units -" not in d["headline"]
    assert "not comparable" in diff.as_text(d)


def test_a_finished_plan_keeps_its_months(monkeypatch, demo_run):
    from openpyxl import load_workbook
    from shared import reports
    from shared import run_store as S

    def sheet():
        reports.assemble_workbook(demo_run, enable_gemini=False)
        wb = load_workbook(io.BytesIO(S.read_output(demo_run)))
        return [r for n in ("Executive Summary", "Demand vs Supply") for r in wb[n].iter_rows(values_only=True)]
    before, rows = _plan(demo_run), sheet()
    _clock(monkeypatch, 2027, 3)
    assert _plan(demo_run) == before and sheet() == rows
    assert any("as of 2026-11" in str(c) and "horizon 6 months" in str(c) for r in rows for c in r)
