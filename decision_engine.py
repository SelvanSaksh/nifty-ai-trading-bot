from dataclasses import dataclass
from typing import Any, Dict, Optional, Union
from datetime import datetime
from models.signal import Signal
from models.enums import Direction
from config import settings
import trade_rules
from utils.helpers import round_to_tick

# Names exactly as utils.patterns.detect_candlestick_patterns reports them.
BULLISH_PATTERNS = ("hammer", "engulfing_bullish", "morning_star", "piercing_pattern")
BEARISH_PATTERNS = ("shooting_star", "engulfing_bearish", "evening_star", "dark_cloud_cover")
# Detected but not scored (the backtest's `patterns` command tries them).
UNSCORED_BULLISH = ("harami_bullish", "three_white_soldiers")
UNSCORED_BEARISH = ("harami_bearish", "three_black_crows")

class DecisionEngine:
    """
    Pure-Python rules-based scoring engine.
    Scores LONG and SHORT independently on ~100-point scale.
    """
    
    def __init__(self, sideways_filter: Optional[bool] = None, sr_filter: Optional[bool] = None,
                 bullish_patterns=BULLISH_PATTERNS, bearish_patterns=BEARISH_PATTERNS):
        self.min_threshold = settings.MIN_SCORE_THRESHOLD
        # The patterns that score (the backtest compares other sets).
        self.bullish_patterns = tuple(bullish_patterns)
        self.bearish_patterns = tuple(bearish_patterns)
        # None: follow settings.SIDEWAYS_FILTER / SR_FILTER at every evaluate
        # (the backtest passes them explicitly to compare variants).
        self.sideways_filter = sideways_filter
        self.sr_filter = sr_filter
    
    def evaluate(self, analysis: Dict[str, Any]) -> Signal:
        """Score both directions and return the winning signal."""
        candle = analysis["candle"]
        ht_filter = analysis["higher_timeframe_trend"]
        
        long_score = self._score_long(analysis)
        short_score = self._score_short(analysis)
        
        # Determine direction
        if long_score > short_score and long_score >= self.min_threshold:
            direction = Direction.LONG
            score = long_score
        elif short_score > long_score and short_score >= self.min_threshold:
            direction = Direction.SHORT
            score = short_score
        elif long_score == short_score and long_score >= self.min_threshold:
            return self._wait_signal(
                candle, reason=f"Long and short tie at {long_score}: no clear direction"
            )
        else:
            return self._wait_signal(
                candle,
                reason=(
                    f"Score below threshold: long {long_score}, short {short_score}, "
                    f"needs {self.min_threshold}"
                ),
            )
        
        # Higher timeframe veto
        if ht_filter != Direction.WAIT and ht_filter != direction:
            return self._wait_signal(
                candle, 
                reason=f"HT filter veto: {ht_filter.value} trend, signal was {direction.value}"
            )
        
        # Stop below the nearest swing low (above the nearest swing high for
        # a short), targets in multiples of that risk (trade_levels).
        levels = trade_levels(direction, analysis)
        if isinstance(levels, str):
            return self._wait_signal(candle, reason=f"{direction.value} {score}, but {levels}")
        chasing = chase_reason(direction, candle)
        if chasing is not None:
            return self._wait_signal(candle, reason=f"{direction.value} {score}, but {chasing}")
        stop_loss, target_1, target_2, target_3 = (
            levels.stop, levels.target_1, levels.target_2, levels.target_3,
        )
        risk = abs(candle.close - stop_loss)
        reward = abs(target_1 - candle.close)
        risk_reward = reward / risk if risk > 0 else 0
        
        blocked = self.filter_reason(direction, analysis, target_1)
        if blocked is not None:
            return self._wait_signal(candle, reason=f"{direction.value} {score}, but {blocked}")

        confidence = score / 100.0
        
        reasoning = f"{self._build_reasoning(direction, score, analysis)} {levels.basis}"
        
        return Signal(
            # Naive UTC, like every time the API serves (the chart places
            # its signal markers by it).
            timestamp=datetime.utcnow(),
            price=candle.close,
            direction=direction,
            score=score,
            confidence=confidence,
            reasoning=reasoning,
            trend_score=long_score if direction == Direction.LONG else short_score,
            stop_loss=stop_loss,
            target_1=target_1,
            target_2=target_2,
            target_3=target_3,
            risk_reward=round(risk_reward, 2),
            target_cap=levels.cap,
            tick_size=_tick(analysis),
            ht_filter_passed=True
        )
    
    # ── Entry filters ─────────────────────────────────────────────

    def filter_reason(
        self, direction: Direction, analysis: Dict[str, Any], target_1: float
    ) -> Optional[str]:
        """Why a ``direction`` setup that scored enough is still not traded
        (sideways market, support / resistance before T1), or None."""
        sideways = settings.SIDEWAYS_FILTER if self.sideways_filter is None else self.sideways_filter
        sr = settings.SR_FILTER if self.sr_filter is None else self.sr_filter
        if sideways:
            reason = sideways_reason(analysis)
            if reason is not None:
                return reason
        if sr:
            return sr_reason(direction, analysis, target_1)
        return None

    def _score_long(self, analysis: Dict[str, Any]) -> int:
        """Score LONG setup (max ~100 points)."""
        candle = analysis["candle"]
        patterns = analysis.get("patterns") or []
        score = 0
        
        # Trend alignment (max 25)
        if candle.ema_20 and candle.ema_50 and candle.ema_200:
            if candle.ema_20 > candle.ema_50 > candle.ema_200:
                score += 25  # Strong uptrend
            elif candle.ema_20 > candle.ema_50:
                score += 15
            elif candle.close > candle.ema_200:
                score += 5
        
        # VWAP position (max 10)
        if candle.vwap and candle.close > candle.vwap:
            score += 10
        
        # RSI momentum (max 15)
        if candle.rsi:
            if 50 <= candle.rsi <= 65:
                score += 15  # Ideal momentum zone
            elif 40 <= candle.rsi < 50:
                score += 8
            elif candle.rsi >= 70:
                score -= 10  # Penalize overbought
        
        # MACD (max 10)
        if candle.macd_hist and candle.macd_hist > 0:
            score += 10
        
        # Volume: no score. A flat +5 used to be added to every signal; a
        # real volume rule has to earn its place in a backtest first.

        # Candlestick patterns (max 15)
        for p in patterns:
            if p in self.bullish_patterns:
                score += 15
                break
        
        # Advanced signals (max 15)
        if analysis.get("divergence") == "bullish_divergence":
            score += 8
        if (analysis.get("fvg") or {}).get("type") == "bullish":
            score += 4
        if analysis.get("liquidity_sweep") == "sweep_low":
            score += 3
        
        return max(0, score)
    
    def _score_short(self, analysis: Dict[str, Any]) -> int:
        """Score SHORT setup (mirror of LONG)."""
        candle = analysis["candle"]
        patterns = analysis.get("patterns") or []
        score = 0
        
        # Trend alignment (max 25)
        if candle.ema_20 and candle.ema_50 and candle.ema_200:
            if candle.ema_20 < candle.ema_50 < candle.ema_200:
                score += 25
            elif candle.ema_20 < candle.ema_50:
                score += 15
            elif candle.close < candle.ema_200:
                score += 5
        
        # VWAP (max 10)
        if candle.vwap and candle.close < candle.vwap:
            score += 10
        
        # RSI (max 15)
        if candle.rsi:
            if 35 <= candle.rsi <= 50:
                score += 15
            elif 50 < candle.rsi <= 60:
                score += 8
            elif candle.rsi <= 30:
                score -= 10
        
        # MACD (max 10)
        if candle.macd_hist and candle.macd_hist < 0:
            score += 10
        
        # Volume: no score (see _score_long).

        # Patterns (max 15)
        for p in patterns:
            if p in self.bearish_patterns:
                score += 15
                break
        
        # Advanced signals (max 15)
        if analysis.get("divergence") == "bearish_divergence":
            score += 8
        if (analysis.get("fvg") or {}).get("type") == "bearish":
            score += 4
        if analysis.get("liquidity_sweep") == "sweep_high":
            score += 3
        
        return max(0, score)
    
    def _wait_signal(self, candle, reason: str = "Score below threshold") -> Signal:
        return Signal(
            timestamp=datetime.utcnow(),
            price=candle.close,
            direction=Direction.WAIT,
            score=0,
            confidence=0.0,
            reasoning=reason,
            stop_loss=candle.close,
            target_1=candle.close,
            target_2=candle.close,
            target_3=candle.close,
            risk_reward=0.0
        )
    
    def _build_reasoning(self, direction: Direction, score: int, analysis: Dict) -> str:
        candle = analysis["candle"]
        patterns = analysis.get("patterns") or []
        ht_filter = analysis.get("higher_timeframe_trend")
        rsi = f"{candle.rsi:.1f}" if candle.rsi is not None else "n/a"
        emas = "/".join(
            f"{v:.1f}" if v is not None else "n/a"
            for v in (candle.ema_20, candle.ema_50, candle.ema_200)
        )
        return (
            f"{direction.value} signal scored {score}/100. "
            f"Price: {candle.close}, RSI: {rsi}, "
            f"EMA20/50/200: {emas}. "
            f"Patterns: {', '.join(str(p) for p in patterns) or 'none'}. "
            f"HT filter: {ht_filter.value if ht_filter else 'n/a'}."
        )

