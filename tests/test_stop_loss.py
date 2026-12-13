"""The stop-loss: under the nearest swing low (over the nearest swing high
for a short), 0.5-2 ATR from the close, with targets in multiples of the
trade's own risk; after T1 the stop moves to the entry, after T2 to T1.
ATR is Wilder's."""
import random
from datetime import datetime, timedelta

import pytest

import trade_rules
from config import Settings
from decision_engine import DecisionEngine, protective_swing, trade_levels
from models.candle import Candle
from models.enums import Direction, TradeStatus
from tests.test_trading_safety import (  # noqa: F401  (fixtures)
    T0,
    enter,
    live_bot,
    make_signal,
    make_trade,
    paper_bot,
)
from utils import indicators

BAR = datetime(2026, 10, 26, 4, 30)


def candle(close=1400.0, atr=5.0) -> Candle:
    """Scores LONG 60 (EMA stack, VWAP, RSI, MACD)."""
    return Candle(
        timestamp=BAR, open=close - 1, high=close + 1, low=close - 2, close=close, volume=0,
        ema_20=close - 5, ema_50=close - 10, ema_200=close - 50, vwap=close - 20,
        rsi=55, macd_hist=1.0, atr=atr, adx=30,
    )


def zone(kind, bottom, top):
    return {"kind": kind, "bottom": bottom, "top": top, "time": BAR.isoformat(), "swing_label": "HL"}


def analysis(zones=(), close=1400.0, atr=5.0):
    return {
        "candle": candle(close, atr), "patterns": [], "divergence": None, "fvg": None,
        "liquidity_sweep": None, "higher_timeframe_trend": Direction.WAIT,
        "market_structure": {
            "trend": "up", "trend_confirmed": True, "sequence": "up", "tradeable": True,
            "last_break": None, "last_high": None, "last_low": None,
            "zones": list(zones), "last_closed_time": BAR.isoformat(),
        },
    }


# ── Shipped settings ─────────────────────────────────────────────

def test_the_stop_rule_defaults():
    f = Settings.model_fields
    assert (f["STOP_BUFFER_ATR"].default, f["STOP_MIN_ATR"].default, f["STOP_MAX_ATR"].default) == (0.1, 0.5, 2.0)
    assert f["STOP_ATR"].default == 1.0
    assert (f["TARGET_1_R"].default, f["TARGET_2_R"].default, f["TARGET_3_R"].default) == (1.5, 2.5, 3.5)


# ── Wilder's ATR ─────────────────────────────────────────────────

def _wilder_atr(candles, n=14):
    """Wilder's book method, written independently."""
    trs = [
        max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
        for p, c in zip(candles, candles[1:])
    ]
    value = sum(trs[:n]) / n
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def _walk(count, seed=11):
    rng = random.Random(seed)
    price, out = 1400.0, []
    for i in range(count):
        o, c = price, price + rng.gauss(0, 4)
        out.append(Candle(timestamp=BAR + timedelta(minutes=15 * i), open=o,
                          high=max(o, c) + rng.random() * 3, low=min(o, c) - rng.random() * 3,
                          close=c, volume=0))
        price = c
    return out


def test_atr_is_wilders():
    candles = _walk(200)
    assert indicators.atr(candles) == pytest.approx(_wilder_atr(candles), abs=1e-9)
    assert indicators.atr(candles[:15]) == pytest.approx(_wilder_atr(candles[:15]), abs=1e-9)


def test_atr_needs_one_more_bar_than_its_period():
    assert indicators.atr(_walk(14)) is None


# ── Where the stop goes ──────────────────────────────────────────

def test_the_stop_goes_under_the_nearest_swing_low():
    # Swing low 1,393: stop 0.1 x 5 = 0.5 under it, risk 7.5, so the
    # targets are 1.5 / 2.5 / 3.5 x 7.5 above the close.
    levels = trade_levels(Direction.LONG, analysis([zone("support", 1393, 1395)]))
    assert (levels.stop, levels.target_1, levels.target_2, levels.target_3) == (
        1392.5, 1411.25, 1418.75, 1426.25,
    )
    assert levels.basis == (
        "Stop 1,392.50 (0.1 ATR below the swing low 1,393.00, risk 7.50); "
        "targets 1.5R / 2.5R / 3.5R."
    )


def test_a_swing_low_too_close_still_gets_half_an_atr_of_room():
    # Under 1,399 would be 1.5 from the close: noise. 0.5 ATR = 2.5 instead.
    levels = trade_levels(Direction.LONG, analysis([zone("support", 1399, 1399.5)]))
    assert (levels.stop, levels.target_1) == (1397.5, 1403.75)
    assert "0.5 ATR from the close, beyond the near swing low 1,399.00" in levels.basis


def test_a_swing_low_too_far_means_no_trade():
    # 1,389 - 0.5 = 1,388.5: 11.5 = 2.3 ATR from the close.
    reason = trade_levels(Direction.LONG, analysis([zone("support", 1389, 1391)]))
    assert reason == (
        "the nearest swing low 1,389.00 puts the stop 2.3 ATR (11.50) from the close, "
        "more than 2 ATR: risk too wide"
    )


