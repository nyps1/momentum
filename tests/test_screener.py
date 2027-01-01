"""Unit tests for momentum.strategy.screener."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from momentum.models import DispositionRecord, MarketRegimeDay, StrategyConfig
from momentum.strategy.screener import screen_stocks


def _make_regime(
    trade_date: str = "2026-12-31",
    s1: bool = True,
    s2: bool = True,
    s3: bool = True,
) -> MarketRegimeDay:
    return MarketRegimeDay(
        trade_date=trade_date,
        open=22000.0,
        high=22100.0,
        low=21900.0,
        close=22050.0,
        daily_return=0.005,
        ma60=21500.0,
        ma120=21000.0,
        ma240=20500.0,
        ma480=19500.0,
        ma720=18500.0,
        ma1200=17000.0,
        s1_light="🟢 常態開燈",
        s1_allow_entry=s1,
        s2_light="🟢 允許開新倉" if s2 else "🔴 禁止開新倉",
        s2_allow_entry=s2,
        s3_light="🟢 常態開燈" if s3 else "🔴 停止開新倉",
        s3_allow_entry=s3,
        s3_state_code="GREEN_NORMAL" if s3 else "RED_STOPPED",
        s3_unlock_ma=None,
        s3_next_unlock_min_ma=None,
        s3_overhead_ma=None,
        s3_overhead_fail_streak=0,
        s3_event="",
    )


def _make_precomputed_row(
    code: str,
    trade_date: str = "2026-12-31",
    *,
    name: str = "",
    asset_type: str = "STOCK",
    close: float = 115.0,
    prev_close: float = 110.0,
    ma20: float = 100.0,
    ma60: float = 105.0,
    prev_ma60: float = 104.0,
    ma240: float = 95.0,
    prev_ma240: float = 95.0,
    avg_amount_5d: float = 50_000_000.0,
    volume: float = 2_000_000.0,
    ma_vol20: float = 1_000_000.0,
    high_60d: float = 116.0,
    low_20d: float = 98.0,
    ret_20d: float = 0.20,
    ret_60d: float = 0.40,
    daily_return: float | None = None,
    limit_up: float = np.nan,
) -> dict:
    dr = (close / prev_close - 1.0) if daily_return is None else daily_return
    return {
        "trade_date": trade_date,
        "code": code,
        "name": name or f"Name_{code}",
        "asset_type": asset_type,
        "open": prev_close,
        "high": close,
        "low": prev_close,
        "close": close,
        "volume": volume,
        "amount": avg_amount_5d,
        "limit_up": limit_up,
        "ma10": close * 0.95,
        "ma20": ma20,
        "ma60": ma60,
        "ma240": ma240,
        "prev_close": prev_close,
        "prev_ma60": prev_ma60,
        "prev_ma240": prev_ma240,
        "avg_amount_5d": avg_amount_5d,
        "ma_vol20": ma_vol20,
        "high_60d": high_60d,
        "low_20d": low_20d,
        "ret_20d": ret_20d,
        "ret_60d": ret_60d,
        "daily_return": dr,
    }


def _add_filler_universe(rows: list[dict], n_fillers: int = 12) -> pd.DataFrame:
    """Add lower-return stocks so test candidates land cleanly in the top 25% RS tier."""
    all_rows = list(rows)
    for i in range(n_fillers):
        all_rows.append(
            _make_precomputed_row(
                code=f"9{i:03d}",
                close=50.0,
                prev_close=50.0,
                ma20=52.0,  # below ma20 -> fails trend filter, still participates in RS universe
                avg_amount_5d=5_000_000.0,  # illiquid -> still participates in RS universe
                ret_20d=-0.20 + i * 0.01,
                ret_60d=-0.30 + i * 0.01,
                daily_return=0.0,
            )
        )
    return pd.DataFrame(all_rows)


class TestScreenerBaseFiltersAndRS:
    def test_empty_and_missing_date(self) -> None:
        empty = pd.DataFrame(columns=["trade_date", "code", "open", "high", "low", "close", "volume", "amount"])
        assert screen_stocks(empty, "2026-12-31", _make_regime()) == []

        df = _add_filler_universe([_make_precomputed_row("2330", trade_date="2026-12-30")])
        assert screen_stocks(df, "2026-12-31", _make_regime(), precomputed_indicators=True) == []

    def test_rs_computed_before_liquidity_filter_and_exact_thresholds(self) -> None:
        # 4 stocks total -> percentile ranks = 0.25, 0.50, 0.75, 1.00
        # 2 illiquid stocks occupy bottom 2 ranks; stock "2330" at rank=0.75 (exact boundary!) passes,
        # stock "2317" at rank=0.50 fails.
        rows = [
            _make_precomputed_row("1101", avg_amount_5d=1_000_000.0, ret_20d=0.01, ret_60d=0.01),
            _make_precomputed_row("1102", avg_amount_5d=1_000_000.0, ret_20d=0.05, ret_60d=0.05),
            # Exact liquidity=30M and exact RS=0.75 -> PASS
            _make_precomputed_row("2330", avg_amount_5d=30_000_000.0, ret_20d=0.15, ret_60d=0.25),
            # Liquidity just below 30M -> FAIL even with RS=1.00
            _make_precomputed_row("2454", avg_amount_5d=29_999_999.0, ret_20d=0.30, ret_60d=0.50),
        ]
        df = pd.DataFrame(rows)
        cands = screen_stocks(df, "2026-12-31", _make_regime(), precomputed_indicators=True)

        assert [c.code for c in cands] == ["2330"]
        assert cands[0].rs_score == pytest.approx(0.75)
        assert cands[0].avg_amount_5d_wan == pytest.approx(3000.0)

    def test_close_equal_ma20_rejected(self) -> None:
        # close == ma20 fails strict Close > 20MA even if Entry B conditions look met
        cand = _make_precomputed_row(
            "2330",
            close=100.0,
            prev_close=95.0,
            ma20=100.0,
            ma60=99.0,
            prev_ma60=99.0,
            daily_return=0.05,
            volume=2_000_000.0,
            ma_vol20=1_000_000.0,
        )
        df = _add_filler_universe([cand])
        assert screen_stocks(df, "2026-12-31", _make_regime(), precomputed_indicators=True) == []


class TestScreenerEntryAAndEntryB:
    def test_entry_a_ma20_path_exact_boundaries(self) -> None:
        # Exact lower boundaries: close/high_60d = 0.98, dist_ma20 = 10%, daily_return = 2.0%, vol_ratio = 1.3
        pass_lo = _make_precomputed_row(
            "2301",
            close=110.0,
            prev_close=110.0 / 1.02,
            ma20=100.0,
            high_60d=110.0 / 0.98,
            low_20d=105.0,  # dist_low20 = 4.76% (fails A2)
            daily_return=0.02,
            volume=1_300_000.0,
            ma_vol20=1_000_000.0,
            ret_20d=0.35,
            ret_60d=0.55,
        )
        # Exact upper boundary: dist_ma20 = 22%
        pass_hi = _make_precomputed_row(
            "2302",
            close=122.0,
            prev_close=119.0,
            ma20=100.0,
            high_60d=122.0,
            low_20d=90.0,  # dist_low20 = 35.5% (fails A2)
            daily_return=0.025,
            volume=1_300_000.0,
            ma_vol20=1_000_000.0,
            ret_20d=0.30,
            ret_60d=0.50,
        )
        # Fail cases: dist_ma20 = 22.1%, high_60d ratio = 0.979, return = 1.99%, vol_ratio = 1.29
        fail_dist = _make_precomputed_row("2303", close=122.1, ma20=100.0, high_60d=122.1, low_20d=90.0, daily_return=0.03, volume=1_500_000.0)
        fail_high = _make_precomputed_row("2304", close=115.0, ma20=100.0, high_60d=115.0 / 0.979, daily_return=0.03, volume=1_500_000.0)
        fail_ret = _make_precomputed_row("2305", close=115.0, ma20=100.0, high_60d=115.0, daily_return=0.0199, volume=1_500_000.0)
        fail_vol = _make_precomputed_row("2306", close=115.0, ma20=100.0, high_60d=115.0, daily_return=0.03, volume=1_290_000.0)

        df = _add_filler_universe([pass_lo, pass_hi, fail_dist, fail_high, fail_ret, fail_vol], n_fillers=25)
        cands = screen_stocks(df, "2026-12-31", _make_regime(), precomputed_indicators=True)

        assert [c.code for c in cands] == ["2301", "2302"]
        assert cands[0].rank == 1
        assert cands[1].rank == 2
        assert "條件A" in cands[0].trigger_type

    def test_entry_a_low20_path_with_ma20_floor(self) -> None:
        # dist_ma20 = 8.0% (fails 10~22%), dist_low20 = 12.0% (in 12~24%) AND dist_ma20 >= 8% -> PASS
        pass_a2 = _make_precomputed_row(
            "2310",
            close=108.0,
            prev_close=105.0,
            ma20=100.0,
            low_20d=108.0 / 1.12,
            high_60d=108.0,
            daily_return=0.025,
            volume=1_400_000.0,
            ma_vol20=1_000_000.0,
            ret_20d=0.40,
            ret_60d=0.60,
        )
        # dist_ma20 = 7.9% (< 8% floor) -> FAIL even though dist_low20 = 18%
        fail_floor = _make_precomputed_row(
            "2311",
            close=107.9,
            prev_close=104.0,
            ma20=100.0,
            low_20d=107.9 / 1.18,
            high_60d=108.0,
            daily_return=0.03,
            volume=1_400_000.0,
            ma_vol20=1_000_000.0,
            ret_20d=0.39,
            ret_60d=0.59,
        )
        df = _add_filler_universe([pass_a2, fail_floor], n_fillers=15)
        cands = screen_stocks(df, "2026-12-31", _make_regime(), precomputed_indicators=True)
        assert [c.code for c in cands] == ["2310"]
        assert "距20日低點" in cands[0].trigger_detail

    def test_entry_b_60ma_and_240ma_breakouts_and_dual_priority(self) -> None:
        # 1. Pure Entry B (60MA breakout, exact prev_close == prev_ma60, ret=2.5%, vol=1.5x; fails Entry A)
        b_60 = _make_precomputed_row(
            "2401",
            close=104.0,
            prev_close=100.0,
            ma20=101.0,  # dist_ma20 = 2.97% -> fails A
            ma60=102.0,
            prev_ma60=100.0,  # prev_close <= prev_ma60 & close > ma60 -> PASS B
            ma240=90.0,
            prev_ma240=90.0,
            high_60d=130.0,  # fails A
            daily_return=0.025,
            volume=1_500_000.0,
            ma_vol20=1_000_000.0,
            ret_20d=0.30,
            ret_60d=0.50,
        )
        # 2. Pure Entry B (240MA breakout)
        b_240 = _make_precomputed_row(
            "2402",
            close=104.0,
            prev_close=99.0,
            ma20=101.0,
            ma60=95.0,
            prev_ma60=94.0,  # already above 60MA yesterday -> not 60MA cross
            ma240=102.0,
            prev_ma240=100.0,  # crosses 240MA today!
            high_60d=130.0,
            daily_return=0.03,
            volume=1_600_000.0,
            ma_vol20=1_000_000.0,
            ret_20d=0.28,
            ret_60d=0.48,
        )
        # 3. Dual match A + B -> listed once, Entry A prioritized
        dual_ab = _make_precomputed_row(
            "2403",
            close=115.0,
            prev_close=110.0,
            ma20=100.0,
            ma60=112.0,
            prev_ma60=111.0,
            high_60d=115.0,
            daily_return=0.045,
            volume=1_800_000.0,
            ma_vol20=1_000_000.0,
            ret_20d=0.45,
            ret_60d=0.65,
        )
        # 4. Already above 60MA yesterday (not fresh crossover) -> FAIL
        fail_no_cross = _make_precomputed_row(
            "2404",
            close=104.0,
            prev_close=101.0,
            ma20=101.0,
            ma60=102.0,
            prev_ma60=100.0,  # prev_close > prev_ma60
            high_60d=130.0,
            daily_return=0.03,
            volume=1_800_000.0,
            ret_20d=0.32,
            ret_60d=0.52,
        )
        # 5. Volume 1.49x (< 1.5x for B) -> FAIL
        fail_b_vol = _make_precomputed_row(
            "2405",
            close=104.0,
            prev_close=100.0,
            ma20=101.0,
            ma60=102.0,
            prev_ma60=100.0,
            high_60d=130.0,
            daily_return=0.03,
            volume=1_490_000.0,
            ret_20d=0.31,
            ret_60d=0.51,
        )
        df = _add_filler_universe([b_60, b_240, dual_ab, fail_no_cross, fail_b_vol], n_fillers=20)
        cands = screen_stocks(df, "2026-12-31", _make_regime(), precomputed_indicators=True)

        assert [c.code for c in cands] == ["2403", "2401", "2402"]
        assert cands[0].trigger_type == "條件A+B（A優先）"
        assert "條件B" in cands[1].trigger_type
        assert "60MA" in cands[1].trigger_detail
        assert "條件B" in cands[2].trigger_type
        assert "240MA" in cands[2].trigger_detail


class TestScreenerAnnotationsAndEndToEnd:
    def test_limit_up_warning_disposition_etf_units_and_regime_flags(self) -> None:
        # 1. Limit-up via exact limit_up price, ETF leading zero, active disposition
        etf_lu = _make_precomputed_row(
            "0050",
            name="元大台灣50",
            asset_type="ETF",
            close=115.0,
            prev_close=105.0,
            ma20=100.0,
            high_60d=115.0,
            daily_return=0.0952,
            limit_up=115.0,
            volume=5_000_000.0,
            ma_vol20=2_000_000.0,
            avg_amount_5d=120_000_000.0,
            ret_20d=0.50,
            ret_60d=0.70,
        )
        # 2. Has valid limit_up > close (even with daily_return=9.6%) -> NO false warning!
        not_lu = _make_precomputed_row(
            "2330",
            close=115.0,
            prev_close=104.9,
            ma20=100.0,
            high_60d=115.0,
            daily_return=0.096,
            limit_up=115.5,
            ret_20d=0.45,
            ret_60d=0.65,
        )
        # 3. Missing limit_up -> falls back to daily_return >= 9.5% -> warning!
        fallback_lu = _make_precomputed_row(
            "2317",
            close=115.0,
            prev_close=105.0,
            ma20=100.0,
            high_60d=115.0,
            daily_return=0.095,
            limit_up=np.nan,
            ret_20d=0.40,
            ret_60d=0.60,
        )
        dispositions = {
            "0050": DispositionRecord("0050", "2026-12-29", "2027-01-05"),
            "2330": DispositionRecord("2330", "2026-12-01", "2026-12-15"),  # expired!
        }
        regime = _make_regime(s1=True, s2=False, s3=True)
        df = _add_filler_universe([etf_lu, not_lu, fallback_lu], n_fillers=15)

        cands = screen_stocks(
            df,
            "2026-12-31",
            regime,
            dispositions=dispositions,
            precomputed_indicators=True,
        )
        by_code = {c.code: c for c in cands}

        assert set(by_code) == {"0050", "2330", "2317"}
        assert by_code["0050"].asset_type == "ETF"
        assert by_code["0050"].limit_up_warning == "⚠️ 漲停（明日留意一字鎖）"
        assert by_code["0050"].disposition_status == "處置中 (2026-12-29~2027-01-05)"
        assert by_code["0050"].avg_amount_5d_wan == pytest.approx(12_000.0)
        assert by_code["0050"].volume_lots == pytest.approx(5_000.0)
        assert by_code["0050"].ma_vol20_lots == pytest.approx(2_000.0)
        assert by_code["0050"].s1_allow is True
        assert by_code["0050"].s2_allow is False
        assert by_code["0050"].s3_allow is True

        assert by_code["2330"].limit_up_warning == ""
        assert by_code["2330"].disposition_status == "正常"

        assert by_code["2317"].limit_up_warning == "⚠️ 漲停（明日留意一字鎖）"
        assert by_code["2317"].disposition_status == "正常"

        # Excluding ETFs filters out 0050
        no_etf = screen_stocks(
            df,
            "2026-12-31",
            regime,
            config=StrategyConfig(include_etf=False),
            precomputed_indicators=True,
        )
        assert "0050" not in {c.code for c in no_etf}

    def test_end_to_end_raw_ohlcv_computes_indicators(self) -> None:
        # 65 trading days for 8 stocks (7 flat/weak + 1 strong Entry A stock)
        n_days = 65
        dates = pd.bdate_range("2026-09-01", periods=n_days).strftime("%Y-%m-%d").tolist()
        frames = []

        # Strong stock "2330": flat at 100 for 55 days, ramps steadily, surges +5% on last day
        closes = [100.0] * 50 + [100.0 + (i - 49) * 0.8 for i in range(50, 64)] + [117.0]
        # Verify on last day: ma20 ~ 104.7 -> dist_ma20 ~ 11.7% (in 10~22%), close=117 == high_60d,
        # prev_close = 111.2 -> daily_return = +5.2%, volume = 2_000_000 vs ma_vol20 ~ 1_050_000 (1.9x)
        vols = [1_000_000] * 64 + [2_500_000]
        frames.append(
            pd.DataFrame(
                {
                    "trade_date": dates,
                    "code": ["2330"] * n_days,
                    "name": ["台積電"] * n_days,
                    "asset_type": ["STOCK"] * n_days,
                    "open": [c * 0.99 for c in closes],
                    "high": closes,
                    "low": [c * 0.98 for c in closes],
                    "close": closes,
                    "volume": vols,
                    "amount": [60_000_000.0] * n_days,
                }
            )
        )

        # 7 weaker stocks for RS denominator
        for idx in range(7):
            c_weak = [100.0 - idx - i * 0.05 for i in range(n_days)]
            frames.append(
                pd.DataFrame(
                    {
                        "trade_date": dates,
                        "code": [f"300{idx}"] * n_days,
                        "name": [f"Weak_{idx}"] * n_days,
                        "asset_type": ["STOCK"] * n_days,
                        "open": c_weak,
                        "high": c_weak,
                        "low": c_weak,
                        "close": c_weak,
                        "volume": [1_000_000] * n_days,
                        "amount": [40_000_000.0] * n_days,
                    }
                )
            )

        raw_df = pd.concat(frames, ignore_index=True)
        cands = screen_stocks(raw_df, dates[-1], _make_regime(dates[-1]))
        assert [c.code for c in cands] == ["2330"]
        assert cands[0].rank == 1
        assert cands[0].rs_score == pytest.approx(1.0)
        assert "條件A" in cands[0].trigger_type
