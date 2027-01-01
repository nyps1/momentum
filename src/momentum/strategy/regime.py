"""Market regime evaluation for Strategies 1, 2, and 3 (multi-MA bounce unlock state machine)."""

from __future__ import annotations

import math
from typing import Optional

import pandas as pd

from momentum.models import MarketRegimeDay, StrategyConfig
from momentum.strategy.indicators import compute_taiex_mas

_EPS = 1e-12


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


def _is_lower_ma_bounce(
    open_price: float,
    high: float,
    low: float,
    close: float,
    ma_val: Optional[float],
    config: StrategyConfig,
) -> bool:
    """Return True if bar touches a lower MA, closes back above it, and shows bounce/lower shadow."""
    if ma_val is None or ma_val <= 0.0:
        return False

    touched = low <= ma_val * (1.0 + config.s3_touch_tolerance) + _EPS * ma_val
    reclaimed = close > ma_val
    if not (touched and reclaimed):
        return False

    amplitude = high - low
    lower_shadow = min(open_price, close) - low
    has_lower_shadow = (amplitude > 0.0) and (
        (lower_shadow / amplitude) >= config.s3_lower_shadow_ratio_min - _EPS
    )
    has_rebound = (low > 0.0) and (
        (close / low - 1.0) >= config.s3_rebound_from_low_min - _EPS
    )
    return has_lower_shadow or has_rebound


def _find_touched_overhead_ma(
    high: float,
    close: float,
    ma_map: dict[int, Optional[float]],
    active_unlock_ma: Optional[int],
    config: StrategyConfig,
) -> Optional[int]:
    """Find the closest overhead major MA touched by today's high without closing above it."""
    active_val = ma_map.get(active_unlock_ma) if active_unlock_ma is not None else None
    candidates: list[tuple[float, int]] = []

    for m in sorted(config.s3_major_mas):
        if active_unlock_ma is not None and m == active_unlock_ma:
            continue
        mv = ma_map.get(m)
        if mv is None or mv <= 0.0:
            continue
        is_overhead = (
            active_unlock_ma is None
            or m < active_unlock_ma
            or (active_val is not None and mv > active_val)
        )
        if not is_overhead:
            continue

        touched = high >= mv * (1.0 - config.s3_touch_tolerance) - _EPS * mv
        failed_close = close <= mv + _EPS * mv
        if touched and failed_close:
            candidates.append((mv, m))

    if not candidates:
        return None
    # Pick the lowest overhead ceiling encountered first from below (tie-break smaller window).
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][1]


