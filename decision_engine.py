from typing import Any, Dict, Optional
from datetime import datetime
from models.signal import Signal
from models.enums import Direction
from config import settings

# Names exactly as utils.patterns.detect_candlestick_patterns reports them.
BULLISH_PATTERNS = ("hammer", "engulfing_bullish", "morning_star", "piercing_pattern")
BEARISH_PATTERNS = ("shooting_star", "engulfing_bearish", "evening_star", "dark_cloud_cover")

class DecisionEngine:
    """
    Pure-Python rules-based scoring engine.
    Scores LONG and SHORT independently on ~100-point scale.
    """
    
    def __init__(self, sideways_filter: Optional[bool] = None, sr_filter: Optional[bool] = None):
        self.min_threshold = settings.MIN_SCORE_THRESHOLD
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
        
        # Stop and targets: ATR multiples from the close the trade is sized
        # at. No ATR yet (too little history) means no levels, so no trade.
        atr = candle.atr
        if not atr or atr <= 0:
            return self._wait_signal(
                candle, reason=f"{direction.value} {score}, but no ATR yet: stop and targets cannot be set"
            )
        side = 1 if direction == Direction.LONG else -1
        stop_loss = candle.close - side * settings.STOP_ATR * atr
        target_1 = candle.close + side * settings.TARGET_1_ATR * atr
        target_2 = candle.close + side * settings.TARGET_2_ATR * atr
        target_3 = candle.close + side * settings.TARGET_3_ATR * atr
        
        risk = abs(candle.close - stop_loss)
        reward = abs(target_1 - candle.close)
        risk_reward = reward / risk if risk > 0 else 0
        
        blocked = self.filter_reason(direction, analysis, target_1)
        if blocked is not None:
            return self._wait_signal(candle, reason=f"{direction.value} {score}, but {blocked}")

        confidence = score / 100.0
        
        reasoning = self._build_reasoning(direction, score, analysis)
        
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
            stop_loss=round(stop_loss, 2),
            target_1=round(target_1, 2),
            target_2=round(target_2, 2),
            target_3=round(target_3, 2),
            risk_reward=round(risk_reward, 2),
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
            if p in BULLISH_PATTERNS:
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
            if p in BEARISH_PATTERNS:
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
