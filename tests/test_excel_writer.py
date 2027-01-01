"""Unit tests for post-market Excel report generation and Google Sheets synchronization."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from openpyxl import load_workbook

from momentum.models import (
    Holding,
    HoldingExitResult,
    MarketRegimeDay,
    RunReport,
    ScreenerCandidate,
)
from momentum.output.excel_writer import (
    EXCEL_SHEET_NAMES,
    EXIT_CHECK_HEADERS,
    HOLDINGS_HEADERS,
    OVERVIEW_HEADERS,
    OVERVIEW_HISTORY_HEADERS,
    OVERVIEW_SECTION_TITLE,
    SCREENER_ALL_HEADERS,
    STRATEGY_SCREENER_HEADERS,
    write_postmarket_excel,
)
from momentum.output.gsheets_sync import (
    ALL_SHEET_NAMES,
    HISTORY_HEADERS,
    SPREADSHEET_TITLE,
    GoogleSheetsSync,
)


def _make_regime_day(
    trade_date: str = "2026-12-31",
    *,
    s2_allow: bool = True,
    s3_allow: bool = True,
    s3_state_code: str = "GREEN_NORMAL",
    s3_light: str = "🟢 常態開燈",
    s3_event: str = "",
    ma1200: float | None = 18500.0,
) -> MarketRegimeDay:
    return MarketRegimeDay(
        trade_date=trade_date,
        open=22950.0,
        high=23120.5,
        low=22880.0,
        close=23080.25,
        daily_return=0.0085,
        ma60=22500.0 if s2_allow else 23500.0,
        ma120=22100.0,
        ma240=21200.0,
        ma480=20100.0,
        ma720=19200.0,
        ma1200=ma1200,
        s1_light="🟢 常態開燈",
        s1_allow_entry=True,
        s2_light="🟢 允許開新倉" if s2_allow else "🔴 禁止開新倉",
        s2_allow_entry=s2_allow,
        s3_light=s3_light,
        s3_allow_entry=s3_allow,
        s3_state_code=s3_state_code,
        s3_unlock_ma=120 if s3_state_code == "YELLOW_UNLOCKED" else None,
        s3_next_unlock_min_ma=120 if s3_state_code == "RED_STOPPED" else None,
        s3_overhead_ma=60 if s3_state_code == "YELLOW_UNLOCKED" else None,
        s3_overhead_fail_streak=1 if s3_state_code == "YELLOW_UNLOCKED" else 0,
        s3_event=s3_event,
    )


def _make_sample_candidates(
    *,
    s2_allow: bool = True,
    s3_allow: bool = True,
) -> list[ScreenerCandidate]:
    # Intentionally unsorted by RS score to confirm excel_writer sorts RS descending
    return [
        ScreenerCandidate(
            rank=2,
            code="0050",
            name="元大台灣50",
            asset_type="ETF",
            s1_allow=True,
            s2_allow=s2_allow,
            s3_allow=s3_allow,
            trigger_type="條件B",
            trigger_detail="突破60MA｜漲幅+2.85%｜量比1.62x",
            rs_score=0.8123,
            rank_20d=0.8200,
            rank_60d=0.8008,
            ret_20d=0.1125,
            ret_60d=0.1840,
            close=195.50,
            daily_return=0.0285,
            avg_amount_5d_wan=152340.50,
            volume_lots=18420.0,
            ma_vol20_lots=11370.0,
            vol_ratio=1.62,
            ma20=182.10,
            dist_ma20=0.0736,
            dist_low20=0.1102,
            ratio_high60=0.9850,
            ma60=194.20,
            ma240=176.80,
            limit_up_warning="",
            disposition_status="正常",
        ),
        ScreenerCandidate(
            rank=1,
            code="2330",
            name="台積電",
            asset_type="STOCK",
            s1_allow=True,
            s2_allow=s2_allow,
            s3_allow=s3_allow,
            trigger_type="條件A",
            trigger_detail="近60日新高｜距20MA+13.5%｜漲幅+9.90%｜量比2.15x",
            rs_score=0.9542,
            rank_20d=0.9600,
            rank_60d=0.9455,
            ret_20d=0.2240,
            ret_60d=0.3810,
            close=1085.00,
            daily_return=0.0990,
            avg_amount_5d_wan=4850000.00,
            volume_lots=62000.0,
            ma_vol20_lots=28837.0,
            vol_ratio=2.15,
            ma20=955.90,
            dist_ma20=0.1351,
            dist_low20=0.1812,
            ratio_high60=1.0000,
            ma60=912.30,
            ma240=810.50,
            limit_up_warning="⚠️ 漲停（明日留意一字鎖）",
            disposition_status="正常",
        ),
    ]


def _make_sample_holdings() -> list[Holding]:
    return [
        Holding(
            code="0050",
            entry_date="2026-12-10",
            entry_cost=180.0,
            peak_close=198.0,
            lots=5.0,
            note="核心ETF部位",
        ),
        Holding(
            code="2454",
            entry_date="2026-12-18",
            entry_cost=1400.0,
            peak_close=1420.0,
            lots=1.0,
            note="測試處置豁免",
        ),
        Holding(
            code="3008",
            entry_date="2026-12-22",
            entry_cost=2600.0,
            peak_close=2620.0,
            lots=1.0,
            note="測試硬停損",
        ),
    ]


def _make_sample_exits() -> list[HoldingExitResult]:
    return [
        HoldingExitResult(
            code="0050",
            name="元大台灣50",
            entry_date="2026-12-10",
            holding_days=15,
            entry_cost=180.0,
            close_price=195.5,
            intraday_low=192.0,
            unrealized_return=0.0861,
            hard_stop_price=153.0,
            hard_stop_triggered=False,
            hard_stop_note="",
            disposition_status="正常",
            is_disposition=False,
            price_1230=194.2,
            ma10_1230=191.0,
            ma10_prev=190.2,
            cond1_1230_ma10_status="未觸發",
            cond1_triggered=False,
            prev_rsi6=64.5,
            daily_return=0.0285,
            vol_ratio=1.62,
            cond2_long_black_status="未觸發",
            cond2_triggered=False,
            peak_close=198.0,
            peak_return=0.10,
            drawdown_from_peak=-0.0126,
            cond3_drawdown_status="未觸發",
            cond3_triggered=False,
            final_action="🟢 續抱",
        ),
        HoldingExitResult(
            code="2454",
            name="聯發科",
            entry_date="2026-12-18",
            holding_days=9,
            entry_cost=1400.0,
            close_price=1360.0,
            intraday_low=1350.0,
            unrealized_return=-0.0286,
            hard_stop_price=1190.0,
            hard_stop_triggered=False,
            hard_stop_note="",
            disposition_status="處置中 (2026-12-26~2027-01-08)",
            is_disposition=True,
            price_1230=1355.0,
            ma10_1230=1380.0,
            ma10_prev=1385.0,
            cond1_1230_ma10_status="🛡️ 處置豁免暫停",
            cond1_triggered=False,
            prev_rsi6=75.0,
            daily_return=-0.045,
            vol_ratio=2.1,
            cond2_long_black_status="🛡️ 處置豁免暫停",
            cond2_triggered=False,
            peak_close=1420.0,
            peak_return=0.0143,
            drawdown_from_peak=-0.0423,
            cond3_drawdown_status="🛡️ 處置豁免暫停",
            cond3_triggered=False,
            final_action="🛡️ 處置豁免續抱(僅保留-15%硬停損)",
        ),
        HoldingExitResult(
            code="3008",
            name="大立光",
            entry_date="2026-12-22",
            holding_days=7,
            entry_cost=2600.0,
            close_price=2190.0,
            intraday_low=2180.0,
            unrealized_return=-0.1577,
            hard_stop_price=2210.0,
            hard_stop_triggered=True,
            hard_stop_note="盤中最低價觸及-15%硬停損",
            disposition_status="正常",
            is_disposition=False,
            price_1230=2200.0,
            ma10_1230=2400.0,
            ma10_prev=2420.0,
            cond1_1230_ma10_status="🟠 觸發 (12:30破10MA)",
            cond1_triggered=True,
            prev_rsi6=50.0,
            daily_return=-0.06,
            vol_ratio=1.9,
            cond2_long_black_status="未觸發",
            cond2_triggered=False,
            peak_close=2620.0,
            peak_return=0.0077,
            drawdown_from_peak=-0.1641,
            cond3_drawdown_status="未觸發",
            cond3_triggered=False,
            final_action="🔴 立即硬停損出場",
        ),
    ]


def _make_report(
    *,
    session: str = "postmarket_2100",
    s2_allow: bool = True,
    s3_allow: bool = True,
    s3_state_code: str = "GREEN_NORMAL",
    s3_light: str = "🟢 常態開燈",
) -> RunReport:
    regime = _make_regime_day(
        s2_allow=s2_allow,
        s3_allow=s3_allow,
        s3_state_code=s3_state_code,
        s3_light=s3_light,
    )
    history = [
        _make_regime_day(
            trade_date=f"2026-12-{day:02d}",
            s2_allow=s2_allow,
            s3_allow=s3_allow,
            s3_state_code=s3_state_code,
            s3_light=s3_light,
            s3_event="前日收腳解鎖生效" if day == 31 and s3_state_code == "YELLOW_UNLOCKED" else "",
        )
        for day in range(1, 26)  # 25 days -> writer should keep latest 20
    ]
    return RunReport(
        run_time_tst="2026-12-31 21:00:05",
        session=session,
        trade_date="2026-12-31",
        stock_count=1020,
        etf_count=260,
        regime_today=regime,
        regime_history_20d=history,
        candidates=_make_sample_candidates(s2_allow=s2_allow, s3_allow=s3_allow),
        holdings_input=_make_sample_holdings(),
        exit_results=_make_sample_exits(),
        shioaji_used_mb=12.45,
        shioaji_remaining_mb=487.55,
        db_sync_status="已同步 (file_id=db123)",
    )


# ---------------------------------------------------------------------------
# Excel Writer Tests
# ---------------------------------------------------------------------------


def test_excel_exact_seven_sheets_and_all_headers(tmp_path: Path) -> None:
    report = _make_report()
    out_file = tmp_path / "momentum_screener_20261231.xlsx"
    saved = write_postmarket_excel(report, out_file)
    assert saved == out_file
    assert out_file.exists()

    wb = load_workbook(out_file)
    assert tuple(wb.sheetnames) == EXCEL_SHEET_NAMES
    assert len(wb.sheetnames) == 7

    # Sheet 1: 大盤狀態總覽
    ws_ov = wb["大盤狀態總覽"]
    assert [ws_ov.cell(1, c).value for c in range(1, 4)] == OVERVIEW_HEADERS
    expected_19_items = [
        "報表產出時間",
        "資料交易日期",
        "執行時段",
        "股票池統計",
        "加權指數收盤",
        "加權指數日漲跌幅%",
        "加權指數 60MA（季線）",
        "加權指數 120MA（半年線）",
        "加權指數 240MA（年線）",
        "加權指數 480MA（2年線）",
        "加權指數 720MA（3年線）",
        "加權指數 1200MA（5年線）",
        "策略一燈號",
        "策略二燈號",
        "策略三燈號",
        "策略三狀態明細",
        "當日符合選股檔數",
        "Shioaji 流量配額",
        "SQLite 雲端同步狀態",
    ]
    assert [ws_ov.cell(r, 1).value for r in range(2, 21)] == expected_19_items
    assert ws_ov.cell(21, 1).value is None  # blank spacer row
    assert ws_ov.cell(22, 1).value == OVERVIEW_SECTION_TITLE
    assert [ws_ov.cell(23, c).value for c in range(1, 16)] == OVERVIEW_HISTORY_HEADERS
    # Latest 20 trading days (25 passed -> truncated to last 20: 2026-12-06..2026-12-25)
    hist_dates = [ws_ov.cell(r, 1).value for r in range(24, ws_ov.max_row + 1)]
    assert len(hist_dates) == 20
    assert hist_dates[0] == "2026-12-06"
    assert hist_dates[-1] == "2026-12-25"
    assert ws_ov.freeze_panes == "A2"

    # Sheet 2: 選股結果_總表 (28 columns, sorted by RS desc)
    ws_all = wb["選股結果_總表"]
    assert [ws_all.cell(1, c).value for c in range(1, 29)] == SCREENER_ALL_HEADERS
    assert ws_all.max_row == 3
    # Rank 1 must be 2330 (RS 0.9542), Rank 2 must be 0050 (RS 0.8123)
    assert ws_all.cell(2, 1).value == 1
    assert ws_all.cell(2, 2).value == "2330"
    assert ws_all.cell(3, 1).value == 2
    assert ws_all.cell(3, 2).value == "0050"
    assert isinstance(ws_all.cell(3, 2).value, str)
    assert ws_all.cell(3, 2).number_format == "@"
    assert ws_all.freeze_panes == "A2"

    # Sheets 3, 4, 5: 策略一/二/三_選股 (25 columns on row 2, merged banner row 1)
    for sheet_name in ("策略一_選股", "策略二_選股", "策略三_選股"):
        ws_s = wb[sheet_name]
        assert [ws_s.cell(2, c).value for c in range(1, 26)] == STRATEGY_SCREENER_HEADERS
        assert "A1:Y1" in {str(rng) for rng in ws_s.merged_cells.ranges}
        assert ws_s.freeze_panes == "A3"
        assert ws_s.max_row == 4  # banner + header + 2 candidates
        assert ws_s.cell(3, 2).value == "2330"
        assert ws_s.cell(4, 2).value == "0050"
        assert ws_s.cell(4, 2).number_format == "@"

    # Sheet 6: 持股清單 (6 columns, leading zero preserved)
    ws_h = wb["持股清單"]
    assert [ws_h.cell(1, c).value for c in range(1, 7)] == HOLDINGS_HEADERS
    assert ws_h.cell(2, 1).value == "0050"
    assert isinstance(ws_h.cell(2, 1).value, str)
    assert ws_h.cell(2, 1).number_format == "@"
    assert ws_h.max_row == 4

    # Sheet 7: 持股出場檢查 (24 columns)
    ws_ex = wb["持股出場檢查"]
    assert [ws_ex.cell(1, c).value for c in range(1, 25)] == EXIT_CHECK_HEADERS
    assert ws_ex.max_row == 4
    assert ws_ex.cell(2, 1).value == "0050"
    assert ws_ex.cell(2, 1).number_format == "@"
    assert "🔴" in str(ws_ex.cell(4, 24).value)
    assert "🛡️" in str(ws_ex.cell(3, 24).value)
    assert "🟢" in str(ws_ex.cell(2, 24).value)


def test_excel_red_light_leaves_strategy2_and_strategy3_empty(tmp_path: Path) -> None:
    report = _make_report(
        s2_allow=False,
        s3_allow=False,
        s3_state_code="RED_STOPPED",
        s3_light="🔴 禁止開新倉",
    )
    out_file = tmp_path / "red_light.xlsx"
    write_postmarket_excel(report, out_file)

    wb = load_workbook(out_file)
    # Strategy 1 still lists candidates (no market filter)
    ws_s1 = wb["策略一_選股"]
    assert ws_s1.max_row == 4
    assert "🟢" in str(ws_s1.cell(1, 1).value)

    # Strategy 2 & 3 MUST show red banner and ZERO candidate rows
    for sheet_name in ("策略二_選股", "策略三_選股"):
        ws = wb[sheet_name]
        assert "🔴 禁止開新倉（只出不進）" in str(ws.cell(1, 1).value)
        assert ws.cell(1, 1).fill.start_color.rgb.endswith("F8CBAD")
        assert ws.max_row == 2
        assert ws.cell(3, 1).value is None


def test_excel_strategy3_yellow_unlock_allows_candidates(tmp_path: Path) -> None:
    report = _make_report(
        s2_allow=False,
        s3_allow=True,
        s3_state_code="YELLOW_UNLOCKED",
        s3_light="🟡 反彈解鎖開燈",
    )
    out_file = tmp_path / "yellow_unlock.xlsx"
    write_postmarket_excel(report, out_file)

    wb = load_workbook(out_file)
    assert wb["策略二_選股"].max_row == 2  # Strategy 2 still red & empty
    ws_s3 = wb["策略三_選股"]
    assert ws_s3.max_row == 4  # Strategy 3 unlocked -> 2 candidates
    assert "🟡" in str(ws_s3.cell(1, 1).value)
    assert ws_s3.cell(1, 1).fill.start_color.rgb.endswith("FFF2CC")


def test_excel_sanitizes_nan_and_inf_everywhere(tmp_path: Path) -> None:
    report = _make_report()
    assert report.regime_today is not None
    report.regime_today.ma1200 = float("nan")
    report.regime_today.ma720 = float("inf")
    report.regime_history_20d[-1].ma1200 = np.nan
    report.candidates[0].ma240 = float("nan")
    report.candidates[0].vol_ratio = float("-inf")
    report.exit_results[0].prev_rsi6 = float("nan")
    report.exit_results[0].drawdown_from_peak = float("inf")
    report.shioaji_used_mb = float("nan")

    out_file = tmp_path / "sanitized.xlsx"
    write_postmarket_excel(report, out_file)

    wb = load_workbook(out_file)
    for name in wb.sheetnames:
        ws = wb[name]
        for row in ws.iter_rows(values_only=True):
            for val in row:
                if isinstance(val, float):
                    assert not math.isnan(val), f"Found NaN in sheet {name}"
                    assert not math.isinf(val), f"Found Inf in sheet {name}"
                if isinstance(val, str):
                    assert val.strip().lower() not in {"nan", "inf", "-inf"}, (
                        f"Found NaN/Inf string {val!r} in sheet {name}"
                    )


def test_excel_rejects_intraday_1230_session(tmp_path: Path) -> None:
    report = _make_report(session="intraday_1230")
    with pytest.raises(ValueError, match="intraday_1230"):
        write_postmarket_excel(report, tmp_path / "should_not_exist.xlsx")
    assert not (tmp_path / "should_not_exist.xlsx").exists()


# ---------------------------------------------------------------------------
# GoogleSheetsSync Unit Tests (mocked CLI subprocess)
# ---------------------------------------------------------------------------


def _mock_sheets_list_json() -> str:
    return json.dumps(
        [
            {
                "sheetId": idx,
                "title": title,
                "gridProperties": {"rowCount": 1000, "columnCount": 30},
            }
            for idx, title in enumerate(ALL_SHEET_NAMES)
        ]
    )


def test_gsheets_sync_intraday_and_postmarket_never_overwrite_holdings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "local_state.json"
    state_path.write_text(
        json.dumps(
            {
                "spreadsheet_id": "sheet_abc123",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sheet_abc123/edit",
                "gdrive_db_file_id": "db_keep_me",
            }
        ),
        encoding="utf-8",
    )

    captured_batches: list[list[dict[str, Any]]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gsheets", "readonly", "list-sheets"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=_mock_sheets_list_json(), stderr="")
        if cmd[:3] == ["gsheets", "readonly", "read"]:
            rng = cmd[4]
            if rng == "持股清單!A1:F1":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"values": [HOLDINGS_HEADERS]}), stderr=""
                )
            if rng == "歷史篩選紀錄!A1:K1":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"values": [HISTORY_HEADERS]}), stderr=""
                )
            if rng == "持股清單!A2:F500":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "values": [
                                ["0050", "2026/12/10", "180.5", "198", "5", "ETF測試"],
                                ["", "", "", "", "", ""],
                                ["2330", "2026-12-20", "1,020", "", "2", ""],
                            ]
                        }
                    ),
                    stderr="",
                )
        if cmd[:3] == ["gsheets", "mutate", "batch"]:
            f_idx = cmd.index("-f") + 1
            ops = json.loads(Path(cmd[f_idx]).read_text(encoding="utf-8"))
            captured_batches.append(ops)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gsheets", "mutate", "raw-batch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    sync = GoogleSheetsSync("folder_root", state_path)

    # 1. Read holdings preserves leading zeros and normalizes dates
    holdings = sync.read_holdings()
    assert len(holdings) == 2
    assert holdings[0].code == "0050"
    assert holdings[0].entry_date == "2026-12-10"
    assert holdings[0].entry_cost == 180.5
    assert holdings[0].peak_close == 198.0
    assert holdings[1].code == "2330"
    assert holdings[1].entry_cost == 1020.0
    assert holdings[1].peak_close is None

    # 2. Intraday 12:30 sync touches ONLY 持股出場檢查 and 歷史篩選紀錄
    intraday_report = _make_report(session="intraday_1230")
    intraday_report.candidates = []
    url = sync.sync_intraday_1230(intraday_report)
    assert url == "https://docs.google.com/spreadsheets/d/sheet_abc123/edit"
    intraday_ops = captured_batches[-1]
    for op in intraday_ops:
        assert "values" not in op, "Batch ops MUST use 'data', NEVER 'values'"
        assert not str(op["range"]).startswith("持股清單"), "Must NEVER touch 持股清單!"
    ranges = [op["range"] for op in intraday_ops]
    assert "持股出場檢查!A2:X500" in ranges
    assert "持股出場檢查!A1" in ranges
    assert "歷史篩選紀錄!A1" in ranges
    write_exit_op = next(op for op in intraday_ops if op["range"] == "持股出場檢查!A1")
    assert write_exit_op["value_input"] == "RAW"
    assert write_exit_op["data"][0] == EXIT_CHECK_HEADERS
    assert write_exit_op["data"][1][0] == "0050"
    append_hist_op = next(op for op in intraday_ops if op["op"] == "append")
    assert len(append_hist_op["data"][0]) == 11

    # 3. Postmarket 21:00 sync with RED light on S2 & S3
    red_report = _make_report(
        session="postmarket_2100",
        s2_allow=False,
        s3_allow=False,
        s3_state_code="RED_STOPPED",
        s3_light="🔴 禁止開新倉",
    )
    sync.sync_postmarket_2100(red_report)
    pm_ops = captured_batches[-1]
    for op in pm_ops:
        assert "values" not in op
        assert not str(op["range"]).startswith("持股清單"), "Must NEVER overwrite 持股清單!"

    s2_write = next(op for op in pm_ops if op["range"] == "策略二_選股!A1")
    assert len(s2_write["data"]) == 2  # banner + header ONLY, 0 candidates on red light!
    assert "🔴 禁止開新倉（只出不進）" in s2_write["data"][0][0]
    assert s2_write["data"][1] == STRATEGY_SCREENER_HEADERS

    s3_write = next(op for op in pm_ops if op["range"] == "策略三_選股!A1")
    assert len(s3_write["data"]) == 2

    # Ensure pre-existing Drive DB file ID key in local_state.json was preserved
    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert final_state["gdrive_db_file_id"] == "db_keep_me"
    assert final_state["spreadsheet_title"] == SPREADSHEET_TITLE


# ---------------------------------------------------------------------------
# CLI Guard & Holdings CSV Tests
# ---------------------------------------------------------------------------


def test_cli_skips_2027_holiday_with_zero_api_calls(capsys: pytest.CaptureFixture[str]) -> None:
    from momentum.cli import main

    # 2027-02-05 is Lunar New Year holiday in docs/twse_2027_trading_days.md
    exit_code = main(
        ["run", "--session", "intraday_1230", "--date", "2027-02-05", "--no-drive", "--no-sheets"]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "[SKIP]" in captured.out
    assert "2027-02-05" in captured.out


def test_cli_load_and_merge_holdings_csv_preserves_leading_zeros(tmp_path: Path) -> None:
    from momentum.cli import load_holdings_csv, merge_holdings

    csv_file = tmp_path / "holdings.csv"
    csv_file.write_text(
        "股票代號,進場日期,進場成本,歷史最高收盤價,持有張數,備註\n"
        "0050,2026/12/10,180.5,198.0,5,CSV更新\n"
        "00631L,2026-12-15,240,255,2,正二ETF\n",
        encoding="utf-8-sig",
    )
    csv_holdings = load_holdings_csv(csv_file)
    assert [h.code for h in csv_holdings] == ["0050", "00631L"]
    assert csv_holdings[0].entry_date == "2026-12-10"
    assert csv_holdings[0].entry_cost == 180.5

    sheets_holdings = [
        Holding(code="0050", entry_date="2026-12-10", entry_cost=179.0, note="舊Sheets"),
        Holding(code="2330", entry_date="2026-12-01", entry_cost=1000.0, note="保留"),
    ]
    merged = merge_holdings(sheets_holdings, csv_holdings)
    assert [h.code for h in merged] == ["0050", "2330", "00631L"]
    assert merged[0].entry_cost == 180.5
    assert merged[0].note == "CSV更新"
    assert merged[1].code == "2330"


def test_cli_parser_subcommands_exist() -> None:
    from momentum.cli import build_parser

    parser = build_parser()
    ns = parser.parse_args(
        [
            "run",
            "--session",
            "postmarket_2100",
            "--date",
            "2026-12-31",
            "--force",
            "--no-sheets",
            "--no-drive",
        ]
    )
    assert ns.command == "run"
    assert ns.session == "postmarket_2100"
    assert ns.force is True
    assert ns.no_sheets is True
    assert ns.no_drive is True

    ns_bf = parser.parse_args(["backfill", "--days", "120", "--taiex-months", "72", "--no-drive"])
    assert ns_bf.command == "backfill"
    assert ns_bf.days == 120
    assert ns_bf.taiex_months == 72

    assert parser.parse_args(["status"]).command == "status"
    assert parser.parse_args(["restore-db"]).command == "restore-db"


def test_gsheets_ensure_spreadsheet_creates_and_moves_into_root_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "local_state.json"
    calls: list[list[str]] = []
    sheet_state: list[dict[str, Any]] = [
        {"sheetId": 0, "title": "Sheet1", "gridProperties": {"rowCount": 1000, "columnCount": 26}}
    ]
    next_sid = 1

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal next_sid
        calls.append(cmd)
        if cmd[:3] == ["gdrive", "readonly", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[:3] == ["gsheets", "mutate", "create"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "spreadsheetId": "new_sheet_999",
                        "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/new_sheet_999/edit",
                    }
                ),
                stderr="",
            )
        if cmd[:3] == ["gdrive", "mutate", "mv"]:
            assert cmd[3:] == ["new_sheet_999", "root_folder_xyz"]
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gsheets", "mutate", "change-settings"]:
            assert "--locale" in cmd and "zh_TW" in cmd
            assert "--timezone" in cmd and "Asia/Taipei" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gsheets", "readonly", "list-sheets"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(sheet_state), stderr="")
        if cmd[:3] == ["gsheets", "mutate", "rename-sheet"]:
            sheet_state[0]["title"] = cmd[cmd.index("--title") + 1]
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gsheets", "mutate", "add-sheet"]:
            sheet_state.append(
                {
                    "sheetId": next_sid,
                    "title": cmd[cmd.index("--title") + 1],
                    "gridProperties": {"rowCount": 1000, "columnCount": 26},
                }
            )
            next_sid += 1
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gsheets", "readonly", "read"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"values": []}), stderr="")
        if cmd[:3] == ["gsheets", "mutate", "batch"]:
            f_idx = cmd.index("-f") + 1
            ops = json.loads(Path(cmd[f_idx]).read_text(encoding="utf-8"))
            for op in ops:
                assert "data" in op and "values" not in op
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gsheets", "mutate", "raw-batch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    sync = GoogleSheetsSync("root_folder_xyz", state_path)
    meta = sync.ensure_spreadsheet()

    assert meta["spreadsheet_id"] == "new_sheet_999"
    assert set(meta["sheet_ids"].keys()) == set(ALL_SHEET_NAMES)
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["spreadsheet_id"] == "new_sheet_999"
    assert saved["spreadsheet_url"] == "https://docs.google.com/spreadsheets/d/new_sheet_999/edit"


def test_gsheets_cli_retries_transient_rate_limit_and_5xx_then_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "local_state.json"
    sleeps: list[float] = []
    gsheets_attempts = 0
    gdrive_attempts = 0

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal gsheets_attempts, gdrive_attempts
        if cmd[0] == "gsheets":
            gsheets_attempts += 1
            if gsheets_attempts == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="googleapi: Error 403: Quota exceeded (RATE_LIMIT_EXCEEDED)",
                )
            if gsheets_attempts == 2:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="googleapi: Error 429: Too Many Requests",
                )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"values": [["0050"]]}), stderr=""
            )
        if cmd[0] == "gdrive":
            gdrive_attempts += 1
            if gdrive_attempts == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="HTTP 503 Service Unavailable: backendError",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    sync = GoogleSheetsSync(
        "root_folder_xyz",
        state_path,
        max_retries=3,
        base_backoff_sec=1.0,
        sleep_fn=sleeps.append,
    )
    rows = sync._read_range("sheet_id_1", "持股清單!A2:A2")
    assert rows == [["0050"]]
    assert gsheets_attempts == 3
    assert sleeps == [1.0, 2.0]

    sleeps.clear()
    files = sync._list_drive_folder("root_folder_xyz")
    assert files == []
    assert gdrive_attempts == 2
    assert sleeps == [1.0]


def test_gsheets_cli_does_not_retry_non_transient_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "local_state.json"
    sleeps: list[float] = []
    attempts = 0

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        attempts += 1
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="googleapi: Error 404: Requested entity was not found (id=abc500xyz)",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    sync = GoogleSheetsSync(
        "root_folder_xyz",
        state_path,
        max_retries=4,
        base_backoff_sec=1.0,
        sleep_fn=sleeps.append,
    )
    with pytest.raises(RuntimeError, match="Error 404"):
        sync._read_range("abc500xyz", "持股清單!A1:F1")
    assert attempts == 1
    assert sleeps == []


def test_gsheets_cli_raises_after_exhausting_retries_without_recreating_sheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "local_state.json"
    state_path.write_text(
        json.dumps({"spreadsheet_id": "existing_sheet_123"}),
        encoding="utf-8",
    )
    sleeps: list[float] = []
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="Error 403: userRateLimitExceeded",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    sync = GoogleSheetsSync(
        "root_folder_xyz",
        state_path,
        max_retries=2,
        base_backoff_sec=0.5,
        sleep_fn=sleeps.append,
    )
    with pytest.raises(RuntimeError, match="userRateLimitExceeded"):
        sync.ensure_spreadsheet()

    # Retried exactly 3 total attempts (initial + 2 retries) and NEVER tried to create a duplicate sheet
    assert len(seen_cmds) == 3
    assert all(cmd[:3] == ["gsheets", "readonly", "list-sheets"] for cmd in seen_cmds)
    assert sleeps == [0.5, 1.0]


def test_gsheets_sync_uses_explicit_cjk_column_pixel_widths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "local_state.json"
    state_path.write_text(
        json.dumps(
            {
                "spreadsheet_id": "sheet_fmt_1",
                "spreadsheet_url": "https://docs.google.com/spreadsheets/d/sheet_fmt_1/edit",
            }
        ),
        encoding="utf-8",
    )

    raw_requests_captured: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gsheets", "readonly", "list-sheets"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=_mock_sheets_list_json(), stderr="")
        if cmd[:3] == ["gsheets", "readonly", "read"]:
            rng = cmd[4]
            if rng == "持股清單!A1:F1":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"values": [HOLDINGS_HEADERS]}), stderr=""
                )
            if rng == "歷史篩選紀錄!A1:K1":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"values": [HISTORY_HEADERS]}), stderr=""
                )
        if cmd[:3] == ["gsheets", "mutate", "batch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gsheets", "mutate", "raw-batch"]:
            f_idx = cmd.index("-f") + 1
            payload = json.loads(Path(cmd[f_idx]).read_text(encoding="utf-8"))
            raw_requests_captured.extend(payload.get("requests", []))
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    report = _make_report()
    report.candidates[0].name = "國泰網路資安"
    report.db_sync_status = "已同步至 Google Drive (file_id=1AbCdEfGhIjKlMnOpQrStUvWxYz123456)"

    sync = GoogleSheetsSync("folder_root", state_path)
    sync.sync_postmarket_2100(report)

    # Confirm zero autoResizeDimensions requests remain
    assert not any("autoResizeDimensions" in req for req in raw_requests_captured)

    # Collect explicit column widths by (sheet_id, col_idx)
    col_widths: dict[tuple[int, int], int] = {}
    for req in raw_requests_captured:
        udp = req.get("updateDimensionProperties")
        if not udp:
            continue
        rng = udp["range"]
        if rng.get("dimension") == "COLUMNS":
            col_widths[(int(rng["sheetId"]), int(rng["startIndex"]))] = int(
                udp["properties"]["pixelSize"]
            )

    # Sheet 0: 大盤狀態總覽 (Col A項目 >= 245, Col B >= 360, Col M >= 155, Col N >= 175)
    assert col_widths[(0, 0)] >= 245
    assert col_widths[(0, 1)] >= 360
    assert col_widths[(0, 12)] >= 155
    assert col_widths[(0, 13)] >= 175

    # Sheet 1: 選股結果_總表 (Col A排名 compact <=75, Col C股票名稱 >=130, Col AA漲停警示 >=220)
    assert 60 <= col_widths[(1, 0)] <= 75
    assert col_widths[(1, 2)] >= 130
    assert col_widths[(1, 4)] >= 135
    assert col_widths[(1, 7)] >= 165
    assert col_widths[(1, 26)] >= 220

    # Sheets 2-4: 策略一/二/三_選股 — Col A must NOT be stretched by merged Row 1 banner!
    for sid in (2, 3, 4):
        assert 60 <= col_widths[(sid, 0)] <= 75
        assert col_widths[(sid, 2)] >= 130
        assert col_widths[(sid, 4)] >= 165
        assert col_widths[(sid, 23)] >= 220




