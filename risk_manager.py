from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Dict, Optional, Tuple
from models.signal import Signal
from models.trade import Trade
from models.enums import Direction, TradeStatus
from config import settings
from backtest.costs import OPTIONS, CostModel, round_trip_cost
from features.news import news_monitor
from database import get_app_state, set_app_state
from features.option_contracts import trades_options
from utils.market_time import ist_now, parse_hhmm

#: How long after LAST_ENTRY_TIME the candle closing then may still be
#: entered (the stale-candle limit, trade_rules.CANDLE_CLOSE_MAX_DELAY).
LAST_ENTRY_GRACE = timedelta(minutes=2)

#: app_state key the counters are saved under, so a restart cannot reset them.
RISK_STATE_KEY = "risk_state"


@dataclass(frozen=True)
class PositionSize:
    """A sizing result, with the numbers behind it."""
    qty: int
    lot: int
    price: float
    allowed_risk: float            # ₹ the trade may lose at its stop
    risk_per_unit: float           # ₹ per unit between entry and stop
    max_value: Optional[float]     # ₹ position-value cap (equities), else None
    # What ``allowed_risk`` is, as the refusal names it.
    risk_label: str = "allowed"
    # Estimated round-trip charges of ``qty`` if the stop is hit.
    charges: float = 0.0
    # Why the size is 0 when no number above says it (charges).
    refusal: Optional[str] = None

    def over_value_cap(self) -> bool:
        """One lot costs more than ``max_value``."""
        return self.max_value is not None and self.lot * self.price > self.max_value

    def why_zero(self) -> str:
        """Why ``qty`` is 0, in numbers (call only when it is)."""
        if self.refusal:
            return self.refusal
        if self.risk_per_unit <= 0:
            return "Position size 0: the stop is at the entry price"
        unit = "share" if self.lot == 1 else f"lot of {self.lot}"
        if self.over_value_cap():
            return (
                f"Position size 0: one {unit} costs ₹{self.lot * self.price:,.0f}, "
                f"more than the ₹{self.max_value:,.0f} position limit"
            )
        return (
            f"Position size 0: one {unit} risks ₹{self.lot * self.risk_per_unit:,.0f} "
            f"to the stop, more than the ₹{self.allowed_risk:,.0f} {self.risk_label}"
        )


def _unit(lot: int) -> str:
    return "share" if lot == 1 else f"lot of {lot}"


def _too_costly(costs: CostModel, long: bool, entry: float, exit_at_t1: float, qty: int) -> Optional[str]:
    """Why a trade of ``qty`` costs too much for its T1 profit
    (MAX_CHARGES_SHARE), or None."""
    share = settings.MAX_CHARGES_SHARE
    if not share or qty <= 0:
        return None
    profit = abs(exit_at_t1 - entry) * qty
    charges = round_trip_cost(costs, long, entry, exit_at_t1, qty)
    if profit > 0 and charges <= share * profit:
        return None
    pct = f"{charges / profit:.0%} of" if profit > 0 else "more than"
    return (
        f"Charges too high: ₹{charges:,.0f} round trip is {pct} the ₹{profit:,.0f} "
        f"profit at T1 (limit {share:.0%})"
    )


def option_unit_risk(premium: float, stop_distance: float) -> float:
    """Expected loss of one bought ATM option unit if the index moves
    ``stop_distance`` against it: OPTION_DELTA (about 0.5) of the move,
    never more than the premium paid; 0 without a premium."""
    if premium <= 0:
        return 0.0
    return min(premium, settings.OPTION_DELTA * abs(stop_distance))


