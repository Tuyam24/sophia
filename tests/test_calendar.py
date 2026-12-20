"""Calendar: slots from opening hours, live availability, booking, reschedule and cancel."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from app.calendar import Calendar
from app.scheduling import Rules, check_slot, free_slots, parse_hours, parse_local, zone

HOURS = {"mon-sat": "10:00-13:00, 14:00-18:00", "wed": "closed", "sun": "closed"}
IST = zone("Asia/Kolkata")
# Monday 21 Dec 2026, 09:00 IST
NOW = datetime(2026, 12, 21, 9, 0, tzinfo=IST)
RULES = Rules(hours=HOURS, timezone="Asia/Kolkata", slot_minutes=30, days_ahead=14)


def at(d: str, t: str) -> datetime:
    return parse_local(d, t, "Asia/Kolkata")[0]


# ---------- pure slot maths ----------

def test_parse_hours_ranges_breaks_and_overrides():
    week = parse_hours(HOURS)
    assert len(week[0]) == 2  # Monday has a lunch break
    assert week[2] == [] and week[6] == []  # Wednesday overridden to closed
    assert parse_hours({"weekdays": "09:00-17:00"})[4][0][0].hour == 9
    assert parse_hours({"fri-mon": "10:00-11:00"}).keys() == {4, 5, 6, 0}


def test_free_slots_skip_lunch_notice_and_busy():
    busy = [(at("2026-12-21", "10:30"), at("2026-12-21", "11:00"))]
    slots = free_slots(RULES, date(2026, 12, 21), busy, NOW)
    times = [s.strftime("%H:%M") for s in slots]
    assert times[0] == "10:00" and "10:30" not in times
    assert "13:00" not in times and "14:00" in times and times[-1] == "17:30"
    # 30 min notice: at 10:45 the first free slot is 11:30
    later = free_slots(RULES, date(2026, 12, 21), [], datetime(2026, 12, 21, 10, 45, tzinfo=IST))
    assert later[0].strftime("%H:%M") == "11:30"


@pytest.mark.parametrize("d,t,problem", [
    ("2026-12-21", "08:30", "already passed"),
    ("2026-12-23", "11:00", "closed on Wednesday"),
    ("2026-12-21", "13:00", "outside opening hours"),
    ("2026-12-21", "10:15", "every 30 minutes"),
    ("2027-01-20", "11:00", "14 days ahead"),
])
def test_check_slot_rejects(d, t, problem):
    assert problem in check_slot(RULES, at(d, t), NOW)


def test_check_slot_accepts_and_parse_errors():
    assert check_slot(RULES, at("2026-12-22", "17:30"), NOW) is None
    assert "YYYY-MM-DD" in parse_local("24/12", "10:00", "Asia/Kolkata")[1]
    assert "HH:MM" in parse_local("2026-12-24", "5 pm", "Asia/Kolkata")[1]


# ---------- calendar against the DB ----------

@pytest.fixture()
def cal(client):  # `client` creates a fresh database
    return Calendar("tenant-1", RULES, now=lambda: NOW.astimezone(timezone.utc))


def run(coro):
    return asyncio.run(coro)


def test_book_then_slot_disappears(cal):
    r = run(cal.book(start=at("2026-12-21", "10:00"), name="Asha", phone="9800000000",
                     service="haircut", call_uuid="c1"))
    assert r.ok and len(r.data["reference"]) == 4
    avail = run(cal.availability(date(2026, 12, 21)))
    assert "10:00" not in avail.data["free_times"]
    again = run(cal.book(start=at("2026-12-21", "10:00"), name="Ravi", phone="9811111111",
                         service="", call_uuid="c2"))
    assert not again.ok and "just taken" in again.data["problem"]


def test_concurrent_bookings_only_one_wins(cal):
    async def both():
        start = at("2026-12-22", "15:00")
        return await asyncio.gather(*[
            cal.book(start=start, name=f"c{i}", phone=f"98000000{i:02d}", service="", call_uuid=str(i))
            for i in range(5)
        ])

    assert sum(r.ok for r in run(both())) == 1


def test_closed_day_suggests_next_open_day(cal):
    r = run(cal.availability(date(2026, 12, 23)))  # Wednesday
    assert r.ok and r.data["date"] == "2026-12-24" and "note" in r.data


def test_find_reschedule_cancel(cal):
    ref = run(cal.book(start=at("2026-12-22", "11:00"), name="Asha", phone="9800000000",
                       service="", call_uuid="c1")).data["reference"]
    assert [a.reference for a in run(cal.find("+91 98000 00000".replace(" ", "")))] == [ref]

    wrong_phone = run(cal.reschedule(ref, at("2026-12-22", "12:00"), "9899999999"))
    assert not wrong_phone.ok and "different phone" in wrong_phone.data["problem"]

    moved = run(cal.reschedule(ref.lower(), at("2026-12-22", "12:00"), "9800000000"))
    assert moved.ok and "12:00 PM" in moved.data["to"]
    assert "11:00" in run(cal.availability(date(2026, 12, 22))).data["free_times"]

    assert run(cal.cancel(ref, "9800000000")).ok
    assert run(cal.find("9800000000")) == []
    assert not run(cal.cancel(ref, "9800000000")).ok


def test_availability_api(client):
    from tests.test_api import STORE

    tid = client.post("/api/tenants", json={**STORE, "hours": HOURS}).json()["id"]
    day = (datetime.now(IST) + timedelta(days=1)).date()
    while day.weekday() in (2, 6):
        day += timedelta(days=1)
    r = client.get(f"/api/tenants/{tid}/availability", params={"date": day.isoformat()})
    assert r.status_code == 200 and r.json()["free_times"][0] == "10:00"