def sideways_reason(analysis: Dict[str, Any]) -> Optional[str]:
    """Why the market counts as sideways (not traded), or None.

    Sideways = the 15m market structure has no confirmed trend (swings mixed,
    or a change of character not yet confirmed), or ADX(14) on the decision
    candle is below SIDEWAYS_ADX_MIN. Missing data counts as sideways: the
    filter never assumes a trend it cannot see.
    """
    structure = analysis.get("market_structure")
    if not structure:
        return "market structure unknown: sideways filter cannot check the trend"
    if not structure.get("tradeable"):
        trend = structure.get("trend") or "none"
        if trend != "none" and not structure.get("trend_confirmed"):
            state = f"{trend} trend not confirmed yet (after a change of character)"
        else:
            state = f"no trend (swings {structure.get('sequence') or 'none'})"
        return f"sideways market: 15m structure has {state}"
    adx = analysis["candle"].adx
    if adx is None:
        return "ADX not available yet: sideways filter cannot check trend strength"
    if adx < settings.SIDEWAYS_ADX_MIN:
        return f"sideways market: ADX {adx:.1f} below {settings.SIDEWAYS_ADX_MIN:g} (no trend strength)"
    return None


def sr_reason(direction: Direction, analysis: Dict[str, Any], target_1: float) -> Optional[str]:
    """Why a support / resistance zone blocks the trade before target 1, or None.

    LONG: the nearest active resistance zone above the close. Its lower edge
    (the body side) is where sellers start; if that is below T1, or the
    close is already inside the zone, the trade is not taken. SHORT mirrors
    it with support. No zone in the way (e.g. at a new high) passes.
    """
    structure = analysis.get("market_structure")
    if not structure or structure.get("zones") is None:
        return "support / resistance zones unknown: S/R filter cannot check the path to T1"
    close = analysis["candle"].close
    if direction == Direction.LONG:
        zones = [z for z in structure["zones"] if z["kind"] == "resistance" and z["top"] >= close]
        if not zones:
            return None
        zone = min(zones, key=lambda z: z["bottom"])
        edge = zone["bottom"]
        if edge <= close:
            return (
                f"the close {close:,.2f} is inside the resistance zone "
                f"{zone['bottom']:,.2f}-{zone['top']:,.2f}"
            )
        if edge < target_1:
            return (
                f"resistance {zone['bottom']:,.2f}-{zone['top']:,.2f} is {edge - close:,.2f} above "
                f"the close, before T1 {target_1:,.2f} ({target_1 - close:,.2f} away)"
            )
        return None
    zones = [z for z in structure["zones"] if z["kind"] == "support" and z["bottom"] <= close]
    if not zones:
        return None
    zone = max(zones, key=lambda z: z["top"])
    edge = zone["top"]
    if edge >= close:
        return (
            f"the close {close:,.2f} is inside the support zone "
            f"{zone['bottom']:,.2f}-{zone['top']:,.2f}"
        )
    if edge > target_1:
        return (
            f"support {zone['bottom']:,.2f}-{zone['top']:,.2f} is {close - edge:,.2f} below "
            f"the close, before T1 {target_1:,.2f} ({close - target_1:,.2f} away)"
        )
    return None


