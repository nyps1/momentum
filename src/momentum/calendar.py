"""TWSE 2027 trading calendar parser and holding-day calculation utilities."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

from momentum.config import get_project_root

_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def _to_date(value: str | date | datetime) -> date:
    """Normalize a date string (`YYYY-MM-DD`, `YYYY/MM/DD`, `YYYYMMDD`), date, or datetime."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) == 8 and text.isdigit():
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    normalized = text.replace("/", "-")
    if "T" in normalized:
        normalized = normalized.split("T", 1)[0]
    elif " " in normalized:
        normalized = normalized.split(" ", 1)[0]
    return date.fromisoformat(normalized)


def _default_calendar_path() -> Path:
    return get_project_root() / "docs" / "twse_2027_trading_days.md"


@lru_cache(maxsize=8)
def _load_trading_days_2027_cached(resolved_path: str) -> tuple[str, ...]:
    path = Path(resolved_path)
    if not path.is_file():
        raise FileNotFoundError(f"2027 trading calendar file not found: {path}")

    dates: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if "開盤日清單" not in line:
            continue
        for match in _ISO_DATE_RE.findall(line):
            # Validate ISO date strictly
            parsed = date.fromisoformat(match)
            if parsed.year == 2027:
                dates.add(parsed.isoformat())

    return tuple(sorted(dates))


def load_trading_days_2027(md_path: Path | str | None = None) -> list[str]:
    """Parse `docs/twse_2027_trading_days.md` and return the sorted list of 242 trading dates."""
    target = Path(md_path).resolve() if md_path is not None else _default_calendar_path().resolve()
    return list(_load_trading_days_2027_cached(str(target)))


def is_trading_day(
    d: str | date | datetime,
    md_path: Path | str | None = None,
) -> bool:
    """Return True if `d` is a TWSE trading day.

    Uses the exact 242-day official whitelist for year 2027 and falls back to
    Monday-Friday weekday checks for other years.
    """
    dt = _to_date(d)
    if dt.year == 2027:
        target = Path(md_path).resolve() if md_path is not None else _default_calendar_path().resolve()
        trading_set = _load_trading_days_2027_cached(str(target))
        return dt.isoformat() in trading_set
    return dt.weekday() < 5


def previous_trading_day(
    d: str | date | datetime,
    md_path: Path | str | None = None,
) -> str:
    """Return the most recent trading day strictly before `d` as `YYYY-MM-DD`."""
    cur = _to_date(d) - timedelta(days=1)
    for _ in range(30):
        if is_trading_day(cur, md_path=md_path):
            return cur.isoformat()
        cur -= timedelta(days=1)
    raise RuntimeError(f"Could not resolve previous trading day before {d}")


def next_trading_day(
    d: str | date | datetime,
    md_path: Path | str | None = None,
) -> str:
    """Return the earliest trading day strictly after `d` as `YYYY-MM-DD`."""
    cur = _to_date(d) + timedelta(days=1)
    for _ in range(30):
        if is_trading_day(cur, md_path=md_path):
            return cur.isoformat()
        cur += timedelta(days=1)
    raise RuntimeError(f"Could not resolve next trading day after {d}")


def count_holding_trading_days(
    entry_date: str | date | datetime,
    current_date: str | date | datetime,
    trading_dates: Optional[Iterable[str | date | datetime]] = None,
    *,
    inclusive: bool = True,
    md_path: Path | str | None = None,
) -> int:
    """Count trading days held from `entry_date` through `current_date`.

    Holding-day convention (Taiwan market T+1 open entry):
    - Because a position entered on `entry_date` is bought at the `entry_date` market
      open (T+1 open after the previous day's post-market signal):
      - With `inclusive=True` (default): counts trading days `d` where
        `entry_date <= d <= current_date`.
        - End of `entry_date` itself -> `1` completed trading day (`< 2`, no momentum exit yet).
        - End of the next trading day -> `2` completed trading days (`>= 2`, momentum exits active).
      - With `inclusive=False`: counts trading days strictly after `entry_date` up to
        and including `current_date` (`entry_date < d <= current_date`).
        - End of `entry_date` -> `0`, next trading day -> `1`, etc.

    If `trading_dates` is provided (e.g., distinct dates from SQLite `stock_daily`),
    counts directly against that set; otherwise uses `is_trading_day` (2027 exact
    whitelist + weekday fallback for other years).
    """
    start_dt = _to_date(entry_date)
    end_dt = _to_date(current_date)
    if end_dt < start_dt:
        return 0

    if trading_dates is not None:
        start_iso = start_dt.isoformat()
        end_iso = end_dt.isoformat()
        unique_dates = {_to_date(item).isoformat() for item in trading_dates}
        if inclusive:
            return sum(1 for d_str in unique_dates if start_iso <= d_str <= end_iso)
        return sum(1 for d_str in unique_dates if start_iso < d_str <= end_iso)

    cursor = start_dt if inclusive else start_dt + timedelta(days=1)
    count = 0
    while cursor <= end_dt:
        if is_trading_day(cursor, md_path=md_path):
            count += 1
        cursor += timedelta(days=1)
    return count
