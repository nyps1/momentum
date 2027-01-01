"""Technical indicator calculations for Taiwan stock momentum strategy."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd


STOCK_INDICATOR_COLUMNS: tuple[str, ...] = (
    "ma10",
    "ma20",
    "ma60",
    "ma240",
    "prev_close",
    "prev_ma10",
    "prev_ma60",
    "prev_ma240",
    "avg_amount_5d",
    "ma_vol20",
    "high_60d",
    "low_20d",
    "ret_20d",
    "ret_60d",
    "daily_return",
    "rsi6",
    "prev_rsi6",
)


def compute_wilder_rsi(closes: pd.Series, period: int = 6) -> pd.Series:
    """Compute exact Wilder's smoothed RSI.

    Initialization uses the simple moving average (SMA) of gains and losses over
    the first ``period`` price changes (requiring ``period + 1`` valid closes),
    followed by Wilder's exponential smoothing with ``alpha = 1 / period``:
    ``avg_t = (avg_{t-1} * (period - 1) + val_t) / period``.

    Edge cases:
    - ``avg_loss == 0`` and ``avg_gain > 0`` -> ``100.0``
    - ``avg_gain == 0`` and ``avg_loss > 0`` -> ``0.0``
    - ``avg_gain == 0`` and ``avg_loss == 0`` -> ``50.0`` (completely flat)
    - Fewer than ``period + 1`` valid closes -> all ``NaN``
    """
    if period <= 0:
        raise ValueError(f"period must be a positive integer, got {period}")

    result = pd.Series(np.nan, index=closes.index, dtype=float)
    numeric = pd.to_numeric(closes, errors="coerce").astype(float)
    valid = numeric.dropna()

    if len(valid) <= period:
        return result

    delta = valid.diff()
    gain = delta.clip(lower=0.0).to_numpy(dtype=float, copy=True)
    loss = (-delta).clip(lower=0.0).to_numpy(dtype=float, copy=True)

    # Initial SMA over the first `period` price changes (indices 1..period).
    init_gain = float(np.mean(gain[1 : period + 1]))
    init_loss = float(np.mean(loss[1 : period + 1]))

    g_seed = np.full_like(gain, np.nan)
    l_seed = np.full_like(loss, np.nan)
    g_seed[period] = init_gain
    l_seed[period] = init_loss
    if len(gain) > period + 1:
        g_seed[period + 1 :] = gain[period + 1 :]
        l_seed[period + 1 :] = loss[period + 1 :]

    alpha = 1.0 / float(period)
    avg_gain = (
        pd.Series(g_seed, index=valid.index)
        .ewm(alpha=alpha, adjust=False)
        .mean()
        .to_numpy(dtype=float)
    )
    avg_loss = (
        pd.Series(l_seed, index=valid.index)
        .ewm(alpha=alpha, adjust=False)
        .mean()
        .to_numpy(dtype=float)
    )

    rsi_vals = np.full(len(valid), np.nan, dtype=float)
    denom = avg_gain + avg_loss
    valid_calc = ~np.isnan(avg_gain) & ~np.isnan(avg_loss)

    nonzero = valid_calc & (denom > 0.0)
    rsi_vals[nonzero] = (avg_gain[nonzero] / denom[nonzero]) * 100.0

    # Enforce exact boundary values cleanly against floating-point noise.
    zero_loss_pos_gain = valid_calc & (avg_loss == 0.0) & (avg_gain > 0.0)
    zero_gain_pos_loss = valid_calc & (avg_gain == 0.0) & (avg_loss > 0.0)
    flat = valid_calc & (avg_gain == 0.0) & (avg_loss == 0.0)

    rsi_vals[zero_loss_pos_gain] = 100.0
    rsi_vals[zero_gain_pos_loss] = 0.0
    rsi_vals[flat] = 50.0

    result.loc[valid.index] = rsi_vals
    return result


def compute_stock_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Compute per-stock technical indicators over a multi-stock daily OHLCV DataFrame.

    Expected columns: ``trade_date, code, open, high, low, close, volume, amount``.
    Additional metadata columns (e.g. ``name, asset_type, limit_up, limit_down``)
    are preserved. Returns a new DataFrame sorted by ``(code, trade_date)``.
    """
    if df.empty:
        out = df.copy()
        for col in STOCK_INDICATOR_COLUMNS:
            if col not in out.columns:
                out[col] = pd.Series(dtype=float)
        return out

    out = df.copy()
    out["code"] = out["code"].astype(str)
    out = out.sort_values(["code", "trade_date"], kind="mergesort").reset_index(drop=True)

    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce").astype(float)

    grp = out.groupby("code", sort=False)

    out["ma10"] = grp["close"].rolling(10, min_periods=10).mean().reset_index(level=0, drop=True)
    out["ma20"] = grp["close"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    out["ma60"] = grp["close"].rolling(60, min_periods=60).mean().reset_index(level=0, drop=True)
    out["ma240"] = grp["close"].rolling(240, min_periods=240).mean().reset_index(level=0, drop=True)

    out["prev_close"] = grp["close"].shift(1)
    out["prev_ma10"] = grp["ma10"].shift(1)
    out["prev_ma60"] = grp["ma60"].shift(1)
    out["prev_ma240"] = grp["ma240"].shift(1)

    out["avg_amount_5d"] = (
        grp["amount"].rolling(5, min_periods=5).mean().reset_index(level=0, drop=True)
    )
    out["ma_vol20"] = (
        grp["volume"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    )
    out["high_60d"] = (
        grp["high"].rolling(60, min_periods=60).max().reset_index(level=0, drop=True)
    )
    out["low_20d"] = (
        grp["low"].rolling(20, min_periods=20).min().reset_index(level=0, drop=True)
    )

    close_shift_20 = grp["close"].shift(20).replace(0.0, np.nan)
    close_shift_60 = grp["close"].shift(60).replace(0.0, np.nan)
    prev_close_safe = out["prev_close"].replace(0.0, np.nan)

    out["ret_20d"] = out["close"] / close_shift_20 - 1.0
    out["ret_60d"] = out["close"] / close_shift_60 - 1.0
    out["daily_return"] = out["close"] / prev_close_safe - 1.0

    out["rsi6"] = grp["close"].transform(lambda s: compute_wilder_rsi(s, period=6))
    out["prev_rsi6"] = out.groupby("code", sort=False)["rsi6"].shift(1)

    return out


def compute_taiex_mas(
    df: pd.DataFrame,
    windows: Sequence[int] = (60, 120, 240, 480, 720, 1200),
) -> pd.DataFrame:
    """Compute daily return and moving averages for TAIEX daily OHLC series."""
    if df.empty:
        out = df.copy()
        if "daily_return" not in out.columns:
            out["daily_return"] = pd.Series(dtype=float)
        for w in windows:
            col = f"ma{w}"
            if col not in out.columns:
                out[col] = pd.Series(dtype=float)
        return out

    out = df.copy()
    out = out.sort_values("trade_date", kind="mergesort").reset_index(drop=True)

    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce").astype(float)

    prev_close = out["close"].shift(1).replace(0.0, np.nan)
    out["daily_return"] = out["close"] / prev_close - 1.0

    for w in windows:
        out[f"ma{w}"] = out["close"].rolling(window=w, min_periods=w).mean()

    return out
