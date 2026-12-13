"""Position sizing: on the balance (capital plus closed P&L), never past
the room left before the loss limits, charges counted inside the risk, and
a trade whose charges eat over 25% of its T1 profit refused."""
from datetime import datetime

import pytest

from backtest.costs import EQUITY_INTRADAY, FUTURES, OPTIONS
from backtest.replay import Replay
from backtest.simulator import Variant, simulate
from config import Settings, settings
from database import get_closed_pnl, save_trade
from models.enums import TradeStatus
from risk_manager import RiskManager
from tests.test_backtest import decision, exact, long_setup, path
from tests.test_trading_safety import T0, enter, make_signal, make_trade, paper_bot  # noqa: F401

MONDAY_10 = datetime(2026, 10, 26, 10, 0)  # IST


@pytest.fixture()
def small_account(monkeypatch):
    monkeypatch.setattr(settings, "CAPITAL", 18_000.0)


def test_the_sizing_defaults():
    f = Settings.model_fields
    assert (f["CAPITAL"].default, f["RISK_PER_TRADE"].default) == (18_000.0, 0.01)
    assert (f["SIZE_ON_BALANCE"].default, f["BALANCE_START"].default) == (True, "")
    assert f["MAX_CHARGES_SHARE"].default == 0.25


def stock_rm():
    rm = RiskManager()
    rm.symbol = "NSE:SBIN-EQ"
    return rm


# ── Balance ───────────────────────────────────────────────────────

def test_the_risk_is_a_share_of_the_balance(small_account):
    rm = stock_rm()
    s = make_signal()                                    # 800, stop 790, confidence 1
    assert rm.size_position(s, 800.0, now=MONDAY_10).qty == 18          # ₹180
    assert rm.size_position(s, 800.0, capital=15_000.0, now=MONDAY_10).qty == 15  # ₹150


def test_the_value_cap_follows_the_balance(small_account):
    rm = stock_rm()
    assert rm.max_position_value("NSE:SBIN-EQ", 15_000.0) == 15_000.0
    assert rm.max_position_value("NSE:SBIN-EQ") == 18_000.0
    assert rm.max_position_value("NSE:NIFTY50-INDEX", 15_000.0) is None


async def test_the_balance_is_capital_plus_closed_pnl_of_the_mode(paper_bot, small_account, monkeypatch):
    monkeypatch.setattr(settings, "SIZE_ON_BALANCE", True)
    await save_trade(make_trade(id="A", status=TradeStatus.CLOSED, remaining_qty=0, realized_pnl=-3000.0))
    await save_trade(make_trade(id="B", status=TradeStatus.CLOSED, remaining_qty=0, realized_pnl=-5000.0,
                                paper_trade=False))      # live: another account
    await save_trade(make_trade(id="C", remaining_qty=100, realized_pnl=-700.0))  # still open
    assert await get_closed_pnl(True) == -3000.0
    assert await paper_bot._balance(paper=True) == 15_000.0
    assert await paper_bot._balance(paper=False) == 13_000.0
    await enter(paper_bot)
    assert paper_bot.active_trade.quantity == 15         # 1% of 15,000 / 10


async def test_balance_start_leaves_older_trades_out(paper_bot, small_account, monkeypatch):
    monkeypatch.setattr(settings, "SIZE_ON_BALANCE", True)
    monkeypatch.setattr(settings, "BALANCE_START", "2026-10-27")
    await save_trade(make_trade(id="A", status=TradeStatus.CLOSED, remaining_qty=0, realized_pnl=-3000.0))
    assert await paper_bot._balance(paper=True) == 18_000.0


async def test_sizing_on_capital_when_switched_off(paper_bot, small_account):
    await save_trade(make_trade(id="A", status=TradeStatus.CLOSED, remaining_qty=0, realized_pnl=-3000.0))
    assert await paper_bot._balance(paper=True) == 18_000.0


# ── Loss-limit room ───────────────────────────────────────────────

def test_a_stock_trade_never_risks_past_the_daily_limit(small_account):
    rm = stock_rm()
    rm.day, rm.daily_pnl = "2026-10-26", -400.0          # ₹50 left of ₹450
    rm.week, rm.weekly_pnl = "2026-W44", -400.0
    sized = rm.size_position(make_signal(), 800.0, now=MONDAY_10)
    assert (sized.qty, sized.allowed_risk) == (5, 50.0)
    rm.daily_pnl = -445.0                                # ₹5 left: not one share
    sized = rm.size_position(make_signal(), 800.0, now=MONDAY_10)
    assert sized.why_zero() == (
        "Position size 0: one share risks ₹10 to the stop, more than the ₹5 left "
        "before the daily loss limit (₹-450)"
    )


