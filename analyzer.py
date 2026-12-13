from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime

from models.candle import Candle
from models.enums import Direction
from utils import indicators
from utils.helpers import session_bar_start, timeframe_label
from utils.patterns import detect_candlestick_patterns
from utils.market_structure import analyze_structure
from features.options import options_analyzer
from features.news import news_monitor

#: Calendar days of 15m and 1h history the engine and the scanner analyze.
#: An EMA starts from an SMA seed that fades by (1 - 2/(n+1)) per bar: 89
#: days are ~1,500 15m bars (EMA 200 then depends on its seed by under 0.01%)
#: and ~430 1h bars (EMA 50 by far less). It used to be 200 bars, which an
#: EMA 200 cannot settle on. 89 days fit one Fyers history request (<= 100).
WARMUP_DAYS = 89
#: Timeframes the decision reads (EMA 20/50/200 and RSI on 15m, EMA 20/50 on 1h).
WARMUP_TIMEFRAMES = ("15m", "1h")


class Analyzer:
    """Computes the full analytical picture for each closed candle."""
    
    def __init__(self):
        self.candles_5m: List[Candle] = []
        self.candles_15m: List[Candle] = []
        self.candles_1h: List[Candle] = []
    
    def add_tick(self, price: float, volume: int, timestamp: datetime) -> Optional[Candle]:
        """
        Process incoming tick, build candles for all timeframes.

        ``volume`` is the quantity traded by this tick (not the feed's
        cumulative day volume - the engine converts that before calling).

        A bar's own boundary can never be observed as "closed" from a tick
        that falls inside it — a tick timestamp is always floored to the bar
        that contains it, so ``timestamp < bar_start + timeframe`` by
        construction. The close is only observable one tick later, on the
        first tick that belongs to the *next* bar: that is when
        ``_get_or_create_candle_for_tf`` opens a new bar and hands back the
        just-sealed previous one.

        Only a closed **15m** candle is returned: 15m is the primary decision
        timeframe (``config.PRIMARY_TIMEFRAME``) that the decision engine's
        ATR-based stop/target sizing is calibrated for, 1h is the higher-
        timeframe veto filter, and 5m exists purely so the UI can chart a
        5-minute view. 5m/1h candles are still finalized (indicators computed
        and available for their own chart/history) — they just never trigger
        a trading decision cycle themselves.
        """
        closed_candle = None

        # Build 5m candle
        candle_5m, sealed_5m = self._get_or_create_candle_for_tf(timestamp, price, volume, 5, self.candles_5m)
        candle_5m.high = max(candle_5m.high, price)
        candle_5m.low = min(candle_5m.low, price)
        candle_5m.close = price
        candle_5m.volume += volume
        if sealed_5m is not None:
            self._finalize_candle(sealed_5m, self.candles_5m[:-1])

        # Build 15m candle
        candle_15m, sealed_15m = self._get_or_create_candle_for_tf(timestamp, price, volume, 15, self.candles_15m)
        candle_15m.high = max(candle_15m.high, price)
        candle_15m.low = min(candle_15m.low, price)
        candle_15m.close = price
        candle_15m.volume += volume
        if sealed_15m is not None:
            self._finalize_candle(sealed_15m, self.candles_15m[:-1])
            closed_candle = sealed_15m

        # Build 1h candle
        candle_1h, sealed_1h = self._get_or_create_candle_for_tf(timestamp, price, volume, 60, self.candles_1h)
        candle_1h.high = max(candle_1h.high, price)
        candle_1h.low = min(candle_1h.low, price)
        candle_1h.close = price
        candle_1h.volume += volume
        if sealed_1h is not None:
            self._finalize_candle(sealed_1h, self.candles_1h[:-1])

        return closed_candle

    def _get_or_create_candle_for_tf(
        self, ts: datetime, price: float, volume: int, minutes: int, candles: List[Candle]
    ) -> Tuple[Candle, Optional[Candle]]:
        """Returns ``(active_candle, sealed_previous_candle_or_None)``."""
        # Session-anchored, like the history the buffers are seeded with.
        aligned_ts = session_bar_start(ts, minutes)
        if not candles or aligned_ts > candles[-1].timestamp:
            sealed = candles[-1] if candles else None
            candle = Candle(
                timestamp=aligned_ts,
                open=price, high=price, low=price, close=price, volume=volume,
                timeframe=timeframe_label(minutes)
            )
            candles.append(candle)
            return candle, sealed
        return candles[-1], None

    def _finalize_candle(self, candle: Candle, series: List[Candle]):
        """Compute all indicators when candle closes, from its own timeframe's series."""
        closes = [c.close for c in series]

        # Basic indicators
        candle.rsi = indicators.rsi(closes)
        candle.ema_20 = indicators.ema(closes, 20)
        candle.ema_50 = indicators.ema(closes, 50)
        candle.ema_200 = indicators.ema(closes, 200)
        candle.macd, candle.macd_signal, candle.macd_hist = indicators.macd(closes)
        candle.atr = indicators.atr(series)
        candle.vwap = indicators.vwap(series)
        candle.adx = indicators.adx(series)
        candle.bb_upper, candle.bb_lower = indicators.bollinger_bands(closes)
    
    def _series_through(self, candle: Candle) -> List[Candle]:
        """15m candles up to and including ``candle``.

        A bar closes on the first tick of the next one, so when ``analyze``
        runs the newest 15m candle is that one-tick bar. Patterns and the
        advanced detectors read the *last* candle of their series, which must
        be the closed one (a one-tick bar has no body or range at all).
        """
        for i in range(len(self.candles_15m) - 1, -1, -1):
            if self.candles_15m[i] is candle:
                return self.candles_15m[: i + 1]
        return self.candles_15m

    async def analyze(self, candle: Candle) -> Dict[str, Any]:
        """Return complete analysis for decision engine."""
        series = self._series_through(candle)
        closes = [c.close for c in series]
        patterns = detect_candlestick_patterns(series)
        
        # Advanced signals
        divergence = self._detect_rsi_divergence(series)
        fvg = self._detect_fair_value_gap(series)
        liquidity_sweep = self._detect_liquidity_sweep(series)
        order_block = self._detect_order_block(series)
        
        # Market context
        market_context = await self._get_market_context()

        # HH/HL/LH/LL structure and S/R zones of the closed 15m candles up to
        # this one; "tradeable" is False in a ranging (mixed) market. It used
        # to filter by the wall clock, which in a backtest kept the one-tick
        # bar still forming. The sideways and S/R filters read it.
        market_structure = analyze_structure(series).decision_summary()
        
        return {
            "candle": candle,
            "closes": closes,
            "patterns": patterns,
            "divergence": divergence,
            "fvg": fvg,
            "liquidity_sweep": liquidity_sweep,
            "order_block": order_block,
            "market_context": market_context,
            "market_structure": market_structure,
            "higher_timeframe_trend": self._higher_timeframe_filter()
        }
    
    def _detect_rsi_divergence(self, series: Optional[List[Candle]] = None) -> Optional[str]:
        """Bullish/bearish RSI divergence."""
        candles = self.candles_15m if series is None else series
        if len(candles) < 20:
            return None
        
        # Simplified: check last 5 candles for price/RSI divergence
        recent = candles[-5:]
        price_making_lower_lows = all(recent[i].low < recent[i-1].low for i in range(1, len(recent)))
        rsi_values = [c.rsi for c in recent if c.rsi is not None]
        
        # The mirror image: higher highs in price on falling RSI. The SHORT
        # score reads "bearish_divergence", which used to be never produced.
        price_making_higher_highs = all(recent[i].high > recent[i-1].high for i in range(1, len(recent)))

        if len(rsi_values) >= 5:
            rsi_making_higher_lows = all(rsi_values[i] > rsi_values[i-1] for i in range(1, len(rsi_values)))
            if price_making_lower_lows and rsi_making_higher_lows:
                return "bullish_divergence"
            rsi_making_lower_highs = all(rsi_values[i] < rsi_values[i-1] for i in range(1, len(rsi_values)))
            if price_making_higher_highs and rsi_making_lower_highs:
                return "bearish_divergence"

        return None
    
    def _detect_fair_value_gap(self, series: Optional[List[Candle]] = None) -> Optional[Dict]:
        """Detect Fair Value Gap (FVG) in recent candles."""
        candles = self.candles_15m if series is None else series
        if len(candles) < 3:
            return None
        
        c1, _mid, c3 = candles[-3], candles[-2], candles[-1]
        
        # Bullish FVG: c1.high < c3.low
        if c1.high < c3.low:
            return {"type": "bullish", "top": c3.low, "bottom": c1.high}
        # Bearish FVG: c1.low > c3.high
        if c1.low > c3.high:
            return {"type": "bearish", "top": c1.low, "bottom": c3.high}
        
        return None
    
    def _detect_liquidity_sweep(self, series: Optional[List[Candle]] = None) -> Optional[str]:
        """Detect liquidity sweep above/below recent highs/lows."""
        candles = self.candles_15m if series is None else series
        if len(candles) < 10:
            return None
        
        recent_high = max(c.high for c in candles[-10:-1])
        recent_low = min(c.low for c in candles[-10:-1])
        current = candles[-1]
        
        if current.high > recent_high and current.close < recent_high:
            return "sweep_high"
        if current.low < recent_low and current.close > recent_low:
            return "sweep_low"
        
        return None
    
    def _detect_order_block(self, series: Optional[List[Candle]] = None) -> Optional[Dict]:
        """Detect bullish/bearish order block."""
        candles = self.candles_15m if series is None else series
        if len(candles) < 3:
            return None
        
        c1, c2, _last = candles[-3], candles[-2], candles[-1]
        
        # Bullish OB: strong bearish candle followed by strong bullish
        if c1.close < c1.open and c2.close > c2.open and c2.close > c1.open:
            return {"type": "bullish", "zone_high": c1.high, "zone_low": c1.low}
        
        # Bearish OB: strong bullish candle followed by strong bearish
        if c1.close > c1.open and c2.close < c2.open and c2.close < c1.open:
            return {"type": "bearish", "zone_high": c1.high, "zone_low": c1.low}
        
        return None
    
    async def _get_market_context(self) -> Dict[str, Any]:
        options_ctx = await options_analyzer.get_context()
        news_blackout = await news_monitor.is_blackout_active()
        active_blackouts = await news_monitor.get_active_blackouts() if news_blackout else []
    
        opt = options_ctx  # None while no options data source is connected
        return {
            # False: the options fields below are null, never made up.
            "options_available": opt is not None,
            "pcr": opt.pcr if opt else None,
            "vix_regime": opt.vix_regime if opt else None,
            "max_pain": opt.max_pain_strike if opt else None,
            "call_oi": opt.call_oi_total if opt else None,
            "put_oi": opt.put_oi_total if opt else None,
            "oi_change": {
                "call": opt.call_oi_change if opt else None,
                "put": opt.put_oi_change if opt else None,
            },
            "news_blackout": news_blackout,
            "active_blackouts": active_blackouts,
            "nearest_expiry": opt.nearest_expiry if opt else None,
            "bias": options_analyzer.get_bias(opt),
        }
    
    def _higher_timeframe_filter(self) -> Direction:
        """1H trend filter — veto trades against dominant trend."""
        if len(self.candles_1h) < 50:
            return Direction.WAIT
        
        closes_1h = [c.close for c in self.candles_1h]
        ema_20_1h = indicators.ema(closes_1h, 20)
        ema_50_1h = indicators.ema(closes_1h, 50)
        
        if ema_20_1h > ema_50_1h:
            return Direction.LONG
        elif ema_20_1h < ema_50_1h:
            return Direction.SHORT
        return Direction.WAIT