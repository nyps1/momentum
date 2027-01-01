"""High-level orchestration for historical backfill, post-market sync, and 12:30 checks."""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from momentum.calendar import is_trading_day
from momentum.data.cache import MarketCache
from momentum.data.shioaji_client import ShioajiMarketClient
from momentum.data.twse_client import TwseClient
from momentum.models import Holding, Intraday1230Check, StrategyConfig

logger = logging.getLogger(__name__)
TAIPEI_TZ = ZoneInfo("Asia/Taipei")


def _iter_recent_year_months(target_date: dt.date, months: int) -> list[tuple[int, int]]:
    """Return `months` (year, month) tuples ending at target_date's month, oldest first."""
    ym_list: list[tuple[int, int]] = []
    year, month = target_date.year, target_date.month
    for _ in range(max(1, months)):
        ym_list.append((year, month))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    ym_list.reverse()
    return ym_list


class MarketDataManager:
    """Coordinates TWSE public endpoints, Shioaji read-only market data, and SQLite MarketCache."""

    def __init__(
        self,
        cache: MarketCache,
        twse_client: TwseClient | None = None,
        shioaji_client: ShioajiMarketClient | None = None,
        strategy_config: StrategyConfig | None = None,
        calendar_md_path: Path | str | None = None,
    ) -> None:
        self.cache = cache
        self.twse_client = twse_client or TwseClient()
        self.shioaji_client = shioaji_client
        self.strategy_config = strategy_config or StrategyConfig()
        self.calendar_md_path = calendar_md_path

    def _sync_dispositions(self) -> int:
        total = 0
        if self.shioaji_client is not None:
            try:
                sj_records = self.shioaji_client.get_disposition_stocks()
                total += self.cache.upsert_dispositions(sj_records)
            except Exception as exc:
                logger.warning("Shioaji disposition sync failed: %s", exc)

        try:
            twse_records = self.twse_client.fetch_twse_punish()
            total += self.cache.upsert_dispositions(twse_records)
        except Exception as exc:
            logger.warning("TWSE disposition sync failed: %s", exc)

        return total

    def _sync_contract_limits_for_date(self, trade_date: str | None) -> int:
        if not trade_date or self.shioaji_client is None:
            return 0
        try:
            contracts = self.shioaji_client.get_twse_contracts()
        except Exception as exc:
            logger.warning("Shioaji contract limit sync failed: %s", exc)
            return 0
        limits = {
            code: (meta.get("limit_up"), meta.get("limit_down"))
            for code, meta in contracts.items()
        }
        return self.cache.update_stock_limits(trade_date, limits)

    def _compute_10ma_metrics(
        self,
        code: str,
        trade_date: str,
        price_1230: float | None,
        window: int = 10,
    ) -> tuple[float | None, float | None]:
        """Compute (ma10_live, ma10_prev) using cached prior closes strictly before trade_date."""
        recent_closes = self.cache.get_recent_closes(code, before_date=trade_date, limit=window)
        ma10_prev: float | None = None
        if len(recent_closes) >= window:
            ma10_prev = round(sum(recent_closes[-window:]) / window, 4)

        ma10_live: float | None = None
        if price_1230 is not None and len(recent_closes) >= window - 1:
            prior_n_minus_1 = recent_closes[-(window - 1) :] if window > 1 else []
            ma10_live = round((sum(prior_n_minus_1) + float(price_1230)) / window, 4)

        return ma10_live, ma10_prev

    def backfill_history(
        self,
        target_date: str,
        stock_trading_days: int = 270,
        taiex_months: int = 66,
    ) -> dict[str, Any]:
        """Incrementally backfill TAIEX monthly history and TWSE stock daily quotes into SQLite."""
        self.cache.init_schema()
        target_dt = dt.date.fromisoformat(target_date)
        target_iso = target_dt.isoformat()

        # 1. Backfill TAIEX daily history (skipping already-populated past months)
        cached_taiex_dates = self.cache.get_taiex_trading_dates()
        cached_taiex_set = set(cached_taiex_dates)
        taiex_month_counts = Counter(d[:7] for d in cached_taiex_dates)

        taiex_months_fetched = 0
        taiex_rows_upserted = 0
        target_ym = (target_dt.year, target_dt.month)

        for year, month in _iter_recent_year_months(target_dt, taiex_months):
            ym_key = f"{year:04d}-{month:02d}"
            is_target_month = (year, month) == target_ym
            if not is_target_month and taiex_month_counts.get(ym_key, 0) >= 10:
                continue
            if is_target_month and target_iso in cached_taiex_set:
                continue

            df_taiex = self.twse_client.fetch_taiex_month(year, month)
            taiex_months_fetched += 1
            if not df_taiex.empty:
                df_taiex = df_taiex[df_taiex["trade_date"] <= target_iso]
                taiex_rows_upserted += self.cache.upsert_taiex_daily(df_taiex)

        # 2. Backfill TWSE stock/ETF daily bars walking backwards from target_date
        taiex_dates_all = set(self.cache.get_taiex_trading_dates())
        taiex_populated_months = Counter(d[:7] for d in taiex_dates_all)

        cached_stock_dates = {
            d for d in self.cache.get_stock_trading_dates() if d <= target_iso
        }
        stock_days_fetched = 0
        stock_rows_upserted = 0
        valid_days_covered = 0

        max_calendar_lookback = max(stock_trading_days * 2 + 60, 120)
        cursor = target_dt

        for _ in range(max_calendar_lookback):
            if valid_days_covered >= stock_trading_days:
                break

            cur_iso = cursor.isoformat()
            cursor -= dt.timedelta(days=1)

            if cur_iso in cached_stock_dates:
                valid_days_covered += 1
                continue

            if not is_trading_day(cur_iso, md_path=self.calendar_md_path):
                continue

            # If TAIEX month is already populated and cur_iso is not target_iso,
            # absence from taiex_daily proves cur_iso was a TWSE holiday (avoids wasted HTTP calls).
            if (
                cur_iso != target_iso
                and taiex_populated_months.get(cur_iso[:7], 0) >= 10
                and cur_iso not in taiex_dates_all
            ):
                continue

            df_day = self.twse_client.fetch_daily_quotes(cur_iso)
            if df_day is not None and not df_day.empty:
                stock_rows_upserted += self.cache.upsert_stock_daily(df_day)
                cached_stock_dates.add(cur_iso)
                stock_days_fetched += 1
                valid_days_covered += 1

        # 3. Update latest date's limit_up / limit_down from Shioaji contracts & sync dispositions
        latest_stock_date = self.cache.get_latest_stock_date()
        limits_updated = self._sync_contract_limits_for_date(latest_stock_date)
        dispositions_upserted = self._sync_dispositions()

        # 4. Rolling retention pruning on stock_daily (never prunes taiex_daily)
        pruned_rows = self.cache.prune_old_stock_daily(
            keep_trading_days=self.strategy_config.stock_daily_keep_trading_days
        )

        latest_taiex_date = self.cache.get_latest_taiex_date()
        self.cache.set_meta("last_backfill_target_date", target_iso)
        if latest_stock_date:
            self.cache.set_meta("last_stock_date", latest_stock_date)
        if latest_taiex_date:
            self.cache.set_meta("last_taiex_date", latest_taiex_date)

        return {
            "target_date": target_iso,
            "taiex_months_fetched": taiex_months_fetched,
            "taiex_rows_upserted": taiex_rows_upserted,
            "stock_days_fetched": stock_days_fetched,
            "stock_rows_upserted": stock_rows_upserted,
            "total_stock_dates": len(self.cache.get_stock_trading_dates()),
            "total_taiex_dates": len(self.cache.get_taiex_trading_dates()),
            "limits_updated": limits_updated,
            "dispositions_upserted": dispositions_upserted,
            "pruned_rows": pruned_rows,
            "latest_stock_date": latest_stock_date,
            "latest_taiex_date": latest_taiex_date,
        }

    def sync_postmarket_day(self, trade_date: str) -> dict[str, Any]:
        """Incrementally sync one post-market trading day (quotes, TAIEX, limits, dispositions, prune)."""
        self.cache.init_schema()
        target_dt = dt.date.fromisoformat(trade_date)
        target_iso = target_dt.isoformat()

        df_day = self.twse_client.fetch_daily_quotes(target_iso)
        stock_rows = self.cache.upsert_stock_daily(df_day) if df_day is not None else 0

        df_taiex = self.twse_client.fetch_taiex_month(target_dt.year, target_dt.month)
        if not df_taiex.empty:
            df_taiex = df_taiex[df_taiex["trade_date"] <= target_iso]
        taiex_rows = self.cache.upsert_taiex_daily(df_taiex)

        limits_updated = self._sync_contract_limits_for_date(target_iso) if stock_rows > 0 else 0
        dispositions_upserted = self._sync_dispositions()
        pruned_rows = self.cache.prune_old_stock_daily(
            keep_trading_days=self.strategy_config.stock_daily_keep_trading_days
        )

        self.cache.set_meta("last_postmarket_sync_date", target_iso)
        latest_stock_date = self.cache.get_latest_stock_date()
        latest_taiex_date = self.cache.get_latest_taiex_date()
        if latest_stock_date:
            self.cache.set_meta("last_stock_date", latest_stock_date)
        if latest_taiex_date:
            self.cache.set_meta("last_taiex_date", latest_taiex_date)

        return {
            "trade_date": target_iso,
            "stock_rows": stock_rows,
            "taiex_rows": taiex_rows,
            "limits_updated": limits_updated,
            "dispositions_upserted": dispositions_upserted,
            "pruned_rows": pruned_rows,
        }

    def fetch_intraday_1230_checks(
        self,
        trade_date: str,
        holdings: Sequence[Holding],
        strategy_config: StrategyConfig | None = None,
    ) -> list[Intraday1230Check]:
        """Fetch live 12:30 snapshots & dispositions for holdings, evaluate MA10/hard-stop, and save."""
        self.cache.init_schema()
        if not holdings:
            return []
        if self.shioaji_client is None:
            raise RuntimeError("ShioajiMarketClient is required for intraday 12:30 checks.")

        cfg = strategy_config or self.strategy_config

        try:
            sj_disps = self.shioaji_client.get_disposition_stocks()
            self.cache.upsert_dispositions(sj_disps)
        except Exception as exc:
            logger.warning("Failed to refresh Shioaji dispositions during 12:30 check: %s", exc)

        active_disps = self.cache.get_active_dispositions(trade_date)
        codes = [str(h.code).strip() for h in holdings if str(h.code).strip()]
        snapshots = self.shioaji_client.get_snapshots(codes)
        check_time = dt.datetime.now(TAIPEI_TZ).strftime("%H:%M:%S")

        checks: list[Intraday1230Check] = []
        for holding in holdings:
            code = str(holding.code).strip()
            if not code:
                continue
            snap = snapshots.get(code) or {}
            price_1230 = snap.get("close")
            intraday_low = snap.get("low")
            if (intraday_low is None or intraday_low <= 0) and price_1230 is not None and price_1230 > 0:
                intraday_low = price_1230

            ma10_live, ma10_prev = self._compute_10ma_metrics(
                code=code,
                trade_date=trade_date,
                price_1230=price_1230,
                window=cfg.ma10_window,
            )

            triggered_ma10_break = bool(
                price_1230 is not None and ma10_live is not None and price_1230 < ma10_live
            )
            hard_stop_price = holding.entry_cost * cfg.hard_stop_multiplier
            triggered_hard_stop = bool(
                intraday_low is not None
                and intraday_low > 0
                and intraday_low <= hard_stop_price + 1e-9
            )
            is_disposition = code in active_disps

            checks.append(
                Intraday1230Check(
                    trade_date=trade_date,
                    code=code,
                    check_time=check_time,
                    price_1230=price_1230,
                    intraday_low=intraday_low,
                    ma10_live=ma10_live,
                    ma10_prev=ma10_prev,
                    triggered_ma10_break=triggered_ma10_break,
                    triggered_hard_stop=triggered_hard_stop,
                    is_disposition=is_disposition,
                    source="SNAPSHOT_1230",
                )
            )

        self.cache.upsert_intraday_1230(checks)
        return checks

    def ensure_1230_checks_for_postmarket(
        self,
        trade_date: str,
        holdings: Sequence[Holding],
        strategy_config: StrategyConfig | None = None,
    ) -> dict[str, Intraday1230Check]:
        """Return 12:30 checks for trade_date, backfilling any missing holding via Shioaji 1-min kbars."""
        self.cache.init_schema()
        cfg = strategy_config or self.strategy_config
        existing = self.cache.get_intraday_1230_checks(trade_date)
        if not holdings:
            return existing

        active_disps = self.cache.get_active_dispositions(trade_date)
        backfilled: list[Intraday1230Check] = []

        for holding in holdings:
            code = str(holding.code).strip()
            if not code:
                continue
            cur_check = existing.get(code)
            if cur_check is not None and cur_check.price_1230 is not None:
                continue

            if self.shioaji_client is None:
                continue

            try:
                price_1230, intraday_low = self.shioaji_client.get_price_at_1230_from_kbars(
                    code=code,
                    trade_date=trade_date,
                )
            except Exception as exc:
                logger.warning("Shioaji kbars 12:30 backfill failed for %s on %s: %s", code, trade_date, exc)
                continue

            ma10_live, ma10_prev = self._compute_10ma_metrics(
                code=code,
                trade_date=trade_date,
                price_1230=price_1230,
                window=cfg.ma10_window,
            )
            triggered_ma10_break = bool(
                price_1230 is not None and ma10_live is not None and price_1230 < ma10_live
            )
            hard_stop_price = holding.entry_cost * cfg.hard_stop_multiplier
            triggered_hard_stop = bool(
                intraday_low is not None
                and intraday_low > 0
                and intraday_low <= hard_stop_price + 1e-9
            )
            is_disposition = code in active_disps

            check_obj = Intraday1230Check(
                trade_date=trade_date,
                code=code,
                check_time=f"{cfg.intraday_check_time}:00",
                price_1230=price_1230,
                intraday_low=intraday_low,
                ma10_live=ma10_live,
                ma10_prev=ma10_prev,
                triggered_ma10_break=triggered_ma10_break,
                triggered_hard_stop=triggered_hard_stop,
                is_disposition=is_disposition,
                source="KBARS_BACKFILL",
            )
            backfilled.append(check_obj)
            existing[code] = check_obj

        if backfilled:
            self.cache.upsert_intraday_1230(backfilled)

        return existing
