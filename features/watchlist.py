"""
User watchlists for tracking multiple instruments.
"""
from typing import List, Dict, Optional, Any
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class WatchlistItem:
    symbol: str                    # e.g., "NSE:NIFTY50-INDEX"
    name: str                      # Display name
    exchange: str = "NSE"
    instrument_type: str = "INDEX"
    added_at: datetime = field(default_factory=datetime.now)
    notes: str = ""
    alerts_enabled: bool = True
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "exchange": self.exchange,
            "instrument_type": self.instrument_type,
            "added_at": self.added_at.isoformat(),
            "notes": self.notes,
            "alerts_enabled": self.alerts_enabled
        }


class Watchlist:
    """A named collection of watchlist items."""
    
    def __init__(self, id: str, name: str, user_id: str = "default"):
        self.id = id
        self.name = name
        self.user_id = user_id
        self.items: List[WatchlistItem] = []
        self.created_at = datetime.now()
        self.updated_at = datetime.now()
    
    def add(self, item: WatchlistItem) -> bool:
        """Add item if not already present."""
        if not any(i.symbol == item.symbol for i in self.items):
            self.items.append(item)
            self.updated_at = datetime.now()
            return True
        return False
    
    def remove(self, symbol: str) -> bool:
        """Remove item by symbol."""
        for i, item in enumerate(self.items):
            if item.symbol == symbol:
                self.items.pop(i)
                self.updated_at = datetime.now()
                return True
        return False
    
    def get(self, symbol: str) -> Optional[WatchlistItem]:
        """Get item by symbol."""
        for item in self.items:
            if item.symbol == symbol:
                return item
        return None
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "user_id": self.user_id,
            "item_count": len(self.items),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "items": [i.to_dict() for i in self.items]
        }


class WatchlistError(Exception):
    """A watchlist change that was refused (the message says why);
    ``status`` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


#: The watchlist a new install starts with (the user changes it from the
#: dashboard: search, add, remove; saved in the database).
DEFAULT_SYMBOLS = [
    ("NSE:NIFTY50-INDEX", "Nifty 50", "INDEX", "NSE"),
    ("NSE:NIFTYBANK-INDEX", "Bank Nifty", "INDEX", "NSE"),
    ("NSE:RELIANCE-EQ", "Reliance", "EQUITY", "NSE"),
    ("NSE:TCS-EQ", "TCS", "EQUITY", "NSE"),
    ("NSE:INFY-EQ", "Infosys", "EQUITY", "NSE"),
    ("NSE:HDFCBANK-EQ", "HDFC Bank", "EQUITY", "NSE"),
    ("NSE:ICICIBANK-EQ", "ICICI Bank", "EQUITY", "NSE"),
    ("NSE:SBIN-EQ", "SBI", "EQUITY", "NSE"),
    ("NSE:BAJFINANCE-EQ", "Bajaj Finance", "EQUITY", "NSE"),
    ("NSE:KOTAKBANK-EQ", "Kotak Bank", "EQUITY", "NSE"),
    ("NSE:ITC-EQ", "ITC", "EQUITY", "NSE"),
    ("NSE:HINDUNILVR-EQ", "Hindustan Unilever", "EQUITY", "NSE"),
    ("NSE:LT-EQ", "L&T", "EQUITY", "NSE"),
]


class WatchlistManager:
    """The watchlist: the symbols the bot quotes, scans and may be switched
    to. Kept in memory for the engine's synchronous reads and saved in the
    database (``load`` / ``add_symbol`` / ``remove_symbol``)."""

    def __init__(self):
        self._watchlists: Dict[str, Watchlist] = {}
        self._items: List[WatchlistItem] = self._defaults()

    @staticmethod
    def _defaults() -> List[WatchlistItem]:
        return [
            WatchlistItem(symbol=s, name=n, instrument_type=t, exchange=e)
            for s, n, t, e in DEFAULT_SYMBOLS
        ]

    def create_default(self, user_id: str = "default") -> Watchlist:
        """The watchlist as it stands (a fresh copy)."""
        wl = Watchlist(id=f"wl_{user_id}_default", name="My Watchlist", user_id=user_id)
        for item in self._items:
            wl.add(item)
        self._watchlists[wl.id] = wl
        return wl

    @property
    def symbols(self) -> List[str]:
        return [item.symbol for item in self._items]

    async def load(self) -> List[WatchlistItem]:
        """Read the saved watchlist; a new database is given the defaults."""
        from database import get_watchlist_items, save_watchlist_item

        rows = await get_watchlist_items()
        if not rows:
            for position, item in enumerate(self._defaults()):
                await save_watchlist_item(item, position)
            rows = await get_watchlist_items()
        self._items = [
            WatchlistItem(
                symbol=r["symbol"], name=r["name"], exchange=r["exchange"],
                instrument_type=r["instrument_type"],
                added_at=datetime.fromisoformat(r["added_at"]) if r["added_at"] else datetime.now(),
            )
            for r in rows
        ]
        return list(self._items)

    async def add_symbol(self, symbol: str, name: str, instrument_type: str, limit: int) -> WatchlistItem:
        """Add ``symbol`` (saved) at the end. WatchlistError when it is
        already there or the list is full."""
        from database import save_watchlist_item

        if symbol in self.symbols:
            raise WatchlistError(f"{symbol} is already in the watchlist")
        if len(self._items) >= limit:
            raise WatchlistError(
                f"The watchlist is full ({limit} symbols): remove one first. Every "
                "symbol costs broker requests at each 15m scan"
            )
        item = WatchlistItem(symbol=symbol, name=name, instrument_type=instrument_type)
        await save_watchlist_item(item, len(self._items))
        self._items.append(item)
        return item

    async def remove_symbol(self, symbol: str) -> None:
        from database import delete_watchlist_item

        if symbol not in self.symbols:
            raise WatchlistError(f"{symbol} is not in the watchlist")
        await delete_watchlist_item(symbol)
        self._items = [i for i in self._items if i.symbol != symbol]

    def create(self, user_id: str, name: str) -> Watchlist:
        """Create new empty watchlist."""
        wl_id = f"wl_{user_id}_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        wl = Watchlist(id=wl_id, name=name, user_id=user_id)
        self._watchlists[wl_id] = wl
        return wl

    def get(self, watchlist_id: str) -> Optional[Watchlist]:
        return self._watchlists.get(watchlist_id)

    def get_user_watchlists(self, user_id: str) -> List[Watchlist]:
        return [wl for wl in self._watchlists.values() if wl.user_id == user_id]

    def delete(self, watchlist_id: str) -> bool:
        if watchlist_id in self._watchlists:
            del self._watchlists[watchlist_id]
            return True
        return False


# Singleton
watchlist_manager = WatchlistManager()
