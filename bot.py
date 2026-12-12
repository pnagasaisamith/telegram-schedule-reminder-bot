#!/usr/bin/env python3
"""Personal Telegram schedule reminder bot.

Reads the timetable from schedule.json (plus optional schedules/*.json), sends a
reminder the moment each activity starts, keeps nagging until you respond, and
tracks task state in SQLite so nothing is sent twice after a restart.

Run `python bot.py --help` for the command line options.
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import logging.handlers
import os
import re
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("reminder-bot")

CATEGORIES = {
    "gym", "routine", "meal", "study", "college", "client", "exam", "sleep",
    "break", "free", "review", "planning", "commute", "other",
}

DEFAULT_ACTIONS = {
    "gym": "Warm up, finish your workout, and drink water.",
    "routine": "Get it done calmly and be ready on time.",
    "meal": "Eat properly and drink water.",
    "study": "Phone away. Start now and note your mistakes.",
    "college": "Leave on time with ID, notes, and charger.",
    "client": "Open the client notes and work on the next concrete deliverable.",
    "exam": "Stay calm and read each question twice.",
    "sleep": "Phone away, lights out. Sleep protects tomorrow.",
    "break": "Step away from the screen. Stretch and drink water.",
    "free": "Relax. This is planned rest.",
    "review": "Review what you did and write down mistakes and next steps.",
    "planning": "Write the plan and your top priorities.",
    "commute": "Leave on time and keep your essentials with you.",
    "other": "Start now.",
}

# (emoji, headline) used in the reminder header for each category.
HEADERS = {
    "sleep": ("😴", "WIND DOWN"),
    "meal": ("🍽️", "FUEL UP"),
    "break": ("☕", "BREAK TIME"),
    "free": ("🌿", "FREE TIME"),
    "exam": ("📝", "EXAM TIME"),
    "gym": ("💪", "TIME TO EXECUTE"),
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "brand": "MY WEEK PLAN",
    "tick_seconds": 5,
    "late_grace_seconds": 120,
    "startup_message": True,
    "nag": {
        "enabled": True,
        "first_interval_min": 5,
        "first_count": 3,
        "escalated_interval_min": 1,
        "max_minutes_when_no_end": 30,
        "delete_previous": True,
        "categories_off": ["sleep", "exam", "free", "break"],
    },
    "halfway_checkin": {"enabled": False, "min_duration_min": 120},
    "completion_prompt": {"enabled": False},
    "daily_summary": {"enabled": True, "time": "21:30", "default_bedtime": "23:00"},
}


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
def esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


def fmt_time(dt: datetime) -> str:
    """12-hour display, e.g. '7:00 AM' (portable: no %-I, which Windows lacks)."""
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def fmt_range(start: Optional[datetime], end: Optional[datetime]) -> str:
    if start is None:
        return ""
    a = fmt_time(start)
    if end is None:
        return a
    b = fmt_time(end)
    if a[-2:] == b[-2:] and start.date() == end.date():
        a = a[:-3]
    return f"{a}–{b}"


def fmt_date(d: date) -> str:
    return f"{d:%A}, {d.day} {d:%B %Y}"


def fmt_duration(td: timedelta) -> str:
    minutes = max(0, int(td.total_seconds() // 60))
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h}h {m}m"
    return f"{h}h" if h else f"{m}m"


def plain(text: str) -> str:
    """Strip the small HTML subset we use, for console output."""
    return html.unescape(re.sub(r"</?(b|i|code)>", "", text))


def chunk_text(text: str, limit: int = 3800) -> list[str]:
    """Split text on line boundaries to stay under Telegram's 4096 char limit."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    if cur:
        chunks.append(cur)
    return chunks or [""]


# --------------------------------------------------------------------------- #
# Schedule loading and validation
# --------------------------------------------------------------------------- #
class ScheduleError(Exception):
    """The schedule files contain errors. The message lists every problem."""


_HHMM = re.compile(r"^(?:([01]?\d|2[0-3]):([0-5]\d)|24:00)$")


def parse_hhmm(value: Any) -> int:
    """'HH:MM' (24-hour) -> minutes since midnight. '24:00' means end of day."""
    m = _HHMM.match(str(value).strip())
    if not m:
        raise ValueError(f"invalid time {value!r} (use 24-hour HH:MM, e.g. 07:00)")
    if value.strip() == "24:00":
        return 1440
    return int(m.group(1)) * 60 + int(m.group(2))


def slugify(text: str, max_len: int = 28) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len].strip("-") or "task"


def deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@dataclass(frozen=True)
class TaskCfg:
    id: str
    date: date
    title: str
    category: str
    start: Optional[int]          # minutes since midnight, None = untimed
    end: Optional[int]
    when: str                     # label for untimed tasks, e.g. "Evening"
    action: str
    optional: bool
    conditional: str              # e.g. "only if rested"
    unconfirmed: str              # e.g. "Subject and venue to be confirmed"
    remind: bool
    nag: Optional[bool]           # explicit per-task override
    allow_overlap: bool

    @property
    def tracked(self) -> bool:
        """Sleep targets are markers, not tasks you can fail."""
        return self.category != "sleep"

    @property
    def required(self) -> bool:
        return self.tracked and not self.optional and not self.conditional


class Schedule:
    def __init__(self, tz: ZoneInfo, settings: dict, days: dict[date, list[TaskCfg]], notes: dict[date, str]):
        self.tz = tz
        self.settings = settings
        self.days = days
        self.notes = notes
        self.by_id = {t.id: t for tasks in days.values() for t in tasks}

    def tasks_on(self, d: date) -> list[TaskCfg]:
        return self.days.get(d, [])

    def dates(self) -> list[date]:
        return sorted(self.days)

    def dt(self, d: date, minutes: int) -> datetime:
        return datetime.combine(d, time(0), tzinfo=self.tz) + timedelta(minutes=minutes)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ScheduleError(f"{path.name}: invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}")
    except OSError as e:
        raise ScheduleError(f"cannot read {path}: {e}")


def load_schedule(main_path: Path, extra_dir: Optional[Path] = None) -> tuple[Schedule, list[str]]:
    """Load and validate the schedule. Returns (schedule, warnings). Raises ScheduleError."""
    errors: list[str] = []
    files = [main_path]
    if extra_dir and extra_dir.is_dir():
        files += sorted(extra_dir.glob("*.json"))

    main = _read_json(main_path)
    tz_name = main.get("timezone", "Asia/Kolkata")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ScheduleError(f"unknown timezone {tz_name!r} (on Windows run: pip install tzdata)")
    settings = deep_merge(DEFAULT_SETTINGS, main.get("settings", {}))
    try:
        parse_hhmm(settings["daily_summary"]["time"])
        parse_hhmm(settings["daily_summary"]["default_bedtime"])
    except ValueError as e:
        errors.append(f"settings.daily_summary: {e}")

    days: dict[date, list[TaskCfg]] = {}
    notes: dict[date, str] = {}
    seen_in: dict[date, str] = {}

    for path in files:
        data = main if path == main_path else _read_json(path)
        for date_str, day in (data.get("days") or {}).items():
            where = f"{path.name} {date_str}"
            try:
                d = date.fromisoformat(date_str)
            except ValueError:
                errors.append(f"{where}: invalid date (use YYYY-MM-DD)")
                continue
            if d in seen_in:
                errors.append(f"{where}: date already defined in {seen_in[d]}")
                continue
            seen_in[d] = path.name
            notes[d] = str(day.get("note", ""))
            tasks, used_ids = [], set()
            for i, raw in enumerate(day.get("tasks") or [], 1):
                label = f"{where} task #{i}"
                try:
                    cfg = _build_task(d, raw, used_ids)
                except ValueError as e:
                    errors.append(f"{label} ({raw.get('title', '?') if isinstance(raw, dict) else '?'}): {e}")
                    continue
                used_ids.add(cfg.id)
                tasks.append(cfg)
            days[d] = tasks

    if errors:
        raise ScheduleError("\n".join(errors))
    if not days:
        raise ScheduleError("the schedule has no days")

    sched = Schedule(tz, settings, days, notes)
    warnings = []
    for d in sched.dates():
        for a, b in find_conflicts([_static_view(sched, t) for t in sched.tasks_on(d)]):
            warnings.append(f"{d}: '{a.title}' overlaps '{b.title}'")
    return sched, warnings


