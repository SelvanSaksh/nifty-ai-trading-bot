"""Entries: at the price of the moment (not the old candle close), never
through the stop or past T1, targets measured from the entry, no chasing a
stretched candle, and no new trade after 14:30 IST."""
from datetime import datetime, timedelta

import pytest

import trade_rules
from backtest.replay import Replay
from backtest.simulator import Variant, simulate
from config import Settings, settings
from decision_engine import DecisionEngine, chase_reason
from models.candle import Candle
from models.enums import Direction
from risk_manager import LAST_ENTRY_GRACE, RiskManager
from tests.test_backtest import decision, exact, long_setup, path
from tests.test_entry_filters import analysis as filter_analysis
from tests.test_entry_filters import bot, filters_on, setup_candle  # noqa: F401  (fixtures)
from tests.test_option_budget import nifty_bot, signal as nifty_signal  # noqa: F401
from tests.test_trading_safety import T0, enter, make_signal, paper_bot  # noqa: F401

LONG, SHORT = Direction.LONG, Direction.SHORT
MONDAY = datetime(2026, 10, 26)


# ── Last entry 14:30 IST ──────────────────────────────────────────

def test_the_entry_defaults():
    f = Settings.model_fields
    assert f["LAST_ENTRY_TIME"].default == "14:30"
    assert (f["CHASE_MAX_EMA20_ATR"].default, f["CHASE_MAX_CANDLE_ATR"].default) == (1.5, 2.0)
    # The 14:30 close is seen with the next candle's first tick, at most the
    # stale-candle limit later.
    assert LAST_ENTRY_GRACE == trade_rules.CANDLE_CLOSE_MAX_DELAY


@pytest.mark.parametrize("hhmm, ok", [
    ((9, 30), True), ((14, 15), True), ((14, 30), True), ((14, 32), True),
    ((14, 32, 1), False), ((14, 45), False), ((15, 0), False),
])
async def test_no_new_trade_after_1430(hhmm, ok):
    rm = RiskManager()
    allowed, reason = await rm.can_trade(MONDAY.replace(hour=hhmm[0], minute=hhmm[1],
                                                        second=hhmm[2] if len(hhmm) > 2 else 0))
    assert allowed is ok, reason
    if not ok:
        assert reason == (
            "No new trades after 14:30 IST: too little time to reach a target "
            "before the 15:15 square-off"
        )


# ── No chasing ────────────────────────────────────────────────────

def candle(close=1400.0, ema_20=1395.0, high=None, low=None, atr=5.0):
    return Candle(timestamp=T0, open=close - 1, high=high or close + 1, low=low or close - 2,
                  close=close, volume=0, ema_20=ema_20, atr=atr)


def test_a_close_stretched_from_ema20_is_not_chased():
    assert chase_reason(LONG, candle(ema_20=1392.5)) is None           # exactly 1.5 ATR
    assert chase_reason(LONG, candle(ema_20=1392.0)) == (
        "the close 1,400.00 is 1.6 ATR above EMA 20 1,392.00 (more than 1.5): too stretched to chase"
    )
    # A short is stretched below it.
    assert chase_reason(SHORT, candle(ema_20=1392.0)) is None
    assert chase_reason(SHORT, candle(ema_20=1408.0)).startswith("the close 1,400.00 is 1.6 ATR below EMA 20")


def test_a_spike_candle_is_not_chased():
    assert chase_reason(LONG, candle(high=1401, low=1391)) is None     # exactly 2 ATR
    assert chase_reason(LONG, candle(high=1401, low=1390)) == (
        "the signal candle is 2.2 ATR long (11.00, more than 2): a spike, too late to chase"
    )


def test_without_ema20_only_the_candle_is_checked():
    assert chase_reason(LONG, candle(ema_20=None)) is None
    assert chase_reason(LONG, candle(ema_20=None, high=1401, low=1389)) is not None


def test_a_chased_setup_waits_and_says_why():
    a = filter_analysis(setup_candle())
    a["candle"] = a["candle"].model_copy(update={"high": 24030.0})  # 24030 - 23990 = 4 ATR
    s = DecisionEngine().evaluate(a)
    assert s.direction == Direction.WAIT
    assert s.reasoning.startswith("LONG 60, but the signal candle is 4.0 ATR long")


# ── entry_levels ──────────────────────────────────────────────────

def sig(price=800.0, **kw):
    s = make_signal(**kw)
    s.price = price
    return s


def test_at_the_close_the_signal_targets_stand():
    assert trade_rules.entry_levels(sig(), 800.0) == (820.0, 830.0, 840.0)


