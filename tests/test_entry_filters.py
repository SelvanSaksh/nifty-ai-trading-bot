"""Entry filters: no trade in a sideways market (structure / ADX) and none
into a support or resistance zone before target 1. Standard ADX."""
import random
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from analyzer import Analyzer
from backtest.replay import DecisionPoint, Replay, Tick
from backtest.costs import NONE, Slippage
from backtest.simulator import Settings as SimSettings
from backtest.simulator import Variant, simulate
from bot import NiftyBot
from config import Settings, settings
from database import get_recent_decisions, init_db
from decision_engine import DecisionEngine, sideways_reason, sr_reason
from models.candle import Candle
from models.enums import Direction
from utils import indicators

BAR = datetime(2026, 10, 26, 4, 30)  # 10:00 IST, naive UTC
CLOSE_TICK = BAR + timedelta(minutes=15)


@pytest.fixture()
def filters_on(monkeypatch):
    monkeypatch.setattr(settings, "SIDEWAYS_FILTER", True)
    monkeypatch.setattr(settings, "SR_FILTER", True)
    monkeypatch.setattr(settings, "SIDEWAYS_ADX_MIN", 20.0)


def setup_candle(adx=30.0, close=24005.0) -> Candle:
    """Scores LONG 60 (EMA stack 25, VWAP 10, RSI 15, MACD 10); ATR 10, so
    T1 is 15 above the close."""
    return Candle(
        timestamp=BAR, open=close - 5, high=close + 5, low=close - 15, close=close,
        volume=0, ema_20=23990, ema_50=23980, ema_200=23900, vwap=23950,
        rsi=55, macd_hist=1.5, atr=10, adx=adx,
    )


def structure(tradeable=True, trend="up", confirmed=True, sequence="up", zones=()):
    return {
        "trend": trend, "trend_confirmed": confirmed, "sequence": sequence,
        "tradeable": tradeable, "last_break": None, "last_high": None, "last_low": None,
        "zones": [dict(z) for z in zones], "last_closed_time": BAR.isoformat(),
    }


def zone(kind, bottom, top):
    return {"kind": kind, "bottom": bottom, "top": top, "time": BAR.isoformat(), "swing_label": "HH"}


def analysis(candle=None, market_structure="default"):
    if market_structure == "default":
        market_structure = structure()
    return {
        "candle": candle or setup_candle(), "patterns": [], "divergence": None,
        "fvg": None, "liquidity_sweep": None, "higher_timeframe_trend": Direction.WAIT,
        "market_structure": market_structure,
    }


# ── Shipped defaults ──────────────────────────────────────────────

def test_the_filters_ship_on():
    fields = Settings.model_fields
    assert fields["SIDEWAYS_FILTER"].default is True
    assert fields["SR_FILTER"].default is True
    assert fields["SIDEWAYS_ADX_MIN"].default == 20.0


def test_docker_compose_passes_the_switches_through():
    compose = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert "- SIDEWAYS_FILTER=${SIDEWAYS_FILTER:-true}" in compose
    assert "- SIDEWAYS_ADX_MIN=${SIDEWAYS_ADX_MIN:-20}" in compose
    assert "- SR_FILTER=${SR_FILTER:-true}" in compose


# ── ADX ───────────────────────────────────────────────────────────

def _wilder_adx(candles, n=14):
    """Wilder's book method (running sums), written independently."""
    tr, pdm, mdm = [], [], []
    for prev, c in zip(candles, candles[1:]):
        tr.append(max(c.high - c.low, abs(c.high - prev.close), abs(c.low - prev.close)))
        up, down = c.high - prev.high, prev.low - c.low
        pdm.append(up if up > down and up > 0 else 0.0)
        mdm.append(down if down > up and down > 0 else 0.0)

    def dx(t, p, m):
        pdi, mdi = 100 * p / t, 100 * m / t
        return 100 * abs(pdi - mdi) / (pdi + mdi)

    t, p, m = sum(tr[:n]), sum(pdm[:n]), sum(mdm[:n])
    dxs = [dx(t, p, m)]
    for i in range(n, len(tr)):
        t, p, m = t - t / n + tr[i], p - p / n + pdm[i], m - m / n + mdm[i]
        dxs.append(dx(t, p, m))
    value = sum(dxs[:n]) / n
    for x in dxs[n:]:
        value = (value * (n - 1) + x) / n
    return value