def _build_task(d: date, raw: Any, used_ids: set[str]) -> TaskCfg:
    if not isinstance(raw, dict):
        raise ValueError("task must be an object")
    title = str(raw.get("title", "")).strip()
    if not title:
        raise ValueError("missing 'title'")
    category = str(raw.get("category", "other")).strip().lower()
    if category not in CATEGORIES:
        raise ValueError(f"unknown category {category!r} (allowed: {', '.join(sorted(CATEGORIES))})")
    start = parse_hhmm(raw["start"]) if raw.get("start") not in (None, "") else None
    end = parse_hhmm(raw["end"]) if raw.get("end") not in (None, "") else None
    if start is None:
        if end is not None:
            raise ValueError("'end' given without 'start'")
        if not raw.get("when"):
            raise ValueError("untimed tasks need a 'when' label (e.g. \"Evening\")")
    elif end is not None and end <= start:
        raise ValueError(f"end {raw['end']} must be after start {raw['start']}")
    for flag in ("optional", "remind", "allow_overlap"):
        if flag in raw and not isinstance(raw[flag], bool):
            raise ValueError(f"'{flag}' must be true or false")
    if "nag" in raw and not isinstance(raw["nag"], bool):
        raise ValueError("'nag' must be true or false")

    base = str(raw.get("id") or slugify(title))
    tid, n = f"{d.isoformat()}_{base}", 2
    while tid in used_ids:
        tid = f"{d.isoformat()}_{base}-{n}"
        n += 1
    return TaskCfg(
        id=tid, date=d, title=title, category=category, start=start, end=end,
        when=str(raw.get("when", "")),
        action=str(raw.get("action") or DEFAULT_ACTIONS[category]),
        optional=bool(raw.get("optional", False)),
        conditional=str(raw.get("conditional", "")),
        unconfirmed=str(raw.get("unconfirmed", "")),
        remind=bool(raw.get("remind", True)) and start is not None,
        nag=raw.get("nag"),
        allow_overlap=bool(raw.get("allow_overlap", False)),
    )


# --------------------------------------------------------------------------- #
# Task views (config + persisted state) and conflict detection
# --------------------------------------------------------------------------- #
@dataclass
class TaskView:
    cfg: TaskCfg
    row: dict
    start_dt: Optional[datetime]
    end_dt: Optional[datetime]

    @property
    def id(self) -> str: return self.cfg.id
    @property
    def n(self) -> int: return self.row["n"]
    @property
    def title(self) -> str: return self.cfg.title
    @property
    def category(self) -> str: return self.cfg.category
    @property
    def status(self) -> str: return self.row["status"]
    @property
    def epoch(self) -> int: return self.row["epoch"]
    @property
    def rescheduled(self) -> bool: return bool(self.row["override_start"])

    @property
    def display_date(self) -> date:
        return self.start_dt.date() if self.rescheduled and self.start_dt else self.cfg.date

    @property
    def allow_overlap(self) -> bool: return self.cfg.allow_overlap

    def due_end(self) -> Optional[datetime]:
        return self.end_dt or self.start_dt

    def is_overdue(self, now: datetime) -> bool:
        due = self.due_end()
        return self.cfg.required and self.status == "pending" and due is not None and due < now

    def is_current(self, now: datetime) -> bool:
        return bool(self.start_dt and self.end_dt and self.start_dt <= now < self.end_dt)


def _static_view(sched: Schedule, cfg: TaskCfg) -> TaskView:
    s = sched.dt(cfg.date, cfg.start) if cfg.start is not None else None
    e = sched.dt(cfg.date, cfg.end) if cfg.end is not None else None
    return TaskView(cfg, {"n": 0, "status": "pending", "epoch": 0, "override_start": None}, s, e)


def find_conflicts(views: list[TaskView]) -> list[tuple[TaskView, TaskView]]:
    """Pairs of timed, non-skipped tasks whose times overlap (touching edges are fine)."""
    timed = [v for v in views if v.start_dt and v.status != "skipped" and not v.allow_overlap]
    out = []
    for i, a in enumerate(timed):
        for b in timed[i + 1:]:
            a_end, b_end = a.end_dt or a.start_dt, b.end_dt or b.start_dt
            if a.end_dt is None and b.end_dt is None:
                clash = a.start_dt == b.start_dt
            elif a.end_dt is None:
                clash = b.start_dt <= a.start_dt < b_end
            elif b.end_dt is None:
                clash = a.start_dt <= b.start_dt < a_end
            else:
                clash = a.start_dt < b_end and b.start_dt < a_end
            if clash:
                out.append((a, b))
    return out


# --------------------------------------------------------------------------- #
# SQLite store
# --------------------------------------------------------------------------- #
class Store:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS tasks (
        n INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL UNIQUE,
        date TEXT NOT NULL,
        cfg_start TEXT,
        status TEXT NOT NULL DEFAULT 'pending',   -- pending | started | done | skipped
        reason TEXT,
        status_at TEXT,
        epoch INTEGER NOT NULL DEFAULT 0,         -- bumps on reschedule so reminders can fire again
        override_start TEXT,
        override_end TEXT,
        reminder_state TEXT,                      -- NULL | sent | late | missed | suppressed
        reminded_at TEXT,
        next_nag_at TEXT,
        nag_count INTEGER NOT NULL DEFAULT 0,
        last_nag_msg_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS reminder_log (
        task_id TEXT NOT NULL,
        epoch INTEGER NOT NULL,
        kind TEXT NOT NULL,
        seq INTEGER NOT NULL,
        sent_at TEXT NOT NULL,
        PRIMARY KEY (task_id, epoch, kind, seq)
    );
    """

    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, isolation_level=None)  # autocommit
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(self.SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # meta
    def get_meta(self, key: str) -> Optional[str]:
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: Optional[str]) -> None:
        if value is None:
            self.conn.execute("DELETE FROM meta WHERE key=?", (key,))
        else:
            self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # tasks
    def ensure_task(self, cfg: TaskCfg) -> dict:
        cfg_start = str(cfg.start) if cfg.start is not None else None
        self.conn.execute("INSERT OR IGNORE INTO tasks(task_id,date,cfg_start) VALUES(?,?,?)",
                          (cfg.id, cfg.date.isoformat(), cfg_start))
        row = self.row(cfg.id)
        # If you edit a task's time in schedule.json before it has fired, let it fire at the new time.
        if row["cfg_start"] != cfg_start and row["status"] == "pending" and not row["override_start"]:
            self.conn.execute("UPDATE tasks SET cfg_start=?, reminder_state=NULL, reminded_at=NULL, "
                              "next_nag_at=NULL, nag_count=0, epoch=epoch+1 WHERE task_id=?",
                              (cfg_start, cfg.id))
            row = self.row(cfg.id)
        return row

    def row(self, task_id: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    def row_by_n(self, n: int) -> Optional[dict]:
        r = self.conn.execute("SELECT * FROM tasks WHERE n=?", (n,)).fetchone()
        return dict(r) if r else None

    def update(self, task_id: str, if_epoch: Optional[int] = None, **fields: Any) -> None:
        """Update columns. If if_epoch is given, only apply while the task is still in that epoch."""
        sets = ", ".join(f"{k}=?" for k in fields)
        sql, args = f"UPDATE tasks SET {sets} WHERE task_id=?", [*fields.values(), task_id]
        if if_epoch is not None:
            sql += " AND epoch=?"
            args.append(if_epoch)
        self.conn.execute(sql, args)

    # duplicate prevention
    def claim(self, task_id: str, epoch: int, kind: str, seq: int, when: str) -> bool:
        cur = self.conn.execute("INSERT OR IGNORE INTO reminder_log VALUES(?,?,?,?,?)",
                                (task_id, epoch, kind, seq, when))
        return cur.rowcount == 1

    def release(self, task_id: str, epoch: int, kind: str, seq: int) -> None:
        self.conn.execute("DELETE FROM reminder_log WHERE task_id=? AND epoch=? AND kind=? AND seq=?",
                          (task_id, epoch, kind, seq))

    def backup(self, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        out = sqlite3.connect(str(dest))
        try:
            self.conn.backup(out)
        finally:
            out.close()
        return dest


# --------------------------------------------------------------------------- #
# Clocks and senders
# --------------------------------------------------------------------------- #
class Clock:
    def __init__(self, tz: ZoneInfo):
        self.tz = tz

    def now(self) -> datetime:
        return datetime.now(self.tz)


class SimClock(Clock):
    """Simulated clock for --dry-run: starts at `start`, runs `speed` times faster than real time."""

    def __init__(self, tz: ZoneInfo, start: datetime, speed: float = 1.0):
        super().__init__(tz)
        self._base_sim, self._base_real, self.speed = start, datetime.now(), speed

    def now(self) -> datetime:
        return self._base_sim + (datetime.now() - self._base_real) * self.speed

    def set(self, dt: datetime) -> None:
        self._base_sim, self._base_real = dt, datetime.now()


class SendFailed(Exception):
    pass


Buttons = list[list[tuple[str, str]]]


class Sender:
    async def send(self, text: str, buttons: Optional[Buttons] = None) -> Optional[int]:
        raise NotImplementedError

    async def delete(self, message_id: int) -> None:
        raise NotImplementedError


class ConsoleSender(Sender):
    """Dry-run sender: prints instead of calling Telegram."""

    def __init__(self, clock: Clock, out=print):
        self.clock, self.out, self._id, self.sent = clock, out, 0, []

    async def send(self, text, buttons=None):
        self._id += 1
        self.sent.append((self._id, text, buttons))
        stamp = self.clock.now().strftime("%a %d %b %H:%M:%S")
        btn = ""
        if buttons:
            btn = "\n   buttons: " + " | ".join(label for row in buttons for label, _ in row)
        body = "\n".join("   " + line for line in plain(text).split("\n"))
        self.out(f"\n┌─ [DRY-RUN message #{self._id} @ {stamp} IST]\n{body}{btn}\n└─")
        return self._id

    async def delete(self, message_id):
        self.out(f"   (dry-run: deleted message #{message_id})")


class TelegramSender(Sender):
    """Sends to the owner's chat with retry on rate limits and network errors."""

    def __init__(self, bot, chat_id: int):
        self.bot, self.chat_id = bot, chat_id

    @staticmethod
    def markup(buttons: Optional[Buttons]):
        if not buttons:
            return None
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in buttons])

    async def send(self, text, buttons=None):
        from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
        delay = 1.0
        for attempt in range(1, 5):
            try:
                msg = await self.bot.send_message(self.chat_id, text, parse_mode="HTML",
                                                  reply_markup=self.markup(buttons))
                return msg.message_id
            except RetryAfter as e:
                wait = float(getattr(e.retry_after, "total_seconds", lambda: e.retry_after)())
                log.warning("Telegram rate limit, waiting %.0fs", wait)
                await asyncio.sleep(wait + 1)
            except (TimedOut, NetworkError) as e:
                log.warning("Telegram network error (attempt %d/4): %s", attempt, type(e).__name__)
                await asyncio.sleep(delay)
                delay *= 2
            except (Forbidden, BadRequest) as e:
                raise SendFailed(f"Telegram rejected the message: {e.message}") from e
        raise SendFailed("Telegram unreachable after 4 attempts")

    async def delete(self, message_id):
        try:
            await self.bot.delete_message(self.chat_id, message_id)
        except Exception as e:  # message may be gone or older than 48h
            log.debug("could not delete message %s: %s", message_id, type(e).__name__)


