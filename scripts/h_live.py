"""Setup H (adjusted dip-buying) paper loop, in its own paper account. Rules: docs/research/SETUP_H.md.

Usage:
    python scripts/h_live.py evening [--send]   # after the close: reconcile, plan the next session, report
    python scripts/h_live.py morning [--send]   # before the open: weekly exits, new entries
    python scripts/h_live.py evening --session YYYY-MM-DD   # dry run as if that session had just ended

Without --send nothing is sent or saved: it prints the plan for a virtual, empty $10k account.
Exit codes: 0 done, 1 failed (try again), 3 done with problems to read in the report.
"""

from __future__ import annotations

import argparse
import json
import sys

import pandas as pd

from earnings_bot import journal
from earnings_bot.broker import AlpacaBroker, LiveTradingRefused, make_trading_client, make_trading_client_h
from earnings_bot.config import BACKTEST_START_EQUITY, PROJECT_ROOT, SETUP_H, load_settings
from earnings_bot.data import calendar, prices, universe
from earnings_bot.indicators import atr
from earnings_bot.live import inputs, planner_h, reconciler
from earnings_bot.live.submitter import submit
from earnings_bot.risk import kill_switch_active
from earnings_bot.signals import setup_h

NY = "America/New_York"
STATE = PROJECT_ROOT / "journal" / "setup_h_state.json"
TRADES = PROJECT_ROOT / "journal" / "setup_h_trades.csv"
PLANS = PROJECT_ROOT / "plans" / "setup_h"
REPORTS = PROJECT_ROOT / "reports" / "setup_h"


def load_plan(session) -> dict | None:
    p = PLANS / f"{pd.Timestamp(session).date()}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def save_plan(plan: dict) -> None:
    PLANS.mkdir(parents=True, exist_ok=True)
    (PLANS / f"{plan['session']}.json").write_text(json.dumps(plan, indent=2, default=str), encoding="utf-8")


def load_bars(settings, symbols: list[str]) -> tuple[dict, list[str]]:
    status = prices.update_prices(prices.make_data_client(settings), symbols)
    errors = [s for s, v in status.items() if v.startswith("error")]
    bars = {s: df for s in symbols if (df := prices.load_prices(s)) is not None and len(df)}
    return bars, errors


def universe_return(bars: dict, names: list[str], start, end) -> float | None:
    """Average open-to-open return of the week's 100 stocks: what buying them all would have made."""
    a, b = pd.Timestamp(start), pd.Timestamp(end)
    r = [bars[s].open.loc[b] / bars[s].open.loc[a] - 1 for s in names
         if s in bars and a in bars[s].index and b in bars[s].index]
    return float(sum(r) / len(r)) if r else None


def add_benchmarks(state: dict, bars: dict) -> None:
    for t in state["trades"].values():
        names = state.get("universes", {}).get(t["signal_date"])
        if t["status"] == "closed" and t.get("universe_return") is None and names:
            t["universe_return"] = universe_return(bars, names, t["entry_date"], t["exit_date"])


