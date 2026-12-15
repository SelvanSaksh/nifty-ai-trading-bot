"""The instruments the watchlist can hold, and each one's price step.

The universe is Nifty 50 and Bank Nifty (traded through their calls) plus
the liquid stocks: every stock with futures on NSE (the F&O list) and every
Nifty 100 constituent. Sources, downloaded once per IST day and kept in
``data/``:

* Fyers cash-market master (NSE_CM.csv): name, price step of every -EQ
  symbol. Columns (0-based): 1 name, 2 instrument type (0 = equity),
  4 tick size, 9 symbol ticker (NSE:RELIANCE-EQ), 13 short symbol.
* Fyers F&O master (NSE_FO.csv, shared with option_contracts): instrument
  type 13 rows are stock futures; column 13 is the stock.
* Nifty 100 list (niftyindices.com CSV): column "Symbol". It changes twice
  a year, so a copy from an earlier day is used when the download fails.

The price step matters for orders: NSE steps depend on the price (₹0.01 to
₹5), and a stop at a price off the step is rejected by the exchange.
"""
import asyncio
import csv
import io
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

import aiohttp

from config import settings
from utils.market_time import to_ist

#: The indices the watchlist offers: traded through their calls.
INDICES = (
    ("NSE:NIFTY50-INDEX", "Nifty 50"),
    ("NSE:NIFTYBANK-INDEX", "Bank Nifty"),
)
#: Price step of an index level (stops and targets of option trades).
INDEX_TICK = 0.05
#: Used when a symbol's own step is unknown (master not loaded).
DEFAULT_TICK = 0.05
STOCK_FUTURE_TYPE = "13"
EQUITY_TYPE = "0"

FetchText = Callable[[], Awaitable[str]]


class InstrumentError(Exception):
    pass


@dataclass(frozen=True)
class Instrument:
    symbol: str            # NSE:RELIANCE-EQ
    name: str              # RELIANCE INDUSTRIES LTD
    instrument_type: str   # EQUITY | INDEX
    tick_size: float
    fno: bool = False      # has stock futures
    nifty100: bool = False

    def to_dict(self) -> Dict[str, object]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "instrument_type": self.instrument_type,
            "exchange": "NSE",
            "tick_size": self.tick_size,
            "fno": self.fno,
            "nifty100": self.nifty100,
        }


def parse_cm(text: str) -> Dict[str, Instrument]:
    """Every -EQ stock of the cash-market master, by short symbol. Rows that
    do not parse are skipped, never guessed."""
    found: Dict[str, Instrument] = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 14 or row[2].strip() != EQUITY_TYPE:
            continue
        symbol = row[9].strip()
        if not symbol.startswith("NSE:") or not symbol.endswith("-EQ"):
            continue
        try:
            tick = float(row[4])
        except ValueError:
            continue
        if tick <= 0:
            continue
        found[row[13].strip()] = Instrument(symbol, row[1].strip(), "EQUITY", tick)
    return found


def parse_fno_stocks(text: str) -> set:
    """The stocks with futures in the F&O master."""
    return {
        row[13].strip()
        for row in csv.reader(io.StringIO(text))
        if len(row) > 13 and row[2].strip() == STOCK_FUTURE_TYPE and row[13].strip()
    }


def parse_nifty100(text: str) -> set:
    """The "Symbol" column of the niftyindices.com constituents CSV."""
    rows = list(csv.DictReader(io.StringIO(text)))
    return {(r.get("Symbol") or "").strip() for r in rows if (r.get("Symbol") or "").strip()}


