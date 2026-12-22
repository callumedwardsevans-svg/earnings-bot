"""Run every paper-trading job that is due and not yet done (see live/schedule.py).

Usage:
    python scripts/tick.py            # show what's due or missed; runs and writes nothing
    python scripts/tick.py --send     # run it (live paper orders) and update journal/run_ledger.json

Safe to run as often as you like: finished jobs are skipped, and every order has a fixed ID per
session. Exits 1 if a job failed, finished with problems, or was missed (each miss is reported once).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

import pandas as pd

from earnings_bot.broker import LiveTradingRefused, make_trading_client
from earnings_bot.config import PROJECT_ROOT, load_settings
from earnings_bot.data import calendar
from earnings_bot.journal import log_event
from earnings_bot.live import schedule

LEDGER = PROJECT_ROOT / "journal" / "run_ledger.json"
COMMANDS = {
    "a_evening": ["scripts/evening.py", "--send"],
    "e_evening": ["scripts/e_live.py", "evening", "--send"],
    "a_morning": ["scripts/submit_orders.py", "--send"],
    "e_morning": ["scripts/e_live.py", "morning", "--send"],
    "h_evening": ["scripts/h_live.py", "evening", "--send"],
    "h_morning": ["scripts/h_live.py", "morning", "--send"],
    "e_close": ["scripts/e_live.py", "close", "--send"],
    "data": ["scripts/update_data.py", "--yahoo-backfill", "--earnings-backfill"],
}


def save(ledger: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(LEDGER)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--allow-local", action="store_true", help="permit --send outside GitHub Actions")
    args = ap.parse_args()
    if args.send and os.environ.get("GITHUB_ACTIONS") != "true" and not args.allow_local:
        print("The live state is on the bot-state branch, not on this machine, so --send only runs on GitHub "
              "Actions. For the offline fallback, copy the state here first and add --allow-local.", file=sys.stderr)
        return 2
    settings = load_settings()
    try:
        client = make_trading_client(settings)
    except (LiveTradingRefused, RuntimeError) as exc:
        print(f"Refusing to start: {exc}", file=sys.stderr)
        return 1
    sessions = calendar.load_sessions(client)
    closes = calendar.session_closes()
    now = pd.Timestamp.now(tz=schedule.NY)
    ledger = json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else schedule.new_ledger(now)
    h_on = bool(settings.h_key_id and settings.h_secret_key)
    if h_on:
        ledger.setdefault("h_since", now.isoformat())  # nothing before this counts as missed
    else:
        ledger.pop("h_since", None)
        print("Setup H is off: its account keys aren't set.")
    due, missed = schedule.review(now, sessions, closes, ledger)
    print(f"{now:%a %Y-%m-%d %H:%M} New York. Due: {', '.join(w.key for w in due) or 'nothing'}. "
          f"Missed: {', '.join(w.key for w in missed) or 'none'}.")
    if not args.send:
        return 0

    ok, ran = True, []
    for w in missed:
        ok = False
        ledger["jobs"][w.key] = {**ledger["jobs"].get(w.key, {"attempts": 0}), "status": "missed"}
        log_event("job_missed", job=w.job, session=str(w.session.date()), deadline=w.deadline.isoformat())
        print(f"MISSED {w.key}: nothing ran before {w.deadline:%a %H:%M} New York.")
    save(ledger)
    for w in due:
        if pd.Timestamp.now(tz=schedule.NY) >= w.deadline:
            continue  # an earlier job overran; the next tick reports it as missed
        print(f"\n----- {w.key} -----", flush=True)
        rc = subprocess.run([sys.executable, *COMMANDS[w.job]], cwd=PROJECT_ROOT).returncode
        status = schedule.record(ledger, w, rc, pd.Timestamp.now(tz=schedule.NY))
        ran.append(w.job)
        save(ledger)  # after every job, so a crash can't lose what was already done
        print(f"----- {w.key}: {status} -----", flush=True)
        ok = ok and rc == 0
    schedule.prune(ledger, now)
    save(ledger)
    if os.environ.get("GITHUB_OUTPUT"):  # later workflow steps only save caches when something ran
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"ran={' '.join(ran)}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
