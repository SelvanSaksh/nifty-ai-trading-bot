"""
Centralized configuration for Nifty 50 AI Trading Bot.
Loads from environment variables with sensible defaults.
"""
from pydantic_settings import BaseSettings
from pathlib import Path


class Settings(BaseSettings):
    # ── Fyers API Credentials ───────────────────────────────────
    FYERS_APP_ID: str = ""
    FYERS_SECRET: str = ""
    FYERS_REDIRECT_URI: str = "https://api.trading.quantumvora.com/api/auth/callback"
    FYERS_ACCESS_TOKEN: str = ""
    FYERS_REFRESH_TOKEN: str = ""
    # Web terminal origin. Used as the post-login landing page when the OAuth
    # callback cannot recover where the browser came from.
    FRONTEND_URL: str = ""
    # FYERS API v3 production host (FYERS has no sandbox; this is the live
    # endpoint used by the official SDK for trading and market data).
    FYERS_API_URL: str = "https://api-t1.fyers.in/api/v3"
    # Market-data host. Candles live here, NOT on the trading host — the SDK
    # declares `DATA_API = "https://api-t1.fyers.in/data"` separately, and
    # `api/v3/history` answers a bare 404 "page not found".
    FYERS_DATA_URL: str = "https://api-t1.fyers.in/data"
    # Real market data is the production default. The mock broker is only for
    # local demos and tests; it generates random candles and must never power a
    # chart intended to match an exchange chart.
    BROKER_MODE: str = "fyers"
    
    # ── Trading Configuration ───────────────────────────────────
    TRADING_SYMBOL: str = "NSE:RELIANCE-EQ"
    # Market structure is computed from every candle since this date (IST),
    # never from a fixed number of recent candles: a fixed start keeps every
    # confirmed swing, BOS and CHoCH stable for good.
    STRUCTURE_START: str = "2026-01-01"
    TRADING_SYMBOL_NAME: str = "Reliance"
    PAPER_TRADING: bool = True
    CAPITAL: float = 18_000.0
    RISK_PER_TRADE: float = 0.01
    MAX_DAILY_LOSS: float = 0.025
    MAX_WEEKLY_LOSS: float = 0.05
    MAX_TRADES_PER_DAY: int = 5
    COOLDOWN_MINUTES: int = 30
    NEWS_BLACKOUT_MINUTES: int = 15
    
    # ── Signal Thresholds ───────────────────────────────────────
    MIN_SCORE_THRESHOLD: int = 55
    MIN_RISK_REWARD: float = 1.5

    # ── Stop and targets (multiples of the decision candle's ATR) ─
    # Both measured from the candle close the trade is sized at, so the
    # reward:risk of a signal is TARGET_1_ATR / STOP_ATR (1.5) whatever the
    # candle's shape. After T1 the stop moves to the entry price.
    STOP_ATR: float = 1.0
    TARGET_1_ATR: float = 1.5
    TARGET_2_ATR: float = 2.5
    TARGET_3_ATR: float = 3.5

    # ── Entry filters (decision_engine; switch off to trade as before) ─
    # Sideways: no trade while the 15m market structure has no confirmed
    # trend (ranging / mixed swings), or while ADX is below SIDEWAYS_ADX_MIN.
    SIDEWAYS_FILTER: bool = True
    SIDEWAYS_ADX_MIN: float = 20.0
    # Support / resistance: no trade when the nearest resistance zone (support
    # for a short) begins before target 1, or the close is inside it. The
    # zones are the chart's.
    SR_FILTER: bool = True

    # Largest equity (-EQ) position, as a multiple of CAPITAL: 1.0 buys no
    # more shares than the capital pays for. Index paper trades simulate
    # futures (margin) and are not capped.
    MAX_POSITION_LEVERAGE: float = 1.0
    
    # ── Timeframes ──────────────────────────────────────────────
    PRIMARY_TIMEFRAME: str = "15"
    HIGHER_TIMEFRAME: str = "60"
    
    # ── Telegram Notifications ──────────────────────────────────
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    
    # ── Database ────────────────────────────────────────────────
    DB_PATH: str = "data/trades.db"
    
    # ── Trading Session (IST) ───────────────────────────────────
    TRADING_START_TIME: str = "09:15"
    TRADING_END_TIME: str = "15:30"
    # An open intraday trade is closed at this time, and no new trade opens
    # from then on. Fyers squares INTRADAY positions off itself around 15:20
    # and charges for it.
    SQUARE_OFF_TIME: str = "15:15"
    # Quantity step for instruments without their own lot: index paper
    # trades simulate futures in lots of this size. Set it to the current
    # exchange lot. Equities (-EQ) always trade in single shares.
    LOT_SIZE: int = 50

    # ── Index options (Nifty 50 and Bank Nifty are traded by buying calls) ─
    # The signal, stop and targets are index levels; the trade is the
    # at-the-money call of the nearest expiry (Nifty: weekly, Bank Nifty:
    # monthly) at least this many IST calendar days away (2: never the
    # contract's last trading day or the day before). Lot and strikes come
    # from the Fyers symbol master (Nifty 65, Bank Nifty 30 in Dec 2026).
    OPTION_MIN_DAYS_TO_EXPIRY: int = 2
    # Paper option trades buy exactly 1 lot, ignoring RISK_PER_TRADE (one
    # lot can lose far more than it allows). Refused when one lot's premium
    # is over CAPITAL x MAX_POSITION_LEVERAGE (you cannot pay for it), or
    # when the lot's expected loss at the index stop would take the day or
    # the week past its option loss limit. False: lots sized on that loss
    # (size_option_position).
    OPTION_PAPER_ONE_LOT: bool = True
    # An ATM option moves about half as much as the index (delta ~0.5), so
    # its loss at the index stop is estimated as OPTION_DELTA x the stop
    # distance per unit, never more than the premium paid. It is only an
    # estimate: delta grows as the option goes in the money, and time decay
    # is not in it.
    OPTION_DELTA: float = 0.5
    # Loss limits (₹) while an option-traded index is the trading symbol,
    # instead of MAX_DAILY_LOSS / MAX_WEEKLY_LOSS of CAPITAL: with ₹18,000
    # one lot can lose ₹1,000-2,000 at the stop, which 2.5% (₹450) never
    # allows. 2,000 is about one losing lot a day.
    OPTION_DAILY_LOSS_LIMIT: float = 2_000.0
    OPTION_WEEKLY_LOSS_LIMIT: float = 5_000.0
    FYERS_SYMBOL_MASTER_URL: str = "https://public.fyers.in/sym_details/NSE_FO.csv"
    
    # ── Server ──────────────────────────────────────────────────
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    DEBUG: bool = False
    
    # ── Admin ───────────────────────────────────────────────────
    # Shared key for scripts and the MCP client (X-Admin-Key). The default
    # value is never accepted.
    ADMIN_SECRET_KEY: str = "change-me-in-production"
    # Dashboard sign-in with a 6-digit PIN, stored only as a salted hash
    # from `python -m utils.auth set-pin`; unset, sign-in is off.
    ADMIN_PIN_HASH: str = ""
    SESSION_HOURS: int = 168

    # ── Logging ─────────────────────────────────────────────────
    LOG_LEVEL: str = "INFO"

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


