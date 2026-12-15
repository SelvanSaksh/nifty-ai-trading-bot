"""
SQLite persistence layer.

The database is the single source of truth for shared state — most importantly
the *active symbol*.  It runs in WAL mode with a busy timeout so that every
uvicorn worker / replica sees the same value for every request, instead of each
process answering from its own in-memory copy (which is what made the active
symbol appear to flip between instruments on its own).
"""
import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

import aiosqlite

from config import settings
from models.candle import Candle
from models.signal import Signal
from models.trade import Trade

ACTIVE_SYMBOL_KEY = "active_symbol"


def _db_path() -> str:
    # Read dynamically so tests / deployments can redirect the database.
    return settings.DB_PATH


def _default_symbol_state() -> Dict[str, Any]:
    return {
        "symbol": settings.TRADING_SYMBOL,
        "symbol_name": settings.TRADING_SYMBOL_NAME,
        "version": 0,
        "changed_at": None,
        "changed_by": "default",
    }


@asynccontextmanager
async def _db():
    """Open a WAL-mode connection, commit on success, always close."""
    db = await aiosqlite.connect(_db_path())
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA busy_timeout=5000")
    try:
        yield db
        await db.commit()
    finally:
        await db.close()


async def _add_missing_columns(db: aiosqlite.Connection, table: str, columns: Dict[str, str]):
    cursor = await db.execute(f"PRAGMA table_info({table})")
    rows = await cursor.fetchall()
    if not rows:
        return
    existing = {row["name"] for row in rows}
    for name, declaration in columns.items():
        if name not in existing:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