# --------------------------------------------------------------------------- #
# Time input parsing
# --------------------------------------------------------------------------- #
_REL = re.compile(r"^(?:\+|in\s+)?\s*(\d+)\s*(m|min|mins|minutes?|h|hr|hrs|hours?)?$", re.I)
_REL_HM = re.compile(r"^(?:\+|in\s+)?\s*(\d+)\s*h(?:rs?|ours?)?\s*(\d+)\s*m?(?:in|ins|inutes?)?$", re.I)
_DURATION_WORDS = re.compile(r"^\d+\s*(h|hr|hrs|hours?|m|min|mins|minutes?)(\s*\d+\s*m?)?$")
_CLOCK = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?$", re.I)


def parse_duration(text: str) -> Optional[timedelta]:
    """'45', '30m', '2h', '1h30m', 'in 20 min' -> timedelta (bare number = minutes)."""
    t = text.strip().lower()
    m = _REL_HM.match(t)
    if m:
        return timedelta(hours=int(m.group(1)), minutes=int(m.group(2)))
    m = _REL.match(t)
    if m and int(m.group(1)) > 0:
        n, unit = int(m.group(1)), (m.group(2) or "m").lower()
        return timedelta(hours=n) if unit.startswith("h") else timedelta(minutes=n)
    return None


def parse_when(text: str, now: datetime) -> Optional[datetime]:
    """Parse '19:30', '7pm', '7:30 am', '+45', '1h30m', 'tomorrow 7am'. Returns None if unparseable.
    A bare number is a 24-hour clock hour ('19' = 19:00); use '+45' or '45m' for minutes from now."""
    t = text.strip().lower()
    shift = 0
    for word in ("tomorrow", "tmrw", "tmr"):
        if t.startswith(word):
            shift, t = 1, t[len(word):].strip()
            break
    else:
        if t.startswith("today"):
            t = t[5:].strip()
    if not t:
        return None
    if shift == 0 and (re.match(r"^(\+|in\s)", t) or _DURATION_WORDS.match(t)):
        dur = parse_duration(t)
        return now + dur if dur else None
    m = _CLOCK.match(t)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").replace(".", "")
    if mi > 59:
        return None
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    elif h > 23:
        return None
    return datetime.combine(now.date() + timedelta(days=shift), time(h, mi), tzinfo=now.tzinfo)


