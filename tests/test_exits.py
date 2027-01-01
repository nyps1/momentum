"""Unit tests for momentum.strategy.exits (intraday 12:30 and post-market exit rules)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from momentum.models import (
    DispositionRecord,
    Holding,
    Intraday1230Check,
    StrategyConfig,
)
from momentum.strategy.exits import (
    evaluate_intraday_1230_exits,
    evaluate_postmarket_exits,
)


def _make_stock_history(
    code: str,
    dates: list[str],
    closes: list[float],
    *,
    opens: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    volumes: list[float] | None = None,
    limit_down: list[float] | None = None,
    name: str = "測試股",
) -> pd.DataFrame:
    n = len(dates)
    return pd.DataFrame(
        {
            "trade_date": dates,
            "code": [code] * n,
            "name": [name] * n,
            "asset_type": ["ETF" if code.startswith("00") else "STOCK"] * n,
            "open": opens if opens is not None else closes,
            "high": highs if highs is not None else [c + 1.0 for c in closes],
            "low": lows if lows is not None else [c - 1.0 for c in closes],
            "close": closes,
            "volume": volumes if volumes is not None else [1_000_000.0] * n,
            "amount": [c * 1_000_000.0 for c in closes],
            "limit_down": limit_down if limit_down is not None else [np.nan] * n,
        }
    )


def _make_1230_check(
    code: str,
    trade_date: str,
    *,
    price_1230: float | None = 100.0,
    intraday_low: float | None = 99.0,
    ma10_live: float | None = 98.0,
    ma10_prev: float | None = 98.0,
    is_disposition: bool = False,
) -> Intraday1230Check:
    return Intraday1230Check(
        trade_date=trade_date,
        code=code,
        check_time="12:30:00",
        price_1230=price_1230,
        intraday_low=intraday_low,
        ma10_live=ma10_live,
        ma10_prev=ma10_prev,
        triggered_ma10_break=(
            price_1230 is not None and ma10_live is not None and price_1230 < ma10_live
        ),
        triggered_hard_stop=False,
        is_disposition=is_disposition,
        source="SNAPSHOT_1230",
    )


class TestHardStopRules:
    def test_hard_stop_exact_boundary_day1_and_during_disposition(self) -> None:
        trade_date = "2027-01-05"
        # Day 1 holding (entry_date == trade_date -> holding_days == 1) AND in disposition!
        h_hit = Holding(code="2330", entry_date=trade_date, entry_cost=100.0)
        h_safe = Holding(code="2317", entry_date=trade_date, entry_cost=100.0)

        checks = [
            _make_1230_check("2330", trade_date, price_1230=88.0, intraday_low=85.0, ma10_live=95.0),
            _make_1230_check("2317", trade_date, price_1230=88.0, intraday_low=85.01, ma10_live=95.0),
        ]
        dispositions = {
            "2330": DispositionRecord("2330", "2027-01-04", "2027-01-15"),
            "2317": DispositionRecord("2317", "2027-01-04", "2027-01-15"),
        }

        res = evaluate_intraday_1230_exits(
            [h_hit, h_safe],
            trade_date,
            checks,
            dispositions=dispositions,
        )
        by_code = {r.code: r for r in res}

        # 2330: exact -15% triggers hard stop EVEN on Day 1 AND during disposition!
        assert by_code["2330"].holding_days == 1
        assert by_code["2330"].hard_stop_price == pytest.approx(85.0)
        assert by_code["2330"].hard_stop_triggered is True
        assert by_code["2330"].is_disposition is True
        assert by_code["2330"].cond1_triggered is False  # exempted by disposition
        assert by_code["2330"].final_action == "🔴 立即硬停損出場"

        # 2317: 85.01 > 85.0 -> safe; disposition exempts Cond 1 -> 🛡️
        assert by_code["2317"].hard_stop_triggered is False
        assert by_code["2317"].cond1_triggered is False
        assert by_code["2317"].final_action == "🛡️ 處置豁免續抱(僅保留-15%硬停損)"

    def test_hard_stop_open_gap_and_locked_limit_down_notes(self) -> None:
        dates = ["2027-01-04", "2027-01-05"]
        df_gap = _make_stock_history(
            "2330",
            dates,
            closes=[100.0, 86.0],
            opens=[100.0, 84.0],  # gapped open below 85.0
            highs=[101.0, 87.0],
            lows=[99.0, 83.0],
        )
        df_ld = _make_stock_history(
            "2454",
            dates,
            closes=[94.0, 84.6],
            opens=[94.0, 84.6],
            highs=[95.0, 84.6],
            lows=[93.0, 84.6],  # high == low == limit_down
            limit_down=[np.nan, 84.6],
        )
        stock_df = pd.concat([df_gap, df_ld], ignore_index=True)

        holdings = [
            Holding(code="2330", entry_date="2027-01-04", entry_cost=100.0),
            Holding(code="2454", entry_date="2027-01-04", entry_cost=100.0),
        ]
        res = evaluate_postmarket_exits(holdings, stock_df, "2027-01-05")
        by_code = {r.code: r for r in res}

        assert by_code["2330"].hard_stop_triggered is True
        assert "早盤跳空跌破，以開盤價出場" in by_code["2330"].hard_stop_note
        assert by_code["2330"].final_action == "🔴 立即硬停損出場"

        assert by_code["2454"].hard_stop_triggered is True
        assert "一字跌停，順延次日開板出場" in by_code["2454"].hard_stop_note
        assert by_code["2454"].final_action == "🔴 立即硬停損出場"


class TestCondition1Intraday1230Break10MA:
    def test_triggers_on_bullish_candle_without_black_candle_or_negative_return(self) -> None:
        # NEW spec: ONLY checks price_1230 < ma10_1230 (NO Close < Open and NO daily_return < 0!)
        dates = pd.bdate_range("2026-12-01", periods=15).strftime("%Y-%m-%d").tolist()
        # Yesterday close = 96, today open = 96.5, today 12:30 price = 98.0 (UP +2.08% & GREEN candle!),
        # but ma10_live = 100.0 -> 98.0 < 100.0 -> MUST TRIGGER!
        closes = [102.0] * 13 + [96.0, 98.5]
        opens = [102.0] * 13 + [96.0, 96.5]
        stock_df = _make_stock_history("0050", dates, closes, opens=opens, name="元大台灣50")

        holding = Holding(code="0050", entry_date=dates[-2], entry_cost=96.0)  # Day 2 (holding_days == 2)
        chk = _make_1230_check(
            "0050",
            dates[-1],
            price_1230=98.0,
            intraday_low=96.5,
            ma10_live=100.0,
            ma10_prev=100.5,
        )

        # Both intraday 12:30 and postmarket must trigger Condition 1!
        res_1230 = evaluate_intraday_1230_exits(
            [holding],
            dates[-1],
            {"0050": chk},
            stock_df=stock_df.iloc[:-1],  # intraday: today not yet in stock_daily!
            snapshots={"0050": {"open": 96.5, "high": 98.5, "low": 96.5, "close": 98.0}},
        )
        assert res_1230[0].holding_days == 2
        assert res_1230[0].cond1_triggered is True
        assert res_1230[0].final_action == "🟠 次交易日(T+1)開盤市價出場"
        assert res_1230[0].cond2_long_black_status == "盤後判定"
        assert res_1230[0].cond3_drawdown_status == "盤後判定"

        res_pm = evaluate_postmarket_exits([holding], stock_df, dates[-1], {"0050": chk})
        assert res_pm[0].holding_days == 2
        assert res_pm[0].cond1_triggered is True
        assert res_pm[0].cond2_triggered is False
        assert res_pm[0].cond3_triggered is False
        assert res_pm[0].final_action == "🟠 次交易日(T+1)開盤市價出場"

    def test_exact_equality_price_1230_equals_ma10_does_not_trigger(self) -> None:
        trade_date = "2027-01-06"
        h = Holding(code="2330", entry_date="2027-01-04", entry_cost=100.0)
        chk = _make_1230_check("2330", trade_date, price_1230=100.0, intraday_low=99.0, ma10_live=100.0)

        res = evaluate_intraday_1230_exits([h], trade_date, {"2330": chk})
        assert res[0].holding_days == 3
        assert res[0].cond1_triggered is False
        assert res[0].final_action == "🟢 續抱"

    def test_day1_pauses_cond1_and_fallback_ma10_calculation(self) -> None:
        # 10 prior closes = 100.0; price_1230 = 90.0 -> ma10_live = (9*100 + 90)/10 = 99.0
        dates = pd.bdate_range("2026-12-01", periods=11).strftime("%Y-%m-%d").tolist()
        stock_df = _make_stock_history("2330", dates[:-1], [100.0] * 10)
        chk = _make_1230_check("2330", dates[-1], price_1230=90.0, intraday_low=90.0, ma10_live=None, ma10_prev=None)

        # Day 1 holding -> paused
        h_day1 = Holding(code="2330", entry_date=dates[-1], entry_cost=95.0)
        res_day1 = evaluate_intraday_1230_exits([h_day1], dates[-1], {"2330": chk}, stock_df=stock_df)
        assert res_day1[0].holding_days == 1
        assert res_day1[0].ma10_1230 == pytest.approx(99.0)
        assert res_day1[0].ma10_prev == pytest.approx(100.0)
        assert res_day1[0].cond1_triggered is False
        assert "未滿2日" in res_day1[0].cond1_1230_ma10_status
        assert res_day1[0].final_action == "🟢 續抱"

        # Day 2 holding -> triggers!
        h_day2 = Holding(code="2330", entry_date=dates[-2], entry_cost=95.0)
        res_day2 = evaluate_intraday_1230_exits([h_day2], dates[-1], {"2330": chk}, stock_df=stock_df)
        assert res_day2[0].holding_days == 2
        assert res_day2[0].cond1_triggered is True
        assert res_day2[0].final_action == "🟠 次交易日(T+1)開盤市價出場"


class TestCondition2HighVolumeLongBlack:
    def _make_precomputed_c2_df(
        self,
        *,
        prev_rsi6: float = 72.0,
        open_p: float = 100.0,
        close_p: float = 96.0,
        daily_return: float = -0.04,
        volume: float = 1_800_000.0,
        ma_vol20: float = 1_000_000.0,
    ) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "trade_date": "2027-01-04",
                    "code": "2330",
                    "name": "台積電",
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": 1_000_000.0,
                    "amount": 100_000_000.0,
                    "ma10": 95.0,
                    "prev_ma10": 94.0,
                    "ma_vol20": ma_vol20,
                    "daily_return": 0.01,
                    "prev_rsi6": 70.0,
                },
                {
                    "trade_date": "2027-01-05",
                    "code": "2330",
                    "name": "台積電",
                    "open": open_p,
                    "high": max(open_p, close_p) + 1.0,
                    "low": min(open_p, close_p) - 0.5,
                    "close": close_p,
                    "volume": volume,
                    "amount": close_p * volume,
                    "ma10": 95.0,
                    "prev_ma10": 95.0,
                    "ma_vol20": ma_vol20,
                    "daily_return": daily_return,
                    "prev_rsi6": prev_rsi6,
                },
            ]
        )

    def test_cond2_exact_boundaries_and_each_failure_mode(self) -> None:
        h = Holding(code="2330", entry_date="2027-01-04", entry_cost=100.0)

        # Exact boundary hit: prev_rsi6=72.0, close<open, daily_return=-0.04, vol_ratio=1.8
        df_hit = self._make_precomputed_c2_df()
        r_hit = evaluate_postmarket_exits([h], df_hit, "2027-01-05", precomputed_indicators=True)[0]
        assert r_hit.cond2_triggered is True
        assert r_hit.final_action == "🟠 次交易日(T+1)開盤市價出場"

        # Miss 1: prev_rsi6 = 71.99
        r1 = evaluate_postmarket_exits(
            [h], self._make_precomputed_c2_df(prev_rsi6=71.99), "2027-01-05", precomputed_indicators=True
        )[0]
        assert r1.cond2_triggered is False

        # Miss 2: close == open (doji, not black candle)
        r2 = evaluate_postmarket_exits(
            [h], self._make_precomputed_c2_df(open_p=96.0, close_p=96.0), "2027-01-05", precomputed_indicators=True
        )[0]
        assert r2.cond2_triggered is False

        # Miss 3: close > open (gapped down -5% then rallied to green candle)
        r3 = evaluate_postmarket_exits(
            [h], self._make_precomputed_c2_df(open_p=94.0, close_p=95.0, daily_return=-0.05), "2027-01-05", precomputed_indicators=True
        )[0]
        assert r3.cond2_triggered is False

        # Miss 4: daily_return = -0.0399
        r4 = evaluate_postmarket_exits(
            [h], self._make_precomputed_c2_df(daily_return=-0.0399), "2027-01-05", precomputed_indicators=True
        )[0]
        assert r4.cond2_triggered is False

        # Miss 5: vol_ratio = 1.79
        r5 = evaluate_postmarket_exits(
            [h], self._make_precomputed_c2_df(volume=1_790_000.0), "2027-01-05", precomputed_indicators=True
        )[0]
        assert r5.cond2_triggered is False

        # Miss 6: Day 1 holding pauses Condition 2
        h_day1 = Holding(code="2330", entry_date="2027-01-05", entry_cost=100.0)
        r6 = evaluate_postmarket_exits([h_day1], df_hit, "2027-01-05", precomputed_indicators=True)[0]
        assert r6.holding_days == 1
        assert r6.cond2_triggered is False
        assert r6.final_action == "🟢 續抱"

    def test_cond2_end_to_end_wilder_rsi_trigger(self) -> None:
        # Build 25-day raw OHLCV where stock rallies sharply (prev_rsi6 -> ~100 >= 72)
        # then drops -5% on heavy volume (2.0x ma_vol20) with a black candle
        dates = pd.bdate_range("2026-11-25", periods=25).strftime("%Y-%m-%d").tolist()
        closes = [100.0 + i * 1.5 for i in range(24)] + [127.0]  # prev close=134.5, today=127 (-5.58%)
        opens = [c - 0.5 for c in closes[:-1]] + [134.0]  # black candle: 127 < 134
        vols = [1_000_000.0] * 24 + [2_500_000.0]
        df = _make_stock_history("2330", dates, closes, opens=opens, volumes=vols)

        h = Holding(code="2330", entry_date=dates[15], entry_cost=120.0)
        res = evaluate_postmarket_exits([h], df, dates[-1])[0]
        assert res.prev_rsi6 is not None and res.prev_rsi6 >= 72.0
        assert res.cond2_triggered is True
        assert res.final_action == "🟠 次交易日(T+1)開盤市價出場"


class TestCondition3PeakDrawdownAndDispositionExemption:
    def test_cond3_exact_boundaries_and_peak_close_tracking(self) -> None:
        dates = ["2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07"]
        # Pre-entry high of 150.0 on 2027-01-04 MUST BE IGNORED for entry_date=2027-01-05!
        # Entry cost = 100.0 on 2027-01-05; peak close on 2027-01-06 = 118.0 (+18.0% exact);
        # Today (2027-01-07) close = 106.2 (= 118.0 * 0.90, exact -10.0% drawdown)
        df = _make_stock_history(
            "2330",
            dates,
            closes=[150.0, 102.0, 118.0, 106.2],
            opens=[150.0, 100.0, 115.0, 110.0],
        )
        h = Holding(code="2330", entry_date="2027-01-05", entry_cost=100.0, peak_close=None)
        res = evaluate_postmarket_exits([h], df, "2027-01-07")[0]

        assert res.peak_close == pytest.approx(118.0)  # ignored pre-entry 150.0!
        assert res.peak_return == pytest.approx(0.18)
        assert res.drawdown_from_peak == pytest.approx(-0.10)
        assert res.cond3_triggered is True
        assert res.final_action == "🟠 次交易日(T+1)開盤市價出場"

        # If holding.peak_close manually recorded an even higher close (125.0), respect max()
        h_manual = Holding(code="2330", entry_date="2027-01-05", entry_cost=100.0, peak_close=125.0)
        res_m = evaluate_postmarket_exits([h_manual], df, "2027-01-07")[0]
        assert res_m.peak_close == pytest.approx(125.0)
        assert res_m.peak_return == pytest.approx(0.25)
        assert res_m.cond3_triggered is True

        # Peak only +17.9% -> does NOT trigger even with -11% drawdown
        df_low_peak = _make_stock_history(
            "2330",
            dates,
            closes=[100.0, 102.0, 117.9, 104.0],
            opens=[100.0, 100.0, 115.0, 105.0],
        )
        res_lp = evaluate_postmarket_exits([h], df_low_peak, "2027-01-07")[0]
        assert res_lp.cond3_triggered is False
        assert res_lp.final_action == "🟢 續抱"

        # Peak +25%, drawdown only -9.9% (125 * 0.901 = 112.625) -> does NOT trigger
        df_small_dd = _make_stock_history(
            "2330",
            dates,
            closes=[100.0, 102.0, 125.0, 112.625],
            opens=[100.0, 100.0, 120.0, 113.0],
        )
        res_sd = evaluate_postmarket_exits([h], df_small_dd, "2027-01-07")[0]
        assert res_sd.cond3_triggered is False
        assert res_sd.final_action == "🟢 續抱"

    def test_disposition_exempts_all_three_momentum_exits_and_resumes_after_release(self) -> None:
        # Stock triggers ALL 3 momentum exit conditions simultaneously, without hitting -15% hard stop
        df = pd.DataFrame(
            [
                {
                    "trade_date": "2027-01-04",
                    "code": "2330",
                    "name": "台積電",
                    "open": 120.0,
                    "high": 126.0,
                    "low": 119.0,
                    "close": 125.0,  # +25% peak
                    "volume": 1_000_000.0,
                    "amount": 125_000_000.0,
                    "ma10": 118.0,
                    "prev_ma10": 117.0,
                    "ma_vol20": 1_000_000.0,
                    "daily_return": 0.05,
                    "prev_rsi6": 75.0,
                },
                {
                    "trade_date": "2027-01-05",
                    "code": "2330",
                    "name": "台積電",
                    "open": 120.0,
                    "high": 121.0,
                    "low": 109.0,  # > 85.0 hard stop
                    "close": 110.0,  # -12% from 125 peak, -12% daily return, close < open
                    "volume": 2_500_000.0,  # 2.5x ma_vol20
                    "amount": 275_000_000.0,
                    "ma10": 117.0,
                    "prev_ma10": 118.0,
                    "ma_vol20": 1_000_000.0,
                    "daily_return": -0.12,
                    "prev_rsi6": 82.0,
                },
            ]
        )
        h = Holding(code="2330", entry_date="2027-01-04", entry_cost=100.0)
        chk = _make_1230_check("2330", "2027-01-05", price_1230=112.0, intraday_low=109.0, ma10_live=117.0)

        # 1. During active disposition -> ALL 3 momentum conditions paused!
        active_disp = {"2330": DispositionRecord("2330", "2027-01-04", "2027-01-15")}
        res_disp = evaluate_postmarket_exits(
            [h], df, "2027-01-05", {"2330": chk}, dispositions=active_disp, precomputed_indicators=True
        )[0]
        assert res_disp.is_disposition is True
        assert res_disp.hard_stop_triggered is False
        assert res_disp.cond1_triggered is False
        assert res_disp.cond2_triggered is False
        assert res_disp.cond3_triggered is False
        assert res_disp.cond1_1230_ma10_status == "處置豁免暫停"
        assert res_disp.cond2_long_black_status == "處置豁免暫停"
        assert res_disp.cond3_drawdown_status == "處置豁免暫停"
        assert res_disp.final_action == "🛡️ 處置豁免續抱(僅保留-15%硬停損)"

        # 2. After disposition ended (end_date < trade_date) -> ALL 3 resume & trigger!
        expired_disp = {"2330": DispositionRecord("2330", "2026-12-20", "2027-01-04")}
        res_normal = evaluate_postmarket_exits(
            [h], df, "2027-01-05", {"2330": chk}, dispositions=expired_disp, precomputed_indicators=True
        )[0]
        assert res_normal.is_disposition is False
        assert res_normal.cond1_triggered is True
        assert res_normal.cond2_triggered is True
        assert res_normal.cond3_triggered is True
        assert res_normal.final_action == "🟠 次交易日(T+1)開盤市價出場"

    def test_empty_holdings_missing_quote_and_2027_holiday_calendar(self) -> None:
        empty_df = pd.DataFrame(
            columns=["trade_date", "code", "open", "high", "low", "close", "volume", "amount"]
        )
        assert evaluate_intraday_1230_exits([], "2027-01-05") == []
        assert evaluate_postmarket_exits([], empty_df, "2027-01-05") == []

        # Bought 2027-02-01 (last trading day before Lunar New Year 02/02-02/10),
        # evaluated on 2027-02-11 (first trading day back) -> exact 2 trading days!
        h_lny = Holding(code="2330", entry_date="2027-02-01", entry_cost=100.0)
        res_missing = evaluate_postmarket_exits([h_lny], empty_df, "2027-02-11")
        assert len(res_missing) == 1
        assert res_missing[0].holding_days == 2
        assert res_missing[0].close_price is None
        assert res_missing[0].hard_stop_triggered is False
        assert res_missing[0].final_action == "🟢 續抱"