class RiskManager:
    """Enforces pre-trade gates, validates signals, sizes positions.

    Every time here is IST wall-clock time (naive), whatever the server's
    own zone is.
    """

    def __init__(self):
        # The engine's trading symbol (set by the bot): an option-traded
        # index uses the option loss limits.
        self.symbol: Optional[str] = None
        self.daily_pnl = 0.0
        self.weekly_pnl = 0.0
        self.trades_today = 0
        self.losses_today = 0
        self.consecutive_losses = 0
        self.last_loss_time: Optional[datetime] = None
        self.cooldown_until: Optional[datetime] = None
        # The account balance (set by the bot from the trade history) and
        # the balance the drawdown is measured from (CAPITAL until reset).
        self.balance: Optional[float] = None
        self.drawdown_base: Optional[float] = None
        # IST trading day ("2026-10-26") and ISO week ("2026-W44") the
        # counters belong to; None until the first roll-over.
        self.day: Optional[str] = None
        self.week: Optional[str] = None

        # News cache to avoid hitting RSS feeds every candle
        self._news_cache: Optional[Tuple[bool, list]] = None
        self._news_cache_time: Optional[datetime] = None
        self._news_cache_ttl = timedelta(seconds=60)

    # ── Persistence ───────────────────────────────────────────────

    def to_state(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "week": self.week,
            "daily_pnl": self.daily_pnl,
            "weekly_pnl": self.weekly_pnl,
            "trades_today": self.trades_today,
            "losses_today": self.losses_today,
            "consecutive_losses": self.consecutive_losses,
            "drawdown_base": self.drawdown_base,
            "last_loss_time": self.last_loss_time.isoformat() if self.last_loss_time else None,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
        }

    def _apply_state(self, state: Dict[str, Any]):
        def _time(value):
            return datetime.fromisoformat(value) if value else None

        self.day = state.get("day")
        self.week = state.get("week")
        self.daily_pnl = float(state.get("daily_pnl") or 0.0)
        self.weekly_pnl = float(state.get("weekly_pnl") or 0.0)
        self.trades_today = int(state.get("trades_today") or 0)
        self.losses_today = int(state.get("losses_today") or 0)
        base = state.get("drawdown_base")
        self.drawdown_base = float(base) if base is not None else None
        self.consecutive_losses = int(state.get("consecutive_losses") or 0)
        self.last_loss_time = _time(state.get("last_loss_time"))
        self.cooldown_until = _time(state.get("cooldown_until"))

    async def load(self, now: datetime = None):
        """Restore the saved counters, then start a new day/week if one began."""
        saved = await get_app_state(RISK_STATE_KEY)
        if saved is not None:
            self._apply_state(saved["value"])
        if self.roll_over(now or ist_now()):
            await self.save()

    async def save(self):
        await set_app_state(RISK_STATE_KEY, self.to_state(), updated_by="risk_manager")

    def roll_over(self, now: datetime) -> bool:
        """Reset the daily counters on a new IST day and the weekly P&L on a
        new ISO week. True if anything changed (the caller saves)."""
        day = now.date().isoformat()
        year, week, _ = now.isocalendar()
        week_key = f"{year}-W{week:02d}"
        changed = False
        if self.week != week_key:
            if self.week is not None:
                self.weekly_pnl = 0.0
            self.week = week_key
            changed = True
        if self.day != day:
            if self.day is not None:
                self.reset_daily()
            self.day = day
            changed = True
        return changed

    def daily_pnl_on(self, now: datetime) -> float:
        """Closed-trade P&L of the IST day of ``now`` (IST wall-clock).

        The counters roll over only when the gate runs (at a candle close or
        a /api/risk/status read), so until then they may still hold an
        earlier day's figure: that is not today's P&L, which is then 0.
        """
        return self.daily_pnl if self.day == now.date().isoformat() else 0.0

    # ── Limits ────────────────────────────────────────────────────

    @property
    def trades_options(self) -> bool:
        """The trading symbol is an index traded by buying its options."""
        return self.symbol is not None and trades_options(self.symbol)

    @property
    def daily_loss_limit(self) -> float:
        """Daily P&L (₹, negative) at or below which no new trade opens:
        OPTION_DAILY_LOSS_LIMIT for an option-traded index, else
        MAX_DAILY_LOSS of CAPITAL."""
        if self.trades_options:
            return -settings.OPTION_DAILY_LOSS_LIMIT
        return -settings.CAPITAL * settings.MAX_DAILY_LOSS

    @property
    def weekly_loss_limit(self) -> float:
        """Weekly P&L (₹, negative) at or below which no new trade opens
        (OPTION_WEEKLY_LOSS_LIMIT for an option-traded index)."""
        if self.trades_options:
            return -settings.OPTION_WEEKLY_LOSS_LIMIT
        return -settings.CAPITAL * settings.MAX_WEEKLY_LOSS

    def drawdown_reason(self) -> Optional[str]:
        """Why the account stop holds new trades (MAX_DRAWDOWN), or None."""
        share = settings.MAX_DRAWDOWN
        if not share or self.balance is None:
            return None
        base = self.drawdown_base if self.drawdown_base is not None else settings.CAPITAL
        if base <= 0 or self.balance > base * (1 - share):
            return None
        return (
            f"Account stop: balance ₹{self.balance:,.0f} is {(base - self.balance) / base:.0%} "
            f"below ₹{base:,.0f} (limit {share:.0%}); no new trades until it is reset "
            "(POST /api/risk/drawdown/reset)"
        )

    def reset_drawdown(self) -> float:
        """Measure the drawdown from the current balance from now on (the
        caller saves). Returns the new base."""
        self.drawdown_base = self.balance if self.balance is not None else settings.CAPITAL
        return self.drawdown_base

    @property
    def max_trades_per_day(self) -> int:
        """Closed trades per day after which no new trade opens."""
        return settings.MAX_TRADES_PER_DAY

    # ── Gates ─────────────────────────────────────────────────────

    async def can_trade(self, now: datetime = None) -> Tuple[bool, str]:
        """Pre-trade gate checks. Returns (can_trade, reason).

        ``now`` is IST wall-clock time (default: the current IST time).
        """
        if now is None:
            now = ist_now()
        if self.roll_over(now):
            await self.save()

        # ── 1. Session window ─────────────────────────────────────
        # New trades stop at the square-off time: one opened later would be
        # closed again straight away.
        current_time = now.time()
        start = parse_hhmm(settings.TRADING_START_TIME)
        end = min(parse_hhmm(settings.TRADING_END_TIME), parse_hhmm(settings.SQUARE_OFF_TIME))

        if now.weekday() >= 5:  # Saturday=5, Sunday=6
            return False, "Markets closed (weekend)"

        if not (start <= current_time < end):
            return False, f"Outside trading hours ({settings.TRADING_START_TIME}-{end.strftime('%H:%M')} IST)"

        # The candle closing at LAST_ENTRY_TIME is still traded: its close is
        # seen with the next candle's first tick, up to the stale-candle
        # limit later (trade_rules.CANDLE_CLOSE_MAX_DELAY).
        last_entry = datetime.combine(now.date(), parse_hhmm(settings.LAST_ENTRY_TIME))
        if now > last_entry + LAST_ENTRY_GRACE:
            return False, (
                f"No new trades after {settings.LAST_ENTRY_TIME} IST: too little time "
                f"to reach a target before the {settings.SQUARE_OFF_TIME} square-off"
            )

        # ── 2. Daily loss limit ───────────────────────────────────
        daily_loss_limit = self.daily_loss_limit
        if self.daily_pnl <= daily_loss_limit:
            return False, f"Daily loss limit hit: ₹{self.daily_pnl:,.2f} (limit: ₹{daily_loss_limit:,.2f})"

        # ── 3. Weekly loss limit ──────────────────────────────────
        weekly_loss_limit = self.weekly_loss_limit
        if self.weekly_pnl <= weekly_loss_limit:
            return False, f"Weekly loss limit hit: ₹{self.weekly_pnl:,.2f} (limit: ₹{weekly_loss_limit:,.2f})"

        # ── 3b. Account stop (drawdown) ───────────────────────────
        drawdown = self.drawdown_reason()
        if drawdown is not None:
            return False, drawdown

        # ── 4. Max trades per day ─────────────────────────────────
        if self.trades_today >= self.max_trades_per_day:
            return False, f"Max trades per day reached: {self.trades_today}/{self.max_trades_per_day}"

        # ── 4b. Losing trades per day ─────────────────────────────
        max_losses = settings.MAX_LOSSES_PER_DAY
        if max_losses and self.losses_today >= max_losses:
            return False, (
                f"{self.losses_today} losing trades today (limit {max_losses}): "
                "no more trades until tomorrow"
            )

        # ── 5. Loss cooldown ──────────────────────────────────────
        if self.cooldown_until and now < self.cooldown_until:
            mins_left = int((self.cooldown_until - now).total_seconds() / 60)
            return False, f"Cooldown active: {mins_left} min remaining"

        # ── 6. News blackout (cached) ─────────────────────────────
        is_blackout, blackouts = await self._get_news_status()
        if is_blackout:
            titles = [b["title"][:50] + "..." for b in blackouts[:2]]
            return False, f"News blackout: {' | '.join(titles)}"

        return True, "OK"

    async def _get_news_status(self) -> Tuple[bool, list]:
        """Get news blackout status with caching."""
        if (self._news_cache_time is not None and
            self._news_cache is not None and
            (datetime.now() - self._news_cache_time) < self._news_cache_ttl):
            return self._news_cache

        is_blackout = await news_monitor.is_blackout_active()
        blackouts = await news_monitor.get_active_blackouts() if is_blackout else []

        self._news_cache = (is_blackout, blackouts)
        self._news_cache_time = datetime.now()
        return self._news_cache

    def validate_signal(self, signal: Signal) -> Tuple[bool, str]:
        """Signal validation and risk-reward check."""
        if signal.direction == Direction.WAIT:
            return False, "WAIT signal"

        if signal.score < settings.MIN_SCORE_THRESHOLD:
            return False, f"Score {signal.score} below threshold {settings.MIN_SCORE_THRESHOLD}"

        if signal.risk_reward < settings.MIN_RISK_REWARD:
            reason = f"R:R {signal.risk_reward:.2f} below minimum {settings.MIN_RISK_REWARD}"
            if signal.price is not None:
                reason += (
                    f": stop {abs(signal.price - signal.stop_loss):,.2f} away, "
                    f"target 1 {abs(signal.target_1 - signal.price):,.2f} away"
                )
            return False, reason

        return True, "Signal valid"

    @staticmethod
    def lot_size_for(symbol: str) -> int:
        """Smallest tradable quantity step of ``symbol``."""
        if symbol.endswith("-EQ"):
            return 1
        return max(1, int(settings.LOT_SIZE))

    @staticmethod
    def max_position_value(symbol: str, capital: Optional[float] = None) -> Optional[float]:
        """₹ cap on a position's value (of ``capital``, default CAPITAL):
        equities only (index paper trades simulate futures, which trade on
        margin)."""
        if symbol.endswith("-EQ"):
            return (settings.CAPITAL if capital is None else capital) * settings.MAX_POSITION_LEVERAGE
        return None

    def loss_room(self, now: datetime = None) -> Tuple[float, str]:
        """₹ that may still be lost before the nearer of the daily and weekly
        loss limits (this instrument's), and how a refusal names it."""
        if now is None:
            now = ist_now()
        daily_room = self.daily_pnl_on(now) - self.daily_loss_limit
        weekly_room = self.weekly_pnl_on(now) - self.weekly_loss_limit
        if weekly_room < daily_room:
            room, label = weekly_room, f"left before the weekly loss limit (₹{self.weekly_loss_limit:,.0f})"
        else:
            room, label = daily_room, f"left before the daily loss limit (₹{self.daily_loss_limit:,.0f})"
        return max(0.0, room), label

    @staticmethod
    def _allowed_risk(signal: Signal, capital: Optional[float]) -> float:
        """RISK_PER_TRADE of ``capital`` (default CAPITAL), scaled 50-100%
        by the signal's confidence."""
        capital = settings.CAPITAL if capital is None else capital
        confidence = min(1.0, max(0.0, signal.confidence))
        return max(0.0, capital) * settings.RISK_PER_TRADE * (0.5 + 0.5 * confidence)

    def calculate_position_size(self, signal: Signal, current_price: float, lot_size: int = 1) -> int:
        """Risk-based position sizing, in whole lots of ``lot_size`` (no
        position-value cap; see ``size_position``)."""
        return self.size_position(signal, current_price, lot_size).qty

    def size_position(
        self,
        signal: Signal,
        current_price: float,
        lot_size: int = 1,
        max_value: Optional[float] = None,
        *,
        capital: Optional[float] = None,
        costs: Optional[CostModel] = None,
        target_1: Optional[float] = None,
        now: datetime = None,
    ) -> PositionSize:
        """Risk-based position sizing, in whole lots of ``lot_size``.

        The allowed risk is RISK_PER_TRADE of ``capital`` (the balance;
        default CAPITAL), scaled 50-100% by confidence, and never more than
        what is left before the daily or weekly loss limit. With ``costs``
        the loss at the stop includes the round-trip charges, and a trade
        whose charges are over MAX_CHARGES_SHARE of its profit at
        ``target_1`` (default the signal's) is refused. ``max_value`` caps
        the position's value (₹). The size is 0 when even one lot is over a
        limit: the trade is skipped rather than taken over-sized.
        """
        risk, label = self._allowed_risk(signal, capital), "allowed"
        room, room_label = self.loss_room(now)
        if room < risk:
            risk, label = room, room_label

        lot_size = max(1, int(lot_size))
        long = signal.direction != Direction.SHORT
        stop = signal.stop_loss
        risk_per_unit = abs(current_price - stop)

        def size(qty: int, refusal: Optional[str] = None) -> PositionSize:
            charges = round_trip_cost(costs, long, current_price, stop, qty) if costs and qty else 0.0
            return PositionSize(qty, lot_size, current_price, risk, risk_per_unit, max_value,
                                label, round(charges, 2), refusal)

        if risk_per_unit <= 0:
            return size(0)

        raw_qty = int(risk / risk_per_unit)
        if max_value is not None and current_price > 0:
            raw_qty = min(raw_qty, int(max_value / current_price))
        lots = raw_qty // lot_size
        if costs is not None:
            while lots > 0 and (
                lots * lot_size * risk_per_unit
                + round_trip_cost(costs, long, current_price, stop, lots * lot_size) > risk
            ):
                lots -= 1
            if lots == 0 and raw_qty >= lot_size:
                one = round_trip_cost(costs, long, current_price, stop, lot_size)
                return size(0, (
                    f"Position size 0: one {_unit(lot_size)} risks ₹{lot_size * risk_per_unit:,.0f} "
                    f"to the stop plus ₹{one:,.0f} charges, more than the ₹{risk:,.0f} {label}"
                ))
            t1 = signal.target_1 if target_1 is None else target_1
            costly = _too_costly(costs, long, current_price, t1, lots * lot_size)
            if costly:
                return size(0, costly)
        return size(lots * lot_size)

    def size_option_position(
        self,
        signal: Signal,
        premium: float,
        index_price: float,
        lot_size: int,
        max_value: Optional[float] = None,
        *,
        capital: Optional[float] = None,
        costs: Optional[CostModel] = None,
        target_1: Optional[float] = None,
        now: datetime = None,
    ) -> PositionSize:
        """Lots of a bought index option, sized on the worst case at the
        index stop.

        One unit's loss if the index reaches the stop is estimated by
        ``option_unit_risk``: OPTION_DELTA x the index stop distance, never
        more than the premium paid. The allowed risk, the loss-limit room
        and the charges are as ``size_position``'s; ``max_value`` caps
        premium x quantity (the premium is paid in full). Whole lots only: 0
        when one lot is over a limit.
        """
        risk, label = self._allowed_risk(signal, capital), "allowed"
        room, room_label = self.loss_room(now)
        if room < risk:
            risk, label = room, room_label
        lot_size = max(1, int(lot_size))
        risk_per_unit = option_unit_risk(premium, abs(index_price - signal.stop_loss))
        if risk_per_unit <= 0:
            return PositionSize(0, lot_size, premium, risk, risk_per_unit, max_value, label)
        raw_qty = int(risk / risk_per_unit)
        if max_value is not None:
            raw_qty = min(raw_qty, int(max_value / premium))
        lots = raw_qty // lot_size
        t1 = signal.target_1 if target_1 is None else target_1
        return self._option_lots(
            lots, lot_size, premium, risk, risk_per_unit, max_value, label, costs,
            settings.OPTION_DELTA * abs(t1 - index_price), raw_qty >= lot_size,
        )

    @staticmethod
    def _option_lots(
        lots: int, lot_size: int, premium: float, risk: float, risk_per_unit: float,
        max_value: Optional[float], label: str, costs: Optional[CostModel],
        gain_at_t1: float, fits_without_charges: bool,
    ) -> PositionSize:
        """``lots`` of an option, fewer while loss + charges is over
        ``risk``; 0 when the charges are too high for the T1 profit
        (``gain_at_t1`` per unit)."""
        def at_stop(qty: int) -> float:
            if costs is None or qty <= 0:
                return 0.0
            return round_trip_cost(costs, True, premium, max(0.0, premium - risk_per_unit), qty)

        def size(qty: int, refusal: Optional[str] = None) -> PositionSize:
            return PositionSize(qty, lot_size, premium, risk, risk_per_unit, max_value, label,
                                round(at_stop(qty), 2), refusal)

        if costs is None:
            return size(lots * lot_size)
        while lots > 0 and lots * lot_size * risk_per_unit + at_stop(lots * lot_size) > risk:
            lots -= 1
        if lots == 0:
            if fits_without_charges:
                return size(0, (
                    f"Position size 0: one {_unit(lot_size)} risks ₹{lot_size * risk_per_unit:,.0f} "
                    f"to the stop plus ₹{at_stop(lot_size):,.0f} charges, more than the "
                    f"₹{risk:,.0f} {label}"
                ))
            return size(0)
        costly = _too_costly(costs, True, premium, premium + gain_at_t1, lots * lot_size)
        if costly:
            return size(0, costly)
        return size(lots * lot_size)

    def weekly_pnl_on(self, now: datetime) -> float:
        """Closed-trade P&L of the ISO week of ``now`` (IST wall-clock); 0
        while the counters still hold an earlier week (see daily_pnl_on)."""
        year, week, _ = now.isocalendar()
        return self.weekly_pnl if self.week == f"{year}-W{week:02d}" else 0.0

    def one_option_lot(
        self,
        premium: float,
        lot_size: int,
        max_value: Optional[float],
        stop_distance: float,
        now: datetime = None,
        *,
        costs: Optional[CostModel] = None,
        t1_distance: Optional[float] = None,
    ) -> PositionSize:
        """Exactly one lot of a bought option (paper mode,
        OPTION_PAPER_ONE_LOT), whatever RISK_PER_TRADE allows.

        0 when that lot's premium is over ``max_value`` (it cannot be paid
        for), or when the lot's expected loss at the index stop (with
        ``costs``: plus its round-trip charges) would take the day or the
        week past its loss limit, or (with ``costs`` and ``t1_distance``,
        the index points to T1) when its charges are too high for its T1
        profit. The loss per unit is ``option_unit_risk`` (OPTION_DELTA x
        stop distance, at most the premium). ``allowed_risk`` is the loss
        still allowed before the nearer of the two limits; ``now`` is IST
        wall-clock time.
        """
        lot_size = max(1, int(lot_size))
        risk_per_unit = option_unit_risk(premium, stop_distance)
        room, label = self.loss_room(now)
        zero = PositionSize(0, lot_size, premium, room, risk_per_unit, max_value, label)
        if risk_per_unit <= 0 or zero.over_value_cap():
            return zero
        gain = settings.OPTION_DELTA * abs(t1_distance) if t1_distance is not None else None
        if costs is None or gain is None:
            if lot_size * risk_per_unit > room:
                return zero
            return PositionSize(lot_size, lot_size, premium, room, risk_per_unit, max_value, label)
        return self._option_lots(
            1, lot_size, premium, room, risk_per_unit, max_value, label, costs, gain,
            lot_size * risk_per_unit <= room,
        )
    def update_after_trade(self, trade: Trade, now: datetime = None):
        """Update risk counters after trade close (the caller saves).

        ``now`` is IST wall-clock time (default: the current IST time).
        """
        if now is None:
            now = ist_now()
        self.roll_over(now)
        self.trades_today += 1
        if self.balance is not None:
            self.balance += trade.realized_pnl
        self.daily_pnl += trade.realized_pnl
        self.weekly_pnl += trade.realized_pnl

        if trade.result and trade.result.value == "LOSS":
            self.losses_today += 1
            self.consecutive_losses += 1
            self.last_loss_time = now
            if self.consecutive_losses >= 2:
                self.cooldown_until = now + timedelta(minutes=settings.COOLDOWN_MINUTES)
        else:
            self.consecutive_losses = 0
            self.cooldown_until = None

    def reset_daily(self):
        """Call at start of new trading day."""
        self.trades_today = 0
        self.losses_today = 0
        self.daily_pnl = 0.0
        self.consecutive_losses = 0
        self.cooldown_until = None
        self._news_cache = None
        self._news_cache_time = None