# Singleton instance
settings = Settings()


def public_config() -> dict:
    """The rules the engine trades by, safe to show anyone: no credentials,
    tokens or keys. Served by GET /api/config and the MCP config tool."""
    return {
        "paper_trading": settings.PAPER_TRADING,
        "broker_mode": settings.BROKER_MODE,
        "trading_symbol": settings.TRADING_SYMBOL,
        "capital": settings.CAPITAL,
        "risk_per_trade": settings.RISK_PER_TRADE,
        "max_daily_loss": settings.MAX_DAILY_LOSS,
        "max_weekly_loss": settings.MAX_WEEKLY_LOSS,
        "max_trades_per_day": settings.MAX_TRADES_PER_DAY,
        "cooldown_minutes": settings.COOLDOWN_MINUTES,
        "news_blackout_minutes": settings.NEWS_BLACKOUT_MINUTES,
        "min_score_threshold": settings.MIN_SCORE_THRESHOLD,
        "min_risk_reward": settings.MIN_RISK_REWARD,
        "stop_atr": settings.STOP_ATR,
        "target_atr": [settings.TARGET_1_ATR, settings.TARGET_2_ATR, settings.TARGET_3_ATR],
        "sideways_filter": settings.SIDEWAYS_FILTER,
        "sideways_adx_min": settings.SIDEWAYS_ADX_MIN,
        "sr_filter": settings.SR_FILTER,
        "max_position_leverage": settings.MAX_POSITION_LEVERAGE,
        "primary_timeframe": settings.PRIMARY_TIMEFRAME,
        "higher_timeframe": settings.HIGHER_TIMEFRAME,
        "trading_start_time": settings.TRADING_START_TIME,
        "trading_end_time": settings.TRADING_END_TIME,
        "square_off_time": settings.SQUARE_OFF_TIME,
        "lot_size": settings.LOT_SIZE,
        # Index -> what is bought for it (its ATM call).
        "option_underlyings": _option_underlyings(),
        "option_min_days_to_expiry": settings.OPTION_MIN_DAYS_TO_EXPIRY,
        "option_paper_one_lot": settings.OPTION_PAPER_ONE_LOT,
        "option_delta": settings.OPTION_DELTA,
        "option_daily_loss_limit": settings.OPTION_DAILY_LOSS_LIMIT,
        "option_weekly_loss_limit": settings.OPTION_WEEKLY_LOSS_LIMIT,
    }


def _option_underlyings() -> dict:
    from features.option_contracts import OPTION_UNDERLYINGS

    return dict(OPTION_UNDERLYINGS)


def ensure_data_dir():
    """Ensure data directory exists."""
    Path("data").mkdir(exist_ok=True)
