"""
Exit rules of an open trade: square-off, stop-loss, the three targets and
the moves of the stop: to breakeven after T1, to T1 after T2; and the one entry rule about
time: a candle that closed too late is not traded.

Pure functions, shared by the live engine (bot.py) and the backtester, so a
backtest manages trades exactly as the bot does.
"""
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple, Union

from config import settings
from models.candle import Candle
from models.enums import Direction, TradeStatus
from models.signal import Signal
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
    reason: str                    # EOD_SQUARE_OFF, STOP_LOSS, TARGET_1-3, STRUCTURE_BREAK, TIME_STOP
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


def trade_tick(trade: Trade) -> float:
    """The price step of ``trade``'s levels."""
    return trade.tick_size or 0.05


def breakeven_stop(trade: Trade) -> Optional[float]:
    """The entry level (on the price step) as the stop after T1, or None when
    the current stop already protects at least that much."""
    stop = round_to_tick(level_entry(trade), trade_tick(trade))
    if trade.direction == Direction.LONG:
        return stop if stop > trade.stop_loss else None
    return stop if stop < trade.stop_loss else None


def t1_lock_stop(trade: Trade) -> Optional[float]:
    """Target 1 (on the price step) as the stop after T2, or None when the
    current stop already protects at least that much. For an option trade
    both are index levels."""
    stop = round_to_tick(trade.target_1, trade_tick(trade))
    if trade.direction == Direction.LONG:
        return stop if stop > trade.stop_loss else None
    return stop if stop < trade.stop_loss else None


def _reached(trade: Trade, price: float, level: float) -> bool:
    if trade.direction == Direction.LONG:
        return price >= level
    return price <= level


def next_exit(trade: Trade, price: float, now_utc: datetime, lot: int = 1) -> Optional[ExitAction]:
    """What the trade must do at ``price`` (a tick at ``now_utc``), if anything.

    ``lot`` is the trade's quantity step. A target whose share of the
    position is under one lot (one option lot, a few shares) closes all
    that is left there instead: a position that cannot be split books its
    profit at T1 rather than riding on toward T3.
    """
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
        if partial_qty(trade, T1_FRACTION, lot) <= 0:
            return ExitAction("TARGET_1", trade.target_1, None)
        # The rest of the position can no longer turn into a loss.
        return ExitAction(
            "TARGET_1", trade.target_1, T1_FRACTION, TradeStatus.PARTIAL_1,
            move_stop_to=breakeven_stop(trade),
        )
    if trade.status == TradeStatus.PARTIAL_1 and _reached(trade, price, trade.target_2):
        if partial_qty(trade, T2_FRACTION, lot) <= 0:
            return ExitAction("TARGET_2", trade.target_2, None)
        # The last part keeps at least T1's profit.
        return ExitAction(
            "TARGET_2", trade.target_2, T2_FRACTION, TradeStatus.PARTIAL_2,
            move_stop_to=t1_lock_stop(trade),
        )
    if trade.status == TradeStatus.PARTIAL_2 and _reached(trade, price, trade.target_3):
        return ExitAction("TARGET_3", trade.target_3, None)
    return None


def rupee_stop_hit(trade: Trade, mark: float) -> bool:
    """The open position, valued at ``mark`` (the option's own price for an
    option trade), has lost RUPEE_STOP_MULTIPLE x the loss planned at entry
    or more (pro rata to what is still open)."""
    multiple = settings.RUPEE_STOP_MULTIPLE
    if not multiple or not trade.planned_risk or trade.initial_qty <= 0 or trade.remaining_qty <= 0:
        return False
    side = 1 if trade.direction == Direction.LONG else -1
    loss = side * (trade.entry_price - mark) * trade.remaining_qty
    return loss >= multiple * trade.planned_risk * trade.remaining_qty / trade.initial_qty


def candles_held(trade: Trade, candle: Candle) -> int:
    """How many candles of ``candle``'s timeframe have closed since the
    trade opened, ``candle`` included (the signal candle itself: 0)."""
    minutes = TIMEFRAME_MINUTES.get(candle.timeframe, 15)
    ended = candle.timestamp + timedelta(minutes=minutes)
    return max(0, math.ceil((ended - trade.entry_time) / timedelta(minutes=minutes)))


