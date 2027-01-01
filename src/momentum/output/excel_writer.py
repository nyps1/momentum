"""Post-market Excel workbook generator for Taiwan Strong Stock Momentum Screener.

ONLY used for 21:00 post-market reports (12:30 intraday sessions never produce an .xlsx file).
Also exposes deterministic table-building helpers shared with GoogleSheetsSync so Excel and
Google Sheets always share identical headers, formatting rules, and red-light safety guards.
"""

from __future__ import annotations

import math
import unicodedata
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from momentum.models import (
    Holding,
    HoldingExitResult,
    MarketRegimeDay,
    RunReport,
    ScreenerCandidate,
)

# ---------------------------------------------------------------------------
# Exact worksheet names & column headers (v3/v4 approved specification)
# ---------------------------------------------------------------------------

EXCEL_SHEET_NAMES: tuple[str, ...] = (
    "大盤狀態總覽",
    "選股結果_總表",
    "策略一_選股",
    "策略二_選股",
    "策略三_選股",
    "持股清單",
    "持股出場檢查",
)

OVERVIEW_HEADERS: list[str] = ["項目", "數值／狀態", "說明"]

OVERVIEW_SECTION_TITLE = "加權指數近 20 個交易日狀態紀錄"

OVERVIEW_HISTORY_HEADERS: list[str] = [
    "交易日期",
    "開盤",
    "最高",
    "最低",
    "收盤",
    "日漲跌幅%",
    "60MA",
    "120MA",
    "240MA",
    "480MA",
    "720MA",
    "1200MA",
    "策略二燈號",
    "策略三燈號",
    "策略三狀態轉換事件",
]

SCREENER_ALL_HEADERS: list[str] = [
    "排名",
    "股票代號",
    "股票名稱",
    "商品類型",
    "策略一可進場",
    "策略二可進場",
    "策略三可進場",
    "觸發進場條件",
    "條件命中細項",
    "RS綜合分數",
    "20日報酬Rank",
    "60日報酬Rank",
    "20日報酬率%",
    "60日報酬率%",
    "收盤價",
    "日漲跌幅%",
    "5日均成交金額(萬)",
    "當日成交量(張)",
    "20日均量(張)",
    "量比",
    "20MA",
    "距20MA%",
    "距20日低點%",
    "收盤/60日高點%",
    "60MA",
    "240MA",
    "當日漲停警示",
    "處置股狀態",
]

STRATEGY_SCREENER_HEADERS: list[str] = [
    "排名",
    "股票代號",
    "股票名稱",
    "商品類型",
    "觸發進場條件",
    "條件命中細項",
    "RS綜合分數",
    "20日報酬Rank",
    "60日報酬Rank",
    "20日報酬率%",
    "60日報酬率%",
    "收盤價",
    "日漲跌幅%",
    "5日均成交金額(萬)",
    "當日成交量(張)",
    "20日均量(張)",
    "量比",
    "20MA",
    "距20MA%",
    "距20日低點%",
    "收盤/60日高點%",
    "60MA",
    "240MA",
    "當日漲停警示",
    "處置股狀態",
]

HOLDINGS_HEADERS: list[str] = [
    "股票代號",
    "進場日期",
    "進場成本",
    "歷史最高收盤價",
    "持有張數",
    "備註",
]

EXIT_CHECK_HEADERS: list[str] = [
    "股票代號",
    "股票名稱",
    "進場日期",
    "持有交易日數",
    "進場成本",
    "當日收盤價",
    "當日最低價",
    "未實現報酬率%",
    "硬停損價(-15%)",
    "觸發硬停損(-15%)",
    "處置股狀態",
    "12:30現價",
    "12:30時10MA",
    "昨日收盤10MA",
    "條件1_12:30破10MA",
    "昨日RSI(6)",
    "當日漲跌幅%",
    "當日量比",
    "條件2_高檔爆量長黑",
    "持倉最高收盤價",
    "高點最高報酬%",
    "自最高收盤回落%",
    "條件3_高點獲利回吐",
    "最終建議動作",
]

# ---------------------------------------------------------------------------
# Color palette & styles (deep navy header, subtle zebra, traffic-light fills)
# ---------------------------------------------------------------------------

FONT_FAMILY = "Microsoft JhengHei"

HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
SECTION_FILL = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
ZEBRA_FILL = PatternFill(start_color="F5F8FC", end_color="F5F8FC", fill_type="solid")
WHITE_FILL = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")

GREEN_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
YELLOW_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
RED_FILL = PatternFill(start_color="F8CBAD", end_color="F8CBAD", fill_type="solid")
ORANGE_FILL = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
SHIELD_FILL = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")

HEADER_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color="FFFFFF")
SECTION_FONT = Font(name=FONT_FAMILY, size=11, bold=True, color="1F4E78")
BODY_FONT = Font(name=FONT_FAMILY, size=10, bold=False, color="111827")
BOLD_BODY_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color="111827")

GREEN_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color="1E6B3A")
YELLOW_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color="806000")
RED_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color="9C0006")
ORANGE_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color="B45309")
SHIELD_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color="1F4E78")

BANNER_GREEN_FONT = Font(name=FONT_FAMILY, size=11, bold=True, color="1E6B3A")
BANNER_YELLOW_FONT = Font(name=FONT_FAMILY, size=11, bold=True, color="806000")
BANNER_RED_FONT = Font(name=FONT_FAMILY, size=11, bold=True, color="9C0006")

