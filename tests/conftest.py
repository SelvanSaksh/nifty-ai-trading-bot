"""Shared fixtures: isolated database, offline news source, app client."""
from datetime import datetime

import pytest


#: The capital the trade-mechanics tests are written for (₹1,000 risk at
#: 1%). The shipped default is 18,000;
#: a test that needs another figure patches settings.CAPITAL itself.
TEST_CAPITAL = 100_000.0


@pytest.fixture(autouse=True)
def _test_capital(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "CAPITAL", TEST_CAPITAL)


@pytest.fixture(autouse=True)
def _no_entry_filters(monkeypatch):
    """The sideways and S/R filters ship on, but most tests feed hand-made
    setups without market structure or ADX, which the filters (rightly)
    refuse. Tests of the filters switch them back on; test_entry_filters.py
    checks the shipped defaults."""
    from config import settings

    monkeypatch.setattr(settings, "SIDEWAYS_FILTER", False)
    monkeypatch.setattr(settings, "SR_FILTER", False)


@pytest.fixture(autouse=True)
def _no_candle_exits_or_charges(monkeypatch):
    """The structure-break exit, the time stop and booked charges ship on,
    but the trade-mechanics tests are written for gross P&L and trades that
    live through any number of candle closes. tests/test_exits.py switches
    them back on and checks the shipped defaults."""
    from config import settings

    monkeypatch.setattr(settings, "REVERSAL_EXIT", False)
    monkeypatch.setattr(settings, "TIME_STOP_CANDLES", 0)
    monkeypatch.setattr(settings, "BOOK_CHARGES", False)
    # Sized on CAPITAL, not on the balance earlier trades of a test leave.
    monkeypatch.setattr(settings, "SIZE_ON_BALANCE", False)
    # Risk rules written for trades that run to the price stop and days of
    # several losses (tests/test_risk_rules.py checks them).
    monkeypatch.setattr(settings, "MAX_LOSSES_PER_DAY", 0)
    monkeypatch.setattr(settings, "MAX_DRAWDOWN", 0.0)
    monkeypatch.setattr(settings, "RUPEE_STOP_MULTIPLE", 0.0)


@pytest.fixture(autouse=True)
def _offline_news(monkeypatch):
    """Keep the suite off the network (RSS is only used for news blackouts)."""
    async def _noop(self):
        self._events = []
        self._last_fetch = datetime.now()

    monkeypatch.setattr("features.news.NewsMonitor._fetch_news", _noop)
    # Tests must stay deterministic and offline. Production defaults to Fyers.
    from config import settings
    monkeypatch.setattr(settings, "BROKER_MODE", "mock")


@pytest.fixture(autouse=True)
def _no_background_scans(monkeypatch):
    """The engine's watchlist scanner loop stays idle in tests (a scan of the
    whole watchlist on the mock broker's random candles); tests call
    ``Scanner.scan`` / ``scan_if_due`` directly."""
    import asyncio

    async def _idle(self):
        await asyncio.Event().wait()

    monkeypatch.setattr("scanner.Scanner.run", _idle)


@pytest.fixture(autouse=True)
def _fresh_login_lockout():
    """Wrong-password lockouts are process-wide: start each test clean."""
    from utils.auth import global_login_throttle, login_throttle

    login_throttle.clear()
    global_login_throttle.clear()
    yield
    login_throttle.clear()
    global_login_throttle.clear()


TEST_ADMIN_KEY = "test-admin-key"


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    """Point the app at a throwaway database + engine lock per test."""
    from config import settings

    path = tmp_path / "trades.db"
    monkeypatch.setattr(settings, "DB_PATH", str(path))
    # Mutating endpoints (bot start/stop/restart, symbol switch) require this
    # header; give tests a known, non-default key so require_admin has
    # something real to check against.
    monkeypatch.setattr(settings, "ADMIN_SECRET_KEY", TEST_ADMIN_KEY)
    return path


@pytest.fixture()
def client(db_path):
    """FastAPI test client with lifespan (bot engine) running, pre-authenticated."""
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app, headers={"X-Admin-Key": TEST_ADMIN_KEY}) as test_client:
        yield test_client


@pytest.fixture()
def fast_client(db_path, monkeypatch):
    """Same as ``client`` but with a fast symbol-reconcile loop."""
    from fastapi.testclient import TestClient

    from bot import NiftyBot

    monkeypatch.setattr(NiftyBot, "RECONCILE_INTERVAL", 0.15)
    import main

    with TestClient(main.app, headers={"X-Admin-Key": TEST_ADMIN_KEY}) as test_client:
        yield test_client
