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
    # Size on the balance (CAPITAL plus the net P&L of every closed trade of
    # the same mode, paper or live, entered on/after BALANCE_START, an ISO
    # date; empty: all) instead of CAPITAL: risk shrinks after losses. The
    # loss limits stay fractions of CAPITAL.
    SIZE_ON_BALANCE: bool = True
    BALANCE_START: str = ""
    # A trade whose round-trip charges at T1 are over this share of its
    # gross T1 profit is skipped (it barely pays when it wins). 0: off.
    # Sizing counts the charges inside the allowed risk (with BOOK_CHARGES).
    MAX_CHARGES_SHARE: float = 0.25
    MAX_DAILY_LOSS: float = 0.025
    MAX_WEEKLY_LOSS: float = 0.05
    MAX_TRADES_PER_DAY: int = 5
    COOLDOWN_MINUTES: int = 30
    # This many losing trades end the trading day (0: off). The 30-minute
    # cooldown after 2 losses in a row only matters when this is above 2.
    MAX_LOSSES_PER_DAY: int = 2
    # Account stop: no new trades once the balance (CAPITAL plus all closed
    # net P&L of the mode, since BALANCE_START) is this share below where
    # it was last reset (CAPITAL until the first reset, POST
    # /api/risk/drawdown/reset). 0: off.
    MAX_DRAWDOWN: float = 0.15
    # An open trade whose loss (at the option's own price for an option
    # trade) reaches this multiple of the loss planned at entry is closed,
    # whatever the price stop says: premium collapse, gaps. 0: off.
    RUPEE_STOP_MULTIPLE: float = 1.25
    NEWS_BLACKOUT_MINUTES: int = 15
    
    # ── Signal Thresholds ───────────────────────────────────────
    MIN_SCORE_THRESHOLD: int = 55
    MIN_RISK_REWARD: float = 1.5

    # ── Stop and targets (decision_engine.trade_levels) ─────────
    # The stop goes just below the nearest swing low (support zone) under
    # the close, STOP_BUFFER_ATR x ATR beneath its low, and at least
    # STOP_MIN_ATR x ATR from the close so noise cannot reach it. A swing
    # low more than STOP_MAX_ATR x ATR away is too much risk: no trade.
    # Without a swing low below, the stop is STOP_ATR x ATR. Shorts mirror
    # it with swing highs. ATR is Wilder's ATR(14) of the decision candle.
    STOP_ATR: float = 1.0
    # ── No chasing ─────────────────────────────────────────────
    # A setup is not bought when its close is more than CHASE_MAX_EMA20_ATR
    # x ATR above EMA 20 (below, for a short), or the signal candle's own
    # range is over CHASE_MAX_CANDLE_ATR x ATR: that buys the top of a spike.
    CHASE_MAX_EMA20_ATR: float = 1.5
    CHASE_MAX_CANDLE_ATR: float = 2.0
    STOP_BUFFER_ATR: float = 0.1
    STOP_MIN_ATR: float = 0.5
    STOP_MAX_ATR: float = 2.0
    # Targets are multiples of the trade's own risk R (entry to stop), so
    # every trade aims for at least TARGET_1_R x what it risks. T2 and T3
    # are held TARGET_CAP_BUFFER_ATR x ATR short of the nearest resistance
    # (support for a short), never short of T1. After T1 the stop moves to
    # the entry, after T2 to T1; a position too small to split (one option
    # lot) is sold whole at T1 (trade_rules).
    TARGET_1_R: float = 1.5
    TARGET_2_R: float = 2.5
    TARGET_3_R: float = 3.5
    TARGET_CAP_BUFFER_ATR: float = 0.1
    # ── Exits at a candle close (trade_rules.candle_exit) ───────
    # The market turned: a candle closes below the latest swing low (above
    # the latest swing high, for a short), or structure breaks against the
    # trade after entry.
    REVERSAL_EXIT: bool = True
    # T1 not reached within this many candles: closed at the next close.
    # 0 switches it off.
    TIME_STOP_CANDLES: int = 6
    # Every fill pays estimated charges (brokerage, STT, exchange, SEBI,
    # stamp, GST; backtest/costs.py), so trade P&L, and the loss limits that
    # read it, are net. Live, the broker's contract note is the exact figure.
    BOOK_CHARGES: bool = True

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
    # The last candle close a new trade opens at: the 14:15 candle (closing
    # 14:30) is the last one traded, so every trade has at least 45 minutes
    # to reach T1 before the square-off.
    LAST_ENTRY_TIME: str = "14:30"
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
    # Watchlist universe (features/instruments.py): every NSE stock's name
    # and price step, and the Nifty 100 constituents.
    FYERS_CM_MASTER_URL: str = "https://public.fyers.in/sym_details/NSE_CM.csv"
    NIFTY100_LIST_URL: str = "https://www.niftyindices.com/IndexConstituent/ind_nifty100list.csv"
    # Most symbols the watchlist holds: the scanner makes two history
    # requests per symbol each 15m bar, on the quota orders share.
    MAX_WATCHLIST_SIZE: int = 30
    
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
        "size_on_balance": settings.SIZE_ON_BALANCE,
        "max_charges_share": settings.MAX_CHARGES_SHARE,
        "max_daily_loss": settings.MAX_DAILY_LOSS,
        "max_weekly_loss": settings.MAX_WEEKLY_LOSS,
        "max_trades_per_day": settings.MAX_TRADES_PER_DAY,
        "cooldown_minutes": settings.COOLDOWN_MINUTES,
        "max_losses_per_day": settings.MAX_LOSSES_PER_DAY,
        "max_drawdown": settings.MAX_DRAWDOWN,
        "rupee_stop_multiple": settings.RUPEE_STOP_MULTIPLE,
        "news_blackout_minutes": settings.NEWS_BLACKOUT_MINUTES,
        "min_score_threshold": settings.MIN_SCORE_THRESHOLD,
        "min_risk_reward": settings.MIN_RISK_REWARD,
        "stop_atr": settings.STOP_ATR,
        "stop_buffer_atr": settings.STOP_BUFFER_ATR,
        "stop_min_atr": settings.STOP_MIN_ATR,
        "stop_max_atr": settings.STOP_MAX_ATR,
        "target_r": [settings.TARGET_1_R, settings.TARGET_2_R, settings.TARGET_3_R],
        "target_cap_buffer_atr": settings.TARGET_CAP_BUFFER_ATR,
        "reversal_exit": settings.REVERSAL_EXIT,
        "time_stop_candles": settings.TIME_STOP_CANDLES,
        "book_charges": settings.BOOK_CHARGES,
        "sideways_filter": settings.SIDEWAYS_FILTER,
        "sideways_adx_min": settings.SIDEWAYS_ADX_MIN,
        "sr_filter": settings.SR_FILTER,
        "max_position_leverage": settings.MAX_POSITION_LEVERAGE,
        "primary_timeframe": settings.PRIMARY_TIMEFRAME,
        "higher_timeframe": settings.HIGHER_TIMEFRAME,
        "trading_start_time": settings.TRADING_START_TIME,
        "trading_end_time": settings.TRADING_END_TIME,
        "square_off_time": settings.SQUARE_OFF_TIME,
        "last_entry_time": settings.LAST_ENTRY_TIME,
        "chase_max_ema20_atr": settings.CHASE_MAX_EMA20_ATR,
        "chase_max_candle_atr": settings.CHASE_MAX_CANDLE_ATR,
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
