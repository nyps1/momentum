"""Command-line interface for Taiwan Strong Stock Momentum Screener & Exit Monitor.

Subcommands:
  status      Inspect Shioaji login/quota, SQLite cache stats, Drive folders, and Google Sheets state.
  backfill    Backfill TWSE stock/ETF history + TAIEX history into SQLite and sync to Google Drive.
  restore-db  Download `market_cache.sqlite` from Google Drive `策略數據/`.
  run         Execute either `intraday_1230` (12:30 exit check, NO .xlsx) or
              `postmarket_2100` (21:00 full screener + exits + monthly .xlsx + Sheets + SQLite sync).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import shutil
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from momentum.calendar import is_trading_day
from momentum.config import (
    load_app_settings,
    load_shioaji_credentials,
    load_strategy_config,
)
from momentum.data.cache import MarketCache
from momentum.data.drive_sync import DriveSync
from momentum.data.manager import MarketDataManager
from momentum.data.shioaji_client import ShioajiMarketClient
from momentum.data.twse_client import TwseClient
from momentum.models import AppSettings, Holding, MarketRegimeDay, RunReport, StrategyConfig
from momentum.output.excel_writer import write_postmarket_excel
from momentum.output.gsheets_sync import (
    GoogleSheetsSync,
    _normalize_date_str,
    _parse_optional_float,
)
from momentum.strategy.exits import (
    evaluate_intraday_1230_exits,
    evaluate_postmarket_exits,
)
from momentum.strategy.indicators import compute_stock_indicators
from momentum.strategy.regime import evaluate_market_regime
from momentum.strategy.screener import screen_stocks

logger = logging.getLogger("momentum.cli")
TAIPEI_TZ = ZoneInfo("Asia/Taipei")


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )


def _taipei_now() -> datetime:
    return datetime.now(TAIPEI_TZ)


def _taipei_today_str() -> str:
    return _taipei_now().strftime("%Y-%m-%d")


def _taipei_now_str() -> str:
    return _taipei_now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize_target_date(raw: str | None) -> str:
    if not raw or not raw.strip():
        return _taipei_today_str()
    normalized = _normalize_date_str(raw)
    # Validate strict ISO date
    datetime.strptime(normalized, "%Y-%m-%d")
    return normalized


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_holdings_csv(csv_path: Path | str) -> list[Holding]:
    """Load holdings from a UTF-8/UTF-8-SIG CSV file preserving leading-zero stock codes."""
    path = Path(csv_path)
    if not path.is_file():
        raise FileNotFoundError(f"Holdings CSV not found: {path}")

    holdings: list[Holding] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row_num, raw_row in enumerate(reader, start=2):
            row = {str(k).strip(): (v if v is not None else "") for k, v in raw_row.items() if k}
            code_raw = row.get("股票代號") or row.get("code") or row.get("Code") or ""
            date_raw = row.get("進場日期") or row.get("entry_date") or ""
            cost_raw = row.get("進場成本") or row.get("entry_cost") or ""
            peak_raw = row.get("歷史最高收盤價") or row.get("peak_close") or ""
            lots_raw = row.get("持有張數") or row.get("lots") or ""
            note_raw = row.get("備註") or row.get("note") or ""

            code = str(code_raw).strip().lstrip("'")
            entry_date = _normalize_date_str(str(date_raw))
            entry_cost = _parse_optional_float(cost_raw)
            if not code or not entry_date or entry_cost is None or entry_cost <= 0:
                if any(str(v).strip() for v in row.values()):
                    logger.warning(
                        "Skipping invalid CSV holding row %d in %s: code=%r, entry_date=%r",
                        row_num,
                        path.name,
                        code,
                        entry_date,
                    )
                continue

            holdings.append(
                Holding(
                    code=code,
                    entry_date=entry_date,
                    entry_cost=float(entry_cost),
                    peak_close=_parse_optional_float(peak_raw),
                    lots=_parse_optional_float(lots_raw),
                    note=str(note_raw).strip(),
                )
            )
    return holdings


def merge_holdings(
    sheets_holdings: list[Holding],
    csv_holdings: list[Holding],
) -> list[Holding]:
    """Merge Google Sheets holdings with optional CLI CSV overrides (keyed by code, entry_date)."""
    merged: dict[tuple[str, str], Holding] = {}
    order: list[tuple[str, str]] = []
    for item in sheets_holdings:
        key = (str(item.code).strip(), str(item.entry_date).strip())
        if key not in merged:
            order.append(key)
        merged[key] = item
    for item in csv_holdings:
        key = (str(item.code).strip(), str(item.entry_date).strip())
        if key not in merged:
            order.append(key)
        merged[key] = item
    return [merged[k] for k in order]


def _make_drive_sync(settings: AppSettings) -> DriveSync:
    assert settings.drive_folders_path is not None
    assert settings.local_state_path is not None
    return DriveSync(
        root_folder_id=settings.drive_root_folder_id,
        folders_state_path=settings.drive_folders_path,
        local_state_path=settings.local_state_path,
    )


def _make_gsheets_sync(settings: AppSettings) -> GoogleSheetsSync:
    assert settings.local_state_path is not None
    return GoogleSheetsSync(
        root_folder_id=settings.drive_root_folder_id,
        local_state_path=settings.local_state_path,
    )


def _enter_shioaji_client(
    stack: ExitStack,
    settings: AppSettings,
    *,
    required: bool,
) -> ShioajiMarketClient | None:
    """Authenticate read-only Shioaji client inside ExitStack without ever printing keys."""
    try:
        api_key, secret_key = load_shioaji_credentials(settings)
        client = ShioajiMarketClient(
            api_key=api_key,
            secret_key=secret_key,
            simulation=settings.sj_simulation,
        )
        return stack.enter_context(client)
    except Exception as exc:
        if required:
            raise RuntimeError(f"Shioaji login failed (simulation={settings.sj_simulation}): {exc}") from exc
        logger.warning("Shioaji client unavailable; continuing without Shioaji (%s)", exc)
        return None


def _safe_shioaji_usage(client: ShioajiMarketClient | None) -> tuple[float | None, float | None]:
    if client is None:
        return None, None
    try:
        return client.get_usage()
    except Exception as exc:
        logger.warning("Failed to query Shioaji usage(): %s", exc)
        return None, None


def _pick_regime_for_date(
    regime_list: list[MarketRegimeDay],
    target_date: str,
) -> MarketRegimeDay | None:
    if not regime_list:
        return None
    for day in reversed(regime_list):
        if day.trade_date == target_date:
            return day
    return regime_list[-1]


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    settings = load_app_settings()
    assert settings.db_path is not None
    assert settings.drive_folders_path is not None
    assert settings.local_state_path is not None

    cache = MarketCache(settings.db_path)
    stats = cache.get_stats()
    folders = _read_json_file(settings.drive_folders_path)
    local_state = _read_json_file(settings.local_state_path)

    print("=== Momentum Screener System Status ===")
    print(f"Project Root        : {settings.project_root}")
    print(f"Timezone            : {settings.timezone} (now: {_taipei_now_str()})")
    print(f"Drive Root Folder   : {settings.drive_root_folder_id}")
    print(f"Monthly Folders JSON: {len(folders)}/12 configured ({settings.drive_folders_path})")
    print(f"Drive SQLite ID     : {local_state.get('gdrive_db_file_id') or '(not synced yet)'}")
    print(f"Google Sheets ID    : {local_state.get('spreadsheet_id') or '(not created yet)'}")
    if local_state.get("spreadsheet_url"):
        print(f"Google Sheets URL   : {local_state['spreadsheet_url']}")

    print("\n--- Local SQLite Cache ---")
    if stats["exists"]:
        print(f"DB Path             : {stats['db_path']} ({stats['size_mb']:.2f} MB)")
        print(
            f"stock_daily         : {stats['stock_rows']:,} rows / {stats['stock_dates']} dates "
            f"(latest: {stats['latest_stock_date']})"
        )
        print(
            f"taiex_daily         : {stats['taiex_dates']} dates "
            f"(latest: {stats['latest_taiex_date']})"
        )
        print(f"disposition_records : {stats['disposition_rows']:,} rows")
        print(f"intraday_1230_checks: {stats['intraday_1230_rows']:,} rows")
    else:
        print(f"DB Path             : {stats['db_path']} (NOT FOUND locally)")

    print("\n--- Shioaji API Check ---")
    with ExitStack() as stack:
        sj_client = _enter_shioaji_client(stack, settings, required=False)
        if sj_client is None:
            print(f"Shioaji Status      : UNAVAILABLE (simulation={settings.sj_simulation})")
        else:
            used_mb, rem_mb = _safe_shioaji_usage(sj_client)
            print(f"Shioaji Status      : CONNECTED (simulation={settings.sj_simulation})")
            if used_mb is not None and rem_mb is not None:
                print(f"Shioaji Traffic     : used {used_mb:.2f} MB / remaining {rem_mb:.2f} MB")
            else:
                print("Shioaji Traffic     : usage() unavailable")
    return 0


def cmd_restore_db(args: argparse.Namespace) -> int:
    settings = load_app_settings()
    assert settings.db_path is not None

    drive_sync = _make_drive_sync(settings)
    restored = drive_sync.restore_sqlite_from_drive(settings.db_path)
    if not restored:
        print("[INFO] Google Drive `策略數據/` 尚無 `market_cache.sqlite` 可還原。")
        return 0

    cache = MarketCache(settings.db_path)
    stats = cache.get_stats()
    print(f"[OK] 已還原 SQLite 至 {stats['db_path']} ({stats['size_mb']:.2f} MB)")
    print(
        f"     stock_daily={stats['stock_dates']}日 (最新 {stats['latest_stock_date']})｜"
        f"taiex_daily={stats['taiex_dates']}日 (最新 {stats['latest_taiex_date']})"
    )
    return 0


def cmd_backfill(args: argparse.Namespace) -> int:
    settings = load_app_settings()
    strategy_config = load_strategy_config(settings.strategy_config_path)
    assert settings.db_path is not None

    target_date = _normalize_target_date(args.date)
    drive_sync = _make_drive_sync(settings)

    if not args.no_drive and not settings.db_path.exists():
        logger.info("Local SQLite not found; attempting restore from Google Drive before backfill...")
        drive_sync.restore_sqlite_from_drive(settings.db_path)

    cache = MarketCache(settings.db_path)
    cache.init_schema()
    twse_client = TwseClient()

    with ExitStack() as stack:
        sj_client = _enter_shioaji_client(stack, settings, required=False)
        manager = MarketDataManager(
            cache=cache,
            twse_client=twse_client,
            shioaji_client=sj_client,
            strategy_config=strategy_config,
            calendar_md_path=settings.calendar_md_path,
        )
        summary = manager.backfill_history(
            target_date=target_date,
            stock_trading_days=args.days,
            taiex_months=args.taiex_months,
        )
        used_mb, rem_mb = _safe_shioaji_usage(sj_client)

    db_file_id: str | None = None
    if not args.no_drive:
        db_file_id = drive_sync.sync_sqlite_to_drive(cache)

    stats = cache.get_stats()
    print("=== Backfill Summary ===")
    print(f"Target Date       : {summary['target_date']}")
    print(
        f"TAIEX             : fetched {summary['taiex_months_fetched']} months "
        f"(+{summary['taiex_rows_upserted']} rows) -> total {summary['total_taiex_dates']} dates "
        f"(latest {summary['latest_taiex_date']})"
    )
    print(
        f"TWSE Stock/ETF    : fetched {summary['stock_days_fetched']} days "
        f"(+{summary['stock_rows_upserted']:,} rows) -> total {summary['total_stock_dates']} dates "
        f"(latest {summary['latest_stock_date']})"
    )
    print(
        f"Limits/Punish     : limits_updated={summary['limits_updated']}, "
        f"dispositions_upserted={summary['dispositions_upserted']}, pruned={summary['pruned_rows']}"
    )
    print(f"SQLite Size       : {stats['size_mb']:.2f} MB ({stats['db_path']})")
    if db_file_id:
        print(f"Drive SQLite Sync : OK (file_id={db_file_id})")
    else:
        print("Drive SQLite Sync : SKIPPED (--no-drive)")
    if used_mb is not None and rem_mb is not None:
        print(f"Shioaji Traffic   : used {used_mb:.2f} MB / remaining {rem_mb:.2f} MB")
    return 0


def _load_run_holdings(
    args: argparse.Namespace,
    gsheets_sync: GoogleSheetsSync | None,
) -> list[Holding]:
    sheets_holdings: list[Holding] = []
    if gsheets_sync is not None and not args.no_sheets:
        sheets_holdings = gsheets_sync.read_holdings()

    csv_holdings: list[Holding] = []
    if args.holdings_csv:
        csv_holdings = load_holdings_csv(args.holdings_csv)

    return merge_holdings(sheets_holdings, csv_holdings)


def _run_intraday_1230(
    args: argparse.Namespace,
    settings: AppSettings,
    strategy_config: StrategyConfig,
    target_date: str,
    run_time_tst: str,
    cache: MarketCache,
    drive_sync: DriveSync,
    gsheets_sync: GoogleSheetsSync | None,
    holdings: list[Holding],
) -> int:
    with ExitStack() as stack:
        sj_client = _enter_shioaji_client(stack, settings, required=bool(holdings))
        manager = MarketDataManager(
            cache=cache,
            twse_client=TwseClient(),
            shioaji_client=sj_client,
            strategy_config=strategy_config,
            calendar_md_path=settings.calendar_md_path,
        )
        checks = manager.fetch_intraday_1230_checks(
            trade_date=target_date,
            holdings=holdings,
            strategy_config=strategy_config,
        )
        used_mb, rem_mb = _safe_shioaji_usage(sj_client)

    active_disps = cache.get_active_dispositions(target_date)
    taiex_df = cache.get_taiex_daily(end_date=target_date)
    regime_list = evaluate_market_regime(taiex_df, strategy_config)
    regime_today = _pick_regime_for_date(regime_list, target_date)
    regime_history_20d = regime_list[-20:]

    holding_codes = [h.code for h in holdings]
    holding_stock_df = (
        cache.get_stock_daily(end_date=target_date, codes=holding_codes) if holding_codes else None
    )
    trading_dates = cache.get_stock_trading_dates()

    exit_results = evaluate_intraday_1230_exits(
        holdings=holdings,
        trade_date=target_date,
        intraday_checks=checks,
        dispositions=active_disps,
        config=strategy_config,
        stock_df=holding_stock_df,
        trading_dates=trading_dates,
    )

    if not args.no_drive:
        db_file_id = drive_sync.sync_sqlite_to_drive(cache)
        db_sync_status = f"已同步至 Google Drive (file_id={db_file_id})"
    else:
        db_sync_status = "已略過 (--no-drive)"

    report = RunReport(
        run_time_tst=run_time_tst,
        session="intraday_1230",
        trade_date=target_date,
        stock_count=0,
        etf_count=0,
        regime_today=regime_today,
        regime_history_20d=regime_history_20d,
        candidates=[],
        holdings_input=holdings,
        exit_results=exit_results,
        shioaji_used_mb=used_mb,
        shioaji_remaining_mb=rem_mb,
        db_sync_status=db_sync_status,
    )

    sheets_url: str | None = None
    if gsheets_sync is not None and not args.no_sheets:
        sheets_url = gsheets_sync.sync_intraday_1230(report)

    print("=== Intraday 12:30 Exit Monitor Summary ===")
    print(f"Run Time (TST)    : {run_time_tst}")
    print(f"Trade Date        : {target_date}")
    print(f"Holdings Checked  : {len(holdings)} (Excel output: NONE by design)")
    for ex in exit_results:
        p1230 = f"{ex.price_1230:.2f}" if ex.price_1230 is not None else "N/A"
        ma10 = f"{ex.ma10_1230:.2f}" if ex.ma10_1230 is not None else "N/A"
        print(
            f"  - {ex.code} {ex.name}: 12:30={p1230}, 10MA={ma10}, "
            f"處置={ex.disposition_status}, 動作={ex.final_action}"
        )
    print(f"SQLite Drive Sync : {db_sync_status}")
    if sheets_url:
        print(f"Google Sheets     : {sheets_url}")
    if used_mb is not None and rem_mb is not None:
        print(f"Shioaji Traffic   : used {used_mb:.2f} MB / remaining {rem_mb:.2f} MB")
    return 0


def _run_postmarket_2100(
    args: argparse.Namespace,
    settings: AppSettings,
    strategy_config: StrategyConfig,
    target_date: str,
    run_time_tst: str,
    cache: MarketCache,
    drive_sync: DriveSync,
    gsheets_sync: GoogleSheetsSync | None,
    holdings: list[Holding],
) -> int:
    assert settings.output_dir is not None

    with ExitStack() as stack:
        sj_client = _enter_shioaji_client(stack, settings, required=False)
        manager = MarketDataManager(
            cache=cache,
            twse_client=TwseClient(),
            shioaji_client=sj_client,
            strategy_config=strategy_config,
            calendar_md_path=settings.calendar_md_path,
        )
        sync_info = manager.sync_postmarket_day(target_date)
        intraday_checks = manager.ensure_1230_checks_for_postmarket(
            trade_date=target_date,
            holdings=holdings,
            strategy_config=strategy_config,
        )
        used_mb, rem_mb = _safe_shioaji_usage(sj_client)

    taiex_df = cache.get_taiex_daily(end_date=target_date)
    regime_list = evaluate_market_regime(taiex_df, strategy_config)
    regime_today = _pick_regime_for_date(regime_list, target_date)
    regime_history_20d = regime_list[-20:]

    stock_df = cache.get_stock_daily(end_date=target_date)
    active_disps = cache.get_active_dispositions(target_date)
    trading_dates = cache.get_stock_trading_dates()

    # Compute indicators once and share across screener and post-market exit evaluator
    ind_df = compute_stock_indicators(stock_df) if not stock_df.empty else stock_df
    candidates = screen_stocks(
        stock_df=ind_df,
        trade_date=target_date,
        regime_today=regime_today,
        dispositions=active_disps,
        config=strategy_config,
        precomputed_indicators=True,
    )
    exit_results = evaluate_postmarket_exits(
        holdings=holdings,
        stock_df=ind_df,
        trade_date=target_date,
        intraday_checks=intraday_checks,
        dispositions=active_disps,
        config=strategy_config,
        trading_dates=trading_dates,
        precomputed_indicators=True,
    )

    stock_count = 0
    etf_count = 0
    if not stock_df.empty:
        day_slice = stock_df[stock_df["trade_date"].astype(str) == target_date]
        if "asset_type" in day_slice.columns:
            types = day_slice["asset_type"].astype(str).str.upper()
            stock_count = int((types == "STOCK").sum())
            etf_count = int((types == "ETF").sum())
        else:
            stock_count = int(len(day_slice))

    # Sync SQLite to Drive first so db_sync_status in the Excel/Sheets overview reflects real status
    if not args.no_drive:
        db_file_id = drive_sync.sync_sqlite_to_drive(cache)
        db_sync_status = f"已同步至 Google Drive (file_id={db_file_id})"
    else:
        db_sync_status = "已略過 (--no-drive)"

    report = RunReport(
        run_time_tst=run_time_tst,
        session="postmarket_2100",
        trade_date=target_date,
        stock_count=stock_count,
        etf_count=etf_count,
        regime_today=regime_today,
        regime_history_20d=regime_history_20d,
        candidates=candidates,
        holdings_input=holdings,
        exit_results=exit_results,
        shioaji_used_mb=used_mb,
        shioaji_remaining_mb=rem_mb,
        db_sync_status=db_sync_status,
    )

    # Generate dated & latest post-market Excel reports
    yyyymmdd = target_date.replace("-", "")
    dated_xlsx = settings.output_dir / f"momentum_screener_{yyyymmdd}.xlsx"
    latest_xlsx = settings.output_dir / "momentum_screener_latest.xlsx"
    write_postmarket_excel(report, dated_xlsx)
    shutil.copy2(dated_xlsx, latest_xlsx)

    excel_drive_info: dict[str, str] | None = None
    if not args.no_drive:
        excel_drive_info = drive_sync.upload_monthly_excel(dated_xlsx, target_date)

    sheets_url: str | None = None
    if gsheets_sync is not None and not args.no_sheets:
        sheets_url = gsheets_sync.sync_postmarket_2100(report)

    print("=== Post-Market 21:00 Screener & Exit Summary ===")
    print(f"Run Time (TST)    : {run_time_tst}")
    print(f"Trade Date        : {target_date}")
    print(
        f"Data Synced       : stock_rows={sync_info['stock_rows']}, "
        f"taiex_rows={sync_info['taiex_rows']}, "
        f"universe={stock_count} stocks + {etf_count} ETFs"
    )
    if regime_today is not None:
        print(
            f"TAIEX Close       : {regime_today.close:,.2f} | "
            f"S1={regime_today.s1_light} | S2={regime_today.s2_light} | S3={regime_today.s3_light}"
        )
    print(f"Candidates Found  : {len(candidates)}")
    for cand in candidates[:5]:
        print(
            f"  #{cand.rank} {cand.code} {cand.name} ({cand.asset_type}) "
            f"RS={cand.rs_score:.4f} [{cand.trigger_type}] close={cand.close:.2f}"
        )
    print(f"Holdings Checked  : {len(exit_results)}")
    for ex in exit_results:
        print(f"  - {ex.code} {ex.name}: {ex.final_action} (處置={ex.disposition_status})")
    print(f"Excel Report      : {dated_xlsx}")
    print(f"Excel Latest      : {latest_xlsx}")
    if excel_drive_info:
        print(
            f"Drive Monthly XLSX: 策略數據/{excel_drive_info['folder_name']}/"
            f"{excel_drive_info['file_name']} ({excel_drive_info['url']})"
        )
    print(f"SQLite Drive Sync : {db_sync_status}")
    if sheets_url:
        print(f"Google Sheets     : {sheets_url}")
    if used_mb is not None and rem_mb is not None:
        print(f"Shioaji Traffic   : used {used_mb:.2f} MB / remaining {rem_mb:.2f} MB")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    settings = load_app_settings()
    strategy_config = load_strategy_config(settings.strategy_config_path)
    assert settings.db_path is not None

    target_date = _normalize_target_date(args.date)
    run_time_tst = _taipei_now_str()

    # Trading day whitelist guard (zero API calls on holidays/weekends unless --force)
    if not args.force and not is_trading_day(target_date, md_path=settings.calendar_md_path):
        print(f"[SKIP] {target_date} 非開盤交易日，略過 {args.session} 執行（零 API 呼叫）。")
        return 0

    drive_sync = _make_drive_sync(settings)
    if not settings.db_path.exists() and not args.no_drive:
        logger.info("Local SQLite missing at %s; auto-restoring from Google Drive...", settings.db_path)
        restored = drive_sync.restore_sqlite_from_drive(settings.db_path)
        if restored:
            logger.info("Restored market_cache.sqlite from Google Drive.")
        else:
            logger.info("No remote market_cache.sqlite found on Drive; initializing fresh DB.")

    cache = MarketCache(settings.db_path)
    cache.init_schema()

    gsheets_sync = None if args.no_sheets else _make_gsheets_sync(settings)
    holdings = _load_run_holdings(args, gsheets_sync)

    if args.session == "intraday_1230":
        return _run_intraday_1230(
            args=args,
            settings=settings,
            strategy_config=strategy_config,
            target_date=target_date,
            run_time_tst=run_time_tst,
            cache=cache,
            drive_sync=drive_sync,
            gsheets_sync=gsheets_sync,
            holdings=holdings,
        )

    return _run_postmarket_2100(
        args=args,
        settings=settings,
        strategy_config=strategy_config,
        target_date=target_date,
        run_time_tst=run_time_tst,
        cache=cache,
        drive_sync=drive_sync,
        gsheets_sync=gsheets_sync,
        holdings=holdings,
    )


# ---------------------------------------------------------------------------
# Argument parser & entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="momentum-screener",
        description="台股強勢股動能策略篩選與雙時段出場監控系統 CLI",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging on stderr.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = subparsers.add_parser(
        "status",
        help="Check Shioaji login/quota, local SQLite cache stats, Drive folders, and Google Sheets ID.",
    )
    p_status.set_defaults(func=cmd_status)

    # backfill
    p_backfill = subparsers.add_parser(
        "backfill",
        help="Backfill TWSE historical stock/ETF quotes and TAIEX history into SQLite and sync to Drive.",
    )
    p_backfill.add_argument("--date", default=None, help="Target end date (YYYY-MM-DD, default: today TST).")
    p_backfill.add_argument("--days", type=int, default=270, help="Trading days of stock/ETF history (default: 270).")
    p_backfill.add_argument("--taiex-months", type=int, default=66, help="Months of TAIEX history (default: 66).")
    p_backfill.add_argument("--no-drive", action="store_true", help="Skip Google Drive restore/sync.")
    p_backfill.set_defaults(func=cmd_backfill)

    # restore-db
    p_restore = subparsers.add_parser(
        "restore-db",
        help="Download market_cache.sqlite from Google Drive 策略數據/.",
    )
    p_restore.set_defaults(func=cmd_restore_db)

    # run
    p_run = subparsers.add_parser(
        "run",
        help="Run intraday_1230 exit monitor or postmarket_2100 full screener + reporting pipeline.",
    )
    p_run.add_argument(
        "--session",
        required=True,
        choices=["intraday_1230", "postmarket_2100"],
        help="Execution session: intraday_1230 (no .xlsx) or postmarket_2100 (full Excel + Sheets + Drive).",
    )
    p_run.add_argument("--date", default=None, help="Target trading date (YYYY-MM-DD, default: today TST).")
    p_run.add_argument("--force", action="store_true", help="Bypass 2027 trading-day holiday guard.")
    p_run.add_argument("--holdings-csv", default=None, help="Optional CSV file of holdings to merge/override.")
    p_run.add_argument("--no-sheets", action="store_true", help="Skip Google Sheets read/sync.")
    p_run.add_argument("--no-drive", action="store_true", help="Skip Google Drive restore, Excel upload, and SQLite sync.")
    p_run.set_defaults(func=cmd_run)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(verbose=bool(getattr(args, "verbose", False)))
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