THIN_BORDER_SIDE = Side(style="thin", color="D1D5DB")
HEADER_BORDER_SIDE = Side(style="medium", color="1F4E78")

CELL_BORDER = Border(
    left=THIN_BORDER_SIDE,
    right=THIN_BORDER_SIDE,
    top=THIN_BORDER_SIDE,
    bottom=THIN_BORDER_SIDE,
)
HEADER_BORDER = Border(
    left=THIN_BORDER_SIDE,
    right=THIN_BORDER_SIDE,
    top=HEADER_BORDER_SIDE,
    bottom=HEADER_BORDER_SIDE,
)

ALIGN_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=False)
ALIGN_HEADER = Alignment(horizontal="center", vertical="center", wrap_text=True)
ALIGN_LEFT = Alignment(horizontal="left", vertical="center", wrap_text=False)
ALIGN_RIGHT = Alignment(horizontal="right", vertical="center", wrap_text=False)
ALIGN_BANNER = Alignment(horizontal="left", vertical="center", wrap_text=True)

FMT_TEXT = "@"
FMT_INT = "#,##0"
FMT_PRICE = "#,##0.00"
FMT_PCT = "0.00%"
FMT_SCORE = "0.0000"


# ---------------------------------------------------------------------------
# Sanitization & display helpers
# ---------------------------------------------------------------------------


