"""Shared dataclasses for configuration, market state, screening, exits, and reporting."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def _default_project_root() -> Path:
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "pyproject.toml").exists() or (candidate / "config").exists():
        return candidate
    return Path.cwd()


@dataclass
class StrategyConfig:
    """All tunable strategy, regime, exit, and SQLite retention parameters."""

    # Universe
    include_stock: bool = True
    include_etf: bool = True

    # Base screening filters
    min_avg_amount_5d: float = 30_000_000.0
    rs_weight_20d: float = 0.6
    rs_weight_60d: float = 0.4
    min_rs_score: float = 0.75
    trend_ma_window: int = 20
    ma_vol_window: int = 20

    # Entry A: near 60-day high chase
    entry_a_near_high60_ratio: float = 0.98
    entry_a_dist_ma20_min: float = 0.10
    entry_a_dist_ma20_max: float = 0.22
    entry_a_dist_low20_min: float = 0.12
    entry_a_dist_low20_max: float = 0.24
    entry_a_dist_low20_ma20_min: float = 0.08
    entry_a_min_daily_return: float = 0.02
    entry_a_min_vol_ratio: float = 1.3

    # Entry B: volume breakout above 60MA or 240MA
    entry_b_breakout_mas: tuple[int, ...] = (60, 240)
    entry_b_min_daily_return: float = 0.025
    entry_b_min_vol_ratio: float = 1.5

    # Warnings
    limit_up_return_fallback: float = 0.095

    # Market regime (Strategies 2 & 3)
    s2_ma_window: int = 60
    s3_major_mas: tuple[int, ...] = (60, 120, 240, 480, 720, 1200)
    s3_lower_unlock_mas: tuple[int, ...] = (120, 240, 480, 720, 1200)
    s3_touch_tolerance: float = 0.005
    s3_lower_shadow_ratio_min: float = 0.25
    s3_rebound_from_low_min: float = 0.005
    s3_overhead_fail_days: int = 3
    enable_unlock_ma_breakdown_stop: bool = True

    # Exit rules
    hard_stop_loss_pct: float = -0.15
    min_holding_days_for_momentum_exit: int = 2
    intraday_check_time: str = "12:30"
    ma10_window: int = 10
    ma10_require_black_candle: bool = False
    rsi_period: int = 6
    cond2_prev_rsi6_min: float = 72.0
    cond2_max_daily_return: float = -0.04
    cond2_min_vol_ratio: float = 1.8
    cond2_require_black_candle: bool = True
    cond3_min_peak_return: float = 0.18
    cond3_min_drawdown_from_peak: float = 0.10
    exempt_disposition_momentum_exit: bool = True

    # SQLite retention
    stock_daily_keep_trading_days: int = 400
    taiex_keep_all: bool = True

    @property
    def hard_stop_multiplier(self) -> float:
        """Price ratio triggering hard stop-loss (e.g., 0.85 for -15%)."""
        return 1.0 + self.hard_stop_loss_pct


@dataclass
class AppSettings:
    """Runtime paths, Google Drive IDs, and Shioaji mode configuration."""

    project_root: Path = field(default_factory=_default_project_root)
    drive_root_folder_id: str = "1UFCJP4eo92dEWxKnMQ6RKiOOrFPTxR3y"
    apikey_drive_file_id: str = "1tnStkgz3HWpLWyTtVA1iez9VcwF79QVp"
    sj_simulation: bool = True
    db_path: Optional[Path] = None
    output_dir: Optional[Path] = None
    local_state_path: Optional[Path] = None
    drive_folders_path: Optional[Path] = None
    strategy_config_path: Optional[Path] = None
    calendar_md_path: Optional[Path] = None
    secrets_dir: Optional[Path] = None
    timezone: str = "Asia/Taipei"

    def __post_init__(self) -> None:
        self.project_root = Path(self.project_root).resolve()
        if self.db_path is None:
            self.db_path = self.project_root / "data" / "market_cache.sqlite"
        else:
            self.db_path = Path(self.db_path)
        if self.output_dir is None:
            self.output_dir = self.project_root / "output"
        else:
            self.output_dir = Path(self.output_dir)
        if self.local_state_path is None:
            self.local_state_path = self.project_root / "config" / "local_state.json"
        else:
            self.local_state_path = Path(self.local_state_path)
        if self.drive_folders_path is None:
            self.drive_folders_path = self.project_root / "config" / "drive_folders.json"
        else:
            self.drive_folders_path = Path(self.drive_folders_path)
        if self.strategy_config_path is None:
            self.strategy_config_path = self.project_root / "config" / "strategy.yaml"
        else:
            self.strategy_config_path = Path(self.strategy_config_path)
        if self.calendar_md_path is None:
            self.calendar_md_path = self.project_root / "docs" / "twse_2027_trading_days.md"
        else:
            self.calendar_md_path = Path(self.calendar_md_path)
        if self.secrets_dir is None:
            self.secrets_dir = self.project_root / ".secrets"
        else:
            self.secrets_dir = Path(self.secrets_dir)


@dataclass
class Holding:
    """Single user holding from the Holdings sheet / CSV."""

    code: str
    entry_date: str
    entry_cost: float
    peak_close: Optional[float] = None
    lots: Optional[float] = None
    note: str = ""


@dataclass
class DispositionRecord:
    """Official TWSE / Shioaji disposition (處置股) interval."""

    code: str
    start_date: str
    end_date: str
    interval_desc: str = ""
    announced_date: str = ""
    source: str = ""


@dataclass
class Intraday1230Check:
    """Recorded 12:30 intraday check (or K-bar backfill) for a holding."""

    trade_date: str
    code: str
    check_time: str
    price_1230: Optional[float]
    intraday_low: Optional[float]
    ma10_live: Optional[float]
    ma10_prev: Optional[float]
    triggered_ma10_break: bool
    triggered_hard_stop: bool
    is_disposition: bool
    source: str


@dataclass
class MarketRegimeDay:
    """Daily TAIEX indicators and traffic-light state across Strategies 1, 2, 3."""

    trade_date: str
    open: float
    high: float
    low: float
    close: float
    daily_return: Optional[float]
    ma60: Optional[float]
    ma120: Optional[float]
    ma240: Optional[float]
    ma480: Optional[float]
    ma720: Optional[float]
    ma1200: Optional[float]
    s1_light: str
    s1_allow_entry: bool
    s2_light: str
    s2_allow_entry: bool
    s3_light: str
    s3_allow_entry: bool
    s3_state_code: str
    s3_unlock_ma: Optional[int]
    s3_next_unlock_min_ma: Optional[int]
    s3_overhead_ma: Optional[int]
    s3_overhead_fail_streak: int
    s3_event: str


@dataclass
class ScreenerCandidate:
    """Single stock/ETF qualifying for Entry A or Entry B on a trading day."""

    rank: int
    code: str
    name: str
    asset_type: str
    s1_allow: bool
    s2_allow: bool
    s3_allow: bool
    trigger_type: str
    trigger_detail: str
    rs_score: float
    rank_20d: float
    rank_60d: float
    ret_20d: float
    ret_60d: float
    close: float
    daily_return: float
    avg_amount_5d_wan: float
    volume_lots: float
    ma_vol20_lots: float
    vol_ratio: float
    ma20: float
    dist_ma20: float
    dist_low20: float
    ratio_high60: float
    ma60: Optional[float]
    ma240: Optional[float]
    limit_up_warning: str
    disposition_status: str


@dataclass
class HoldingExitResult:
    """Full exit evaluation result for a single holding."""

    code: str
    name: str
    entry_date: str
    holding_days: int
    entry_cost: float
    close_price: Optional[float]
    intraday_low: Optional[float]
    unrealized_return: Optional[float]
    hard_stop_price: float
    hard_stop_triggered: bool
    hard_stop_note: str
    disposition_status: str
    is_disposition: bool
    price_1230: Optional[float]
    ma10_1230: Optional[float]
    ma10_prev: Optional[float]
    cond1_1230_ma10_status: str
    cond1_triggered: bool
    prev_rsi6: Optional[float]
    daily_return: Optional[float]
    vol_ratio: Optional[float]
    cond2_long_black_status: str
    cond2_triggered: bool
    peak_close: Optional[float]
    peak_return: Optional[float]
    drawdown_from_peak: Optional[float]
    cond3_drawdown_status: str
    cond3_triggered: bool
    final_action: str


@dataclass
class RunReport:
    """Aggregated payload passed to Excel and Google Sheets reporters."""

    run_time_tst: str
    session: str
    trade_date: str
    stock_count: int
    etf_count: int
    regime_today: Optional[MarketRegimeDay]
    regime_history_20d: list[MarketRegimeDay]
    candidates: list[ScreenerCandidate]
    holdings_input: list[Holding]
    exit_results: list[HoldingExitResult]
    shioaji_used_mb: Optional[float]
    shioaji_remaining_mb: Optional[float]
    db_sync_status: str
