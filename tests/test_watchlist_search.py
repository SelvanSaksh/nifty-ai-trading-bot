"""Watchlist search and editing (Nifty 50, Bank Nifty, the Nifty 100 and
F&O stocks; saved in the database), and every instrument's own price step
for stops and targets."""
from pathlib import Path

import pytest

import trade_rules
from config import Settings, settings
from database import init_db
from decision_engine import trade_levels
from features.instruments import (
    InstrumentBook, InstrumentError, instrument_book, parse_cm, parse_fno_stocks, parse_nifty100,
)
from features.watchlist import DEFAULT_SYMBOLS, WatchlistError, watchlist_manager
from models.enums import Direction, TradeStatus
from tests.conftest import cm_row, fo_row
from tests.test_stop_loss import analysis, zone
from tests.test_trading_safety import T0, enter, live_bot, make_signal, make_trade, paper_bot  # noqa: F401

# Rows as the real Fyers files have them (Dec 2026).
CM_RELIANCE = ("10100000002885,RELIANCE INDUSTRIES LTD,0,1,0.1,INE002A01018,0915-1540|1815-1915:,"
               "2026-12-14,,NSE:RELIANCE-EQ,10,10,2885,RELIANCE,2885,-1.0,XX,10100000002885,None,1,3.7")
FO_RELIANCE = ("101126122959097,RELIANCE 29 Dec 26 FUT,13,500,0.1,,0915-1545|1815-1915:,2026-12-14,"
               "1798539300,NSE:RELIANCE26DECFUT,10,11,59097,RELIANCE,2885,-1.0,XX,10100000002885,None,0,0.0")
NIFTY100 = ("Company Name,Industry,Symbol,Series,ISIN Code\n"
            "Reliance Industries Ltd.,Oil Gas,RELIANCE,EQ,INE002A01018\n"
            "Vedanta Aluminium Ltd.,Metals,VAML,EQ,INE000000000\n")


def is_on_step(price, tick):
    return abs(round(price / tick) * tick - price) < 1e-9


# ── Parsing the real files ────────────────────────────────────────

def test_the_cash_market_master_gives_name_and_step():
    [stock] = parse_cm(CM_RELIANCE).values()
    assert (stock.symbol, stock.name, stock.tick_size) == ("NSE:RELIANCE-EQ", "RELIANCE INDUSTRIES LTD", 0.1)


def test_stock_futures_mark_the_fno_list():
    assert parse_fno_stocks(FO_RELIANCE) == {"RELIANCE"}
    # Index futures (type 11) and options (14, 15) are not stocks.
    index_future = FO_RELIANCE.replace(",13,500,", ",11,65,").replace(",RELIANCE,2885,", ",NIFTY,2885,")
    assert parse_fno_stocks(index_future) == set()


def test_the_nifty100_list():
    assert parse_nifty100(NIFTY100) == {"RELIANCE", "VAML"}


# ── The universe ──────────────────────────────────────────────────

def book(tmp_path, cm, fno, n100, fail_n100=False):
    async def f_cm():
        return cm

    async def f_fno():
        return fno

    async def f_n100():
        if fail_n100:
            raise InstrumentError("niftyindices.com down")
        return n100

    return InstrumentBook(f_cm, f_fno, f_n100, data_dir=tmp_path)


async def test_the_universe_is_indices_nifty100_and_fno_stocks(tmp_path):
    cm = "\n".join([CM_RELIANCE, cm_row("VAML", "VEDANTA ALUMINIUM"), cm_row("TATASTEEL", "TATA STEEL"),
                    cm_row("SMALLCO", "SMALL CO", 0.01)])
    fno = "\n".join([FO_RELIANCE, fo_row("TATASTEEL")])
    b = book(tmp_path, cm, fno, NIFTY100)
    assert await b.load() == 5
    assert b.get("NSE:NIFTY50-INDEX").instrument_type == "INDEX"
    assert b.get("NSE:NIFTYBANK-INDEX") is not None
    r = b.get("NSE:RELIANCE-EQ")
    assert (r.fno, r.nifty100, r.tick_size) == (True, True, 0.1)
    assert (b.get("NSE:VAML-EQ").fno, b.get("NSE:VAML-EQ").nifty100) == (False, True)
    assert b.get("NSE:TATASTEEL-EQ").fno is True
    assert b.get("NSE:SMALLCO-EQ") is None              # neither: not offered
    # ...but its price step is still known.
    assert b.tick_size("NSE:SMALLCO-EQ") == 0.01


