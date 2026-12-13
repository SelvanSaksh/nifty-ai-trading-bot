"""Every closed decision candle records exactly one decision, with its reason."""
from datetime import datetime, timedelta, timezone

import pytest

import trade_rules
from bot import NiftyBot
from config import settings
from database import get_recent_decisions, init_db, save_decision
from models.candle import Candle
from models.enums import Direction
from models.signal import Signal

CANDLE_TIME = datetime(2026, 10, 26, 4, 30)  # 10:00 IST, naive UTC


def candle() -> Candle:
    return Candle(
        timestamp=CANDLE_TIME, open=24000, high=24010, low=23990, close=24005,
        volume=0, ema_20=23990, ema_50=23980, ema_200=23900, vwap=23950,
        rsi=55, macd_hist=1.5, atr=10,
    )


def signal(direction=Direction.LONG, score=80, rr=2.0, reasoning="test") -> Signal:
    return Signal(
        timestamp=datetime.now(), direction=direction, score=score, confidence=score / 100,
        reasoning=reasoning, stop_loss=23980, target_1=24025, target_2=24035,
        target_3=24045, risk_reward=rr,
    )


@pytest.fixture()
async def bot(db_path):
    await init_db()
    engine = NiftyBot()
    engine.is_running = True
    engine.broadcasts = []

    async def capture(data):
        engine.broadcasts.append(data)

    async def allow(*_args, **_kwargs):
        return True, "OK"

    async def analysis(c):
        return {"candle": c, "patterns": [], "divergence": None, "fvg": None,
                "liquidity_sweep": None, "higher_timeframe_trend": Direction.WAIT}

    async def no_structure(*_args, **_kwargs):
        return {"error": "offline"}

    engine._broadcast = capture
    engine.risk_manager.can_trade = allow
    engine.analyzer.analyze = analysis
    engine.get_structure = no_structure
    yield engine
    engine.is_running = False


def decisions_broadcast(engine):
    return [m["decision"] for m in engine.broadcasts if m["type"] == "decision"]


async def test_a_blocked_cycle_records_the_gate_reason(bot):
    async def blocked(*_args, **_kwargs):
        return False, "News blackout: RBI hikes repo rate..."

    bot.risk_manager.can_trade = blocked
    await bot._on_candle_close(candle())

    [d] = await get_recent_decisions()
    assert d["outcome"] == "BLOCKED"
    assert d["reason"] == "News blackout: RBI hikes repo rate..."
    assert d["direction"] is None and d["score"] is None
    # Scored anyway: what the gate held back (LONG 60, SHORT 8).
    assert (d["long_score"], d["short_score"]) == (60, 8)
    assert d["candle_time"] == CANDLE_TIME.isoformat()
    assert d["symbol"] == settings.TRADING_SYMBOL and d["timeframe"] == "15m"
    assert d["price"] == 24005
    assert decisions_broadcast(bot) == [d]
    # The existing message is still sent.
    assert any(m["type"] == "skip" for m in bot.broadcasts)


async def test_no_setup_records_both_scores(bot):
    # The real engine: this candle scores LONG 60 (trend 25, VWAP 10, RSI 15,
    # MACD 10) and SHORT 8 (RSI 55 is in its 50-60 band); a threshold of 70
    # makes it a WAIT.
    bot.decision_engine.min_threshold = 70
    await bot._on_candle_close(candle())

    [d] = await get_recent_decisions()
    assert d["outcome"] == "WAIT"
    assert d["reason"] == "Score below threshold: long 60, short 8, needs 70"
    assert (d["direction"], d["score"]) == ("WAIT", 0)
    assert (d["long_score"], d["short_score"]) == (60, 8)


async def test_a_rejected_signal_records_the_validation_reason(bot):
    bot.decision_engine.evaluate = lambda _a: signal(rr=1.0)
    await bot._on_candle_close(candle())

    [d] = await get_recent_decisions()
    assert d["outcome"] == "REJECTED"
    assert d["reason"] == f"R:R 1.00 below minimum {settings.MIN_RISK_REWARD}"
    assert (d["direction"], d["score"]) == ("LONG", 80)


