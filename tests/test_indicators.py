"""Unit tests for momentum.strategy.indicators."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from momentum.strategy.indicators import (
    compute_stock_indicators,
    compute_taiex_mas,
    compute_wilder_rsi,
)


class TestComputeWilderRsi:
    def test_exact_hand_calculated_wilder_values(self) -> None:
        # 8 closes -> 7 deltas: +2, -1, +2, +2, -1, +2, +2
        closes = pd.Series([100.0, 102.0, 101.0, 103.0, 105.0, 104.0, 106.0, 108.0])
        rsi = compute_wilder_rsi(closes, period=6)

        assert rsi.iloc[:6].isna().all()
        # First valid at index 6:
        # gains = [2, 0, 2, 2, 0, 2] -> init_avg_gain = 8/6 = 4/3
        # losses = [0, 1, 0, 0, 1, 0] -> init_avg_loss = 2/6 = 1/3
        # RSI[6] = 100 * (4/3) / (5/3) = 80.0
        assert rsi.iloc[6] == pytest.approx(80.0, abs=1e-12)

        # Index 7: delta = +2 -> gain=2, loss=0
        # avg_gain = (4/3 * 5 + 2) / 6 = 26/18 = 13/9
        # avg_loss = (1/3 * 5 + 0) / 6 = 5/18
        # RSI[7] = 100 * (26/18) / (31/18) = 2600 / 31
        assert rsi.iloc[7] == pytest.approx(2600.0 / 31.0, abs=1e-12)

    def test_wilder_differs_from_naive_ewm(self) -> None:
        # Verify initial SMA + Wilder recursive update matches step-by-step reference.
        closes = pd.Series([50.0, 52.0, 51.0, 53.0, 52.5, 54.0, 56.0, 55.0, 53.0, 57.0])
        period = 6
        rsi = compute_wilder_rsi(closes, period=period)

        diffs = np.diff(closes.to_numpy())
        gains = np.maximum(diffs, 0.0)
        losses = np.maximum(-diffs, 0.0)
        avg_g = gains[:period].mean()
        avg_l = losses[:period].mean()
        expected = {period: 100.0 * avg_g / (avg_g + avg_l)}
        for i in range(period, len(diffs)):
            avg_g = (avg_g * (period - 1) + gains[i]) / period
            avg_l = (avg_l * (period - 1) + losses[i]) / period
            expected[i + 1] = 100.0 * avg_g / (avg_g + avg_l)

        for idx, exp_val in expected.items():
            assert rsi.iloc[idx] == pytest.approx(exp_val, abs=1e-12)

    def test_all_gains_returns_100(self) -> None:
        closes = pd.Series([10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0])
        rsi = compute_wilder_rsi(closes, period=6)
        assert rsi.iloc[:6].isna().all()
        assert rsi.iloc[6] == pytest.approx(100.0)
        assert rsi.iloc[7] == pytest.approx(100.0)

    def test_all_losses_returns_0(self) -> None:
        closes = pd.Series([20.0, 19.0, 18.0, 17.0, 16.0, 15.0, 14.0, 13.0])
        rsi = compute_wilder_rsi(closes, period=6)
        assert rsi.iloc[:6].isna().all()
        assert rsi.iloc[6] == pytest.approx(0.0)
        assert rsi.iloc[7] == pytest.approx(0.0)

    def test_flat_series_returns_50(self) -> None:
        closes = pd.Series([100.0] * 10)
        rsi = compute_wilder_rsi(closes, period=6)
        assert rsi.iloc[:6].isna().all()
        assert (rsi.iloc[6:] == 50.0).all()

    def test_short_series_all_nan(self) -> None:
        closes = pd.Series([10.0, 11.0, 12.0, 13.0, 14.0, 15.0])  # only 6 points for period=6
        rsi = compute_wilder_rsi(closes, period=6)
        assert rsi.isna().all()

    def test_preserves_custom_index_and_leading_nans(self) -> None:
        idx = pd.Index([10, 20, 30, 40, 50, 60, 70, 80, 90])
        closes = pd.Series([np.nan, np.nan, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0], index=idx)
        rsi = compute_wilder_rsi(closes, period=6)
        assert list(rsi.index) == list(idx)
        assert rsi.loc[:80].isna().all()
        assert rsi.loc[90] == pytest.approx(100.0)

    def test_invalid_period_raises(self) -> None:
        with pytest.raises(ValueError):
            compute_wilder_rsi(pd.Series([1.0, 2.0]), period=0)


class TestComputeStockIndicators:
    def _make_stock_df(self, code: str, n_days: int, start_price: float = 100.0) -> pd.DataFrame:
        dates = pd.bdate_range("2025-01-02", periods=n_days).strftime("%Y-%m-%d").tolist()
        closes = [start_price + i for i in range(n_days)]
        return pd.DataFrame(
            {
                "trade_date": dates,
                "code": [code] * n_days,
                "name": [f"Stock_{code}"] * n_days,
                "asset_type": ["ETF" if code.startswith("00") else "STOCK"] * n_days,
                "open": [c - 0.5 for c in closes],
                "high": [c + 2.0 for c in closes],
                "low": [c - 2.0 for c in closes],
                "close": closes,
                "volume": [100_000 + i * 1_000 for i in range(n_days)],
                "amount": [50_000_000.0 + i * 1_000_000.0 for i in range(n_days)],
            }
        )

    def test_multi_stock_no_leakage_and_exact_windows(self) -> None:
        df1 = self._make_stock_df("2330", 250, start_price=100.0)
        df2 = self._make_stock_df("0050", 250, start_price=500.0)
        # Shuffle rows to verify sorting by (code, trade_date)
        combined = pd.concat([df1, df2], ignore_index=True).sample(frac=1.0, random_state=42)

        res = compute_stock_indicators(combined)

        s0050 = res[res["code"] == "0050"].reset_index(drop=True)
        s2330 = res[res["code"] == "2330"].reset_index(drop=True)

        assert len(s0050) == 250
        assert len(s2330) == 250
        # First row of each stock must have NaN prev_close and daily_return (no cross-stock leak)
        assert pd.isna(s0050.loc[0, "prev_close"])
        assert pd.isna(s2330.loc[0, "prev_close"])
        assert pd.isna(s2330.loc[0, "daily_return"])

        # Exact min_periods checks on 2330 (close[i] = 100 + i)
        assert pd.isna(s2330.loc[3, "avg_amount_5d"])
        assert s2330.loc[4, "avg_amount_5d"] == pytest.approx(52_000_000.0)

        assert pd.isna(s2330.loc[8, "ma10"])
        assert s2330.loc[9, "ma10"] == pytest.approx(104.5)

        assert pd.isna(s2330.loc[18, "ma20"])
        assert s2330.loc[19, "ma20"] == pytest.approx(109.5)
        assert pd.isna(s2330.loc[18, "ma_vol20"])
        assert s2330.loc[19, "ma_vol20"] == pytest.approx(109_500.0)
        assert pd.isna(s2330.loc[18, "low_20d"])
        assert s2330.loc[19, "low_20d"] == pytest.approx(98.0)

        assert pd.isna(s2330.loc[19, "ret_20d"])
        assert s2330.loc[20, "ret_20d"] == pytest.approx((120.0 / 100.0) - 1.0)

        assert pd.isna(s2330.loc[58, "ma60"])
        assert s2330.loc[59, "ma60"] == pytest.approx(129.5)
        assert pd.isna(s2330.loc[58, "high_60d"])
        assert s2330.loc[59, "high_60d"] == pytest.approx(161.0)
        assert pd.isna(s2330.loc[59, "prev_ma60"])
        assert s2330.loc[60, "prev_ma60"] == pytest.approx(129.5)

        assert pd.isna(s2330.loc[59, "ret_60d"])
        assert s2330.loc[60, "ret_60d"] == pytest.approx((160.0 / 100.0) - 1.0)

        assert pd.isna(s2330.loc[238, "ma240"])
        assert s2330.loc[239, "ma240"] == pytest.approx(219.5)
        assert pd.isna(s2330.loc[239, "prev_ma240"])
        assert s2330.loc[240, "prev_ma240"] == pytest.approx(219.5)

        # Monotonically increasing -> rsi6 = 100.0 from index 6, prev_rsi6 = 100.0 from index 7
        assert pd.isna(s2330.loc[5, "rsi6"])
        assert s2330.loc[6, "rsi6"] == pytest.approx(100.0)
        assert pd.isna(s2330.loc[6, "prev_rsi6"])
        assert s2330.loc[7, "prev_rsi6"] == pytest.approx(100.0)

    def test_empty_dataframe_returns_expected_columns(self) -> None:
        empty = pd.DataFrame(
            columns=["trade_date", "code", "open", "high", "low", "close", "volume", "amount"]
        )
        res = compute_stock_indicators(empty)
        assert res.empty
        for col in ("ma10", "ma20", "ma60", "ma240", "rsi6", "prev_rsi6", "ret_20d", "ret_60d"):
            assert col in res.columns

    def test_zero_prev_close_avoids_inf(self) -> None:
        df = pd.DataFrame(
            {
                "trade_date": ["2026-01-02", "2026-01-03"],
                "code": ["2330", "2330"],
                "open": [0.0, 10.0],
                "high": [0.0, 11.0],
                "low": [0.0, 9.0],
                "close": [0.0, 10.0],
                "volume": [1000, 1000],
                "amount": [1000.0, 10000.0],
            }
        )
        res = compute_stock_indicators(df)
        assert pd.isna(res.loc[1, "daily_return"])


class TestComputeTaiexMas:
    def test_exact_mas_and_daily_return(self) -> None:
        n = 1205
        dates = pd.bdate_range("2020-01-02", periods=n).strftime("%Y-%m-%d").tolist()
        closes = [10000.0 + i for i in range(n)]
        df = pd.DataFrame(
            {
                "trade_date": dates,
                "open": closes,
                "high": [c + 50.0 for c in closes],
                "low": [c - 50.0 for c in closes],
                "close": closes,
            }
        )
        # Reverse order to ensure chronological sorting
        res = compute_taiex_mas(df.iloc[::-1].reset_index(drop=True))

        assert res.loc[0, "trade_date"] == dates[0]
        assert pd.isna(res.loc[0, "daily_return"])
        assert res.loc[1, "daily_return"] == pytest.approx(1.0 / 10000.0)

        for w in (60, 120, 240, 480, 720, 1200):
            col = f"ma{w}"
            assert pd.isna(res.loc[w - 2, col])
            expected_mean = 10000.0 + (w - 1) / 2.0
            assert res.loc[w - 1, col] == pytest.approx(expected_mean)

    def test_empty_taiex_df(self) -> None:
        empty = pd.DataFrame(columns=["trade_date", "open", "high", "low", "close"])
        res = compute_taiex_mas(empty)
        assert res.empty
        assert "daily_return" in res.columns
        for w in (60, 120, 240, 480, 720, 1200):
            assert f"ma{w}" in res.columns
