"""Target levels: 1.5 / 2.5 / 3.5 x the trade's own risk, T2 and T3 held
short of the nearest resistance (support for a short) but never short of
T1, on the price step; re-measured from a live fill; and a position too
small to split is sold whole at T1."""
from datetime import timedelta

import pytest

import trade_rules
from backtest.costs import NONE, Slippage
from backtest.replay import Replay
from backtest.simulator import Settings as SimSettings
from backtest.simulator import Variant, simulate
from decision_engine import DecisionEngine, nearest_barrier, trade_levels
from models.enums import Direction, TradeStatus
from tests.test_backtest import decision, long_setup, path
from tests.test_stop_loss import analysis, zone
from tests.test_trading_safety import (  # noqa: F401  (fixtures)
    EQ,
    T0,
    enter,
    live_bot,
    make_signal,
    make_trade,
    paper_bot,
)

LONG, SHORT = Direction.LONG, Direction.SHORT


# ── targets_from ──────────────────────────────────────────────────

def test_targets_are_multiples_of_the_risk():
    assert trade_rules.targets_from(LONG, 1400.0, 1392.5) == (1411.25, 1418.75, 1426.25)
    assert trade_rules.targets_from(SHORT, 1400.0, 1407.5) == (1388.75, 1381.25, 1373.75)


def test_targets_are_on_the_price_step():
    # Risk 7.63: 1.5R = 11.445 -> 1,411.45 (0.05 step), not 1,411.445;
    # rounded away from the entry, so 3.5R = 26.705 -> 1,426.75, not 1,426.70
    # (a target rounded toward the entry would be under its R multiple).
    assert trade_rules.targets_from(LONG, 1400.0, 1392.37) == (1411.45, 1419.1, 1426.75)
    assert trade_rules.targets_from(SHORT, 1400.0, 1407.63) == (1388.55, 1380.9, 1373.25)


def test_t2_and_t3_are_held_to_the_cap():
    assert trade_rules.targets_from(LONG, 1400.0, 1392.5, cap=1421.5) == (1411.25, 1418.75, 1421.5)
    assert trade_rules.targets_from(LONG, 1400.0, 1392.5, cap=1415.0) == (1411.25, 1415.0, 1415.0)
    assert trade_rules.targets_from(SHORT, 1400.0, 1407.5, cap=1385.0) == (1388.75, 1385.0, 1385.0)


def test_t1_keeps_its_full_reward_whatever_the_cap():
    # Resistance before T1 (the S/R filter refuses such trades; with it off,
    # T2 and T3 collapse onto T1 rather than below it).
    assert trade_rules.targets_from(LONG, 1400.0, 1392.5, cap=1405.0) == (1411.25, 1411.25, 1411.25)
    assert trade_rules.targets_from(SHORT, 1400.0, 1407.5, cap=1395.0) == (1388.75, 1388.75, 1388.75)


# ── The signal's targets ──────────────────────────────────────────

def test_resistance_between_t2_and_t3_holds_t3_below_it():
    # Stop 1,392.50 under the 1,393 swing low, risk 7.50; resistance from
    # 1,422: T3 is held 0.1 ATR (0.50) below it.
    a = analysis([zone("support", 1393, 1395), zone("resistance", 1422, 1425)])
    levels = trade_levels(LONG, a)
    assert (levels.target_1, levels.target_2, levels.target_3, levels.cap) == (
        1411.25, 1418.75, 1421.5, 1421.5,
    )
    assert levels.basis.endswith(
        "targets 1.5R, then held below the resistance 1,422.00 (1,418.75 / 1,421.50)."
    )
    s = DecisionEngine().evaluate(a)
    assert (s.direction, s.target_3, s.target_cap, s.risk_reward) == (LONG, 1421.5, 1421.5, 1.5)


def test_resistance_beyond_t3_changes_nothing():
    a = analysis([zone("support", 1393, 1395), zone("resistance", 1430, 1432)])
    levels = trade_levels(LONG, a)
    assert (levels.target_3, levels.cap) == (1426.25, None)
    assert levels.basis.endswith("targets 1.5R / 2.5R / 3.5R.")


