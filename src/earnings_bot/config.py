"""All risk limits, strategy parameters and environment settings in one place.

Risk limits are expressed as fractions of *current* account equity, so they scale
automatically with the ~$10k paper account (not Alpaca's default $100k).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# --------------------------------------------------------------------------- #
# Account
# --------------------------------------------------------------------------- #
# Approximate starting equity of the paper account. Used only for reporting
# (return since start, sanity check on connect). Sizing always uses live equity.
EXPECTED_STARTING_EQUITY = 10_000.0


# --------------------------------------------------------------------------- #
# Risk limits (checked before every order)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RiskLimits:
    risk_per_trade_pct: float = 0.0075  # 0.75% of equity; risk = (entry - stop) * shares
    max_position_pct: float = 0.15  # 15% of equity per position
    max_open_positions: int = 5
    max_positions_per_sector: int = 2
    daily_loss_limit_pct: float = 0.02  # equity down 2% on the day -> stop new entries
    kill_switch_file: Path = PROJECT_ROOT / "STOP"


RISK = RiskLimits()


# --------------------------------------------------------------------------- #
# Strategy parameters (hypotheses from the brief, not tuned)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class UniverseParams:
    min_price: float = 10.0
    min_avg_dollar_volume: float = 50_000_000.0
    avg_volume_window: int = 20


@dataclass(frozen=True)
class SetupAParams:  # post-earnings drift
    min_eps_surprise_pct: float = 5.0
    min_gap_pct: float = 3.0
    min_volume_multiple: float = 2.0
    min_close_in_range: float = 0.5  # day-1 close in the upper half of the day's range
    entry_limit_buffer_pct: float = 0.5  # day-2 limit = day-1 close * (1 + 0.5%)
    ema_trend_period: int = 50
    atr_period: int = 14
    atr_stop_multiple: float = 2.0
    take_profit_r: float = 3.0
    max_hold_days: int = 20
    trail_atr_multiple: float = 2.0
    trail_activate_r: float = 1.0


@dataclass(frozen=True)
class SetupBParams:  # pre-earnings run-up
    entry_days_before_report: int = 7
    ema_trend_period: int = 50
    ema_rising_lookback: int = 5  # "EMA rising" = EMA today > EMA 5 sessions ago
    atr_period: int = 14
    atr_stop_multiple: float = 1.5


@dataclass(frozen=True)
class SetupHParams:  # adjusted dip-buying (short-term residual reversal), docs/research/SETUP_H.md
    universe_size: int = 100
    dollar_volume_days: int = 60
    min_price: float = 10.0
    estimation_days: int = 252
    signal_days: int = 5
    candidate_fraction: float = 0.2  # the lowest fifth of scores, as in the study
    entry_limit_buffer_pct: float = 2.0
    atr_period: int = 14
    atr_stop_multiple: float = 2.0


UNIVERSE = UniverseParams()
SETUP_H = SetupHParams()
SETUP_A = SetupAParams()
SETUP_B = SetupBParams()

# Backtest
SLIPPAGE_BPS = 5.0  # each way, applied to every fill (including limit fills; conservative)
COMMISSION_PER_TRADE = 0.0
BACKTEST_START_EQUITY = EXPECTED_STARTING_EQUITY
BACKTEST_START = "2016-04-01"  # first ~3 months of 2016 bars are indicator warm-up
HOLDOUT_START = "2025-11-11"  # last 12 months: untouched until the final check
BACKTEST_END = "2026-11-10"


# --------------------------------------------------------------------------- #
# Environment / secrets
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Settings:
    """Values from .env. Secrets are excluded from repr so they can't leak into logs."""

    alpaca_key_id: str = field(repr=False)
    alpaca_secret_key: str = field(repr=False)
    alpaca_base_url: str
    allow_live: bool
    finnhub_api_key: str = field(default="", repr=False)
    alphavantage_api_key: str = field(default="", repr=False)
    # Separate paper account for Setup E (so A and E don't share cash or contaminate results)
    e_key_id: str = field(default="", repr=False)
    e_secret_key: str = field(default="", repr=False)
    e_base_url: str = "https://paper-api.alpaca.markets"
    # Separate paper account for Setup H
    h_key_id: str = field(default="", repr=False)
    h_secret_key: str = field(default="", repr=False)
    h_base_url: str = "https://paper-api.alpaca.markets"


def load_settings(env_file: Path | None = None) -> Settings:
    """Load settings from .env (project root by default) plus the process environment."""
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)
    return Settings(
        alpaca_key_id=os.getenv("ALPACA_KEY_ID", "").strip(),
        alpaca_secret_key=os.getenv("ALPACA_SECRET_KEY", "").strip(),
        alpaca_base_url=os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets").strip(),
        allow_live=os.getenv("ALLOW_LIVE", "").strip().lower() == "true",
        finnhub_api_key=os.getenv("FINNHUB_API_KEY", "").strip(),
        alphavantage_api_key=os.getenv("ALPHAVANTAGE_API_KEY", "").strip(),
        e_key_id=os.getenv("ALPACA_E_KEY_ID", "").strip(),
        e_secret_key=os.getenv("ALPACA_E_SECRET_KEY", "").strip(),
        e_base_url=os.getenv("ALPACA_E_BASE_URL", "https://paper-api.alpaca.markets").strip(),
        h_key_id=os.getenv("ALPACA_H_KEY_ID", "").strip(),
        h_secret_key=os.getenv("ALPACA_H_SECRET_KEY", "").strip(),
        h_base_url=os.getenv("ALPACA_H_BASE_URL", "").strip() or "https://paper-api.alpaca.markets",
    )


# Live paper loop: the pre-registered configuration (docs/backtest/PREREGISTRATION.md)
LIVE_SETUP = "A"
LIVE_VARIANT = "ema+fixed"
# Scheduled exits (time exit, flat before report) are market sells queued for the open on the day they
# fall due. In the backtest this costs ~0.01R/trade vs exiting at that day's close.
LIVE_FORWARD_CALENDAR_DAYS = 35  # how far ahead to look for the next report (flat-before-report)


# Setup E live (paper): SPY combined = trend + vol target + turn-of-month -2..+3.
# Exception to the 15% max-position rule, which doesn't fit an index-allocation strategy: E runs in
# its own paper account with exposure capped at 1.0x of that account (no leverage).
LIVE_E_SYMBOL = "SPY"
LIVE_E_MAX_EXPOSURE = 1.0  # exception to the 15% cap, approved by the project owner on 2026-11-16 (Setup E only)
LIVE_E_DRY_RUN_EQUITY = 10_000.0  # virtual book used until the E account's keys are set