# --------------------------------------------------------------------------- #
# Engine: schedule + state + reminder logic
# --------------------------------------------------------------------------- #
class Engine:
    def __init__(self, schedule: Schedule, store: Store, sender: Sender, clock: Clock):
        self.schedule, self.store, self.sender, self.clock = schedule, store, sender, clock
        self.settings = schedule.settings
        self.chat_id: Optional[int] = None
        self._lock = asyncio.Lock()

    def now(self) -> datetime:
        return self.clock.now()

    # ---- views ---------------------------------------------------------- #
    def _view(self, cfg: TaskCfg) -> TaskView:
        row = self.store.ensure_task(cfg)
        s = e = None
        if row["override_start"]:
            s = datetime.fromisoformat(row["override_start"])
            e = datetime.fromisoformat(row["override_end"]) if row["override_end"] else None
        elif cfg.start is not None:
            s = self.schedule.dt(cfg.date, cfg.start)
            e = self.schedule.dt(cfg.date, cfg.end) if cfg.end is not None else None
        return TaskView(cfg, row, s, e)

    def views_for_dates(self, dates: list[date]) -> list[TaskView]:
        return [self._view(c) for d in dates for c in self.schedule.tasks_on(d)]

    def day_views(self, d: date) -> list[TaskView]:
        """Tasks displayed on day d: moved-in tasks included, moved-away tasks excluded. Chronological."""
        views = [v for v in self.views_for_dates([d - timedelta(days=1), d, d + timedelta(days=1)])
                 if v.display_date == d]
        # Untimed tasks (e.g. "Evening") sit right after the timed task that precedes them in the file.
        keyed, anchor = [], None
        for i, v in enumerate(views):
            if v.start_dt:
                anchor = v.due_end()
                keyed.append(((v.start_dt, 0, i), v))
            else:
                keyed.append(((anchor or datetime.min.replace(tzinfo=self.schedule.tz), 1, i), v))
        return [v for _, v in sorted(keyed, key=lambda kv: kv[0])]

    def view_by_n(self, n: int) -> Optional[TaskView]:
        row = self.store.row_by_n(n)
        cfg = self.schedule.by_id.get(row["task_id"]) if row else None
        return self._view(cfg) if cfg else None

    def pending_today(self, now: datetime) -> list[TaskView]:
        return [v for v in self.day_views(now.date()) if v.cfg.tracked and v.status in ("pending", "started")]

    # ---- settings helpers ----------------------------------------------- #
    def nag_enabled(self, v: TaskView) -> bool:
        cfg = self.settings["nag"]
        if not cfg["enabled"] or not v.cfg.remind:
            return False
        if v.cfg.nag is not None:
            return v.cfg.nag
        if v.cfg.optional or v.cfg.conditional:
            return False
        return v.category not in cfg["categories_off"]

    def nag_deadline(self, v: TaskView) -> datetime:
        if v.end_dt:
            return v.end_dt
        return v.start_dt + timedelta(minutes=self.settings["nag"]["max_minutes_when_no_end"])

    def nag_interval(self, count_so_far: int) -> timedelta:
        nag = self.settings["nag"]
        minutes = nag["first_interval_min"] if count_so_far < nag["first_count"] else nag["escalated_interval_min"]
        return timedelta(minutes=minutes)

    def bedtime(self, d: date) -> datetime:
        sleeps = [v.start_dt for v in self.day_views(d)
                  if v.category == "sleep" and v.start_dt and v.status != "skipped"]
        if sleeps:
            return min(sleeps)
        return self.schedule.dt(d, parse_hhmm(self.settings["daily_summary"]["default_bedtime"]))

    def exam_active(self, now: datetime) -> bool:
        views = self.views_for_dates([now.date() - timedelta(days=1), now.date()])
        return any(v.category == "exam" and v.status in ("pending", "started") and v.is_current(now) for v in views)

    # ---- pause ---------------------------------------------------------- #
    def paused_until(self) -> Optional[datetime]:
        """None if running. A far-future datetime means 'until /resume'."""
        v = self.store.get_meta("paused_until")
        return datetime.fromisoformat(v) if v else None

    def pause(self, until: Optional[datetime]) -> datetime:
        end = until or (self.now() + timedelta(days=3650))
        self.store.set_meta("paused_until", end.isoformat())
        return end

    def resume(self) -> bool:
        was = self.store.get_meta("paused_until") is not None
        self.store.set_meta("paused_until", None)
        return was

    # ---- user actions --------------------------------------------------- #
    def _set_status(self, v: TaskView, status: str, reason: Optional[str] = None) -> None:
        self.store.update(v.id, status=status, status_at=self.now().isoformat(),
                          reason=reason if status == "skipped" else None)

    def mark_done(self, n: int) -> Optional[TaskView]:
        v = self.view_by_n(n)
        if v:
            self._set_status(v, "done")
        return self.view_by_n(n) if v else None

    def mark_started(self, n: int) -> Optional[TaskView]:
        v = self.view_by_n(n)
        if v and v.status == "pending":
            self._set_status(v, "started")
        return self.view_by_n(n) if v else None

    def mark_skipped(self, n: int, reason: Optional[str] = None) -> Optional[TaskView]:
        v = self.view_by_n(n)
        if v:
            self._set_status(v, "skipped", reason)
        return self.view_by_n(n) if v else None

    def set_reason(self, n: int, reason: str) -> None:
        v = self.view_by_n(n)
        if v and v.status == "skipped":
            self.store.update(v.id, reason=reason[:300])

    def reschedule(self, n: int, new_start: datetime) -> tuple[TaskView, list[TaskView]]:
        """Move a task to new_start (keeping its duration). Returns (view, tasks it now overlaps)."""
        v = self.view_by_n(n)
        if v is None:
            raise KeyError(n)
        duration = (v.end_dt - v.start_dt) if v.start_dt and v.end_dt else None
        self.store.update(
            v.id, status="pending", reason=None, status_at=self.now().isoformat(),
            override_start=new_start.isoformat(),
            override_end=(new_start + duration).isoformat() if duration else None,
            epoch=v.epoch + 1, reminder_state=None, reminded_at=None, next_nag_at=None, nag_count=0,
        )
        nv = self.view_by_n(n)
        clashes = [b if a.id == nv.id else a for a, b in find_conflicts(self.day_views(nv.display_date))
                   if nv.id in (a.id, b.id)]
        return nv, clashes

    async def cleanup_nag(self, v: TaskView) -> None:
        """Remove the outstanding nag message once a task has been answered."""
        mid = v.row.get("last_nag_msg_id")
        if mid:
            await self.sender.delete(mid)
            self.store.update(v.id, last_nag_msg_id=None)

    # ---- rendering ------------------------------------------------------ #
    def icon(self, v: TaskView, now: datetime) -> str:
        if v.status == "done":
            return "✅"
        if v.status == "skipped":
            return "⏭️"
        if v.status == "started":
            return "▶️"
        if v.category == "sleep":
            return "😴"
        if v.is_overdue(now):
            return "⚠️"
        if not v.cfg.required and v.due_end() and v.due_end() < now:
            return "▫️"
        return "🔵" if v.is_current(now) else "⏳"

    def tags(self, v: TaskView) -> str:
        out = []
        if v.cfg.optional:
            out.append("optional")
        if v.cfg.conditional:
            out.append(v.cfg.conditional)
        if v.cfg.unconfirmed:
            out.append("❓ " + v.cfg.unconfirmed)
        return f" <i>({esc(', '.join(out))})</i>" if out else ""

    def task_line(self, v: TaskView, now: datetime) -> str:
        when = fmt_range(v.start_dt, v.end_dt) if v.start_dt else v.cfg.when
        if v.start_dt and v.start_dt.date() > v.display_date:
            when += " (next day)"  # e.g. a 24:00 sleep target belongs to this day but happens at midnight
        moved = " 🔁" if v.rescheduled else ""
        extra = f" — {esc(v.row['reason'])}" if v.status == "skipped" and v.row.get("reason") else ""
        return f"{self.icon(v, now)} {when}{moved} · {esc(v.title)}{self.tags(v)}{extra}"

    def render_day(self, d: date, now: Optional[datetime] = None, with_header: bool = True) -> str:
        now = now or self.now()
        views = self.day_views(d)
        head = f"📅 <b>{fmt_date(d)}</b>" if with_header else ""
        note = self.schedule.notes.get(d, "")
        if not views:
            return f"{head}\nNo schedule entered for this day."
        lines = [head] if head else []
        if note:
            lines.append(f"<i>{esc(note)}</i>")
        lines.append("")
        lines += [self.task_line(v, now) for v in views]
        conflicts = find_conflicts(views)
        if conflicts:
            lines += ["", "⚠️ <b>Conflicts</b>"]
            lines += [f"• {esc(a.title)} ({fmt_range(a.start_dt, a.end_dt)}) overlaps "
                      f"{esc(b.title)} ({fmt_range(b.start_dt, b.end_dt)})" for a, b in conflicts]
        return "\n".join(lines)

    def render_week(self, now: Optional[datetime] = None) -> str:
        now = now or self.now()
        monday = now.date() - timedelta(days=now.date().weekday())
        days = [monday + timedelta(days=i) for i in range(7)]
        if not any(self.schedule.tasks_on(d) for d in days):
            return f"No schedule entered for the week of {fmt_date(monday)}."
        return "\n\n".join(self.render_day(d, now) for d in days)

    def render_status(self, now: Optional[datetime] = None) -> str:
        now = now or self.now()
        views = [v for v in self.day_views(now.date()) if v.cfg.tracked]
        if not views:
            return f"📅 <b>{fmt_date(now.date())}</b>\nNothing scheduled today."
        groups: dict[str, list[TaskView]] = {k: [] for k in ("done", "skipped", "started", "overdue", "pending")}
        for v in views:
            if v.status == "done":
                groups["done"].append(v)
            elif v.status == "skipped":
                groups["skipped"].append(v)
            elif v.status == "started":
                groups["started"].append(v)
            elif v.is_overdue(now):
                groups["overdue"].append(v)
            elif v.cfg.required or not (v.due_end() and v.due_end() < now):
                groups["pending"].append(v)
        labels = [("done", "✅ Completed"), ("skipped", "⏭️ Skipped"), ("started", "▶️ In progress"),
                  ("overdue", "⚠️ Overdue"), ("pending", "⏳ Pending")]
        lines = [f"📊 <b>Status — {fmt_date(now.date())}</b>", f"<i>{fmt_time(now)}</i>"]
        for key, label in labels:
            items = groups[key]
            lines += ["", f"{label}: <b>{len(items)}</b>"]
            lines += [f"   {fmt_range(v.start_dt, v.end_dt) or v.cfg.when} · {esc(v.title)}"
                      + (f" — {esc(v.row['reason'])}" if key == "skipped" and v.row.get('reason') else "")
                      for v in items]
        if self.paused_until():
            lines += ["", "⏸️ Reminders are <b>paused</b>."]
        return "\n".join(lines)

    def next_task(self, now: datetime) -> tuple[list[TaskView], Optional[TaskView]]:
        """(tasks happening now, next upcoming task)."""
        dates = [d for d in self.schedule.dates() if d >= now.date() - timedelta(days=1)]
        views = [v for v in self.views_for_dates(dates) if v.start_dt and v.status in ("pending", "started")]
        current = [v for v in views if v.is_current(now) and v.cfg.tracked]
        upcoming = sorted((v for v in views if v.start_dt > now), key=lambda v: v.start_dt)
        return current, (upcoming[0] if upcoming else None)

    def render_next(self, now: Optional[datetime] = None) -> str:
        now = now or self.now()
        current, nxt = self.next_task(now)
        lines = []
        for v in current:
            lines.append(f"🔵 <b>Now:</b> {esc(v.title)} ({fmt_range(v.start_dt, v.end_dt)}, "
                         f"ends in {fmt_duration(v.end_dt - now)})")
        if nxt:
            lines.append(f"⏭️ <b>Next:</b> {esc(nxt.title)}{self.tags(nxt)}\n"
                         f"⏰ {fmt_time(nxt.start_dt)} · {fmt_date(nxt.start_dt.date())}\n"
                         f"⏳ in {fmt_duration(nxt.start_dt - now)}\n🎯 {esc(nxt.cfg.action)}")
        else:
            lines.append("No more upcoming activities in the schedule.")
        return "\n\n".join(lines)

    def header(self, v: TaskView) -> str:
        emoji, headline = HEADERS.get(v.category, ("🏁", "TIME TO EXECUTE"))
        return f"{emoji} <b>{esc(self.settings['brand'])} — {headline}</b>"

    def render_reminder(self, v: TaskView, *, late: bool = False) -> str:
        lines = [
            self.header(v),
            f"⏰ Time: {fmt_range(v.start_dt, v.end_dt)}",
            f"📅 Date: {fmt_date(v.start_dt.date())}",
            f"📚 Task: {esc(v.title)}",
            f"🎯 Action: {esc(v.cfg.action)}",
        ]
        if v.cfg.optional:
            lines.append("⭐ Optional: skip it if you need the rest.")
        if v.cfg.conditional:
            lines.append(f"⚖️ Conditional: {esc(v.cfg.conditional)}.")
        if v.cfg.unconfirmed:
            lines.append(f"❓ Not confirmed: {esc(v.cfg.unconfirmed)}.")
        if v.rescheduled:
            lines.append("🔁 Rescheduled by you.")
        if late:
            lines.append("⏱️ Late reminder: the bot was offline or paused when this started.")
        return "\n".join(lines)

    def render_nag(self, v: TaskView, count: int, escalated: bool, waiting: timedelta) -> str:
        head = (f"🚨 <b>NO RESPONSE — {fmt_duration(waiting)} since start</b>" if escalated
                else f"🔔 <b>STILL PENDING — reminder #{count}</b>")
        return "\n".join([
            head,
            f"⏰ {fmt_range(v.start_dt, v.end_dt)} · 📚 {esc(v.title)}",
            f"🎯 {esc(v.cfg.action)}",
            "Tap ▶️ Start, ✅ Done, ⏭️ Skip, or 🕒 Reschedule to stop these.",
        ])

    def reminder_buttons(self, v: TaskView) -> Buttons:
        n = v.n
        first = [("✅ Done", f"d:{n}:r")]
        if v.category != "sleep":
            first.append(("▶️ Start", f"s:{n}:r"))
        return [first, [("⏭️ Skip", f"k:{n}:r"), ("🕒 Reschedule", f"r:{n}:r")]]

    # ---- the scheduler tick --------------------------------------------- #
    async def tick(self, now: Optional[datetime] = None) -> None:
        """Run once every few seconds. Idempotent: safe to call at any time, in any order."""
        now = now or self.now()
        async with self._lock:
            if self.store.get_meta("first_tick") is None:
                self.store.set_meta("first_tick", now.isoformat())
            if not await self._check_pause(now):
                self.store.set_meta("last_tick", now.isoformat())
                return
            today = now.date()
            views = self.views_for_dates([today - timedelta(days=1), today])
            exam = self.exam_active(now)
            for step in (self._start_reminders, self._nags, self._halfway, self._completion):
                try:
                    await step(views, now, exam)
                except Exception:
                    log.exception("tick step %s failed", step.__name__)
            try:
                await self._daily_summary(now, exam)
            except Exception:
                log.exception("daily summary failed")
            self.store.set_meta("last_tick", now.isoformat())

    async def _check_pause(self, now: datetime) -> bool:
        until = self.paused_until()
        if until is None:
            return True
        if now >= until:
            self.resume()
            await self._safe_send("▶️ Pause ended. Reminders are on again.")
            return True
        return False

    async def _safe_send(self, text: str, buttons: Optional[Buttons] = None) -> Optional[int]:
        try:
            return await self.sender.send(text, buttons)
        except SendFailed as e:
            log.error("send failed: %s", e)
            return None

    async def _send_once(self, v: TaskView, kind: str, seq: int, text: str, now: datetime,
                         buttons: Optional[Buttons]) -> tuple[bool, Optional[int]]:
        """Claim (task, epoch, kind, seq) then send. Returns (sent, message_id).
        The claim is what makes a restart unable to resend the same reminder."""
        if not self.store.claim(v.id, v.epoch, kind, seq, now.isoformat()):
            return False, None
        try:
            mid = await self.sender.send(text, buttons)
        except SendFailed as e:
            self.store.release(v.id, v.epoch, kind, seq)  # not delivered: allow a retry
            log.error("could not send %s for %s: %s", kind, v.id, e)
            return False, None
        log.info("sent %s #%d for %s", kind, seq, v.id)
        return True, mid

    async def _start_reminders(self, views: list[TaskView], now: datetime, exam: bool) -> None:
        grace = timedelta(seconds=self.settings["late_grace_seconds"])
        baseline = datetime.fromisoformat(self.store.get_meta("first_tick"))
        fresh, late, missed = [], [], []
        for v in sorted(views, key=lambda x: x.start_dt or now):
            if (not v.cfg.remind or v.start_dt is None or v.status != "pending"
                    or v.row["reminder_state"] is not None or v.start_dt > now or v.start_dt < baseline):
                continue
            if exam and v.category != "exam":
                self.store.update(v.id, reminder_state="suppressed")
                log.info("suppressed %s (exam in progress)", v.id)
                continue
            age = now - v.start_dt
            if age <= grace:
                fresh.append(v)
            elif v.end_dt and now < v.end_dt:
                late.append(v)
            else:
                missed.append(v)

        if missed:
            shown = [v for v in missed if v.cfg.tracked]
            if shown:
                _, nxt = self.next_task(now)
                lines = ["⚠️ <b>I was offline or paused and missed these reminders:</b>"]
                lines += [f"• {fmt_range(v.start_dt, v.end_dt)} · {esc(v.title)}" for v in shown]
                lines.append("They are marked overdue. Use /done or /skip to update them.")
                if nxt:
                    lines.append(f"Next up: {esc(nxt.title)} at {fmt_time(nxt.start_dt)}.")
                if await self._safe_send("\n".join(lines)) is None:
                    missed = []  # could not tell you: try again next tick
            for v in missed:
                self.store.update(v.id, if_epoch=v.epoch, reminder_state="missed")

        for v, is_late in [(v, False) for v in fresh] + [(v, True) for v in late]:
            await self._send_start(v, now, is_late)

    async def _send_start(self, v: TaskView, now: datetime, late: bool) -> None:
        sent, mid = await self._send_once(v, "start", 0, self.render_reminder(v, late=late), now,
                                          self.reminder_buttons(v))
        if not sent:
            if self.store.row(v.id)["epoch"] == v.epoch and v.row["reminder_state"] is None \
                    and self._already_claimed(v, "start", 0):
                # Claimed earlier but state was lost (crash between claim and write): don't resend.
                self.store.update(v.id, if_epoch=v.epoch, reminder_state="sent", reminded_at=now.isoformat())
            return
        nxt = (now + self.nag_interval(0)).isoformat() if self.nag_enabled(v) else None
        self.store.update(v.id, if_epoch=v.epoch, reminder_state="late" if late else "sent",
                          reminded_at=now.isoformat(), next_nag_at=nxt)

    def _already_claimed(self, v: TaskView, kind: str, seq: int) -> bool:
        return self.store.conn.execute(
            "SELECT 1 FROM reminder_log WHERE task_id=? AND epoch=? AND kind=? AND seq=?",
            (v.id, v.epoch, kind, seq)).fetchone() is not None

    async def _nags(self, views: list[TaskView], now: datetime, exam: bool) -> None:
        if exam:
            return
        for v in views:
            row = v.row
            if (row["reminder_state"] not in ("sent", "late") or v.status != "pending" or v.start_dt is None
                    or not self.nag_enabled(v) or now >= self.nag_deadline(v)):
                continue
            nxt = datetime.fromisoformat(row["next_nag_at"]) if row["next_nag_at"] else None
            if nxt is None:
                self.store.update(v.id, if_epoch=v.epoch, next_nag_at=(now + self.nag_interval(row["nag_count"])).isoformat())
                continue
            if now < nxt:
                continue
            seq = row["nag_count"] + 1
            escalated = row["nag_count"] >= self.settings["nag"]["first_count"]
            waiting = now - datetime.fromisoformat(row["reminded_at"] or v.start_dt.isoformat())
            sent, mid = await self._send_once(v, "nag", seq, self.render_nag(v, seq, escalated, waiting), now,
                                              self.reminder_buttons(v))
            if not sent and not self._already_claimed(v, "nag", seq):
                continue  # delivery failed, retry next tick
            following = nxt + self.nag_interval(seq)
            if following <= now:
                following = now + self.nag_interval(seq)
            self.store.update(v.id, if_epoch=v.epoch, nag_count=seq, next_nag_at=following.isoformat(),
                              last_nag_msg_id=mid or row["last_nag_msg_id"])
            if sent and row["last_nag_msg_id"] and self.settings["nag"]["delete_previous"]:
                await self.sender.delete(row["last_nag_msg_id"])

    async def _halfway(self, views: list[TaskView], now: datetime, exam: bool) -> None:
        cfg = self.settings["halfway_checkin"]
        if not cfg["enabled"] or exam:
            return
        for v in views:
            if (v.row["reminder_state"] not in ("sent", "late") or v.status not in ("pending", "started")
                    or not v.start_dt or not v.end_dt or v.category in ("exam", "sleep")):
                continue
            span = v.end_dt - v.start_dt
            mid = v.start_dt + span / 2
            if span < timedelta(minutes=cfg["min_duration_min"]) or not (mid <= now < v.end_dt):
                continue
            text = (f"⏱️ <b>Halfway check-in</b>: {esc(v.title)}\n"
                    f"{fmt_duration(v.end_dt - now)} left (ends {fmt_time(v.end_dt)}). On track?")
            await self._send_once(v, "halfway", 0, text, now, [[("✅ Done", f"d:{v.n}:r"), ("⏭️ Skip", f"k:{v.n}:r")]])

    async def _completion(self, views: list[TaskView], now: datetime, exam: bool) -> None:
        if not self.settings["completion_prompt"]["enabled"] or exam:
            return
        for v in views:
            if (v.row["reminder_state"] not in ("sent", "late") or v.status not in ("pending", "started")
                    or not v.end_dt or v.category in ("exam", "sleep")
                    or not (v.end_dt <= now < v.end_dt + timedelta(minutes=10))):
                continue
            text = f"🏁 <b>Time's up:</b> {esc(v.title)}\nDid you finish it?"
            await self._send_once(v, "completion", 0, text, now,
                                  [[("✅ Done", f"d:{v.n}:r"), ("⏭️ Skip", f"k:{v.n}:r"), ("🕒 Reschedule", f"r:{v.n}:r")]])

    # ---- daily summary -------------------------------------------------- #
    def build_summary(self, d: date, now: datetime) -> str:
        views = [v for v in self.day_views(d) if v.cfg.tracked]
        done = [v for v in views if v.status == "done"]
        skipped = [v for v in views if v.status == "skipped"]
        remaining = [v for v in views if v.cfg.required and v.status in ("pending", "started")]
        def block(title, items, with_reason=False):
            lines = [f"{title}: <b>{len(items)}</b>"]
            for v in items:
                r = f" — {esc(v.row['reason'])}" if with_reason and v.row.get("reason") else ""
                lines.append(f"   • {esc(v.title)}{r}")
            return "\n".join(lines)
        return "\n\n".join([
            f"🌙 <b>Daily summary — {fmt_date(d)}</b>",
            block("✅ Completed", done), block("⏭️ Skipped", skipped, True), block("⏳ Remaining", remaining),
            f"💡 {esc(self.suggest_for_tomorrow(d, remaining))}",
        ])

    def suggest_for_tomorrow(self, d: date, remaining: list[TaskView]) -> str:
        tomorrow = self.day_views(d + timedelta(days=1))
        if remaining:
            return f"Carry '{remaining[0].title}' into tomorrow's first free slot."
        unconfirmed = next((v for v in tomorrow if v.cfg.unconfirmed and v.status == "pending"), None)
        if unconfirmed:
            return f"Confirm tomorrow's '{unconfirmed.title}': {unconfirmed.cfg.unconfirmed}."
        first = next((v for v in tomorrow if v.start_dt and v.cfg.tracked), None)
        if first:
            return f"Tomorrow starts at {fmt_time(first.start_dt)} with {first.title}. Prepare tonight and sleep on time."
        return "Nothing scheduled tomorrow. Rest well."

    async def _daily_summary(self, now: datetime, exam: bool) -> None:
        cfg = self.settings["daily_summary"]
        today = now.date()
        if not cfg["enabled"] or exam or not self.schedule.tasks_on(today):
            return
        at = self.schedule.dt(today, parse_hhmm(cfg["time"]))
        if now < at or now >= self.bedtime(today):
            return
        key = f"summary:{today.isoformat()}"
        if not self.store.claim(key, 0, "summary", 0, now.isoformat()):
            return
        if await self._safe_send(self.build_summary(today, now)) is None:
            self.store.release(key, 0, "summary", 0)


