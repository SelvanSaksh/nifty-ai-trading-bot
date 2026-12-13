"""Exits at a candle close (the market structure turned against the trade;
T1 not reached in 6 candles) and the charges every fill pays."""
from datetime import timedelta

import pytest

import trade_rules
from backtest.costs import OPTIONS
from backtest.replay import DecisionPoint, Replay
from backtest.simulator import Variant, simulate
from config import Settings, settings
from models.candle import Candle
from models.enums import Direction, SignalResult, TradeStatus
from tests.test_backtest import BAR, decision, exact, long_setup, path
from tests.test_index_options import CALL, option_bot, signal as option_signal  # noqa: F401
from tests.test_trading_safety import T0, enter, make_trade, paper_bot  # noqa: F401

LONG, SHORT = Direction.LONG, Direction.SHORT


@pytest.fixture()
def exits_on(monkeypatch):
    monkeypatch.setattr(settings, "REVERSAL_EXIT", True)
    monkeypatch.setattr(settings, "TIME_STOP_CANDLES", 6)


@pytest.fixture()
def charges_on(monkeypatch):
    monkeypatch.setattr(settings, "BOOK_CHARGES", True)


def test_the_exit_defaults():
    f = Settings.model_fields
    assert f["REVERSAL_EXIT"].default is True
    assert f["TIME_STOP_CANDLES"].default == 6
    assert f["BOOK_CHARGES"].default is True


def bar(n, close=805.0):
    """The n-th 15m candle after the one the trade was entered on (T0 is
    its close, 10:00 IST): n = 1 opens at T0."""
    return Candle(timestamp=T0 + timedelta(minutes=15 * (n - 1)), open=close, high=close + 1,
                  low=close - 1, close=close, volume=0)


def ms(last_low=None, last_break=None, last_high=None):
    return {"trend": "up", "trend_confirmed": True, "last_low": last_low,
            "last_high": last_high, "last_break": last_break, "zones": []}


def brk(direction, n):
    return {"type": "CHoCH", "direction": direction, "price": 795.0,
            "time": (T0 + timedelta(minutes=15 * (n - 1))).isoformat(), "close": 794.0}


# ── Counting candles ──────────────────────────────────────────────

def test_candles_are_counted_from_the_entry():
    t = make_trade()                                     # entered at T0
    signal_candle = Candle(timestamp=T0 - timedelta(minutes=15), open=1, high=1, low=1, close=1, volume=0)
    assert trade_rules.candles_held(t, signal_candle) == 0
    assert [trade_rules.candles_held(t, bar(n)) for n in (1, 2, 6)] == [1, 2, 6]
    # Entered 90 s late (the close seen with the next candle's first tick).
    late = make_trade(entry_time=T0 + timedelta(seconds=90))
    assert [trade_rules.candles_held(late, bar(n)) for n in (1, 6)] == [1, 6]


# ── Time stop ─────────────────────────────────────────────────────

def test_t1_not_reached_in_six_candles_closes_the_trade(exits_on):
    t = make_trade()
    assert trade_rules.candle_exit(t, bar(5), ms(), 805.0) is None
    action = trade_rules.candle_exit(t, bar(6), ms(), 805.5)
    assert (action.reason, action.price, action.fraction) == ("TIME_STOP", 805.5, None)


def test_a_trade_past_t1_has_no_time_stop(exits_on):
    t = make_trade(status=TradeStatus.PARTIAL_1, stop_loss=800.0)
    assert trade_rules.candle_exit(t, bar(10), ms(), 825.0) is None


def test_the_time_stop_can_be_switched_off(exits_on, monkeypatch):
    monkeypatch.setattr(settings, "TIME_STOP_CANDLES", 0)
    assert trade_rules.candle_exit(make_trade(), bar(20), ms(), 805.0) is None


# ── Structure break ───────────────────────────────────────────────

def test_a_close_below_the_swing_low_closes_a_long(exits_on):
    t = make_trade()                                     # entered 800, stop 790
    assert trade_rules.candle_exit(t, bar(2, close=795.0), ms(last_low=796.0), 795.0).reason == (
        "STRUCTURE_BREAK"
    )
    assert trade_rules.candle_exit(t, bar(2, close=796.5), ms(last_low=796.0), 796.5) is None


def test_a_swing_low_above_the_entry_is_not_the_trades(exits_on):
    # Entered under it: a close under it says nothing new.
    t = make_trade()
    assert trade_rules.candle_exit(t, bar(2, close=801.0), ms(last_low=802.0), 801.0) is None


