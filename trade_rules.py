"""
Exit rules of an open trade: square-off, stop-loss, the three targets and
the move of the stop to breakeven after T1; and the one entry rule about
time: a candle that closed too late is not traded.

Pure functions, shared by the live engine (bot.py) and the backtester, so a
backtest manages trades exactly as the bot does.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from config import settings
from models.candle import Candle
from models.enums import Direction, TradeStatus
from models.trade import Trade
from utils.helpers import TIMEFRAME_MINUTES, round_to_tick
from utils.market_time import parse_hhmm, to_ist

#: Share of the *initial* quantity taken off at T1 and T2. The rest rides to T3.
T1_FRACTION = 0.5
T2_FRACTION = 0.375

#: A candle is only traded if it closed (the first tick of the next bar
#: arrived) at most this long after its end. A bar is only seen to close
#: when a later tick arrives, so after a gap (overnight, a weekend, a dead
#: token, a feed outage) the last bar before it closes hours or days late,
#: and its close price, stop and targets are long out of date.
CANDLE_CLOSE_MAX_DELAY = timedelta(minutes=2)

#: Trades are only bought, never sold short: a SHORT signal is scored and
#: recorded, not traded (paper and live alike, and in the backtest). A short
#: opened before this rule (restored at start) is still managed to its exit.
LONG_ONLY = True


@dataclass(frozen=True)
class ExitAction:
    reason: str                    # EOD_SQUARE_OFF, STOP_LOSS, TARGET_1, TARGET_2, TARGET_3
    price: float                   # price a paper fill is booked at
    fraction: Optional[float]      # partial exit (share of initial qty); None = all
    new_status: Optional[TradeStatus] = None  # status after a partial exit
    move_stop_to: Optional[float] = None      # new stop once the partial is done


def square_off_due(trade: Trade, now_utc: datetime) -> bool:
    """At/after the square-off time, or the trade is from an earlier day."""
    now = to_ist(now_utc)
    return (
        now.time() >= parse_hhmm(settings.SQUARE_OFF_TIME)
        or to_ist(trade.entry_time).date() < now.date()
    )


def level_entry(trade: Trade) -> float:
    """The price the stop and targets are measured from: the index close for
    an index option trade (its entry_price is the option premium), else the
    entry price."""
    if trade.underlying_entry_price is not None:
        return trade.underlying_entry_price
    return trade.entry_price


def breakeven_stop(trade: Trade) -> Optional[float]:
    """The entry level (on the price step) as the stop after T1, or None when
    the current stop already protects at least that much."""
    stop = round_to_tick(level_entry(trade))
    if trade.direction == Direction.LONG:
        return stop if stop > trade.stop_loss else None
    return stop if stop < trade.stop_loss else None


def _reached(trade: Trade, price: float, level: float) -> bool:
    if trade.direction == Direction.LONG:
        return price >= level
    return price <= level


def next_exit(trade: Trade, price: float, now_utc: datetime) -> Optional[ExitAction]:
    """What the trade must do at ``price`` (a tick at ``now_utc``), if anything."""
    if square_off_due(trade, now_utc):
        return ExitAction("EOD_SQUARE_OFF", price, None)

    # Stop loss first (highest priority). Booked at the price that crossed
    # it: a stop is a market exit once triggered, and gaps fill beyond it.
    stop_hit = (
        (trade.direction == Direction.LONG and price <= trade.stop_loss)
        or (trade.direction == Direction.SHORT and price >= trade.stop_loss)
    )
    if stop_hit:
        return ExitAction("STOP_LOSS", price, None)

    if trade.status == TradeStatus.OPEN and _reached(trade, price, trade.target_1):
        # The rest of the position can no longer turn into a loss.
        return ExitAction(
            "TARGET_1", trade.target_1, T1_FRACTION, TradeStatus.PARTIAL_1,
            move_stop_to=breakeven_stop(trade),
        )
    if trade.status == TradeStatus.PARTIAL_1 and _reached(trade, price, trade.target_2):
        return ExitAction("TARGET_2", trade.target_2, T2_FRACTION, TradeStatus.PARTIAL_2)
    if trade.status == TradeStatus.PARTIAL_2 and _reached(trade, price, trade.target_3):
        return ExitAction("TARGET_3", trade.target_3, None)
    return None


def partial_qty(trade: Trade, fraction: float, lot: int) -> int:
    """Whole lots of ``fraction`` of the initial quantity (0 = too small to split)."""
    qty = int(trade.initial_qty * fraction) // lot * lot
    return min(qty, trade.remaining_qty)


def short_block_reason(direction: Direction, name: str) -> Optional[str]:
    """Why a ``direction`` trade in ``name`` is not opened (LONG_ONLY), or None."""
    if LONG_ONLY and direction == Direction.SHORT:
        return (
            f"{name} is traded long only: a SHORT signal would sell it short, "
            "so it is not traded"
        )
    return None


def stale_close_reason(candle: Candle, closed_at_utc: Optional[datetime]) -> Optional[str]:
    """Why ``candle`` is too old to trade, or None. ``closed_at_utc`` is
    when the tick that closed it arrived (naive UTC); None skips the check.

    E.g. Friday's 15:15 IST bar is closed by Monday's first tick: it is
    recorded, never traded.
    """
    if closed_at_utc is None:
        return None
    ended = candle.timestamp + timedelta(minutes=TIMEFRAME_MINUTES.get(candle.timeframe, 15))
    late = closed_at_utc - ended
    if late <= CANDLE_CLOSE_MAX_DELAY:
        return None
    bar = to_ist(candle.timestamp).strftime("%d %b %H:%M")
    total = int(late.total_seconds() // 60)
    days, rest = divmod(total, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if mins or not parts:
        parts.append(f"{mins}m")
    return (
        f"Stale candle: the {bar} IST bar closed {' '.join(parts)} after it ended "
        "(the first tick after a gap), so its price is out of date; not traded"
    )
