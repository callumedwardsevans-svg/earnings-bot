"""scripts/e_live.py end to end against a simulated broker and clock, including 27-30 November 2026."""

import importlib.util
import json
import sys

import pandas as pd
import pytest

from earnings_bot import journal
from earnings_bot.config import PROJECT_ROOT
from earnings_bot.live import submitter

from .test_schedule import CLOSES, SESSIONS

NY = "America/New_York"
PRICE = 730.0


class Clock:
    now = pd.Timestamp("2026-11-27 10:00", tz=NY)


class SimBroker:
    """Orders sent while the market is shut wait for the next open, as on Alpaca."""

    def __init__(self, qty=0, equity=10_000.0):
        self.qty, self.equity, self.book = qty, equity, []

    def account(self):
        return {"equity": self.equity, "last_equity": self.equity, "cash": self.equity - self.qty * PRICE,
                "status": "ACTIVE", "trading_blocked": False}

    def positions(self):
        return {"SPY": {"qty": self.qty}} if self.qty else {}

    def market_is_open(self):
        d = pd.Timestamp(Clock.now.date())
        t = Clock.now.tz_localize(None)
        return d in SESSIONS and d + pd.Timedelta(hours=9, minutes=30) <= t < CLOSES[d]

    def orders(self, status="all", after=None, symbols=None):
        return list(self.book)

    def order_by_client_id(self, cid):
        return next((o for o in self.book if o["client_order_id"] == cid), None)

    def submit_market(self, symbol, qty, side, tif, cid):
        assert self.order_by_client_id(cid) is None, "duplicate client order id"
        o = {"id": cid, "client_order_id": cid, "symbol": symbol, "side": side, "qty": float(qty), "filled_qty": 0.0,
             "filled_avg_price": None, "status": "accepted", "legs": []}
        self.book.append(o)
        if self.market_is_open():
            self.fill()
        return o

    def cancel(self, oid):
        next(o for o in self.book if o["id"] == oid)["status"] = "canceled"

    def fill(self):
        for o in self.book:
            if o["status"] == "accepted":
                self.qty += int(o["qty"]) * (1 if o["side"] == "buy" else -1)
                o.update(status="filled", filled_qty=o["qty"], filled_avg_price=PRICE)