async def init_db():
    async with _db() as db:
        # Candles table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS candles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                open REAL, high REAL, low REAL, close REAL,
                volume INTEGER, timeframe TEXT,
                rsi REAL, ema_20 REAL, ema_50 REAL, ema_200 REAL,
                macd REAL, macd_signal REAL, macd_hist REAL,
                atr REAL, vwap REAL, adx REAL,
                bb_upper REAL, bb_lower REAL,
                symbol TEXT NOT NULL DEFAULT ''
            )
        """)

        # Signals table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT, direction TEXT, score INTEGER,
                confidence REAL, reasoning TEXT,
                stop_loss REAL, target_1 REAL, target_2 REAL, target_3 REAL,
                risk_reward REAL, ht_filter_passed INTEGER,
                symbol TEXT NOT NULL DEFAULT '',
                symbol_name TEXT NOT NULL DEFAULT '',
                price REAL
            )
        """)

        # Watchlist (search/add/remove from the dashboard)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS watchlist (
                symbol TEXT PRIMARY KEY, name TEXT NOT NULL,
                exchange TEXT NOT NULL DEFAULT 'NSE',
                instrument_type TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0,
                added_at TEXT
            )
        """)

        # Trades table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id TEXT PRIMARY KEY, entry_time TEXT,
                direction TEXT, entry_price REAL, quantity INTEGER,
                initial_qty INTEGER, remaining_qty INTEGER, status TEXT,
                stop_loss REAL, target_1 REAL, target_2 REAL, target_3 REAL,
                exit_t1_price REAL, exit_t1_qty INTEGER, exit_t1_time TEXT,
                exit_t2_price REAL, exit_t2_qty INTEGER, exit_t2_time TEXT,
                exit_t3_price REAL, exit_t3_qty INTEGER, exit_t3_time TEXT,
                exit_sl_price REAL, exit_sl_time TEXT,
                realized_pnl REAL, result TEXT,
                signal_score INTEGER, confidence REAL, paper_trade INTEGER,
                symbol TEXT NOT NULL DEFAULT '',
                symbol_name TEXT NOT NULL DEFAULT '',
                exit_price REAL, exit_time TEXT, exit_reason TEXT,
                entry_order_id TEXT, sl_order_id TEXT
            )
        """)

        # Shared key/value state (active symbol lives here)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                updated_by TEXT NOT NULL DEFAULT 'system'
            )
        """)

        # Audit trail: who changed the active symbol, and when
        await db.execute("""
            CREATE TABLE IF NOT EXISTS symbol_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_symbol TEXT,
                to_symbol TEXT NOT NULL,
                to_symbol_name TEXT NOT NULL,
                changed_at TEXT NOT NULL,
                changed_by TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT ''
            )
        """)

        # One row per closed decision candle: what the engine decided and why
        # (blocked by the risk gate, no setup, rejected, entered). The
        # dashboard's decision timeline reads it.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                candle_time TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                outcome TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                direction TEXT,
                score INTEGER,
                long_score INTEGER,
                short_score INTEGER,
                price REAL
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_decisions_candle_time ON decisions (candle_time)"
        )

        # Dashboard sign-in sessions. Only a hash of each token is stored, so
        # a copy of the database cannot be used to sign in. ``credential``
        # ties a session to the sign-in secret it was made with. A table
        # from the short-lived password sign-in (it had a username) is
        # replaced: that only signs its sessions out.
        cursor = await db.execute("PRAGMA table_info(sessions)")
        if any(row["name"] == "username" for row in await cursor.fetchall()):
            await db.execute("DROP TABLE sessions")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                credential TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)

        # Migrate pre-existing databases
        await _add_missing_columns(db, "candles", {"symbol": "TEXT NOT NULL DEFAULT ''"})
        await _add_missing_columns(db, "signals", {
            "symbol": "TEXT NOT NULL DEFAULT ''",
            "symbol_name": "TEXT NOT NULL DEFAULT ''",
            "price": "REAL",
        })
        await _add_missing_columns(db, "trades", {
            "symbol": "TEXT NOT NULL DEFAULT ''",
            "symbol_name": "TEXT NOT NULL DEFAULT ''",
            "exit_price": "REAL",
            "exit_time": "TEXT",
            "exit_reason": "TEXT",
            "entry_order_id": "TEXT",
            "sl_order_id": "TEXT",
            "option_symbol": "TEXT",
            "option_type": "TEXT",
            "option_strike": "REAL",
            "option_expiry": "TEXT",
            "lot_size": "INTEGER",
            "charges": "REAL NOT NULL DEFAULT 0",
            "planned_risk": "REAL",
            "tick_size": "REAL",
            "underlying_entry_price": "REAL",
        })


# ── Generic state ────────────────────────────────────────────────

async def get_app_state(key: str) -> Optional[Dict[str, Any]]:
    async with _db() as db:
        cursor = await db.execute("SELECT * FROM app_state WHERE key = ?", (key,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "key": row["key"],
            "value": json.loads(row["value"]),
            "version": row["version"],
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"],
        }


async def set_app_state(key: str, value: Dict[str, Any], updated_by: str = "system") -> Dict[str, Any]:
    now = datetime.now().isoformat()
    payload = json.dumps(value)
    async with _db() as db:
        await db.execute(
            """
            INSERT INTO app_state (key, value, version, updated_at, updated_by)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                version = app_state.version + 1,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (key, payload, now, updated_by),
        )
        cursor = await db.execute("SELECT * FROM app_state WHERE key = ?", (key,))
        row = await cursor.fetchone()
    return {
        "key": row["key"],
        "value": json.loads(row["value"]),
        "version": row["version"],
        "updated_at": row["updated_at"],
        "updated_by": row["updated_by"],
    }


# ── Active symbol ────────────────────────────────────────────────

async def get_active_symbol_state() -> Dict[str, Any]:
    """Authoritative active-symbol state (shared by every process)."""
    state = await get_app_state(ACTIVE_SYMBOL_KEY)
    if state is None:
        return _default_symbol_state()
    value = state["value"]
    return {
        "symbol": value.get("symbol") or settings.TRADING_SYMBOL,
        "symbol_name": value.get("symbol_name") or settings.TRADING_SYMBOL_NAME,
        "version": state["version"],
        "changed_at": state["updated_at"],
        "changed_by": state["updated_by"],
    }