def candle_exit(
    trade: Trade, candle: Candle, structure: Optional[Dict[str, Any]], price: float
) -> Optional[ExitAction]:
    """What the trade must do when ``candle`` (of the trade's own symbol)
    closes, beside the tick rules of ``next_exit``; ``price`` is the price
    now, the exit is booked at.

    * STRUCTURE_BREAK (REVERSAL_EXIT): a LONG's candle closes below the
      latest swing low it was entered above, or structure breaks down (BOS
      or CHoCH) on a candle after the entry. A SHORT mirrors it.
    * TIME_STOP: T1 not reached after TIME_STOP_CANDLES candles.
    """
    if settings.REVERSAL_EXIT and structure:
        reason = _structure_break(trade, candle, structure)
        if reason:
            return ExitAction("STRUCTURE_BREAK", price, None)
    limit = settings.TIME_STOP_CANDLES
    if limit and trade.status == TradeStatus.OPEN and candles_held(trade, candle) >= limit:
        return ExitAction("TIME_STOP", price, None)
    return None


def _structure_break(trade: Trade, candle: Candle, structure: Dict[str, Any]) -> bool:
    long = trade.direction == Direction.LONG
    entered = level_entry(trade)
    swing = structure.get("last_low" if long else "last_high")
    if swing is not None:
        if long and entered > swing and candle.close < swing:
            return True
        if not long and entered < swing and candle.close > swing:
            return True
    last = structure.get("last_break")
    if last and last.get("direction") == ("down" if long else "up") and last.get("time"):
        when = datetime.fromisoformat(last["time"])
        if when.tzinfo is not None:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
        minutes = TIMEFRAME_MINUTES.get(candle.timeframe, 15)
        # A candle that opened after the signal candle (entries follow its close).
        return when > trade.entry_time - timedelta(minutes=minutes)
    return False


def tick_away(price: float, side: int, tick: float = 0.05) -> float:
    """``price`` on the price step, rounded up for ``side`` 1 (down for -1)."""
    stepped = round_to_tick(price, tick)
    if side * (stepped - price) < -1e-9:
        stepped = round(stepped + side * tick, 2)
    return stepped


def targets_from(
    direction: Direction, entry: float, stop: float, cap: Optional[float] = None,
    tick: float = 0.05,
) -> Tuple[float, float, float]:
    """T1-T3 of a trade entered at ``entry`` with ``stop``: TARGET_n_R x the
    risk (entry to stop) beyond the entry, on the price step.

    ``cap`` is the level just short of the nearest resistance (support for
    a short): T2 and T3 are held back to it, but never short of T1, which
    always keeps its full TARGET_1_R.
    """
    side = 1 if direction == Direction.LONG else -1
    risk = abs(entry - stop)
    # On the price step away from the entry: rounding toward it could put
    # T1 under TARGET_1_R x the risk (and fail MIN_RISK_REWARD).
    t1, t2, t3 = (
        tick_away(entry + side * r * risk, side, tick)
        for r in (settings.TARGET_1_R, settings.TARGET_2_R, settings.TARGET_3_R)
    )
    if cap is not None:
        def held(target: float) -> float:
            if direction == Direction.LONG:
                return round_to_tick(max(min(target, cap), t1), tick)
            return round_to_tick(min(max(target, cap), t1), tick)

        t2, t3 = held(t2), held(t3)
    return t1, t2, t3


def entry_levels(signal: Signal, price: float) -> Union[Tuple[float, float, float], str]:
    """The targets of ``signal`` entered at ``price`` (the price at the
    moment of entry, not the candle close it was evaluated at), or why it is
    no longer entered.

    The stop stays where the chart put it. When the price has moved since
    the close (``signal.price``), the targets are measured again from the
    entry, so T1 keeps its TARGET_1_R x the real risk. Not entered: the price
    is already at or through the stop (the setup failed), or already at or
    past the signal's T1 (the move is gone).
    """
    long = signal.direction == Direction.LONG
    stop = round_to_tick(signal.stop_loss, signal.tick_size)
    if (long and price <= stop) or (not long and price >= stop):
        return (
            f"the price {price:,.2f} is already at or through the stop {stop:,.2f}: "
            "the setup failed before entry"
        )
    if (long and price >= signal.target_1) or (not long and price <= signal.target_1):
        return (
            f"the price {price:,.2f} is already at or past T1 {signal.target_1:,.2f}: "
            "the move is gone"
        )
    if signal.price is None or price == signal.price:
        return signal.target_1, signal.target_2, signal.target_3
    return targets_from(signal.direction, price, stop, signal.target_cap, signal.tick_size)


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