# --------------------------------------------------------------------------- #
# Logging (token-safe)
# --------------------------------------------------------------------------- #
_TOKEN_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")  # no \b: URLs look like .../bot<token>/getMe


class RedactFilter(logging.Filter):
    """Masks anything that looks like a Telegram bot token in log output."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if _TOKEN_RE.search(msg):
            record.msg, record.args = _TOKEN_RE.sub("<redacted-token>", msg), None
        return True


def setup_logging(level: str = "INFO", log_file: Optional[Path] = None) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=5, encoding="utf-8"))
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level.upper())
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(RedactFilter())
        root.addHandler(h)
    # httpx logs full request URLs, which contain the bot token.
    for noisy in ("httpx", "httpcore", "telegram", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #
# Telegram handlers
# --------------------------------------------------------------------------- #
HELP_TEXT = (
    "🏁 <b>Schedule reminder bot</b>\n"
    "I message you the moment each activity starts. If you don't respond I repeat the reminder "
    "(every 5 min at first, then every minute) until you tap ▶️ Start, ✅ Done, ⏭️ Skip or 🕒 Reschedule.\n\n"
    "<b>Commands</b>\n"
    "/today — today's timetable\n"
    "/tomorrow — tomorrow's timetable\n"
    "/week — this week's timetable\n"
    "/next — what's coming up next\n"
    "/status — completed, pending, skipped, overdue\n"
    "/done — mark a task completed\n"
    "/skip — skip a task (reason optional)\n"
    "/reschedule — move a task to a new time\n"
    "/pause [30m|2h] — pause reminders\n"
    "/resume — resume reminders\n"
    "/backup — send the task database file\n"
    "/help — this message"
)

PENDING_TTL = timedelta(minutes=15)


def _engine(context) -> Engine:
    return context.application.bot_data["engine"]


def _owner(context) -> int:
    return context.application.bot_data["owner_id"]


async def _reply(update, text: str, buttons: Optional[Buttons] = None) -> None:
    for i, part in enumerate(chunk_text(text)):
        last = i == len(chunk_text(text)) - 1
        await update.effective_message.reply_text(
            part, parse_mode="HTML",
            reply_markup=TelegramSender.markup(buttons) if last else None)


async def auth_gate(update, context) -> None:
    """Runs before every other handler. Anyone but the owner is rejected and stopped here."""
    from telegram.ext import ApplicationHandlerStop
    user, chat = update.effective_user, update.effective_chat
    owner = _owner(context)
    if user is not None and user.id == owner and chat is not None and chat.type == "private":
        return
    log.warning("rejected update from user_id=%s chat_type=%s", getattr(user, "id", None), getattr(chat, "type", None))
    try:
        if update.callback_query is not None:
            await update.callback_query.answer("Not authorized.", show_alert=True)
        elif update.effective_message is not None and chat is not None and chat.type == "private":
            await update.effective_message.reply_text("⛔ Not authorized. This is a private bot.")
    except Exception:
        log.debug("could not send rejection", exc_info=True)
    raise ApplicationHandlerStop


async def cmd_start(update, context):
    await _reply(update, HELP_TEXT)


async def cmd_today(update, context):
    e = _engine(context)
    await _reply(update, e.render_day(e.now().date()))


async def cmd_tomorrow(update, context):
    e = _engine(context)
    await _reply(update, e.render_day(e.now().date() + timedelta(days=1)))


async def cmd_week(update, context):
    await _reply(update, _engine(context).render_week())


async def cmd_status(update, context):
    await _reply(update, _engine(context).render_status())


async def cmd_next(update, context):
    await _reply(update, _engine(context).render_next())


def _list_buttons(views: list[TaskView], action: str) -> Buttons:
    rows = []
    for v in views:
        label = f"{fmt_time(v.start_dt) if v.start_dt else v.cfg.when} · {v.title}"
        rows.append([(label[:48], f"{action}:{v.n}:l")])
    return rows


async def cmd_done(update, context):
    e = _engine(context)
    pending = e.pending_today(e.now())
    if not pending:
        await _reply(update, "🎉 Nothing pending today. Everything is done or skipped.")
        return
    await _reply(update, "✅ <b>Which task is done?</b>", _list_buttons(pending, "d"))


async def cmd_skip(update, context):
    e = _engine(context)
    pending = e.pending_today(e.now())
    if not pending:
        await _reply(update, "Nothing pending to skip today.")
        return
    await _reply(update, "⏭️ <b>Which task do you want to skip?</b>", _list_buttons(pending, "k"))


async def cmd_reschedule(update, context):
    e = _engine(context)
    pending = e.pending_today(e.now())
    if not pending:
        await _reply(update, "Nothing pending to reschedule today.")
        return
    await _reply(update, "🕒 <b>Which task do you want to move?</b>", _list_buttons(pending, "r"))


PAUSE_OPTIONS: Buttons = [[("30 min", "pz:30"), ("1 hour", "pz:60"), ("2 hours", "pz:120")],
                          [("Until I /resume", "pz:0")]]


async def _do_pause(e: Engine, minutes: int) -> str:
    until = e.pause(e.now() + timedelta(minutes=minutes) if minutes else None)
    if minutes:
        return f"⏸️ Reminders paused until {fmt_time(until)}. Send /resume to restart sooner."
    return "⏸️ Reminders paused until you send /resume."


async def cmd_pause(update, context):
    e = _engine(context)
    arg = " ".join(getattr(context, "args", None) or [])
    if arg:
        dur = parse_duration(arg)
        if dur is None:
            await _reply(update, "Couldn't read that duration. Try /pause 30m, /pause 2h or /pause 90.")
            return
        await _reply(update, await _do_pause(e, int(dur.total_seconds() // 60)))
        return
    await _reply(update, "⏸️ <b>Pause reminders for how long?</b>", PAUSE_OPTIONS)


async def cmd_resume(update, context):
    e = _engine(context)
    if e.resume():
        await _reply(update, "▶️ Reminders resumed. If anything came due while paused, I'll list it in a moment.")
    else:
        await _reply(update, "Reminders weren't paused.")


async def cmd_backup(update, context):
    e = _engine(context)
    dest = e.store.backup(BASE_DIR / "backups" / f"reminders-{e.now():%Y%m%d-%H%M%S}.sqlite3")
    with open(dest, "rb") as fh:
        await update.effective_message.reply_document(fh, filename=dest.name, caption="Task database backup.")


def _set_pending(context, kind: str, n: int, now: datetime) -> None:
    context.user_data["pending"] = {"kind": kind, "n": n, "expires": (now + PENDING_TTL).isoformat()}


async def on_text(update, context):
    """Free-text replies: a skip reason or a custom reschedule time. Anything else gets a hint."""
    e = _engine(context)
    now = e.now()
    pending = context.user_data.get("pending")
    text = (update.effective_message.text or "").strip()
    if not pending or datetime.fromisoformat(pending["expires"]) < now:
        context.user_data.pop("pending", None)
        await _reply(update, "I didn't understand that. Use /help to see what I can do.")
        return
    if pending["kind"] == "reason":
        e.set_reason(pending["n"], text)
        context.user_data.pop("pending")
        await _reply(update, f"📝 Reason saved: {esc(text[:300])}")
        return
    target = parse_when(text, now)
    if target is None:
        await _reply(update, "Couldn't read that time. Try <code>7:30 pm</code>, <code>19:30</code>, "
                             "<code>+45</code> (minutes from now) or <code>tomorrow 7am</code>.")
        return
    if target < now - timedelta(seconds=30):
        await _reply(update, "That time has already passed today. Say <code>tomorrow 7am</code> to move it to tomorrow.")
        return
    context.user_data.pop("pending")
    await _reply(update, _do_reschedule(e, pending["n"], target))


def _do_reschedule(e: Engine, n: int, target: datetime) -> str:
    v, clashes = e.reschedule(n, target)
    out = (f"🕒 <b>{esc(v.title)}</b> moved to {fmt_range(v.start_dt, v.end_dt)} "
           f"on {fmt_date(v.start_dt.date())}. I'll remind you then.")
    if clashes:
        out += "\n⚠️ This overlaps: " + ", ".join(esc(c.title) for c in clashes)
    return out


async def _edit(query, text: str, buttons: Optional[Buttons] = None) -> None:
    from telegram.error import BadRequest
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=TelegramSender.markup(buttons))
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


LIST_TITLES = {"d": "<b>Anything else done?</b>", "k": "<b>Skip another?</b>", "s": "<b>Anything else?</b>"}
RESCHEDULE_OPTIONS = [("in 15 min", 15), ("in 30 min", 30), ("in 1 hour", 60), ("in 2 hours", 120)]


async def on_callback(update, context):
    q = update.callback_query
    e = _engine(context)
    now = e.now()
    parts = (q.data or "").split(":")
    act = parts[0]

    if act == "pz":
        await q.answer()
        await _edit(q, await _do_pause(e, int(parts[1])))
        return
    if act not in ("d", "s", "k", "r", "rt", "rc") or len(parts) < 2:
        await q.answer("Unknown button.")
        return

    n = int(parts[1])
    v = e.view_by_n(n)
    if v is None:
        await q.answer("That task no longer exists.", show_alert=True)
        return
    from_reminder = len(parts) > 2 and parts[2] == "r"
    stamp = f"at {fmt_time(now)}"

    async def finish(label: str):
        await e.cleanup_nag(e.view_by_n(n))
        if from_reminder:
            await _edit(q, f"{e.render_reminder(e.view_by_n(n))}\n\n{label} {stamp}")
            return
        pending = e.pending_today(now)
        if pending:
            await _edit(q, f"{label} {stamp}\n{LIST_TITLES[act]}", _list_buttons(pending, act))
        else:
            await _edit(q, f"{label} {stamp}\n🎉 Nothing else pending today.")

    if act == "d":
        e.mark_done(n)
        await q.answer("Marked done ✅")
        await finish("✅ Done")
    elif act == "s":
        if v.status == "pending":
            e.mark_started(n)
        await q.answer("Started ▶️ Reminders stop. Tap ✅ Done when finished.")
        await finish("▶️ Started")
    elif act == "k":
        e.mark_skipped(n)
        _set_pending(context, "reason", n, now)
        await q.answer("Skipped ⏭️")
        await finish("⏭️ Skipped")
        await q.message.reply_text("Want to note why? Reply with a reason (optional).")
    elif act == "r":
        await q.answer()
        rows = [[(label, f"rt:{n}:{m}") for label, m in RESCHEDULE_OPTIONS[:2]],
                [(label, f"rt:{n}:{m}") for label, m in RESCHEDULE_OPTIONS[2:]],
                [("Tomorrow, same time", f"rt:{n}:tm"), ("✏️ Type a time", f"rc:{n}")]]
        await q.message.reply_text(f"🕒 <b>Move '{esc(v.title)}' to when?</b>", parse_mode="HTML",
                                   reply_markup=TelegramSender.markup(rows))
    elif act == "rc":
        _set_pending(context, "resched", n, now)
        await q.answer()
        await _edit(q, "✏️ Send the new time, e.g. <code>7:30 pm</code>, <code>19:30</code>, <code>+45</code> "
                       "(minutes from now) or <code>tomorrow 7am</code>.")
    elif act == "rt":
        if parts[2] == "tm":
            base = v.start_dt or now
            target = base + timedelta(days=1)
        else:
            target = now + timedelta(minutes=int(parts[2]))
        await e.cleanup_nag(v)
        text = _do_reschedule(e, n, target)
        await q.answer("Rescheduled 🕒")
        await _edit(q, text)


async def on_error(update, context):
    from telegram.error import NetworkError, TimedOut
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        log.warning("network problem talking to Telegram (%s); will keep retrying", type(err).__name__)
        return
    log.error("unhandled error: %r", err, exc_info=err)


def register_handlers(app) -> None:
    from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, TypeHandler, filters
    from telegram import Update
    app.add_handler(TypeHandler(Update, auth_gate), group=-1)
    for name, fn in [("start", cmd_start), ("help", cmd_start), ("today", cmd_today), ("tomorrow", cmd_tomorrow),
                     ("week", cmd_week), ("status", cmd_status), ("next", cmd_next), ("done", cmd_done),
                     ("skip", cmd_skip), ("reschedule", cmd_reschedule), ("pause", cmd_pause),
                     ("resume", cmd_resume), ("backup", cmd_backup)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)


BOT_COMMANDS = [("today", "Today's timetable"), ("tomorrow", "Tomorrow's timetable"), ("week", "This week"),
                ("next", "Next activity"), ("status", "Completed / pending / overdue"), ("done", "Mark a task done"),
                ("skip", "Skip a task"), ("reschedule", "Move a task"), ("pause", "Pause reminders"),
                ("resume", "Resume reminders"), ("help", "Help")]


# --------------------------------------------------------------------------- #
# Running: live Telegram mode
# --------------------------------------------------------------------------- #
def env_config() -> tuple[str, int]:
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    uid = os.getenv("AUTHORIZED_USER_ID", "").strip()
    env_file = BASE_DIR / ".env"
    problems = []
    if not token or token.startswith("PASTE") or ":" not in token:
        problems.append("TELEGRAM_BOT_TOKEN is missing or still the placeholder")
    if not uid.isdigit() or int(uid) <= 0:
        problems.append("AUTHORIZED_USER_ID must be your numeric Telegram user ID")
    if problems:
        where = (f"Looked for the file at: {env_file}\n  " +
                 ("It exists, so open it and fix the lines above." if env_file.exists() else
                  "NOT FOUND. Put your .env in this same folder as bot.py (named exactly .env, not .env.txt)."))
        raise SystemExit("Configuration error in .env:\n  - " + "\n  - ".join(problems) +
                         f"\n{where}\nSee README.md, steps 3 and 4.")
    return token, int(uid)


def schedule_paths() -> tuple[Path, Path]:
    main = Path(os.getenv("SCHEDULE_PATH", BASE_DIR / "schedule.json"))
    extra = Path(os.getenv("SCHEDULE_DIR", BASE_DIR / "schedules"))
    return main, extra


def db_path() -> Path:
    return Path(os.getenv("DB_PATH", BASE_DIR / "data" / "reminders.sqlite3"))


def run_bot(args) -> None:
    from telegram import Update
    from telegram.ext import Application
    from telegram.request import HTTPXRequest

    token, owner_id = env_config()
    schedule, warnings = load_schedule(*schedule_paths())
    for w in warnings:
        log.warning("schedule conflict: %s", w)
    store = Store(db_path())
    clock = Clock(schedule.tz)
    engine = Engine(schedule, store, ConsoleSender(clock), clock)
    engine.chat_id = owner_id

    async def post_init(app):
        engine.sender = TelegramSender(app.bot, owner_id)
        await app.bot.set_my_commands(BOT_COMMANDS)
        if schedule.settings["startup_message"]:
            now = clock.now()
            paused = " Reminders are currently ⏸️ paused." if engine.paused_until() else ""
            await engine._safe_send(f"🟢 <b>Reminder bot online</b> ({fmt_time(now)} IST). "
                                    f"{len(schedule.days)} days loaded.{paused}\nSend /today to see the plan.")
        log.info("bot started; %d days loaded; timezone %s", len(schedule.days), schedule.tz.key)

    async def post_shutdown(app):
        store.close()
        log.info("bot stopped cleanly")

    async def tick_job(context):
        try:
            await engine.tick()
        except Exception:
            log.exception("tick failed")  # never let one bad tick kill the scheduler

    req = HTTPXRequest(connect_timeout=10, read_timeout=20, write_timeout=20, pool_timeout=10)
    app = (Application.builder().token(token).request(req)
           .get_updates_request(HTTPXRequest(connect_timeout=10, read_timeout=35, write_timeout=20, pool_timeout=10))
           .post_init(post_init).post_shutdown(post_shutdown).build())
    app.bot_data.update(engine=engine, owner_id=owner_id)
    register_handlers(app)
    app.job_queue.run_repeating(tick_job, interval=schedule.settings["tick_seconds"], first=3, name="tick",
                                job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30})
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], drop_pending_updates=False)


# --------------------------------------------------------------------------- #
# Running: dry-run mode (no Telegram)
# --------------------------------------------------------------------------- #
DRY_HELP = """Dry-run console commands:
  today | tomorrow | week | status | next     show the same text Telegram would show
  list                                         today's tasks with their numbers
  start N | done N | skip N [reason]           act on task number N
  resched N <time>                             e.g. resched 5 7:30pm   or   resched 5 +45
  pause [30m|2h] | resume
  time <YYYY-MM-DD HH:MM>                      jump the simulated clock (simulates the bot being offline)
  now                                          show the simulated time
  quit"""


async def dry_command(e: Engine, clock: SimClock, line: str, out=print) -> bool:
    """Handle one console command. Returns False to quit."""
    parts = line.strip().split(None, 2)
    if not parts:
        return True
    cmd, now = parts[0].lower().lstrip("/"), clock.now()
    arg = parts[1] if len(parts) > 1 else ""
    rest = parts[2] if len(parts) > 2 else ""
    try:
        if cmd in ("quit", "exit", "q"):
            return False
        elif cmd == "help":
            out(DRY_HELP)
        elif cmd == "now":
            out(f"simulated time: {fmt_date(now.date())} {fmt_time(now)}")
        elif cmd == "today":
            out(plain(e.render_day(now.date(), now)))
        elif cmd == "tomorrow":
            out(plain(e.render_day(now.date() + timedelta(days=1), now)))
        elif cmd == "week":
            out(plain(e.render_week(now)))
        elif cmd == "status":
            out(plain(e.render_status(now)))
        elif cmd == "next":
            out(plain(e.render_next(now)))
        elif cmd == "list":
            for v in e.day_views(now.date()):
                out(f"  [{v.n:>3}] {v.status:<8} {fmt_range(v.start_dt, v.end_dt) or v.cfg.when:<18} {v.title}")
        elif cmd == "done":
            v = e.mark_done(int(arg)); out(f"done: {v.title}")
        elif cmd == "start":
            v = e.mark_started(int(arg)); out(f"started: {v.title}")
        elif cmd == "skip":
            v = e.mark_skipped(int(arg), (rest or None)); out(f"skipped: {v.title}" + (f" ({rest})" if rest else ""))
        elif cmd in ("resched", "reschedule"):
            target = parse_when(rest, now)
            if target is None or target < now - timedelta(seconds=30):
                out("could not use that time (past or unreadable)")
            else:
                out(plain(_do_reschedule(e, int(arg), target)))
        elif cmd == "pause":
            dur = parse_duration(arg) if arg else None
            out(plain(await _do_pause(e, int(dur.total_seconds() // 60) if dur else 0)))
        elif cmd == "resume":
            out("resumed" if e.resume() else "was not paused")
        elif cmd == "time":
            dt = datetime.strptime(f"{arg} {rest}".strip(), "%Y-%m-%d %H:%M").replace(tzinfo=clock.tz)
            clock.set(dt); out(f"simulated time set to {dt:%Y-%m-%d %H:%M}")
        else:
            out("unknown command. Type 'help'.")
    except (ValueError, TypeError, KeyError, AttributeError) as ex:
        out(f"error: {ex!r}")
    return True


async def run_dry(args) -> None:
    load_dotenv(BASE_DIR / ".env")
    schedule, warnings = load_schedule(*schedule_paths())
    tz = schedule.tz
    start = (datetime.strptime(args.now, "%Y-%m-%d %H:%M").replace(tzinfo=tz) if args.now else datetime.now(tz))
    clock = SimClock(tz, start, args.speed)
    path = Path(args.db) if args.db else BASE_DIR / "data" / "dry_run.sqlite3"
    if args.fresh and path.exists():
        for suffix in ("", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
    engine = Engine(schedule, Store(path), ConsoleSender(clock), clock)
    until = datetime.strptime(args.until, "%Y-%m-%d %H:%M").replace(tzinfo=tz) if args.until else None
    print(f"DRY-RUN: no Telegram messages are sent. Simulated start {start:%a %d %b %Y %H:%M} IST, "
          f"speed x{args.speed:g}, db={path}")
    print(DRY_HELP if sys.stdin.isatty() else "(stdin is not a terminal: console commands disabled)")
    for w in warnings:
        print("schedule conflict:", w)

    stop = asyncio.Event()

    async def ticker():
        while not stop.is_set():
            await engine.tick()
            if until and clock.now() >= until:
                stop.set()
                break
            await asyncio.sleep(max(0.01, schedule.settings["tick_seconds"] / clock.speed))

    async def console():
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                return
            if not await dry_command(engine, clock, line):
                stop.set()

    tasks = [asyncio.create_task(ticker())]
    if sys.stdin.isatty():
        tasks.append(asyncio.create_task(console()))
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        await stop.wait()
    finally:
        for t in tasks:
            t.cancel()
        engine.store.close()


# --------------------------------------------------------------------------- #
# Utility commands
# --------------------------------------------------------------------------- #
def cmd_check() -> int:
    try:
        schedule, warnings = load_schedule(*schedule_paths())
    except ScheduleError as e:
        print("schedule.json is INVALID:\n" + e.args[0])
        return 1
    total = sum(len(t) for t in schedule.days.values())
    first, last = schedule.dates()[0], schedule.dates()[-1]
    print(f"OK: {len(schedule.days)} days ({first} to {last}), {total} tasks, timezone {schedule.tz.key}")
    for d in schedule.dates():
        timed = sum(1 for t in schedule.tasks_on(d) if t.remind)
        print(f"  {d} {d:%a}: {len(schedule.tasks_on(d)):>2} tasks, {timed:>2} reminders")
    for w in warnings:
        print("WARNING (conflict):", w)
    if not warnings:
        print("No time conflicts found.")
    return 0


def cmd_backup_db(dest_arg: Optional[str]) -> int:
    path = db_path()
    if not path.exists():
        print(f"No database yet at {path}")
        return 1
    tz = ZoneInfo(json.loads(schedule_paths()[0].read_text(encoding="utf-8")).get("timezone", "Asia/Kolkata"))
    dest = Path(dest_arg) if dest_arg else BASE_DIR / "backups" / f"reminders-{datetime.now(tz):%Y%m%d-%H%M%S}.sqlite3"
    store = Store(path)
    try:
        store.backup(dest)
    finally:
        store.close()
    print(f"Backup written to {dest}")
    return 0


def cmd_find_my_id() -> int:
    """Print the user ID of whoever messaged the bot, without whitelisting anyone."""
    from telegram import Bot
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("Put TELEGRAM_BOT_TOKEN in .env first.")
        return 1

    async def go():
        async with Bot(token) as bot:
            updates = await bot.get_updates(timeout=1, allowed_updates=["message"])
            seen = {}
            for u in updates:
                if u.effective_user:
                    seen[u.effective_user.id] = u.effective_user.first_name
            if not seen:
                print("No messages found. Open your bot in Telegram, press Start, send 'hi', then run this again.")
                return 1
            for uid, name in seen.items():
                print(f"User ID {uid}  (first name: {name})")
            print("Put YOUR number in .env as AUTHORIZED_USER_ID.")
            return 0

    return asyncio.run(go())


def cmd_new_week(start_str: str) -> int:
    try:
        start = date.fromisoformat(start_str)
    except ValueError:
        print("Use YYYY-MM-DD, e.g. --new-week 2026-10-26")
        return 1
    out = BASE_DIR / "schedules" / f"week-{start.isoformat()}.json"
    if out.exists():
        print(f"{out} already exists; not overwriting.")
        return 1
    days = {(start + timedelta(days=i)).isoformat(): {
        "note": f"{(start + timedelta(days=i)):%A}", "tasks": []} for i in range(7)}
    days[start.isoformat()]["tasks"].append(
        {"start": "05:00", "end": "06:00", "title": "Example task (edit or delete me)", "category": "gym"})
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"days": days}, indent=2) + "\n", encoding="utf-8")
    print(f"Created {out}\nEdit it, then run: python bot.py --check")
    return 0


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Personal Telegram schedule reminder bot")
    p.add_argument("--check", action="store_true", help="validate schedule files and exit")
    p.add_argument("--dry-run", action="store_true", help="run without Telegram; print messages to the console")
    p.add_argument("--now", help='dry-run: simulated start time "YYYY-MM-DD HH:MM" (IST)')
    p.add_argument("--speed", type=float, default=1.0, help="dry-run: clock speed multiplier (default 1)")
    p.add_argument("--until", help='dry-run: stop when the simulated clock reaches "YYYY-MM-DD HH:MM"')
    p.add_argument("--fresh", action="store_true", help="dry-run: start from an empty dry-run database")
    p.add_argument("--db", help="dry-run: database file (default data/dry_run.sqlite3)")
    p.add_argument("--backup", nargs="?", const="", metavar="FILE", help="back up the database and exit")
    p.add_argument("--find-my-id", action="store_true", help="print the Telegram user ID of whoever messaged the bot")
    p.add_argument("--new-week", metavar="YYYY-MM-DD", help="create an empty schedules/week-*.json skeleton")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    load_dotenv(BASE_DIR / ".env")
    setup_logging(os.getenv("LOG_LEVEL", "INFO"), BASE_DIR / "logs" / "bot.log")
    try:
        if args.check:
            return cmd_check()
        if args.backup is not None:
            return cmd_backup_db(args.backup or None)
        if args.find_my_id:
            return cmd_find_my_id()
        if args.new_week:
            return cmd_new_week(args.new_week)
        if args.dry_run:
            asyncio.run(run_dry(args))
            return 0
        run_bot(args)
        return 0
    except ScheduleError as e:
        print("schedule error:\n" + e.args[0], file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