async def set_active_symbol_state(
    symbol: str,
    symbol_name: str,
    updated_by: str = "api",
    reason: str = "api_request",
) -> Dict[str, Any]:
    """
    Persist a new active symbol (monotonic version) and write an audit row.
    Both writes happen in one transaction so readers never see a half update.
    """
    now = datetime.now().isoformat()
    payload = json.dumps({"symbol": symbol, "symbol_name": symbol_name})

    async with _db() as db:
        cursor = await db.execute("SELECT * FROM app_state WHERE key = ?", (ACTIVE_SYMBOL_KEY,))
        row = await cursor.fetchone()
        if row is None:
            previous_symbol = settings.TRADING_SYMBOL
            version = 1
        else:
            previous_value = json.loads(row["value"])
            previous_symbol = previous_value.get("symbol", "")
            version = row["version"] + 1

        if row is None:
            await db.execute(
                "INSERT INTO app_state (key, value, version, updated_at, updated_by) VALUES (?, ?, ?, ?, ?)",
                (ACTIVE_SYMBOL_KEY, payload, version, now, updated_by),
            )
        else:
            await db.execute(
                "UPDATE app_state SET value = ?, version = ?, updated_at = ?, updated_by = ? WHERE key = ?",
                (payload, version, now, updated_by, ACTIVE_SYMBOL_KEY),
            )

        await db.execute(
            """
            INSERT INTO symbol_changes
                (from_symbol, to_symbol, to_symbol_name, changed_at, changed_by, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (previous_symbol, symbol, symbol_name, now, updated_by, reason),
        )

    return {
        "symbol": symbol,
        "symbol_name": symbol_name,
        "version": version,
        "changed_at": now,
        "changed_by": updated_by,
    }


async def get_symbol_change_history(limit: int = 20) -> List[Dict[str, Any]]:
    async with _db() as db:
        cursor = await db.execute(
            "SELECT * FROM symbol_changes ORDER BY id DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


# ── Candles / signals / trades ───────────────────────────────────

async def save_candle(candle: Candle, symbol: str = ""):
    async with _db() as db:
        await db.execute(
            """
            INSERT INTO candles (
                timestamp, open, high, low, close, volume, timeframe,
                rsi, ema_20, ema_50, ema_200, macd, macd_signal, macd_hist,
                atr, vwap, adx, bb_upper, bb_lower, symbol
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candle.timestamp.isoformat(), candle.open, candle.high, candle.low,
                candle.close, candle.volume, candle.timeframe,
                candle.rsi, candle.ema_20, candle.ema_50, candle.ema_200,
                candle.macd, candle.macd_signal, candle.macd_hist,
                candle.atr, candle.vwap, candle.adx,
                candle.bb_upper, candle.bb_lower, symbol,
            ),
        )