def evaluate_market_regime(
    taiex_df: pd.DataFrame,
    config: Optional[StrategyConfig] = None,
) -> list[MarketRegimeDay]:
    """Evaluate daily market regime lights for Strategies 1, 2, and 3 chronologically.

    Notes on Strategy 3 multi-MA ladder tie-breaking:
    - If multiple qualifying lower MAs (> ``min_next_unlock_ma``) are touched and reclaimed
      with bounce on the same trading day, the largest qualifying MA window is selected as
      ``pending_unlock_ma`` so subsequent ladder step-up is conservative and deterministic.
    - Existing ``ma{w}`` columns on ``taiex_df`` (e.g. from synthetic tests) are preserved;
      any missing MA windows or ``daily_return`` are computed automatically.
    """
    cfg = config or StrategyConfig()
    if taiex_df.empty:
        return []

    required_windows = tuple(
        sorted(
            set(cfg.s3_major_mas)
            | set(cfg.s3_lower_unlock_mas)
            | {cfg.s2_ma_window, 60, 120, 240, 480, 720, 1200}
        )
    )

    df = taiex_df.copy()
    df = df.sort_values("trade_date", kind="mergesort").reset_index(drop=True)
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)

    missing_windows = tuple(w for w in required_windows if f"ma{w}" not in df.columns)
    need_ret = "daily_return" not in df.columns
    if missing_windows or need_ret:
        computed = compute_taiex_mas(df[["trade_date", "open", "high", "low", "close"]], windows=missing_windows)
        if need_ret:
            df["daily_return"] = computed["daily_return"]
        for w in missing_windows:
            df[f"ma{w}"] = computed[f"ma{w}"]

    # Strategy 3 persistent state machine variables
    state: str = "INIT"  # INIT | GREEN_NORMAL | RED_STOPPED | YELLOW_UNLOCKED
    pending_unlock_ma: Optional[int] = None
    active_unlock_ma: Optional[int] = None
    min_next_unlock_ma: Optional[int] = None
    overhead_ma: Optional[int] = None
    overhead_fail_streak: int = 0

    results: list[MarketRegimeDay] = []
    lower_mas_sorted = sorted(cfg.s3_lower_unlock_mas)

    for row in df.itertuples(index=False):
        trade_date = str(row.trade_date)
        open_p = float(row.open)
        high_p = float(row.high)
        low_p = float(row.low)
        close_p = float(row.close)
        daily_ret = _opt_float(getattr(row, "daily_return", None))

        ma_map: dict[int, Optional[float]] = {
            w: _opt_float(getattr(row, f"ma{w}", None)) for w in required_windows
        }
        ma60 = ma_map.get(60)
        s2_ma = ma_map.get(cfg.s2_ma_window)

        # Strategy 1: always open
        s1_light = "🟢 常態開燈"
        s1_allow_entry = True

        # Strategy 2: TAIEX close > 60MA
        if s2_ma is None:
            s2_light = "🔴 資料不足"
            s2_allow_entry = False
        elif close_p > s2_ma:
            s2_light = "🟢 允許開新倉"
            s2_allow_entry = True
        else:
            s2_light = "🔴 禁止開新倉"
            s2_allow_entry = False

        # Strategy 3: multi-MA bounce unlock state machine
        if ma60 is None:
            results.append(
                MarketRegimeDay(
                    trade_date=trade_date,
                    open=open_p,
                    high=high_p,
                    low=low_p,
                    close=close_p,
                    daily_return=daily_ret,
                    ma60=ma_map.get(60),
                    ma120=ma_map.get(120),
                    ma240=ma_map.get(240),
                    ma480=ma_map.get(480),
                    ma720=ma_map.get(720),
                    ma1200=ma_map.get(1200),
                    s1_light=s1_light,
                    s1_allow_entry=s1_allow_entry,
                    s2_light=s2_light,
                    s2_allow_entry=s2_allow_entry,
                    s3_light="🔴 資料不足",
                    s3_allow_entry=False,
                    s3_state_code="INSUFFICIENT_DATA",
                    s3_unlock_ma=None,
                    s3_next_unlock_min_ma=None,
                    s3_overhead_ma=None,
                    s3_overhead_fail_streak=0,
                    s3_event="",
                )
            )
            continue

        events: list[str] = []

        # Start of day t: activate pending T+1 unlock from day t-1
        if pending_unlock_ma is not None:
            state = "YELLOW_UNLOCKED"
            active_unlock_ma = pending_unlock_ma
            pending_unlock_ma = None
            overhead_ma = None
            overhead_fail_streak = 0
            events.append(f"前日收腳解鎖生效 (active {active_unlock_ma}MA)")

        day_overhead_ma: Optional[int] = overhead_ma
        day_overhead_fail_streak: int = overhead_fail_streak

        # Step 1: Closing above 60MA ALWAYS resets immediately to GREEN_NORMAL
        if close_p > ma60:
            if state in ("RED_STOPPED", "YELLOW_UNLOCKED"):
                events.append("收盤站回60MA→重置常態開燈")
            state = "GREEN_NORMAL"
            active_unlock_ma = None
            min_next_unlock_ma = None
            pending_unlock_ma = None
            overhead_ma = None
            overhead_fail_streak = 0
            day_overhead_ma = None
            day_overhead_fail_streak = 0

            s3_light = "🟢 常態開燈"
            s3_allow_entry = True
            s3_state_code = "GREEN_NORMAL"
        else:
            # Close <= 60MA
            if state in ("INIT", "GREEN_NORMAL"):
                state = "RED_STOPPED"
                active_unlock_ma = None
                overhead_ma = None
                overhead_fail_streak = 0
                day_overhead_ma = None
                day_overhead_fail_streak = 0
                events.append("跌破60MA停止開新倉")
            elif state == "YELLOW_UNLOCKED":
                # 1. Overhead resistance 3-day failure tracking
                if overhead_ma is not None:
                    ov_val = ma_map.get(overhead_ma)
                    if ov_val is not None and close_p <= ov_val + _EPS * ov_val:
                        overhead_fail_streak += 1
                    else:
                        cleared_ma = overhead_ma
                        overhead_ma = None
                        overhead_fail_streak = 0
                        events.append(f"收盤站上{cleared_ma}MA(解除壓力計數)")
                        # Check whether today also touched a higher overhead MA
                        new_ov = _find_touched_overhead_ma(
                            high_p, close_p, ma_map, active_unlock_ma, cfg
                        )
                        if new_ov is not None:
                            overhead_ma = new_ov
                            overhead_fail_streak = 1
                            events.append(
                                f"觸碰上方{overhead_ma}MA未站上(1/{cfg.s3_overhead_fail_days})"
                            )
                else:
                    new_ov = _find_touched_overhead_ma(
                        high_p, close_p, ma_map, active_unlock_ma, cfg
                    )
                    if new_ov is not None:
                        overhead_ma = new_ov
                        overhead_fail_streak = 1
                        events.append(
                            f"觸碰上方{overhead_ma}MA未站上(1/{cfg.s3_overhead_fail_days})"
                        )

                day_overhead_ma = overhead_ma
                day_overhead_fail_streak = overhead_fail_streak

                if (
                    overhead_ma is not None
                    and overhead_fail_streak >= cfg.s3_overhead_fail_days
                ):
                    failed_ma = overhead_ma
                    min_next_unlock_ma = active_unlock_ma
                    active_unlock_ma = None
                    state = "RED_STOPPED"
                    events.append(
                        f"碰{failed_ma}MA連{cfg.s3_overhead_fail_days}日未過→再度停止"
                    )
                    # Clear active overhead tracker for subsequent days while preserving today's record
                    overhead_ma = None
                    overhead_fail_streak = 0
                elif cfg.enable_unlock_ma_breakdown_stop and active_unlock_ma is not None:
                    # 2. Optional defensive safeguard: breakdown below active unlock MA
                    unlock_val = ma_map.get(active_unlock_ma)
                    if unlock_val is not None and close_p < unlock_val:
                        broken_ma = active_unlock_ma
                        min_next_unlock_ma = broken_ma
                        active_unlock_ma = None
                        overhead_ma = None
                        overhead_fail_streak = 0
                        day_overhead_ma = None
                        day_overhead_fail_streak = 0
                        state = "RED_STOPPED"
                        events.append(f"收盤跌破解鎖均線{broken_ma}MA→再度停止")

            # Determine today's output & check lower-MA bounce if RED_STOPPED
            if state == "YELLOW_UNLOCKED":
                s3_light = "🟡 反彈解鎖開燈"
                s3_allow_entry = True
                s3_state_code = "YELLOW_UNLOCKED"
            else:
                # RED_STOPPED: check qualifying lower MAs strictly larger than min_next_unlock_ma
                floor_ma = min_next_unlock_ma or 0
                matched_lower_mas = [
                    m
                    for m in lower_mas_sorted
                    if m > floor_ma
                    and _is_lower_ma_bounce(
                        open_p, high_p, low_p, close_p, ma_map.get(m), cfg
                    )
                ]
                if matched_lower_mas:
                    # Pick largest touched & reclaimed MA so ladder progression is conservative
                    matched_ma = max(matched_lower_mas)
                    pending_unlock_ma = matched_ma
                    s3_light = "🔴 觸碰收腳(明日解鎖)"
                    s3_allow_entry = False
                    s3_state_code = "RED_STOPPED"
                    events.append(f"觸碰{matched_ma}MA收腳→明日(T+1)解鎖開燈")
                else:
                    s3_light = "🔴 停止開新倉"
                    s3_allow_entry = False
                    s3_state_code = "RED_STOPPED"

        results.append(
            MarketRegimeDay(
                trade_date=trade_date,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                daily_return=daily_ret,
                ma60=ma_map.get(60),
                ma120=ma_map.get(120),
                ma240=ma_map.get(240),
                ma480=ma_map.get(480),
                ma720=ma_map.get(720),
                ma1200=ma_map.get(1200),
                s1_light=s1_light,
                s1_allow_entry=s1_allow_entry,
                s2_light=s2_light,
                s2_allow_entry=s2_allow_entry,
                s3_light=s3_light,
                s3_allow_entry=s3_allow_entry,
                s3_state_code=s3_state_code,
                s3_unlock_ma=active_unlock_ma,
                s3_next_unlock_min_ma=min_next_unlock_ma,
                s3_overhead_ma=day_overhead_ma,
                s3_overhead_fail_streak=day_overhead_fail_streak,
                s3_event="；".join(events),
            )
        )

    return results