async def test_a_signal_that_could_not_be_entered(bot):
    bot.decision_engine.evaluate = lambda _a: signal()

    async def size_zero(*_args):
        return "Position size 0: one lot would risk more than the per-trade limit"

    bot._enter_trade = size_zero
    await bot._on_candle_close(candle())

    [d] = await get_recent_decisions()
    assert d["outcome"] == "NOT_ENTERED"
    assert d["reason"].startswith("Position size 0")


async def test_a_short_signal_on_an_equity_is_recorded_not_traded(bot):
    # Long only: a bearish setup is shown on the timeline, never sold short.
    bot.decision_engine.evaluate = lambda _a: signal(direction=Direction.SHORT)
    await bot._on_candle_close(candle())

    [d] = await get_recent_decisions()
    assert d["outcome"] == "NOT_ENTERED"
    assert d["reason"] == (
        f"{bot.symbol_name} is traded long only: a SHORT signal would sell it short, "
        "so it is not traded"
    )
    assert (d["direction"], d["score"]) == ("SHORT", 80)
    assert bot.active_trade is None


async def test_an_entered_trade(bot):
    bot.decision_engine.evaluate = lambda _a: signal(direction=Direction.SHORT)

    async def entered(*_args):
        return None

    bot._enter_trade = entered
    await bot._on_candle_close(candle())

    [d] = await get_recent_decisions()
    assert d["outcome"] == "ENTERED"
    assert d["reason"] == "SHORT trade opened"
    assert d["direction"] == "SHORT"
    # Entered cycles never send the "wait" message.
    assert not any(m["type"] == "wait" for m in bot.broadcasts)


async def test_unknown_outcomes_are_refused(db_path):
    await init_db()
    with pytest.raises(ValueError):
        await save_decision({"candle_time": "x", "recorded_at": "x", "symbol": "S",
                             "timeframe": "15m", "outcome": "MAYBE"})


def test_api_lists_decisions_newest_first(client):
    import asyncio

    async def add(minute, outcome):
        await save_decision({
            "candle_time": datetime(2026, 10, 26, 4, minute).isoformat(),
            "recorded_at": datetime(2026, 10, 26, 4, minute).isoformat(),
            "symbol": "NSE:NIFTY50-INDEX", "timeframe": "15m",
            "outcome": outcome, "reason": outcome.lower(),
        })

    for minute, outcome in ((0, "BLOCKED"), (15, "WAIT"), (30, "REJECTED")):
        asyncio.run(add(minute, outcome))

    body = client.get("/api/decisions").json()
    assert [d["outcome"] for d in body["decisions"]] == ["REJECTED", "WAIT", "BLOCKED"]
    assert [d["outcome"] for d in client.get("/api/decisions?limit=1").json()["decisions"]] == ["REJECTED"]
    # Out-of-range limits are clamped, not refused.
    assert len(client.get("/api/decisions?limit=0").json()["decisions"]) == 1
    assert len(client.get("/api/decisions?limit=999").json()["decisions"]) == 3


# ── Stale candles ─────────────────────────────────────────────────
# A bar is only seen to close when the first tick of a later bar arrives.
# After a gap (overnight, a weekend, a token that expired) the last bar
# before it closes hours or days late: it must never be traded at its old
# close. Seen live: Friday 04 Dec's 15:15 IST bar was scored on Monday
# 07 Dec at 10:55 IST, when the first tick after the login arrived.

FRIDAY_LAST_BAR = datetime(2026, 12, 4, 9, 45)    # 15:15 IST, naive UTC
MONDAY_FIRST_TICK = datetime(2026, 12, 7, 5, 25, 43)  # 10:55:43 IST


def friday_candle() -> Candle:
    c = candle()
    c.timestamp = FRIDAY_LAST_BAR
    return c