def test_exactly_two_atr_is_still_allowed():
    # 1,390.5 - 0.5 = 1,390: exactly 2 ATR.
    assert trade_levels(Direction.LONG, analysis([zone("support", 1390.5, 1392)])).stop == 1390.0


def test_without_a_swing_low_below_the_stop_is_one_atr():
    levels = trade_levels(Direction.LONG, analysis([zone("resistance", 1405, 1407)]))
    assert (levels.stop, levels.target_1) == (1395.0, 1407.5)
    assert "no swing low below: 1 ATR from the close" in levels.basis
    # No structure at all: the same.
    bare = analysis()
    bare["market_structure"] = None
    assert trade_levels(Direction.LONG, bare).stop == 1395.0


def test_only_the_nearest_support_below_the_close_counts():
    zones = [
        zone("support", 1380, 1383),
        zone("support", 1394, 1396),      # nearest below
        zone("support", 1401, 1403),      # above the close: not protection
        zone("resistance", 1396, 1398),   # a long never uses resistance
    ]
    assert protective_swing(Direction.LONG, analysis(zones)["market_structure"], 1400.0) == 1394


def test_a_short_mirrors_it_over_the_swing_high():
    levels = trade_levels(Direction.SHORT, analysis([zone("resistance", 1405, 1407)]))
    assert (levels.stop, levels.target_1) == (1407.5, 1388.75)


def test_no_atr_means_no_levels():
    assert trade_levels(Direction.LONG, analysis(atr=None)) == "no ATR yet: stop and targets cannot be set"


# ── The signal ───────────────────────────────────────────────────

def test_a_signal_carries_the_stop_its_targets_and_why():
    s = DecisionEngine().evaluate(analysis([zone("support", 1393, 1395)]))
    assert s.direction == Direction.LONG
    assert (s.stop_loss, s.target_1, s.target_2, s.target_3, s.risk_reward) == (
        1392.5, 1411.25, 1418.75, 1426.25, 1.5,
    )
    assert s.reasoning.endswith(
        "Stop 1,392.50 (0.1 ATR below the swing low 1,393.00, risk 7.50); targets 1.5R / 2.5R / 3.5R."
    )


def test_a_too_wide_stop_waits_and_says_so():
    s = DecisionEngine().evaluate(analysis([zone("support", 1389, 1391)]))
    assert s.direction == Direction.WAIT
    assert s.reasoning.startswith("LONG 60, but the nearest swing low 1,389.00 puts the stop 2.3 ATR")


def test_every_trade_aims_for_one_and_a_half_times_its_risk():
    for bottom in (1390.5, 1392, 1394, 1396.5, 1398, 1399.5):
        s = DecisionEngine().evaluate(analysis([zone("support", bottom, bottom + 1)]))
        assert s.direction == Direction.LONG and s.risk_reward == 1.5, bottom


# ── Trailing: breakeven after T1, T1 after T2 ─────────────────────

def test_t2_moves_the_stop_to_t1():
    t = make_trade(status=TradeStatus.PARTIAL_1, stop_loss=800.0)
    action = trade_rules.next_exit(t, 830.0, T0)
    assert (action.reason, action.move_stop_to) == ("TARGET_2", 820.0)


def test_t2_never_lowers_a_stop():
    t = make_trade(status=TradeStatus.PARTIAL_1, stop_loss=825.0)
    assert trade_rules.next_exit(t, 830.0, T0).move_stop_to is None


async def test_a_paper_trade_keeps_t1_after_t2(paper_bot):
    await enter(paper_bot)  # LONG 100 at 800: stop 790, T1 820, T2 830, T3 840
    trade = paper_bot.active_trade
    await paper_bot._manage_trade(820.0, T0 + timedelta(minutes=5))
    assert trade.stop_loss == 800.0
    assert paper_bot.messages[-1].endswith("stop moved from 790.0 to 800.0 (breakeven)")
    await paper_bot._manage_trade(830.0, T0 + timedelta(minutes=6))
    assert (trade.status, trade.stop_loss) == (TradeStatus.PARTIAL_2, 820.0)
    assert paper_bot.messages[-1].endswith("stop moved from 800.0 to 820.0 (locks in T1)")
    # Back to T1: the last part leaves there, in profit, not at the entry.
    await paper_bot._manage_trade(820.0, T0 + timedelta(minutes=7))
    assert paper_bot.active_trade is None
    assert (trade.exit_reason, trade.exit_price) == ("STOP_LOSS", 820.0)
    assert trade.realized_pnl == 50 * 20 + 37 * 30 + 13 * 20


async def test_a_live_trade_moves_its_broker_stop_to_t1(live_bot):
    await enter(live_bot)
    trade = live_bot.active_trade
    await live_bot._manage_trade(820.0, T0 + timedelta(minutes=5))
    await live_bot._manage_trade(830.0, T0 + timedelta(minutes=6))
    assert trade.status == TradeStatus.PARTIAL_2
    order = live_bot.broker._orders[trade.sl_order_id]
    assert (order["stop_price"], order["qty"], trade.stop_loss) == (820.0, trade.remaining_qty, 820.0)