async def test_an_old_nifty100_copy_is_used_when_the_download_fails(tmp_path):
    (tmp_path / "nifty100.csv").write_text(NIFTY100, "utf-8")
    import os
    os.utime(tmp_path / "nifty100.csv", (0, 0))          # 1970: not today's
    b = book(tmp_path, CM_RELIANCE + "\n" + cm_row("VAML", "VEDANTA"), FO_RELIANCE, "", fail_n100=True)
    await b.load()
    assert b.get("NSE:VAML-EQ") is not None


async def test_without_a_nifty100_list_the_fno_stocks_remain(tmp_path):
    b = book(tmp_path, CM_RELIANCE + "\n" + cm_row("VAML", "VEDANTA"), FO_RELIANCE, "", fail_n100=True)
    await b.load()
    assert (b.get("NSE:RELIANCE-EQ") is not None, b.get("NSE:VAML-EQ")) == (True, None)


async def test_without_the_cash_master_there_is_no_list(tmp_path):
    async def down():
        raise OSError("no network")

    async def fno():
        return FO_RELIANCE

    b = InstrumentBook(down, fno, down, data_dir=tmp_path)
    with pytest.raises(InstrumentError):
        await b.load()
    assert not b.loaded
    assert b.tick_size("NSE:RELIANCE-EQ") == 0.05       # unknown: the default


async def test_search_ranks_symbol_matches_first():
    names = lambda q: [i.symbol for i in instrument_book.search(q)]  # noqa: E731
    assert names("tatasteel") == ["NSE:TATASTEEL-EQ"]
    assert names("TATA") == ["NSE:TATASTEEL-EQ"]          # symbol prefix
    assert names("steel") == ["NSE:TATASTEEL-EQ"]         # a word of the name
    assert names("nifty")[:2] == ["NSE:NIFTY50-INDEX", "NSE:NIFTYBANK-INDEX"]
    assert names("small") == []                           # not offered
    assert names("") == []


# ── The saved watchlist ───────────────────────────────────────────

def test_the_defaults():
    assert [s for s, *_ in DEFAULT_SYMBOLS][:2] == ["NSE:NIFTY50-INDEX", "NSE:NIFTYBANK-INDEX"]
    assert "NSE:FINNIFTY-INDEX" not in [s for s, *_ in DEFAULT_SYMBOLS]
    assert Settings.model_fields["MAX_WATCHLIST_SIZE"].default == 30


async def test_a_new_database_gets_the_defaults_and_edits_are_saved(db_path):
    await init_db()
    items = await watchlist_manager.load()
    assert [i.symbol for i in items] == [s for s, *_ in DEFAULT_SYMBOLS]
    await watchlist_manager.add_symbol("NSE:TATASTEEL-EQ", "Tata Steel", "EQUITY", limit=30)
    await watchlist_manager.remove_symbol("NSE:ITC-EQ")
    watchlist_manager._items = []                         # as after a restart
    symbols = [i.symbol for i in await watchlist_manager.load()]
    assert symbols[-1] == "NSE:TATASTEEL-EQ" and "NSE:ITC-EQ" not in symbols


async def test_the_watchlist_has_a_limit_and_no_duplicates(db_path):
    await init_db()
    await watchlist_manager.load()
    with pytest.raises(WatchlistError, match="already in the watchlist"):
        await watchlist_manager.add_symbol("NSE:TCS-EQ", "TCS", "EQUITY", limit=30)
    with pytest.raises(WatchlistError, match="full"):
        await watchlist_manager.add_symbol("NSE:MRF-EQ", "Mrf", "EQUITY", limit=len(DEFAULT_SYMBOLS))