def test_structure_breaking_down_after_entry_closes_a_long(exits_on):
    t = make_trade()
    assert trade_rules.candle_exit(t, bar(3), ms(last_break=brk("down", 3)), 805.0).reason == (
        "STRUCTURE_BREAK"
    )
    # On the signal candle or before: already known when the trade opened.
    assert trade_rules.candle_exit(t, bar(3), ms(last_break=brk("down", 0)), 805.0) is None
    # Breaking up is the trade's own way.
    assert trade_rules.candle_exit(t, bar(3), ms(last_break=brk("up", 3)), 805.0) is None


def test_a_break_time_with_an_offset_is_compared_in_utc(exits_on):
    t = make_trade()
    b = brk("down", 3)
    b["time"] = "2026-10-26T10:30:00+05:30"              # 05:00 UTC, the 3rd candle
    assert trade_rules.candle_exit(t, bar(3), ms(last_break=b), 805.0).reason == "STRUCTURE_BREAK"
    b["time"] = "2026-10-26T09:45:00+05:30"              # 04:15 UTC, the signal candle
    assert trade_rules.candle_exit(t, bar(3), ms(last_break=b), 805.0) is None


def test_a_short_mirrors_it(exits_on):
    t = make_trade(direction=SHORT, stop_loss=810.0, target_1=780.0, target_2=770.0, target_3=760.0)
    assert trade_rules.candle_exit(t, bar(2, close=805.0), ms(last_high=804.0), 805.0).reason == (
        "STRUCTURE_BREAK"
    )
    assert trade_rules.candle_exit(t, bar(2), ms(last_break=brk("up", 2)), 805.0).reason == (
        "STRUCTURE_BREAK"
    )


def test_the_reversal_exit_can_be_switched_off(exits_on, monkeypatch):
    monkeypatch.setattr(settings, "REVERSAL_EXIT", False)
    t = make_trade()
    assert trade_rules.candle_exit(t, bar(2, close=795.0), ms(last_low=796.0), 795.0) is None


def test_without_structure_only_the_time_stop_applies(exits_on):
    t = make_trade()
    assert trade_rules.candle_exit(t, bar(2, close=795.0), None, 795.0) is None
    assert trade_rules.candle_exit(t, bar(6), None, 805.0).reason == "TIME_STOP"


# ── The engine ────────────────────────────────────────────────────

def candle_close_bot(engine, structure):
    async def analyze(c):
        return {"candle": c, "patterns": [], "divergence": None, "fvg": None,
                "liquidity_sweep": None, "higher_timeframe_trend": Direction.WAIT,
                "market_structure": structure}

    async def no_chart(*_a, **_k):
        return None

    async def gate(*_a, **_k):
        return False, "No new trades after 14:30 IST"

    engine.analyzer.analyze = analyze
    engine.get_structure = no_chart
    engine.risk_manager.can_trade = gate  # the exit must not wait for the gate


async def test_the_engine_exits_on_a_structure_break(paper_bot, exits_on):
    await enter(paper_bot)
    trade = paper_bot.active_trade
    candle_close_bot(paper_bot, ms(last_low=796.0))
    paper_bot._last_price, paper_bot._last_price_time = None, None
    await paper_bot._on_candle_close(bar(2, close=795.0))
    assert paper_bot.active_trade is None
    assert (trade.exit_reason, trade.exit_price) == ("STRUCTURE_BREAK", 795.0)
    assert trade.realized_pnl == -5 * trade.initial_qty


async def test_the_engine_exits_on_the_time_stop(paper_bot, exits_on):
    await enter(paper_bot)
    trade = paper_bot.active_trade
    candle_close_bot(paper_bot, ms())
    paper_bot._last_price, paper_bot._last_price_time = None, None
    await paper_bot._on_candle_close(bar(5))
    assert paper_bot.active_trade is trade
    await paper_bot._on_candle_close(bar(6, close=806.0))
    assert paper_bot.active_trade is None
    assert (trade.exit_reason, trade.exit_price) == ("TIME_STOP", 806.0)


async def test_an_option_trade_sells_the_call_on_a_time_stop(option_bot, exits_on, monkeypatch):
    monkeypatch.setattr(settings, "CAPITAL", 500_000.0)
    await option_bot._enter_trade(option_signal(), 51012.0)
    trade = option_bot.active_trade
    trade.entry_time = T0
    option_bot.broker.quotes[CALL] = {"ltp": 280.0, "bid": 279.5, "ask": 280.5}
    candle_close_bot(option_bot, ms())
    option_bot._last_price, option_bot._last_price_time = None, None
    c = bar(6, close=51050.0)
    await option_bot._on_candle_close(c.model_copy(update={"high": 51051.0, "low": 51049.0}))
    assert option_bot.active_trade is None
    assert (trade.exit_reason, trade.exit_price) == ("TIME_STOP", 279.5)


