from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from models.enums import Direction

class Signal(BaseModel):
    timestamp: datetime           # naive UTC
    direction: Direction
    score: int                    # 0-100
    confidence: float             # 0.0-1.0
    reasoning: str                # Human-readable rationale
    
    trend_score: int = 0
    vwap_score: int = 0
    rsi_score: int = 0
    macd_score: int = 0
    volume_score: int = 0
    pattern_score: int = 0
    advanced_score: int = 0
    
    stop_loss: float
    target_1: float
    target_2: float
    target_3: float
    risk_reward: float
    # Close of the candle the signal was evaluated on (None: older records).
    price: Optional[float] = None
    # Level T2/T3 are held to (just short of the nearest resistance, support
    # for a short); None when nothing is in the way. Used to re-measure the
    # targets from a live fill (trade_rules.targets_from).
    target_cap: Optional[float] = None
    # The instrument's price step the levels are on (NSE stocks: ₹0.01-5).
    tick_size: float = 0.05
    
    ht_filter_passed: bool = True

    # Instrument the signal was generated for (history must stay unambiguous)
    symbol: str = ""
    symbol_name: str = ""