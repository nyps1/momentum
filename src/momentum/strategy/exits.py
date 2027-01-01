"""Intraday (12:30) and post-market (21:00) holding exit evaluation rules."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Optional

import pandas as pd

from momentum.calendar import count_holding_trading_days
from momentum.models import (
    DispositionRecord,
    Holding,
    HoldingExitResult,
    Intraday1230Check,
    StrategyConfig,
)
from momentum.strategy.indicators import compute_stock_indicators

_EPS = 1e-12

_REQUIRED_EXIT_INDICATOR_COLS = (
    "ma10",
    "prev_ma10",
    "ma_vol20",
    "daily_return",
    "prev_rsi6",
)


def _opt_float(value: object) -> Optional[float]:
    if value is None:
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(fval) or math.isinf(fval):
        return None
    return fval


def _normalize_checks_map(
    intraday_checks: Optional[dict[str, Intraday1230Check] | Sequence[Intraday1230Check]],
) -> dict[str, Intraday1230Check]:
    if intraday_checks is None:
        return {}
    if isinstance(intraday_checks, dict):
        return {str(k).strip(): v for k, v in intraday_checks.items()}
    return {str(chk.code).strip(): chk for chk in intraday_checks}


def _resolve_disposition(
    code: str,
    trade_date: str,
    dispositions: Optional[dict[str, DispositionRecord]],
    chk: Optional[Intraday1230Check],
) -> tuple[bool, str]:
    if dispositions is not None:
        rec = dispositions.get(code)
        if rec is not None:
            active = True
            if rec.start_date and rec.end_date:
                active = str(rec.start_date) <= str(trade_date) <= str(rec.end_date)
            if active:
                if rec.start_date and rec.end_date:
                    return True, f"處置中 ({rec.start_date}~{rec.end_date})"
                return True, "處置中"
        return False, "正常"

    if chk is not None and chk.is_disposition:
        return True, "處置中"
    return False, "正常"


def _resolve_holding_days(
    entry_date: str,
    trade_date: str,
    available_dates: Optional[set[str]],
) -> int:
    if available_dates:
        min_date = min(available_dates)
        if str(entry_date) >= min_date:
            return count_holding_trading_days(entry_date, trade_date, available_dates)
    return count_holding_trading_days(entry_date, trade_date, None)


def _evaluate_hard_stop(
    entry_cost: float,
    intraday_low: Optional[float],
    open_price: Optional[float],
    high_price: Optional[float],
    limit_down: Optional[float],
    cfg: StrategyConfig,
) -> tuple[float, bool, str]:
    hard_stop_price = float(entry_cost) * cfg.hard_stop_multiplier
    if intraday_low is None:
        return hard_stop_price, False, ""

    tol = _EPS * max(1.0, abs(entry_cost))
    triggered = intraday_low <= hard_stop_price + tol
    if not triggered:
        return hard_stop_price, False, ""

    if (
        limit_down is not None
        and limit_down > 0.0
        and high_price is not None
        and abs(high_price - intraday_low) <= 1e-6
        and intraday_low <= limit_down + 1e-6
    ):
        return hard_stop_price, True, "一字跌停，順延次日開板出場"

    if open_price is not None and open_price <= hard_stop_price + tol:
        return hard_stop_price, True, "早盤跳空跌破，以開盤價出場"

    return hard_stop_price, True, "盤中觸及-15%硬停損，立即出場"


def _compute_prior_ma10_context(
    code_hist: pd.DataFrame,
    trade_date: str,
    price_1230: Optional[float],
    ma10_window: int = 10,
) -> tuple[Optional[float], Optional[float]]:
    """Compute fallback (ma10_live, ma10_prev) from prior daily closes strictly before trade_date."""
    if code_hist.empty:
        return None, None
    prior = code_hist[code_hist["trade_date"].astype(str) < str(trade_date)]
    if prior.empty:
        return None, None

    closes = pd.to_numeric(prior["close"], errors="coerce").dropna().to_numpy(dtype=float)
    ma10_prev: Optional[float] = None
    if len(closes) >= ma10_window:
        ma10_prev = float(closes[-ma10_window:].mean())

    ma10_live: Optional[float] = None
    if price_1230 is not None and len(closes) >= ma10_window - 1:
        ma10_live = float((closes[-(ma10_window - 1) :].sum() + price_1230) / float(ma10_window))

    return ma10_live, ma10_prev


def _compute_peak_close(
    holding: Holding,
    code_hist: pd.DataFrame,
    trade_date: str,
    current_close: Optional[float],
    include_trade_date: bool,
) -> Optional[float]:
    candidates: list[float] = []
    if holding.peak_close is not None:
        hp = _opt_float(holding.peak_close)
        if hp is not None and hp > 0.0:
            candidates.append(hp)

    if not code_hist.empty:
        td_series = code_hist["trade_date"].astype(str)
        if include_trade_date:
            mask = (td_series >= str(holding.entry_date)) & (td_series <= str(trade_date))
        else:
            mask = (td_series >= str(holding.entry_date)) & (td_series < str(trade_date))
        hist_closes = pd.to_numeric(code_hist.loc[mask, "close"], errors="coerce").dropna()
        if not hist_closes.empty:
            max_hist = _opt_float(hist_closes.max())
            if max_hist is not None and max_hist > 0.0:
                candidates.append(max_hist)

    if include_trade_date and current_close is not None and current_close > 0.0:
        candidates.append(current_close)

    return max(candidates) if candidates else None


def _evaluate_cond1_1230_ma10(
    price_1230: Optional[float],
    ma10_1230: Optional[float],
    open_price: Optional[float],
    holding_days: int,
    is_disposition: bool,
    cfg: StrategyConfig,
) -> tuple[bool, str]:
    """Evaluate Condition 1: 12:30 intraday price < 10MA (no red/black candle restriction)."""
    if is_disposition and cfg.exempt_disposition_momentum_exit:
        return False, "處置豁免暫停"
    if holding_days < cfg.min_holding_days_for_momentum_exit:
        return False, f"未滿{cfg.min_holding_days_for_momentum_exit}日({holding_days}日)"
    if price_1230 is None or ma10_1230 is None:
        return False, "無12:30資料"

    broken = price_1230 < ma10_1230
    if cfg.ma10_require_black_candle:
        broken = broken and (open_price is not None) and (price_1230 < open_price)

    if broken:
        return True, "🟠 觸發(12:30破10MA)"
    return False, "未觸發"


def _resolve_final_action(
    hard_stop_triggered: bool,
    is_disposition: bool,
    cond1_triggered: bool,
    cond2_triggered: bool,
    cond3_triggered: bool,
    cfg: StrategyConfig,
) -> str:
    if hard_stop_triggered:
        return "🔴 立即硬停損出場"
    if is_disposition and cfg.exempt_disposition_momentum_exit:
        return "🛡️ 處置豁免續抱(僅保留-15%硬停損)"
    if cond1_triggered or cond2_triggered or cond3_triggered:
        return "🟠 次交易日(T+1)開盤市價出場"
    return "🟢 續抱"


def evaluate_intraday_1230_exits(
    holdings: Sequence[Holding],
    trade_date: str,
    intraday_checks: Optional[dict[str, Intraday1230Check] | Sequence[Intraday1230Check]] = None,
    dispositions: Optional[dict[str, DispositionRecord]] = None,
    config: Optional[StrategyConfig] = None,
    *,
    stock_df: Optional[pd.DataFrame] = None,
    trading_dates: Optional[Sequence[str]] = None,
    snapshots: Optional[dict[str, dict[str, Any]]] = None,
) -> list[HoldingExitResult]:
    """Evaluate 12:30 intraday exits (hard stop -15% and 12:30 break 10MA).

    Condition 2 (post-market long black) and Condition 3 (post-market drawdown
    from peak) are deferred to the 21:00 post-market evaluation.
    """
    cfg = config or StrategyConfig()
    if not holdings:
        return []

    checks_map = _normalize_checks_map(intraday_checks)
    snap_map = {str(k).strip(): v for k, v in (snapshots or {}).items()}

    # Build available trading dates set (always include today's active trade_date)
    available_dates: Optional[set[str]] = None
    if trading_dates is not None and len(trading_dates) > 0:
        available_dates = {str(d) for d in trading_dates} | {str(trade_date)}
    elif stock_df is not None and not stock_df.empty and "trade_date" in stock_df.columns:
        available_dates = set(stock_df["trade_date"].astype(str).unique()) | {str(trade_date)}

    # Index historical rows per holding code for name/MA10/peak lookups
    hist_by_code: dict[str, pd.DataFrame] = {}
    if stock_df is not None and not stock_df.empty:
        holding_codes = {str(h.code).strip() for h in holdings}
        sub = stock_df.copy()
        sub["code"] = sub["code"].astype(str).str.strip()
        sub = sub[sub["code"].isin(holding_codes)].sort_values(
            ["code", "trade_date"], kind="mergesort"
        )
        for code, grp in sub.groupby("code", sort=False):
            hist_by_code[str(code)] = grp

    results: list[HoldingExitResult] = []

    for h in holdings:
        code = str(h.code).strip()
        chk = checks_map.get(code)
        snap = snap_map.get(code, {})
        code_hist = hist_by_code.get(code, pd.DataFrame())

        name = str(snap.get("name") or "").strip()
        if not name and not code_hist.empty and "name" in code_hist.columns:
            valid_names = code_hist["name"].dropna().astype(str).str.strip()
            valid_names = valid_names[valid_names != ""]
            if not valid_names.empty:
                name = str(valid_names.iloc[-1])

        holding_days = _resolve_holding_days(h.entry_date, trade_date, available_dates)
        is_disposition, disposition_status = _resolve_disposition(
            code, trade_date, dispositions, chk
        )

        price_1230 = _opt_float(chk.price_1230) if chk is not None else _opt_float(snap.get("close"))
        intraday_low = _opt_float(chk.intraday_low) if chk is not None else None
        snap_low = _opt_float(snap.get("low"))
        if intraday_low is None:
            intraday_low = snap_low
        elif snap_low is not None:
            intraday_low = min(intraday_low, snap_low)
        if intraday_low is None:
            intraday_low = price_1230

        open_price = _opt_float(snap.get("open"))
        high_price = _opt_float(snap.get("high"))
        limit_down = _opt_float(snap.get("limit_down"))

        fallback_ma10_live, fallback_ma10_prev = _compute_prior_ma10_context(
            code_hist, trade_date, price_1230, ma10_window=cfg.ma10_window
        )
        ma10_1230 = (
            _opt_float(chk.ma10_live)
            if (chk is not None and _opt_float(chk.ma10_live) is not None)
            else fallback_ma10_live
        )
        ma10_prev = (
            _opt_float(chk.ma10_prev)
            if (chk is not None and _opt_float(chk.ma10_prev) is not None)
            else fallback_ma10_prev
        )

        hard_stop_price, hard_stop_triggered, hard_stop_note = _evaluate_hard_stop(
            entry_cost=h.entry_cost,
            intraday_low=intraday_low,
            open_price=open_price,
            high_price=high_price,
            limit_down=limit_down,
            cfg=cfg,
        )

        cond1_triggered, cond1_status = _evaluate_cond1_1230_ma10(
            price_1230=price_1230,
            ma10_1230=ma10_1230,
            open_price=open_price,
            holding_days=holding_days,
            is_disposition=is_disposition,
            cfg=cfg,
        )

        unrealized_return = (
            (price_1230 / h.entry_cost - 1.0)
            if (price_1230 is not None and h.entry_cost > 0.0)
            else None
        )

        peak_close = _compute_peak_close(
            h, code_hist, trade_date, current_close=None, include_trade_date=False
        )
        peak_return = (
            (peak_close / h.entry_cost - 1.0)
            if (peak_close is not None and h.entry_cost > 0.0)
            else None
        )
        drawdown_from_peak = (
            (price_1230 / peak_close - 1.0)
            if (price_1230 is not None and peak_close is not None and peak_close > 0.0)
            else None
        )

        final_action = _resolve_final_action(
            hard_stop_triggered=hard_stop_triggered,
            is_disposition=is_disposition,
            cond1_triggered=cond1_triggered,
            cond2_triggered=False,
            cond3_triggered=False,
            cfg=cfg,
        )

        results.append(
            HoldingExitResult(
                code=code,
                name=name,
                entry_date=h.entry_date,
                holding_days=holding_days,
                entry_cost=float(h.entry_cost),
                close_price=price_1230,
                intraday_low=intraday_low,
                unrealized_return=unrealized_return,
                hard_stop_price=hard_stop_price,
                hard_stop_triggered=hard_stop_triggered,
                hard_stop_note=hard_stop_note,
                disposition_status=disposition_status,
                is_disposition=is_disposition,
                price_1230=price_1230,
                ma10_1230=ma10_1230,
                ma10_prev=ma10_prev,
                cond1_1230_ma10_status=cond1_status,
                cond1_triggered=cond1_triggered,
                prev_rsi6=None,
                daily_return=None,
                vol_ratio=None,
                cond2_long_black_status="盤後判定",
                cond2_triggered=False,
                peak_close=peak_close,
                peak_return=peak_return,
                drawdown_from_peak=drawdown_from_peak,
                cond3_drawdown_status="盤後判定",
                cond3_triggered=False,
                final_action=final_action,
            )
        )

    return results


def evaluate_postmarket_exits(
    holdings: Sequence[Holding],
    stock_df: pd.DataFrame,
    trade_date: str,
    intraday_checks: Optional[dict[str, Intraday1230Check] | Sequence[Intraday1230Check]] = None,
    dispositions: Optional[dict[str, DispositionRecord]] = None,
    config: Optional[StrategyConfig] = None,
    *,
    trading_dates: Optional[Sequence[str]] = None,
    precomputed_indicators: bool = False,
) -> list[HoldingExitResult]:
    """Evaluate full post-market (21:00) exits combining hard stop + Conditions 1, 2, and 3."""
    cfg = config or StrategyConfig()
    if not holdings:
        return []

    checks_map = _normalize_checks_map(intraday_checks)

    # Extract full market trading calendar BEFORE filtering stock_df down to holding codes
    available_dates: Optional[set[str]] = None
    if trading_dates is not None and len(trading_dates) > 0:
        available_dates = {str(d) for d in trading_dates} | {str(trade_date)}
    elif not stock_df.empty and "trade_date" in stock_df.columns:
        available_dates = set(stock_df["trade_date"].astype(str).unique()) | {str(trade_date)}

    holding_codes = {str(h.code).strip() for h in holdings}
    hist_by_code: dict[str, pd.DataFrame] = {}

    if not stock_df.empty:
        sub = stock_df.copy()
        sub["code"] = sub["code"].astype(str).str.strip()
        sub = sub[sub["code"].isin(holding_codes)].copy()
        if not sub.empty:
            has_all = precomputed_indicators and all(
                col in sub.columns for col in _REQUIRED_EXIT_INDICATOR_COLS
            )
            ind_sub = (
                sub.sort_values(["code", "trade_date"], kind="mergesort")
                if has_all
                else compute_stock_indicators(sub)
            )
            for code, grp in ind_sub.groupby("code", sort=False):
                hist_by_code[str(code)] = grp

    results: list[HoldingExitResult] = []

    for h in holdings:
        code = str(h.code).strip()
        chk = checks_map.get(code)
        code_hist = hist_by_code.get(code, pd.DataFrame())

        today_row: Optional[pd.Series] = None
        if not code_hist.empty:
            day_matches = code_hist[code_hist["trade_date"].astype(str) == str(trade_date)]
            if not day_matches.empty:
                today_row = day_matches.iloc[-1]

        name = ""
        if today_row is not None and "name" in today_row.index:
            name = str(today_row.get("name") or "").strip()
        if not name and not code_hist.empty and "name" in code_hist.columns:
            valid_names = code_hist["name"].dropna().astype(str).str.strip()
            valid_names = valid_names[valid_names != ""]
            if not valid_names.empty:
                name = str(valid_names.iloc[-1])

        holding_days = _resolve_holding_days(h.entry_date, trade_date, available_dates)
        is_disposition, disposition_status = _resolve_disposition(
            code, trade_date, dispositions, chk
        )

        open_price = _opt_float(today_row["open"]) if (today_row is not None and "open" in today_row.index) else None
        high_price = _opt_float(today_row["high"]) if (today_row is not None and "high" in today_row.index) else None
        low_price = _opt_float(today_row["low"]) if (today_row is not None and "low" in today_row.index) else None
        close_price = _opt_float(today_row["close"]) if (today_row is not None and "close" in today_row.index) else None
        limit_down = (
            _opt_float(today_row["limit_down"])
            if (today_row is not None and "limit_down" in today_row.index)
            else None
        )

        chk_low = _opt_float(chk.intraday_low) if chk is not None else None
        if low_price is not None and chk_low is not None:
            intraday_low: Optional[float] = min(low_price, chk_low)
        else:
            intraday_low = low_price if low_price is not None else chk_low

        hard_stop_price, hard_stop_triggered, hard_stop_note = _evaluate_hard_stop(
            entry_cost=h.entry_cost,
            intraday_low=intraday_low,
            open_price=open_price,
            high_price=high_price,
            limit_down=limit_down,
            cfg=cfg,
        )

        unrealized_return = (
            (close_price / h.entry_cost - 1.0)
            if (close_price is not None and h.entry_cost > 0.0)
            else None
        )

        # Condition 1: 12:30 break 10MA
        price_1230 = _opt_float(chk.price_1230) if chk is not None else None
        fallback_ma10_live, fallback_ma10_prev = _compute_prior_ma10_context(
            code_hist, trade_date, price_1230, ma10_window=cfg.ma10_window
        )
        ma10_1230 = (
            _opt_float(chk.ma10_live)
            if (chk is not None and _opt_float(chk.ma10_live) is not None)
            else fallback_ma10_live
        )
        row_prev_ma10 = (
            _opt_float(today_row["prev_ma10"])
            if (today_row is not None and "prev_ma10" in today_row.index)
            else None
        )
        ma10_prev = (
            _opt_float(chk.ma10_prev)
            if (chk is not None and _opt_float(chk.ma10_prev) is not None)
            else (row_prev_ma10 if row_prev_ma10 is not None else fallback_ma10_prev)
        )

        cond1_triggered, cond1_status = _evaluate_cond1_1230_ma10(
            price_1230=price_1230,
            ma10_1230=ma10_1230,
            open_price=open_price,
            holding_days=holding_days,
            is_disposition=is_disposition,
            cfg=cfg,
        )

        # Condition 2: high-level heavy-volume long black candle (post-market)
        prev_rsi6 = (
            _opt_float(today_row["prev_rsi6"])
            if (today_row is not None and "prev_rsi6" in today_row.index)
            else None
        )
        daily_return = (
            _opt_float(today_row["daily_return"])
            if (today_row is not None and "daily_return" in today_row.index)
            else None
        )
        volume = (
            _opt_float(today_row["volume"])
            if (today_row is not None and "volume" in today_row.index)
            else None
        )
        ma_vol20 = (
            _opt_float(today_row["ma_vol20"])
            if (today_row is not None and "ma_vol20" in today_row.index)
            else None
        )
        vol_ratio = (
            (volume / ma_vol20)
            if (volume is not None and ma_vol20 is not None and ma_vol20 > 0.0)
            else None
        )

        if is_disposition and cfg.exempt_disposition_momentum_exit:
            cond2_triggered = False
            cond2_status = "處置豁免暫停"
        elif holding_days < cfg.min_holding_days_for_momentum_exit:
            cond2_triggered = False
            cond2_status = f"未滿{cfg.min_holding_days_for_momentum_exit}日({holding_days}日)"
        elif (
            prev_rsi6 is None
            or open_price is None
            or close_price is None
            or daily_return is None
            or vol_ratio is None
        ):
            cond2_triggered = False
            cond2_status = "資料不足"
        else:
            is_black = (close_price < open_price) if cfg.cond2_require_black_candle else True
            hit_c2 = (
                prev_rsi6 >= cfg.cond2_prev_rsi6_min - _EPS
                and is_black
                and daily_return <= cfg.cond2_max_daily_return + _EPS
                and vol_ratio >= cfg.cond2_min_vol_ratio - _EPS
            )
            if hit_c2:
                cond2_triggered = True
                cond2_status = "🟠 觸發(高檔爆量長黑)"
            else:
                cond2_triggered = False
                cond2_status = "未觸發"

        # Condition 3: profit drawdown from holding peak close (post-market)
        peak_close = _compute_peak_close(
            h, code_hist, trade_date, current_close=close_price, include_trade_date=True
        )
        peak_return = (
            (peak_close / h.entry_cost - 1.0)
            if (peak_close is not None and h.entry_cost > 0.0)
            else None
        )
        drawdown_from_peak = (
            (close_price / peak_close - 1.0)
            if (close_price is not None and peak_close is not None and peak_close > 0.0)
            else None
        )

        if is_disposition and cfg.exempt_disposition_momentum_exit:
            cond3_triggered = False
            cond3_status = "處置豁免暫停"
        elif holding_days < cfg.min_holding_days_for_momentum_exit:
            cond3_triggered = False
            cond3_status = f"未滿{cfg.min_holding_days_for_momentum_exit}日({holding_days}日)"
        elif peak_return is None or drawdown_from_peak is None:
            cond3_triggered = False
            cond3_status = "資料不足"
        else:
            hit_c3 = (
                peak_return >= cfg.cond3_min_peak_return - _EPS
                and drawdown_from_peak <= -cfg.cond3_min_drawdown_from_peak + _EPS
            )
            if hit_c3:
                cond3_triggered = True
                cond3_status = "🟠 觸發(高點獲利回吐)"
            else:
                cond3_triggered = False
                cond3_status = "未觸發"

        final_action = _resolve_final_action(
            hard_stop_triggered=hard_stop_triggered,
            is_disposition=is_disposition,
            cond1_triggered=cond1_triggered,
            cond2_triggered=cond2_triggered,
            cond3_triggered=cond3_triggered,
            cfg=cfg,
        )

        results.append(
            HoldingExitResult(
                code=code,
                name=name,
                entry_date=h.entry_date,
                holding_days=holding_days,
                entry_cost=float(h.entry_cost),
                close_price=close_price,
                intraday_low=intraday_low,
                unrealized_return=unrealized_return,
                hard_stop_price=hard_stop_price,
                hard_stop_triggered=hard_stop_triggered,
                hard_stop_note=hard_stop_note,
                disposition_status=disposition_status,
                is_disposition=is_disposition,
                price_1230=price_1230,
                ma10_1230=ma10_1230,
                ma10_prev=ma10_prev,
                cond1_1230_ma10_status=cond1_status,
                cond1_triggered=cond1_triggered,
                prev_rsi6=prev_rsi6,
                daily_return=daily_return,
                vol_ratio=vol_ratio,
                cond2_long_black_status=cond2_status,
                cond2_triggered=cond2_triggered,
                peak_close=peak_close,
                peak_return=peak_return,
                drawdown_from_peak=drawdown_from_peak,
                cond3_drawdown_status=cond3_status,
                cond3_triggered=cond3_triggered,
                final_action=final_action,
            )
        )

    return results
