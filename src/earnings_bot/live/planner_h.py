"""Setup H's evening plan for the next session (pure logic, no network).

Weekly cycle: sell at the open of the week's first session, measure the signal at that session's
close, buy at the open of the second session (third if the second was missed).
"""

from __future__ import annotations

import pandas as pd

from earnings_bot.config import RISK, SETUP_H, RiskLimits, SetupHParams
from earnings_bot.data.calendar import previous_session
from earnings_bot.live.planner import floor_cent
from earnings_bot.risk import check_limits, size_position

VARIANT = "residual-reversal-weekly"
ENTRY_SESSIONS = (2, 3)  # of the week; 3 only if nothing was sent on 2


def week_of(d) -> pd.Timestamp:
    """The Monday of d's week."""
    d = pd.Timestamp(d).normalize()
    return d - pd.Timedelta(days=d.day_of_week)


def session_number(d, sessions: pd.DatetimeIndex) -> int:
    """1 for the week's first session, 2 for the second..."""
    d = pd.Timestamp(d)
    return int(((sessions >= week_of(d)) & (sessions <= d)).sum())


def first_session_of_next_week(d, sessions: pd.DatetimeIndex) -> pd.Timestamp:
    return sessions[sessions >= week_of(d) + pd.Timedelta(days=7)][0]


def entries_due(nxt, sessions: pd.DatetimeIndex, state: dict) -> bool:
    return session_number(nxt, sessions) in ENTRY_SESSIONS and state.get("last_entry_week") != str(week_of(nxt).date())


def build_plan(today, nxt, scores: pd.DataFrame | None, bars: dict[str, pd.DataFrame], atr: dict[str, float],
               sectors: dict[str, str], next_reports: dict[str, pd.Timestamp], account: dict, positions: dict,
               state: dict, sessions: pd.DatetimeIndex, kill_switch: bool = False, limits: RiskLimits = RISK,
               p: SetupHParams = SETUP_H) -> dict:
    today, nxt = pd.Timestamp(today), pd.Timestamp(nxt)
    plan = {"session": str(nxt.date()), "signal_date": str(today.date()), "setup": "H", "variant": VARIANT,
            "equity_at_plan": account["equity"], "entry_week": None, "entries": [], "exits": [], "skipped": [],
            "warnings": []}

    # ---- exits: a new week has started, or a report is coming ------------------------------
    open_trades = {tid: t for tid, t in state["trades"].items() if t["status"] == "open"}
    for tid, t in open_trades.items():
        qty = positions.get(t["symbol"], {}).get("qty", 0)
        if qty <= 0:
            continue
        nr = next_reports.get(t["symbol"])
        before = previous_session(nr, sessions) if nr is not None else None
        reason = None
        if before is not None and before <= nxt:
            reason = f"flat before report ({pd.Timestamp(nr).date()})"
        elif week_of(t["entry_date"]) < week_of(nxt):
            reason = "weekly exit"
        if reason:
            plan["exits"].append({"trade_id": tid, "symbol": t["symbol"], "qty": int(qty), "reason": reason})
    managed = {t["symbol"] for t in open_trades.values()}
    plan["warnings"] += [f"Position in {s} is not managed by the bot." for s in positions if s not in managed]

    # ---- entries ---------------------------------------------------------------------------
    if scores is None or not entries_due(nxt, sessions, state):
        return plan
    plan["entry_week"] = str(week_of(nxt).date())
    planned_exit = first_session_of_next_week(nxt, sessions)
    # Positions due to be sold tomorrow still count: the sale and a new buy would overlap at the open.
    live = [t for t in state["trades"].values() if t["status"] in ("open", "submitted")]
    occupied, held, cash = [t["sector"] for t in live], {t["symbol"] for t in live}, account["cash"]
    n_candidates = int(len(scores) * p.candidate_fraction)
    for rank, (sym, sc) in enumerate(scores.iloc[:n_candidates].iterrows(), 1):
        def skip(reason):
            plan["skipped"].append({"symbol": sym, "rank": rank, "score": round(float(sc.score), 2), "reason": reason})

        sector = sectors.get(sym, "?")
        if sc.score >= 0:
            skip("no unexplained fall")
            continue
        if sym in held:
            skip("already holding this stock")
            continue
        why = check_limits(sector, occupied, False, kill_switch=kill_switch, limits=limits)
        if why:
            skip(why)
            continue
        nr = next_reports.get(sym)
        if nr is not None:
            before = previous_session(nr, sessions)
            if before is not None and before < planned_exit:
                skip(f"reports before the planned exit ({pd.Timestamp(nr).date()})")
                continue
        close = float(bars[sym].close.loc[today])
        limit = round(close * (1 + p.entry_limit_buffer_pct / 100), 2)
        stop = floor_cent(close - p.atr_stop_multiple * atr[sym])
        sz = size_position(account["equity"], limit, stop, cash, limits) if stop > 0 else "stop at or below zero"
        if isinstance(sz, str):
            skip(sz)
            continue
        occupied.append(sector)
        cash -= sz.shares * limit
        plan["entries"].append({
            "trade_id": f"H-{nxt:%Y%m%d}-{sym}", "symbol": sym, "sector": sector, "signal_date": str(today.date()),
            "entry_date": str(nxt.date()), "limit": limit, "stop": stop, "target": None, "qty": sz.shares,
            "risk_usd": round(sz.risk_usd, 2), "size_limited_by": sz.limited_by, "exit_by": str(planned_exit.date()),
            "notes": f"rank {rank}; score {sc.score:.2f}; 5-day return {sc.raw_return:+.1%}, "
                     f"unexplained {sc.residual_return:+.1%}"})
    return plan
