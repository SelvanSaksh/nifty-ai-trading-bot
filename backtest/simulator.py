"""
Trading pass: the live decision and trade rules over a replay.

At every 15m close: RiskManager.can_trade -> DecisionEngine.evaluate ->
RiskManager.validate_signal -> sizing, as in NiftyBot._on_candle_close /
_enter_trade. Open trades are managed tick by tick with trade_rules (the
same functions the engine calls). Fills are paper fills plus slippage, and
every order pays charges.

The live engine enters at the closed candle's price; here the entry fills
at the tick that closed the candle (the next bar's first price), which is
what a real market order would get.
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, FrozenSet, List, Optional

import trade_rules
from backtest.costs import CostModel, Slippage, preset_for
from backtest.replay import DecisionPoint, Replay, Tick
from config import settings
from features.instruments import instrument_book
from decision_engine import (
    BEARISH_PATTERNS, BULLISH_PATTERNS, UNSCORED_BEARISH, UNSCORED_BULLISH, DecisionEngine,
)
from models.enums import Direction, SignalResult, TradeStatus
from models.trade import Trade
from risk_manager import RiskManager
from utils.helpers import round_to_tick
from utils.market_time import to_ist

#: Scoring ingredients and entry filters that can be switched off one at a
#: time (ablation). "sideways" and "sr" are the decision engine's filters;
#: they only apply when settings.SIDEWAYS_FILTER / SR_FILTER are on.
COMPONENTS = ("trend", "vwap", "rsi", "macd", "patterns", "advanced", "ht_filter", "sideways", "sr")


class BacktestRiskManager(RiskManager):
    """The live risk rules without the network (news) or the database."""

    async def _get_news_status(self):
        return False, []

    async def save(self):
        pass


@dataclass(frozen=True)
class Variant:
    name: str = "baseline"
    disabled: FrozenSet[str] = frozenset()
    # Scored patterns ignored, and unscored ones scored (15 points, like
    # the others).
    drop_patterns: FrozenSet[str] = frozenset()
    add_patterns: FrozenSet[str] = frozenset()

    @classmethod
    def without_pattern(cls, pattern: str) -> "Variant":
        if pattern not in BULLISH_PATTERNS + BEARISH_PATTERNS:
            raise ValueError(f"{pattern!r} is not a scored pattern")
        return cls(f"no_{pattern}", drop_patterns=frozenset({pattern}))

    @classmethod
    def with_pattern(cls, pattern: str) -> "Variant":
        if pattern not in UNSCORED_BULLISH + UNSCORED_BEARISH:
            raise ValueError(f"{pattern!r} is not an unscored pattern")
        return cls(f"add_{pattern}", add_patterns=frozenset({pattern}))

    @classmethod
    def without(cls, component: str) -> "Variant":
        if component not in COMPONENTS:
            raise ValueError(f"unknown component {component!r}; one of {', '.join(COMPONENTS)}")
        return cls(f"no_{component}", frozenset({component}))

    @classmethod
    def without_filters(cls) -> "Variant":
        """The strategy as it was before the sideways and S/R filters."""
        return cls("no_filters", frozenset({"sideways", "sr"}))


@dataclass
class Settings:
    symbol: str = settings.TRADING_SYMBOL
    capital: float = settings.CAPITAL
    lot_size: Optional[int] = None          # None: RiskManager.lot_size_for(symbol)
    costs: Optional[CostModel] = None       # None: preset_for(symbol)
    slippage: Slippage = field(default_factory=Slippage)
    trade_from: Optional[datetime] = None   # no entries before (warm-up), naive UTC
    tick_size: Optional[float] = None       # None: instrument_book's (0.05 unloaded)


@dataclass
class TradeRecord:
    trade: Trade
    risk_rupees: float                      # entry-to-stop risk of the full size
    charges: float = 0.0
    exit_reason: str = ""

    @property
    def gross(self) -> float:
        return self.trade.realized_pnl

    @property
    def net(self) -> float:
        return self.gross - self.charges

    @property
    def r_multiple(self) -> float:
        return self.net / self.risk_rupees if self.risk_rupees else 0.0


@dataclass
class Result:
    variant: Variant
    trades: List[TradeRecord]
    signals: int = 0                        # LONG/SHORT signals the engine produced
    skipped: Dict[str, int] = field(default_factory=dict)


def _apply_variant(point: DecisionPoint, variant: Variant) -> dict:
    """The analysis as the variant sees it."""
    if not variant.disabled and not variant.drop_patterns:
        return point.analysis
    analysis = dict(point.analysis)
    candle = analysis["candle"].model_copy()
    off = variant.disabled
    if "trend" in off:
        candle.ema_20 = candle.ema_50 = candle.ema_200 = None
    if "vwap" in off:
        candle.vwap = None
    if "rsi" in off:
        candle.rsi = None
    if "macd" in off:
        candle.macd_hist = None
    if "patterns" in off:
        analysis["patterns"] = []
    elif variant.drop_patterns:
        analysis["patterns"] = [p for p in analysis["patterns"] or [] if p not in variant.drop_patterns]
    if "advanced" in off:
        analysis["divergence"] = analysis["fvg"] = analysis["liquidity_sweep"] = None
    if "ht_filter" in off:
        analysis["higher_timeframe_trend"] = Direction.WAIT
    analysis["candle"] = candle
    return analysis


class _Sim:
    def __init__(self, replay: Replay, variant: Variant, config: Settings):
        self.replay = replay
        self.variant = variant
        self.config = config
        self.risk = BacktestRiskManager()
        self.risk.balance = config.capital  # the account stop's balance
        self.lot = config.lot_size or self.risk.lot_size_for(config.symbol)
        self.costs = config.costs or preset_for(config.symbol)
        self.tick = config.tick_size or instrument_book.tick_size(config.symbol)
        self.active: Optional[TradeRecord] = None
        self.result = Result(variant, [])
        self.engine = DecisionEngine(
            sideways_filter=settings.SIDEWAYS_FILTER and "sideways" not in variant.disabled,
            sr_filter=settings.SR_FILTER and "sr" not in variant.disabled,
            bullish_patterns=BULLISH_PATTERNS + tuple(p for p in UNSCORED_BULLISH if p in variant.add_patterns),
            bearish_patterns=BEARISH_PATTERNS + tuple(p for p in UNSCORED_BEARISH if p in variant.add_patterns),
        )

    def _skip(self, reason: str):
        self.result.skipped[reason] = self.result.skipped.get(reason, 0) + 1

    def _fill(self, record: TradeRecord, side: int, price: float, qty: int) -> float:
        fill = self.config.slippage.fill(price, side)
        record.charges += self.costs.order_cost(side, fill, qty)
        return fill

    @staticmethod
    def _side(trade: Trade) -> int:
        return 1 if trade.direction == Direction.LONG else -1

    @staticmethod
    def _pnl(trade: Trade, price: float, qty: int) -> float:
        if trade.direction == Direction.LONG:
            return (price - trade.entry_price) * qty
        return (trade.entry_price - price) * qty

    # Same order as NiftyBot._on_tick: manage the open trade, then decide.
    async def run(self) -> Result:
        decisions = {p.tick_index: p for p in self.replay.decisions}
        ticks = self.replay.ticks
        # Sizing and the loss limits read settings.CAPITAL.
        original_capital = settings.CAPITAL
        settings.CAPITAL = self.config.capital
        try:
            for i, tick in enumerate(ticks):
                if self.active is not None:
                    self._manage(tick)
                point = decisions.get(i)
                if point is not None and self.active is not None:
                    # NiftyBot._candle_exit: before the entry gate.
                    self._candle_exit(point, tick)
                if point is not None:
                    await self._decide(point, tick)
            if self.active is not None and ticks:
                self._close(ticks[-1], ticks[-1].price, "END_OF_DATA")
        finally:
            settings.CAPITAL = original_capital
        return self.result

    async def _decide(self, point: DecisionPoint, tick: Tick):
        if self.config.trade_from and tick.time < self.config.trade_from:
            return
        # As live: a candle closed by the first tick after a gap (the next
        # morning) is not traded at its old close.
        if trade_rules.stale_close_reason(point.candle, tick.time) is not None:
            self._skip("Stale candle")
            return
        can_trade, reason = await self.risk.can_trade(to_ist(tick.time))
        if not can_trade:
            self._skip(reason.split(":")[0].split(" (")[0])
            return
        analysis = {**_apply_variant(point, self.variant), "tick_size": self.tick}
        signal = self.engine.evaluate(analysis)
        if signal.direction != Direction.WAIT:
            self.result.signals += 1
        valid, _ = self.risk.validate_signal(signal)
        if not valid or signal.direction == Direction.WAIT:
            return
        if self.active is not None:
            self._skip("Trade already open")
            return
        # As live: long only, a SHORT signal is not traded.
        if trade_rules.short_block_reason(signal.direction, self.config.symbol) is not None:
            self._skip("Short signal (long only)")
            return

        # NiftyBot._enter_trade: at the price of the moment (the tick that
        # closed the candle), not dropped when it is past the stop or T1.
        levels = trade_rules.entry_levels(signal, tick.price)
        if isinstance(levels, str):
            self._skip("Price past the stop" if "stop" in levels.split(":")[0] else "Price past T1")
            return
        # As live: on the balance, charges counted (BOOK_CHARGES).
        balance = self.config.capital
        if settings.SIZE_ON_BALANCE:
            balance += sum(r.net if settings.BOOK_CHARGES else r.gross for r in self.result.trades)
        sized = self.risk.size_position(
            signal, tick.price, self.lot,
            self.risk.max_position_value(self.config.symbol, balance),
            capital=balance, costs=self.costs if settings.BOOK_CHARGES else None,
            target_1=levels[0], now=to_ist(tick.time),
        )
        qty = sized.qty
        if qty <= 0:
            self._skip("Charges too high" if (sized.refusal or "").startswith("Charges") else "Position size 0")
            return

        trade = Trade(
            entry_time=tick.time, direction=signal.direction, entry_price=0.0,
            quantity=qty, initial_qty=qty, remaining_qty=qty,
            stop_loss=round_to_tick(signal.stop_loss, signal.tick_size), target_1=levels[0],
            tick_size=signal.tick_size,
            target_2=levels[1], target_3=levels[2],
            symbol=self.config.symbol, signal_score=signal.score,
            confidence=signal.confidence, paper_trade=True,
        )
        record = TradeRecord(trade, risk_rupees=0.0)
        trade.entry_price = self._fill(record, self._side(trade), tick.price, qty)
        if trade.entry_price != tick.price:
            # As a live fill: targets measured again from the real entry.
            trade.target_1, trade.target_2, trade.target_3 = trade_rules.targets_from(
                trade.direction, trade.entry_price, trade.stop_loss, signal.target_cap,
                signal.tick_size,
            )
        record.risk_rupees = abs(trade.entry_price - trade.stop_loss) * qty
        trade.planned_risk = round(record.risk_rupees, 2)
        self.active = record

    def _manage(self, tick: Tick):
        record = self.active
        trade = record.trade
        action = trade_rules.next_exit(trade, tick.price, tick.time, self.lot)
        if action is None and trade_rules.rupee_stop_hit(trade, tick.price):
            self._close(tick, tick.price, "RUPEE_STOP")
            return
        if action is None:
            return
        if action.fraction is None:
            self._close(tick, action.price, action.reason)
            return
        qty = trade_rules.partial_qty(trade, action.fraction, self.lot)
        if qty > 0:
            fill = self._fill(record, -self._side(trade), action.price, qty)
            trade.realized_pnl += self._pnl(trade, fill, qty)
            trade.remaining_qty -= qty
            if action.new_status == TradeStatus.PARTIAL_1:
                trade.exit_t1_price, trade.exit_t1_qty, trade.exit_t1_time = fill, qty, tick.time
            else:
                trade.exit_t2_price, trade.exit_t2_qty, trade.exit_t2_time = fill, qty, tick.time
        trade.status = action.new_status
        if action.move_stop_to is not None:
            trade.stop_loss = action.move_stop_to

    def _candle_exit(self, point: DecisionPoint, tick: Tick):
        action = trade_rules.candle_exit(
            self.active.trade, point.candle, point.analysis.get("market_structure"), tick.price
        )
        if action is not None:
            self._close(tick, action.price, action.reason)

    def _close(self, tick: Tick, price: float, reason: str):
        record = self.active
        trade = record.trade
        qty = trade.remaining_qty
        fill = self._fill(record, -self._side(trade), price, qty)
        trade.realized_pnl += self._pnl(trade, fill, qty)
        trade.remaining_qty = 0
        trade.status = TradeStatus.CLOSED
        trade.exit_price, trade.exit_time, trade.exit_reason = fill, tick.time, reason
        record.exit_reason = reason
        # As live: with BOOK_CHARGES the result and the loss limits are net.
        pnl = record.net if settings.BOOK_CHARGES else record.gross
        trade.result = SignalResult.WIN if pnl > 0 else SignalResult.LOSS
        self.risk.update_after_trade(
            trade.model_copy(update={"realized_pnl": pnl}), now=to_ist(tick.time)
        )
        self.result.trades.append(record)
        self.active = None


async def simulate(replay: Replay, variant: Variant = Variant(), config: Optional[Settings] = None) -> Result:
    return await _Sim(replay, variant, config or Settings()).run()
