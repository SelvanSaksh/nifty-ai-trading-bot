"""
Mock Fyers broker for testing without real API.
Generates simulated market data for backend development.
"""
import asyncio
import random
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Callable

from brokers.base import BaseBroker, ORDER_CANCELLED, ORDER_FILLED, ORDER_PENDING
from models.candle import Candle
from models.trade import Trade
from config import settings


class FyersBroker(BaseBroker):
    """Mock Fyers broker - simulates market data for testing."""
    
    # Realistic starting prices for each symbol
    _DEFAULT_PRICES: Dict[str, float] = {
        "NSE:NIFTY50-INDEX": 24500.0,
        "NSE:NIFTYBANK-INDEX": 51000.0,
        "NSE:FINNIFTY-INDEX": 23000.0,
        "NSE:SENSEX-INDEX": 81000.0,
        "NSE:RELIANCE-EQ": 2950.0,
        "NSE:TCS-EQ": 3800.0,
        "NSE:INFY-EQ": 1650.0,
        "NSE:HDFCBANK-EQ": 1700.0,
        "NSE:ICICIBANK-EQ": 1250.0,
        "NSE:SBIN-EQ": 820.0,
        "NSE:BAJFINANCE-EQ": 7200.0,
        "NSE:KOTAKBANK-EQ": 1800.0,
        "NSE:ITC-EQ": 460.0,
        "NSE:HINDUNILVR-EQ": 2500.0,
        "NSE:LT-EQ": 3400.0,
    }
    
    def __init__(self):
        self.is_connected = False
        self.tick_callback: Optional[Callable] = None
        self._price = 24500.0
        self._running = False
        self._symbols: List[str] = []
        self._session: Optional[asyncio.Task] = None
        self._symbol_prices: Dict[str, float] = {}
        self._day_volume: Dict[str, int] = {}
        self._orders: Dict[str, Dict[str, Any]] = {}
        self._order_seq = 0
        self._net_qty: Dict[str, int] = {}
    
    async def connect(self) -> bool:
        self.is_connected = True
        print("[MOCK] Fyers connected (simulated)")
        return True
    
    async def disconnect(self):
        self.is_connected = False
        self._running = False
        if self._session and not self._session.done():
            self._session.cancel()
            try:
                await self._session
            except asyncio.CancelledError:
                pass
        self._session = None
        print("[MOCK] Fyers disconnected")
    
    async def subscribe_ticks(self, symbols: list[str]):
        # Cancel any previous tick loop — resubscribing must never stack
        # generators on top of each other (that doubles every tick).
        if self._session and not self._session.done():
            self._session.cancel()
            try:
                await self._session
            except asyncio.CancelledError:
                pass

        self._symbols = list(symbols)
        self._running = True
        # Initialize per-symbol starting prices with realistic values
        for sym in symbols:
            if sym not in self._symbol_prices:
                self._symbol_prices[sym] = self._start_price(sym)
        self._session = asyncio.create_task(self._generate_mock_ticks())
        print(f"[MOCK] Subscribed to: {symbols}")
    
    async def unsubscribe_ticks(self, symbols: list[str]):
        self._symbols = [s for s in self._symbols if s not in symbols]

    async def _generate_mock_ticks(self):
        """Generate simulated ticks every second."""
        while self._running and self.is_connected:
            for sym in self._symbols:
                price = self._symbol_prices.get(sym, 24500.0)
                # Volatility proportional to price level (~0.02% per tick)
                volatility = max(price * 0.0002, 0.1)
                price += random.uniform(-volatility, volatility)
                self._symbol_prices[sym] = round(price, 2)
                # Like Fyers' vol_traded_today: cumulative for the day.
                self._day_volume[sym] = self._day_volume.get(sym, 0) + random.randint(100, 5000)
                tick = {
                    "ltp": round(price, 2),
                    "v": self._day_volume[sym],
                    "symbol": sym
                }
                
                if self.tick_callback:
                    await self.tick_callback(tick)
            
            await asyncio.sleep(1)
    
    #: Simulated premium an option contract starts at (mock data only).
    MOCK_OPTION_PREMIUM = 300.0

    def _start_price(self, symbol: str) -> float:
        if symbol.endswith(("CE", "PE")) and not symbol.endswith("-EQ"):
            return self.MOCK_OPTION_PREMIUM
        return self._DEFAULT_PRICES.get(symbol, 24500.0)

    async def get_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Simulated quote: the last simulated price, half a rupee either side."""
        price = self._symbol_prices.get(symbol)
        if price is None:
            price = self._start_price(symbol)
            self._symbol_prices[symbol] = price
        return {"ltp": price, "bid": round(price - 0.5, 2), "ask": round(price + 0.5, 2)}

    async def get_history_range(
        self, symbol: str, timeframe: str, start: datetime, end: datetime
    ) -> list[Candle]:
        """Deterministic session candles: the same bar always has the same
        prices, so repeated / overlapping requests agree like real history."""
        import math

        from utils.helpers import timeframe_label

        minutes = int(timeframe) if str(timeframe).isdigit() else 15
        label = timeframe_label(minutes)
        base = self._DEFAULT_PRICES.get(symbol, 24500.0)
        seed = sum(ord(ch) for ch in symbol)

        def price(epoch_min: int) -> float:
            t = epoch_min + seed
            return base * (1 + 0.004 * math.sin(t / 37.0) + 0.002 * math.sin(t / 11.0) + 0.001 * math.sin(t / 3.1))

        candles = []
        day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        while day <= end:
            if day.weekday() < 5:
                bar = day.replace(hour=3, minute=45)
                close_at = day.replace(hour=10, minute=0)
                while bar < close_at:
                    if start <= bar <= end:
                        m = int((bar - datetime(1970, 1, 1)).total_seconds() // 60)
                        o, c = price(m), price(m + minutes)
                        hi = max(o, c) + abs(price(m + 1) - price(m + 2)) * 3
                        lo = min(o, c) - abs(price(m + 3) - price(m + 4)) * 3
                        candles.append(Candle(
                            timestamp=bar, open=round(o, 2), high=round(hi, 2),
                            low=round(lo, 2), close=round(c, 2), volume=0,
                            timeframe=label, symbol=symbol,
                        ))
                    bar += timedelta(minutes=minutes)
            day += timedelta(days=1)
        return candles

    async def get_historical_candles(
        self, 
        symbol: str = "NSE:NIFTY50-INDEX", 
        timeframe: str = "15", 
        limit: int = 100,
        end_time: Optional[datetime] = None,
    ) -> list[Candle]:
        """Generate mock historical candles ending at ``end_time`` (default: now)."""
        from utils.helpers import session_bar_start, timeframe_label

        minutes = int(timeframe) if str(timeframe).isdigit() else 15
        label = timeframe_label(minutes)
        end = end_time or datetime.now()

        candles = []
        # Fall back to the instrument's realistic base price, never a generic one.
        base_price = self._symbol_prices.get(symbol) or self._DEFAULT_PRICES.get(symbol, 24500.0)

        for i in range(limit):
            # Bars are aligned to their timeframe boundary, like real data.
            ts = end - timedelta(minutes=minutes * (limit - 1 - i))
            ts = session_bar_start(ts, minutes)

            open_p = base_price + random.uniform(-50, 50)
            close = open_p + random.uniform(-30, 30)
            high = max(open_p, close) + random.uniform(0, 20)
            low = min(open_p, close) - random.uniform(0, 20)

            candles.append(Candle(
                timestamp=ts,
                open=round(open_p, 2),
                high=round(high, 2),
                low=round(low, 2),
                close=round(close, 2),
                volume=random.randint(10000, 100000),
                timeframe=label,
                symbol=symbol,
            ))
            base_price = close

        candles.sort(key=lambda c: c.timestamp)
        return candles
    
    async def place_order(self, trade: Trade) -> Dict[str, Any]:
        """Mock entry order (fills at once, like every mock market order)."""
        side = 1 if trade.direction.value == "LONG" else -1
        return await self.place_market_order(trade.symbol, side, trade.quantity)

    # Simulated order book: market orders fill at once at the simulated
    # price; stop orders wait (the engine's own stop check exits the trade).

    def _new_order(self, symbol: str, side: int, qty: int, **fields) -> Dict[str, Any]:
        self._order_seq += 1
        order = {
            "id": f"MOCK{self._order_seq}",
            "symbol": symbol,
            "side": side,
            "qty": int(qty),
            "status": ORDER_PENDING,
            "filled_qty": 0,
            "price": None,
            "message": "",
            **fields,
        }
        self._orders[order["id"]] = order
        return order

    async def place_market_order(self, symbol: str, side: int, qty: int) -> Dict[str, Any]:
        order = self._new_order(symbol, side, qty)
        price = self._symbol_prices.get(symbol) or self._DEFAULT_PRICES.get(symbol, 24500.0)
        order.update(status=ORDER_FILLED, filled_qty=int(qty), price=price)
        self._net_qty[symbol] = self._net_qty.get(symbol, 0) + side * int(qty)
        return {"s": "ok", "id": order["id"], "message": "Mock order filled"}

    async def place_stop_order(self, symbol: str, side: int, qty: int, stop_price: float) -> Dict[str, Any]:
        order = self._new_order(symbol, side, qty, stop_price=stop_price)
        return {"s": "ok", "id": order["id"], "message": "Mock stop placed"}

    async def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        order = self._orders.get(order_id)
        if order is None:
            return None
        return {k: order[k] for k in ("id", "status", "filled_qty", "price", "message")}

    async def modify_order(self, order_id: str, **kwargs) -> bool:
        order = self._orders.get(order_id)
        if order is None or order["status"] != ORDER_PENDING:
            return False
        if "qty" in kwargs:
            order["qty"] = int(kwargs["qty"])
        if "stopPrice" in kwargs:
            order["stop_price"] = kwargs["stopPrice"]
        print(f"[MOCK] Modified order: {order_id}")
        return True
    
    async def cancel_order(self, order_id: str) -> bool:
        order = self._orders.get(order_id)
        if order is None or order["status"] != ORDER_PENDING:
            return False
        order["status"] = ORDER_CANCELLED
        print(f"[MOCK] Cancelled order: {order_id}")
        return True
    
    async def get_positions(self) -> list[Dict[str, Any]]:
        return [
            {"symbol": symbol, "net_qty": qty, "product": "INTRADAY"}
            for symbol, qty in self._net_qty.items()
        ]
    
    async def get_funds(self) -> Dict[str, float]:
        return {"available": settings.CAPITAL, "used": 0.0}