async def save_signal(signal: Signal, symbol: str = "", symbol_name: str = ""):
    async with _db() as db:
        await db.execute(
            """
            INSERT INTO signals (
                timestamp, direction, score, confidence, reasoning,
                stop_loss, target_1, target_2, target_3,
                risk_reward, ht_filter_passed, symbol, symbol_name, price
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signal.timestamp.isoformat(), signal.direction.value, signal.score,
                signal.confidence, signal.reasoning,
                signal.stop_loss, signal.target_1, signal.target_2, signal.target_3,
                signal.risk_reward, int(signal.ht_filter_passed),
                symbol, symbol_name, signal.price,
            ),
        )


#: Trade fields stored in the trades table, in column order.
_TRADE_COLUMNS = (
    "id", "entry_time", "direction", "entry_price", "quantity",
    "initial_qty", "remaining_qty", "status",
    "stop_loss", "target_1", "target_2", "target_3",
    "exit_t1_price", "exit_t1_qty", "exit_t1_time",
    "exit_t2_price", "exit_t2_qty", "exit_t2_time",
    "exit_t3_price", "exit_t3_qty", "exit_t3_time",
    "exit_sl_price", "exit_sl_time",
    "realized_pnl", "result", "signal_score", "confidence", "paper_trade",
    "symbol", "symbol_name",
    "exit_price", "exit_time", "exit_reason",
    "entry_order_id", "sl_order_id",
    "option_symbol", "option_type", "option_strike", "option_expiry",
    "lot_size", "underlying_entry_price", "charges", "planned_risk", "tick_size",
)
_TRADE_TIMES = {
    "entry_time", "exit_t1_time", "exit_t2_time", "exit_t3_time", "exit_sl_time",
    "exit_time", "option_expiry",
}


def _trade_value(trade: Trade, column: str):
    value = getattr(trade, column)
    if value is None:
        return None
    if column in _TRADE_TIMES:
        return value.isoformat()
    if column in ("direction", "status", "result"):
        return value.value
    if column == "paper_trade":
        return int(value)
    return value


async def save_trade(trade: Trade):
    # Placeholders are generated from the column list: a hand-counted list
    # once had one "?" too few, so SQLite rejected every trade ever saved.
    columns = ", ".join(_TRADE_COLUMNS)
    marks = ", ".join("?" for _ in _TRADE_COLUMNS)
    async with _db() as db:
        await db.execute(
            f"INSERT OR REPLACE INTO trades ({columns}) VALUES ({marks})",
            tuple(_trade_value(trade, c) for c in _TRADE_COLUMNS),
        )


def _row_to_trade(row) -> Trade:
    keys = set(row.keys())
    values = {}
    for column in _TRADE_COLUMNS:
        value = row[column] if column in keys else None
        if column in _TRADE_TIMES and value:
            value = datetime.fromisoformat(value)
        values[column] = value
    values["paper_trade"] = bool(values["paper_trade"])
    values["symbol"] = values["symbol"] or ""
    values["symbol_name"] = values["symbol_name"] or ""
    return Trade(**values)


async def get_open_trade() -> Optional[Trade]:
    """The newest trade that is not closed, if any (left by an earlier run)."""
    async with _db() as db:
        cursor = await db.execute(
            "SELECT * FROM trades WHERE status != 'CLOSED' ORDER BY entry_time DESC LIMIT 1"
        )
        row = await cursor.fetchone()
    return _row_to_trade(row) if row is not None else None


async def get_recent_trades(limit: int = 20, offset: int = 0) -> List[Trade]:
    """Newest first; ``offset`` skips that many (paging)."""
    async with _db() as db:
        cursor = await db.execute(
            "SELECT * FROM trades ORDER BY entry_time DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        rows = await cursor.fetchall()
        return [_row_to_trade(row) for row in rows]


async def get_trade(trade_id: str) -> Optional[Trade]:
    async with _db() as db:
        cursor = await db.execute("SELECT * FROM trades WHERE id = ?", (trade_id,))
        row = await cursor.fetchone()
    return _row_to_trade(row) if row is not None else None


async def get_watchlist_items() -> List[Dict[str, Any]]:
    """The saved watchlist, in order."""
    async with _db() as db:
        cursor = await db.execute(
            "SELECT symbol, name, exchange, instrument_type, added_at FROM watchlist "
            "ORDER BY position, added_at"
        )
        return [dict(row) for row in await cursor.fetchall()]


async def save_watchlist_item(item, position: int) -> None:
    async with _db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO watchlist (symbol, name, exchange, instrument_type, position, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item.symbol, item.name, item.exchange, item.instrument_type, position,
             item.added_at.isoformat()),
        )


async def delete_watchlist_item(symbol: str) -> None:
    async with _db() as db:
        await db.execute("DELETE FROM watchlist WHERE symbol = ?", (symbol,))


async def get_closed_pnl(paper: bool, since: Optional[str] = None) -> float:
    """Net P&L of every closed trade of one mode (paper or live), entered
    on/after ``since`` (ISO date) when given."""
    query = "SELECT COALESCE(SUM(realized_pnl), 0) FROM trades WHERE status = 'CLOSED' AND paper_trade = ?"
    params: list = [int(paper)]
    if since:
        query += " AND entry_time >= ?"
        params.append(since)
    async with _db() as db:
        cursor = await db.execute(query, params)
        row = await cursor.fetchone()
    return float(row[0] or 0.0)


async def get_closed_trades() -> List[Trade]:
    """Every closed trade, oldest close first."""
    async with _db() as db:
        cursor = await db.execute(
            "SELECT * FROM trades WHERE status = 'CLOSED' "
            "ORDER BY COALESCE(exit_time, entry_time), id"
        )
        rows = await cursor.fetchall()
    return [_row_to_trade(row) for row in rows]


async def get_recent_signals(limit: int = 20, include_wait: bool = True) -> List[Signal]:
    """Newest first. ``include_wait=False`` keeps only LONG/SHORT signals
    (a WAIT is stored at every decision cycle without a setup)."""
    where = "" if include_wait else "WHERE direction != 'WAIT' "
    async with _db() as db:
        cursor = await db.execute(
            f"SELECT * FROM signals {where}ORDER BY timestamp DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        signals: List[Signal] = []
        for row in rows:
            signal = Signal(
                timestamp=datetime.fromisoformat(row["timestamp"]),
                direction=row["direction"],
                score=row["score"],
                confidence=row["confidence"],
                reasoning=row["reasoning"],
                stop_loss=row["stop_loss"],
                target_1=row["target_1"],
                target_2=row["target_2"],
                target_3=row["target_3"],
                risk_reward=row["risk_reward"],
                ht_filter_passed=bool(row["ht_filter_passed"]),
                symbol=row["symbol"] if "symbol" in row.keys() else "",
                symbol_name=row["symbol_name"] if "symbol_name" in row.keys() else "",
                price=row["price"] if "price" in row.keys() else None,
            )
            signals.append(signal)
        return signals


# ── Decisions ────────────────────────────────────────────────────

#: Outcomes of a decision cycle, in the order the checks run.
DECISION_OUTCOMES = ("BLOCKED", "WAIT", "REJECTED", "NOT_ENTERED", "ENTERED")

_DECISION_COLUMNS = (
    "candle_time", "recorded_at", "symbol", "timeframe", "outcome", "reason",
    "direction", "score", "long_score", "short_score", "price",
)


async def save_decision(decision: Dict[str, Any]) -> Dict[str, Any]:
    """Store one decision (keys: ``_DECISION_COLUMNS``); returns it with its id."""
    if decision["outcome"] not in DECISION_OUTCOMES:
        raise ValueError(f"unknown decision outcome {decision['outcome']!r}")
    values = [decision.get(column) for column in _DECISION_COLUMNS]
    async with _db() as db:
        cursor = await db.execute(
            f"INSERT INTO decisions ({', '.join(_DECISION_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in _DECISION_COLUMNS)})",
            values,
        )
        return {"id": cursor.lastrowid, **{c: decision.get(c) for c in _DECISION_COLUMNS}}


async def get_decision_summary(start: datetime, end: datetime, symbol: str) -> Dict[str, Any]:
    """Decisions of ``symbol`` with ``start <= candle_time < end`` (naive
    UTC): how many of each outcome, and the best long and short score (the
    earliest candle on a tie), or None when no decision carried that score."""
    bounds = (symbol, start.isoformat(), end.isoformat())
    where = "WHERE symbol = ? AND candle_time >= ? AND candle_time < ?"
    async with _db() as db:
        cursor = await db.execute(
            f"SELECT outcome, COUNT(*) AS n FROM decisions {where} GROUP BY outcome", bounds
        )
        counts = {row["outcome"]: row["n"] for row in await cursor.fetchall()}

        async def best(column: str) -> Optional[Dict[str, Any]]:
            cursor = await db.execute(
                f"SELECT {column} AS score, candle_time, timeframe, outcome FROM decisions {where} "
                f"AND {column} IS NOT NULL ORDER BY {column} DESC, candle_time ASC, id ASC LIMIT 1",
                bounds,
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

        best_long = await best("long_score")
        best_short = await best("short_score")
    return {
        "checks": sum(counts.values()),
        "outcomes": {outcome: counts.get(outcome, 0) for outcome in DECISION_OUTCOMES},
        "best_long": best_long,
        "best_short": best_short,
    }


async def get_recent_decisions(limit: int = 50) -> List[Dict[str, Any]]:
    """Newest first."""
    async with _db() as db:
        cursor = await db.execute(
            f"SELECT id, {', '.join(_DECISION_COLUMNS)} FROM decisions "
            "ORDER BY candle_time DESC, id DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


# ── Sign-in sessions ────────────────────────────────────────────

async def create_session(
    token_hash: str, credential: str, created_at: datetime, expires_at: datetime
) -> None:
    """Stores a new session and drops every expired one."""
    async with _db() as db:
        await db.execute("DELETE FROM sessions WHERE expires_at <= ?", (created_at.isoformat(),))
        await db.execute(
            "INSERT INTO sessions (token_hash, credential, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (token_hash, credential, created_at.isoformat(), expires_at.isoformat()),
        )


async def get_session(token_hash: str) -> Optional[Dict[str, Any]]:
    async with _db() as db:
        cursor = await db.execute("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def delete_session(token_hash: str) -> None:
    async with _db() as db:
        await db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
