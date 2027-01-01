"""Comprehensive unit tests for MarketCache, TwseClient, ShioajiMarketClient, DriveSync, and MarketDataManager."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

from momentum.data.cache import MarketCache
from momentum.data.drive_sync import DriveSync
from momentum.data.manager import MarketDataManager
from momentum.data.shioaji_client import ShioajiMarketClient
from momentum.data.twse_client import TwseClient, classify_twse_code, parse_roc_date
from momentum.models import DispositionRecord, Holding, Intraday1230Check, StrategyConfig


# ---------------------------------------------------------------------------
# 1. MarketCache tests (SQLite WAL, CRUD, 400-day pruning, clean backup)
# ---------------------------------------------------------------------------


def _make_stock_df(
    trade_date: str,
    code: str = "2330",
    name: str = "台積電",
    asset_type: str = "STOCK",
    close: float = 1000.0,
    limit_up: float | None = None,
    limit_down: float | None = None,
) -> pd.DataFrame:
    row: dict[str, Any] = {
        "trade_date": trade_date,
        "code": code,
        "name": name,
        "asset_type": asset_type,
        "open": close - 5.0,
        "high": close + 10.0,
        "low": close - 10.0,
        "close": close,
        "volume": 12_345_000,
        "amount": close * 12_345_000,
    }
    if limit_up is not None:
        row["limit_up"] = limit_up
    if limit_down is not None:
        row["limit_down"] = limit_down
    return pd.DataFrame([row])


def test_cache_wal_schema_and_crud(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "market_cache.sqlite"
    cache = MarketCache(db_path)
    cache.init_schema()

    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {
            "stock_daily",
            "taiex_daily",
            "disposition_records",
            "intraday_1230_checks",
            "sync_meta",
        }.issubset(tables)
    finally:
        conn.close()

    # Upsert stock & ETF (preserve leading zero in "0050")
    df_in = pd.concat(
        [
            _make_stock_df("2026-12-30", "0050", "元大台灣50", "ETF", 91.5, 100.65, 82.35),
            _make_stock_df("2026-12-31", "0050", "元大台灣50", "ETF", 90.9),
            _make_stock_df("2026-12-31", "2330", "台積電", "STOCK", 2150.0, 2390.0, 1960.0),
        ],
        ignore_index=True,
    )
    assert cache.upsert_stock_daily(df_in) == 3

    # Re-upserting 2026-12-31 2330 without limit_up/limit_down must preserve existing limits
    assert cache.upsert_stock_daily(_make_stock_df("2026-12-31", "2330", "台積電", "STOCK", 2155.0)) == 1
    got_2330 = cache.get_stock_daily(start_date="2026-12-31", end_date="2026-12-31", codes=["2330"])
    assert len(got_2330) == 1
    assert got_2330.iloc[0]["close"] == pytest.approx(2155.0)
    assert got_2330.iloc[0]["limit_up"] == pytest.approx(2390.0)
    assert got_2330.iloc[0]["limit_down"] == pytest.approx(1960.0)

    got_etf = cache.get_stock_daily(codes=["0050"])
    assert list(got_etf["code"]) == ["0050", "0050"]
    assert cache.get_latest_stock_date() == "2026-12-31"
    assert cache.get_stock_trading_dates() == ["2026-12-30", "2026-12-31"]

    # TAIEX CRUD
    taiex_df = pd.DataFrame(
        [
            {"trade_date": "2026-12-30", "open": 38700.0, "high": 39100.0, "low": 38370.0, "close": 39075.91},
            {"trade_date": "2026-12-31", "open": 38903.94, "high": 39039.16, "low": 38490.02, "close": 38835.27},
        ]
    )
    assert cache.upsert_taiex_daily(taiex_df) == 2
    assert cache.get_latest_taiex_date() == "2026-12-31"
    assert len(cache.get_taiex_daily(start_date="2026-12-31")) == 1

    # Dispositions CRUD & boundary checks
    records = [
        DispositionRecord("5388", "2026-12-30", "2027-01-08", "約每五分鐘撮合一次", "2026-12-29", "TWSE"),
        DispositionRecord("6541", "2027-01-04", "2027-01-08", "約每二十分鐘撮合一次", "2026-12-31", "SHIOAJI"),
    ]
    assert cache.upsert_dispositions(records) == 2
    assert set(cache.get_active_dispositions("2026-12-29").keys()) == set()
    assert set(cache.get_active_dispositions("2026-12-30").keys()) == {"5388"}
    assert set(cache.get_active_dispositions("2027-01-04").keys()) == {"5388", "6541"}
    assert set(cache.get_active_dispositions("2027-01-08").keys()) == {"5388", "6541"}
    assert set(cache.get_active_dispositions("2027-01-09").keys()) == set()

    # Intraday 12:30 checks CRUD
    check = Intraday1230Check(
        trade_date="2026-12-31",
        code="2330",
        check_time="12:30:05",
        price_1230=2155.0,
        intraday_low=2135.0,
        ma10_live=2160.0,
        ma10_prev=2162.5,
        triggered_ma10_break=True,
        triggered_hard_stop=False,
        is_disposition=False,
        source="SNAPSHOT_1230",
    )
    assert cache.upsert_intraday_1230([check]) == 1
    fetched_checks = cache.get_intraday_1230_checks("2026-12-31")
    assert fetched_checks["2330"] == check

    # Meta CRUD
    assert cache.get_meta("missing_key") is None
    cache.set_meta("last_stock_date", "2026-12-31")
    assert cache.get_meta("last_stock_date") == "2026-12-31"


def test_cache_prune_old_stock_daily_to_400_days(tmp_path: Path) -> None:
    cache = MarketCache(tmp_path / "prune.sqlite")
    cache.init_schema()

    start = dt.date(2025, 1, 1)
    all_dates = [(start + dt.timedelta(days=i)).isoformat() for i in range(435)]
    stock_rows = pd.DataFrame(
        [
            {
                "trade_date": d,
                "code": code,
                "name": f"N{code}",
                "asset_type": "STOCK",
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 1000,
                "amount": 101000.0,
            }
            for d in all_dates
            for code in ("2330", "2317")
        ]
    )
    taiex_rows = pd.DataFrame(
        [
            {"trade_date": d, "open": 20000.0, "high": 20100.0, "low": 19900.0, "close": 20050.0}
            for d in all_dates
        ]
    )
    cache.upsert_stock_daily(stock_rows)
    cache.upsert_taiex_daily(taiex_rows)
    cache.upsert_dispositions([DispositionRecord("2330", all_dates[0], all_dates[5], "5m", all_dates[0], "TWSE")])

    deleted = cache.prune_old_stock_daily(keep_trading_days=400)
    assert deleted == 35 * 2  # 35 oldest dates x 2 stocks

    remaining_dates = cache.get_stock_trading_dates()
    assert len(remaining_dates) == 400
    assert remaining_dates[0] == all_dates[35]
    assert remaining_dates[-1] == all_dates[-1]

    # TAIEX & dispositions must NEVER be pruned
    assert len(cache.get_taiex_trading_dates()) == 435
    assert "2330" in cache.get_active_dispositions(all_dates[2])

    # Pruning again is a no-op
    assert cache.prune_old_stock_daily(keep_trading_days=400) == 0


def test_cache_export_clean_snapshot_wal_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "live.sqlite"
    cache = MarketCache(db_path)
    cache.init_schema()
    cache.upsert_stock_daily(_make_stock_df("2026-12-30", "2330", close=2100.0))

    # Open a concurrent reader holding a WAL read mark while writing a new transaction
    reader_conn = sqlite3.connect(str(db_path))
    try:
        reader_conn.execute("BEGIN;")
        reader_conn.execute("SELECT COUNT(*) FROM stock_daily;").fetchone()

        # New write goes into WAL frames that cannot checkpoint while reader holds snapshot
        cache.upsert_stock_daily(_make_stock_df("2026-12-31", "0050", "元大台灣50", "ETF", close=90.9))
        wal_file = Path(f"{db_path}-wal")
        assert wal_file.exists() and wal_file.stat().st_size > 0

        # Export clean standalone snapshot via sqlite3.backup()
        snap_path = tmp_path / "export" / "market_cache.sqlite"
        out = cache.export_clean_snapshot(snap_path)
        assert out == snap_path
        assert snap_path.exists()
        assert not Path(f"{snap_path}-wal").exists()
        assert not Path(f"{snap_path}-shm").exists()
    finally:
        reader_conn.close()

    # Copy snapshot to an isolated dir (no sidecars possible) and verify full data + DELETE journal mode
    isolated = tmp_path / "isolated" / "restored.sqlite"
    isolated.parent.mkdir(parents=True, exist_ok=True)
    isolated.write_bytes(snap_path.read_bytes())

    verify_conn = sqlite3.connect(str(isolated))
    try:
        mode = verify_conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "delete"
        integrity = verify_conn.execute("PRAGMA integrity_check;").fetchone()[0]
        assert integrity == "ok"
    finally:
        verify_conn.close()

    restored_cache = MarketCache(isolated)
    df = restored_cache.get_stock_daily()
    assert len(df) == 2
    assert set(df["code"]) == {"2330", "0050"}
    assert set(df["trade_date"]) == {"2026-12-30", "2026-12-31"}


# ---------------------------------------------------------------------------
# 2. TwseClient tests (classification, ROC date, quotes, TAIEX, punish, WAF retry)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("2330", "STOCK"),
        ("1101", "STOCK"),
        ("9802", "STOCK"),
        ("9958", "STOCK"),
        ("0050", "ETF"),
        ("006208", "ETF"),
        ("00631L", "ETF"),
        ("00878", "ETF"),
        ("00919", "ETF"),
        ("00400A", "ETF"),
        ("020001", None),  # ETN
        ("01001T", None),  # REIT
        ("9103", None),    # 4-digit TDR (美德醫療-DR)
        ("9105", None),    # 4-digit TDR (泰金寶-DR)
        ("9110", None),    # 4-digit TDR (越南控-DR)
        ("9136", None),    # 4-digit TDR (巨騰-DR)
        ("911608", None),  # 6-digit TDR
        ("2881A", None),   # Preferred share
        ("054455", None),  # Warrant
        ("030001", None),  # Warrant
        ("", None),
        ("ABC", None),
    ],
)
def test_classify_twse_code(code: str, expected: str | None) -> None:
    assert classify_twse_code(code) == expected


def test_parse_roc_date() -> None:
    assert parse_roc_date("115/12/31") == "2026-12-31"
    assert parse_roc_date("116/01/05") == "2027-01-05"
    assert parse_roc_date("115/1/5") == "2026-01-05"
    assert parse_roc_date(" 115 / 02 / 09 ") == "2026-02-09"
    assert parse_roc_date("2026-12-31") == "2026-12-31"
    with pytest.raises(ValueError):
        parse_roc_date("not-a-date")


def _mock_response(payload: dict[str, Any] | str, status_code: int = 200, content_type: str = "application/json") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {"Content-Type": content_type}
    if isinstance(payload, str):
        resp.text = payload
        resp.json.side_effect = ValueError("not json")
    else:
        resp.text = json.dumps(payload)
        resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def test_twse_fetch_daily_quotes_filters_and_retries_waf() -> None:
    session = MagicMock()
    waf_resp = _mock_response("<html><body>WAF Blocked</body></html>", content_type="text/html")
    ok_payload = {
        "stat": "OK",
        "tables": [
            {"fields": ["指數", "收盤指數"], "data": [["發行量加權股價指數", "38,835.27"]]},
            {
                "fields": ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
                "data": [
                    ["2330", "台積電", "17,062,000", "50,000", "36,694,180,000", "2,140.00", "2,165.00", "2,135.00", "2,150.00"],
                    ["0050", "元大台灣50", "51,299,000", "40,000", "4,654,307,200", "90.30", "91.35", "89.95", "90.90"],
                    ["054455", "聯電統一61購06", "100,000", "50", "200,000", "2.00", "2.10", "1.90", "2.05"],
                    ["2881A", "富邦特", "50,000", "20", "3,000,000", "60.00", "60.50", "59.80", "60.20"],
                    ["2498", "宏達電", "0", "0", "0", "--", "--", "--", "--"],
                ],
            },
        ],
    }
    session.get.side_effect = [waf_resp, _mock_response(ok_payload)]

    client = TwseClient(sleep_sec=0.0, backoff_sec=0.0, max_retries=3, session=session)
    df = client.fetch_daily_quotes("2026-12-31")
    assert df is not None
    assert len(df) == 2
    assert list(df["code"]) == ["2330", "0050"]
    assert list(df["asset_type"]) == ["STOCK", "ETF"]
    assert df.loc[df["code"] == "2330", "volume"].iloc[0] == 17_062_000
    assert df.loc[df["code"] == "2330", "amount"].iloc[0] == pytest.approx(36_694_180_000.0)
    assert df.loc[df["code"] == "0050", "close"].iloc[0] == pytest.approx(90.90)
    assert session.get.call_count == 2


def test_twse_fetch_daily_quotes_holiday_returns_none() -> None:
    session = MagicMock()
    session.get.return_value = _mock_response({"stat": "很抱歉，沒有符合條件的資料!"})
    client = TwseClient(sleep_sec=0.0, backoff_sec=0.0, session=session)
    assert client.fetch_daily_quotes("2027-01-01") is None


def test_twse_fetch_taiex_month_and_punish() -> None:
    session = MagicMock()
    taiex_payload = {
        "stat": "OK",
        "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
        "data": [
            ["115/12/31", "38,903.94", "39,039.16", "38,490.02", "38,835.27"],
            ["115/12/30", "38,718.55", "39,122.56", "38,373.31", "39,075.91"],
        ],
    }
    punish_payload = {
        "stat": "OK",
        "fields": ["編號", "公布日期", "證券代號", "證券名稱", "累計", "處置條件", "處置起迄時間", "處置措施", "處置內容"],
        "data": [
            [1, "115/12/28", "054455", "權證", 1, "連續三次", "115/12/29～116/01/05", "第一次處置", "約每二分鐘撮合一次"],
            [2, "115/12/29", "5388", "中磊", 1, "連續三次", "115/12/30～116/01/08", "第一次處置", "以人工管制（約每五分鐘撮合一次）。"],
            [3, "115/12/30", "0050", "元大台灣50", 2, "連續五次", "115/12/31~116/01/12", "第二次處置", "約每20分鐘撮合一次"],
        ],
    }
    session.get.side_effect = [_mock_response(taiex_payload), _mock_response(punish_payload)]

    client = TwseClient(sleep_sec=0.0, backoff_sec=0.0, session=session)
    df_t = client.fetch_taiex_month(2026, 12)
    assert list(df_t["trade_date"]) == ["2026-12-30", "2026-12-31"]
    assert df_t.iloc[1]["close"] == pytest.approx(38835.27)

    punish_recs = client.fetch_twse_punish()
    assert len(punish_recs) == 2
    assert punish_recs[0] == DispositionRecord(
        code="5388",
        start_date="2026-12-30",
        end_date="2027-01-08",
        interval_desc="約每五分鐘撮合一次",
        announced_date="2026-12-29",
        source="TWSE",
    )
    assert punish_recs[1].code == "0050"
    assert punish_recs[1].start_date == "2026-12-31"
    assert punish_recs[1].end_date == "2027-01-12"
    assert punish_recs[1].interval_desc == "約每20分鐘撮合一次"


# ---------------------------------------------------------------------------
# 3. ShioajiMarketClient tests (mocked API, batching, quota guard, kbars 12:30)
# ---------------------------------------------------------------------------


def _make_fake_shioaji_api(remaining_mb: float = 450.0) -> MagicMock:
    api = MagicMock()
    api.usage.return_value = SimpleNamespace(
        bytes=int(12.5 * 1024 * 1024),
        remaining_bytes=int(remaining_mb * 1024 * 1024),
    )

    c_2330 = SimpleNamespace(
        code="2330", name="台積電", exchange="TSE", reference=2175.0, limit_up=2390.0, limit_down=1960.0
    )
    c_0050 = SimpleNamespace(
        code="0050", name="元大台灣50", exchange="TSE", reference=91.5, limit_up=100.65, limit_down=82.35
    )
    c_warrant = SimpleNamespace(
        code="054455", name="權證", exchange="TSE", reference=2.0, limit_up=2.2, limit_down=1.8
    )
    c_otc = SimpleNamespace(
        code="8069", name="元太", exchange="OTC", reference=250.0, limit_up=275.0, limit_down=225.0
    )
    c_taiex = SimpleNamespace(code="IX0001", name="加權指數", exchange="TSE")

    tse_stocks = {"2330": c_2330, "0050": c_0050, "054455": c_warrant, "8069": c_otc}
    api.Contracts = SimpleNamespace(
        Stocks=SimpleNamespace(TSE=tse_stocks),
        Indexs=SimpleNamespace(TSE={"IX0001": c_taiex}),
    )
    api.contracts = None

    def _snapshots(contracts_list: list[Any]) -> list[Any]:
        out = []
        for c in contracts_list:
            if c.code == "IX0001":
                out.append(
                    SimpleNamespace(
                        code="IX0001", open=38900.0, high=39040.0, low=38490.0, close=38835.27,
                        total_volume=7_921_614, total_amount=535_659_630_650, change_rate=-0.62,
                        change_type=SimpleNamespace(value="Down"), ts=1798723980000000000,
                    )
                )
            else:
                out.append(
                    SimpleNamespace(
                        code=c.code, open=100.0, high=105.0, low=98.0, close=102.5,
                        total_volume=1200, total_amount=123_000_000, change_rate=2.5,
                        change_type=SimpleNamespace(value="Up"), ts=1798727400000000000,
                    )
                )
        return out

    api.snapshots.side_effect = _snapshots
    api.punish.return_value = SimpleNamespace(
        code=["5388", "054455"],
        start_date=[dt.date(2026, 12, 30), dt.date(2026, 12, 29)],
        end_date=[dt.date(2027, 1, 8), dt.date(2027, 1, 5)],
        interval=["5分鐘", "2分鐘"],
        description=["處置", "處置"],
        announced_date=[dt.date(2026, 12, 29), dt.date(2026, 12, 28)],
    )
    return api


def test_shioaji_client_contracts_snapshots_quota_and_punish() -> None:
    fake_api = _make_fake_shioaji_api(remaining_mb=450.0)
    with ShioajiMarketClient("SECRET_API_KEY_123", "SECRET_KEY_456", simulation=True, api=fake_api) as client:
        # Must never expose secrets in repr
        assert "SECRET_API_KEY_123" not in repr(client)
        assert "SECRET_KEY_456" not in repr(client)
        fake_api.activate_ca.assert_not_called()

        used_mb, rem_mb = client.get_usage()
        assert used_mb == pytest.approx(12.5)
        assert rem_mb == pytest.approx(450.0)

        contracts = client.get_twse_contracts()
        assert set(contracts.keys()) == {"2330", "0050"}
        assert contracts["2330"]["limit_up"] == pytest.approx(2390.0)
        assert contracts["0050"]["asset_type"] == "ETF"

        snaps = client.get_snapshots(["2330", "0050"])
        assert snaps["2330"]["close"] == pytest.approx(102.5)
        assert snaps["2330"]["change_type"] == "Up"

        taiex = client.get_taiex_snapshot()
        assert taiex is not None and taiex["close"] == pytest.approx(38835.27)

        disps = client.get_disposition_stocks()
        assert len(disps) == 1
        assert disps[0].code == "5388"
        assert disps[0].source == "SHIOAJI"

    fake_api.logout.assert_called_once()


def test_shioaji_client_quota_guard_and_500_batching() -> None:
    # Low quota must block snapshot batching
    low_api = _make_fake_shioaji_api(remaining_mb=20.0)
    with ShioajiMarketClient("k", "s", api=low_api) as client:
        with pytest.raises(RuntimeError, match="quota"):
            client.get_snapshots(["2330"])

    # >500 codes must split into 500 + remainder batches
    batch_api = _make_fake_shioaji_api(remaining_mb=400.0)
    many_codes = [f"{1000 + i}" for i in range(620)]
    batch_api.Contracts = SimpleNamespace(
        Stocks=SimpleNamespace(
            TSE={c: SimpleNamespace(code=c, name=c, exchange="TSE", reference=10.0, limit_up=11.0, limit_down=9.0) for c in many_codes}
        ),
        Indexs=SimpleNamespace(TSE={}),
    )
    with ShioajiMarketClient("k", "s", api=batch_api) as client:
        res = client.get_snapshots(many_codes)
    assert len(res) == 620
    assert batch_api.snapshots.call_count == 2
    assert len(batch_api.snapshots.call_args_list[0].args[0]) == 500
    assert len(batch_api.snapshots.call_args_list[1].args[0]) == 120


def test_shioaji_client_kbars_1230_taipei_naive_and_utc() -> None:
    fake_api = _make_fake_shioaji_api()

    # Case 1: Shioaji Taiwan native naive Taipei epoch ns (09:05, 11:15, 12:30, 12:31, 13:30)
    ts_tst = [
        int(pd.Timestamp("2026-12-31 09:05:00").value),
        int(pd.Timestamp("2026-12-31 11:15:00").value),
        int(pd.Timestamp("2026-12-31 12:30:00").value),
        int(pd.Timestamp("2026-12-31 12:31:00").value),
        int(pd.Timestamp("2026-12-31 13:30:00").value),
    ]
    fake_api.kbars.return_value = SimpleNamespace(
        ts=ts_tst,
        Close=[2145.0, 2150.0, 2155.0, 2160.0, 2120.0],
        Low=[2140.0, 2135.0, 2152.0, 2110.0, 2100.0],  # 2110 & 2100 are AFTER 12:30 -> must be ignored!
    )

    with ShioajiMarketClient("k", "s", api=fake_api) as client:
        price_1230, low_1230 = client.get_price_at_1230_from_kbars("2330", "2026-12-31")
        assert price_1230 == pytest.approx(2155.0)
        assert low_1230 == pytest.approx(2135.0)

        # Case 2: Defensive UTC timestamps (01:05..05:30 UTC == 09:05..13:30 TST)
        ts_utc = [int((pd.Timestamp(t) - pd.Timedelta(hours=8)).value) for t in ts_tst]
        fake_api.kbars.return_value = SimpleNamespace(
            ts=ts_utc,
            Close=[2145.0, 2150.0, 2155.0, 2160.0, 2120.0],
            Low=[2140.0, 2135.0, 2152.0, 2110.0, 2100.0],
        )
        price_utc, low_utc = client.get_price_at_1230_from_kbars("2330", "2026-12-31")
        assert price_utc == pytest.approx(2155.0)
        assert low_utc == pytest.approx(2135.0)


# ---------------------------------------------------------------------------
# 4. DriveSync tests (monthly folder routing, in-place update, SQLite sync/restore)
# ---------------------------------------------------------------------------


def test_drive_sync_ensure_monthly_folders_creates_missing_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folders_json = tmp_path / "config" / "drive_folders.json"
    local_state = tmp_path / "config" / "local_state.json"

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:3] == ["readonly", "ls"]:
            existing = [
                {"id": "FOLDER_1", "name": "1月", "mimeType": "application/vnd.google-apps.folder"},
                {"id": "FOLDER_12", "name": "12月", "mimeType": "application/vnd.google-apps.folder"},
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(existing), stderr="")
        if cmd[1:3] == ["mutate", "mkdir"]:
            name = cmd[3]
            month_num = name.replace("月", "")
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"id": f"CREATED_{month_num}"}), stderr=""
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ds = DriveSync("ROOT_FOLDER", folders_json, local_state)
    mapping = ds.ensure_monthly_folders()

    assert len(mapping) == 12
    assert mapping["1"] == "FOLDER_1"
    assert mapping["12"] == "FOLDER_12"
    assert mapping["2"] == "CREATED_2"
    assert mapping["11"] == "CREATED_11"
    # 1 ls + 10 mkdirs
    assert len(calls) == 11
    assert json.loads(folders_json.read_text(encoding="utf-8")) == mapping

    # Second call uses cached JSON with zero subprocess calls
    calls.clear()
    assert ds.ensure_monthly_folders() == mapping
    assert calls == []


def test_drive_sync_upload_monthly_excel_new_and_inplace_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folders_json = tmp_path / "drive_folders.json"
    folders_json.write_text(
        json.dumps({str(m): f"MONTH_FOLDER_{m}" for m in range(1, 13)}),
        encoding="utf-8",
    )
    local_state = tmp_path / "local_state.json"
    xlsx_file = tmp_path / "momentum_screener_20261231.xlsx"
    xlsx_file.write_bytes(b"PK\x03\x04fake-xlsx-content")

    folder_12_files: list[dict[str, str]] = []
    recorded_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        if cmd[1:3] == ["readonly", "ls"]:
            assert cmd[3] == "MONTH_FOLDER_12"
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(folder_12_files), stderr="")
        if cmd[1:3] == ["mutate", "upload"]:
            assert "--parent" in cmd and "MONTH_FOLDER_12" in cmd
            folder_12_files.append(
                {
                    "id": "XLSX_FILE_ID_001",
                    "name": xlsx_file.name,
                    "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                }
            )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"id": "XLSX_FILE_ID_001", "webViewLink": "https://drive.google.com/file/d/XLSX_FILE_ID_001/view"}),
                stderr="",
            )
        if cmd[1:3] == ["mutate", "update"]:
            assert cmd[3] == "XLSX_FILE_ID_001"
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"id": "XLSX_FILE_ID_001"}),
                stderr="",
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ds = DriveSync("ROOT_ID", folders_json, local_state)

    # First upload -> creates new file inside 12月
    res1 = ds.upload_monthly_excel(xlsx_file, "2026-12-31")
    assert res1 == {
        "file_id": "XLSX_FILE_ID_001",
        "folder_name": "12月",
        "file_name": "momentum_screener_20261231.xlsx",
        "url": "https://drive.google.com/file/d/XLSX_FILE_ID_001/view",
    }
    assert any(c[1:3] == ["mutate", "upload"] for c in recorded_cmds)

    # Second upload same day -> must update in-place via `gdrive mutate update`
    recorded_cmds.clear()
    res2 = ds.upload_monthly_excel(xlsx_file, "2026-12-31")
    assert res2["file_id"] == "XLSX_FILE_ID_001"
    assert res2["folder_name"] == "12月"
    assert any(c[1:3] == ["mutate", "update"] for c in recorded_cmds)
    assert not any(c[1:3] == ["mutate", "upload"] for c in recorded_cmds)


def test_drive_sync_sqlite_upload_update_and_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "market_cache.sqlite"
    cache = MarketCache(db_path)
    cache.init_schema()
    cache.upsert_stock_daily(_make_stock_df("2026-12-31", "2330", close=2150.0))

    folders_json = tmp_path / "drive_folders.json"
    local_state = tmp_path / "local_state.json"
    remote_blob: dict[str, bytes] = {}
    cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(cmd)
        if cmd[1:3] == ["readonly", "ls"]:
            if "DB_ID_1" in remote_blob:
                items = [{"id": "DB_ID_1", "name": "market_cache.sqlite", "mimeType": "application/x-sqlite3"}]
            else:
                items = []
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(items), stderr="")
        if cmd[1:3] == ["mutate", "upload"]:
            snap_file = Path(cmd[3])
            assert snap_file.exists()
            remote_blob["DB_ID_1"] = snap_file.read_bytes()
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": "DB_ID_1"}), stderr="")
        if cmd[1:3] == ["mutate", "update"]:
            snap_file = Path(cmd[4])
            remote_blob[cmd[3]] = snap_file.read_bytes()
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": cmd[3]}), stderr="")
        if cmd[1:3] == ["readonly", "download"]:
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_bytes(remote_blob[cmd[3]])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ds = DriveSync("ROOT_ID", folders_json, local_state)

    # First sync -> uploads new SQLite & saves file_id in local_state.json
    file_id_1 = ds.sync_sqlite_to_drive(cache)
    assert file_id_1 == "DB_ID_1"
    assert json.loads(local_state.read_text(encoding="utf-8"))["gdrive_db_file_id"] == "DB_ID_1"

    # Second sync -> updates in-place (no ls, uses saved file_id)
    cmds.clear()
    cache.upsert_stock_daily(_make_stock_df("2026-12-31", "0050", "元大台灣50", "ETF", close=90.9))
    file_id_2 = ds.sync_sqlite_to_drive(cache)
    assert file_id_2 == "DB_ID_1"
    assert len(cmds) == 1 and cmds[0][1:3] == ["mutate", "update"]

    # Restore to fresh path on a fresh machine (empty local_state)
    fresh_state = tmp_path / "fresh_state.json"
    ds_fresh = DriveSync("ROOT_ID", folders_json, fresh_state)
    restored_path = tmp_path / "restored" / "market_cache.sqlite"
    assert ds_fresh.restore_sqlite_from_drive(restored_path) is True

    restored_cache = MarketCache(restored_path)
    df = restored_cache.get_stock_daily()
    assert set(df["code"]) == {"2330", "0050"}


# ---------------------------------------------------------------------------
# 5. MarketDataManager tests (backfill, postmarket sync, 12:30 checks & kbars backfill)
# ---------------------------------------------------------------------------


def test_manager_backfill_incremental_and_postmarket_sync(tmp_path: Path) -> None:
    cache = MarketCache(tmp_path / "mgr.sqlite")
    twse = MagicMock(spec=TwseClient)
    sj = MagicMock(spec=ShioajiMarketClient)

    # Mock 5 trading days: Dec 25, 28, 29, 30, 31 (Dec 26-27 weekend)
    valid_days = {"2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"}

    def fake_quotes(d: str) -> pd.DataFrame | None:
        if d not in valid_days:
            return None
        return _make_stock_df(d, "2330", "台積電", "STOCK", close=2150.0)

    twse.fetch_daily_quotes.side_effect = fake_quotes
    twse.fetch_taiex_month.return_value = pd.DataFrame(
        [
            {"trade_date": d, "open": 38800.0, "high": 39000.0, "low": 38500.0, "close": 38835.27}
            for d in sorted(valid_days)
        ]
    )
    twse.fetch_twse_punish.return_value = [
        DispositionRecord("5388", "2026-12-30", "2027-01-08", "約每五分鐘撮合一次", "2026-12-29", "TWSE")
    ]
    sj.get_twse_contracts.return_value = {
        "2330": {"name": "台積電", "asset_type": "STOCK", "reference": 2175.0, "limit_up": 2390.0, "limit_down": 1960.0}
    }
    sj.get_disposition_stocks.return_value = []

    mgr = MarketDataManager(cache=cache, twse_client=twse, shioaji_client=sj)
    summary1 = mgr.backfill_history(target_date="2026-12-31", stock_trading_days=5, taiex_months=1)
    assert summary1["stock_days_fetched"] == 5
    assert summary1["total_stock_dates"] == 5
    assert summary1["limits_updated"] >= 1
    assert cache.get_meta("last_stock_date") == "2026-12-31"

    # Re-running backfill on same target_date must fetch 0 stock days & 0 taiex months!
    twse.fetch_daily_quotes.reset_mock()
    twse.fetch_taiex_month.reset_mock()
    summary2 = mgr.backfill_history(target_date="2026-12-31", stock_trading_days=5, taiex_months=1)
    assert summary2["stock_days_fetched"] == 0
    assert summary2["taiex_months_fetched"] == 0
    twse.fetch_daily_quotes.assert_not_called()
    twse.fetch_taiex_month.assert_not_called()


def test_manager_intraday_1230_checks_and_postmarket_kbars_backfill(tmp_path: Path) -> None:
    cache = MarketCache(tmp_path / "checks.sqlite")
    cache.init_schema()

    # Seed 10 prior trading days for 2330 (closes = 100.0 each -> prev MA10 = 100.0) and 2317 (closes = 200.0)
    prior_dates = [f"2026-12-{day:02d}" for day in range(1, 11)]
    rows = []
    for d in prior_dates:
        rows.append(_make_stock_df(d, "2330", "台積電", "STOCK", close=100.0))
        rows.append(_make_stock_df(d, "2317", "鴻海", "STOCK", close=200.0))
    cache.upsert_stock_daily(pd.concat(rows, ignore_index=True))

    # 2317 is under disposition on 2026-12-15
    cache.upsert_dispositions(
        [DispositionRecord("2317", "2026-12-10", "2026-12-20", "5m", "2026-12-09", "TWSE")]
    )

    sj = MagicMock(spec=ShioajiMarketClient)
    sj.get_disposition_stocks.return_value = []
    # 2330: price_1230 = 95.0 (< ma10_live = (9*100 + 95)/10 = 99.5) -> breaks MA10!
    #       intraday_low = 84.0 (<= entry_cost 100 * 0.85 = 85.0) -> triggers hard stop!
    sj.get_snapshots.return_value = {
        "2330": {"open": 92.0, "high": 96.0, "low": 84.0, "close": 95.0}
    }

    h_2330 = Holding(code="2330", entry_date="2026-12-01", entry_cost=100.0)
    h_2317 = Holding(code="2317", entry_date="2026-12-01", entry_cost=200.0)
    cfg = StrategyConfig()

    mgr = MarketDataManager(cache=cache, twse_client=MagicMock(spec=TwseClient), shioaji_client=sj, strategy_config=cfg)

    # 12:30 check only runs for h_2330 (simulate h_2317 added later or missed at 12:30)
    checks = mgr.fetch_intraday_1230_checks("2026-12-15", [h_2330], cfg)
    assert len(checks) == 1
    c = checks[0]
    assert c.code == "2330"
    assert c.price_1230 == pytest.approx(95.0)
    assert c.ma10_prev == pytest.approx(100.0)
    assert c.ma10_live == pytest.approx(99.5)
    assert c.triggered_ma10_break is True
    assert c.triggered_hard_stop is True
    assert c.is_disposition is False
    assert c.source == "SNAPSHOT_1230"

    # At 21:00 postmarket, ensure_1230_checks_for_postmarket keeps 2330's SNAPSHOT_1230
    # and backfills missing 2317 via Shioaji 1-min kbars!
    sj.get_price_at_1230_from_kbars.return_value = (190.0, 188.0)
    all_checks = mgr.ensure_1230_checks_for_postmarket("2026-12-15", [h_2330, h_2317], cfg)
    assert set(all_checks.keys()) == {"2330", "2317"}
    assert all_checks["2330"].source == "SNAPSHOT_1230"
    sj.get_price_at_1230_from_kbars.assert_called_once_with(code="2317", trade_date="2026-12-15")

    c2 = all_checks["2317"]
    assert c2.source == "KBARS_BACKFILL"
    assert c2.price_1230 == pytest.approx(190.0)
    assert c2.intraday_low == pytest.approx(188.0)
    assert c2.ma10_live == pytest.approx(199.0)
    assert c2.triggered_ma10_break is True
    assert c2.triggered_hard_stop is False  # 188 > 200 * 0.85 = 170
    assert c2.is_disposition is True

    # Verify both checks persisted in SQLite
    persisted = cache.get_intraday_1230_checks("2026-12-15")
    assert set(persisted.keys()) == {"2330", "2317"}
    assert persisted["2317"].source == "KBARS_BACKFILL"


def test_shioaji_v181_contracts_api_list_and_info_fallback() -> None:
    """Verify fallback to v1.8.1 api.contracts.list('STK') + api.contracts.info() when Contracts is absent."""
    api = MagicMock()
    api.Contracts = None
    stub_2330 = SimpleNamespace(code="2330", exchange="TSE")
    stub_otc = SimpleNamespace(code="8069", exchange="OTC")
    full_2330 = SimpleNamespace(
        code="2330", name="台積電", exchange="TSE", reference=2175.0, limit_up=2390.0, limit_down=1960.0
    )

    contracts_api = MagicMock()
    contracts_api.list.return_value = [stub_2330, stub_otc]
    contracts_api.get.side_effect = lambda code: stub_2330 if code == "2330" else None
    contracts_api.info.side_effect = lambda c: full_2330 if c.code == "2330" else c
    api.contracts = contracts_api

    with ShioajiMarketClient("k", "s", api=api) as client:
        twse = client.get_twse_contracts()
        assert list(twse.keys()) == ["2330"]
        assert twse["2330"]["name"] == "台積電"
        assert twse["2330"]["limit_up"] == pytest.approx(2390.0)


def test_drive_sync_restore_returns_false_when_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[1:3] == ["readonly", "ls"]
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ds = DriveSync("ROOT_ID", tmp_path / "folders.json", tmp_path / "local.json")
    dest = tmp_path / "missing.sqlite"
    assert ds.restore_sqlite_from_drive(dest) is False
    assert not dest.exists()


def test_manager_sync_postmarket_day(tmp_path: Path) -> None:
    cache = MarketCache(tmp_path / "postmarket.sqlite")
    twse = MagicMock(spec=TwseClient)
    sj = MagicMock(spec=ShioajiMarketClient)

    twse.fetch_daily_quotes.return_value = _make_stock_df("2026-12-31", "2330", "台積電", "STOCK", close=2150.0)
    twse.fetch_taiex_month.return_value = pd.DataFrame(
        [
            {"trade_date": "2026-12-31", "open": 38903.94, "high": 39039.16, "low": 38490.02, "close": 38835.27},
            {"trade_date": "2027-01-04", "open": 38900.0, "high": 39100.0, "low": 38800.0, "close": 39000.0},
        ]
    )
    twse.fetch_twse_punish.return_value = [
        DispositionRecord("5388", "2026-12-30", "2027-01-08", "約每五分鐘撮合一次", "2026-12-29", "TWSE")
    ]
    sj.get_twse_contracts.return_value = {
        "2330": {"name": "台積電", "asset_type": "STOCK", "reference": 2175.0, "limit_up": 2390.0, "limit_down": 1960.0}
    }
    sj.get_disposition_stocks.return_value = []

    mgr = MarketDataManager(cache=cache, twse_client=twse, shioaji_client=sj)
    res = mgr.sync_postmarket_day("2026-12-31")
    assert res["trade_date"] == "2026-12-31"
    assert res["stock_rows"] == 1
    assert res["taiex_rows"] == 1  # Future 2027-01-04 filtered out
    assert res["limits_updated"] == 1
    assert res["dispositions_upserted"] == 1
    assert cache.get_meta("last_postmarket_sync_date") == "2026-12-31"
    row = cache.get_stock_daily(codes=["2330"]).iloc[0]
    assert row["limit_up"] == pytest.approx(2390.0)
    assert row["limit_down"] == pytest.approx(1960.0)


def test_drive_sync_retries_transient_rate_limit_and_5xx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    slept: list[float] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Error 403: RATE_LIMIT_EXCEEDED (userRateLimitExceeded)"
            )
        if attempts == 2:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="googleapi: Error 403: Quota exceeded for quota metric"
            )
        if attempts == 3:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="HTTP 503 Service Unavailable"
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ds = DriveSync(
        "ROOT_ID",
        tmp_path / "folders.json",
        tmp_path / "local.json",
        max_retries=5,
        retry_backoff_sec=0.5,
        max_backoff_sec=5.0,
        sleep_fn=slept.append,
    )
    items = ds._list_folder("ROOT_ID")
    assert items == []
    assert attempts == 4
    assert slept == [0.5, 1.0, 2.0]


def test_drive_sync_does_not_retry_non_transient_error_and_stops_at_max_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Non-transient error (404) must fail on attempt 1 without sleeping
    calls_404 = 0
    slept_404: list[float] = []

    def fake_run_404(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls_404
        calls_404 += 1
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error 404: File not found")

    monkeypatch.setattr(subprocess, "run", fake_run_404)
    ds_404 = DriveSync(
        "ROOT_ID",
        tmp_path / "folders.json",
        tmp_path / "local.json",
        max_retries=4,
        retry_backoff_sec=1.0,
        sleep_fn=slept_404.append,
    )
    with pytest.raises(RuntimeError, match="404"):
        ds_404._list_folder("ROOT_ID")
    assert calls_404 == 1
    assert slept_404 == []

    # 2. Persistent transient 429 error must exhaust max_retries and raise RuntimeError
    calls_429 = 0
    slept_429: list[float] = []

    def fake_run_429(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls_429
        calls_429 += 1
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 429 Too Many Requests: rateLimitExceeded")

    monkeypatch.setattr(subprocess, "run", fake_run_429)
    ds_429 = DriveSync(
        "ROOT_ID",
        tmp_path / "folders.json",
        tmp_path / "local.json",
        max_retries=3,
        retry_backoff_sec=0.25,
        sleep_fn=slept_429.append,
    )
    with pytest.raises(RuntimeError, match="429"):
        ds_429._list_folder("ROOT_ID")
    assert calls_429 == 3
    assert slept_429 == [0.25, 0.5]


