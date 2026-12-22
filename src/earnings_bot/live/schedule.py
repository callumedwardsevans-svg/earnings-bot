"""Which paper-trading jobs are due right now (pure logic, no network).

GitHub starts scheduled runs late: about an hour as a rule, and up to 20 hours in December
2026. So nothing depends on one trigger landing on time. The workflow fires twice
an hour and scripts/tick.py runs whatever is due and hasn't been done yet, using these windows (New York
time) and the ledger in journal/run_ledger.json:

* a_evening, e_evening, h_evening (session D): from 16:35 on D until 09:28 on the next session
* a_morning, e_morning, h_morning (session S): from 00:00 until 09:28 on S (orders queue for the open)
* e_close (session S, only turn-of-month entry/exit days): from 5h15 before S's actual close until
  one minute before it; the job itself waits for the right moment. Early closes are respected.
* data: once per weekday, never "missed", and never while e_close is due

Setup H's jobs only run once its account keys are set (scripts/tick.py).

A window that passes without the job being done is reported as missed, once.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from earnings_bot.data.calendar import BARS_FINAL, OPEN_CUTOFF, next_session
from earnings_bot.live.setup_e_live import tom_flags

NY = "America/New_York"
JOB_ORDER = ["a_evening", "e_evening", "h_evening", "a_morning", "e_morning", "h_morning", "data", "e_close"]
CLOSE_LEAD = pd.Timedelta(hours=5, minutes=15)  # fits in GitHub's 6-hour job limit
MAX_ATTEMPTS = 10  # ticks come twice an hour, so this rides out a provider outage of a few hours
FINISHED = {"done", "done_with_problems", "failed", "missed"}


@dataclass(frozen=True)
class Window:
    job: str
    session: pd.Timestamp
    opens: pd.Timestamp
    deadline: pd.Timestamp

    @property
    def key(self) -> str:
        return f"{self.session.date()}:{self.job}"


def at(day, t: pd.Timedelta) -> pd.Timestamp:
    """Wall-clock time ``t`` on ``day`` in New York."""
    return (pd.Timestamp(day).normalize() + t).tz_localize(NY)


def windows_for(session, sessions: pd.DatetimeIndex, closes: pd.Series) -> list[Window]:
    s = pd.Timestamp(session)
    out = [Window(j, s, at(s, pd.Timedelta(0)), at(s, OPEN_CUTOFF)) for j in ("a_morning", "e_morning", "h_morning")]
    nxt = next_session(s, sessions, inclusive=False)
    if nxt is not None:
        out += [Window(j, s, at(s, BARS_FINAL), at(nxt, OPEN_CUTOFF)) for j in ("a_evening", "e_evening", "h_evening")]
    full_day, overnight = tom_flags(s, sessions)
    if full_day != overnight:  # day -2 (buy at the close) or day +3 (sell at the close)
        close = pd.Timestamp(closes.loc[s]).tz_localize(NY)
        out.append(Window("e_close", s, close - CLOSE_LEAD, close - pd.Timedelta(minutes=1)))
    return out


def new_ledger(now: pd.Timestamp) -> dict:
    """Windows that had already closed when the ledger was created aren't reported as missed."""
    return {"since": now.isoformat(), "jobs": {}}


def review(now: pd.Timestamp, sessions: pd.DatetimeIndex, closes: pd.Series,
           ledger: dict) -> tuple[list[Window], list[Window]]:
    """(jobs due now in running order, windows that closed without the job being done)."""
    today = pd.Timestamp(now.date())
    since = pd.Timestamp(ledger["since"])
    h_since = pd.Timestamp(ledger["h_since"]) if ledger.get("h_since") else None
    due, missed = [], []
    for s in sessions[(sessions >= today - pd.Timedelta(days=14)) & (sessions <= today)]:
        for w in windows_for(s, sessions, closes):
            if ledger["jobs"].get(w.key, {}).get("status") in FINISHED:
                continue
            if w.job.startswith("h_") and (h_since is None or w.deadline <= h_since
                                           or (w.job == "h_morning" and w.opens < h_since)):
                continue  # H is off, or was switched on too late for this one (no plan exists yet)
            if w.opens <= now < w.deadline:
                due.append(w)
            elif now >= w.deadline > since:
                missed.append(w)
    if today.day_of_week < 5 and not any(w.job == "e_close" for w in due):
        d = Window("data", today, at(today, pd.Timedelta(0)), at(today + pd.Timedelta(days=1), pd.Timedelta(0)))
        if ledger["jobs"].get(d.key, {}).get("status") not in FINISHED:
            due.append(d)
    due.sort(key=lambda w: (JOB_ORDER.index(w.job), w.session))
    return due, sorted(missed, key=lambda w: w.deadline)


def record(ledger: dict, w: Window, rc: int, when: pd.Timestamp) -> str:
    """Update the ledger after a run. rc 0 = done, 3 = done but with problems to look at,
    anything else = failed, retried on later ticks up to MAX_ATTEMPTS."""
    e = ledger["jobs"].setdefault(w.key, {"attempts": 0})
    e["attempts"] += 1
    e["last_run"] = when.isoformat(timespec="seconds")
    e["status"] = ("done" if rc == 0 else "done_with_problems" if rc == 3
                   else "failed" if e["attempts"] >= MAX_ATTEMPTS else "retry")
    return e["status"]


def prune(ledger: dict, now: pd.Timestamp, keep_days: int = 60) -> None:
    cut = str((now - pd.Timedelta(days=keep_days)).date())
    ledger["jobs"] = {k: v for k, v in ledger["jobs"].items() if k[:10] >= cut}