def _walk(count, seed=7, drift=0.0):
    rng = random.Random(seed)
    price, out = 1400.0, []
    for i in range(count):
        o = price
        c = o + rng.gauss(drift, 3)
        h, l = max(o, c) + rng.random() * 2, min(o, c) - rng.random() * 2
        out.append(Candle(timestamp=BAR + timedelta(minutes=15 * i), open=o, high=h, low=l, close=c, volume=0))
        price = c
    return out


def test_adx_is_wilders():
    candles = _walk(300)
    assert indicators.adx(candles) == pytest.approx(_wilder_adx(candles), abs=1e-9)
    # Exactly 2 x period candles is the first value.
    assert indicators.adx(candles[:28]) == pytest.approx(_wilder_adx(candles[:28]), abs=1e-9)


def test_adx_needs_two_periods():
    assert indicators.adx(_walk(27)) is None


def test_adx_reads_trend_strength():
    assert indicators.adx(_walk(200, drift=4.0)) > 40   # steady climb
    assert indicators.adx(_walk(200, drift=0.0)) < 25   # random chop


# ── Sideways ──────────────────────────────────────────────────────

def test_a_trending_market_passes():
    assert sideways_reason(analysis()) is None


def test_mixed_swings_are_sideways():
    a = analysis(market_structure=structure(tradeable=False, trend="none", confirmed=False, sequence="mixed"))
    assert sideways_reason(a) == "sideways market: 15m structure has no trend (swings mixed)"


def test_an_unconfirmed_change_of_character_is_not_traded():
    a = analysis(market_structure=structure(tradeable=False, trend="up", confirmed=False, sequence="mixed"))
    assert sideways_reason(a) == (
        "sideways market: 15m structure has up trend not confirmed yet (after a change of character)"
    )


def test_a_weak_adx_is_sideways(filters_on):
    assert sideways_reason(analysis(setup_candle(adx=14.24))) == (
        "sideways market: ADX 14.2 below 20 (no trend strength)"
    )
    assert sideways_reason(analysis(setup_candle(adx=20.0))) is None


def test_missing_data_is_never_taken_for_a_trend():
    assert "market structure unknown" in sideways_reason(analysis(market_structure=None))
    assert "ADX not available yet" in sideways_reason(analysis(setup_candle(adx=None)))


# ── Support / resistance ──────────────────────────────────────────

def test_resistance_before_t1_blocks_a_long():
    a = analysis(market_structure=structure(zones=[zone("resistance", 24012, 24018)]))
    assert sr_reason(Direction.LONG, a, 24020.0) == (
        "resistance 24,012.00-24,018.00 is 7.00 above the close, before T1 24,020.00 (15.00 away)"
    )


def test_resistance_beyond_t1_passes():
    a = analysis(market_structure=structure(zones=[zone("resistance", 24020, 24030)]))
    assert sr_reason(Direction.LONG, a, 24020.0) is None


def test_a_close_inside_resistance_is_blocked():
    a = analysis(market_structure=structure(zones=[zone("resistance", 24000, 24010)]))
    assert sr_reason(Direction.LONG, a, 24020.0) == (
        "the close 24,005.00 is inside the resistance zone 24,000.00-24,010.00"
    )


def test_the_nearest_resistance_counts_and_support_is_ignored_for_a_long():
    a = analysis(market_structure=structure(zones=[
        zone("resistance", 24100, 24110), zone("resistance", 24010, 24015), zone("support", 23990, 23995),
    ]))
    assert sr_reason(Direction.LONG, a, 24020.0).startswith("resistance 24,010.00-24,015.00")


def test_no_zone_overhead_passes():
    a = analysis(market_structure=structure(zones=[zone("support", 23990, 23995)]))
    assert sr_reason(Direction.LONG, a, 24020.0) is None


def test_unknown_zones_block():
    assert "zones unknown" in sr_reason(Direction.LONG, analysis(market_structure=None), 24020.0)


def test_support_before_t1_blocks_a_short():
    a = analysis(market_structure=structure(zones=[zone("support", 23992, 23998)]))
    assert sr_reason(Direction.SHORT, a, 23990.0) == (
        "support 23,992.00-23,998.00 is 7.00 below the close, before T1 23,990.00 (15.00 away)"
    )


# ── The decision ──────────────────────────────────────────────────

def test_a_filtered_setup_waits_with_its_score_and_reason(filters_on):
    signal = DecisionEngine().evaluate(analysis(setup_candle(adx=12.0)))
    assert signal.direction == Direction.WAIT
    assert signal.reasoning == "LONG 60, but sideways market: ADX 12.0 below 20 (no trend strength)"