# ── The engine ────────────────────────────────────────────────────

async def test_an_added_stock_is_quoted_and_can_be_traded(paper_bot):
    paper_bot.is_running = True
    subscribed = []

    async def subscribe(symbols):
        subscribed.append(list(symbols))

    paper_bot.broker.subscribe_ticks = subscribe
    added = await paper_bot.add_to_watchlist("nse:tatasteel-eq")
    assert (added["symbol"], added["name"], added["tick_size"]) == ("NSE:TATASTEEL-EQ", "Tata Steel Limited", 0.01)
    assert "NSE:TATASTEEL-EQ" in subscribed[-1]
    assert ("NSE:TATASTEEL-EQ", "Tata Steel Limited", "EQUITY") in paper_bot._scan_symbols()
    paper_bot._validate_tradable_symbol("NSE:TATASTEEL-EQ")  # no longer refused
    paper_bot.is_running = False


async def test_only_offered_instruments_can_be_added(paper_bot):
    with pytest.raises(WatchlistError) as refused:
        await paper_bot.add_to_watchlist("NSE:SMALLCO-EQ")
    assert refused.value.status == 400
    assert "Nifty 100 / F&O stocks" in str(refused.value)


async def test_the_traded_symbol_cannot_be_removed(paper_bot):
    with pytest.raises(WatchlistError, match="the bot trades"):
        await paper_bot.remove_from_watchlist(paper_bot.symbol)


async def test_a_removed_symbol_keeps_its_ticks_for_the_chart(paper_bot):
    paper_bot.is_running = True
    gone = []

    async def unsubscribe(symbols):
        gone.extend(symbols)

    paper_bot.broker.unsubscribe_ticks = unsubscribe
    paper_bot._all_symbols = ["NSE:ITC-EQ", paper_bot.symbol]
    paper_bot.watchlist_quotes["NSE:ITC-EQ"] = {"ltp": 400}
    result = await paper_bot.remove_from_watchlist("NSE:ITC-EQ")
    # Off the list and the scan...
    assert "NSE:ITC-EQ" not in result["symbols"]
    assert "NSE:ITC-EQ" not in [s for s, *_ in paper_bot._scan_symbols()]
    assert "NSE:ITC-EQ" not in [q["symbol"] for q in paper_bot.get_watchlist_quotes()]
    # ...but its live ticks go on (a chart left on it stays live).
    assert gone == [] and "NSE:ITC-EQ" in paper_bot._all_symbols
    paper_bot.is_running = False


# ── The API ───────────────────────────────────────────────────────

def test_search_and_edit_through_the_api(client):
    found = client.get("/api/instruments/search", params={"q": "tata"}).json()["results"]
    assert [(r["symbol"], r["in_watchlist"], r["tick_size"]) for r in found] == [("NSE:TATASTEEL-EQ", False, 0.01)]
    assert client.get("/api/instruments/search", params={"q": "TCS"}).json()["results"][0]["in_watchlist"] is True

    assert client.post("/api/watchlist", json={"symbol": "NSE:TATASTEEL-EQ"}).status_code == 200
    symbols = [i["symbol"] for i in client.get("/api/symbols").json()["symbols"]]
    assert "NSE:TATASTEEL-EQ" in symbols
    # The bot can now be switched to it.
    assert client.post("/api/symbols/active", json={"symbol": "NSE:TATASTEEL-EQ"}).status_code == 200
    # ...and then it cannot be removed.
    assert client.delete("/api/watchlist", params={"symbol": "NSE:TATASTEEL-EQ"}).status_code == 409
    assert client.delete("/api/watchlist", params={"symbol": "NSE:ITC-EQ"}).status_code == 200
    assert client.post("/api/watchlist", json={"symbol": "NSE:SMALLCO-EQ"}).status_code == 400