def test_the_nearest_resistance_edge_is_the_barrier():
    structure = analysis([
        zone("resistance", 1430, 1432), zone("resistance", 1420, 1423),
        zone("support", 1410, 1412),  # a long never stalls at support
        zone("resistance", 1380, 1385),  # broken below the close: not in the way
    ])["market_structure"]
    assert nearest_barrier(LONG, structure, 1400.0) == 1420
    assert nearest_barrier(SHORT, structure, 1400.0) is None


# ── A position too small to split ─────────────────────────────────

def test_one_unit_is_sold_whole_at_t1():
    t = make_trade(quantity=1, initial_qty=1, remaining_qty=1)
    action = trade_rules.next_exit(t, 820.0, T0, lot=1)
    assert (action.reason, action.fraction, action.price) == ("TARGET_1", None, 820.0)


def test_one_lot_is_sold_whole_at_t1():
    t = make_trade(quantity=65, initial_qty=65, remaining_qty=65)
    assert trade_rules.next_exit(t, 820.0, T0, lot=65).fraction is None
    # Two lots split: one at T1.
    t = make_trade(quantity=130, initial_qty=130, remaining_qty=130)
    assert trade_rules.next_exit(t, 820.0, T0, lot=65).fraction == trade_rules.T1_FRACTION


def test_what_cannot_be_split_at_t2_is_sold_there():
    # 2 shares: 1 at T1, then 0.375 x 2 rounds to nothing: the last share
    # leaves at T2 instead of riding on.
    t = make_trade(quantity=2, initial_qty=2, remaining_qty=1, status=TradeStatus.PARTIAL_1, stop_loss=800.0)
    action = trade_rules.next_exit(t, 830.0, T0, lot=1)
    assert (action.reason, action.fraction) == ("TARGET_2", None)


async def test_a_paper_trade_of_one_share_books_t1(paper_bot):
    await enter(paper_bot, make_signal(stop=700.0, t1=950.0, t2=1050.0, t3=1150.0, confidence=0.0))
    trade = paper_bot.active_trade  # ₹500 / ₹100 a share = 5 shares
    trade.quantity = trade.initial_qty = trade.remaining_qty = 1
    await paper_bot._manage_trade(950.0, T0 + timedelta(minutes=5))
    assert paper_bot.active_trade is None
    assert (trade.exit_reason, trade.exit_price, trade.realized_pnl) == ("TARGET_1", 950.0, 150.0)


async def test_the_backtest_sells_one_lot_whole_at_t1():
    # ₹1,000 risk x 0.875 / 10 points = 87 units -> one lot of 50, and
    # half of it is under one lot.
    rep = Replay(path(24000, 24015, 24030), [decision(long_setup())])
    config = SimSettings(symbol="NSE:NIFTY50-INDEX", capital=100_000, lot_size=50,
                         costs=NONE, slippage=Slippage(0))
    [record] = (await simulate(rep, Variant(), config)).trades
    assert (record.trade.initial_qty, record.exit_reason, record.trade.exit_price) == (50, "TARGET_1", 24015)
    assert record.gross == 50 * 15


# ── Live: measured from the real fill ─────────────────────────────

async def test_live_targets_are_measured_from_the_fill(live_bot):
    live_bot.broker._symbol_prices[EQ] = 801.5
    await enter(live_bot)  # signal from 800: stop 790, T1 820 / 830 / 840
    trade = live_bot.active_trade
    # Filled 1.50 higher: risk 11.50, so T1 = 801.50 + 17.25.
    assert (trade.entry_price, trade.stop_loss) == (801.5, 790.0)
    assert (trade.target_1, trade.target_2, trade.target_3) == (818.75, 830.25, 841.75)


async def test_a_live_fill_keeps_the_resistance_cap(live_bot):
    live_bot.broker._symbol_prices[EQ] = 801.5
    signal = make_signal()
    signal.target_cap = 825.0
    await enter(live_bot, signal)
    trade = live_bot.active_trade
    assert (trade.target_1, trade.target_2, trade.target_3) == (818.75, 825.0, 825.0)


async def test_a_fill_at_the_close_keeps_the_signal_targets(live_bot):
    await enter(live_bot)
    trade = live_bot.active_trade
    assert (trade.entry_price, trade.target_1, trade.target_2, trade.target_3) == (800.0, 820.0, 830.0, 840.0)
