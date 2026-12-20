"""Slot maths for the calendar: opening hours -> bookable slots, and checks on a requested slot.

Pure functions, no DB and no clock of their own, so every rule here is unit-tested.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_ALIASES = {"daily": "mon-sun", "everyday": "mon-sun", "weekdays": "mon-fri", "weekends": "sat-sun"}
_RANGE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")

# Letters and digits that are hard to mishear on a phone line (no 0/O, 1/I/L, 5/S, 8/B).
_REF_ALPHABET = "234679ACDEFGHJKMNPRTUVWXY"


def new_reference() -> str:
    """Short booking code a caller can read back, e.g. 'K7P2'."""
    return "".join(secrets.choice(_REF_ALPHABET) for _ in range(4))


def zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("Asia/Kolkata")


def _expand_days(key: str) -> list[int]:
    """'mon-sat' -> [0..5], 'sun' -> [6], 'mon,wed' -> [0, 2]."""
    key = _ALIASES.get(key.strip().lower(), key.strip().lower())
    out: list[int] = []
    for part in key.split(","):
        part = part.strip()
        if "-" in part:
            a, b = (p.strip()[:3] for p in part.split("-", 1))
            if a in DAYS and b in DAYS:
                i, j = DAYS.index(a), DAYS.index(b)
                out.extend(range(i, j + 1) if i <= j else [*range(i, 7), *range(0, j + 1)])
        elif part[:3] in DAYS:
            out.append(DAYS.index(part[:3]))
    return out


def parse_hours(hours: dict[str, str]) -> dict[int, list[tuple[time, time]]]:
    """Store hours -> {weekday: [(open, close), ...]}.

    Accepts keys like "mon-sat", "sun", "weekdays" and values like "10:00-21:00",
    "10:00-13:00, 14:00-19:00" (lunch break) or "closed". Later keys win, so
    {"mon-sat": "10:00-20:00", "wed": "closed"} closes Wednesday.
    """
    week: dict[int, list[tuple[time, time]]] = {}
    for key, value in (hours or {}).items():
        spans: list[tuple[time, time]] = []
        if str(value).strip().lower() not in ("closed", "off", ""):
            for chunk in str(value).split(","):
                m = _RANGE.match(chunk)
                if not m:
                    continue
                h1, m1, h2, m2 = map(int, m.groups())
                if h2 == 24 and m2 == 0:
                    h2, m2 = 23, 59
                if 0 <= h1 < 24 and 0 <= h2 < 24 and m1 < 60 and m2 < 60:
                    start, end = time(h1, m1), time(h2, m2)
                    if start < end:
                        spans.append((start, end))
        for day in _expand_days(key):
            week[day] = sorted(spans)
    return week


@dataclass(frozen=True)
class Rules:
    hours: dict[str, str]
    timezone: str = "Asia/Kolkata"
    slot_minutes: int = 30
    days_ahead: int = 14
    min_notice_minutes: int = 30


def overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def free_slots(
    rules: Rules, day: date, busy: list[tuple[datetime, datetime]], now: datetime
) -> list[datetime]:
    """Every free slot start on `day` (tz-aware, store time), respecting notice and existing bookings."""
    tz = zone(rules.timezone)
    step = timedelta(minutes=rules.slot_minutes)
    earliest = now.astimezone(tz) + timedelta(minutes=rules.min_notice_minutes)
    out: list[datetime] = []
    for open_t, close_t in parse_hours(rules.hours).get(day.weekday(), []):
        cur = datetime.combine(day, open_t, tz)
        close = datetime.combine(day, close_t, tz)
        while cur + step <= close:
            if cur >= earliest and not any(overlaps(cur, cur + step, s, e) for s, e in busy):
                out.append(cur)
            cur += step
    return out


def check_slot(rules: Rules, start: datetime, now: datetime) -> str | None:
    """Why `start` can't be booked (ignoring other bookings), or None if it's fine.

    The text goes back to the LLM, so it says what to do next.
    """
    tz = zone(rules.timezone)
    start = start.astimezone(tz)
    local_now = now.astimezone(tz)
    if start < local_now + timedelta(minutes=rules.min_notice_minutes):
        return "That time has already passed or is too soon. Offer a later time."
    if start.date() > (local_now + timedelta(days=rules.days_ahead)).date():
        return f"Bookings open only {rules.days_ahead} days ahead. Ask for an earlier date."
    spans = parse_hours(rules.hours).get(start.weekday(), [])
    if not spans:
        return f"The store is closed on {start.strftime('%A')}s. Ask for another day."
    end = start + timedelta(minutes=rules.slot_minutes)
    for open_t, close_t in spans:
        o, c = datetime.combine(start.date(), open_t, tz), datetime.combine(start.date(), close_t, tz)
        if o <= start and end <= c:
            if (start - o) % timedelta(minutes=rules.slot_minutes):
                return (f"Appointments start every {rules.slot_minutes} minutes from opening. "
                        "Use check_availability and offer one of those times.")
            return None
    return "That time is outside opening hours. Use check_availability and offer a time when the store is open."


def parse_local(date_str: str, time_str: str, tz_name: str) -> tuple[datetime | None, str | None]:
    """'2026-12-24' + '17:30' -> aware datetime in store time, or a problem for the LLM."""
    try:
        d = date.fromisoformat((date_str or "").strip())
    except ValueError:
        return None, f"Date '{date_str}' is not in YYYY-MM-DD form. Work out the exact date and try again."
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", time_str or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None, f"Time '{time_str}' is not in 24-hour HH:MM form (e.g. 17:30). Convert it and try again."
    return datetime.combine(d, time(int(m.group(1)), int(m.group(2))), zone(tz_name)), None


def spoken(dt: datetime) -> str:
    """'Thursday 24 December, 5:30 PM' — for the LLM to say aloud."""
    return f"{dt.strftime('%A')} {dt.day} {dt.strftime('%B')}, {dt.strftime('%I:%M %p').lstrip('0')}"