def test_the_weekly_room_counts_when_it_is_nearer(small_account):
    rm = stock_rm()
    rm.week, rm.weekly_pnl = "2026-W44", -870.0          # ₹30 left of ₹900
    sized = rm.size_position(make_signal(), 800.0, now=MONDAY_10)
    assert sized.qty == 3
    assert sized.risk_label.startswith("left before the weekly loss limit")


# ── Charges ───────────────────────────────────────────────────────

def test_charges_are_counted_inside_the_risk():
    rm = stock_rm()                                      # ₹1,000 risk (₹1 lakh test capital)
    assert rm.size_position(make_signal(), 800.0, now=MONDAY_10).qty == 100
    sized = rm.size_position(make_signal(), 800.0, costs=EQUITY_INTRADAY, now=MONDAY_10)
    # 92 x 10 + ₹72.88 charges = 992.88; 93 would be 1,003.16. (Booked
    # per order, the same fills come to 28.47 + 44.40.)
    assert (sized.qty, sized.charges) == (92, 72.88)


def test_a_trade_whose_charges_eat_the_t1_profit_is_refused(small_account):
    rm = stock_rm()
    s = make_signal(stop=99.5, t1=100.3, t2=100.5, t3=100.7)
    sized = rm.size_position(s, 100.0, max_value=18_000.0, costs=EQUITY_INTRADAY, now=MONDAY_10)
    # 180 shares: ₹54 at T1, ₹19 charges = 35%.
    assert sized.qty == 0
    assert sized.why_zero() == (
        "Charges too high: ₹19 round trip is 35% of the ₹54 profit at T1 (limit 25%)"
    )
    # T1 measured from the entry is what counts.
    ok = rm.size_position(s, 100.0, max_value=18_000.0, costs=EQUITY_INTRADAY,
                          target_1=100.75, now=MONDAY_10)
    assert ok.qty == 180                                 # ₹135 at T1: 14%


def test_the_charges_check_can_be_switched_off(small_account, monkeypatch):
    monkeypatch.setattr(settings, "MAX_CHARGES_SHARE", 0.0)
    s = make_signal(stop=99.5, t1=100.3, t2=100.5, t3=100.7)
    assert stock_rm().size_position(s, 100.0, max_value=18_000.0, costs=EQUITY_INTRADAY,
                                    now=MONDAY_10).qty == 180


def test_one_option_lot_must_cover_its_charges_too(small_account):
    rm = RiskManager()
    rm.symbol = "NSE:NIFTY50-INDEX"                      # ₹2,000 a day for options
    # 60-point stop x 0.5 x 65 = ₹1,950 + ₹59 charges > ₹2,000.
    sized = rm.one_option_lot(120.0, 65, 18_000.0, stop_distance=60.0, now=MONDAY_10,
                              costs=OPTIONS, t1_distance=90.0)
    assert sized.qty == 0
    assert sized.why_zero() == (
        "Position size 0: one lot of 65 risks ₹1,950 to the stop plus ₹59 charges, "
        "more than the ₹2,000 left before the daily loss limit (₹-2,000)"
    )
    # Without charges it fits.
    assert rm.one_option_lot(120.0, 65, 18_000.0, stop_distance=60.0, now=MONDAY_10).qty == 65
    # A 50-point stop: ₹1,625 + charges fits.
    ok = rm.one_option_lot(120.0, 65, 18_000.0, stop_distance=50.0, now=MONDAY_10,
                           costs=OPTIONS, t1_distance=75.0)
    assert ok.qty == 65


async def test_the_engine_counts_charges_when_they_are_booked(paper_bot, monkeypatch):
    monkeypatch.setattr(settings, "BOOK_CHARGES", True)
    await enter(paper_bot)
    assert paper_bot.active_trade.quantity == 92


async def test_the_engine_refuses_a_too_costly_trade(paper_bot, small_account, monkeypatch):
    monkeypatch.setattr(settings, "BOOK_CHARGES", True)
    paper_bot.risk_manager.symbol = "NSE:SBIN-EQ"
    reason = await enter(paper_bot, make_signal(stop=99.5, t1=100.3, t2=100.5, t3=100.7), price=100.0)
    assert reason == "Charges too high: ₹19 round trip is 35% of the ₹54 profit at T1 (limit 25%)"
    assert paper_bot.active_trade is None


async def test_the_backtest_skips_a_too_costly_trade(monkeypatch):
    monkeypatch.setattr(settings, "BOOK_CHARGES", True)
    config = exact()
    config.costs = FUTURES
    result = await simulate(Replay(path(24000, 24001), [decision(long_setup())]), Variant(), config)
    assert result.trades == [] and result.skipped == {"Charges too high": 1}