async def test_a_candle_closed_after_a_gap_is_recorded_but_not_traded(bot):
    bot.decision_engine.evaluate = lambda _a: signal()
    entries, gate = [], []

    async def enter(*args):
        entries.append(args)
        return None

    async def gate_open(*_args, **_kwargs):
        gate.append(True)
        return True, "OK"

    bot._enter_trade = enter
    bot.risk_manager.can_trade = gate_open
    await bot._on_candle_close(friday_candle(), closed_at=MONDAY_FIRST_TICK)

    assert entries == []
    assert gate == []  # not even asked: nothing may be traded
    [d] = await get_recent_decisions()
    assert d["outcome"] == "BLOCKED"
    assert d["reason"] == (
        "Stale candle: the 04 Dec 15:15 IST bar closed 2d 19h 25m after it ended "
        "(the first tick after a gap), so its price is out of date; not traded"
    )
    assert d["candle_time"] == FRIDAY_LAST_BAR.isoformat()
    # Scored anyway, like any blocked candle.
    assert (d["long_score"], d["short_score"]) == (60, 8)
    assert any(m["type"] == "skip" and m["reason"] == d["reason"] for m in bot.broadcasts)


async def test_a_candle_closed_on_time_is_traded(bot):
    bot.decision_engine.evaluate = lambda _a: signal()
    entries = []

    async def enter(*args):
        entries.append(args)
        return None

    bot._enter_trade = enter
    # 10:15 IST: the next bar's first tick, 3 seconds after the bar ended.
    await bot._on_candle_close(candle(), closed_at=datetime(2026, 10, 26, 4, 45, 3))

    assert len(entries) == 1
    [d] = await get_recent_decisions()
    assert d["outcome"] == "ENTERED"


def test_the_close_may_be_up_to_two_minutes_late():
    c = candle()  # 04:30-04:45 UTC
    ended = datetime(2026, 10, 26, 4, 45)
    assert trade_rules.stale_close_reason(c, None) is None
    assert trade_rules.stale_close_reason(c, ended + timedelta(minutes=2)) is None
    reason = trade_rules.stale_close_reason(c, ended + timedelta(minutes=2, seconds=1))
    assert reason.startswith("Stale candle: the 26 Oct 10:00 IST bar closed 2m after it ended")
    late = trade_rules.stale_close_reason(c, ended + timedelta(hours=1, minutes=5))
    assert "closed 1h 5m after" in late


async def test_monday_first_tick_does_not_trade_fridays_last_bar(bot):
    """The whole path, from the feed's ticks (as normalize_tick shapes them)."""
    bot.decision_engine.evaluate = lambda _a: signal()
    entries = []

    async def enter(*args):
        entries.append(args)
        return None

    bot._enter_trade = enter

    def tick(at: datetime, price: float, volume: int) -> dict:
        epoch = int(at.replace(tzinfo=timezone.utc).timestamp())
        return {"symbol": settings.TRADING_SYMBOL, "ltp": price, "v": volume,
                "open": 0.0, "high": 0.0, "low": 0.0, "prev_close": 0.0,
                "ch": None, "chp": None, "type": "sf", "exch_time": epoch}

    # Friday 15:16 and 15:29 IST, inside the last 15m bar.
    await bot._on_tick(tick(datetime(2026, 12, 4, 9, 46), 24000.0, 1_000))
    await bot._on_tick(tick(datetime(2026, 12, 4, 9, 59), 24010.0, 1_500))
    assert await get_recent_decisions() == []
    # Monday 09:16 IST: received now, days after that bar ended.
    await bot._on_tick(tick(datetime(2026, 12, 7, 3, 46), 24100.0, 200))

    assert entries == []
    [d] = await get_recent_decisions()
    assert d["outcome"] == "BLOCKED"
    assert d["candle_time"] == FRIDAY_LAST_BAR.isoformat()
    assert d["reason"].startswith("Stale candle: the 04 Dec 15:15 IST bar closed ")
    assert d["price"] == 24010.0