# ── No chasing ────────────────────────────────────────────────────

def chase_reason(direction: Direction, candle) -> Optional[str]:
    """Why buying (selling) at this candle's close would chase a spike, or
    None: the close is over CHASE_MAX_EMA20_ATR x ATR beyond EMA 20 on the
    trade's side, or the candle's range is over CHASE_MAX_CANDLE_ATR x ATR.
    Needs ATR; without EMA 20 only the candle's range is checked."""
    atr = candle.atr
    if not atr or atr <= 0:
        return None
    side = 1 if direction == Direction.LONG else -1
    if candle.ema_20 is not None:
        stretch = side * (candle.close - candle.ema_20) / atr
        if stretch > settings.CHASE_MAX_EMA20_ATR:
            where = "above" if direction == Direction.LONG else "below"
            return (
                f"the close {candle.close:,.2f} is {stretch:.1f} ATR {where} EMA 20 "
                f"{candle.ema_20:,.2f} (more than {settings.CHASE_MAX_EMA20_ATR:g}): "
                "too stretched to chase"
            )
    size = (candle.high - candle.low) / atr
    if size > settings.CHASE_MAX_CANDLE_ATR:
        return (
            f"the signal candle is {size:.1f} ATR long ({candle.high - candle.low:,.2f}, more "
            f"than {settings.CHASE_MAX_CANDLE_ATR:g}): a spike, too late to chase"
        )
    return None