async def _download(url: str) -> str:
    timeout = aiohttp.ClientTimeout(total=90)
    # niftyindices.com refuses requests without a browser-like agent.
    headers = {"User-Agent": "Mozilla/5.0"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise InstrumentError(f"{url}: HTTP {resp.status}")
            return await resp.text()


async def download_cm() -> str:
    return await _download(settings.FYERS_CM_MASTER_URL)


async def download_nifty100() -> str:
    return await _download(settings.NIFTY100_LIST_URL)


async def _fno_text() -> str:
    from features.option_contracts import option_book

    return await option_book.master_text()


class InstrumentBook:
    """The day's universe, searchable; and the price step of any NSE
    stock (``tick_size``), which the engine reads synchronously."""

    def __init__(
        self,
        fetch_cm: FetchText = download_cm,
        fetch_fno: FetchText = _fno_text,
        fetch_nifty100: FetchText = download_nifty100,
        data_dir: Optional[Path] = None,
    ):
        self._fetch_cm = fetch_cm
        self._fetch_fno = fetch_fno
        self._fetch_nifty100 = fetch_nifty100
        self._data_dir = data_dir
        self._lock = asyncio.Lock()
        self._day: Optional[str] = None
        self._stocks: Dict[str, Instrument] = {}      # every -EQ stock, by short symbol
        self._universe: Dict[str, Instrument] = {}    # by full symbol

    def _dir(self) -> Path:
        return self._data_dir or Path(settings.DB_PATH).parent

    async def _cached(self, name: str, fetch: FetchText, day: str, stale_ok: bool) -> str:
        """``name``'s text: today's saved copy, else a download (saved),
        else (``stale_ok``) an older saved copy."""
        path = self._dir() / name
        saved_day = None
        try:
            if path.exists():
                saved_day = to_ist(datetime.utcfromtimestamp(path.stat().st_mtime)).date().isoformat()
                if saved_day == day:
                    return await asyncio.to_thread(path.read_text, "utf-8")
        except OSError as exc:
            print(f"[INSTRUMENTS] {name} unreadable: {exc}")
        try:
            text = await fetch()
        except Exception as exc:
            if stale_ok and saved_day is not None:
                print(f"[INSTRUMENTS] {name} download failed ({exc}); using the {saved_day} copy")
                return await asyncio.to_thread(path.read_text, "utf-8")
            raise InstrumentError(f"{name} unavailable: {exc}") from exc
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_text, text, "utf-8")
        except OSError as exc:
            print(f"[INSTRUMENTS] {name} not saved: {exc}")
        return text

    async def load(self, now_utc: Optional[datetime] = None) -> int:
        """Load today's universe (once per IST day). Returns its size.
        Raises InstrumentError when the stock list cannot be built."""
        day = to_ist(now_utc or datetime.utcnow()).date().isoformat()
        async with self._lock:
            if self._day == day and self._universe:
                return len(self._universe)
            stocks = parse_cm(await self._cached("NSE_CM.csv", self._fetch_cm, day, stale_ok=False))
            if not stocks:
                raise InstrumentError("The cash-market master lists no stocks")
            try:
                fno = parse_fno_stocks(await self._fetch_fno())
            except Exception as exc:
                raise InstrumentError(f"F&O list unavailable: {exc}") from exc
            try:
                n100 = parse_nifty100(
                    await self._cached("nifty100.csv", self._fetch_nifty100, day, stale_ok=True)
                )
            except InstrumentError as exc:
                print(f"[INSTRUMENTS] {exc}; offering the F&O stocks only")
                n100 = set()
            universe: Dict[str, Instrument] = {
                symbol: Instrument(symbol, name, "INDEX", INDEX_TICK, fno=True)
                for symbol, name in INDICES
            }
            for short in sorted(fno | n100):
                stock = stocks.get(short)
                if stock is None:
                    continue
                universe[stock.symbol] = Instrument(
                    stock.symbol, stock.name, "EQUITY", stock.tick_size,
                    fno=short in fno, nifty100=short in n100,
                )
            self._stocks, self._universe, self._day = stocks, universe, day
            return len(universe)

    @property
    def loaded(self) -> bool:
        return bool(self._universe)

    def get(self, symbol: str) -> Optional[Instrument]:
        """``symbol`` if the watchlist may hold it."""
        return self._universe.get(symbol)

    def tick_size(self, symbol: str) -> float:
        """The price step of ``symbol``: the stock's own (any NSE stock),
        INDEX_TICK for an index, DEFAULT_TICK when not known."""
        if symbol.endswith("-INDEX"):
            return INDEX_TICK
        if symbol.endswith("-EQ"):
            stock = self._stocks.get(symbol[4:-3])
            if stock is not None:
                return stock.tick_size
        return DEFAULT_TICK

    def search(self, query: str, limit: int = 20) -> List[Instrument]:
        """Universe instruments matching ``query`` (symbol or name, case
        ignored): exact symbol first, then symbol prefix, name prefix, any
        part."""
        q = (query or "").strip().upper()
        if not q:
            return []
        ranked = []
        for inst in self._universe.values():
            short = inst.symbol[4:].rsplit("-", 1)[0]
            name = inst.name.upper()
            if short == q:
                rank = 0
            elif short.startswith(q):
                rank = 1
            elif name.startswith(q) or any(word.startswith(q) for word in name.split()):
                rank = 2
            elif q in short or q in name:
                rank = 3
            else:
                continue
            ranked.append((rank, inst.instrument_type != "INDEX", short, inst))
        ranked.sort(key=lambda r: r[:3])
        return [r[3] for r in ranked[:limit]]


#: Shared by the engine and the API.
instrument_book = InstrumentBook()
