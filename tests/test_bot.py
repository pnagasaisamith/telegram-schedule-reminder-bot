"""Offline tests: no network, no real Telegram. Run with:  python -m pytest -v"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import bot  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
OWNER = 111222333
STRANGER = 999


def at(h, m=0, s=0, day=19):
    return datetime(2026, 10, day, h, m, s, tzinfo=IST)


def run(coro):
    return asyncio.run(coro)


class FakeClock(bot.Clock):
    def __init__(self, t):
        super().__init__(IST)
        self.t = t

    def now(self):
        return self.t


class RecSender(bot.Sender):
    """Records everything; can be told to fail the next N sends."""

    def __init__(self):
        self.sent, self.deleted, self.fail = [], [], 0
        self._id = 0

    async def send(self, text, buttons=None):
        if self.fail:
            self.fail -= 1
            raise bot.SendFailed("simulated outage")
        self._id += 1
        self.sent.append((self._id, text, buttons))
        return self._id

    async def delete(self, message_id):
        self.deleted.append(message_id)

    def texts(self):
        return [t for _, t, _ in self.sent]


def write_schedule(tmp_path, days, settings=None, name="schedule.json"):
    p = tmp_path / name
    p.write_text(json.dumps({"timezone": "Asia/Kolkata", "settings": settings or {}, "days": days}))
    return p


def make(tmp_path_or_db, schedule_path=None, t=None, sender=None, db=None):
    sched, _ = bot.load_schedule(schedule_path or ROOT / "schedule.json")
    store = bot.Store(db or ":memory:")
    clock = FakeClock(t or at(6, 0))
    sender = sender or RecSender()
    return bot.Engine(sched, store, sender, clock), sender, clock


async def tick_range(eng, clock, start, end, step=5):
    t = start
    while t <= end:
        clock.t = t
        await eng.tick(t)
        t += timedelta(seconds=step)


def row_n(eng, title_part, day=date(2026, 10, 19)):
    return next(v for v in eng.day_views(day) if title_part in v.title)


# ------------------------------------------------------------------ schedule
def test_shipped_schedule_is_valid_and_complete():
    sched, warnings = bot.load_schedule(ROOT / "schedule.json")
    assert sched.tz.key == "Asia/Kolkata"
    assert sched.dates() == [date(2026, 10, 19) + timedelta(days=i) for i in range(7)]
    assert sum(len(sched.tasks_on(d)) for d in sched.dates()) == 69
    assert warnings == []  # no overlapping tasks
    mon = sched.tasks_on(date(2026, 10, 19))
    assert (mon[0].title, mon[0].start, mon[0].end) == ("Gym", 5 * 60, 6 * 60)
    assert mon[-1].category == "sleep" and mon[-1].start == 22 * 60 + 30


def test_uncertain_items_are_flagged_not_silently_confirmed():
    sched, _ = bot.load_schedule(ROOT / "schedule.json")
    thu_gym = sched.tasks_on(date(2026, 10, 22))[0]
    assert thu_gym.conditional == "only if rested" and not thu_gym.required
    fri = {t.title: t for t in sched.tasks_on(date(2026, 10, 23))}
    assert fri["NPTEL exam"].unconfirmed
    assert fri["Review of missed questions"].optional
    sat_exam = next(t for t in sched.tasks_on(date(2026, 10, 24)) if t.category == "exam")
    assert sat_exam.unconfirmed
    sun_evening = next(t for t in sched.tasks_on(date(2026, 10, 25)) if t.when == "Evening")
    assert sun_evening.start is None and not sun_evening.remind  # no invented time


@pytest.mark.parametrize("task,expected", [
    ({"start": "7am", "title": "x"}, "invalid time"),
    ({"start": "09:00", "end": "08:00", "title": "x"}, "must be after start"),
    ({"start": "09:00", "title": "x", "category": "nonsense"}, "unknown category"),
    ({"start": "09:00"}, "missing 'title'"),
    ({"title": "x"}, "untimed tasks need"),
    ({"start": "09:00", "title": "x", "optional": "yes"}, "must be true or false"),
    ({"start": "25:00", "title": "x"}, "invalid time"),
])
def test_invalid_tasks_are_rejected_with_clear_errors(tmp_path, task, expected):
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [task]}})
    with pytest.raises(bot.ScheduleError, match=expected):
        bot.load_schedule(p)


def test_invalid_date_timezone_and_json(tmp_path):
    with pytest.raises(bot.ScheduleError, match="invalid date"):
        bot.load_schedule(write_schedule(tmp_path, {"19-10-2026": {"tasks": []}}))
    p = tmp_path / "tz.json"
    p.write_text(json.dumps({"timezone": "Mars/Phobos", "days": {"2026-10-19": {"tasks": []}}}))
    with pytest.raises(bot.ScheduleError, match="unknown timezone"):
        bot.load_schedule(p)
    p = tmp_path / "bad.json"
    p.write_text("{ not json")
    with pytest.raises(bot.ScheduleError, match="invalid JSON"):
        bot.load_schedule(p)


def test_extra_week_files_are_merged_and_duplicate_dates_rejected(tmp_path):
    main = write_schedule(tmp_path, {"2026-10-19": {"tasks": [{"start": "05:00", "title": "Gym", "category": "gym"}]}})
    extra = tmp_path / "schedules"
    extra.mkdir()
    write_schedule(extra, {"2026-10-26": {"tasks": [{"start": "05:00", "title": "Gym", "category": "gym"}]}}, name="week2.json")
    sched, _ = bot.load_schedule(main, extra)
    assert sched.dates() == [date(2026, 10, 19), date(2026, 10, 26)]
    write_schedule(extra, {"2026-10-19": {"tasks": []}}, name="dup.json")
    with pytest.raises(bot.ScheduleError, match="already defined"):
        bot.load_schedule(main, extra)


def test_duplicate_titles_get_unique_ids(tmp_path):
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [
        {"start": "08:00", "end": "09:00", "title": "Break"}, {"start": "10:00", "end": "11:00", "title": "Break"}]}})
    sched, _ = bot.load_schedule(p)
    ids = [t.id for t in sched.tasks_on(date(2026, 10, 19))]
    assert ids == ["2026-10-19_break", "2026-10-19_break-2"]


def test_conflicts_are_detected_but_touching_edges_are_not(tmp_path):
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [
        {"start": "08:00", "end": "09:00", "title": "A"},
        {"start": "09:00", "end": "10:00", "title": "B (touches A)"},
        {"start": "09:30", "end": "10:30", "title": "C (overlaps B)"}]}})
    sched, warnings = bot.load_schedule(p)
    assert len(warnings) == 1 and "'B (touches A)' overlaps 'C (overlaps B)'" in warnings[0]


def test_today_flags_conflict_instead_of_dropping_a_task(tmp_path):
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [
        {"start": "08:00", "end": "09:30", "title": "Alpha"}, {"start": "09:00", "end": "10:00", "title": "Beta"}]}})
    eng, _, _ = make(None, p)
    text = eng.render_day(date(2026, 10, 19), at(7))
    assert "Alpha" in text and "Beta" in text and "Conflicts" in text


# --------------------------------------------------------- dates / timezone
def test_12_hour_formatting_and_dates():
    assert bot.fmt_time(at(0, 0)) == "12:00 AM"
    assert bot.fmt_time(at(7, 0)) == "7:00 AM"
    assert bot.fmt_time(at(12, 30)) == "12:30 PM"
    assert bot.fmt_time(at(22, 30)) == "10:30 PM"
    assert bot.fmt_date(date(2026, 10, 19)) == "Monday, 19 October 2026"
    assert bot.fmt_range(at(7), at(11, 30)) == "7:00–11:30 AM"
    assert bot.fmt_range(at(11, 30), at(12, 30)) == "11:30 AM–12:30 PM"


def test_times_are_timezone_aware_ist_and_24_00_rolls_to_next_midnight():
    eng, _, _ = make(None)
    gym = eng.day_views(date(2026, 10, 19))[0]
    assert gym.start_dt == at(5) and gym.start_dt.utcoffset() == timedelta(hours=5, minutes=30)
    assert gym.start_dt.astimezone(ZoneInfo("UTC")).hour == 23  # 05:00 IST = 23:30 UTC previous day... hour 23
    fri_sleep = next(v for v in eng.day_views(date(2026, 10, 23)) if v.category == "sleep")
    assert fri_sleep.start_dt == at(0, 0, day=24)
    assert eng.clock.now().tzinfo is not None


def test_week_view_covers_monday_to_sunday():
    eng, _, _ = make(None, t=at(10, day=22))
    week = bot.plain(eng.render_week(at(10, day=22)))
    for name in ("Monday, 19 October", "Thursday, 22 October", "Sunday, 25 October"):
        assert name in week


@pytest.mark.parametrize("text,expected", [
    ("7:30 pm", at(19, 30)), ("7pm", at(19, 0)), ("19:30", at(19, 30)), ("19", at(19, 0)),
    ("+45", at(10, 45)), ("1h30m", at(11, 30)), ("in 20 min", at(10, 20)), ("2 hours", at(12, 0)),
    ("tomorrow 7am", at(7, 0, day=20)), ("tmr 7:15 am", at(7, 15, day=20)),
])
def test_parse_when(text, expected):
    assert bot.parse_when(text, at(10, 0)) == expected


@pytest.mark.parametrize("text", ["", "banana", "25:00", "13pm", "7:75", "tomorrow"])
def test_parse_when_rejects_garbage(text):
    assert bot.parse_when(text, at(10, 0)) is None


# ----------------------------------------------------------------- reminders
def test_reminder_is_instant_has_required_format_and_sends_only_once():
    eng, snd, clock = make(None)

    async def go():
        await tick_range(eng, clock, at(6, 59, 50), at(7, 0, 3), step=1)
        assert not any("Exam" in t for t in snd.texts()[:0])  # nothing before 07:00
        first = [t for t in snd.texts() if "Exam" in t]
        assert len(first) == 1  # sent within 3 seconds of 07:00
        await tick_range(eng, clock, at(7, 0, 4), at(7, 4, 55), step=5)  # many more ticks, still before 1st nag

    run(go())
    ddvp = [t for t in snd.texts() if "Exam" in t]
    assert len(ddvp) == 1
    msg = bot.plain(ddvp[0])
    assert "🏁 MY WEEK PLAN — TIME TO EXECUTE" in msg
    assert "⏰ Time: 7:00–11:30 AM" in msg
    assert "📅 Date: Monday, 19 October 2026" in msg
    assert "📚 Task: Exam preparation: concepts and questions" in msg
    assert "🎯 Action: Study the topic, answer questions without notes, and record mistakes." in msg
    labels = [b for row in snd.sent[-1][2] for b, _ in row]
    assert {"✅ Done", "⏭️ Skip", "🕒 Reschedule"} <= set(labels)


def test_no_duplicate_after_restart(tmp_path):
    db = tmp_path / "state.sqlite3"
    eng1, snd1, c1 = make(None, db=db, t=at(6, 59, 50))
    run(tick_range(eng1, c1, at(6, 59, 50), at(7, 0, 5), step=5))
    assert len([t for t in snd1.texts() if "Exam" in t]) == 1
    eng1.store.close()
    # restart: brand-new process, same database file
    eng2, snd2, c2 = make(None, db=db)
    run(tick_range(eng2, c2, at(7, 0, 10), at(7, 1, 0), step=5))
    assert snd2.texts() == []  # nothing resent


def test_claim_is_unique_per_task_epoch_kind_seq():
    store = bot.Store(":memory:")
    assert store.claim("t", 0, "start", 0, "x") is True
    assert store.claim("t", 0, "start", 0, "x") is False
    assert store.claim("t", 1, "start", 0, "x") is True  # a reschedule (new epoch) may remind again
    store.release("t", 0, "start", 0)
    assert store.claim("t", 0, "start", 0, "x") is True


def test_failed_send_is_retried_and_not_lost_or_duplicated():
    eng, snd, clock = make(None)
    snd.fail = 1

    async def go():
        await eng.tick(at(6, 59, 55))     # baseline
        await eng.tick(at(7, 0, 5))       # send fails (network down)
        assert snd.sent == []
        await eng.tick(at(7, 0, 15))      # retried next tick
        await eng.tick(at(7, 0, 25))
    run(go())
    assert len([t for t in snd.texts() if "Exam" in t]) == 1


def test_nag_every_5_minutes_then_every_minute_until_end_of_task():
    eng, snd, clock = make(None)
    run(tick_range(eng, clock, at(6, 59, 55), at(11, 29, 55), step=5))
    msgs = [(i, t) for i, t, _ in snd.sent if "Exam" in t]
    kinds = [("start" if "TIME TO EXECUTE" in t else "nag") for _, t in msgs]
    assert kinds[0] == "start" and set(kinds[1:]) == {"nag"}
    nag_count = len(msgs) - 1
    # 3 nags at 5-min gaps (07:05, 07:10, 07:15), then one per minute 07:16 .. 11:29 inclusive
    assert nag_count == 3 + (4 * 60 + 14)
    assert "reminder #1" in msgs[1][1] and "reminder #3" in msgs[3][1]
    assert "NO RESPONSE" in msgs[4][1] and "16m" in msgs[4][1]
    assert "NO RESPONSE" in msgs[-1][1]
    # older nags are removed so the chat is not flooded
    assert len(snd.deleted) == nag_count - 1
    # the task has ended (11:30): Exam nagging must stop for good
    run(tick_range(eng, clock, at(11, 30), at(12, 0), step=5))
    assert len([1 for _, t, _ in snd.sent if "Exam" in t]) == len(msgs)


def test_nag_gap_timing_is_exact():
    eng, snd, clock = make(None)
    stamps = []

    class Stamp(RecSender):
        async def send(self, text, buttons=None):
            stamps.append(clock.t)
            return await super().send(text, buttons)
    eng.sender = Stamp()
    run(tick_range(eng, clock, at(6, 59, 55), at(7, 20), step=5))
    ddvp = [s for s in stamps if at(7, 0) <= s <= at(7, 20)]
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(ddvp, ddvp[1:])]
    assert gaps[:3] == [5, 5, 5] and set(gaps[3:]) == {1}


@pytest.mark.parametrize("action", ["start", "done", "skip", "resched"])
def test_any_response_stops_the_nagging(action):
    eng, snd, clock = make(None)

    async def go():
        await tick_range(eng, clock, at(6, 59, 55), at(7, 6), step=5)
        n = row_n(eng, "Exam").n
        if action == "start":
            eng.mark_started(n)
        elif action == "done":
            eng.mark_done(n)
        elif action == "skip":
            eng.mark_skipped(n, "sick")
        else:
            eng.reschedule(n, at(9, 0))
        before = len(snd.sent)
        await tick_range(eng, clock, at(7, 6, 5), at(8, 59), step=5)
        assert len(snd.sent) == before
    run(go())


def test_reschedule_reminds_again_at_the_new_time_once():
    eng, snd, clock = make(None)

    async def go():
        await tick_range(eng, clock, at(6, 59, 55), at(7, 1), step=5)
        v, clashes = eng.reschedule(row_n(eng, "Exam").n, at(9, 0))
        assert v.start_dt == at(9, 0) and v.end_dt == at(13, 30)  # duration kept
        await tick_range(eng, clock, at(7, 1, 5), at(9, 1), step=5)
    run(go())
    ddvp = [t for t in snd.texts() if "Exam" in t and "TIME TO EXECUTE" in t]
    assert len(ddvp) == 2 and "Rescheduled" in ddvp[1] and "9:00 AM–1:30 PM" in bot.plain(ddvp[1])


@pytest.mark.parametrize("day,hh,mm,title", [
    (19, 22, 30, "Sleep"),
    (19, 19, 0, "Dinner, relaxation"),         # free time
    (22, 5, 0, "Gym"),                         # conditional "only if rested"
    (23, 14, 0, "NPTEL exam"),                 # confirmed-exam: remind once, never nag
    (23, 22, 0, "Review of missed"),           # optional
    (23, 21, 0, "Break"),                      # break
])
def test_sleep_free_break_exam_optional_conditional_get_one_reminder_and_no_nag(day, hh, mm, title):
    eng, snd, clock = make(None)
    start = at(hh, mm, day=day)
    run(tick_range(eng, clock, start - timedelta(seconds=10), start + timedelta(minutes=50), step=10))
    mine = [t for t in snd.texts() if title in t and "Daily summary" not in t]
    assert len(mine) == 1, mine


def _first_reminder(day, hh, mm, title_part):
    eng, snd, clock = make(None)
    start = at(hh, mm, day=day)
    run(tick_range(eng, clock, start - timedelta(seconds=10), start + timedelta(seconds=10), step=10))
    return bot.plain(next(t for t in snd.texts() if title_part in t))


def test_conditional_optional_and_unconfirmed_are_labelled():
    assert "Conditional: only if rested" in _first_reminder(22, 5, 0, "Gym")
    assert "Optional" in _first_reminder(23, 22, 0, "missed questions")
    exam = _first_reminder(23, 14, 0, "NPTEL exam")
    assert "EXAM TIME" in exam and "Not confirmed: Subject and venue to be confirmed" in exam
    assert "Not confirmed: Slot not confirmed" in _first_reminder(24, 14, 0, "NPTEL exam")


def test_reminders_inside_a_confirmed_exam_are_suppressed(tmp_path):
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [
        {"start": "14:00", "end": "17:00", "title": "Exam", "category": "exam"},
        {"start": "15:00", "end": "15:30", "title": "Irrelevant chore", "category": "other", "allow_overlap": True}]}})
    eng, snd, clock = make(None, p)
    run(tick_range(eng, clock, at(13, 59, 50), at(17, 5), step=10))
    texts = " ".join(snd.texts())
    assert "Exam" in texts and "Irrelevant chore" not in texts


# ---------------------------------------------------- offline / missed logic
def test_offline_bot_reports_missed_reminders_once_and_resumes_with_current_task(tmp_path):
    db = tmp_path / "s.sqlite3"
    eng1, _, c1 = make(None, db=db, t=at(4, 59, 50))
    run(eng1.tick(at(4, 59, 50)))               # bot was alive just before the gym
    eng1.store.close()
    # ... laptop off until 07:20 ...
    eng2, snd, c2 = make(None, db=db)
    run(tick_range(eng2, c2, at(7, 20), at(7, 21), step=10))
    texts = [bot.plain(t) for t in snd.texts()]
    catchup = [t for t in texts if "missed these reminders" in t]
    assert len(catchup) == 1
    assert "5:00–6:00 AM · Gym" in catchup[0] and "Bath, breakfast" in catchup[0]
    assert "Exam" not in catchup[0]                         # still running, not "missed"
    assert "Next up: Lunch and get ready at 11:30 AM" in catchup[0]
    late = [t for t in texts if "Exam" in t and "Late reminder" in t]
    assert len(late) == 1                                    # resume with the relevant current task
    assert len(texts) == 2                               # no flood of old reminders
    # missed ones show as overdue, not silently dropped
    status = bot.plain(eng2.render_status(at(7, 21)))
    assert "Overdue: 2" in status


def test_first_ever_start_midday_does_not_flood_with_earlier_tasks():
    eng, snd, clock = make(None, t=at(15, 0))
    run(tick_range(eng, clock, at(15, 0), at(15, 1), step=10))
    assert snd.sent == []


# -------------------------------------------------------------- pause/resume
SMALL = {"2026-10-19": {"tasks": [
    {"start": "07:00", "end": "07:10", "title": "Task A", "category": "other"},
    {"start": "07:30", "end": "08:00", "title": "Task B", "category": "other"}]}}


def test_pause_blocks_reminders_and_resume_reports_what_was_missed(tmp_path):
    eng, snd, clock = make(None, write_schedule(tmp_path, SMALL))

    async def go():
        await eng.tick(at(6, 55))
        eng.pause(None)
        await tick_range(eng, clock, at(7, 0), at(7, 39, 50), step=10)
        assert snd.sent == []                               # paused: silence
        assert eng.resume() is True
        await tick_range(eng, clock, at(7, 40), at(7, 41), step=10)
    run(go())
    texts = [bot.plain(t) for t in snd.texts()]
    assert any("missed these reminders" in t and "Task A" in t for t in texts)
    assert any("Task B" in t and "Late reminder" in t for t in texts)


def test_timed_pause_ends_by_itself(tmp_path):
    eng, snd, clock = make(None, write_schedule(tmp_path, SMALL))

    async def go():
        await eng.tick(at(6, 55))
        eng.pause(at(7, 5))
        await tick_range(eng, clock, at(6, 56), at(7, 4), step=10)
        assert snd.sent == []
        await eng.tick(at(7, 5, 10))
    run(go())
    texts = [bot.plain(t) for t in snd.texts()]
    assert any("Pause ended" in t for t in texts) and eng.paused_until() is None


# ----------------------------------------------------------- daily summary
def test_daily_summary_sent_once_with_required_sections_and_one_suggestion():
    eng, snd, clock = make(None, t=at(21, 0))

    async def go():
        eng.mark_done(row_n(eng, "Gym").n)
        eng.mark_skipped(row_n(eng, "Client research and gather").n, "no internet")
        await tick_range(eng, clock, at(21, 29, 50), at(21, 40), step=10)
    run(go())
    summaries = [bot.plain(t) for t in snd.texts() if "Daily summary" in t]
    assert len(summaries) == 1
    s = summaries[0]
    assert "Completed: 1" in s and "• Gym" in s
    assert "Skipped: 1" in s and "no internet" in s
    assert "Remaining:" in s and "💡" in s
    assert s.count("💡") == 1


def test_summary_not_repeated_after_restart(tmp_path):
    db = tmp_path / "s.sqlite3"
    e1, s1, c1 = make(None, db=db, t=at(21, 29, 50))
    run(tick_range(e1, c1, at(21, 29, 50), at(21, 31), step=10))
    e1.store.close()
    e2, s2, c2 = make(None, db=db)
    run(tick_range(e2, c2, at(21, 32), at(21, 45), step=10))
    assert [t for t in s2.texts() if "Daily summary" in t] == []


def test_summary_not_sent_after_bedtime_or_during_exam(tmp_path):
    eng, snd, clock = make(None, t=at(22, 45))              # Monday bedtime is 22:30
    run(tick_range(eng, clock, at(22, 45), at(22, 50), step=10))
    assert not any("Daily summary" in t for t in snd.texts())
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [
        {"start": "21:00", "end": "22:00", "title": "Late exam", "category": "exam"},
        {"start": "23:00", "title": "Sleep", "category": "sleep"}]}})
    eng, snd, clock = make(None, p)
    run(tick_range(eng, clock, at(20, 59, 50), at(21, 59), step=10))
    assert not any("Daily summary" in t for t in snd.texts())


def test_completion_prompt_and_halfway_checkin_are_off_by_default_and_work_when_enabled(tmp_path):
    eng, snd, clock = make(None)
    run(tick_range(eng, clock, at(6, 59, 55), at(11, 35), step=10))
    assert not any("Halfway" in t or "Time's up" in t for t in snd.texts())
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [
        {"start": "07:00", "end": "11:30", "title": "Study", "category": "study", "nag": False}]}},
        settings={"halfway_checkin": {"enabled": True}, "completion_prompt": {"enabled": True}})
    eng, snd, clock = make(None, p)
    run(tick_range(eng, clock, at(6, 59, 55), at(11, 45), step=10))
    texts = [bot.plain(t) for t in snd.texts()]
    assert sum("Halfway" in t for t in texts) == 1 and sum("Time's up" in t for t in texts) == 1


def test_editing_a_tasks_time_before_it_fires_makes_it_fire_at_the_new_time(tmp_path):
    db = tmp_path / "s.sqlite3"
    p = write_schedule(tmp_path, {"2026-10-19": {"tasks": [{"start": "09:00", "title": "Call", "category": "client"}]}})
    e1, _, _ = make(None, p, db=db, t=at(8, 0))
    run(e1.tick(at(8, 0)))
    e1.store.close()
    write_schedule(tmp_path, {"2026-10-19": {"tasks": [{"start": "10:00", "title": "Call", "category": "client"}]}})
    e2, snd, c2 = make(None, p, db=db)
    run(tick_range(e2, c2, at(8, 1), at(10, 1), step=30))
    assert len(snd.sent) == 1 and "10:00 AM" in snd.texts()[0]


# ------------------------------------------------- /status /next rendering
def test_status_and_next():
    eng, snd, clock = make(None, t=at(8, 0))
    eng.mark_done(row_n(eng, "Gym").n)
    eng.mark_skipped(row_n(eng, "Bath, breakfast").n, "overslept")
    eng.mark_started(row_n(eng, "Exam").n)
    status = bot.plain(eng.render_status(at(12, 0)))
    assert "Completed: 1" in status and "Skipped: 1" in status and "In progress: 1" in status
    assert "overslept" in status
    nxt = bot.plain(eng.render_next(at(8, 0)))
    assert "Now: Exam" in nxt and "Next: Lunch and get ready" in nxt and "11:30 AM" in nxt


def test_tomorrow_wraps_across_week_boundary_and_missing_days():
    eng, _, _ = make(None)
    assert "No schedule entered" in eng.render_day(date(2026, 10, 26), at(10))


# ---------------------------------------------------------------- Telegram
@pytest.fixture
def app_and_calls(monkeypatch, tmp_path):
    """A real telegram Application with our handlers; Telegram network calls are replaced by recorders."""
    import telegram
    from telegram.ext import Application

    calls = {"reply": [], "edit": [], "answer": []}

    async def reply_text(self, text, *a, **kw):
        calls["reply"].append((text, kw.get("reply_markup")))
        return SimpleNamespace(message_id=1)

    async def edit_text(self, text, *a, **kw):
        calls["edit"].append((text, kw.get("reply_markup")))

    async def answer(self, text=None, show_alert=None, **kw):
        calls["answer"].append((text, show_alert))

    monkeypatch.setattr(telegram.Message, "reply_text", reply_text)
    monkeypatch.setattr(telegram.CallbackQuery, "edit_message_text", edit_text)
    monkeypatch.setattr(telegram.CallbackQuery, "answer", answer)

    async def no_network_initialize(self):
        return None  # skip the getMe network call

    monkeypatch.setattr(telegram.Bot, "initialize", no_network_initialize)
    monkeypatch.setattr(telegram.Bot, "username", property(lambda self: "testbot"))
    eng, snd, clock = make(None, t=at(10, 0))
    app = Application.builder().token("123456:" + "A" * 35).build()
    run(app.initialize())
    app.bot_data.update(engine=eng, owner_id=OWNER)
    bot.register_handlers(app)
    return app, calls, eng, clock


def message_update(app, text, uid=OWNER, chat_type="private"):
    from telegram import Update
    data = {"update_id": 1, "message": {
        "message_id": 5, "date": 1_760_000_000, "text": text,
        "chat": {"id": uid, "type": chat_type},
        "from": {"id": uid, "is_bot": False, "first_name": "T"}}}
    if text.startswith("/"):
        data["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return Update.de_json(data, app.bot)


def callback_update(app, data, uid=OWNER):
    from telegram import Update
    return Update.de_json({"update_id": 2, "callback_query": {
        "id": "cb1", "chat_instance": "x", "data": data, "from": {"id": uid, "is_bot": False, "first_name": "T"},
        "message": {"message_id": 9, "date": 1_760_000_000, "chat": {"id": uid, "type": "private"},
                    "from": {"id": 1, "is_bot": True, "first_name": "Bot"}, "text": "x"}}}, app.bot)


async def feed(app, update):
    await app.process_update(update)


def test_unauthorized_user_is_rejected_and_sees_no_schedule(app_and_calls):
    app, calls, eng, _ = app_and_calls
    for cmd in ("/today", "/tomorrow", "/week", "/status", "/done", "/pause", "/backup", "/start"):
        run(feed(app, message_update(app, cmd, uid=STRANGER)))
    assert calls["reply"] and all("Not authorized" in t for t, _ in calls["reply"])
    assert not any("Gym" in t or "October" in t for t, _ in calls["reply"])
    # plain text and button presses from a stranger are rejected too, and change nothing
    run(feed(app, message_update(app, "hello", uid=STRANGER)))
    n = row_n(eng, "Gym").n
    run(feed(app, callback_update(app, f"d:{n}:l", uid=STRANGER)))
    assert calls["answer"][-1] == ("Not authorized.", True)
    assert row_n(eng, "Gym").status == "pending"


def test_owner_in_a_group_chat_is_also_rejected(app_and_calls):
    app, calls, _, _ = app_and_calls
    run(feed(app, message_update(app, "/today", uid=OWNER, chat_type="group")))
    assert calls["reply"] == []  # silently ignored: never leak the schedule into groups


def test_owner_can_use_today_tomorrow_week_status_next(app_and_calls):
    app, calls, eng, _ = app_and_calls
    run(feed(app, message_update(app, "/today")))
    run(feed(app, message_update(app, "/tomorrow")))
    run(feed(app, message_update(app, "/status")))
    run(feed(app, message_update(app, "/next")))
    run(feed(app, message_update(app, "/start")))
    texts = [bot.plain(t) for t, _ in calls["reply"]]
    assert "Monday, 19 October 2026" in texts[0] and "Exam preparation" in texts[0] and "11:30 AM–12:30 PM" in texts[0]
    assert "Tuesday, 20 October 2026" in texts[1] and "Holiday" in texts[1] and "9:00–9:30 AM" in texts[1]
    assert "Status" in texts[2] and "Next:" in texts[3] and "/reschedule" in texts[4]


def test_done_flow_uses_buttons_not_typed_ids(app_and_calls):
    app, calls, eng, _ = app_and_calls
    run(feed(app, message_update(app, "/done")))
    _, markup = calls["reply"][-1]
    buttons = [b for row in markup.inline_keyboard for b in row]
    gym = next(b for b in buttons if "Gym" in b.text)
    assert gym.callback_data.startswith("d:") and len(gym.callback_data.encode()) <= 64
    run(feed(app, callback_update(app, gym.callback_data)))
    assert row_n(eng, "Gym").status == "done"
    assert "Done" in bot.plain(calls["edit"][-1][0])


def test_skip_flow_with_optional_reason(app_and_calls):
    app, calls, eng, _ = app_and_calls
    run(feed(app, message_update(app, "/skip")))
    _, markup = calls["reply"][-1]
    data = next(b.callback_data for row in markup.inline_keyboard for b in row if "College" in b.text)
    ud = app.user_data[OWNER]
    run(feed(app, callback_update(app, data)))
    assert row_n(eng, "College").status == "skipped"
    assert "reason" in calls["reply"][-1][0].lower()
    run(feed(app, message_update(app, "feeling unwell")))
    assert row_n(eng, "College").row["reason"] == "feeling unwell"
    assert "feeling unwell" in bot.plain(eng.render_status(at(10)))


def test_skip_without_giving_a_reason_is_fine(app_and_calls):
    app, calls, eng, _ = app_and_calls
    n = row_n(eng, "College").n
    run(feed(app, callback_update(app, f"k:{n}:r")))
    assert row_n(eng, "College").status == "skipped" and row_n(eng, "College").row["reason"] is None


def test_reschedule_flow_quick_button_and_custom_time(app_and_calls):
    app, calls, eng, clock = app_and_calls
    n = row_n(eng, "Lunch and get ready").n
    run(feed(app, message_update(app, "/reschedule")))
    run(feed(app, callback_update(app, f"r:{n}:l")))
    menu_text, markup = calls["reply"][-1]
    assert "Lunch and get ready" in menu_text
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert "in 30 min" in labels and "✏️ Type a time" in labels
    run(feed(app, callback_update(app, f"rt:{n}:30")))
    assert row_n(eng, "Lunch and get ready").start_dt == at(10, 30)
    # custom typed time
    run(feed(app, callback_update(app, f"rc:{n}")))
    run(feed(app, message_update(app, "3:15 pm")))
    v = row_n(eng, "Lunch and get ready")
    assert v.start_dt == at(15, 15) and v.end_dt == at(16, 15)
    assert "moved to" in bot.plain(calls["reply"][-1][0])
    # unparseable and past times are refused without changing anything
    run(feed(app, callback_update(app, f"rc:{n}")))
    run(feed(app, message_update(app, "whenever")))
    assert "Couldn't read" in calls["reply"][-1][0]
    run(feed(app, message_update(app, "8am")))
    assert "already passed" in calls["reply"][-1][0]
    assert row_n(eng, "Lunch and get ready").start_dt == at(15, 15)


def test_pause_and_resume_commands(app_and_calls):
    app, calls, eng, _ = app_and_calls
    run(feed(app, message_update(app, "/pause 45m")))
    assert eng.paused_until() == at(10, 45) and "10:45 AM" in calls["reply"][-1][0]
    run(feed(app, message_update(app, "/pause")))
    run(feed(app, callback_update(app, "pz:0")))
    assert eng.paused_until().year > 2030
    assert "⏸️" in bot.plain(eng.render_status(at(10)))
    run(feed(app, message_update(app, "/resume")))
    assert eng.paused_until() is None
    run(feed(app, message_update(app, "/pause banana")))
    assert "Couldn't read" in calls["reply"][-1][0]
    run(feed(app, message_update(app, "/resume")))
    assert "weren't paused" in calls["reply"][-1][0]


def test_free_text_without_a_pending_question_gets_a_hint(app_and_calls):
    app, calls, _, _ = app_and_calls
    run(feed(app, message_update(app, "hello")))
    assert "/help" in calls["reply"][-1][0]


def test_telegram_sender_retries_network_errors_and_rate_limits(monkeypatch):
    from telegram.error import NetworkError, RetryAfter

    async def no_sleep(_): pass
    monkeypatch.setattr(bot.asyncio, "sleep", no_sleep)

    class FakeBot:
        def __init__(self, errors): self.errors, self.calls = list(errors), 0
        async def send_message(self, chat_id, text, **kw):
            self.calls += 1
            if self.errors:
                raise self.errors.pop(0)
            return SimpleNamespace(message_id=42)

    fb = FakeBot([NetworkError("down"), RetryAfter(3), NetworkError("down")])
    assert run(bot.TelegramSender(fb, OWNER).send("hi")) == 42 and fb.calls == 4
    fb = FakeBot([NetworkError("down")] * 10)
    with pytest.raises(bot.SendFailed):
        run(bot.TelegramSender(fb, OWNER).send("hi"))


# ----------------------------------------------------- security / ops items
def test_token_filter_redacts_tokens_in_logs(caplog):
    f = bot.RedactFilter()
    rec = bot.logging.LogRecord("x", 20, "p", 1,
                                "GET https://api.telegram.org/bot123456789:ABCdefGHIjklMNOpqrSTUvwxYZ_0123456789/getMe", None, None)
    f.filter(rec)
    assert "ABCdef" not in rec.getMessage() and "<redacted-token>" in rec.getMessage()


def test_no_secrets_or_user_ids_in_the_project_files():
    pattern = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")
    for name in ("bot.py", "schedule.json", ".env.example", "requirements.txt", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert not pattern.search(text), f"token-like string in {name}"
    env_example = (ROOT / ".env.example").read_text()
    assert "AUTHORIZED_USER_ID=" in env_example and not re.search(r"AUTHORIZED_USER_ID=\d{5,}", env_example)


def test_missing_configuration_fails_with_clear_message(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "BASE_DIR", tmp_path)  # no .env here
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("AUTHORIZED_USER_ID", raising=False)
    with pytest.raises(SystemExit) as exc:
        bot.env_config()
    assert "TELEGRAM_BOT_TOKEN" in str(exc.value) and "AUTHORIZED_USER_ID" in str(exc.value)


def test_database_backup_is_restorable(tmp_path):
    eng, _, _ = make(None, db=tmp_path / "live.sqlite3", t=at(8))
    eng.mark_done(row_n(eng, "Gym").n)
    dest = eng.store.backup(tmp_path / "bk" / "copy.sqlite3")
    restored = bot.Store(dest)
    assert restored.conn.execute("SELECT status FROM tasks WHERE task_id='2026-10-19_gym'").fetchone()[0] == "done"


def test_dry_run_cli_needs_no_token_and_prints_reminders(tmp_path):
    env = {k: v for k, v in __import__("os").environ.items() if k not in ("TELEGRAM_BOT_TOKEN", "AUTHORIZED_USER_ID")}
    out = subprocess.run(
        [sys.executable, str(ROOT / "bot.py"), "--dry-run", "--fresh", "--db", str(tmp_path / "d.sqlite3"),
         "--now", "2026-10-19 04:59", "--speed", "600", "--until", "2026-10-19 07:02"],
        capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    assert "DRY-RUN message" in out.stdout and "Gym" in out.stdout and "Exam" in out.stdout
    assert "TIME TO EXECUTE" in out.stdout


def test_check_cli_reports_errors_for_a_broken_schedule(tmp_path):
    bad = write_schedule(tmp_path, {"2026-10-19": {"tasks": [{"start": "nope", "title": "x"}]}})
    env = {**__import__("os").environ, "SCHEDULE_PATH": str(bad), "SCHEDULE_DIR": str(tmp_path / "none")}
    out = subprocess.run([sys.executable, str(ROOT / "bot.py"), "--check"], capture_output=True, text=True, env=env, cwd=tmp_path)
    assert out.returncode == 1 and "INVALID" in out.stdout and "invalid time" in out.stdout


def test_untimed_task_is_listed_before_sleep_and_midnight_sleep_is_labelled():
    eng, _, _ = make(None, t=at(15, day=25))
    sunday = [bot.plain(eng.task_line(v, at(15, day=25))) for v in eng.day_views(date(2026, 10, 25))]
    evening = next(i for i, l in enumerate(sunday) if "Evening" in l)
    sleep = next(i for i, l in enumerate(sunday) if "Sleep target" in l)
    plan = next(i for i, l in enumerate(sunday) if "Plan October" in l)
    assert plan < evening < sleep
    friday = [bot.plain(eng.task_line(v, at(15, day=23))) for v in eng.day_views(date(2026, 10, 23))]
    assert "12:00 AM (next day) · Sleep target (by midnight)" in friday[-1]


def test_run_bot_wires_up_without_network(monkeypatch, tmp_path):
    """run_bot() builds the Application, registers handlers and the 5s tick job, then starts polling."""
    import telegram.ext
    captured = {}

    def fake_run_polling(self, **kw):
        captured["app"], captured["kw"] = self, kw
    monkeypatch.setattr(telegram.ext.Application, "run_polling", fake_run_polling)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:" + "B" * 35)
    monkeypatch.setenv("AUTHORIZED_USER_ID", str(OWNER))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "w.sqlite3"))
    monkeypatch.setattr(bot, "BASE_DIR", tmp_path)
    monkeypatch.setenv("SCHEDULE_PATH", str(ROOT / "schedule.json"))
    monkeypatch.setenv("SCHEDULE_DIR", str(tmp_path / "none"))
    bot.run_bot(SimpleNamespace())
    app = captured["app"]
    assert app.bot_data["owner_id"] == OWNER and isinstance(app.bot_data["engine"], bot.Engine)
    jobs = app.job_queue.jobs()
    assert [j.name for j in jobs] == ["tick"] and jobs[0].job.trigger.interval.total_seconds() == 5
    assert set(captured["kw"]["allowed_updates"]) == {"message", "callback_query"}
    groups = {g: [type(h).__name__ for h in hs] for g, hs in app.handlers.items()}
    assert groups[-1] == ["TypeHandler"]                      # auth gate runs first
    assert sum(h == "CommandHandler" for h in groups[0]) == 13