def write_report(today, state, account, positions, recon, plan, spy, problems) -> str:
    j = journal.journal_frame(state)
    closed = [t for t in state["trades"].values() if t["status"] == "closed"]
    table = lambda rows: pd.DataFrame(rows).to_markdown(index=False) if rows else "_none_"  # noqa: E731
    L = [f"# Setup H daily report {today.date()}", "",
         "Untested experiment: no backtest was run. Rules: docs/research/SETUP_H.md", "",
         f"- Equity ${account['equity']:,.2f}, {len(positions)} positions"]
    start = state.get("start")
    if start:
        L.append(f"- Since {start['date']}: H {account['equity'] / start['equity'] - 1:+.2%}, "
                 f"SPY {spy / start['spy_close'] - 1:+.2%}")
    if closed:
        ret = pd.Series([t["exit_price"] / t["entry_price"] - 1 for t in closed])
        L.append(f"- Closed trades: {len(closed)} (review at 100), {(ret > 0).mean():.0%} winners, average {ret.mean():+.2%}")
        both = [(t["exit_price"] / t["entry_price"] - 1) - t["universe_return"] for t in closed
                if t.get("universe_return") is not None]
        if both:
            s = pd.Series(both)
            se = f" (standard error {s.std() / len(s) ** 0.5:.2%})" if len(s) > 1 else ""
            L.append(f"- **Average trade minus the 100-stock average: {s.mean():+.2%}**{se}")
    L += ["", "## Open positions", "",
          table([{"ticker": s, "shares": int(p["qty"]), "entry": round(p["avg_entry_price"], 2),
                  "last": round(p["current_price"], 2), "P&L $": round(p["unrealized_pl"], 2)}
                 for s, p in sorted(positions.items())]),
          "", "## Closed today", "",
          table(j[j.exit_date == str(today.date())][["ticker", "entry_price", "exit_price", "exit_reason",
                                                      "pnl_usd"]].to_dict("records"))]
    if plan:
        L += ["", f"## Plan for {plan['session']}", "", "Buys:", "",
              table([{k: e[k] for k in ("symbol", "qty", "limit", "stop", "risk_usd", "exit_by", "notes")}
                     for e in plan["entries"]]),
              "", "Sells at the open:", "", table([{k: x[k] for k in ("symbol", "qty", "reason")} for x in plan["exits"]]),
              "", "Candidates skipped:", "", table(plan["skipped"])]
    issues = problems + recon["errors"] + recon["warnings"] + (plan or {}).get("warnings", [])
    L += ["", "## Problems", ""] + ([f"- {p}" for p in issues] or ["_none_"])
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{today.date()}.md"
    path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return str(path)


def evening(args, settings, sessions, broker, now) -> int:
    if args.session:
        today = pd.Timestamp(args.session)
        if today not in sessions:
            print(f"{today.date()} is not a trading session.", file=sys.stderr)
            return 2
    else:
        today = calendar.session_to_wrap_up(now, sessions)
    if today is None:
        print(f"{now:%H:%M} NY: a session is in progress, so there's no evening to run. Nothing done.", file=sys.stderr)
        return 1
    nxt = calendar.next_session(today, sessions, inclusive=False)
    print(f"Setup H evening for {today.date()}")
    state = journal.load_state(STATE) if args.send else {"start": None, "trades": {}}
    recon = {"opened": [], "closed": [], "cancelled": [], "warnings": [], "errors": []}
    if args.send:
        recon = reconciler.reconcile(broker, state, today, send=True)
        journal.save_state(state, STATE)
        account, positions = broker.account(), broker.positions()
    else:
        eq = BACKTEST_START_EQUITY
        account, positions = {"equity": eq, "last_equity": eq, "cash": eq}, {}

    uni = universe.load_sp500()
    bars, errors = load_bars(settings, sorted(set(uni.symbol) | set(setup_h.FACTOR_ETFS)))
    problems = [f"price update errors: {', '.join(errors[:10])}"] if errors else []
    if "SPY" not in bars or today not in bars["SPY"].index:
        print(f"The SPY bar for {today.date()} is missing; not planning on stale prices.", file=sys.stderr)
        return 1
    spy = float(bars["SPY"].close.loc[today])
    if args.send and state.get("start") is None:
        state["start"] = {"date": str(today.date()), "equity": account["equity"], "spy_close": spy}

    scores, atrs = None, {}
    if planner_h.entries_due(nxt, sessions, state):
        names = setup_h.liquid_universe(bars, uni.symbol, today)
        if len(names) < SETUP_H.universe_size:
            print(f"Only {len(names)} usable stocks; not planning on incomplete data.", file=sys.stderr)
            return 1
        scores = setup_h.residual_scores(bars, names, today)
        atrs = {s: float(atr(bars[s].loc[:today], SETUP_H.atr_period).iloc[-1]) for s in scores.index}
        state.setdefault("universes", {})[str(today.date())] = names
    next_reports = inputs.next_report_dates(settings, today)
    plan = planner_h.build_plan(today, nxt, scores, bars, atrs, uni.set_index("symbol").sector.to_dict(), next_reports,
                                account, positions, state, sessions, kill_switch=kill_switch_active())
    print(f"Plan for {nxt.date()}: {len(plan['entries'])} buys, {len(plan['exits'])} sells, {len(plan['skipped'])} skipped")
    if not args.send:
        for e in plan["entries"]:
            print(f"  buy {e['qty']} {e['symbol']} ({e['sector']}) limit {e['limit']} stop {e['stop']} "
                  f"risk ${e['risk_usd']} sell {e['exit_by']} | {e['notes']}")
        for s in plan["skipped"]:
            print(f"  skipped {s['symbol']} (rank {s['rank']}): {s['reason']}")
        print("Dry run: nothing sent or saved.")
        return 0

    sent_already = (load_plan(nxt) or {}).get("submission")
    if sent_already:  # a repeated evening run after the morning's orders: keep their record
        plan["submission"] = sent_already
    save_plan(plan)
    for s in plan["skipped"]:
        journal.log_event("skipped", setup="H", symbol=s["symbol"], reason=s["reason"], stage="plan")
    add_benchmarks(state, bars)
    journal.save_state(state, STATE)
    journal.write_journal(state, TRADES)
    print(f"Report: {write_report(today, state, account, positions, recon, plan, spy, problems)}")
    problems += recon["errors"] + recon["warnings"] + plan["warnings"]
    for p in problems:
        print(f"PROBLEM: {p}")
    return 3 if problems else 0


