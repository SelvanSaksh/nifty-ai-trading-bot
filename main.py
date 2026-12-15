import math
import sys

# Windows' console defaults to a legacy codepage (cp1252 / "charmap") that
# cannot encode the emoji used throughout print() calls and notifier
# messages (bot start/stop, token save, trade alerts, etc.). An unhandled
# UnicodeEncodeError there previously got mistaken for the *actual*
# operation failing — e.g. the Fyers auth callback reporting "Token
# Exchange Failed" when the token had already been exchanged and saved;
# only the trailing print() crashed. Force UTF-8 so these prints never
# raise regardless of the host console's codepage.
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from fastapi import Depends, FastAPI, Header, WebSocket, WebSocketDisconnect, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, RedirectResponse
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from typing import Optional
from urllib.parse import unquote
from pydantic import BaseModel, Field

from bot import NiftyBot, SymbolConflictError, SymbolValidationError, TradeExitError
from database import (
    init_db,
    get_active_symbol_state,
    get_closed_trades,
    get_decision_summary,
    get_recent_decisions,
    get_symbol_change_history,
    get_trade as get_trade_by_id,
)
from utils.pnl_history import daily_pnl
from trading_mcp.server import mcp_app, set_bot_instance
from config import settings, ensure_data_dir, public_config
from fyers_auth import (
    auth_status,
    effective_redirect_uri,
    exchange_code_for_token,
    get_auth_url,
    reset_token_probe,
    safe_return_url,
    save_token,
)
from features.watchlist import WatchlistError, watchlist_manager
from features.instruments import InstrumentError, instrument_book
from utils.engine_lock import EngineLockedError
from utils.auth import (
    DEFAULT_ADMIN_KEY,
    bearer_token,
    client_address,
    login,
    logout,
    require_admin,
    session_for,
)
from utils.market_time import IST, ist_now


