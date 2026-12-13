"""Index options on an ₹18,000 budget: Nifty 50 and Bank Nifty are traded
by buying one lot of their at-the-money call (paper), the expected loss at
the index stop is delta 0.5 of the move, and option trading has its own
loss limits (₹2,000 a day, ₹5,000 a week)."""
import calendar
from datetime import datetime, timedelta

import pytest

from config import Settings, settings
from features.option_contracts import OPTION_UNDERLYINGS, OptionBook, trades_options
from models.enums import Direction
from models.signal import Signal
from risk_manager import RiskManager, option_unit_risk
from tests.test_trading_safety import T0, FakeBroker

NIFTY = "NSE:NIFTY50-INDEX"
BANKNIFTY = "NSE:NIFTYBANK-INDEX"

# Weekly Nifty expiries (Tuesdays, 15:40 IST = 10:10 UTC) around Monday
# 26 Oct 2026, the engine clock below.
OCT_27 = datetime(2026, 10, 27, 10, 10)   # tomorrow: too close (2-day minimum)
NOV_03 = datetime(2026, 11, 3, 10, 10)
NOV_10 = datetime(2026, 11, 10, 10, 10)
CALL = "NSE:NIFTY26N0324000CE"


def nifty_row(expiry, strike, kind="CE"):
    """One NSE_FO.csv row of a Nifty index option, in the file's layout."""
    epoch = calendar.timegm(expiry.timetuple())
    symbol = CALL if (expiry, strike, kind) == (NOV_03, 24000, "CE") else (
        f"NSE:NIFTY{expiry:%y%m%d}{strike}{kind}"
    )
    return (
        f"1011261229350{strike % 100:02d},NIFTY {expiry:%d %b %y} {strike} {kind},"
        f"14,65,0.05,,0915-1530|1815-1915:,2026-10-23,{epoch},{symbol},"
        f"10,11,35000,NIFTY,26000,{float(strike)},{kind},101000000026000,None,0,0.0"
    )


def master_text():
    rows = [
        nifty_row(expiry, strike, kind)
        for expiry in (OCT_27, NOV_03, NOV_10)
        for strike in (23950, 24000, 24050)
        for kind in ("CE", "PE")
    ]
    return "\n".join(rows) + "\n"


def signal(stop=23970.0, t1=24045.0, t2=24075.0, t3=24105.0):
    """A LONG at 24,010 with a 40-point index stop."""
    return Signal(
        timestamp=T0, direction=Direction.LONG, score=70, confidence=0.7,
        reasoning="test", stop_loss=stop, target_1=t1, target_2=t2, target_3=t3,
        risk_reward=1.5,
    )


class OptionBroker(FakeBroker):
    def __init__(self):
        super().__init__()
        self.quotes = {CALL: {"ltp": 150.0, "bid": 149.5, "ask": 150.5}}
        self.subscribed = []

    async def get_quote(self, symbol):
        return self.quotes.get(symbol)

    async def subscribe_ticks(self, symbols):
        self.subscribed.append(list(symbols))


@pytest.fixture()
async def nifty_bot(db_path, monkeypatch, tmp_path):
    """The shipped option settings, ₹18,000, trading Nifty 50 on paper."""
    import bot as bot_module
    from bot import NiftyBot
    from database import init_db

    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return T0 + timedelta(minutes=5)  # 10:05 IST, Monday 26 Oct 2026

    monkeypatch.setattr(bot_module, "datetime", Clock)
    monkeypatch.setattr(settings, "PAPER_TRADING", True)
    monkeypatch.setattr(settings, "CAPITAL", 18_000.0)
    await init_db()

    async def fetch():
        return master_text()

    engine = NiftyBot()
    engine.broker = OptionBroker()
    engine.option_book = OptionBook(fetch, tmp_path / "NSE_FO.csv")
    engine.symbol = NIFTY
    engine.symbol_name = "Nifty 50"
    engine.is_running = True
    engine.messages = []

    async def _send(message):
        engine.messages.append(message)

    engine.notifier.send = _send
    return engine


# ── Shipped settings ─────────────────────────────────────────────

def test_the_option_budget_defaults():
    fields = Settings.model_fields
    assert fields["CAPITAL"].default == 18_000.0
    assert fields["OPTION_PAPER_ONE_LOT"].default is True
    assert fields["OPTION_DELTA"].default == 0.5
    assert fields["OPTION_DAILY_LOSS_LIMIT"].default == 2_000.0
    assert fields["OPTION_WEEKLY_LOSS_LIMIT"].default == 5_000.0


def test_nifty_and_bank_nifty_are_traded_with_options():
    assert OPTION_UNDERLYINGS == {NIFTY: "NIFTY", BANKNIFTY: "BANKNIFTY"}
    assert trades_options(NIFTY) and trades_options(BANKNIFTY)
    assert not trades_options("NSE:FINNIFTY-INDEX") and not trades_options("NSE:RELIANCE-EQ")


# ── Expected loss: delta 0.5, never more than the premium ─────────