def test_a_moved_price_measures_the_targets_from_the_entry():
    # Stop 790 stays; from 803 the risk is 13: T1 = 803 + 19.5.
    assert trade_rules.entry_levels(sig(), 803.0) == (822.5, 835.5, 848.5)
    # Lower: risk 8 -> T1 812.
    assert trade_rules.entry_levels(sig(), 798.0) == (810.0, 818.0, 826.0)


def test_a_price_through_the_stop_is_not_entered():
    assert trade_rules.entry_levels(sig(), 790.0) == (
        "the price 790.00 is already at or through the stop 790.00: the setup failed before entry"
    )


def test_a_price_at_t1_is_not_entered():
    assert trade_rules.entry_levels(sig(), 820.0) == (
        "the price 820.00 is already at or past T1 820.00: the move is gone"
    )


def test_a_short_mirrors_it():
    s = sig(direction=SHORT, stop=810.0, t1=780.0, t2=770.0, t3=760.0)
    # From 797 the risk is 13: 1.5 / 2.5 / 3.5 x 13 below it.
    assert trade_rules.entry_levels(s, 797.0) == (777.5, 764.5, 751.5)
    assert "through the stop" in trade_rules.entry_levels(s, 810.0)
    assert "past T1" in trade_rules.entry_levels(s, 780.0)


# ── The engine enters at the price of the moment ──────────────────

async def test_a_paper_trade_enters_at_the_live_price(paper_bot):
    assert await enter(paper_bot, sig(), price=803.0) is None
    trade = paper_bot.active_trade
    assert (trade.entry_price, trade.stop_loss) == (803.0, 790.0)
    assert (trade.target_1, trade.target_2, trade.target_3) == (822.5, 835.5, 848.5)


async def test_a_failed_setup_is_not_entered(paper_bot):
    assert await enter(paper_bot, sig(), price=789.0) == (
        "Not entered: the price 789.00 is already at or through the stop 790.00: "
        "the setup failed before entry"
    )
    assert paper_bot.active_trade is None


async def test_an_option_trade_measures_from_the_live_index(nifty_bot):
    s = nifty_signal()       # Nifty LONG from the 24,010 close, stop 23,970
    s.price = 24010.0
    assert await nifty_bot._enter_trade(s, 24020.0) is None
    trade = nifty_bot.active_trade
    # Risk 50 index points from 24,020: T1 75 above it.
    assert (trade.underlying_entry_price, trade.stop_loss) == (24020.0, 23970.0)
    assert (trade.target_1, trade.target_2, trade.target_3) == (24095.0, 24145.0, 24195.0)


def test_the_entry_price_is_the_last_tick_while_it_is_fresh(paper_bot, monkeypatch):
    import bot as bot_module

    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return T0 + timedelta(minutes=15, seconds=30)

    monkeypatch.setattr(bot_module, "datetime", Clock)
    closed = Candle(timestamp=T0, open=800, high=801, low=799, close=800.0, volume=0)
    paper_bot._last_price, paper_bot._last_price_time = 802.5, T0 + timedelta(minutes=15, seconds=10)
    assert paper_bot._entry_price_now(closed) == 802.5
    # A last tick over a minute old is not "now": the close is used.
    paper_bot._last_price_time = T0 + timedelta(minutes=14)
    assert paper_bot._entry_price_now(closed) == 800.0
    paper_bot._last_price = None
    assert paper_bot._entry_price_now(closed) == 800.0


async def test_a_candle_close_enters_at_the_live_price(bot):  # noqa: F811
    prices = []

    async def capture(_signal, price):
        prices.append(price)
        return None

    async def no_chart(*_args, **_kwargs):
        return None  # the live buffer's own structure (trending, no zones)

    bot._enter_trade = capture
    bot.get_structure = no_chart
    bot._last_price, bot._last_price_time = 24007.0, datetime.utcnow()
    await bot._on_candle_close(setup_candle())  # closed at 24,005
    assert prices == [24007.0]


# ── Backtest: the same ────────────────────────────────────────────

async def test_the_backtest_skips_a_price_past_t1_or_the_stop():
    # long_setup: close 24,000, stop 23,990, T1 24,015.
    past_t1 = await simulate(Replay(path(24016, 24020), [decision(long_setup())]), Variant(), exact())
    assert past_t1.trades == [] and past_t1.skipped == {"Price past T1": 1}
    past_stop = await simulate(Replay(path(23989, 23980), [decision(long_setup())]), Variant(), exact())
    assert past_stop.trades == [] and past_stop.skipped == {"Price past the stop": 1}


async def test_the_backtest_measures_targets_from_its_entry():
    # Entered at 24,004 (no slippage): risk 14 -> T1 24,025.
    [record] = (await simulate(Replay(path(24004, 24010), [decision(long_setup())]), Variant(), exact())).trades
    assert (record.trade.entry_price, record.trade.target_1, record.trade.target_2) == (24004, 24025.0, 24039.0)
