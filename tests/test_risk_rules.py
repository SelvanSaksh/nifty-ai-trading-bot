"""Risk rules: targets never rounded under their R multiple, 2 losing trades
end the day, the account stop at 15% down (until reset), and the rupee stop
at 1.25x the loss planned at entry."""
from datetime import datetime, timedelta

import pytest

import trade_rules
from config import Settings, settings
from database import save_trade
from models.enums import Direction, SignalResult, TradeStatus
from risk_manager import RiskManager
from tests.test_index_options import CALL, option_bot, signal as option_signal  # noqa: F401
from tests.test_trading_safety import T0, enter, make_signal, make_trade, paper_bot  # noqa: F401
from utils.helpers import round_to_tick

MONDAY_10 = datetime(2026, 10, 26, 10, 0)  # IST


def test_the_risk_defaults():
    f = Settings.model_fields
    assert f["MAX_LOSSES_PER_DAY"].default == 2
    assert f["MAX_DRAWDOWN"].default == 0.15
    assert f["RUPEE_STOP_MULTIPLE"].default == 1.25


# ── Targets on the price step keep their R ────────────────────────

@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_rounding_never_puts_t1_under_its_r_multiple(direction):
    side = 1 if direction == Direction.LONG else -1
    for close in [c / 100 for c in range(10000, 10100)]:
        for r in [x / 100 for x in range(30, 200, 7)]:
            stop = round_to_tick(close - side * r)
            t1, t2, t3 = trade_rules.targets_from(direction, close, stop)
            risk = abs(close - stop)
            assert abs(t1 - close) >= settings.TARGET_1_R * risk - 1e-9
            assert abs(t3 - close) >= settings.TARGET_3_R * risk - 1e-9
            # ...and no further than one price step past it.
            assert abs(t1 - close) < settings.TARGET_1_R * risk + 0.05


def test_a_small_stop_signal_passes_the_minimum_reward():
    # Close 100.03, stop 99.48 (0.55): 1.5R = 0.825. Rounded to the
    # nearest step T1 was 100.85 (R 1.49: rejected); now 100.90.
    t1, _, _ = trade_rules.targets_from(Direction.LONG, 100.03, 99.48)
    assert t1 == 100.9
    assert round((t1 - 100.03) / 0.55, 2) >= settings.MIN_RISK_REWARD


def test_tick_away():
    assert trade_rules.tick_away(100.01, 1) == 100.05
    assert trade_rules.tick_away(100.01, -1) == 100.0
    assert trade_rules.tick_away(100.05, 1) == 100.05


# ── Losing trades per day ─────────────────────────────────────────

@pytest.fixture()
def rules_on(monkeypatch):
    monkeypatch.setattr(settings, "MAX_LOSSES_PER_DAY", 2)
    monkeypatch.setattr(settings, "MAX_DRAWDOWN", 0.15)
    monkeypatch.setattr(settings, "RUPEE_STOP_MULTIPLE", 1.25)
    monkeypatch.setattr(settings, "CAPITAL", 18_000.0)


def closed(pnl):
    return make_trade(status=TradeStatus.CLOSED, remaining_qty=0, realized_pnl=pnl,
                      result=SignalResult.WIN if pnl > 0 else SignalResult.LOSS)


async def test_two_losing_trades_end_the_day(rules_on):
    rm = RiskManager()
    rm.update_after_trade(closed(-50.0), now=MONDAY_10)
    rm.update_after_trade(closed(+80.0), now=MONDAY_10)   # a win does not wipe the count
    assert (await rm.can_trade(MONDAY_10))[0] is True
    rm.update_after_trade(closed(-50.0), now=MONDAY_10)
    allowed, reason = await rm.can_trade(MONDAY_10 + timedelta(hours=2))
    assert (allowed, reason) == (False, "2 losing trades today (limit 2): no more trades until tomorrow")
    # Tomorrow starts clean.
    assert (await rm.can_trade(MONDAY_10 + timedelta(days=1)))[0] is True
    assert rm.losses_today == 0


async def test_the_loss_count_survives_a_restart(rules_on):
    rm = RiskManager()
    rm.update_after_trade(closed(-50.0), now=MONDAY_10)
    rm.update_after_trade(closed(-50.0), now=MONDAY_10)
    again = RiskManager()
    again._apply_state(rm.to_state())
    assert again.losses_today == 2
    assert (await again.can_trade(MONDAY_10))[0] is False


# ── Account stop ──────────────────────────────────────────────────

async def test_the_account_stop_holds_at_15_percent_down(rules_on):
    rm = RiskManager()
    rm.balance = 15_301.0
    assert (await rm.can_trade(MONDAY_10))[0] is True
    rm.balance = 15_300.0                                 # ₹2,700 = 15% of 18,000
    allowed, reason = await rm.can_trade(MONDAY_10)
    assert (allowed, reason) == (False, (
        "Account stop: balance ₹15,300 is 15% below ₹18,000 (limit 15%); no new trades "
        "until it is reset (POST /api/risk/drawdown/reset)"
    ))
    # Reset: measured from ₹15,300 from now on (stops again at ₹13,005).
    assert rm.reset_drawdown() == 15_300.0
    assert (await rm.can_trade(MONDAY_10))[0] is True
    rm.balance = 13_005.0
    assert (await rm.can_trade(MONDAY_10))[0] is False