# Headers that let a client verify *which* instrument it is looking at.
CANDLE_RESPONSE_HEADERS = (
    "X-Symbol,X-Symbol-Name,X-Active-Symbol,X-Symbol-Version,X-Timeframe,X-Data-Source"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage bot lifecycle: start on startup, stop on shutdown."""
    # Startup
    ensure_data_dir()
    await init_db()
    # The saved watchlist (the defaults on a new database), before the
    # engine checks its symbol against it.
    await watchlist_manager.load()

    app.state.bot = NiftyBot()
    app.state.startup_error = None
    set_bot_instance(app.state.bot)  # Link to MCP server

    if not settings.ADMIN_PIN_HASH.strip():
        print(
            "[BOOT] WARNING: ADMIN_PIN_HASH is not set, so dashboard sign-in "
            "is off. Set it up with: python -m utils.auth set-pin"
        )
    if settings.ADMIN_SECRET_KEY in ("", DEFAULT_ADMIN_KEY):
        print(
            "[BOOT] ADMIN_SECRET_KEY is unset or the default, so X-Admin-Key is "
            "refused: only signed-in users can control the bot."
        )

    try:
        await app.state.bot.start()
    except EngineLockedError as exc:
        # Another worker/replica owns the engine — serve the API from the
        # shared state instead of running a second trading engine.
        app.state.startup_error = str(exc)
        print(f"[BOOT] {exc}")
        print("[BOOT] API-only mode: this process will not trade.")
    except Exception as exc:
        app.state.startup_error = str(exc)
        print(f"[BOOT] Bot failed to start: {exc}")
        print("[BOOT] API-only mode: use POST /api/bot/start to retry.")

    yield

    # Shutdown (a redeploy or restart of the server): an open trade is kept,
    # not closed, and restored by the next start.
    try:
        await app.state.bot.stop(close_position=False)
    except Exception as exc:
        print(f"[BOOT] Error while stopping bot: {exc}")


app = FastAPI(
    title="Nifty 50 AI Trading Bot",
    description="Full-stack autonomous trading system for Nifty 50 index",
    version="1.0.0",
    lifespan=lifespan
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=CANDLE_RESPONSE_HEADERS.split(","),
)


# ── Health & Root ───────────────────────────────────────────────

@app.get("/")
async def root():
    return {
        "status": "Nifty 50 AI Bot running",
        "mode": "paper" if settings.PAPER_TRADING else "live",
        "version": "1.0.0"
    }


@app.get("/health")
async def health_check():
    bot: NiftyBot = app.state.bot
    active = await get_active_symbol_state()
    return {
        "status": "healthy",
        "bot_running": bot.is_running,
        "engine_leader": bot.engine_leader,
        "symbol": active["symbol"],
        "symbol_version": active["version"],
        "uptime": bot.uptime,
        "websocket_clients": len(bot.ws_clients),
        "startup_error": getattr(app.state, "startup_error", None),
    }


@app.get("/api/auth/status")
async def get_auth_status():
    """Safe Fyers session state for clients that need to reconnect."""
    return await auth_status()


def request_origin(request: Request) -> str:
    """Origin as the *browser* reached it.

    nginx terminates TLS and passes ``X-Forwarded-Proto``/``Host``, but uvicorn
    is not run with ``--proxy-headers``, so ``request.url`` alone would report
    ``http://`` and lose the public name entirely.
    """
    scheme = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    host = request.headers.get("host", "").split(",")[0].strip()
    return f"{scheme or request.url.scheme}://{host or request.url.netloc}"


@app.get("/api/auth/login")
async def begin_fyers_login(request: Request, return_to: Optional[str] = None):
    """Send the browser to Fyers when a token is missing or expired.

    ``return_to`` is the page the client wants back after login; it travels
    through OAuth ``state`` and is only honoured for origins we own.
    """
    redirect_uri = effective_redirect_uri(request_origin(request))
    if redirect_uri != settings.FYERS_REDIRECT_URI:
        print(f"[AUTH] loopback FYERS_REDIRECT_URI overridden -> {redirect_uri}")
    try:
        return RedirectResponse(get_auth_url(return_to, redirect_uri), status_code=307)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# ── Fyers Auth Callback ─────────────────────────────────────────

@app.get("/api/auth/callback")
async def fyers_auth_callback(request: Request):
    """Handle Fyers OAuth callback — exchanges auth_code for access token."""
    params = dict(request.query_params)
    auth_code = params.get("auth_code") or params.get("code")

    if not auth_code:
        return HTMLResponse(
            "<h2>Auth Failed</h2><p>No auth_code in callback.</p>",
            status_code=400,
        )

    try:
        access_token = await exchange_code_for_token(auth_code)
        full_token = f"{settings.FYERS_APP_ID}:{access_token}"
        save_token(full_token)

        # Reload settings so the running app picks up the new token
        settings.FYERS_ACCESS_TOKEN = full_token
        # The cached "is this token valid?" verdict is about the old token, and
        # the broker's HTTP session/socket still carry the old credentials.
        reset_token_probe()
        bot = getattr(app.state, "bot", None)
        if bot is not None:
            try:
                await bot.reauthenticate()
            except Exception as exc:
                print(f"[AUTH] Failed to re-arm the broker with the new token: {exc}")
            # Booted with an expired token: the engine never started, so the
            # new token alone would bring back neither ticks nor live candles.
            # (An engine stopped on purpose has no startup_error and stays off.)
            if not bot.is_running and getattr(app.state, "startup_error", None):
                try:
                    await bot.start()
                    app.state.startup_error = None
                    print("[AUTH] Engine started with the new token")
                except Exception as exc:
                    app.state.startup_error = str(exc)
                    print(f"[AUTH] Engine still cannot start: {exc}")

        # `state` travels through Fyers, so it may come back decoded (normal) or
        # still percent-encoded; accept either, but never a foreign origin.
        raw_state = params.get("state", "") or ""
        return_url = safe_return_url(raw_state) or safe_return_url(unquote(raw_state))
        if return_url:
            return RedirectResponse(return_url, status_code=302)

        return HTMLResponse(
            "<h2>Auth Successful</h2>"
            "<p>Token saved. You can close this tab and reopen the terminal.</p>",
            status_code=200,
        )
    except Exception as e:
        return HTMLResponse(
            f"<h2>Token Exchange Failed</h2><p>{e}</p>",
            status_code=500,
        )


# ── Bot Status ──────────────────────────────────────────────────

# ── Dashboard sign-in ───────────────────────────────────────────

class LoginRequest(BaseModel):
    pin: str = Field(max_length=16)


@app.post("/api/session/login")
async def session_login(body: LoginRequest, request: Request):
    """The owner's 6-digit PIN -> a session token for the dashboard's
    control calls (``Authorization: Bearer <token>``). See utils/auth.py."""
    return await login(body.pin, client_address(request))


@app.get("/api/session")
async def session_info(authorization: str = Header(default="")):
    """Until when the bearer token is signed in; 401 if it is not a live
    session."""
    session = await session_for(bearer_token(authorization))
    if session is None:
        raise HTTPException(status_code=401, detail="Not signed in")
    return session


@app.post("/api/session/logout")
async def session_logout(authorization: str = Header(default="")):
    """Ends the bearer token's session (fine if it already ended)."""
    await logout(bearer_token(authorization))
    return {"message": "Signed out"}


@app.get("/api/status")
async def get_status():
    bot: NiftyBot = app.state.bot
    active = await get_active_symbol_state()
    return {
        "running": bot.is_running,
        "uptime": bot.uptime,
        "active_trade": bot.active_trade.model_dump() if bot.active_trade else None,
        "paper_mode": settings.PAPER_TRADING,
        "today_pnl": round(bot.today_pnl, 2),
        # Today's P&L live: closed trades + the open trade's partial exits
        # and its mark at the last price (also pushed as `pnl` on /ws/live).
        "day_pnl": bot.day_pnl(),
        # Why new trades are blocked (broker position mismatch, ...), or null.
        "trading_halted": bot.trading_halted,
        "symbol": active["symbol"],
        "symbol_name": active["symbol_name"],
        "symbol_version": active["version"],
        "symbol_changed_at": active["changed_at"],
        "symbol_changed_by": active["changed_by"],
        "engine_leader": bot.engine_leader,
        "symbol_in_sync": (not bot.is_running) or (
            bot.symbol == active["symbol"] and bot.symbol_version == active["version"]
        ),
        # Session hours plus live-tick evidence (no holiday calendar).
        "market": bot.get_market_status(),
    }


@app.get("/api/config")
async def get_config():
    """The rules the engine trades by (read-only, no secrets)."""
    return public_config()


@app.get("/api/decisions")
async def get_decisions(limit: int = 50):
    """What each closed decision candle led to and why, newest first."""
    limit = max(1, min(limit, 200))
    return {"decisions": await get_recent_decisions(limit)}


@app.get("/api/decisions/summary")
async def get_decisions_summary():
    """Today's (IST) decisions of the active symbol: how many of each
    outcome, and the nearest misses (best long and short score) against the
    score threshold."""
    day = ist_now().date()
    start = datetime.combine(day, time()) - IST.utcoffset(None)
    symbol = (await get_active_symbol_state())["symbol"]
    summary = await get_decision_summary(start, start + timedelta(days=1), symbol)
    return {
        "day": day.isoformat(),
        "symbol": symbol,
        "threshold": settings.MIN_SCORE_THRESHOLD,
        **summary,
    }


@app.get("/api/stats")
async def get_stats():
    return await app.state.bot.get_trading_stats()


# ── Trades ──────────────────────────────────────────────────────

@app.get("/api/trades")
async def get_recent_trades(limit: int = 20, offset: int = 0):
    """Newest first. Page with ``offset``; a page shorter than ``limit`` is
    the last one."""
    limit = max(1, min(limit, 200))
    return await app.state.bot.get_recent_trades(limit, max(0, offset))


@app.get("/api/trades/{trade_id}")
async def get_trade(trade_id: str):
    trade = await get_trade_by_id(trade_id)
    if trade is None:
        raise HTTPException(status_code=404, detail=f"Trade {trade_id} not found")
    return trade.model_dump()


@app.get("/api/pnl/daily")
async def get_daily_pnl(days: int = 30):
    """Closed-trade P&L per IST day (the day each trade closed), oldest
    first, with the running total (equity curve) and max drawdown over all
    closed trades. Only days with a close are listed."""
    days = max(1, min(days, 366))
    return daily_pnl(await get_closed_trades(), days)


class ExitTradeRequest(BaseModel):
    # The trade the client means to close; refused if another one is open.
    trade_id: Optional[str] = Field(default=None, max_length=64)


@app.post("/api/trades/exit", dependencies=[Depends(require_admin)])
async def exit_open_trade(request: ExitTradeRequest):
    """Close the whole open trade at market now (reason ``MANUAL_EXIT``).

    409: nothing was sent (no open trade, another trade id, bot stopped,
    broker state unknown, no price yet for a paper exit). 502: the broker
    did not close all of it; the rest stays open and managed.
    """
    try:
        return await app.state.bot.exit_trade_now(request.trade_id)
    except TradeExitError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


# ── Signals ─────────────────────────────────────────────────────

@app.get("/api/signals")
async def get_recent_signals(limit: int = 20, include_wait: bool = True):
    """Newest first. ``include_wait=false``: LONG/SHORT signals only."""
    limit = max(1, min(limit, 200))
    return await app.state.bot.get_recent_signals(limit, include_wait)


# ── Candles ─────────────────────────────────────────────────────

def _header_value(value) -> str:
    """HTTP header values must be ASCII — escape anything exotic."""
    return str(value).encode("ascii", "backslashreplace").decode("ascii")


def _candle_headers(result: dict) -> dict:
    return {
        "X-Symbol": _header_value(result["symbol"]),
        "X-Symbol-Name": _header_value(result["symbol_name"]),
        "X-Active-Symbol": _header_value(result["active_symbol"]),
        "X-Symbol-Version": _header_value(result["symbol_version"]),
        "X-Timeframe": _header_value(result["timeframe"]),
        "X-Data-Source": _header_value(result["source"]),
    }


async def _load_candles(
    timeframe: str, limit: int, symbol: str, end_time: Optional[str]
) -> dict:
    bot: NiftyBot = app.state.bot
    tf = (timeframe or "").strip()
    value = (symbol or "").strip()
    if not value:
        raise HTTPException(status_code=422, detail="symbol is required")
    if not tf:
        raise HTTPException(status_code=422, detail="timeframe is required")
    try:
        return await bot.get_candles(
            timeframe=tf, limit=limit, symbol=value, end_time=end_time
        )
    except ValueError as exc:  # SymbolValidationError subclasses ValueError
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/api/candles")
async def get_candles(
    response: Response,
    symbol: str,
    timeframe: str,
    limit: int = 100,
    end_time: Optional[str] = None,
):
    """
    Candles for ``symbol`` on ``timeframe`` — both supplied by the client.

    Neither the instrument nor the interval is inferred server-side: the FE
    decides what it renders, and every candle carries
    ``symbol``/``symbol_name``/``timeframe`` plus response headers so a client
    can detect a change instead of silently rendering mismatched data.
    """
    result = await _load_candles(timeframe, limit, symbol, end_time)
    for key, value in _candle_headers(result).items():
        response.headers[key] = value
    return result["candles"]


@app.get("/api/candles/range")
async def get_candles_range(
    symbol: str,
    timeframe: str,
    start: str,
    end: Optional[str] = None,
):
    """Every candle between ``start`` and ``end`` (ISO, default now) - no
    candle-count limit. Same envelope as /api/candles/detail."""
    if not (symbol or "").strip():
        raise HTTPException(status_code=422, detail="symbol is required")
    if not (timeframe or "").strip():
        raise HTTPException(status_code=422, detail="timeframe is required")
    try:
        return await app.state.bot.get_candles_range(
            symbol=symbol.strip(), timeframe=timeframe.strip(), start=start, end=end
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/api/candles/detail")
async def get_candles_detail(
    symbol: str,
    timeframe: str,
    limit: int = 100,
    end_time: Optional[str] = None,
):
    """Same data as /api/candles plus the full envelope (coverage, source, error)."""
    return await _load_candles(timeframe, limit, symbol, end_time)


@app.get("/api/structure")
async def get_market_structure(
    symbol: str,
    timeframe: str,
    since: Optional[str] = None,
    strength: int = 3,
):
    """HH/HL/LH/LL swings, BOS/CHoCH and S/R zones from every *closed* candle
    since ``STRUCTURE_START`` (no candle limit).

    Confirmed structure never changes once returned. ``since`` (ISO time)
    only trims the swings/breaks sent back to what a chart starting there can
    show. ``watch`` holds the levels a chart may preview the forming candle
    against.
    """
    if not (symbol or "").strip():
        raise HTTPException(status_code=422, detail="symbol is required")
    if not (timeframe or "").strip():
        raise HTTPException(status_code=422, detail="timeframe is required")
    try:
        return await app.state.bot.get_structure(
            symbol=symbol.strip(), timeframe=timeframe.strip(), since=since, strength=strength
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ── Market Context ──────────────────────────────────────────────

@app.get("/api/market-context")
async def get_market_context():
    return await app.state.bot.get_market_context()


# ── Symbol Management ───────────────────────────────────────

@app.get("/api/symbols")
async def get_available_symbols():
    """Return the list of available instruments for trading."""
    default_wl = watchlist_manager.create_default("default")
    return {
        "symbols": [item.to_dict() for item in default_wl.items]
    }


class SetActiveSymbolRequest(BaseModel):
    symbol: str
    symbol_name: str = ""
    changed_by: str = Field(default="api", max_length=64)


@app.get("/api/symbols/active")
async def get_active_symbol():
    """
    The active trading symbol, read from the shared state.

    Every process answers from the same record, so repeated polls can never
    flip between instruments. ``version`` increments on every change.
    """
    bot: NiftyBot = app.state.bot
    return await bot.get_symbol()


@app.post("/api/symbols/active", dependencies=[Depends(require_admin)])
async def set_active_symbol(request: SetActiveSymbolRequest):
    """Set the active trading symbol (persisted, versioned, audited)."""
    bot: NiftyBot = app.state.bot
    try:
        return await bot.set_symbol(
            request.symbol,
            request.symbol_name,
            changed_by=request.changed_by,
        )
    except SymbolConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except SymbolValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/api/symbols/history")
async def get_symbol_history(limit: int = 20):
    """Audit trail of active-symbol changes (who/when/why)."""
    limit = max(1, min(limit, 200))
    return {"changes": await get_symbol_change_history(limit)}


@app.get("/api/scanner")
async def get_scanner():
    """The watchlist ranked by what the decision engine makes of each
    symbol's newest closed 15m candle. Scanned at every 15m close while the
    engine runs; read-only (nothing is traded from here)."""
    bot: NiftyBot = app.state.bot
    return {**bot.scanner.snapshot(), "bot_running": bot.is_running}


@app.post("/api/scanner/refresh", status_code=202, dependencies=[Depends(require_admin)])
async def refresh_scanner():
    """Scan the watchlist again now (the dashboard's refresh button). The scan
    runs in the background; GET /api/scanner shows ``scanning`` until it is
    done. It only scores: the bot's symbol, open trade and risk limits are
    untouched. 409 while the engine is stopped or a scan is running, 429
    within a minute of the previous refresh."""
    bot: NiftyBot = app.state.bot
    if not bot.is_running:
        raise HTTPException(status_code=409, detail="The scanner runs while the bot runs: start the bot")
    state, wait = bot.scanner.request_scan()
    if state == "scanning":
        raise HTTPException(status_code=409, detail="A scan is already running")
    if state == "cooldown":
        seconds = max(1, math.ceil(wait))
        raise HTTPException(
            status_code=429,
            detail=f"The watchlist was just rescanned: try again in {seconds}s",
            headers={"Retry-After": str(seconds)},
        )
    return {"message": "Scanning the watchlist", **bot.scanner.snapshot(), "bot_running": True}


@app.get("/api/instruments/search")
async def search_instruments(q: str = "", limit: int = 20):
    """Instruments the watchlist can hold (Nifty 50, Bank Nifty, the Nifty
    100 and F&O stocks) matching ``q``; each says if it is already in."""
    try:
        await instrument_book.load()
    except InstrumentError as exc:
        raise HTTPException(status_code=503, detail=f"Instrument list unavailable: {exc}")
    held = set(watchlist_manager.symbols)
    results = instrument_book.search(q[:40], max(1, min(limit, 50)))
    return {"results": [{**i.to_dict(), "in_watchlist": i.symbol in held} for i in results]}


class WatchlistSymbolRequest(BaseModel):
    symbol: str = Field(max_length=40)


@app.post("/api/watchlist", dependencies=[Depends(require_admin)])
async def add_watchlist_symbol(request: WatchlistSymbolRequest):
    """Add an instrument (from /api/instruments/search) to the watchlist."""
    try:
        return await app.state.bot.add_to_watchlist(request.symbol)
    except WatchlistError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@app.delete("/api/watchlist", dependencies=[Depends(require_admin)])
async def remove_watchlist_symbol(symbol: str):
    """Remove ``symbol`` from the watchlist (not the traded one)."""
    try:
        return await app.state.bot.remove_from_watchlist(symbol)
    except WatchlistError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@app.get("/api/watchlist")
async def get_watchlist():
    """Return all watchlist symbols with live quotes."""
    bot: NiftyBot = app.state.bot
    return {"quotes": bot.get_watchlist_quotes()}


# ── Bot Control ─────────────────────────────────────────────────

@app.post("/api/bot/start", dependencies=[Depends(require_admin)])
async def start_bot():
    bot: NiftyBot = app.state.bot
    if bot.is_running:
        return {"message": "Bot is already running", "uptime": bot.uptime}
    
    try:
        await bot.start()
    except EngineLockedError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    app.state.startup_error = None
    return {"message": "Bot started", "uptime": bot.uptime, "symbol": bot.symbol}


@app.post("/api/bot/stop", dependencies=[Depends(require_admin)])
async def stop_bot():
    bot: NiftyBot = app.state.bot
    if not bot.is_running:
        return {"message": "Bot is not running"}
    
    await bot.stop()
    return {"message": "Bot stopped", "today_pnl": round(bot.today_pnl, 2)}


@app.post("/api/bot/restart", dependencies=[Depends(require_admin)])
async def restart_bot():
    bot: NiftyBot = app.state.bot
    if bot.is_running:
        await bot.stop()
    try:
        await bot.start()
    except EngineLockedError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    app.state.startup_error = None
    return {"message": "Bot restarted", "uptime": bot.uptime, "symbol": bot.symbol}


# ── Risk Manager ────────────────────────────────────────────────

@app.get("/api/risk/status")
async def get_risk_status():
    rm = app.state.bot.risk_manager
    can_trade, reason = await rm.can_trade()
    return {
        "can_trade": can_trade,
        "reason": reason,
        "daily_pnl": round(rm.daily_pnl, 2),
        "weekly_pnl": round(rm.weekly_pnl, 2),
        "trades_today": rm.trades_today,
        "consecutive_losses": rm.consecutive_losses,
        # Naive UTC like every other time the API serves (the risk manager
        # keeps IST wall-clock time internally).
        "cooldown_until": (
            (rm.cooldown_until - IST.utcoffset(None)).isoformat()
            if rm.cooldown_until
            else None
        ),
        # The limits the gate checks the values above against.
        "daily_loss_limit": round(rm.daily_loss_limit, 2),
        "weekly_loss_limit": round(rm.weekly_loss_limit, 2),
        "max_trades_per_day": rm.max_trades_per_day,
        "losses_today": rm.losses_today,
        "max_losses_per_day": settings.MAX_LOSSES_PER_DAY,
        "balance": round(rm.balance, 2) if rm.balance is not None else None,
        "drawdown_base": round(rm.drawdown_base if rm.drawdown_base is not None else settings.CAPITAL, 2),
        "max_drawdown": settings.MAX_DRAWDOWN,
    }


@app.post("/api/risk/drawdown/reset", dependencies=[Depends(require_admin)])
async def reset_drawdown():
    """Lift the account stop: the drawdown is measured from the current
    balance from now on."""
    return await app.state.bot.reset_drawdown()


# ── WebSocket Live Feed ─────────────────────────────────────────

@app.websocket("/ws/live")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    bot: NiftyBot = app.state.bot
    bot.add_websocket_client(websocket)
    try:
        # Tell the client which instrument it is looking at right away, so it
        # never has to guess (and can detect later `symbol_changed` events).
        await websocket.send_json({
            "type": "hello",
            "server_time": datetime.now().isoformat(),
            "active_symbol": await bot.get_symbol(),
        })
        while True:
            # Keep connection alive, bot pushes data automatically
            # Can also handle client commands here
            data = await websocket.receive_text()
            # Echo back or handle commands
            await websocket.send_json({"type": "ack", "received": data})
    except WebSocketDisconnect:
        bot.remove_websocket_client(websocket)
    except Exception:
        bot.remove_websocket_client(websocket)


# ── MCP Server Mount ────────────────────────────────────────────

app.mount("/mcp", mcp_app)


# ── Flutter Web Build (optional) ────────────────────────────────

# Only mount if build directory exists
import os
flutter_build_path = "flutter_client/build/web"
if os.path.exists(flutter_build_path):
    app.mount("/", StaticFiles(directory=flutter_build_path, html=True), name="static")
