"""Unit tests for momentum.strategy.regime (Strategies 1, 2, and 3 state machine)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from momentum.models import StrategyConfig
from momentum.strategy.regime import evaluate_market_regime


def _make_synthetic_taiex(rows: list[dict]) -> pd.DataFrame:
    """Build synthetic TAIEX DataFrame with explicit MA columns for exact state-machine tests."""
    dates = pd.bdate_range("2026-01-02", periods=len(rows)).strftime("%Y-%m-%d").tolist()
    records = []
    for i, r in enumerate(rows):
        rec = {
            "trade_date": r.get("trade_date", dates[i]),
            "open": r.get("open", r["close"]),
            "high": r.get("high", r["close"] + 20.0),
            "low": r.get("low", r["close"] - 20.0),
            "close": r["close"],
            "ma60": r.get("ma60", np.nan),
            "ma120": r.get("ma120", np.nan),
            "ma240": r.get("ma240", np.nan),
            "ma480": r.get("ma480", np.nan),
            "ma720": r.get("ma720", np.nan),
            "ma1200": r.get("ma1200", np.nan),
        }
        records.append(rec)
    return pd.DataFrame(records)


class TestMarketRegimeBasics:
    def test_empty_dataframe(self) -> None:
        empty = pd.DataFrame(columns=["trade_date", "open", "high", "low", "close"])
        assert evaluate_market_regime(empty) == []

    def test_insufficient_ma60_and_strategy1_strategy2_boundaries(self) -> None:
        df = _make_synthetic_taiex(
            [
                {"close": 20000.0, "ma60": np.nan},
                {"close": 20100.0, "ma60": 20000.0},  # close > ma60
                {"close": 20000.0, "ma60": 20000.0},  # exact equality -> NOT above 60MA
                {"close": 19900.0, "ma60": 20000.0},  # close < ma60
            ]
        )
        res = evaluate_market_regime(df)

        # Day 0: ma60 NaN
        assert res[0].s1_light == "🟢 常態開燈"
        assert res[0].s1_allow_entry is True
        assert res[0].s2_light == "🔴 資料不足"
        assert res[0].s2_allow_entry is False
        assert res[0].s3_light == "🔴 資料不足"
        assert res[0].s3_allow_entry is False
        assert res[0].s3_state_code == "INSUFFICIENT_DATA"

        # Day 1: close > ma60
        assert res[1].s1_allow_entry is True
        assert res[1].s2_light == "🟢 允許開新倉"
        assert res[1].s2_allow_entry is True
        assert res[1].s3_light == "🟢 常態開燈"
        assert res[1].s3_allow_entry is True
        assert res[1].s3_state_code == "GREEN_NORMAL"

        # Day 2: close == ma60 (strict > required)
        assert res[2].s1_allow_entry is True
        assert res[2].s2_light == "🔴 禁止開新倉"
        assert res[2].s2_allow_entry is False
        assert res[2].s3_allow_entry is False
        assert res[2].s3_state_code == "RED_STOPPED"
        assert "跌破60MA" in res[2].s3_event

        # Day 3: close < ma60
        assert res[3].s2_allow_entry is False
        assert res[3].s3_allow_entry is False
        assert res[3].s3_state_code == "RED_STOPPED"


class TestStrategy3BounceUnlock:
    def test_bounce_via_lower_shadow_and_t_plus_1_activation(self) -> None:
        # ma60=20000, ma120=19000
        # Day 1 breaks below 60MA (no touch of 120MA)
        # Day 2 touches 120MA within 0.5% tolerance (19000 * 1.005 = 19095), closes > 19000,
        # lower_shadow / amplitude >= 0.25 (even though close/low - 1 < 0.5%)
        # Day 3 activates YELLOW_UNLOCKED (active 120MA)
        df = _make_synthetic_taiex(
            [
                {"close": 20500.0, "ma60": 20000.0, "ma120": 19000.0},
                {"open": 19900.0, "high": 19950.0, "low": 19500.0, "close": 19600.0, "ma60": 20000.0, "ma120": 19000.0},
                # low = 19095 (exact 1.005 * 19000), close = 19140 (>19000), open = 19150, high = 19170
                # amplitude = 75, lower_shadow = 19140 - 19095 = 45 -> 45/75 = 0.60 >= 0.25
                # rebound = 19140/19095 - 1 = 0.00235 < 0.005
                {"open": 19150.0, "high": 19170.0, "low": 19095.0, "close": 19140.0, "ma60": 20000.0, "ma120": 19000.0},
                {"open": 19200.0, "high": 19400.0, "low": 19180.0, "close": 19350.0, "ma60": 20000.0, "ma120": 19000.0},
            ]
        )
        res = evaluate_market_regime(df)

        assert res[0].s3_state_code == "GREEN_NORMAL"
        assert res[1].s3_state_code == "RED_STOPPED"
        assert res[1].s3_allow_entry is False

        # Day 2: pending unlock -> STILL disallowed today, marked for T+1
        assert res[2].s3_allow_entry is False
        assert res[2].s3_light == "🔴 觸碰收腳(明日解鎖)"
        assert "120MA" in res[2].s3_event
        assert "T+1" in res[2].s3_event

        # Day 3: unlocked!
        assert res[3].s3_allow_entry is True
        assert res[3].s3_light == "🟡 反彈解鎖開燈"
        assert res[3].s3_state_code == "YELLOW_UNLOCKED"
        assert res[3].s3_unlock_ma == 120
        assert "120MA" in res[3].s3_event

    def test_bounce_via_rebound_pct_without_25pct_lower_shadow(self) -> None:
        # Strong marubozu off the low: open == low == 19000, close == high == 19100
        # lower_shadow = 0 (< 25%), but close/low - 1 = 100/19000 = 0.00526 >= 0.005!
        df = _make_synthetic_taiex(
            [
                {"close": 20500.0, "ma60": 20000.0, "ma120": 19000.0},
                {"open": 19000.0, "high": 19100.0, "low": 19000.0, "close": 19100.0, "ma60": 20000.0, "ma120": 19000.0},
                {"open": 19150.0, "high": 19300.0, "low": 19100.0, "close": 19250.0, "ma60": 20000.0, "ma120": 19000.0},
            ]
        )
        res = evaluate_market_regime(df)
        # Same day broke 60MA AND touched/bounced 120MA!
        assert res[1].s3_allow_entry is False
        assert res[1].s3_light == "🔴 觸碰收腳(明日解鎖)"
        assert "跌破60MA" in res[1].s3_event
        assert "120MA" in res[1].s3_event

        assert res[2].s3_allow_entry is True
        assert res[2].s3_state_code == "YELLOW_UNLOCKED"
        assert res[2].s3_unlock_ma == 120

    def test_bounce_rejection_cases(self) -> None:
        # Test: (1) low > 1.005*ma120, (2) close == ma120 (not >), (3) insufficient shadow & rebound
        df = _make_synthetic_taiex(
            [
                {"close": 20500.0, "ma60": 20000.0, "ma120": 19000.0},
                # 1. low = 19100 > 19095 (missed touch tolerance)
                {"open": 19300.0, "high": 19400.0, "low": 19100.0, "close": 19350.0, "ma60": 20000.0, "ma120": 19000.0},
                # 2. low = 18800, close == 19000 (not strictly > ma120)
                {"open": 19100.0, "high": 19200.0, "low": 18800.0, "close": 19000.0, "ma60": 20000.0, "ma120": 19000.0},
                # 3. low = 18990, close = 19010 (rebound 0.105% < 0.5%), open = 19010, high = 19200 (shadow = 20/210 = 9.5% < 25%)
                {"open": 19010.0, "high": 19200.0, "low": 18990.0, "close": 19010.0, "ma60": 20000.0, "ma120": 19000.0},
                # Next day (not touching 120MA) should remain RED_STOPPED
                {"open": 19250.0, "high": 19300.0, "low": 19200.0, "close": 19250.0, "ma60": 20000.0, "ma120": 19000.0},
            ]
        )
        res = evaluate_market_regime(df)
        for day in res[1:]:
            assert day.s3_state_code == "RED_STOPPED"
            assert day.s3_allow_entry is False
            assert day.s3_light == "🔴 停止開新倉"

    def test_overhead_touch_tolerance_boundary_and_full_1200ma_ladder(self) -> None:
        base = {
            "ma60": 20000.0,
            "ma120": 19000.0,
            "ma240": 18000.0,
            "ma480": 17000.0,
            "ma720": 16000.0,
            "ma1200": 15000.0,
        }
        df = _make_synthetic_taiex(
            [
                # 0: GREEN
                {**base, "close": 20500.0},
                # 1: Break 60MA + bounce 120MA
                {**base, "open": 19200.0, "high": 19300.0, "low": 18980.0, "close": 19200.0},
                # 2: YELLOW (120MA), high = 19898 (< 20000 * 0.995 = 19900) -> NO overhead touch!
                {**base, "open": 19500.0, "high": 19898.0, "low": 19450.0, "close": 19800.0},
                # 3: Breakdown below 120MA AND bounce 1200MA on same day -> pending 1200MA
                {**base, "open": 15300.0, "high": 15400.0, "low": 14980.0, "close": 15300.0},
                # 4: YELLOW (1200MA)
                {**base, "open": 15400.0, "high": 15500.0, "low": 15350.0, "close": 15450.0},
                # 5: Breakdown below 1200MA -> RED_STOPPED, min_next_unlock_ma=1200
                {**base, "open": 15000.0, "high": 15050.0, "low": 14700.0, "close": 14800.0},
                # 6: Bounce 1200MA again -> CANNOT unlock because 1200 is not > 1200!
                {**base, "open": 15300.0, "high": 15400.0, "low": 14980.0, "close": 15300.0},
                # 7: Close > 60MA directly -> resets to GREEN_NORMAL!
                {**base, "open": 19900.0, "high": 20200.0, "low": 19850.0, "close": 20100.0},
            ]
        )
        res = evaluate_market_regime(df)
        assert res[2].s3_state_code == "YELLOW_UNLOCKED"
        assert res[2].s3_overhead_ma is None
        assert res[2].s3_overhead_fail_streak == 0
        assert res[3].s3_light == "🔴 觸碰收腳(明日解鎖)"
        assert res[4].s3_state_code == "YELLOW_UNLOCKED"
        assert res[4].s3_unlock_ma == 1200
        assert res[5].s3_state_code == "RED_STOPPED"
        assert res[5].s3_next_unlock_min_ma == 1200
        assert res[6].s3_light == "🔴 停止開新倉"
        assert res[6].s3_allow_entry is False
        assert res[7].s3_state_code == "GREEN_NORMAL"
        assert res[7].s3_next_unlock_min_ma is None

    def test_multiple_lower_mas_touched_same_day_picks_largest(self) -> None:
        # Both 120MA (19100) and 240MA (19000) touched and reclaimed with long lower shadow
        df = _make_synthetic_taiex(
            [
                {"close": 20500.0, "ma60": 20000.0, "ma120": 19100.0, "ma240": 19000.0},
                {"open": 19300.0, "high": 19350.0, "low": 18950.0, "close": 19300.0, "ma60": 20000.0, "ma120": 19100.0, "ma240": 19000.0},
                {"open": 19300.0, "high": 19400.0, "low": 19250.0, "close": 19350.0, "ma60": 20000.0, "ma120": 19100.0, "ma240": 19000.0},
            ]
        )
        res = evaluate_market_regime(df)
        assert "240MA" in res[1].s3_event
        assert res[2].s3_state_code == "YELLOW_UNLOCKED"
        assert res[2].s3_unlock_ma == 240


class TestStrategy3OverheadStopAndLadder:
    def test_overhead_3_day_fail_stops_and_escalates_ladder(self) -> None:
        # ma60=20000, ma120=19000, ma240=18000, ma480=17000
        base = {"ma60": 20000.0, "ma120": 19000.0, "ma240": 18000.0, "ma480": 17000.0}
        df = _make_synthetic_taiex(
            [
                # 0: GREEN
                {**base, "close": 20500.0},
                # 1: Break 60MA + bounce 120MA -> pending 120MA
                {**base, "open": 19300.0, "high": 19400.0, "low": 18980.0, "close": 19300.0},
                # 2: YELLOW (active 120MA), touches 60MA (high=19900 == 20000*0.995), close=19800 <= 20000 -> streak 1
                {**base, "open": 19500.0, "high": 19900.0, "low": 19450.0, "close": 19800.0},
                # 3: Still close <= 20000 (even without touching 19900) -> streak 2, STILL YELLOW
                {**base, "open": 19700.0, "high": 19750.0, "low": 19600.0, "close": 19650.0},
                # 4: 3rd consecutive day close <= 20000 -> RED_STOPPED, min_next_unlock_ma=120
                {**base, "open": 19600.0, "high": 19650.0, "low": 19400.0, "close": 19500.0},
                # 5: Touch & bounce 120MA again -> MUST NOT unlock (120 is NOT > 120!)
                {**base, "open": 19200.0, "high": 19250.0, "low": 18950.0, "close": 19200.0},
                # 6: Still RED_STOPPED; touch & bounce 240MA -> pending 240MA!
                {**base, "open": 18300.0, "high": 18400.0, "low": 17980.0, "close": 18300.0},
                # 7: YELLOW (active 240MA)!
                {**base, "open": 18400.0, "high": 18600.0, "low": 18350.0, "close": 18500.0},
                # 8: Close > 60MA -> IMMEDIATE RESET to GREEN_NORMAL, clears ladder!
                {**base, "open": 19800.0, "high": 20200.0, "low": 19750.0, "close": 20100.0},
                # 9: Break 60MA + bounce 120MA -> 120MA works again because ladder was reset!
                {**base, "open": 19300.0, "high": 19400.0, "low": 18980.0, "close": 19300.0},
                # 10: YELLOW (active 120MA)
                {**base, "open": 19350.0, "high": 19500.0, "low": 19300.0, "close": 19450.0},
            ]
        )
        res = evaluate_market_regime(df)

        # Day 2 & 3: still YELLOW while fail streak < 3
        assert res[2].s3_state_code == "YELLOW_UNLOCKED"
        assert res[2].s3_allow_entry is True
        assert res[2].s3_overhead_ma == 60
        assert res[2].s3_overhead_fail_streak == 1

        assert res[3].s3_state_code == "YELLOW_UNLOCKED"
        assert res[3].s3_allow_entry is True
        assert res[3].s3_overhead_ma == 60
        assert res[3].s3_overhead_fail_streak == 2

        # Day 4: 3rd fail day -> RED_STOPPED, min_next_unlock_ma = 120
        assert res[4].s3_state_code == "RED_STOPPED"
        assert res[4].s3_allow_entry is False
        assert res[4].s3_unlock_ma is None
        assert res[4].s3_next_unlock_min_ma == 120
        assert res[4].s3_overhead_ma == 60
        assert res[4].s3_overhead_fail_streak == 3
        assert "碰60MA連3日未過" in res[4].s3_event

        # Day 5: bouncing 120MA does NOT unlock
        assert res[5].s3_state_code == "RED_STOPPED"
        assert res[5].s3_allow_entry is False
        assert res[5].s3_light == "🔴 停止開新倉"
        assert res[5].s3_overhead_ma is None
        assert res[5].s3_overhead_fail_streak == 0

        # Day 6: bouncing 240MA triggers T+1 unlock
        assert res[6].s3_allow_entry is False
        assert res[6].s3_light == "🔴 觸碰收腳(明日解鎖)"
        assert "240MA" in res[6].s3_event

        # Day 7: active 240MA YELLOW_UNLOCKED
        assert res[7].s3_state_code == "YELLOW_UNLOCKED"
        assert res[7].s3_allow_entry is True
        assert res[7].s3_unlock_ma == 240

        # Day 8: close > 60MA resets everything
        assert res[8].s3_state_code == "GREEN_NORMAL"
        assert res[8].s3_allow_entry is True
        assert res[8].s3_unlock_ma is None
        assert res[8].s3_next_unlock_min_ma is None
        assert "重置常態開燈" in res[8].s3_event

        # Day 9 & 10: 120MA unlock works again after reset
        assert res[9].s3_light == "🔴 觸碰收腳(明日解鎖)"
        assert res[10].s3_state_code == "YELLOW_UNLOCKED"
        assert res[10].s3_unlock_ma == 120

    def test_overhead_streak_resets_when_closing_above_intermediate_ma(self) -> None:
        # Active 240MA, touches 120MA on day 2 (streak=1), clears 120MA on day 3 (while still <= 60MA)
        base = {"ma60": 20000.0, "ma120": 19000.0, "ma240": 18000.0}
        df = _make_synthetic_taiex(
            [
                {**base, "close": 20500.0},
                # Break 60MA & bounce 240MA (and don't touch 120MA)
                {**base, "open": 18300.0, "high": 18400.0, "low": 17980.0, "close": 18300.0},
                # Day 2: YELLOW (active 240MA), touches 120MA (19000*0.995 = 18905), close=18850 <= 19000
                {**base, "open": 18600.0, "high": 18950.0, "low": 18550.0, "close": 18850.0},
                # Day 3: Closes ABOVE 120MA (19200 > 19000), still below 60MA (and high < 19900) -> clears overhead!
                {**base, "open": 18900.0, "high": 19300.0, "low": 18850.0, "close": 19200.0},
                # Day 4: Remains YELLOW with streak 0
                {**base, "open": 19200.0, "high": 19400.0, "low": 19100.0, "close": 19300.0},
            ]
        )
        res = evaluate_market_regime(df)
        assert res[2].s3_overhead_ma == 120
        assert res[2].s3_overhead_fail_streak == 1
        assert res[3].s3_state_code == "YELLOW_UNLOCKED"
        assert res[3].s3_overhead_ma is None
        assert res[3].s3_overhead_fail_streak == 0
        assert res[4].s3_state_code == "YELLOW_UNLOCKED"
        assert res[4].s3_allow_entry is True

    def test_defensive_safeguard_breakdown_below_unlock_ma(self) -> None:
        base = {"ma60": 20000.0, "ma120": 19000.0, "ma240": 18000.0}
        df = _make_synthetic_taiex(
            [
                {**base, "close": 20500.0},
                {**base, "open": 19300.0, "high": 19400.0, "low": 18980.0, "close": 19300.0},
                # Day 2: YELLOW (active 120MA), closes BELOW 120MA (18800 < 19000)
                {**base, "open": 19100.0, "high": 19150.0, "low": 18750.0, "close": 18800.0},
            ]
        )
        # Default: enable_unlock_ma_breakdown_stop=True -> stops immediately!
        res_on = evaluate_market_regime(df, StrategyConfig(enable_unlock_ma_breakdown_stop=True))
        assert res_on[2].s3_state_code == "RED_STOPPED"
        assert res_on[2].s3_allow_entry is False
        assert res_on[2].s3_next_unlock_min_ma == 120
        assert "跌破解鎖均線120MA" in res_on[2].s3_event

        # Disabled: stays YELLOW_UNLOCKED
        res_off = evaluate_market_regime(df, StrategyConfig(enable_unlock_ma_breakdown_stop=False))
        assert res_off[2].s3_state_code == "YELLOW_UNLOCKED"
        assert res_off[2].s3_allow_entry is True
        assert res_off[2].s3_unlock_ma == 120

    def test_end_to_end_raw_ohlc_computes_all_six_mas(self) -> None:
        n = 1210
        dates = pd.bdate_range("2020-01-02", periods=n).strftime("%Y-%m-%d").tolist()
        closes = [15000.0 + i * 5.0 for i in range(n)]
        raw = pd.DataFrame(
            {
                "trade_date": dates,
                "open": closes,
                "high": [c + 30.0 for c in closes],
                "low": [c - 30.0 for c in closes],
                "close": closes,
            }
        )
        res = evaluate_market_regime(raw)
        assert len(res) == n
        assert res[58].ma60 is None
        assert res[59].ma60 is not None
        assert res[59].s3_state_code == "GREEN_NORMAL"
        assert res[-1].ma1200 is not None
        assert res[-1].s1_allow_entry is True
        assert res[-1].s2_allow_entry is True
        assert res[-1].s3_allow_entry is True
