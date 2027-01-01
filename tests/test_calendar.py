"""Unit tests for TWSE 2027 trading calendar parsing and holding-day logic."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from momentum.calendar import (
    count_holding_trading_days,
    is_trading_day,
    load_trading_days_2027,
    next_trading_day,
    previous_trading_day,
)
from momentum.config import load_app_settings, load_strategy_config


def test_load_trading_days_2027_exact_count_and_boundaries():
    days = load_trading_days_2027()
    assert len(days) == 242
    assert days == sorted(set(days))
    assert days[0] == "2027-01-04"
    assert days[-1] == "2027-12-30"

    # Verify exact monthly counts from docs/twse_2027_trading_days.md
    expected_monthly = {
        "2027-01": 20,
        "2027-02": 13,
        "2027-03": 22,
        "2027-04": 19,
        "2027-05": 21,
        "2027-06": 21,
        "2027-07": 22,
        "2027-08": 22,
        "2027-09": 20,
        "2027-10": 19,
        "2027-11": 22,
        "2027-12": 21,
    }
    for ym, expected_count in expected_monthly.items():
        actual = sum(1 for d in days if d.startswith(ym))
        assert actual == expected_count, f"Mismatch for {ym}: {actual} != {expected_count}"


@pytest.mark.parametrize(
    "holiday",
    [
        "2027-01-01",  # New Year's Day
        "2027-02-02",  # Settlement-only before Lunar New Year
        "2027-02-03",  # Settlement-only before Lunar New Year
        "2027-02-04",  # Little New Year's Eve
        "2027-02-05",  # Lunar New Year's Eve
        "2027-02-08",  # Lunar New Year
        "2027-02-09",  # Lunar New Year observed
        "2027-02-10",  # Lunar New Year observed
        "2027-03-01",  # 228 Peace Memorial Day observed
        "2027-04-05",  # Tomb Sweeping Day
        "2027-04-06",  # Children's Day observed
        "2027-04-30",  # Labor Day observed
        "2027-06-09",  # Dragon Boat Festival
        "2027-09-15",  # Mid-Autumn Festival
        "2027-09-28",  # Teachers' Day
        "2027-10-11",  # National Day observed
        "2027-10-25",  # Retrocession Day
        "2027-12-24",  # Constitution Day observed
        "2027-12-31",  # 2028 New Year's Day observed
        "2027-01-02",  # Saturday
        "2027-01-03",  # Sunday
    ],
)
def test_2027_holidays_and_weekends_excluded(holiday: str):
    assert is_trading_day(holiday) is False


@pytest.mark.parametrize(
    "open_day",
    [
        "2027-01-04",  # First trading day of 2027
        "2027-02-01",  # Pre-LNY final trading day
        "2027-02-11",  # Post-LNY first trading day
        "2027-03-02",
        "2027-12-30",  # Last trading day of 2027
    ],
)
def test_2027_key_trading_days_included(open_day: str):
    assert is_trading_day(open_day) is True


def test_non_2027_weekday_fallback_and_input_types():
    assert is_trading_day("2026-12-31") is True   # Thursday
    assert is_trading_day(date(2026, 12, 26)) is False  # Saturday
    assert is_trading_day(datetime(2026, 12, 27, 12, 30)) is False  # Sunday
    assert is_trading_day("2026/12/31") is True
    assert is_trading_day("20261231") is True


def test_previous_and_next_trading_day_across_holidays():
    # Across Lunar New Year break (Feb 2 - Feb 10 closed)
    assert previous_trading_day("2027-02-11") == "2027-02-01"
    assert next_trading_day("2027-02-01") == "2027-02-11"
    # Across year boundary (2027-01-01 holiday, Jan 2-3 weekend -> 2026-12-31)
    assert previous_trading_day("2027-01-04") == "2026-12-31"
    # Regular Monday -> Friday
    assert previous_trading_day("2027-01-11") == "2027-01-08"
    # Across Tomb Sweeping / Children's Day (Apr 5-6 closed)
    assert previous_trading_day("2027-04-07") == "2027-04-02"


def test_count_holding_trading_days_inclusive_and_strict():
    # Bought at T+1 open on 2027-01-04:
    # End of 2027-01-04 = 1 completed trading day (< 2, no momentum exit yet)
    assert count_holding_trading_days("2027-01-04", "2027-01-04") == 1
    # End of next trading day 2027-01-05 = 2 completed trading days (>= 2 -> triggers momentum exit)
    assert count_holding_trading_days("2027-01-04", "2027-01-05") == 2
    assert count_holding_trading_days("2027-01-04", "2027-01-08") == 5
    # Before entry date -> 0
    assert count_holding_trading_days("2027-01-05", "2027-01-04") == 0
    # Across Lunar New Year holiday: Feb 1 + Feb 11 = 2 trading days
    assert count_holding_trading_days("2027-02-01", "2027-02-11") == 2

    # Non-inclusive (strictly after entry_date up to and including current_date)
    assert count_holding_trading_days("2027-01-04", "2027-01-04", inclusive=False) == 0
    assert count_holding_trading_days("2027-01-04", "2027-01-05", inclusive=False) == 1
    assert count_holding_trading_days("2027-02-01", "2027-02-11", inclusive=False) == 1

    # Explicit trading_dates list (e.g. from SQLite)
    custom_dates = ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"]
    assert count_holding_trading_days("2026-12-30", "2027-01-04", trading_dates=custom_dates) == 3
    assert (
        count_holding_trading_days(
            "2026-12-30", "2027-01-04", trading_dates=custom_dates, inclusive=False
        )
        == 2
    )


def test_config_and_settings_defaults():
    cfg = load_strategy_config()
    assert cfg.min_avg_amount_5d == 30_000_000.0
    assert cfg.rs_weight_20d == 0.6
    assert cfg.rs_weight_60d == 0.4
    assert cfg.min_rs_score == 0.75
    assert cfg.s3_major_mas == (60, 120, 240, 480, 720, 1200)
    assert cfg.hard_stop_loss_pct == -0.15
    assert pytest.approx(cfg.hard_stop_multiplier) == 0.85
    assert cfg.min_holding_days_for_momentum_exit == 2
    assert cfg.ma10_require_black_candle is False
    assert cfg.cond2_prev_rsi6_min == 72.0
    assert cfg.cond2_max_daily_return == -0.04
    assert cfg.cond2_min_vol_ratio == 1.8
    assert cfg.cond3_min_peak_return == 0.18
    assert cfg.cond3_min_drawdown_from_peak == 0.10
    assert cfg.stock_daily_keep_trading_days == 400
    assert cfg.taiex_keep_all is True

    settings = load_app_settings()
    assert settings.drive_root_folder_id == "1UFCJP4eo92dEWxKnMQ6RKiOOrFPTxR3y"
    assert settings.apikey_drive_file_id == "1tnStkgz3HWpLWyTtVA1iez9VcwF79QVp"
    assert settings.sj_simulation is True
    assert settings.db_path.name == "market_cache.sqlite"
    assert settings.drive_folders_path.is_file()


def _clear_shioaji_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "SJ_API_KEY",
        "SJ_SEC_KEY",
        "SJ_SECRET_KEY",
        "API_KEY",
        "SECRET_KEY",
        "SHIOAJI_API_KEY",
        "SHIOAJI_SECRET_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def test_load_shioaji_credentials_retries_transient_rate_limit_then_succeeds(
    tmp_path, monkeypatch
):
    import stat
    import subprocess
    from pathlib import Path

    from momentum.config import load_shioaji_credentials
    from momentum.models import AppSettings

    _clear_shioaji_env(monkeypatch)
    settings = AppSettings(
        project_root=tmp_path,
        apikey_drive_file_id="dummy-drive-file-id",
        secrets_dir=tmp_path / ".secrets",
    )

    calls = {"n": 0}
    sleeps: list[float] = []

    def fake_run(cmd, capture_output=True, text=True, check=False):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Error: googleapi: Error 403: RATE_LIMIT_EXCEEDED"
            )
        if calls["n"] == 2:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Error: HTTP 503 Service Unavailable"
            )
        out_path = Path(cmd[cmd.index("--out") + 1])
        out_path.write_text("SJ_API_KEY=dummy_api_123\nSJ_SEC_KEY=dummy_sec_456\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    api_key, sec_key = load_shioaji_credentials(
        settings,
        max_attempts=4,
        initial_backoff_sec=1.0,
        max_backoff_sec=10.0,
        sleep_fn=sleeps.append,
    )
    assert (api_key, sec_key) == ("dummy_api_123", "dummy_sec_456")
    assert calls["n"] == 3
    assert sleeps == [1.0, 2.0]
    saved = settings.secrets_dir / "APIKEY.txt"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600


def test_load_shioaji_credentials_fails_fast_on_non_transient_error(tmp_path, monkeypatch):
    import subprocess

    from momentum.config import load_shioaji_credentials
    from momentum.models import AppSettings

    _clear_shioaji_env(monkeypatch)
    settings = AppSettings(
        project_root=tmp_path,
        apikey_drive_file_id="missing-file-id",
        secrets_dir=tmp_path / ".secrets",
    )

    calls = {"n": 0}
    sleeps: list[float] = []

    def fake_run(cmd, capture_output=True, text=True, check=False):
        calls["n"] += 1
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Error: googleapi: Error 404: File not found"
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to download Shioaji credentials"):
        load_shioaji_credentials(
            settings,
            max_attempts=4,
            initial_backoff_sec=1.0,
            sleep_fn=sleeps.append,
        )
    assert calls["n"] == 1
    assert sleeps == []


def test_load_shioaji_credentials_exhausts_bounded_retries_on_429(tmp_path, monkeypatch):
    import subprocess

    from momentum.config import load_shioaji_credentials
    from momentum.models import AppSettings

    _clear_shioaji_env(monkeypatch)
    settings = AppSettings(
        project_root=tmp_path,
        apikey_drive_file_id="throttled-file-id",
        secrets_dir=tmp_path / ".secrets",
    )

    calls = {"n": 0}
    sleeps: list[float] = []

    def fake_run(cmd, capture_output=True, text=True, check=False):
        calls["n"] += 1
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Error: 429 Too Many Requests: Quota exceeded"
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to download Shioaji credentials"):
        load_shioaji_credentials(
            settings,
            max_attempts=3,
            initial_backoff_sec=0.5,
            max_backoff_sec=5.0,
            sleep_fn=sleeps.append,
        )
    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]

