"""Setup H: residual signal, weekly plan, stop-only entries, own account, scheduling."""

import dataclasses
import importlib.util
import json
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from earnings_bot import journal
from earnings_bot.broker import AlpacaBroker, LiveTradingRefused, make_trading_client_h
from earnings_bot.config import PROJECT_ROOT, SETUP_H, Settings
from earnings_bot.live import planner_h, schedule, submitter
from earnings_bot.signals import setup_h

from .test_live import FakeBroker, order
from .test_schedule import CLOSES, SESSIONS, everything_before, ny

P = dataclasses.replace(SETUP_H, universe_size=30)
DAYS = pd.bdate_range("2025-06-02", "2026-12-28")
ASOF = DAYS[-1]
ACCOUNT = {"equity": 10_000.0, "last_equity": 10_000.0, "cash": 10_000.0, "status": "ACTIVE", "trading_blocked": False}


def bars(returns, dollars=1e9):
    close = 100 * np.cumprod(1 + np.asarray(returns))
    return pd.DataFrame({"open": close, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": dollars / close},
                        index=DAYS)


@pytest.fixture
def px():
    rng = np.random.default_rng(7)
    n = len(DAYS)
    mkt, size, value = rng.normal(0, 0.01, n), rng.normal(0, 0.005, n), rng.normal(0, 0.005, n)
    mkt[-5:] = -0.01  # the market falls 5% in the signal window
    out = {"SPY": bars(mkt), "IWM": bars(mkt + size), "IWD": bars(mkt + value / 2), "IWF": bars(mkt - value / 2)}
    for i in range(30):
        own = rng.normal(0, 0.01, n)
        own[-5:] = 0
        if i == 3:
            own[-5:] = -0.015  # falls for no reason the factors explain
        beta = 3.0 if i == 5 else 1.0  # 5 falls three times as much as the market, but only because of its beta
        out[f"S{i:02d}"] = bars(beta * mkt + 0.3 * size + own, dollars=1e9 - i * 1e7)  # S00 is the most traded
    return out


NAMES = [f"S{i:02d}" for i in range(30)]


# ---------------------------------------------------------------- signal
def test_unexplained_fall_ranks_first_and_a_high_beta_fall_does_not(px):
    s = setup_h.residual_scores(px, NAMES, ASOF, P)
    assert s.index[0] == "S03" and s.score.iloc[0] < -2
    assert s.raw_return["S05"] < s.raw_return["S03"]  # fell further...
    assert abs(s.score["S05"]) < 0.5                  # ...but the market explains it


def test_signal_ignores_later_bars(px):
    d = DAYS[-10]
    before = setup_h.residual_scores(px, NAMES, d, P)
    for df in px.values():
        df.loc[df.index > d, ["open", "high", "low", "close"]] *= 3
    pd.testing.assert_frame_equal(before, setup_h.residual_scores(px, NAMES, d, P))


def test_universe_is_the_most_traded_with_a_current_bar(px):
    p = dataclasses.replace(P, universe_size=3)
    px["S01"] = px["S01"].iloc[:-1]                     # no bar today
    px["S02"] = px["S02"].iloc[-100:]                   # too little history
    px["S03"] = px["S03"].assign(close=px["S03"].close / 50, volume=px["S03"].volume * 50)  # below $10
    assert setup_h.liquid_universe(px, NAMES, ASOF, p) == ["S00", "S04", "S05"]


def test_missing_factor_bar_stops_the_plan(px):
    px["IWM"] = px["IWM"].iloc[:-1]
    with pytest.raises(RuntimeError, match="IWM"):
        setup_h.residual_scores(px, NAMES, ASOF, P)


# ---------------------------------------------------------------- weekly cycle
def test_week_helpers_across_holidays():
    assert planner_h.session_number("2026-12-28", SESSIONS) == 1
    assert planner_h.session_number("2026-12-29", SESSIONS) == 2
    assert planner_h.first_session_of_next_week("2026-12-29", SESSIONS) == pd.Timestamp("2027-01-04")
    assert planner_h.first_session_of_next_week("2026-11-24", SESSIONS) == pd.Timestamp("2026-11-30")


def test_entries_on_the_second_session_or_the_third_if_missed():
    assert not planner_h.entries_due("2026-12-28", SESSIONS, {})
    assert planner_h.entries_due("2026-12-29", SESSIONS, {})
    assert planner_h.entries_due("2026-12-30", SESSIONS, {})
    assert not planner_h.entries_due("2026-12-30", SESSIONS, {"last_entry_week": "2026-12-28"})
    assert not planner_h.entries_due("2026-12-31", SESSIONS, {})


def scores(n=30, first=-3.0):
    return pd.DataFrame({"raw_return": -0.05, "residual_return": -0.04, "score": np.linspace(first, 2, n)},
                        index=[f"S{i:02d}" for i in range(n)])


def plan_for(px, state=None, positions=None, reports=None, sectors=None, nxt="2026-12-29", sc=True, **kw):
    s = scores() if sc else None
    return planner_h.build_plan("2026-12-28", nxt, s, px, {k: 2.0 for k in NAMES},
                                sectors or {k: k for k in NAMES}, reports or {}, ACCOUNT, positions or {},
                                state or {"trades": {}}, SESSIONS, p=P, **kw)


def held(sym, entry="2026-12-22", sector="x"):
    return {"setup": "H", "variant": planner_h.VARIANT, "status": "open", "symbol": sym, "sector": sector,
            "signal_date": "2026-12-21", "entry_date": entry, "ref_price": 102.0, "stop": 96.0, "target": None,
            "shares": 5, "entry_price": 100.0}


def test_buys_the_five_lowest_within_every_risk_limit(px):
    plan = plan_for(px)
    assert [e["symbol"] for e in plan["entries"]] == ["S00", "S01", "S02", "S03", "S04"]
    for e in plan["entries"]:
        assert e["qty"] * (e["limit"] - e["stop"]) <= 75 + 1e-6 and e["qty"] * e["limit"] <= 1500
        assert e["target"] is None and e["stop"] < e["limit"] and e["exit_by"] == "2027-01-04"
    assert sum(e["qty"] * e["limit"] for e in plan["entries"]) <= 10_000
    assert plan["skipped"][0]["reason"] == "max 5 open positions"  # everything passed over is logged


def test_two_per_sector_and_no_holding_through_reports(px):
    sectors = {**{k: k for k in NAMES}, "S00": "Tech", "S01": "Tech", "S02": "Tech"}
    # exit is due at the open on 4 January: a report on the 4th could come before it, the 5th can't
    plan = plan_for(px, sectors=sectors, reports={"S03": pd.Timestamp("2027-01-04"), "S04": pd.Timestamp("2027-01-05")})
    got = [e["symbol"] for e in plan["entries"]]
    assert "S02" not in got and "S03" not in got and "S04" in got
    why = {s["symbol"]: s["reason"] for s in plan["skipped"]}
    assert "Tech" in why["S02"] and "reports before" in why["S03"]


def test_weekly_exit_and_positions_being_sold_still_count(px):
    state = {"trades": {f"H-{i}": held(f"X{i}", sector=f"x{i}") for i in range(5)}}
    pos = {f"X{i}": {"qty": 5} for i in range(5)}
    plan = plan_for(px, state=state, positions=pos)
    assert len(plan["exits"]) == 5 and all(x["reason"] == "weekly exit" for x in plan["exits"])
    assert plan["entries"] == []  # never more than 5 at once, even for a moment at the open


def test_no_exit_mid_week_unless_a_report_is_coming(px):
    state, pos = {"trades": {"H-1": held("X", entry="2026-12-29")}}, {"X": {"qty": 5}}
    assert plan_for(px, state, pos, nxt="2026-12-30", sc=False)["exits"] == []
    p = plan_for(px, state, pos, nxt="2026-12-30", sc=False, reports={"X": pd.Timestamp("2026-12-31")})
    assert p["exits"][0]["reason"].startswith("flat before report")


def test_kill_switch_plans_no_buys(px):
    assert plan_for(px, kill_switch=True)["entries"] == []


# ---------------------------------------------------------------- orders
class HBroker(FakeBroker):
    def submit_entry_with_stop(self, symbol, qty, limit, stop, cid):
        self.sent.append(("oto", symbol, qty, limit, stop, cid))
        o = order(symbol, "buy", "limit", "new", client_order_id=cid, qty=qty)
        self._orders.append(o)
        return o

    def submit_bracket(self, *a):
        raise AssertionError("Setup H has no profit target")


def test_submit_uses_stop_only_orders_once(px, tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "ORDER_LOG", tmp_path / "o.jsonl")
    plan, b, state = plan_for(px), HBroker(), {"start": None, "trades": {}}
    out = submitter.submit(plan, b, state, {}, send=True, kill_switch=False)
    assert len(out["sent"]) == 5 and not out["errors"] and all(s[0] == "oto" for s in b.sent)
    assert {t["setup"] for t in state["trades"].values()} == {"H"}
    again = submitter.submit(plan, b, state, {}, send=True, kill_switch=False)
    assert not again["sent"] and len(b.sent) == 5


def test_entry_order_is_gtc_limit_with_attached_stop():
    from alpaca.trading.enums import OrderClass, TimeInForce

    sent = []

    class Client:
        def submit_order(self, req):
            sent.append(req)
            return SimpleNamespace(id="1", client_order_id=req.client_order_id, symbol=req.symbol, side=req.side,
                                   order_type="limit", type="limit", time_in_force=req.time_in_force, status="accepted",
                                   order_class=req.order_class, qty=req.qty, filled_qty=0, filled_avg_price=None,
                                   limit_price=req.limit_price, stop_price=None, submitted_at=None, filled_at=None,
                                   legs=None)

    AlpacaBroker(Client()).submit_entry_with_stop("AAA", 5, 102.0, 96.0, "H-1-AAA")
    r = sent[0]
    assert (r.order_class, r.time_in_force, r.limit_price, r.stop_loss.stop_price) == (OrderClass.OTO, TimeInForce.GTC,
                                                                                      102.0, 96.0)
    assert r.take_profit is None


def test_h_needs_its_own_paper_account():
    s = Settings("ka", "sa", "https://paper-api.alpaca.markets", False, e_key_id="ke", e_secret_key="se")
    with pytest.raises(RuntimeError, match="missing"):
        make_trading_client_h(s)
    for shared in ("ka", "ke"):
        with pytest.raises(RuntimeError, match="own paper account"):
            make_trading_client_h(dataclasses.replace(s, h_key_id=shared, h_secret_key="x"))
    with pytest.raises(LiveTradingRefused):
        make_trading_client_h(dataclasses.replace(s, h_key_id="kh", h_secret_key="x",
                                                  h_base_url="https://api.alpaca.markets"))


# ---------------------------------------------------------------- scheduling
def h_jobs(now, h_since):
    led = everything_before(now)
    if h_since:
        led["h_since"] = ny(h_since).isoformat()
    due, missed = schedule.review(ny(now), SESSIONS, CLOSES, led)
    return [w.key for w in due if w.job[:2] == "h_"], [w.key for w in missed if w.job[:2] == "h_"]


def test_h_is_off_without_keys_and_starts_cleanly():
    assert h_jobs("2026-12-29 08:00", None) == ([], [])
    # switched on at 08:00: the evening job can still run, but this morning never had a plan to send
    assert h_jobs("2026-12-29 08:00", "2026-12-29 08:00") == (["2026-12-28:h_evening"], [])
    assert h_jobs("2026-12-30 08:00", "2026-12-28 17:00")[0] == ["2026-12-29:h_evening", "2026-12-30:h_morning"]
    assert "2026-12-29:h_morning" in h_jobs("2026-12-29 12:00", "2026-12-28 17:00")[1]


# ---------------------------------------------------------------- morning script
@pytest.fixture
def h_live(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("h_live_script", PROJECT_ROOT / "scripts" / "h_live.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for name, sub in (("STATE", "state.json"), ("TRADES", "trades.csv"), ("PLANS", "plans"), ("REPORTS", "reports")):
        monkeypatch.setattr(m, name, tmp_path / sub)
    monkeypatch.setattr(journal, "ORDER_LOG", tmp_path / "o.jsonl")
    monkeypatch.setattr(m, "kill_switch_active", lambda: False)
    monkeypatch.setattr(m.universe, "load_sp500", lambda: pd.DataFrame({"symbol": NAMES, "sector": NAMES}))
    return m


def test_morning_sends_once_marks_the_week_and_refuses_late(px, h_live):
    plan, b, args = plan_for(px), HBroker(), SimpleNamespace(send=True)
    assert h_live.morning(args, SESSIONS, b, ny("2026-12-29 08:00")) == 1  # no plan yet: retry
    h_live.save_plan(plan)
    assert h_live.morning(args, SESSIONS, b, ny("2026-12-29 09:28")) == 1 and not b.sent
    assert h_live.morning(args, SESSIONS, b, ny("2026-12-29 08:00")) == 0 and len(b.sent) == 5
    assert json.loads(h_live.STATE.read_text())["last_entry_week"] == "2026-12-28"
    assert h_live.morning(args, SESSIONS, b, ny("2026-12-29 08:30")) == 0 and len(b.sent) == 5
    assert len(h_live.load_plan("2026-12-29")["submission"]["sent"]) == 5


def test_week_stays_open_only_while_last_weeks_stocks_are_being_sold(px, h_live):
    args = SimpleNamespace(send=True)
    late = {**plan_for(px), "entries": [], "exits": [{"symbol": "X", "trade_id": "H-1", "qty": 5, "reason": "weekly exit"}]}
    h_live.save_plan(late)
    h_live.morning(args, SESSIONS, HBroker(), ny("2026-12-29 08:00"))
    assert "last_entry_week" not in json.loads(h_live.STATE.read_text())
    h_live.save_plan({**plan_for(px), "entries": []})  # nothing qualified: the week is over
    h_live.morning(args, SESSIONS, HBroker(), ny("2026-12-29 08:00"))
    assert json.loads(h_live.STATE.read_text())["last_entry_week"] == "2026-12-28"


def test_benchmark_is_the_average_of_the_same_stocks(px, h_live):
    a, b = DAYS[-6], DAYS[-1]
    t = {**held("S03", entry=str(a.date())), "status": "closed", "signal_date": "s", "exit_date": str(b.date())}
    state = {"universes": {"s": ["S00", "S01"]}, "trades": {"H-1": t}}
    h_live.add_benchmarks(state, px)
    want = np.mean([px[s].open[b] / px[s].open[a] - 1 for s in ("S00", "S01")])
    assert t["universe_return"] == pytest.approx(want)


def test_report_writes_with_and_without_trades(px, h_live):
    recon = {"opened": [], "closed": [], "cancelled": [], "warnings": [], "errors": []}
    t = {**held("S03"), "status": "closed", "exit_date": "2026-12-28", "exit_price": 103.0, "exit_reason": "weekly exit",
         "universe_return": 0.01}
    for trades in ({}, {"H-1": t}):
        state = {"start": {"date": "2026-12-22", "equity": 10_000.0, "spy_close": 700.0}, "trades": trades}
        path = h_live.write_report(ASOF, state, ACCOUNT, {}, recon, plan_for(px), 710.0, [])
        text = open(path, encoding="utf-8").read()
        assert "Untested experiment" in text
    assert "+2.00%" in text  # 3% on the trade minus 1% for the 100 stocks