def sanitize_cell_value(value: Any) -> Any:
    """Convert numpy scalars and strip NaN/Inf so no invalid numbers reach Excel/Sheets."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    # Handle numpy scalar types without hard-depending on numpy at import time
    type_name = type(value).__module__
    if type_name.startswith("numpy"):
        if hasattr(value, "item"):
            value = value.item()
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in {"nan", "inf", "-inf", "+inf", "infinity", "-infinity"}:
            return None
        return value
    return str(value)


def _finite_float(value: Any) -> float | None:
    clean = sanitize_cell_value(value)
    if isinstance(clean, bool):
        return None
    if isinstance(clean, (int, float)):
        return float(clean)
    return None


def _format_ma_relation(close_val: float | None, ma_val: float | None, label: str) -> str:
    if close_val is None or ma_val is None or ma_val == 0:
        return f"資料不足（尚無 {label}）"
    diff_pct = close_val / ma_val - 1.0
    pos = "站上" if close_val > ma_val else "低於或等於"
    return f"加權收盤{pos}{label}（乖離 {diff_pct:+.2%}）"


def format_strategy3_detail(regime: MarketRegimeDay | None) -> str:
    """Build a concise human-readable summary of Strategy 3 state-machine internals."""
    if regime is None:
        return "無大盤資料"
    parts: list[str] = []
    if regime.s3_state_code:
        parts.append(f"狀態={regime.s3_state_code}")
    if regime.s3_unlock_ma is not None:
        parts.append(f"解鎖均線={regime.s3_unlock_ma}MA")
    if regime.s3_next_unlock_min_ma is not None:
        parts.append(f"下次需大於={regime.s3_next_unlock_min_ma}MA")
    if regime.s3_overhead_ma is not None:
        parts.append(
            f"上方壓力={regime.s3_overhead_ma}MA(未過{regime.s3_overhead_fail_streak}日)"
        )
    if regime.s3_event:
        parts.append(f"事件={regime.s3_event}")
    return "｜".join(parts) if parts else "正常運行"


def _allow_badge(allowed: bool, light_text: str = "") -> str:
    if allowed:
        if "🟡" in light_text:
            return "🟡 反彈解鎖可進場"
        return "🟢 可進場"
    return "🔴 禁止開新倉"


def sort_candidates_by_rs(candidates: list[ScreenerCandidate]) -> list[ScreenerCandidate]:
    """Return candidates sorted by RS score descending (deterministic code tie-breaker)."""

    def _sort_key(cand: ScreenerCandidate) -> tuple[float, str]:
        rs = _finite_float(cand.rs_score)
        return (-(rs if rs is not None else -1e9), str(cand.code))

    return sorted(candidates, key=_sort_key)


def build_strategy_banner(strategy_num: int, regime: MarketRegimeDay | None) -> tuple[str, str]:
    """Return (banner_text, color_tag) where color_tag is 'green' | 'yellow' | 'red'."""
    if regime is None:
        return (
            f"策略{strategy_num}大盤狀態：🔴 禁止開新倉（只出不進）｜尚無加權指數資料",
            "red",
        )

    if strategy_num == 1:
        if regime.s1_allow_entry:
            return (
                f"策略一大盤狀態：{regime.s1_light}｜無大盤濾網，允許開新倉（次交易日 T+1 開盤進場；一字鎖漲停放棄）",
                "green",
            )
        return (
            f"策略一大盤狀態：🔴 禁止開新倉（只出不進）｜{regime.s1_light}",
            "red",
        )

    if strategy_num == 2:
        if regime.s2_allow_entry:
            return (
                f"策略二大盤狀態：{regime.s2_light}｜加權收盤 > 60MA（季線），允許開新倉（次交易日 T+1 開盤進場）",
                "green",
            )
        return (
            f"策略二大盤狀態：🔴 禁止開新倉（只出不進）｜{regime.s2_light}（既有持股依出場規則自然出場）",
            "red",
        )

    # Strategy 3
    detail = format_strategy3_detail(regime)
    if regime.s3_allow_entry:
        if "🟡" in (regime.s3_light or "") or regime.s3_state_code == "YELLOW_UNLOCKED":
            return (
                f"策略三大盤狀態：{regime.s3_light}｜反彈解鎖允許開新倉（{detail}）",
                "yellow",
            )
        return (
            f"策略三大盤狀態：{regime.s3_light}｜加權收盤 > 60MA，常態允許開新倉（{detail}）",
            "green",
        )
    return (
        f"策略三大盤狀態：🔴 禁止開新倉（只出不進）｜{regime.s3_light}（{detail}）",
        "red",
    )


def build_overview_summary_rows(report: RunReport) -> list[tuple[str, Any, str, str | None]]:
    """Build the exact 19 summary rows for 大盤狀態總覽.

    Each tuple is (item_label, raw_value, description, number_format_or_none).
    """
    regime = report.regime_today
    close_v = _finite_float(regime.close) if regime else None
    open_v = _finite_float(regime.open) if regime else None
    high_v = _finite_float(regime.high) if regime else None
    low_v = _finite_float(regime.low) if regime else None
    ret_v = _finite_float(regime.daily_return) if regime else None

    ma60_v = _finite_float(regime.ma60) if regime else None
    ma120_v = _finite_float(regime.ma120) if regime else None
    ma240_v = _finite_float(regime.ma240) if regime else None
    ma480_v = _finite_float(regime.ma480) if regime else None
    ma720_v = _finite_float(regime.ma720) if regime else None
    ma1200_v = _finite_float(regime.ma1200) if regime else None

    if close_v is not None and open_v is not None and high_v is not None and low_v is not None:
        ohlc_desc = f"開 {open_v:,.2f}／高 {high_v:,.2f}／低 {low_v:,.2f}"
    else:
        ohlc_desc = "當日加權指數收盤價"

    session_display = (
        "21:00 盤後全選股與完整出場檢查"
        if report.session == "postmarket_2100"
        else ("12:30 盤中持股出場檢查" if report.session == "intraday_1230" else report.session)
    )

    total_universe = int(report.stock_count) + int(report.etf_count)
    universe_val = (
        f"普通股 {report.stock_count:,} 檔／ETF {report.etf_count:,} 檔（合計 {total_universe:,} 檔）"
    )

    a_cnt = sum(1 for c in report.candidates if "A" in str(c.trigger_type))
    b_cnt = sum(1 for c in report.candidates if "B" in str(c.trigger_type))
    cand_desc = f"條件A：{a_cnt} 檔／條件B：{b_cnt} 檔（部分標的可能同時命中）"

    used_mb = _finite_float(report.shioaji_used_mb)
    rem_mb = _finite_float(report.shioaji_remaining_mb)
    if used_mb is not None and rem_mb is not None:
        quota_val = f"已用 {used_mb:.2f} MB／剩餘 {rem_mb:.2f} MB"
        quota_desc = (
            "⚠️ 剩餘流量低於 30 MB，請留意配額！"
            if rem_mb < 30.0
            else "Shioaji API 每日免費流量配額狀態正常"
        )
    else:
        quota_val = "未連線／未查詢"
        quota_desc = "本次執行未查詢 Shioaji 流量配額"

    return [
        ("報表產出時間", report.run_time_tst, "台灣時間（Asia/Taipei）", FMT_TEXT),
        ("資料交易日期", report.trade_date, "本次篩選與出場判定基準交易日", FMT_TEXT),
        ("執行時段", session_display, "每日 21:00 產出唯一盤後 Excel 報表", FMT_TEXT),
        (
            "股票池統計",
            universe_val,
            "全上市普通股＋上市台股 ETF（排除權證/TDR/ETN/REIT/特別股）",
            FMT_TEXT,
        ),
        ("加權指數收盤", close_v, ohlc_desc, FMT_PRICE),
        ("加權指數日漲跌幅%", ret_v, "相較前一交易日加權指數收盤漲跌幅", FMT_PCT),
        ("加權指數 60MA（季線）", ma60_v, _format_ma_relation(close_v, ma60_v, "季線"), FMT_PRICE),
        ("加權指數 120MA（半年線）", ma120_v, _format_ma_relation(close_v, ma120_v, "半年線"), FMT_PRICE),
        ("加權指數 240MA（年線）", ma240_v, _format_ma_relation(close_v, ma240_v, "年線"), FMT_PRICE),
        ("加權指數 480MA（2年線）", ma480_v, _format_ma_relation(close_v, ma480_v, "2年線"), FMT_PRICE),
        ("加權指數 720MA（3年線）", ma720_v, _format_ma_relation(close_v, ma720_v, "3年線"), FMT_PRICE),
        ("加權指數 1200MA（5年線）", ma1200_v, _format_ma_relation(close_v, ma1200_v, "5年線"), FMT_PRICE),
        (
            "策略一燈號",
            regime.s1_light if regime else "🔴 資料不足",
            "無大盤濾網，常態允許開新倉",
            FMT_TEXT,
        ),
        (
            "策略二燈號",
            regime.s2_light if regime else "🔴 資料不足",
            "加權指數收盤 > 60MA 允許開新倉；否則只出不進",
            FMT_TEXT,
        ),
        (
            "策略三燈號",
            regime.s3_light if regime else "🔴 資料不足",
            "大盤多均線收腳解鎖狀態開關（只控管開新倉）",
            FMT_TEXT,
        ),
        (
            "策略三狀態明細",
            format_strategy3_detail(regime),
            "狀態機內部追蹤（解鎖均線／階梯門檻／上方壓力連敗）",
            FMT_TEXT,
        ),
        ("當日符合選股檔數", len(report.candidates), cand_desc, FMT_INT),
        ("Shioaji 流量配額", quota_val, quota_desc, FMT_TEXT),
        (
            "SQLite 雲端同步狀態",
            report.db_sync_status or "未同步",
            "Google Drive 策略數據/market_cache.sqlite 同步結果",
            FMT_TEXT,
        ),
    ]


def build_overview_history_rows(history: list[MarketRegimeDay]) -> list[list[Any]]:
    """Build up to 20 rows (chronological ascending) for the 20-day TAIEX table."""
    ordered = sorted(history, key=lambda item: item.trade_date)[-20:]
    rows: list[list[Any]] = []
    for day in ordered:
        rows.append(
            [
                str(day.trade_date),
                _finite_float(day.open),
                _finite_float(day.high),
                _finite_float(day.low),
                _finite_float(day.close),
                _finite_float(day.daily_return),
                _finite_float(day.ma60),
                _finite_float(day.ma120),
                _finite_float(day.ma240),
                _finite_float(day.ma480),
                _finite_float(day.ma720),
                _finite_float(day.ma1200),
                sanitize_cell_value(day.s2_light) or "",
                sanitize_cell_value(day.s3_light) or "",
                sanitize_cell_value(day.s3_event) or "",
            ]
        )
    return rows


def build_screener_all_rows(
    candidates: list[ScreenerCandidate],
    regime: MarketRegimeDay | None,
) -> list[list[Any]]:
    """Build 28-column rows for 選股結果_總表 sorted by RS descending."""
    sorted_cands = sort_candidates_by_rs(candidates)
    s1_light = regime.s1_light if regime else ""
    s2_light = regime.s2_light if regime else ""
    s3_light = regime.s3_light if regime else ""
    rows: list[list[Any]] = []
    for idx, c in enumerate(sorted_cands, start=1):
        rows.append(
            [
                idx,
                str(c.code),
                str(c.name),
                str(c.asset_type),
                _allow_badge(bool(c.s1_allow), s1_light),
                _allow_badge(bool(c.s2_allow), s2_light),
                _allow_badge(bool(c.s3_allow), s3_light),
                sanitize_cell_value(c.trigger_type) or "",
                sanitize_cell_value(c.trigger_detail) or "",
                _finite_float(c.rs_score),
                _finite_float(c.rank_20d),
                _finite_float(c.rank_60d),
                _finite_float(c.ret_20d),
                _finite_float(c.ret_60d),
                _finite_float(c.close),
                _finite_float(c.daily_return),
                _finite_float(c.avg_amount_5d_wan),
                _finite_float(c.volume_lots),
                _finite_float(c.ma_vol20_lots),
                _finite_float(c.vol_ratio),
                _finite_float(c.ma20),
                _finite_float(c.dist_ma20),
                _finite_float(c.dist_low20),
                _finite_float(c.ratio_high60),
                _finite_float(c.ma60),
                _finite_float(c.ma240),
                sanitize_cell_value(c.limit_up_warning) or "",
                sanitize_cell_value(c.disposition_status) or "正常",
            ]
        )
    return rows


def build_strategy_screener_rows(
    candidates: list[ScreenerCandidate],
    strategy_num: int,
    regime: MarketRegimeDay | None,
) -> list[list[Any]]:
    """Build 25-column rows for 策略一/二/三_選股.

    CRITICAL SAFETY RULE: When the strategy's market regime disallows new entries
    (red light), return an EMPTY list so the user cannot accidentally open positions.
    """
    if regime is None:
        return []
    if strategy_num == 1 and not regime.s1_allow_entry:
        return []
    if strategy_num == 2 and not regime.s2_allow_entry:
        return []
    if strategy_num == 3 and not regime.s3_allow_entry:
        return []

    filtered: list[ScreenerCandidate] = []
    for c in sort_candidates_by_rs(candidates):
        if strategy_num == 1 and c.s1_allow:
            filtered.append(c)
        elif strategy_num == 2 and c.s2_allow:
            filtered.append(c)
        elif strategy_num == 3 and c.s3_allow:
            filtered.append(c)

    rows: list[list[Any]] = []
    for idx, c in enumerate(filtered, start=1):
        rows.append(
            [
                idx,
                str(c.code),
                str(c.name),
                str(c.asset_type),
                sanitize_cell_value(c.trigger_type) or "",
                sanitize_cell_value(c.trigger_detail) or "",
                _finite_float(c.rs_score),
                _finite_float(c.rank_20d),
                _finite_float(c.rank_60d),
                _finite_float(c.ret_20d),
                _finite_float(c.ret_60d),
                _finite_float(c.close),
                _finite_float(c.daily_return),
                _finite_float(c.avg_amount_5d_wan),
                _finite_float(c.volume_lots),
                _finite_float(c.ma_vol20_lots),
                _finite_float(c.vol_ratio),
                _finite_float(c.ma20),
                _finite_float(c.dist_ma20),
                _finite_float(c.dist_low20),
                _finite_float(c.ratio_high60),
                _finite_float(c.ma60),
                _finite_float(c.ma240),
                sanitize_cell_value(c.limit_up_warning) or "",
                sanitize_cell_value(c.disposition_status) or "正常",
            ]
        )
    return rows


def build_holdings_rows(holdings: list[Holding]) -> list[list[Any]]:
    """Build 6-column rows for 持股清單."""
    rows: list[list[Any]] = []
    for h in holdings:
        rows.append(
            [
                str(h.code),
                str(h.entry_date),
                _finite_float(h.entry_cost),
                _finite_float(h.peak_close),
                _finite_float(h.lots),
                sanitize_cell_value(h.note) or "",
            ]
        )
    return rows


def _format_hard_stop_cell(res: HoldingExitResult) -> str:
    note = (sanitize_cell_value(res.hard_stop_note) or "").strip()
    if res.hard_stop_triggered:
        return f"🔴 觸發（{note}）" if note else "🔴 觸發"
    return note if note else "否"


def build_exit_check_rows(exit_results: list[HoldingExitResult]) -> list[list[Any]]:
    """Build 24-column rows for 持股出場檢查."""
    rows: list[list[Any]] = []
    for r in exit_results:
        holding_days = sanitize_cell_value(r.holding_days)
        rows.append(
            [
                str(r.code),
                sanitize_cell_value(r.name) or "",
                str(r.entry_date),
                int(holding_days) if isinstance(holding_days, (int, float)) else None,
                _finite_float(r.entry_cost),
                _finite_float(r.close_price),
                _finite_float(r.intraday_low),
                _finite_float(r.unrealized_return),
                _finite_float(r.hard_stop_price),
                _format_hard_stop_cell(r),
                sanitize_cell_value(r.disposition_status) or "正常",
                _finite_float(r.price_1230),
                _finite_float(r.ma10_1230),
                _finite_float(r.ma10_prev),
                sanitize_cell_value(r.cond1_1230_ma10_status) or "",
                _finite_float(r.prev_rsi6),
                _finite_float(r.daily_return),
                _finite_float(r.vol_ratio),
                sanitize_cell_value(r.cond2_long_black_status) or "",
                _finite_float(r.peak_close),
                _finite_float(r.peak_return),
                _finite_float(r.drawdown_from_peak),
                sanitize_cell_value(r.cond3_drawdown_status) or "",
                sanitize_cell_value(r.final_action) or "",
            ]
        )
    return rows


# ---------------------------------------------------------------------------
# openpyxl styling & auto-width helpers
# ---------------------------------------------------------------------------


def _display_width(value: Any) -> float:
    """Estimate column display width accounting for East Asian wide characters."""
    if value is None:
        return 0.0
    text = str(value)
    width = 0.0
    for ch in text:
        if unicodedata.east_asian_width(ch) in {"W", "F"}:
            width += 2.1
        else:
            width += 1.1
    return width


def _apply_traffic_light_style(cell: Any) -> bool:
    """Apply conditional traffic-light fill/font when cell text contains status emojis."""
    val = cell.value
    if not isinstance(val, str):
        return False
    if "🔴" in val:
        cell.fill = RED_FILL
        cell.font = RED_FONT
        return True
    if "🟠" in val:
        cell.fill = ORANGE_FILL
        cell.font = ORANGE_FONT
        return True
    if "🛡️" in val or "處置中" in val or "處置豁免" in val:
        cell.fill = SHIELD_FILL
        cell.font = SHIELD_FONT
        return True
    if "🟡" in val or "⚠️" in val:
        cell.fill = YELLOW_FILL
        cell.font = YELLOW_FONT
        return True
    if "🟢" in val:
        cell.fill = GREEN_FILL
        cell.font = GREEN_FONT
        return True
    return False


def _style_header_row(ws: Worksheet, row_idx: int, col_count: int) -> None:
    ws.row_dimensions[row_idx].height = 28
    for col_idx in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = ALIGN_HEADER
        cell.border = HEADER_BORDER


def _auto_fit_columns(
    ws: Worksheet,
    *,
    min_width: float = 10.0,
    max_width: float = 46.0,
    skip_rows: set[int] | None = None,
) -> None:
    """Auto-adjust every column width based on visible content (ignoring merged banners)."""
    skip = skip_rows or set()
    col_widths: dict[int, float] = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.row in skip:
                continue
            val = cell.value
            if val is None:
                continue
            # Estimate formatted width for numeric cells
            if isinstance(val, float) and cell.number_format == FMT_PCT:
                est = _display_width(f"{val:.2%}")
            elif isinstance(val, float) and cell.number_format == FMT_SCORE:
                est = _display_width(f"{val:.4f}")
            elif isinstance(val, (int, float)) and cell.number_format == FMT_PRICE:
                est = _display_width(f"{val:,.2f}")
            elif isinstance(val, (int, float)) and cell.number_format == FMT_INT:
                est = _display_width(f"{val:,.0f}")
            else:
                est = _display_width(val)
            col_widths[cell.column] = max(col_widths.get(cell.column, 0.0), est)

    for col_idx, raw_w in col_widths.items():
        width = max(min_width, min(max_width, raw_w + 3.5))
        ws.column_dimensions[get_column_letter(col_idx)].width = round(width, 1)


def _write_table_rows(
    ws: Worksheet,
    start_row: int,
    rows: list[list[Any]],
    col_formats: list[str | None],
    col_alignments: list[Alignment],
    *,
    text_cols: set[int] | None = None,
) -> None:
    """Write rows with sanitized values, number formats, zebra fill, and traffic-light styling."""
    text_columns = text_cols or set()
    for offset, row_data in enumerate(rows):
        row_idx = start_row + offset
        ws.row_dimensions[row_idx].height = 21
        row_fill = ZEBRA_FILL if offset % 2 == 1 else WHITE_FILL
        for col_idx, raw_val in enumerate(row_data, start=1):
            val = sanitize_cell_value(raw_val)
            if col_idx in text_columns and val is not None:
                val = str(val)
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = BODY_FONT
            cell.fill = row_fill
            cell.border = CELL_BORDER
            cell.alignment = col_alignments[col_idx - 1]
            num_fmt = col_formats[col_idx - 1]
            if num_fmt is not None:
                cell.number_format = num_fmt
            _apply_traffic_light_style(cell)


# ---------------------------------------------------------------------------
# Sheet writers
# ---------------------------------------------------------------------------


def _write_overview_sheet(ws: Worksheet, report: RunReport) -> None:
    ws.views.sheetView[0].showGridLines = True

    # Row 1: Top summary table headers
    for col_idx, header in enumerate(OVERVIEW_HEADERS, start=1):
        ws.cell(row=1, column=col_idx, value=header)
    _style_header_row(ws, row_idx=1, col_count=len(OVERVIEW_HEADERS))

    # Rows 2..20: 19 exact summary items
    summary_rows = build_overview_summary_rows(report)
    for offset, (item_label, raw_val, desc, num_fmt) in enumerate(summary_rows):
        row_idx = 2 + offset
        ws.row_dimensions[row_idx].height = 21
        row_fill = ZEBRA_FILL if offset % 2 == 1 else WHITE_FILL

        c_item = ws.cell(row=row_idx, column=1, value=item_label)
        c_item.font = BOLD_BODY_FONT
        c_item.fill = row_fill
        c_item.alignment = ALIGN_LEFT
        c_item.border = CELL_BORDER

        val = sanitize_cell_value(raw_val)
        c_val = ws.cell(row=row_idx, column=2, value=val)
        c_val.font = BODY_FONT
        c_val.fill = row_fill
        c_val.border = CELL_BORDER
        if num_fmt is not None:
            c_val.number_format = num_fmt
        c_val.alignment = ALIGN_RIGHT if isinstance(val, (int, float)) else ALIGN_LEFT
        _apply_traffic_light_style(c_val)

        c_desc = ws.cell(row=row_idx, column=3, value=sanitize_cell_value(desc) or "")
        c_desc.font = BODY_FONT
        c_desc.fill = row_fill
        c_desc.alignment = ALIGN_LEFT
        c_desc.border = CELL_BORDER

    # Row 21: blank spacer row
    spacer_row = 2 + len(summary_rows)
    ws.row_dimensions[spacer_row].height = 12

    # Row 22: Section title for 20-day TAIEX regime history
    section_row = spacer_row + 1
    ws.row_dimensions[section_row].height = 24
    ws.merge_cells(
        start_row=section_row,
        start_column=1,
        end_row=section_row,
        end_column=len(OVERVIEW_HISTORY_HEADERS),
    )
    sec_cell = ws.cell(row=section_row, column=1, value=OVERVIEW_SECTION_TITLE)
    sec_cell.font = SECTION_FONT
    sec_cell.fill = SECTION_FILL
    sec_cell.alignment = ALIGN_LEFT
    for col_idx in range(1, len(OVERVIEW_HISTORY_HEADERS) + 1):
        c = ws.cell(row=section_row, column=col_idx)
        c.fill = SECTION_FILL
        c.border = CELL_BORDER

    # Row 23: 15-column history headers
    hist_header_row = section_row + 1
    for col_idx, header in enumerate(OVERVIEW_HISTORY_HEADERS, start=1):
        ws.cell(row=hist_header_row, column=col_idx, value=header)
    _style_header_row(ws, row_idx=hist_header_row, col_count=len(OVERVIEW_HISTORY_HEADERS))

    # Rows 24+: 20-day history rows
    hist_rows = build_overview_history_rows(report.regime_history_20d)
    hist_formats: list[str | None] = [
        FMT_TEXT,  # 交易日期
        FMT_PRICE,  # 開盤
        FMT_PRICE,  # 最高
        FMT_PRICE,  # 最低
        FMT_PRICE,  # 收盤
        FMT_PCT,  # 日漲跌幅%
        FMT_PRICE,  # 60MA
        FMT_PRICE,  # 120MA
        FMT_PRICE,  # 240MA
        FMT_PRICE,  # 480MA
        FMT_PRICE,  # 720MA
        FMT_PRICE,  # 1200MA
        FMT_TEXT,  # 策略二燈號
        FMT_TEXT,  # 策略三燈號
        FMT_TEXT,  # 策略三狀態轉換事件
    ]
    hist_aligns = [
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_LEFT,
    ]
    _write_table_rows(
        ws,
        start_row=hist_header_row + 1,
        rows=hist_rows,
        col_formats=hist_formats,
        col_alignments=hist_aligns,
        text_cols={1},
    )

    ws.freeze_panes = "A2"
    _auto_fit_columns(ws, min_width=12.0, max_width=52.0, skip_rows={section_row})
    # Ensure top summary columns are roomy
    ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 0, 24.0)
    ws.column_dimensions["B"].width = max(ws.column_dimensions["B"].width or 0, 36.0)
    ws.column_dimensions["C"].width = max(ws.column_dimensions["C"].width or 0, 44.0)


def _write_screener_all_sheet(ws: Worksheet, report: RunReport) -> None:
    ws.views.sheetView[0].showGridLines = True

    for col_idx, header in enumerate(SCREENER_ALL_HEADERS, start=1):
        ws.cell(row=1, column=col_idx, value=header)
    _style_header_row(ws, row_idx=1, col_count=len(SCREENER_ALL_HEADERS))

    rows = build_screener_all_rows(report.candidates, report.regime_today)
    col_formats: list[str | None] = [
        FMT_INT,  # 1 排名
        FMT_TEXT,  # 2 股票代號
        FMT_TEXT,  # 3 股票名稱
        FMT_TEXT,  # 4 商品類型
        FMT_TEXT,  # 5 策略一可進場
        FMT_TEXT,  # 6 策略二可進場
        FMT_TEXT,  # 7 策略三可進場
        FMT_TEXT,  # 8 觸發進場條件
        FMT_TEXT,  # 9 條件命中細項
        FMT_SCORE,  # 10 RS綜合分數
        FMT_SCORE,  # 11 20日報酬Rank
        FMT_SCORE,  # 12 60日報酬Rank
        FMT_PCT,  # 13 20日報酬率%
        FMT_PCT,  # 14 60日報酬率%
        FMT_PRICE,  # 15 收盤價
        FMT_PCT,  # 16 日漲跌幅%
        FMT_PRICE,  # 17 5日均成交金額(萬)
        FMT_INT,  # 18 當日成交量(張)
        FMT_INT,  # 19 20日均量(張)
        FMT_PRICE,  # 20 量比
        FMT_PRICE,  # 21 20MA
        FMT_PCT,  # 22 距20MA%
        FMT_PCT,  # 23 距20日低點%
        FMT_PCT,  # 24 收盤/60日高點%
        FMT_PRICE,  # 25 60MA
        FMT_PRICE,  # 26 240MA
        FMT_TEXT,  # 27 當日漲停警示
        FMT_TEXT,  # 28 處置股狀態
    ]
    col_aligns = [
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_LEFT,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_LEFT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_CENTER,
    ]
    _write_table_rows(
        ws,
        start_row=2,
        rows=rows,
        col_formats=col_formats,
        col_alignments=col_aligns,
        text_cols={2},
    )

    ws.freeze_panes = "A2"
    last_col = get_column_letter(len(SCREENER_ALL_HEADERS))
    ws.auto_filter.ref = f"A1:{last_col}{max(1, 1 + len(rows))}"
    _auto_fit_columns(ws, min_width=10.0, max_width=42.0)


def _write_strategy_sheet(ws: Worksheet, report: RunReport, strategy_num: int) -> None:
    ws.views.sheetView[0].showGridLines = True
    col_count = len(STRATEGY_SCREENER_HEADERS)

    # Row 1: Merged status banner
    banner_text, color_tag = build_strategy_banner(strategy_num, report.regime_today)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=col_count)
    ws.row_dimensions[1].height = 30
    banner_cell = ws.cell(row=1, column=1, value=banner_text)
    if color_tag == "green":
        fill, font = GREEN_FILL, BANNER_GREEN_FONT
    elif color_tag == "yellow":
        fill, font = YELLOW_FILL, BANNER_YELLOW_FONT
    else:
        fill, font = RED_FILL, BANNER_RED_FONT
    banner_cell.font = font
    banner_cell.alignment = ALIGN_BANNER
    for col_idx in range(1, col_count + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = fill
        c.border = CELL_BORDER

    # Row 2: 25-column headers
    for col_idx, header in enumerate(STRATEGY_SCREENER_HEADERS, start=1):
        ws.cell(row=2, column=col_idx, value=header)
    _style_header_row(ws, row_idx=2, col_count=col_count)

    # Row 3+: Candidate rows (EMPTY when strategy disallows entry!)
    rows = build_strategy_screener_rows(report.candidates, strategy_num, report.regime_today)
    col_formats: list[str | None] = [
        FMT_INT,  # 1 排名
        FMT_TEXT,  # 2 股票代號
        FMT_TEXT,  # 3 股票名稱
        FMT_TEXT,  # 4 商品類型
        FMT_TEXT,  # 5 觸發進場條件
        FMT_TEXT,  # 6 條件命中細項
        FMT_SCORE,  # 7 RS綜合分數
        FMT_SCORE,  # 8 20日報酬Rank
        FMT_SCORE,  # 9 60日報酬Rank
        FMT_PCT,  # 10 20日報酬率%
        FMT_PCT,  # 11 60日報酬率%
        FMT_PRICE,  # 12 收盤價
        FMT_PCT,  # 13 日漲跌幅%
        FMT_PRICE,  # 14 5日均成交金額(萬)
        FMT_INT,  # 15 當日成交量(張)
        FMT_INT,  # 16 20日均量(張)
        FMT_PRICE,  # 17 量比
        FMT_PRICE,  # 18 20MA
        FMT_PCT,  # 19 距20MA%
        FMT_PCT,  # 20 距20日低點%
        FMT_PCT,  # 21 收盤/60日高點%
        FMT_PRICE,  # 22 60MA
        FMT_PRICE,  # 23 240MA
        FMT_TEXT,  # 24 當日漲停警示
        FMT_TEXT,  # 25 處置股狀態
    ]
    col_aligns = [
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_LEFT,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_LEFT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_CENTER,
    ]
    _write_table_rows(
        ws,
        start_row=3,
        rows=rows,
        col_formats=col_formats,
        col_alignments=col_aligns,
        text_cols={2},
    )

    ws.freeze_panes = "A3"
    last_col = get_column_letter(col_count)
    ws.auto_filter.ref = f"A2:{last_col}{max(2, 2 + len(rows))}"
    _auto_fit_columns(ws, min_width=10.0, max_width=42.0, skip_rows={1})


def _write_holdings_sheet(ws: Worksheet, report: RunReport) -> None:
    ws.views.sheetView[0].showGridLines = True

    for col_idx, header in enumerate(HOLDINGS_HEADERS, start=1):
        ws.cell(row=1, column=col_idx, value=header)
    _style_header_row(ws, row_idx=1, col_count=len(HOLDINGS_HEADERS))

    rows = build_holdings_rows(report.holdings_input)
    col_formats: list[str | None] = [
        FMT_TEXT,  # 股票代號
        FMT_TEXT,  # 進場日期
        FMT_PRICE,  # 進場成本
        FMT_PRICE,  # 歷史最高收盤價
        FMT_INT,  # 持有張數
        FMT_TEXT,  # 備註
    ]
    col_aligns = [
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_LEFT,
    ]
    _write_table_rows(
        ws,
        start_row=2,
        rows=rows,
        col_formats=col_formats,
        col_alignments=col_aligns,
        text_cols={1, 2},
    )

    ws.freeze_panes = "A2"
    _auto_fit_columns(ws, min_width=12.0, max_width=40.0)


def _write_exit_check_sheet(ws: Worksheet, report: RunReport) -> None:
    ws.views.sheetView[0].showGridLines = True

    for col_idx, header in enumerate(EXIT_CHECK_HEADERS, start=1):
        ws.cell(row=1, column=col_idx, value=header)
    _style_header_row(ws, row_idx=1, col_count=len(EXIT_CHECK_HEADERS))

    rows = build_exit_check_rows(report.exit_results)
    col_formats: list[str | None] = [
        FMT_TEXT,  # 1 股票代號
        FMT_TEXT,  # 2 股票名稱
        FMT_TEXT,  # 3 進場日期
        FMT_INT,  # 4 持有交易日數
        FMT_PRICE,  # 5 進場成本
        FMT_PRICE,  # 6 當日收盤價
        FMT_PRICE,  # 7 當日最低價
        FMT_PCT,  # 8 未實現報酬率%
        FMT_PRICE,  # 9 硬停損價(-15%)
        FMT_TEXT,  # 10 觸發硬停損(-15%)
        FMT_TEXT,  # 11 處置股狀態
        FMT_PRICE,  # 12 12:30現價
        FMT_PRICE,  # 13 12:30時10MA
        FMT_PRICE,  # 14 昨日收盤10MA
        FMT_TEXT,  # 15 條件1_12:30破10MA
        FMT_PRICE,  # 16 昨日RSI(6)
        FMT_PCT,  # 17 當日漲跌幅%
        FMT_PRICE,  # 18 當日量比
        FMT_TEXT,  # 19 條件2_高檔爆量長黑
        FMT_PRICE,  # 20 持倉最高收盤價
        FMT_PCT,  # 21 高點最高報酬%
        FMT_PCT,  # 22 自最高收盤回落%
        FMT_TEXT,  # 23 條件3_高點獲利回吐
        FMT_TEXT,  # 24 最終建議動作
    ]
    col_aligns = [
        ALIGN_CENTER,
        ALIGN_LEFT,
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_CENTER,
    ]
    _write_table_rows(
        ws,
        start_row=2,
        rows=rows,
        col_formats=col_formats,
        col_alignments=col_aligns,
        text_cols={1, 3},
    )

    ws.freeze_panes = "A2"
    last_col = get_column_letter(len(EXIT_CHECK_HEADERS))
    ws.auto_filter.ref = f"A1:{last_col}{max(1, 1 + len(rows))}"
    _auto_fit_columns(ws, min_width=10.0, max_width=44.0)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def write_postmarket_excel(report: RunReport, output_path: Path) -> Path:
    """Generate the 7-sheet post-market Excel report at ``output_path``.

    Raises ValueError if accidentally invoked with an ``intraday_1230`` report,
    because 12:30 intraday runs must never generate an .xlsx file.
    """
    if report.session == "intraday_1230":
        raise ValueError(
            "write_postmarket_excel is ONLY for 21:00 post-market reports; "
            "intraday_1230 sessions must not generate an .xlsx file."
        )

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    # Rename default sheet to sheet 1
    ws_overview = wb.active
    ws_overview.title = EXCEL_SHEET_NAMES[0]

    ws_all = wb.create_sheet(title=EXCEL_SHEET_NAMES[1])
    ws_s1 = wb.create_sheet(title=EXCEL_SHEET_NAMES[2])
    ws_s2 = wb.create_sheet(title=EXCEL_SHEET_NAMES[3])
    ws_s3 = wb.create_sheet(title=EXCEL_SHEET_NAMES[4])
    ws_holdings = wb.create_sheet(title=EXCEL_SHEET_NAMES[5])
    ws_exits = wb.create_sheet(title=EXCEL_SHEET_NAMES[6])

    _write_overview_sheet(ws_overview, report)
    _write_screener_all_sheet(ws_all, report)
    _write_strategy_sheet(ws_s1, report, strategy_num=1)
    _write_strategy_sheet(ws_s2, report, strategy_num=2)
    _write_strategy_sheet(ws_s3, report, strategy_num=3)
    _write_holdings_sheet(ws_holdings, report)
    _write_exit_check_sheet(ws_exits, report)

    wb.save(out_path)
    return out_path