def test_the_unit_loss_is_half_the_index_move_capped_at_the_premium():
    assert option_unit_risk(150.0, 40.0) == 20.0
    assert option_unit_risk(150.0, -40.0) == 20.0
    assert option_unit_risk(15.0, 40.0) == 15.0   # cannot lose more than paid
    assert option_unit_risk(0.0, 40.0) == 0.0


# ── Loss limits follow the trading symbol ─────────────────────────

def test_option_limits_apply_only_while_an_option_index_is_traded(monkeypatch):
    monkeypatch.setattr(settings, "CAPITAL", 18_000.0)
    rm = RiskManager()
    rm.symbol = "NSE:RELIANCE-EQ"
    assert (rm.daily_loss_limit, rm.weekly_loss_limit) == (-450.0, -900.0)
    rm.symbol = NIFTY
    assert (rm.daily_loss_limit, rm.weekly_loss_limit) == (-2_000.0, -5_000.0)
    rm.symbol = BANKNIFTY
    assert rm.daily_loss_limit == -2_000.0


async def test_the_engine_tells_the_risk_manager_every_switch(nifty_bot):
    assert nifty_bot.risk_manager.daily_loss_limit == -2_000.0
    nifty_bot.symbol = "NSE:RELIANCE-EQ"
    assert nifty_bot.risk_manager.symbol == "NSE:RELIANCE-EQ"
    assert nifty_bot.risk_manager.daily_loss_limit == -450.0


async def test_the_option_daily_limit_stops_new_trades(nifty_bot):
    rm = nifty_bot.risk_manager
    rm.day, rm.week = "2026-10-26", "2026-W44"
    rm.daily_pnl = rm.weekly_pnl = -1_999.0
    ok, _ = await rm.can_trade(datetime(2026, 10, 26, 11, 0))
    assert ok
    rm.daily_pnl = rm.weekly_pnl = -2_000.0
    ok, reason = await rm.can_trade(datetime(2026, 10, 26, 11, 0))
    assert not ok and reason == "Daily loss limit hit: ₹-2,000.00 (limit: ₹-2,000.00)"


# ── Nifty 50: one weekly call lot ─────────────────────────────────

async def test_a_nifty_signal_buys_one_lot_of_the_weekly_atm_call(nifty_bot):
    assert await nifty_bot._enter_trade(signal(), 24010.0) is None
    trade = nifty_bot.active_trade
    # Tomorrow's expiry is too close; the next Tuesday's 24,000 call is ATM.
    assert (trade.option_symbol, trade.option_strike, trade.option_expiry) == (CALL, 24000.0, NOV_03)
    # One lot of 65 at the ask: ₹9,782.50 of the ₹18,000.
    assert (trade.quantity, trade.lot_size, trade.entry_price) == (65, 65, 150.5)
    # Stop and targets stay Nifty index levels.
    assert (trade.underlying_entry_price, trade.stop_loss, trade.target_1) == (24010.0, 23970.0, 24045.0)
    assert "(1 lot, fixed paper size)" in nifty_bot.messages[-1]


async def test_a_nifty_lot_dearer_than_the_budget_is_skipped(nifty_bot):
    # 280 x 65 = 18,200: more than ₹18,000 can pay for.
    nifty_bot.broker.quotes[CALL] = {"ltp": 279.5, "bid": 279.0, "ask": 280.0}
    reason = await nifty_bot._enter_trade(signal(), 24010.0)
    assert reason == (
        "NIFTY 03 Nov 2026 24000 CE (lot 65) at ₹280.00: Position size 0: one lot of 65 "
        "costs ₹18,200, more than the ₹18,000 position limit"
    )
    assert nifty_bot.active_trade is None


async def test_a_nifty_lot_whose_stop_would_lose_over_the_day_limit_is_skipped(nifty_bot):
    # 0.5 x 70 points x 65 = 2,275 expected at the stop, over ₹2,000.
    reason = await nifty_bot._enter_trade(signal(stop=23940.0), 24010.0)
    assert reason.endswith(
        "Position size 0: one lot of 65 risks ₹2,275 to the stop, more than the ₹2,000 left "
        "before the daily loss limit (₹-2,000) (expected loss per unit: 0.5 x the "
        "70.00-point index stop, at most the premium)"
    )
    assert nifty_bot.active_trade is None


async def test_nifty_options_are_paper_only(nifty_bot, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_TRADING", False)
    reason = await nifty_bot._enter_trade(signal(), 24010.0)
    assert reason.startswith("Nifty 50 options are paper-traded only")
    assert nifty_bot.broker.calls == []


async def test_a_bearish_nifty_signal_buys_nothing(nifty_bot):
    short = signal(stop=24050.0, t1=23975.0, t2=23945.0, t3=23915.0)
    short.direction = Direction.SHORT
    reason = await nifty_bot._enter_trade(short, 24010.0)
    assert reason == "Nifty 50 is traded with call options only: SHORT signals are not traded"
    assert nifty_bot.active_trade is None
