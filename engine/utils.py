"""Small shared helpers (month maths, safe division, money formatting)."""
from __future__ import annotations

from datetime import date


def month_str(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def parse_month(s: str) -> date:
    """Parse 'YYYY-MM' (also tolerates a full date string) to the 1st of month."""
    s = str(s).strip()[:7]
    year, month = s.split("-")
    return date(int(year), int(month), 1)


def add_months(s: str, n: int) -> str:
    """Return the month string n months after/before the given 'YYYY-MM'."""
    d = parse_month(s)
    total = (d.year * 12 + (d.month - 1)) + n
    year, month = divmod(total, 12)
    return f"{year:04d}-{month + 1:02d}"


def month_range(start: str, count: int) -> list[str]:
    """count consecutive months starting at `start` (inclusive)."""
    return [add_months(start, i) for i in range(count)]


def safe_div(a: float, b: float, default: float = 0.0) -> float:
    try:
        if b == 0:
            return default
        return a / b
    except (TypeError, ZeroDivisionError):
        return default


def month_name(ym: str) -> str:
    """'2026-11' -> 'Nov 2026'."""
    y, m = str(ym)[:7].split("-")
    return f"{'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[int(m) - 1]} {y}"
