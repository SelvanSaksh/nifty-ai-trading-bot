from pydantic import BaseModel, Field
from datetime import datetime
from typing import Optional
from models.enums import Direction, TradeStatus, SignalResult

class Trade(BaseModel):
    id: str = Field(default_factory=lambda: f"TRD_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
    entry_time: datetime
    direction: Direction
    entry_price: float
    quantity: int
    stop_loss: float
    target_1: float
    target_2: float
    target_3: float
    
    # Position tracking
    initial_qty: int
    remaining_qty: int
    status: TradeStatus = TradeStatus.OPEN
    
    # Exits
    exit_t1_price: Optional[float] = None
    exit_t1_qty: Optional[int] = None
    exit_t1_time: Optional[datetime] = None
    
    exit_t2_price: Optional[float] = None
    exit_t2_qty: Optional[int] = None
    exit_t2_time: Optional[datetime] = None
    
    exit_t3_price: Optional[float] = None
    exit_t3_qty: Optional[int] = None
    exit_t3_time: Optional[datetime] = None
    
    exit_sl_price: Optional[float] = None
    exit_sl_time: Optional[datetime] = None

    # How the last of the position was closed (STOP_LOSS, TARGET_3,
    # EOD_SQUARE_OFF, EMERGENCY: ..., CLOSED_OUTSIDE_BOT).
    exit_price: Optional[float] = None
    exit_time: Optional[datetime] = None
    exit_reason: Optional[str] = None

    # Broker orders of a live trade: the entry, and the stop-loss order
    # that protects the open quantity at the broker.
    entry_order_id: Optional[str] = None
    sl_order_id: Optional[str] = None

    # Index option trades (Bank Nifty): ``symbol`` is the index whose chart
    # gave the signal, and stop_loss / target_1..3 are INDEX levels, checked
    # against the index price. What is bought is ``option_symbol``: every
    # entry/exit price and the P&L are its premium. ``underlying_entry_price``
    # is the index close the levels were measured from (the breakeven stop
    # after T1 moves to it). All None for equity and index-futures trades.
    option_symbol: Optional[str] = None
    option_type: Optional[str] = None
    option_strike: Optional[float] = None
    option_expiry: Optional[datetime] = None
    lot_size: Optional[int] = None
    underlying_entry_price: Optional[float] = None

    # P&L
    realized_pnl: float = 0.0  # net of ``charges``
    charges: float = 0.0       # estimated ₹ charges of the fills so far
    # ₹ the whole position was expected to lose at its stop when it opened
    # (for an option trade: OPTION_DELTA x the index stop, at most the
    # premium, per unit). The rupee stop closes it at RUPEE_STOP_MULTIPLE
    # x this; None (older trades): no rupee stop.
    planned_risk: Optional[float] = None
    # Price step of the levels (the stock's own; an index level's for an
    # option trade). None (older trades): 0.05.
    tick_size: Optional[float] = None
    result: Optional[SignalResult] = None
    
    # Metadata
    symbol: str = "NSE:NIFTY50-INDEX"
    symbol_name: str = "Nifty 50"
    signal_score: int
    confidence: float
    paper_trade: bool = True