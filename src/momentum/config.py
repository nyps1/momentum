"""Configuration loading and secure Shioaji credential retrieval."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional

import yaml
from dotenv import load_dotenv

from momentum.models import AppSettings, StrategyConfig

DEFAULT_DRIVE_ROOT_FOLDER_ID = "1UFCJP4eo92dEWxKnMQ6RKiOOrFPTxR3y"
DEFAULT_APIKEY_DRIVE_FILE_ID = "1tnStkgz3HWpLWyTtVA1iez9VcwF79QVp"

_API_KEY_ALIASES = {
    "SJ_API_KEY",
    "API_KEY",
    "APIKEY",
    "SHIOAJI_API_KEY",
    "KEY",
}
_SECRET_KEY_ALIASES = {
    "SJ_SEC_KEY",
    "SJ_SECRET_KEY",
    "SECRET_KEY",
    "SEC_KEY",
    "SECRETKEY",
    "SHIOAJI_SECRET_KEY",
    "SHIOAJI_SEC_KEY",
    "SECRET",
}


def get_project_root() -> Path:
    """Resolve the momentum repository root directory."""
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "pyproject.toml").exists() or (candidate / "config").exists():
        return candidate
    return Path.cwd().resolve()


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return default


def load_app_settings(project_root: Path | str | None = None) -> AppSettings:
    """Load runtime application settings from defaults and optional environment overrides."""
    root = Path(project_root).resolve() if project_root is not None else get_project_root()
    env_file = root / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)

    drive_root_folder_id = (
        os.environ.get("DRIVE_ROOT_FOLDER_ID", "").strip() or DEFAULT_DRIVE_ROOT_FOLDER_ID
    )
    apikey_drive_file_id = (
        os.environ.get("APIKEY_DRIVE_FILE_ID", "").strip() or DEFAULT_APIKEY_DRIVE_FILE_ID
    )
    sj_simulation = _parse_bool(os.environ.get("SJ_SIMULATION"), default=True)

    db_env = os.environ.get("MOMENTUM_DB_PATH", "").strip()
    output_env = os.environ.get("MOMENTUM_OUTPUT_DIR", "").strip()

    db_path = (
        (Path(db_env) if Path(db_env).is_absolute() else root / db_env)
        if db_env
        else root / "data" / "market_cache.sqlite"
    )
    output_dir = (
        (Path(output_env) if Path(output_env).is_absolute() else root / output_env)
        if output_env
        else root / "output"
    )

    return AppSettings(
        project_root=root,
        drive_root_folder_id=drive_root_folder_id,
        apikey_drive_file_id=apikey_drive_file_id,
        sj_simulation=sj_simulation,
        db_path=db_path,
        output_dir=output_dir,
        local_state_path=root / "config" / "local_state.json",
        drive_folders_path=root / "config" / "drive_folders.json",
        strategy_config_path=root / "config" / "strategy.yaml",
        calendar_md_path=root / "docs" / "twse_2027_trading_days.md",
        secrets_dir=root / ".secrets",
        timezone="Asia/Taipei",
    )


def _as_int_tuple(raw: Any, default: tuple[int, ...]) -> tuple[int, ...]:
    if raw is None:
        return default
    return tuple(int(v) for v in raw)


def load_strategy_config(path: Path | str | None = None) -> StrategyConfig:
    """Load StrategyConfig from YAML (defaults to config/strategy.yaml)."""
    cfg_path = (
        Path(path)
        if path is not None
        else get_project_root() / "config" / "strategy.yaml"
    )
    defaults = StrategyConfig()
    if not cfg_path.is_file():
        return defaults

    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    universe = raw.get("universe", {}) or {}
    flt = raw.get("filter", {}) or {}
    entry_a = raw.get("entry_a", {}) or {}
    entry_b = raw.get("entry_b", {}) or {}
    warnings = raw.get("warnings", {}) or {}
    regime = raw.get("regime", {}) or {}
    exits = raw.get("exits", {}) or {}
    cache = raw.get("cache", {}) or {}

    return StrategyConfig(
        include_stock=bool(universe.get("include_stock", defaults.include_stock)),
        include_etf=bool(universe.get("include_etf", defaults.include_etf)),
        min_avg_amount_5d=float(flt.get("min_avg_amount_5d", defaults.min_avg_amount_5d)),
        rs_weight_20d=float(flt.get("rs_weight_20d", defaults.rs_weight_20d)),
        rs_weight_60d=float(flt.get("rs_weight_60d", defaults.rs_weight_60d)),
        min_rs_score=float(flt.get("min_rs_score", defaults.min_rs_score)),
        trend_ma_window=int(flt.get("trend_ma_window", defaults.trend_ma_window)),
        ma_vol_window=int(flt.get("ma_vol_window", defaults.ma_vol_window)),
        entry_a_near_high60_ratio=float(
            entry_a.get("near_high60_ratio", defaults.entry_a_near_high60_ratio)
        ),
        entry_a_dist_ma20_min=float(
            entry_a.get("dist_ma20_min", defaults.entry_a_dist_ma20_min)
        ),
        entry_a_dist_ma20_max=float(
            entry_a.get("dist_ma20_max", defaults.entry_a_dist_ma20_max)
        ),
        entry_a_dist_low20_min=float(
            entry_a.get("dist_low20_min", defaults.entry_a_dist_low20_min)
        ),
        entry_a_dist_low20_max=float(
            entry_a.get("dist_low20_max", defaults.entry_a_dist_low20_max)
        ),
        entry_a_dist_low20_ma20_min=float(
            entry_a.get("dist_low20_ma20_min", defaults.entry_a_dist_low20_ma20_min)
        ),
        entry_a_min_daily_return=float(
            entry_a.get("min_daily_return", defaults.entry_a_min_daily_return)
        ),
        entry_a_min_vol_ratio=float(
            entry_a.get("min_vol_ratio", defaults.entry_a_min_vol_ratio)
        ),
        entry_b_breakout_mas=_as_int_tuple(
            entry_b.get("breakout_mas"), defaults.entry_b_breakout_mas
        ),
        entry_b_min_daily_return=float(
            entry_b.get("min_daily_return", defaults.entry_b_min_daily_return)
        ),
        entry_b_min_vol_ratio=float(
            entry_b.get("min_vol_ratio", defaults.entry_b_min_vol_ratio)
        ),
        limit_up_return_fallback=float(
            warnings.get("limit_up_return_fallback", defaults.limit_up_return_fallback)
        ),
        s2_ma_window=int(regime.get("s2_ma_window", defaults.s2_ma_window)),
        s3_major_mas=_as_int_tuple(regime.get("s3_major_mas"), defaults.s3_major_mas),
        s3_lower_unlock_mas=_as_int_tuple(
            regime.get("s3_lower_unlock_mas"), defaults.s3_lower_unlock_mas
        ),
        s3_touch_tolerance=float(
            regime.get("s3_touch_tolerance", defaults.s3_touch_tolerance)
        ),
        s3_lower_shadow_ratio_min=float(
            regime.get("s3_lower_shadow_ratio_min", defaults.s3_lower_shadow_ratio_min)
        ),
        s3_rebound_from_low_min=float(
            regime.get("s3_rebound_from_low_min", defaults.s3_rebound_from_low_min)
        ),
        s3_overhead_fail_days=int(
            regime.get("s3_overhead_fail_days", defaults.s3_overhead_fail_days)
        ),
        enable_unlock_ma_breakdown_stop=bool(
            regime.get(
                "enable_unlock_ma_breakdown_stop",
                defaults.enable_unlock_ma_breakdown_stop,
            )
        ),
        hard_stop_loss_pct=float(
            exits.get("hard_stop_loss_pct", defaults.hard_stop_loss_pct)
        ),
        min_holding_days_for_momentum_exit=int(
            exits.get(
                "min_holding_days_for_momentum_exit",
                defaults.min_holding_days_for_momentum_exit,
            )
        ),
        intraday_check_time=str(
            exits.get("intraday_check_time", defaults.intraday_check_time)
        ),
        ma10_window=int(exits.get("ma10_window", defaults.ma10_window)),
        ma10_require_black_candle=bool(
            exits.get("ma10_require_black_candle", defaults.ma10_require_black_candle)
        ),
        rsi_period=int(exits.get("rsi_period", defaults.rsi_period)),
        cond2_prev_rsi6_min=float(
            exits.get("cond2_prev_rsi6_min", defaults.cond2_prev_rsi6_min)
        ),
        cond2_max_daily_return=float(
            exits.get("cond2_max_daily_return", defaults.cond2_max_daily_return)
        ),
        cond2_min_vol_ratio=float(
            exits.get("cond2_min_vol_ratio", defaults.cond2_min_vol_ratio)
        ),
        cond2_require_black_candle=bool(
            exits.get("cond2_require_black_candle", defaults.cond2_require_black_candle)
        ),
        cond3_min_peak_return=float(
            exits.get("cond3_min_peak_return", defaults.cond3_min_peak_return)
        ),
        cond3_min_drawdown_from_peak=float(
            exits.get(
                "cond3_min_drawdown_from_peak", defaults.cond3_min_drawdown_from_peak
            )
        ),
        exempt_disposition_momentum_exit=bool(
            exits.get(
                "exempt_disposition_momentum_exit",
                defaults.exempt_disposition_momentum_exit,
            )
        ),
        stock_daily_keep_trading_days=int(
            cache.get(
                "stock_daily_keep_trading_days", defaults.stock_daily_keep_trading_days
            )
        ),
        taiex_keep_all=bool(cache.get("taiex_keep_all", defaults.taiex_keep_all)),
    )


def _strip_quotes(val: str) -> str:
    v = val.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
        return v[1:-1].strip()
    return v


def _normalize_key(raw_key: str) -> str:
    cleaned = re.sub(r"^export\s+", "", raw_key.strip(), flags=re.IGNORECASE)
    return re.sub(r"[^A-Za-z0-9]+", "_", cleaned).strip("_").upper()


def _parse_credentials_text(text: str) -> tuple[str, str]:
    """Parse API key & secret key from JSON, key=value / key:value, or 2-line plain text.

    Never echoes credential contents in any raised exception.
    """
    stripped = text.strip()
    if not stripped:
        raise ValueError("Credentials file is empty.")

    # 1. Try JSON object
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            api_key = ""
            sec_key = ""
            for k, v in obj.items():
                if not isinstance(v, str):
                    continue
                nk = _normalize_key(str(k))
                if nk in _API_KEY_ALIASES and not api_key:
                    api_key = v.strip()
                elif nk in _SECRET_KEY_ALIASES and not sec_key:
                    sec_key = v.strip()
            if api_key and sec_key:
                return api_key, sec_key

    # 2. Try KEY=VALUE or KEY: VALUE lines (ASCII or full-width separators)
    api_key = ""
    sec_key = ""
    non_empty_lines: list[str] = []
    for raw_line in stripped.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        non_empty_lines.append(line)
        match = re.match(r"^([^=:：＝]+?)\s*[=:：＝]\s*(.+)$", line)
        if not match:
            continue
        nk = _normalize_key(match.group(1))
        val = _strip_quotes(match.group(2))
        if nk in _API_KEY_ALIASES and not api_key:
            api_key = val
        elif nk in _SECRET_KEY_ALIASES and not sec_key:
            sec_key = val

    if api_key and sec_key:
        return api_key, sec_key

    # 3. Fallback: two raw lines (line 1 = API key, line 2 = Secret key)
    if len(non_empty_lines) >= 2 and all(
        not any(sep in ln for sep in ("=", ":", "：", "＝"))
        for ln in non_empty_lines[:2]
    ):
        first = _strip_quotes(non_empty_lines[0])
        second = _strip_quotes(non_empty_lines[1])
        if first and second:
            return first, second

    raise ValueError("Unable to parse Shioaji API key and secret key from credentials file.")


def _read_creds_from_env() -> tuple[str, str] | None:
    api_candidates = ("SJ_API_KEY", "API_KEY", "SHIOAJI_API_KEY")
    sec_candidates = ("SJ_SEC_KEY", "SJ_SECRET_KEY", "SECRET_KEY", "SHIOAJI_SECRET_KEY")

    api_key = next((os.environ.get(k, "").strip() for k in api_candidates if os.environ.get(k, "").strip()), "")
    sec_key = next((os.environ.get(k, "").strip() for k in sec_candidates if os.environ.get(k, "").strip()), "")
    if api_key and sec_key:
        return api_key, sec_key
    return None


_TRANSIENT_GDRIVE_ERROR_RE = re.compile(
    r"(rate_limit_exceeded|ratelimitexceeded|userratelimitexceeded|quota\s+exceeded|"
    r"too\s+many\s+requests|backenderror|internalerror|service\s+unavailable|"
    r"temporarily\s+unavailable|timed?\s*out|\b(?:429|500|502|503|504)\b)",
    re.IGNORECASE,
)


def _is_transient_gdrive_error(stderr: str, stdout: str = "") -> bool:
    """Return True if gdrive CLI error output looks like a transient rate-limit or 5xx error."""
    combined = f"{stderr}\n{stdout}"
    return bool(_TRANSIENT_GDRIVE_ERROR_RE.search(combined))


def _download_apikey_from_drive(
    file_id: str,
    target_path: Path,
    *,
    max_attempts: int = 5,
    initial_backoff_sec: float = 2.0,
    max_backoff_sec: float = 30.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Download APIKEY.txt via gdrive CLI with bounded exponential backoff on transient errors."""
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        result = subprocess.run(
            [
                "gdrive",
                "readonly",
                "download",
                file_id,
                "--out",
                str(target_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and target_path.is_file():
            return

        if attempt < attempts and _is_transient_gdrive_error(
            result.stderr or "", result.stdout or ""
        ):
            delay = min(initial_backoff_sec * (2 ** (attempt - 1)), max_backoff_sec)
            if delay > 0:
                sleep_fn(delay)
            continue

        raise RuntimeError(
            "Failed to download Shioaji credentials file from Google Drive via gdrive CLI."
        )


def load_shioaji_credentials(
    settings: AppSettings | None = None,
    *,
    max_attempts: int = 5,
    initial_backoff_sec: float = 2.0,
    max_backoff_sec: float = 30.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """Load Shioaji (api_key, secret_key) safely without ever printing or logging secrets.

    Resolution order:
    1. Environment variables (`SJ_API_KEY`/`SJ_SEC_KEY` or `API_KEY`/`SECRET_KEY`),
       after loading `<project_root>/.env` (non-overriding).
    2. Local file `<secrets_dir>/APIKEY.txt` (or `<project_root>/APIKEY.txt`).
    3. Download `settings.apikey_drive_file_id` via `gdrive readonly download` into
       `<secrets_dir>/APIKEY.txt` with mode `0600` (with bounded retry/backoff on
       transient Google Drive rate-limit or 5xx errors).
    """
    cfg = settings or load_app_settings()

    env_file = cfg.project_root / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)

    env_creds = _read_creds_from_env()
    if env_creds is not None:
        return env_creds

    secrets_dir = cfg.secrets_dir or (cfg.project_root / ".secrets")
    local_candidates = [
        secrets_dir / "APIKEY.txt",
        cfg.project_root / "APIKEY.txt",
    ]
    for path in local_candidates:
        if path.is_file():
            try:
                return _parse_credentials_text(path.read_text(encoding="utf-8-sig"))
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to parse Shioaji credentials from {path.name}."
                ) from exc

    if not cfg.apikey_drive_file_id:
        raise RuntimeError(
            "Shioaji credentials not found in environment or local files, and no Drive file ID is configured."
        )

    secrets_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(secrets_dir, 0o700)
    except OSError:
        pass

    target_path = secrets_dir / "APIKEY.txt"
    _download_apikey_from_drive(
        cfg.apikey_drive_file_id,
        target_path,
        max_attempts=max_attempts,
        initial_backoff_sec=initial_backoff_sec,
        max_backoff_sec=max_backoff_sec,
        sleep_fn=sleep_fn,
    )

    try:
        os.chmod(target_path, 0o600)
    except OSError:
        pass

    try:
        return _parse_credentials_text(target_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise RuntimeError(
            "Downloaded Shioaji credentials file could not be parsed."
        ) from exc
