"""Which jobs are due when, late starts, early closes, misses and retries."""

import pandas as pd
import pytest

from earnings_bot.data.calendar import session_to_wrap_up
from earnings_bot.live import schedule

NY = "America/New_York"
HOLIDAYS = pd.to_datetime(["2026-11-26", "2026-12-25", "2027-01-01"])
SESSIONS = pd.bdate_range("2026-07-01", "2027-03-31").difference(HOLIDAYS)
CLOSES = pd.Series(SESSIONS + pd.Timedelta(hours=16), index=SESSIONS)
for _half in ("2026-11-27", "2026-12-24"):
    CLOSES[pd.Timestamp(_half)] = pd.Timestamp(f"{_half} 13:00")


def ny(s):
    return pd.Timestamp(s, tz=NY)


def ledger(done=(), since="2026-11-01"):
    return {"since": ny(since).isoformat(), "jobs": {k: {"status": "done", "attempts": 1} for k in done}}


def everything_before(now):
    """Ledger in which every window that has already closed was done."""
    led = ledger()
    for w in schedule.review(ny(now), SESSIONS, CLOSES, led)[1]:
        led["jobs"][w.key] = {"status": "done", "attempts": 1}
    return led


def due(now, led=None):
    return [w.key for w in schedule.review(ny(now), SESSIONS, CLOSES, led or everything_before(now))[0]]


def test_evening_runs_even_when_it_starts_after_midnight():
    # the 12-14 and 12-15 evenings were lost because late starts looked like "before the close"
    assert "2026-12-14:a_evening" in due("2026-12-15 04:49")
    assert "2026-12-14:e_evening" in due("2026-12-15 04:49")


def test_late_evening_runs_before_the_morning_that_needs_its_plan():
    got = due("2026-12-15 08:00")
    assert got == ["2026-12-14:a_evening", "2026-12-14:e_evening", "2026-12-15:a_morning", "2026-12-15:e_morning",
                   "2026-12-15:data"]


def test_friday_evening_can_still_run_over_the_weekend():
    assert due("2026-12-19 14:00") == ["2026-12-18:a_evening", "2026-12-18:e_evening"]


def test_no_orders_for_the_open_from_0928():
    assert "2026-12-15:a_morning" in due("2026-12-15 09:27")
    assert not [k for k in due("2026-12-15 09:28") if "morning" in k or "evening" in k]


def test_close_job_only_on_tom_days_and_before_the_actual_close():
    assert not [k for k in due("2026-12-15 15:00") if "close" in k]             # ordinary day
    assert due("2026-12-30 11:00") == ["2026-12-30:e_close"]                    # entry; data gives way
    assert due("2027-01-06 15:30") == ["2027-01-06:e_close"]                    # exit
    assert due("2026-11-27 12:30") == ["2026-11-27:e_close"]                    # early close at 13:00
    assert not [k for k in due("2026-11-27 13:00") if "close" in k]             # already shut: never send
    assert not [k for k in due("2026-11-27 15:16") if "close" in k]             # when it really ran


def test_nothing_twice():
    now = "2026-12-15 08:00"
    led = everything_before(now)
    for k in due(now, led):
        led["jobs"][k] = {"status": "done", "attempts": 1}
    assert due(now, led) == []


def test_miss_is_reported_once_and_not_before_the_ledger_existed():
    led = everything_before("2026-12-15 08:00")
    missed = schedule.review(ny("2026-12-15 12:00"), SESSIONS, CLOSES, led)[1]
    assert {w.job for w in missed} == {"a_evening", "e_evening", "a_morning", "e_morning"}
    for w in missed:
        led["jobs"][w.key] = {"status": "missed"}
    assert not schedule.review(ny("2026-12-15 12:30"), SESSIONS, CLOSES, led)[1]
    fresh = schedule.new_ledger(ny("2026-12-15 12:00"))
    assert not schedule.review(ny("2026-12-15 12:00"), SESSIONS, CLOSES, fresh)[1]


def test_retry_then_give_up():
    led = ledger()
    w = schedule.windows_for(pd.Timestamp("2026-12-15"), SESSIONS, CLOSES)[0]
    for _ in range(schedule.MAX_ATTEMPTS - 1):
        assert schedule.record(led, w, 1, ny("2026-12-15 08:00")) == "retry"
        assert w.key in due("2026-12-15 08:00", led)
    assert schedule.record(led, w, 1, ny("2026-12-15 08:00")) == "failed"
    assert w.key not in due("2026-12-15 08:00", led)
    other = schedule.windows_for(pd.Timestamp("2026-12-16"), SESSIONS, CLOSES)[0]
    assert schedule.record(led, other, 3, ny("2026-12-16 08:00")) == "done_with_problems"


def test_decembers_actual_start_times_would_have_missed_nothing_they_could_reach():
    """Replay the real run start times of 14-22 December: every evening gets done."""
    starts = ["2026-12-14 08:47", "2026-12-15 09:43", "2026-12-15 11:00", "2026-12-15 20:28", "2026-12-16 00:42",
              "2026-12-16 03:56", "2026-12-16 04:49", "2026-12-16 15:53", "2026-12-16 19:58", "2026-12-17 06:52",
              "2026-12-17 12:46", "2026-12-17 17:54", "2026-12-18 06:33", "2026-12-18 12:30", "2026-12-18 17:53",
              "2026-12-21 08:27", "2026-12-21 15:54", "2026-12-21 20:38", "2026-12-22 07:55"]
    led = {**everything_before(starts[0]), "since": ny(starts[0]).isoformat()}
    ran, missed = [], []
    for t in starts:
        d, m = schedule.review(ny(t), SESSIONS, CLOSES, led)
        for w in d + m:
            led["jobs"][w.key] = {"status": "done", "attempts": 1}
        ran += [w.key for w in d]
        missed += [w.key for w in m]
    for day in ("16", "17", "18", "21", "22"):
        assert f"2026-12-{day}:a_morning" in ran and f"2026-12-{day}:e_morning" in ran
    # one gap stays: nothing at all started between 08:47 on the 14th and 09:43 on the 15th
    assert missed == ["2026-12-14:a_evening", "2026-12-14:e_evening", "2026-12-15:a_morning", "2026-12-15:e_morning"]


@pytest.mark.parametrize("now, want", [
    ("2026-12-15 16:34", None), ("2026-12-15 16:35", "2026-12-15"), ("2026-12-16 02:00", "2026-12-15"),
    ("2026-12-16 09:27", "2026-12-15"), ("2026-12-16 09:28", None), ("2026-12-20 12:00", "2026-12-18"),
    ("2026-11-26 18:00", "2026-11-25"),
])
def test_session_to_wrap_up(now, want):
    got = session_to_wrap_up(ny(now), SESSIONS)
    assert got == (pd.Timestamp(want) if want else None)