def morning(args, sessions, broker, now) -> int:
    today = pd.Timestamp(now.date())
    if today not in sessions:
        print(f"{today.date()} is not a trading session; nothing to do.")
        return 0
    if not args.send:
        print(json.dumps(load_plan(today) or "No plan for today.", indent=2))
        return 0
    if now.tz_localize(None) - today >= calendar.OPEN_CUTOFF:
        print(f"{now:%H:%M} NY: too close to (or after) the open. Nothing sent.", file=sys.stderr)
        return 1
    plan = load_plan(today)
    if plan is None:
        print(f"No Setup H plan for {today.date()}: the evening run hasn't happened.", file=sys.stderr)
        return 1
    state = journal.load_state(STATE)
    sectors = universe.load_sp500().set_index("symbol").sector.to_dict()
    out = submit(plan, broker, state, sectors, send=True, kill_switch=kill_switch_active())
    prior = (plan.get("submission") or {}).get("sent", [])
    plan["submission"] = {**out, "sent": prior + out["sent"]}
    # The week's buying is over once this has run, unless last week's stocks were still being sold
    # (then the third session can buy) or an order failed (then this is retried).
    if plan["entry_week"] and (plan["entries"] or not plan["exits"]) and not out["errors"]:
        state["last_entry_week"] = plan["entry_week"]
    save_plan(plan)
    journal.save_state(state, STATE)
    journal.write_journal(state, TRADES)
    print(f"[send] sent {len(out['sent'])}, skipped {len(out['skipped'])}, errors {len(out['errors'])}")
    for x in out["sent"] + out["skipped"] + out["errors"]:
        print("  ", x)
    return 1 if out["errors"] else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("job", choices=["morning", "evening"])
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--session", help="dry-run evening only: act as if this session had just ended")
    args = ap.parse_args()
    if args.session and (args.send or args.job == "morning"):
        print("--session is for dry-run evenings only.", file=sys.stderr)
        return 2
    settings = load_settings()
    try:
        sessions = calendar.load_sessions(make_trading_client(settings))
        broker = AlpacaBroker(make_trading_client_h(settings)) if args.send else None
    except (LiveTradingRefused, RuntimeError) as exc:
        print(f"Refusing to start: {exc}", file=sys.stderr)
        return 1
    now = pd.Timestamp.now(tz=NY)
    return evening(args, settings, sessions, broker, now) if args.job == "evening" else morning(args, sessions, broker, now)


if __name__ == "__main__":
    sys.exit(main())
