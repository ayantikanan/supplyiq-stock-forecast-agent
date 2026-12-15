"""Freight arrival rule (shared/freight.py) and the TimesFM helpers (engine/timesfm.py)."""
from datetime import date

import pytest

from engine import timesfm
from shared import freight


# ----------------------------------------------------------------------------- freight

def test_need_by_takes_the_earliest_month():
    s = "Safety-stock breach from 2027-02; Stock-out risk from 2026-12 (Basel)"
    assert freight.need_by(s) == date(2026, 12, 1)
    assert freight.need_by("") is None and freight.need_by(None) is None


def test_modes_by_geography():
    eu, eu2 = ("Basel", 0, "Europe"), ("Cork", 0, "Europe")
    cn, us = ("Shanghai", 0, "China"), ("Memphis", 0, "North America")
    assert freight._modes_for(eu, eu2, 900) == {"Land": "Road", "Air": "Air"}        # same land mass: no sea
    assert freight._modes_for(cn, eu, 9000) == {"Land": "Rail", "Sea": "Sea", "Air": "Air"}
    assert freight._modes_for(eu, us, 7000) == {"Sea": "Sea", "Air": "Air"}


def test_suggested_mode_rule(demo_run):
    """Suggested = the cheapest mode that arrives (lead time + transit) before the need-by
    date; when none does, the fastest, flagged late."""
    lanes = freight.compare(demo_run)
    assert lanes
    for x in lanes:
        modes = {m: v for m, v in x["modes"].items() if v}                 # None = mode not possible on the lane
        on_time = [m for m, v in modes.items() if v["in_time"] is not False]
        if x["late_even_fastest"]:
            assert not on_time and x["suggested"] == x["fastest"]
        else:
            assert x["suggested"] == min(on_time, key=lambda m: (modes[m]["cost"], modes[m]["days"]))
        for v in modes.values():
            assert v["arrival_days"] == x["lead_days"] + v["days"]


# ----------------------------------------------------------------------------- TimesFM helpers

def test_wape():
    assert timesfm.wape([100, 100], [90, 110]) == pytest.approx(0.1)
    assert timesfm.wape([0, 0], [1, 2]) is None
    with pytest.raises(ValueError):
        timesfm.wape([1], [1, 2])


def test_order_quantiles():
    assert timesfm.order_quantiles(80, 100, 120) == (80, 100, 120, False)
    assert timesfm.order_quantiles(120, 100, 80) == (80, 100, 120, True)
    assert timesfm.order_quantiles(105, 100, 120) == (100, 100, 120, True)


def test_timesfm_off_returns_empty():
    import pandas as pd
    r = timesfm.run(pd.DataFrame({"Region": ["X"], "SKU": ["A"], "Month": ["2026-01"], "Actual": [1.0]}))
    assert r.bands.empty if hasattr(r.bands, "empty") else not r.bands