# ── Charges ───────────────────────────────────────────────────────

async def test_a_stock_trade_pays_equity_charges(paper_bot, charges_on):
    await enter(paper_bot)
    trade = paper_bot.active_trade
    # ₹1,000 risk: 92 x 10 to the stop + ₹72.87 charges fits, 93 does not.
    assert trade.quantity == 92
    assert trade.charges == 28.47                        # the buy
    await paper_bot._manage_trade(790.0, T0 + timedelta(minutes=5))
    # + 44.40 for the sell (STT on it); P&L net of both.
    assert trade.charges == 72.87
    assert trade.realized_pnl == pytest.approx(-920 - 72.87)
    assert paper_bot.risk_manager.daily_pnl == pytest.approx(-992.87)


async def test_a_small_gross_win_can_be_a_net_loss(paper_bot, charges_on):
    await enter(paper_bot)
    trade = paper_bot.active_trade
    await paper_bot._exit_trade(800.5, T0 + timedelta(minutes=5), "MANUAL_EXIT")
    assert trade.realized_pnl < 0 < (800.5 - 800) * 100
    assert trade.result == SignalResult.LOSS


async def test_an_option_trade_pays_option_charges_on_the_premium(option_bot, charges_on, monkeypatch):
    monkeypatch.setattr(settings, "CAPITAL", 500_000.0)
    await option_bot._enter_trade(option_signal(), 51012.0)
    trade = option_bot.active_trade                      # 1 lot of 30 at 300.50
    option_bot.broker.quotes[CALL] = {"ltp": 420.0, "bid": 419.5, "ask": 420.5}
    await option_bot._manage_trade(51240.0, T0 + timedelta(minutes=20))
    assert trade.charges == round(27.61 + 41.40, 2)
    assert trade.charges == pytest.approx(
        OPTIONS.order_cost(1, 300.5, 30) + OPTIONS.order_cost(-1, 419.5, 30), abs=0.01
    )
    assert trade.realized_pnl == pytest.approx((419.5 - 300.5) * 30 - 69.01)


async def test_charges_are_stored(paper_bot, charges_on):
    from database import get_open_trade

    await enter(paper_bot)
    assert (await get_open_trade()).charges == 28.47


# ── Backtest: the same ────────────────────────────────────────────

def later(n, analysis_extra, tick_index):
    """A decision point on the n-th candle after the long_setup one."""
    c = long_setup().model_copy(update={"timestamp": BAR + timedelta(minutes=15 * n), "macd_hist": -1.0})
    point = decision(c, patterns=())
    point.analysis.update(analysis_extra)
    return DecisionPoint(tick_index, c, point.analysis)


async def test_the_backtest_applies_the_time_stop(exits_on):
    rep = Replay(path(24000, 24005), [decision(long_setup()), later(6, {}, 1)])
    [record] = (await simulate(rep, Variant(), exact())).trades
    assert (record.exit_reason, record.trade.exit_price) == ("TIME_STOP", 24005)


async def test_the_backtest_applies_the_structure_break(exits_on):
    rep = Replay(path(24000, 23994),
                 [decision(long_setup()), later(1, {"market_structure": ms(last_low=23995.0)}, 1)])
    point = rep.decisions[1]
    rep.decisions[1] = DecisionPoint(1, point.candle.model_copy(update={"close": 23994.0}), point.analysis)
    [record] = (await simulate(rep, Variant(), exact())).trades
    assert (record.exit_reason, record.trade.exit_price) == ("STRUCTURE_BREAK", 23994)


async def test_the_backtest_results_are_net_when_charges_are_booked(monkeypatch):
    from backtest.costs import FUTURES

    monkeypatch.setattr(settings, "MAX_CHARGES_SHARE", 0.0)  # charges ~44% of T1: refused

    def run():
        rep = Replay(path(24000, 24001), [decision(long_setup())])   # closed at data end
        config = exact()
        config.costs = FUTURES
        return simulate(rep, Variant(), config)

    [record] = (await run()).trades
    assert record.gross > 0 > record.net
    assert record.trade.result == SignalResult.WIN       # BOOK_CHARGES off: gross
    monkeypatch.setattr(settings, "BOOK_CHARGES", True)
    [record] = (await run()).trades
    assert record.trade.result == SignalResult.LOSS      # as live: net