@pytest.fixture
def e_live(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("e_live_script", PROJECT_ROOT / "scripts" / "e_live.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    (tmp_path / "journal").mkdir()
    monkeypatch.setattr(m, "STATE_DIR", tmp_path / "journal")
    monkeypatch.setattr(m, "PLAN_DIR", tmp_path / "plans")
    monkeypatch.setattr(m, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(journal, "ORDER_LOG", tmp_path / "orders.jsonl")
    monkeypatch.setattr(m, "load_settings", lambda: None)
    monkeypatch.setattr(m, "make_trading_client", lambda s: None)
    monkeypatch.setattr(m, "make_trading_client_e", lambda s: None)
    monkeypatch.setattr(m.calendar, "load_sessions", lambda c=None: SESSIONS)
    monkeypatch.setattr(m.calendar, "session_closes", lambda: CLOSES)
    monkeypatch.setattr(m, "kill_switch_active", lambda: False)

    class Pd:  # pandas with a clock we control
        def __getattr__(self, k):
            return getattr(pd, k)

        class Timestamp(pd.Timestamp):
            def __new__(cls, *a, **k):
                return pd.Timestamp(*a, **k)

            @staticmethod
            def now(tz=None):
                return Clock.now

    monkeypatch.setattr(m, "pd", Pd())
    monkeypatch.setattr(m._time, "sleep", lambda s: setattr(Clock, "now", Clock.now + pd.Timedelta(seconds=s)))

    def bars(_settings):
        idx = SESSIONS[SESSIONS <= pd.Timestamp(Clock.now.date())]
        # alternate up/down days: a trend-out, higher-volatility series, so the base target is well below 1
        close = pd.Series([PRICE * (1.012 if i % 2 else 1.0) for i in range(len(idx))], index=idx)
        return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1e6})

    monkeypatch.setattr(m, "spy_closes", bars)

    def run(broker, job, when):
        Clock.now = pd.Timestamp(when, tz=NY)
        monkeypatch.setattr(m, "AlpacaBroker", lambda c: broker)
        monkeypatch.setattr(sys, "argv", ["e_live.py", job, "--send"])
        return m.main()

    run.module = m
    run.tmp = tmp_path
    return run


def exposure(b):
    return b.qty * PRICE / b.equity


def test_half_day_order_is_sent_before_the_early_close(e_live):
    b = SimBroker(qty=5)
    assert e_live(b, "close", "2026-11-27 09:45") == 0
    assert Clock.now.strftime("%H:%M") == "12:58"
    assert b.order_by_client_id("E-20261127-close")["status"] == "filled"
    assert 0.9 < exposure(b) <= 1.0


def test_close_job_refuses_after_an_early_close(e_live):
    b = SimBroker(qty=5)
    assert e_live(b, "close", "2026-11-27 15:16") == 1  # when it ran on the day
    assert not b.book


def test_replay_27_to_30_november_stays_within_100_percent(e_live):
    """Even with the stray order already queued over the weekend, Monday must not buy it again."""
    b = SimBroker(qty=5)
    b.book.append({"id": "x", "client_order_id": "E-20261127-close", "symbol": "SPY", "side": "buy", "qty": 8.0,
                   "filled_qty": 0.0, "filled_avg_price": None, "status": "accepted", "legs": []})
    assert e_live(b, "morning", "2026-11-30 08:06") == 0
    b.fill()
    assert b.qty == 13 and exposure(b) <= 1.0  # was 21 shares, 154%


def test_evening_cancels_an_order_left_over_after_the_close(e_live):
    b = SimBroker(qty=5)
    b.book.append({"id": "x", "client_order_id": "E-20261127-close", "symbol": "SPY", "side": "buy", "qty": 8.0,
                   "filled_qty": 0.0, "filled_avg_price": None, "status": "accepted", "legs": []})
    assert e_live(b, "evening", "2026-11-27 18:01") == 3
    assert b.book[0]["status"] == "canceled"


def test_repeating_a_job_sends_nothing_new(e_live):
    b = SimBroker(qty=0)
    assert e_live(b, "morning", "2026-12-01 07:00") == 0
    n = len(b.book)
    assert n == 1
    assert e_live(b, "morning", "2026-12-01 07:30") == 0
    assert len(b.book) == n


def test_evening_after_midnight_logs_the_right_session(e_live):
    b = SimBroker(qty=5)
    assert e_live(b, "evening", "2026-12-15 04:49") == 0
    daily = pd.read_csv(e_live.tmp / "journal" / "setup_e_daily_live.csv")
    assert list(daily.date) == ["2026-12-14"]


def test_evening_flags_exposure_above_the_cap(e_live):
    assert e_live(SimBroker(qty=21), "evening", "2026-11-30 18:17") == 3


def test_cap_trims_a_buy_when_another_buy_is_on_order():
    from earnings_bot.live.setup_e_live import cap_buy, signed_open_shares

    working = [{"side": "buy", "qty": 8.0, "filled_qty": 2.0}, {"side": "sell", "qty": 3.0, "filled_qty": 0.0}]
    assert signed_open_shares(working) == (3, 6)
    assert cap_buy(8, 5, 6, 10_000, 730) == 2   # 13 fit in total: 5 held + 6 on order leaves 2
    assert cap_buy(8, 13, 0, 10_000, 730) == 0
    assert cap_buy(-4, 21, 0, 10_000, 730) == -4  # sells are never trimmed


def test_repeated_scheduled_exit_keeps_its_own_queued_sell(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "ORDER_LOG", tmp_path / "o.jsonl")

    class B(SimBroker):
        def positions(self):
            return {"AAA": {"qty": 5}}

        def cancel(self, oid):
            raise AssertionError("cancelled our own exit order")

    b = B()
    b.book.append({"id": "1", "client_order_id": "A-1-exit", "symbol": "AAA", "side": "sell", "qty": 5.0,
                   "filled_qty": 0.0, "filled_avg_price": None, "status": "accepted", "legs": []})
    plan = {"exits": [{"symbol": "AAA", "trade_id": "A-1", "reason": "time exit"}], "entries": []}
    out = submitter.submit(plan, b, {"trades": {"A-1": {"status": "open"}}}, {}, send=True, kill_switch=False)
    assert out["skipped"][0]["reason"] == "exit already submitted" and not out["errors"]
    assert json.dumps(out)