def test_a_clean_setup_is_traded(filters_on):
    signal = DecisionEngine().evaluate(analysis())
    assert (signal.direction, signal.score, signal.target_1) == (Direction.LONG, 60, 24020.0)


def test_the_switches_turn_the_filters_off(filters_on, monkeypatch):
    sideways = analysis(setup_candle(adx=12.0))
    assert DecisionEngine(sideways_filter=False).evaluate(sideways).direction == Direction.LONG
    monkeypatch.setattr(settings, "SIDEWAYS_FILTER", False)
    assert DecisionEngine().evaluate(sideways).direction == Direction.LONG
    blocked = analysis(market_structure=structure(zones=[zone("resistance", 24010, 24015)]))
    assert DecisionEngine().evaluate(blocked).direction == Direction.WAIT
    assert DecisionEngine(sr_filter=False).evaluate(blocked).direction == Direction.LONG


# ── Where the structure comes from ────────────────────────────────

async def test_the_analyzer_reads_structure_through_the_closed_candle_only():
    # A backtest replays the past, so the wall clock cannot tell the closed
    # candle from the one-tick bar after it; the structure must stop at the
    # closed one.
    candles = _walk(60)
    analyzer = Analyzer()
    analyzer.candles_15m = candles + [Candle(
        timestamp=candles[-1].timestamp + timedelta(minutes=15),
        open=9999, high=9999, low=9999, close=9999, volume=0,
    )]

    async def offline():
        return {}

    analyzer._get_market_context = offline
    result = (await analyzer.analyze(candles[-1]))["market_structure"]
    assert result["last_closed_time"] == candles[-1].timestamp.isoformat()
    assert isinstance(result["zones"], list)
    assert {"tradeable", "trend", "trend_confirmed", "sequence"} <= result.keys()


@pytest.fixture()
async def bot(db_path, filters_on):
    await init_db()
    engine = NiftyBot()
    engine.is_running = True
    engine.broadcasts = []
    engine.entered = []

    async def capture(data):
        engine.broadcasts.append(data)

    async def allow(*_args, **_kwargs):
        return True, "OK"

    async def own_analysis(c):
        return analysis(c)  # the live buffer's structure: trending, no zones

    async def enter(signal, _price):
        engine.entered.append(signal)
        return None

    engine._broadcast = capture
    engine.risk_manager.can_trade = allow
    engine.analyzer.analyze = own_analysis
    engine._enter_trade = enter
    yield engine
    engine.is_running = False


def chart_structure(last_closed: datetime):
    s = structure(zones=[zone("resistance", 24010, 24015)])
    return {
        "error": None, "summary": {k: v for k, v in s.items() if k not in ("zones", "last_closed_time")},
        "zones": s["zones"], "last_closed_time": last_closed.isoformat(),
    }


async def test_the_chart_structure_is_used_when_it_includes_the_candle(bot):
    async def shared(*_args, **_kwargs):
        return chart_structure(BAR)

    bot.get_structure = shared
    await bot._on_candle_close(setup_candle())
    [d] = await get_recent_decisions()
    assert d["outcome"] == "WAIT"
    assert d["reason"].startswith("LONG 60, but resistance 24,010.00-24,015.00")
    assert bot.entered == []


async def test_a_chart_structure_behind_the_candle_is_not_used(bot):
    async def stale(*_args, **_kwargs):
        return chart_structure(BAR - timedelta(minutes=15))

    bot.get_structure = stale
    await bot._on_candle_close(setup_candle())
    [d] = await get_recent_decisions()
    assert d["outcome"] == "ENTERED"
    assert len(bot.entered) == 1


# ── Backtest ──────────────────────────────────────────────────────

async def test_the_backtest_applies_the_filters_and_can_switch_them_off(filters_on):
    point = DecisionPoint(0, setup_candle(adx=12.0), analysis(setup_candle(adx=12.0)))
    ticks = [Tick(CLOSE_TICK + timedelta(seconds=15 * i), p) for i, p in enumerate((24005, 24006))]
    config = SimSettings(symbol="NSE:NIFTY50-INDEX", capital=100_000, lot_size=1,
                         costs=NONE, slippage=Slippage(0))
    rep = Replay(ticks, [point])

    assert (await simulate(rep, Variant(), config)).trades == []
    assert (await simulate(rep, Variant.without("sr"), config)).trades == []
    assert len((await simulate(rep, Variant.without("sideways"), config)).trades) == 1
    assert len((await simulate(rep, Variant.without_filters(), config)).trades) == 1