async def test_closed_trades_move_the_balance(rules_on):
    rm = RiskManager()
    rm.balance = 16_000.0
    rm.update_after_trade(closed(-700.0), now=MONDAY_10)
    assert rm.balance == 15_300.0
    assert (await rm.can_trade(MONDAY_10))[0] is False


def test_the_reset_survives_a_restart(rules_on):
    rm = RiskManager()
    rm.balance = 15_000.0
    rm.reset_drawdown()
    again = RiskManager()
    again._apply_state(rm.to_state())
    assert again.drawdown_base == 15_000.0


async def test_no_balance_no_account_stop(rules_on):
    assert (await RiskManager().can_trade(MONDAY_10))[0] is True


async def test_the_engine_reads_the_balance_from_the_history(paper_bot, rules_on):
    await save_trade(make_trade(id="A", status=TradeStatus.CLOSED, remaining_qty=0, realized_pnl=-2800.0))
    assert await paper_bot.refresh_balance() == 15_200.0
    allowed, reason = await paper_bot.risk_manager.can_trade(MONDAY_10)
    assert not allowed and reason.startswith("Account stop: balance ₹15,200 is 16% below ₹18,000")
    result = await paper_bot.reset_drawdown()
    assert result == {"balance": 15_200.0, "drawdown_base": 15_200.0}
    assert (await paper_bot.risk_manager.can_trade(MONDAY_10))[0] is True


def test_the_reset_endpoint(client, monkeypatch):
    monkeypatch.setattr(settings, "MAX_DRAWDOWN", 0.15)
    body = client.post("/api/risk/drawdown/reset").json()
    assert body["drawdown_base"] == settings.CAPITAL
    status = client.get("/api/risk/status").json()
    assert (status["drawdown_base"], status["max_drawdown"]) == (settings.CAPITAL, 0.15)
    assert (status["losses_today"], status["max_losses_per_day"]) == (0, settings.MAX_LOSSES_PER_DAY)


def test_the_reset_needs_the_admin_key(db_path):
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app) as anonymous:
        assert anonymous.post("/api/risk/drawdown/reset").status_code in (401, 403)


# ── Rupee stop ────────────────────────────────────────────────────

def test_the_rupee_stop_fires_at_125_percent_of_the_plan(rules_on):
    t = make_trade(planned_risk=1000.0)                   # 100 at 800
    assert not trade_rules.rupee_stop_hit(t, 787.51)      # ₹1,249
    assert trade_rules.rupee_stop_hit(t, 787.5)           # ₹1,250
    # What is still open counts pro rata: half left, ₹625 of loss.
    half = make_trade(planned_risk=1000.0, remaining_qty=50)
    assert trade_rules.rupee_stop_hit(half, 787.5)
    assert not trade_rules.rupee_stop_hit(half, 787.6)


def test_no_plan_no_rupee_stop(rules_on, monkeypatch):
    assert not trade_rules.rupee_stop_hit(make_trade(), 1.0)
    monkeypatch.setattr(settings, "RUPEE_STOP_MULTIPLE", 0.0)
    assert not trade_rules.rupee_stop_hit(make_trade(planned_risk=10.0), 1.0)


async def test_the_planned_loss_is_recorded_at_entry(paper_bot, rules_on):
    await enter(paper_bot)
    trade = paper_bot.active_trade
    assert trade.planned_risk == 10.0 * trade.quantity


async def test_the_price_stop_comes_first_for_a_stock(paper_bot, rules_on):
    await enter(paper_bot)
    trade = paper_bot.active_trade
    await paper_bot._manage_trade(780.0, T0 + timedelta(minutes=5))   # gapped past both
    assert trade.exit_reason == "STOP_LOSS"


async def test_a_collapsing_premium_closes_the_option_trade(option_bot, rules_on, monkeypatch):
    monkeypatch.setattr(settings, "CAPITAL", 500_000.0)
    await option_bot._enter_trade(option_signal(), 51012.0)
    trade = option_bot.active_trade
    # Delta 1 in this fixture: 150 points x 30 = ₹4,500 planned; 1.25x =
    # ₹5,625 = 187.50 a unit, so the call at 113.00 or less.
    assert (trade.entry_price, trade.planned_risk) == (300.5, 4500.0)
    option_bot.is_running = True
    option_bot.broker.quotes[CALL] = {"ltp": 114.0, "bid": 113.5, "ask": 114.5}
    await option_bot._on_tick({"symbol": CALL, "ltp": 114.0})
    assert option_bot.active_trade is trade               # the index never reached its stop
    option_bot.broker.quotes[CALL] = {"ltp": 112.0, "bid": 111.5, "ask": 112.5}
    await option_bot._on_tick({"symbol": CALL, "ltp": 112.0})
    assert option_bot.active_trade is None
    assert (trade.exit_reason, trade.exit_price) == ("RUPEE_STOP", 111.5)
    option_bot.is_running = False