def test_editing_needs_the_admin_key(db_path):
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app) as anonymous:
        assert anonymous.post("/api/watchlist", json={"symbol": "NSE:MRF-EQ"}).status_code in (401, 403)
        assert anonymous.delete("/api/watchlist", params={"symbol": "NSE:ITC-EQ"}).status_code in (401, 403)


# ── Each instrument's own price step ──────────────────────────────

@pytest.mark.parametrize("tick", [0.01, 0.1, 0.5, 1.0, 5.0])
def test_levels_are_on_the_instruments_step(tick):
    a = analysis([zone("support", 1393, 1395)])
    a["tick_size"] = tick
    levels = trade_levels(Direction.LONG, a)
    for price in (levels.stop, levels.target_1, levels.target_2, levels.target_3):
        assert is_on_step(price, tick), (price, tick)
    # T1 never under 1.5 x the (stepped) risk.
    assert levels.target_1 - 1400 >= 1.5 * (1400 - levels.stop) - 1e-9


def test_a_tenth_rupee_stock_does_not_get_a_005_stop():
    a = analysis([zone("support", 1393.27, 1395)])      # stop 1393.27 - 0.5 = 1392.77
    a["tick_size"] = 0.1
    assert trade_levels(Direction.LONG, a).stop == 1392.8   # not 1392.75 (off the step)


def test_entry_and_trailing_use_the_step():
    s = make_signal(stop=790.0)
    s.price, s.tick_size = 800.0, 0.1
    t1, t2, t3 = trade_rules.entry_levels(s, 803.3)       # risk 13.3: 1.5R = 19.95
    assert t1 == 823.3 and all(is_on_step(t, 0.1) for t in (t1, t2, t3))
    t = make_trade(entry_price=1003.0, stop_loss=990.0, target_1=1022.5, tick_size=5.0)
    assert trade_rules.breakeven_stop(t) == 1005.0
    t.status = TradeStatus.PARTIAL_1
    assert trade_rules.t1_lock_stop(t) == 1020.0


async def test_the_engine_puts_the_stocks_step_on_the_trade(paper_bot):
    s = make_signal(stop=790.0)
    s.tick_size = 0.1
    await enter(paper_bot, s)
    assert paper_bot.active_trade.tick_size == 0.1


async def test_the_engine_reads_the_step_for_its_symbol(paper_bot):
    paper_bot.symbol = "NSE:MRF-EQ"
    from models.candle import Candle

    async def analyze(c):
        return {"candle": c}

    async def no_chart(*_a, **_k):
        return None

    paper_bot.analyzer.analyze = analyze
    paper_bot.get_structure = no_chart
    a = await paper_bot._analyze_closed(Candle(timestamp=T0, open=1, high=1, low=1, close=1, volume=0))
    assert a["tick_size"] == 5.0


async def test_a_live_stock_entry_needs_the_step(live_bot, monkeypatch):
    monkeypatch.setattr(instrument_book, "_universe", {})
    reason = await enter(live_bot)
    assert reason.startswith("Not entered: the price step of NSE:SBIN-EQ is unknown")
    assert live_bot.active_trade is None


# ── Option contracts are unsubscribed after the trade ─────────────

async def test_a_closed_option_trade_stops_its_contract_ticks(option_bot, monkeypatch):
    from tests.test_index_options import CALL, signal as option_signal

    monkeypatch.setattr(settings, "CAPITAL", 500_000.0)
    await option_bot._enter_trade(option_signal(), 51012.0)
    assert CALL in option_bot._option_symbols
    option_bot.is_running = True
    gone = []

    async def unsubscribe(symbols):
        gone.extend(symbols)

    option_bot.broker.unsubscribe_ticks = unsubscribe
    option_bot.broker.quotes[CALL] = {"ltp": 420.0, "bid": 419.5, "ask": 420.5}
    await option_bot._manage_trade(51240.0, T0)
    assert option_bot.active_trade is None
    assert gone == [CALL] and CALL not in option_bot._option_symbols
    option_bot.is_running = False


from tests.test_index_options import option_bot  # noqa: E402,F401  (fixture)