# ── Stop-loss and targets ─────────────────────────────────────────

@dataclass(frozen=True)
class TradeLevels:
    stop: float
    target_1: float
    target_2: float
    target_3: float
    basis: str  # how the stop and targets were placed, for the reasoning
    cap: Optional[float] = None  # what T2/T3 are held to (Signal.target_cap)


def protective_swing(direction: Direction, structure: Optional[Dict[str, Any]], close: float) -> Optional[float]:
    """The swing low a LONG's stop goes under: the low (wick) of the
    nearest active support zone below ``close``. A SHORT's: the high of the
    nearest resistance zone above it. None when there is none (or no
    structure)."""
    zones = (structure or {}).get("zones") or []
    if direction == Direction.LONG:
        lows = [z["bottom"] for z in zones if z["kind"] == "support" and z["bottom"] < close]
        return max(lows) if lows else None
    highs = [z["top"] for z in zones if z["kind"] == "resistance" and z["top"] > close]
    return min(highs) if highs else None


def trade_levels(direction: Direction, analysis: Dict[str, Any]) -> Union[TradeLevels, str]:
    """Stop and targets of a ``direction`` trade entered at the decision
    candle's close, or why there are none.

    LONG (a SHORT mirrors it):
    * stop STOP_BUFFER_ATR x ATR under the nearest swing low below the
      close, but at least STOP_MIN_ATR x ATR from the close;
    * a swing low that would put the stop more than STOP_MAX_ATR x ATR away
      means the risk is too wide: no levels, no trade;
    * no swing low below: STOP_ATR x ATR;
    * targets TARGET_n_R x the risk (close to stop) above the close; T2 and
      T3 held TARGET_CAP_BUFFER_ATR x ATR under the nearest resistance zone,
      never under T1 (trade_rules.targets_from).
    Levels are on the price step.
    """
    candle = analysis["candle"]
    atr = candle.atr
    if not atr or atr <= 0:
        return "no ATR yet: stop and targets cannot be set"
    close = candle.close
    side = 1 if direction == Direction.LONG else -1
    swing_word = "swing low" if direction == Direction.LONG else "swing high"
    under = "below" if direction == Direction.LONG else "above"
    swing = protective_swing(direction, analysis.get("market_structure"), close)
    if swing is None:
        stop = close - side * settings.STOP_ATR * atr
        basis = f"no {swing_word} {under}: {settings.STOP_ATR:g} ATR from the close"
    else:
        stop = swing - side * settings.STOP_BUFFER_ATR * atr
        distance = abs(close - stop)
        if distance > settings.STOP_MAX_ATR * atr:
            return (
                f"the nearest {swing_word} {swing:,.2f} puts the stop {distance / atr:.1f} ATR "
                f"({distance:,.2f}) from the close, more than {settings.STOP_MAX_ATR:g} ATR: "
                "risk too wide"
            )
        if distance < settings.STOP_MIN_ATR * atr:
            stop = close - side * settings.STOP_MIN_ATR * atr
            basis = (
                f"{settings.STOP_MIN_ATR:g} ATR from the close, beyond the near "
                f"{swing_word} {swing:,.2f}"
            )
        else:
            basis = f"{settings.STOP_BUFFER_ATR:g} ATR {under} the {swing_word} {swing:,.2f}"
    tick = _tick(analysis)
    stop = round_to_tick(stop, tick)
    risk = abs(close - stop)
    barrier = nearest_barrier(direction, analysis.get("market_structure"), close)
    cap = None
    if barrier is not None:
        cap = round_to_tick(barrier - side * settings.TARGET_CAP_BUFFER_ATR * atr, tick)
    full = trade_rules.targets_from(direction, close, stop, tick=tick)
    targets = trade_rules.targets_from(direction, close, stop, cap, tick)
    if targets == full:
        cap = None  # nothing in the way of T3
        how = f"{settings.TARGET_1_R:g}R / {settings.TARGET_2_R:g}R / {settings.TARGET_3_R:g}R"
    else:
        level = "resistance" if direction == Direction.LONG else "support"
        how = (
            f"{settings.TARGET_1_R:g}R, then held {under_word(direction)} the {level} "
            f"{barrier:,.2f} ({targets[1]:,.2f} / {targets[2]:,.2f})"
        )
    return TradeLevels(
        stop, *targets,
        basis=f"Stop {stop:,.2f} ({basis}, risk {risk:,.2f}); targets {how}.",
        cap=cap,
    )


def _tick(analysis: Dict[str, Any]) -> float:
    """The analysed instrument's price step (``tick_size``, set by the
    engine from instrument_book), 0.05 when not given."""
    return analysis.get("tick_size") or 0.05


def under_word(direction: Direction) -> str:
    """Where a target is held relative to the level in its way."""
    return "below" if direction == Direction.LONG else "above"


def nearest_barrier(direction: Direction, structure: Optional[Dict[str, Any]], close: float) -> Optional[float]:
    """Where the move of a ``direction`` trade is likely to stall: the near
    (body) edge of the nearest resistance zone above ``close`` for a LONG,
    of the nearest support zone below it for a SHORT. None when there is
    none (or no structure)."""
    zones = (structure or {}).get("zones") or []
    if direction == Direction.LONG:
        edges = [z["bottom"] for z in zones if z["kind"] == "resistance" and z["top"] >= close]
        return min(edges) if edges else None
    edges = [z["top"] for z in zones if z["kind"] == "support" and z["bottom"] <= close]
    return max(edges) if edges else None
