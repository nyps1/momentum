"""Post-market momentum stock screener (Base filters + Entry A / Entry B)."""

from __future__ import annotations

import math
from typing import Optional

import numpy as np
import pandas as pd

from momentum.models import (
    DispositionRecord,
    MarketRegimeDay,
    ScreenerCandidate,
    StrategyConfig,
)
from momentum.strategy.indicators import compute_stock_indicators

_EPS = 1e-12

_REQUIRED_INDICATOR_COLS = (
    "ma20",
    "ma60",
    "ma240",
    "prev_close",
    "prev_ma60",
    "prev_ma240",
    "avg_amount_5d",
    "ma_vol20",
    "high_60d",
    "low_20d",
    "ret_20d",
    "ret_60d",
    "daily_return",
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


def _is_disposition_active(rec: Optional[DispositionRecord], trade_date: str) -> bool:
    if rec is None:
        return False
    if rec.start_date and rec.end_date:
        return str(rec.start_date) <= str(trade_date) <= str(rec.end_date)
    return True


def _format_disposition_status(rec: Optional[DispositionRecord], trade_date: str) -> str:
    if not _is_disposition_active(rec, trade_date):
        return "正常"
    assert rec is not None
    if rec.start_date and rec.end_date:
        return f"處置中 ({rec.start_date}~{rec.end_date})"
    return "處置中"


def screen_stocks(
    stock_df: pd.DataFrame,
    trade_date: str,
    regime_today: Optional[MarketRegimeDay],
    dispositions: Optional[dict[str, DispositionRecord]] = None,
    config: Optional[StrategyConfig] = None,
    *,
    precomputed_indicators: bool = False,
) -> list[ScreenerCandidate]:
    """Screen stocks and ETFs on ``trade_date`` for Entry A (priority) or Entry B.

    Cross-sectional RS percentile ranks are computed across all stocks/ETFs on
    ``trade_date`` with valid ``ret_20d`` and ``ret_60d`` prior to liquidity and
    trend filtering.
    """
    cfg = config or StrategyConfig()
    disp_map = dispositions or {}

    if stock_df.empty:
        return []

    work_df = stock_df.copy()
    work_df["code"] = work_df["code"].astype(str).str.strip()

    # Filter configured universe (STOCK / ETF) before RS ranking
    if "asset_type" in work_df.columns:
        allowed_types: set[str] = set()
        if cfg.include_stock:
            allowed_types.add("STOCK")
        if cfg.include_etf:
            allowed_types.add("ETF")
        if not allowed_types:
            return []
        work_df = work_df[work_df["asset_type"].astype(str).str.upper().isin(allowed_types)]
        if work_df.empty:
            return []

    has_all_indicators = precomputed_indicators and all(
        col in work_df.columns for col in _REQUIRED_INDICATOR_COLS
    )
    ind_df = work_df if has_all_indicators else compute_stock_indicators(work_df)

    day_df = ind_df[ind_df["trade_date"].astype(str) == str(trade_date)].copy()
    if day_df.empty:
        return []

    # Cross-sectional RS percentile ranks across all rows with valid ret_20d & ret_60d
    ret20 = pd.to_numeric(day_df["ret_20d"], errors="coerce").astype(float)
    ret60 = pd.to_numeric(day_df["ret_60d"], errors="coerce").astype(float)
    valid_rs_mask = np.isfinite(ret20) & np.isfinite(ret60)

    rs_pool = day_df.loc[valid_rs_mask].copy()
    if rs_pool.empty:
        return []

    rs_pool["rank_20d"] = rs_pool["ret_20d"].rank(pct=True, method="average")
    rs_pool["rank_60d"] = rs_pool["ret_60d"].rank(pct=True, method="average")
    rs_pool["rs_score"] = (
        cfg.rs_weight_20d * rs_pool["rank_20d"] + cfg.rs_weight_60d * rs_pool["rank_60d"]
    )

    s1_allow = bool(regime_today.s1_allow_entry) if regime_today is not None else True
    s2_allow = bool(regime_today.s2_allow_entry) if regime_today is not None else False
    s3_allow = bool(regime_today.s3_allow_entry) if regime_today is not None else False

    breakout_mas = set(cfg.entry_b_breakout_mas)
    has_name_col = "name" in rs_pool.columns
    has_asset_col = "asset_type" in rs_pool.columns
    has_limit_up_col = "limit_up" in rs_pool.columns

    matched: list[ScreenerCandidate] = []

    for row in rs_pool.itertuples(index=False):
        close = _opt_float(getattr(row, "close", None))
        ma20 = _opt_float(getattr(row, "ma20", None))
        avg_amount_5d = _opt_float(getattr(row, "avg_amount_5d", None))
        rs_score = _opt_float(getattr(row, "rs_score", None))
        volume = _opt_float(getattr(row, "volume", None))
        ma_vol20 = _opt_float(getattr(row, "ma_vol20", None))
        daily_return = _opt_float(getattr(row, "daily_return", None))

        # Base filters: liquidity >= 30M, RS >= 0.75, close > 20MA
        if (
            close is None
            or ma20 is None
            or ma20 <= 0.0
            or avg_amount_5d is None
            or rs_score is None
            or volume is None
            or ma_vol20 is None
            or ma_vol20 <= 0.0
            or daily_return is None
        ):
            continue

        if avg_amount_5d < cfg.min_avg_amount_5d - _EPS:
            continue
        if rs_score < cfg.min_rs_score - _EPS:
            continue
        if not (close > ma20):
            continue

        high_60d = _opt_float(getattr(row, "high_60d", None))
        low_20d = _opt_float(getattr(row, "low_20d", None))
        prev_close = _opt_float(getattr(row, "prev_close", None))
        ma60 = _opt_float(getattr(row, "ma60", None))
        prev_ma60 = _opt_float(getattr(row, "prev_ma60", None))
        ma240 = _opt_float(getattr(row, "ma240", None))
        prev_ma240 = _opt_float(getattr(row, "prev_ma240", None))

        dist_ma20 = close / ma20 - 1.0
        dist_low20 = (close / low_20d - 1.0) if (low_20d is not None and low_20d > 0.0) else float("nan")
        ratio_high60 = (close / high_60d) if (high_60d is not None and high_60d > 0.0) else float("nan")
        vol_ratio = volume / ma_vol20

        # Entry A (priority)
        cond_a1 = (
            high_60d is not None
            and high_60d > 0.0
            and close >= cfg.entry_a_near_high60_ratio * high_60d - _EPS * high_60d
        )
        cond_a2_ma20 = (
            (cfg.entry_a_dist_ma20_min - _EPS)
            <= dist_ma20
            <= (cfg.entry_a_dist_ma20_max + _EPS)
        )
        cond_a2_low20 = (
            not math.isnan(dist_low20)
            and (cfg.entry_a_dist_low20_min - _EPS)
            <= dist_low20
            <= (cfg.entry_a_dist_low20_max + _EPS)
            and dist_ma20 >= (cfg.entry_a_dist_low20_ma20_min - _EPS)
        )
        cond_a2 = cond_a2_ma20 or cond_a2_low20
        cond_a3 = (
            daily_return >= cfg.entry_a_min_daily_return - _EPS
            and vol_ratio >= cfg.entry_a_min_vol_ratio - _EPS
        )
        match_a = cond_a1 and cond_a2 and cond_a3

        # Entry B
        break_60 = (
            60 in breakout_mas
            and prev_close is not None
            and prev_ma60 is not None
            and ma60 is not None
            and prev_close <= prev_ma60 + _EPS * max(1.0, abs(prev_ma60))
            and close > ma60
        )
        break_240 = (
            240 in breakout_mas
            and prev_close is not None
            and prev_ma240 is not None
            and ma240 is not None
            and prev_close <= prev_ma240 + _EPS * max(1.0, abs(prev_ma240))
            and close > ma240
        )
        cond_b1 = break_60 or break_240
        cond_b2 = (
            daily_return >= cfg.entry_b_min_daily_return - _EPS
            and vol_ratio >= cfg.entry_b_min_vol_ratio - _EPS
        )
        match_b = cond_b1 and cond_b2

        if not (match_a or match_b):
            continue

        detail_parts: list[str] = []
        if match_a:
            a_range_parts: list[str] = []
            if cond_a2_ma20:
                a_range_parts.append("距20MA(10~22%)")
            if cond_a2_low20:
                a_range_parts.append("距20日低點(12~24%)且站穩20MA>=8%")
            detail_parts.append(
                f"A:60日新高區+{'/'.join(a_range_parts)}+量價確認"
            )
        if match_b:
            b_mas: list[str] = []
            if break_60:
                b_mas.append("60MA")
            if break_240:
                b_mas.append("240MA")
            detail_parts.append(f"B:突破{'+'.join(b_mas)}+量價確認")

        if match_a and match_b:
            trigger_type = "條件A+B（A優先）"
        elif match_a:
            trigger_type = "條件A（新高追價）"
        else:
            trigger_type = "條件B（突破均線）"

        # Limit-up warning
        limit_up = _opt_float(getattr(row, "limit_up", None)) if has_limit_up_col else None
        if limit_up is not None and limit_up > 0.0:
            is_limit_up = close >= limit_up - 1e-6
        else:
            is_limit_up = daily_return >= cfg.limit_up_return_fallback - _EPS
        limit_up_warning = "⚠️ 漲停（明日留意一字鎖）" if is_limit_up else ""

        code = str(row.code).strip()
        name = str(getattr(row, "name", "") or "").strip() if has_name_col else ""
        asset_type = str(getattr(row, "asset_type", "STOCK") or "STOCK").strip() if has_asset_col else "STOCK"
        disposition_status = _format_disposition_status(disp_map.get(code), trade_date)

        matched.append(
            ScreenerCandidate(
                rank=0,
                code=code,
                name=name,
                asset_type=asset_type,
                s1_allow=s1_allow,
                s2_allow=s2_allow,
                s3_allow=s3_allow,
                trigger_type=trigger_type,
                trigger_detail="；".join(detail_parts),
                rs_score=float(rs_score),
                rank_20d=float(row.rank_20d),
                rank_60d=float(row.rank_60d),
                ret_20d=float(row.ret_20d),
                ret_60d=float(row.ret_60d),
                close=float(close),
                daily_return=float(daily_return),
                avg_amount_5d_wan=float(avg_amount_5d / 10_000.0),
                volume_lots=float(volume / 1_000.0),
                ma_vol20_lots=float(ma_vol20 / 1_000.0),
                vol_ratio=float(vol_ratio),
                ma20=float(ma20),
                dist_ma20=float(dist_ma20),
                dist_low20=float(dist_low20),
                ratio_high60=float(ratio_high60),
                ma60=ma60,
                ma240=ma240,
                limit_up_warning=limit_up_warning,
                disposition_status=disposition_status,
            )
        )

    # Sort descending by rs_score (deterministic tie-break: ret_20d desc, code asc)
    matched.sort(key=lambda c: (-c.rs_score, -c.ret_20d, c.code))
    for idx, candidate in enumerate(matched, start=1):
        candidate.rank = idx

    return matched
