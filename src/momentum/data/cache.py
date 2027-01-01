"""SQLite WAL-mode market data cache with rolling retention and clean snapshot backup."""

from __future__ import annotations

import math
import os
import sqlite3
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from momentum.models import DispositionRecord, Intraday1230Check

STOCK_DAILY_COLUMNS = [
    "trade_date",
    "code",
    "name",
    "asset_type",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "limit_up",
    "limit_down",
]

TAIEX_DAILY_COLUMNS = [
    "trade_date",
    "open",
    "high",
    "low",
    "close",
]


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


def _to_int(value: Any) -> int | None:
    flt = _to_float(value)
    if flt is None:
        return None
    return int(round(flt))


def _to_str(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return text if text != "" else None


class MarketCache:
    """Persistent SQLite cache for TWSE/Shioaji daily bars, dispositions, and 12:30 checks."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Create all 5 tables and supporting indexes idempotently."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS stock_daily (
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT,
                    asset_type TEXT,
                    open REAL,
                    high REAL,
                    low REAL,
                    close REAL,
                    volume INTEGER,
                    amount REAL,
                    limit_up REAL,
                    limit_down REAL,
                    PRIMARY KEY (trade_date, code)
                );

                CREATE INDEX IF NOT EXISTS idx_stock_daily_code_date
                    ON stock_daily (code, trade_date);

                CREATE TABLE IF NOT EXISTS taiex_daily (
                    trade_date TEXT PRIMARY KEY,
                    open REAL,
                    high REAL,
                    low REAL,
                    close REAL
                );

                CREATE TABLE IF NOT EXISTS disposition_records (
                    code TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    interval_desc TEXT,
                    announced_date TEXT,
                    source TEXT,
                    PRIMARY KEY (code, start_date, end_date)
                );

                CREATE INDEX IF NOT EXISTS idx_disposition_dates
                    ON disposition_records (start_date, end_date);

                CREATE TABLE IF NOT EXISTS intraday_1230_checks (
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    check_time TEXT,
                    price_1230 REAL,
                    intraday_low REAL,
                    ma10_live REAL,
                    ma10_prev REAL,
                    triggered_ma10_break INTEGER NOT NULL DEFAULT 0,
                    triggered_hard_stop INTEGER NOT NULL DEFAULT 0,
                    is_disposition INTEGER NOT NULL DEFAULT 0,
                    source TEXT,
                    PRIMARY KEY (trade_date, code)
                );

                CREATE TABLE IF NOT EXISTS sync_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def upsert_stock_daily(self, df: pd.DataFrame | None) -> int:
        """Insert or update daily OHLCV rows for TWSE stocks and ETFs."""
        if df is None or df.empty:
            return 0

        rows: list[tuple[Any, ...]] = []
        has_limit_up = "limit_up" in df.columns
        has_limit_down = "limit_down" in df.columns
        has_name = "name" in df.columns
        has_asset_type = "asset_type" in df.columns

        for record in df.to_dict(orient="records"):
            trade_date = _to_str(record.get("trade_date"))
            code = _to_str(record.get("code"))
            if not trade_date or not code:
                continue
            rows.append(
                (
                    trade_date,
                    code,
                    _to_str(record.get("name")) if has_name else None,
                    _to_str(record.get("asset_type")) if has_asset_type else None,
                    _to_float(record.get("open")),
                    _to_float(record.get("high")),
                    _to_float(record.get("low")),
                    _to_float(record.get("close")),
                    _to_int(record.get("volume")),
                    _to_float(record.get("amount")),
                    _to_float(record.get("limit_up")) if has_limit_up else None,
                    _to_float(record.get("limit_down")) if has_limit_down else None,
                )
            )

        if not rows:
            return 0

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO stock_daily (
                    trade_date, code, name, asset_type,
                    open, high, low, close, volume, amount,
                    limit_up, limit_down
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, code) DO UPDATE SET
                    name = COALESCE(excluded.name, stock_daily.name),
                    asset_type = COALESCE(excluded.asset_type, stock_daily.asset_type),
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume = excluded.volume,
                    amount = excluded.amount,
                    limit_up = COALESCE(excluded.limit_up, stock_daily.limit_up),
                    limit_down = COALESCE(excluded.limit_down, stock_daily.limit_down)
                """,
                rows,
            )
        return len(rows)

    def update_stock_limits(
        self,
        trade_date: str,
        limits: dict[str, tuple[float | None, float | None]],
    ) -> int:
        """Update limit_up and limit_down for existing rows on trade_date."""
        if not limits:
            return 0
        params: list[tuple[float | None, float | None, str, str]] = []
        for code, (limit_up, limit_down) in limits.items():
            lu = _to_float(limit_up)
            ld = _to_float(limit_down)
            if lu is None and ld is None:
                continue
            params.append((lu, ld, trade_date, str(code).strip()))
        if not params:
            return 0
        with self._connect() as conn:
            cur = conn.executemany(
                """
                UPDATE stock_daily
                SET limit_up = COALESCE(?, limit_up),
                    limit_down = COALESCE(?, limit_down)
                WHERE trade_date = ? AND code = ?
                """,
                params,
            )
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(params)

    def upsert_taiex_daily(self, df: pd.DataFrame | None) -> int:
        """Insert or update TAIEX daily OHLC rows."""
        if df is None or df.empty:
            return 0

        rows: list[tuple[Any, ...]] = []
        for record in df.to_dict(orient="records"):
            trade_date = _to_str(record.get("trade_date"))
            if not trade_date:
                continue
            rows.append(
                (
                    trade_date,
                    _to_float(record.get("open")),
                    _to_float(record.get("high")),
                    _to_float(record.get("low")),
                    _to_float(record.get("close")),
                )
            )

        if not rows:
            return 0

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO taiex_daily (trade_date, open, high, low, close)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(trade_date) DO UPDATE SET
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close
                """,
                rows,
            )
        return len(rows)

    def upsert_dispositions(self, records: Sequence[DispositionRecord]) -> int:
        """Insert or update official disposition stock periods."""
        if not records:
            return 0

        rows = [
            (
                str(r.code).strip(),
                str(r.start_date).strip(),
                str(r.end_date).strip(),
                str(r.interval_desc or "").strip(),
                str(r.announced_date or "").strip(),
                str(r.source or "").strip(),
            )
            for r in records
            if r.code and r.start_date and r.end_date
        ]
        if not rows:
            return 0

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO disposition_records (
                    code, start_date, end_date, interval_desc, announced_date, source
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, start_date, end_date) DO UPDATE SET
                    interval_desc = COALESCE(NULLIF(excluded.interval_desc, ''), disposition_records.interval_desc),
                    announced_date = COALESCE(NULLIF(excluded.announced_date, ''), disposition_records.announced_date),
                    source = COALESCE(NULLIF(excluded.source, ''), disposition_records.source)
                """,
                rows,
            )
        return len(rows)

    def upsert_intraday_1230(self, checks: Sequence[Intraday1230Check]) -> int:
        """Insert or update 12:30 intraday exit inspection results."""
        if not checks:
            return 0

        rows = [
            (
                str(c.trade_date).strip(),
                str(c.code).strip(),
                str(c.check_time or "").strip(),
                _to_float(c.price_1230),
                _to_float(c.intraday_low),
                _to_float(c.ma10_live),
                _to_float(c.ma10_prev),
                1 if c.triggered_ma10_break else 0,
                1 if c.triggered_hard_stop else 0,
                1 if c.is_disposition else 0,
                str(c.source or "").strip(),
            )
            for c in checks
            if c.trade_date and c.code
        ]
        if not rows:
            return 0

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO intraday_1230_checks (
                    trade_date, code, check_time, price_1230, intraday_low,
                    ma10_live, ma10_prev, triggered_ma10_break,
                    triggered_hard_stop, is_disposition, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, code) DO UPDATE SET
                    check_time = excluded.check_time,
                    price_1230 = excluded.price_1230,
                    intraday_low = excluded.intraday_low,
                    ma10_live = excluded.ma10_live,
                    ma10_prev = excluded.ma10_prev,
                    triggered_ma10_break = excluded.triggered_ma10_break,
                    triggered_hard_stop = excluded.triggered_hard_stop,
                    is_disposition = excluded.is_disposition,
                    source = excluded.source
                """,
                rows,
            )
        return len(rows)

    def get_stock_daily(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        codes: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """Query stock_daily sorted by (code, trade_date) with string codes preserved."""
        clauses: list[str] = []
        params: list[Any] = []

        if start_date is not None:
            clauses.append("trade_date >= ?")
            params.append(start_date)
        if end_date is not None:
            clauses.append("trade_date <= ?")
            params.append(end_date)
        if codes is not None:
            clean_codes = [str(c).strip() for c in codes if str(c).strip()]
            if not clean_codes:
                return pd.DataFrame(columns=STOCK_DAILY_COLUMNS)
            placeholders = ",".join("?" for _ in clean_codes)
            clauses.append(f"code IN ({placeholders})")
            params.extend(clean_codes)

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT {', '.join(STOCK_DAILY_COLUMNS)} FROM stock_daily"
            f"{where_sql} ORDER BY code ASC, trade_date ASC"
        )

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        if not rows:
            return pd.DataFrame(columns=STOCK_DAILY_COLUMNS)

        df = pd.DataFrame([tuple(r) for r in rows], columns=STOCK_DAILY_COLUMNS)
        df["code"] = df["code"].astype(str)
        df["trade_date"] = df["trade_date"].astype(str)
        return df

    def get_taiex_daily(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> pd.DataFrame:
        """Query taiex_daily sorted chronologically by trade_date."""
        clauses: list[str] = []
        params: list[Any] = []

        if start_date is not None:
            clauses.append("trade_date >= ?")
            params.append(start_date)
        if end_date is not None:
            clauses.append("trade_date <= ?")
            params.append(end_date)

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT {', '.join(TAIEX_DAILY_COLUMNS)} FROM taiex_daily"
            f"{where_sql} ORDER BY trade_date ASC"
        )

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        if not rows:
            return pd.DataFrame(columns=TAIEX_DAILY_COLUMNS)

        df = pd.DataFrame([tuple(r) for r in rows], columns=TAIEX_DAILY_COLUMNS)
        df["trade_date"] = df["trade_date"].astype(str)
        return df

    def get_active_dispositions(self, trade_date: str) -> dict[str, DispositionRecord]:
        """Return stocks under official disposition on trade_date (inclusive)."""
        sql = """
            SELECT code, start_date, end_date, interval_desc, announced_date, source
            FROM disposition_records
            WHERE start_date <= ? AND end_date >= ?
            ORDER BY code ASC, end_date DESC, start_date DESC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (trade_date, trade_date)).fetchall()

        result: dict[str, DispositionRecord] = {}
        for row in rows:
            code = str(row["code"]).strip()
            if code not in result:
                result[code] = DispositionRecord(
                    code=code,
                    start_date=str(row["start_date"]),
                    end_date=str(row["end_date"]),
                    interval_desc=str(row["interval_desc"] or ""),
                    announced_date=str(row["announced_date"] or ""),
                    source=str(row["source"] or ""),
                )
        return result

    def get_intraday_1230_checks(self, trade_date: str) -> dict[str, Intraday1230Check]:
        """Return persisted 12:30 check records keyed by stock code for trade_date."""
        sql = """
            SELECT
                trade_date, code, check_time, price_1230, intraday_low,
                ma10_live, ma10_prev, triggered_ma10_break,
                triggered_hard_stop, is_disposition, source
            FROM intraday_1230_checks
            WHERE trade_date = ?
            ORDER BY code ASC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (trade_date,)).fetchall()

        result: dict[str, Intraday1230Check] = {}
        for row in rows:
            code = str(row["code"]).strip()
            result[code] = Intraday1230Check(
                trade_date=str(row["trade_date"]),
                code=code,
                check_time=str(row["check_time"] or ""),
                price_1230=row["price_1230"],
                intraday_low=row["intraday_low"],
                ma10_live=row["ma10_live"],
                ma10_prev=row["ma10_prev"],
                triggered_ma10_break=bool(row["triggered_ma10_break"]),
                triggered_hard_stop=bool(row["triggered_hard_stop"]),
                is_disposition=bool(row["is_disposition"]),
                source=str(row["source"] or ""),
            )
        return result

    def get_recent_closes(
        self,
        code: str,
        before_date: str,
        limit: int = 10,
    ) -> list[float]:
        """Return up to `limit` most recent non-null close prices strictly before `before_date` (oldest first)."""
        sql = """
            SELECT close
            FROM stock_daily
            WHERE code = ? AND trade_date < ? AND close IS NOT NULL
            ORDER BY trade_date DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (str(code).strip(), before_date, limit)).fetchall()
        closes = [float(r["close"]) for r in rows]
        closes.reverse()
        return closes

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row is not None and row["value"] is not None else None

    def set_meta(self, key: str, value: str) -> None:
        updated_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), updated_at),
            )

    def get_latest_stock_date(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(trade_date) AS d FROM stock_daily").fetchone()
        return str(row["d"]) if row and row["d"] is not None else None

    def get_latest_taiex_date(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(trade_date) AS d FROM taiex_daily").fetchone()
        return str(row["d"]) if row and row["d"] is not None else None

    def get_stock_trading_dates(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM stock_daily ORDER BY trade_date ASC"
            ).fetchall()
        return [str(r["trade_date"]) for r in rows]

    def get_taiex_trading_dates(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM taiex_daily ORDER BY trade_date ASC"
            ).fetchall()
        return [str(r["trade_date"]) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        """Return lightweight summary metrics for diagnostics and CLI status."""
        if not self.db_path.exists():
            return {
                "exists": False,
                "db_path": str(self.db_path),
                "size_mb": 0.0,
                "stock_rows": 0,
                "stock_dates": 0,
                "latest_stock_date": None,
                "taiex_dates": 0,
                "latest_taiex_date": None,
                "disposition_rows": 0,
                "intraday_1230_rows": 0,
            }

        with self._connect() as conn:
            stock_rows = conn.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
            stock_dates = conn.execute(
                "SELECT COUNT(DISTINCT trade_date) FROM stock_daily"
            ).fetchone()[0]
            latest_stock = conn.execute("SELECT MAX(trade_date) FROM stock_daily").fetchone()[0]
            taiex_dates = conn.execute("SELECT COUNT(*) FROM taiex_daily").fetchone()[0]
            latest_taiex = conn.execute("SELECT MAX(trade_date) FROM taiex_daily").fetchone()[0]
            disp_rows = conn.execute("SELECT COUNT(*) FROM disposition_records").fetchone()[0]
            check_rows = conn.execute("SELECT COUNT(*) FROM intraday_1230_checks").fetchone()[0]

        size_bytes = self.db_path.stat().st_size
        wal_path = Path(f"{self.db_path}-wal")
        if wal_path.exists():
            size_bytes += wal_path.stat().st_size

        return {
            "exists": True,
            "db_path": str(self.db_path),
            "size_mb": round(size_bytes / (1024 * 1024), 2),
            "stock_rows": int(stock_rows),
            "stock_dates": int(stock_dates),
            "latest_stock_date": latest_stock,
            "taiex_dates": int(taiex_dates),
            "latest_taiex_date": latest_taiex,
            "disposition_rows": int(disp_rows),
            "intraday_1230_rows": int(check_rows),
        }

    def prune_old_stock_daily(
        self,
        keep_trading_days: int = 400,
        vacuum: bool = False,
    ) -> int:
        """Delete stock_daily rows older than the newest `keep_trading_days` distinct trade_dates.

        Never prunes taiex_daily, disposition_records, or intraday_1230_checks.
        Returns the number of deleted stock_daily rows.
        """
        if keep_trading_days <= 0:
            return 0

        with self._connect() as conn:
            date_rows = conn.execute(
                "SELECT DISTINCT trade_date FROM stock_daily ORDER BY trade_date DESC"
            ).fetchall()
            dates = [str(r["trade_date"]) for r in date_rows]
            if len(dates) <= keep_trading_days:
                return 0

            cutoff_date = dates[keep_trading_days - 1]
            cur = conn.execute(
                "DELETE FROM stock_daily WHERE trade_date < ?",
                (cutoff_date,),
            )
            deleted = int(cur.rowcount or 0)

        if deleted > 0 and (vacuum or deleted >= 10000):
            self._checkpoint_and_vacuum()

        return deleted

    def _checkpoint_and_vacuum(self) -> None:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("VACUUM;")
        finally:
            conn.close()

    def export_clean_snapshot(self, dest_path: Path | str) -> Path:
        """Export a self-contained single-file SQLite snapshot using sqlite3.Connection.backup().

        Safely materializes all WAL frames into one standalone DELETE-mode SQLite file
        with no -wal or -shm sidecar dependencies, ready for Google Drive upload.
        """
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest.parent / f".{dest.name}.tmp.{os.getpid()}"

        for sidecar in (tmp_path, Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
            if sidecar.exists():
                sidecar.unlink()

        src_conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            # Ensure exported standalone snapshot uses rollback journal mode (no WAL sidecars)
            dst_conn.execute("PRAGMA journal_mode=DELETE;")
            dst_conn.commit()
        except Exception:
            dst_conn.close()
            if tmp_path.exists():
                tmp_path.unlink()
            raise
        else:
            dst_conn.close()
        finally:
            src_conn.close()

        for sidecar in (Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
            if sidecar.exists():
                sidecar.unlink()

        os.replace(tmp_path, dest)
        for sidecar in (Path(f"{dest}-wal"), Path(f"{dest}-shm")):
            if sidecar.exists():
                sidecar.unlink()

        return dest
