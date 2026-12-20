"""The store calendar: live availability, booking, rescheduling and cancelling.

Bookings live in the `appointments` table, so the calendar is always current: a slot
taken on one call is gone for the next caller a second later. Writes for one store are
serialised with a lock and re-check for clashes inside the transaction, so two callers
asking for the same slot at once can't both get it.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.db import sessionmaker
from app.models import Appointment
from app.scheduling import Rules, check_slot, free_slots, new_reference, spoken, zone

_locks: defaultdict[tuple[int, str], asyncio.Lock] = defaultdict(asyncio.Lock)


def _lock(tenant_id: str) -> asyncio.Lock:
    # One lock per store per event loop (an asyncio.Lock can't be shared across loops).
    return _locks[(id(asyncio.get_running_loop()), tenant_id)]


def _aware(dt: datetime) -> datetime:
    # SQLite drops tzinfo; everything is written in UTC, so put it back.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class Result:
    ok: bool
    data: dict

    @classmethod
    def fail(cls, problem: str, **extra) -> Result:
        return cls(False, {"problem": problem, **extra})


class Calendar:
    def __init__(self, tenant_id: str, rules: Rules, now=lambda: datetime.now(timezone.utc)):
        self.tenant_id = tenant_id
        self.rules = rules
        self.tz = zone(rules.timezone)
        self._now = now

    # ---------- reads ----------

    async def _busy(self, s, start: datetime, end: datetime, exclude_id: str | None = None):
        q = select(Appointment).where(
            Appointment.tenant_id == self.tenant_id,
            Appointment.status == "confirmed",
            Appointment.start_at < end.astimezone(timezone.utc),
            Appointment.end_at > start.astimezone(timezone.utc),
        )
        rows = await s.scalars(q)
        return [(_aware(a.start_at), _aware(a.end_at)) for a in rows if a.id != exclude_id]

    async def availability(self, day: date, around: str | None = None, limit: int = 6) -> Result:
        """Free slots on `day`; if it's full or closed, the next days that have room."""
        now = self._now()
        last_day = (now.astimezone(self.tz) + timedelta(days=self.rules.days_ahead)).date()
        if day > last_day:
            return Result.fail(f"Bookings open only {self.rules.days_ahead} days ahead.")
        async with sessionmaker()() as s:
            for offset in range(0, 8):
                d = day + timedelta(days=offset)
                if d > last_day:
                    break
                lo = datetime.combine(d, datetime.min.time(), self.tz)
                slots = free_slots(self.rules, d, await self._busy(s, lo, lo + timedelta(days=1)), now)
                if not slots:
                    continue
                if around:
                    try:
                        h, m = (int(x) for x in around.split(":"))
                        pivot = datetime.combine(d, datetime.min.time(), self.tz).replace(hour=h, minute=m)
                        slots.sort(key=lambda t: abs((t - pivot).total_seconds()))
                    except ValueError:
                        pass
                chosen = sorted(slots[:limit])
                data = {
                    "date": d.isoformat(),
                    "day": d.strftime("%A"),
                    "free_times": [t.strftime("%H:%M") for t in chosen],
                    "say": [spoken(t) for t in chosen],
                    "slot_minutes": self.rules.slot_minutes,
                }
                if d != day:
                    data["note"] = f"Nothing free on {day.strftime('%A %d %B')}. These are the next free times."
                return Result(True, data)
        return Result.fail("No free slots in the next week. Offer to take a message instead.")

    async def find(self, phone: str) -> list[Appointment]:
        """Upcoming confirmed bookings for a caller (matched on the last 10 digits)."""
        if not phone:
            return []
        async with sessionmaker()() as s:
            rows = await s.scalars(
                select(Appointment)
                .where(
                    Appointment.tenant_id == self.tenant_id,
                    Appointment.status == "confirmed",
                    Appointment.start_at >= self._now().astimezone(timezone.utc),
                )
                .order_by(Appointment.start_at)
            )
            return [a for a in rows if a.phone[-10:] == phone[-10:]]

    # ---------- writes ----------

    async def _validate(self, s, start: datetime, exclude_id: str | None = None) -> str | None:
        if problem := check_slot(self.rules, start, self._now()):
            return problem
        end = start + timedelta(minutes=self.rules.slot_minutes)
        if await self._busy(s, start, end, exclude_id=exclude_id):
            return "That slot was just taken. Call check_availability and offer the caller another time."
        return None

    async def book(self, *, start: datetime, name: str, phone: str, service: str, call_uuid: str) -> Result:
        async with _lock(self.tenant_id), sessionmaker()() as s:
            if problem := await self._validate(s, start):
                return Result.fail(problem)
            appt = Appointment(
                tenant_id=self.tenant_id, reference=await self._unique_ref(s), call_uuid=call_uuid,
                customer_name=name, phone=phone, service=service,
                start_at=start.astimezone(timezone.utc),
                end_at=(start + timedelta(minutes=self.rules.slot_minutes)).astimezone(timezone.utc),
                requested_time=spoken(start), status="confirmed",
            )
            s.add(appt)
            await s.commit()
            return Result(True, {"reference": appt.reference, "when": spoken(start)})

    async def reschedule(self, reference: str, start: datetime, phone: str) -> Result:
        async with _lock(self.tenant_id), sessionmaker()() as s:
            appt = await self._owned(s, reference, phone)
            if isinstance(appt, Result):
                return appt
            if problem := await self._validate(s, start, exclude_id=appt.id):
                return Result.fail(problem)
            old = spoken(_aware(appt.start_at).astimezone(self.tz))
            appt.start_at = start.astimezone(timezone.utc)
            appt.end_at = (start + timedelta(minutes=self.rules.slot_minutes)).astimezone(timezone.utc)
            appt.requested_time = spoken(start)
            await s.commit()
            return Result(True, {"reference": appt.reference, "from": old, "to": spoken(start)})

    async def cancel(self, reference: str, phone: str) -> Result:
        async with _lock(self.tenant_id), sessionmaker()() as s:
            appt = await self._owned(s, reference, phone)
            if isinstance(appt, Result):
                return appt
            appt.status = "cancelled"
            await s.commit()
            return Result(True, {"reference": appt.reference,
                                 "cancelled": spoken(_aware(appt.start_at).astimezone(self.tz))})

    async def _owned(self, s, reference: str, phone: str) -> Appointment | Result:
        """Look a booking up by reference; only the number that booked it may change it."""
        ref = "".join(ch for ch in (reference or "").upper() if ch.isalnum())
        appt = await s.scalar(select(Appointment).where(
            Appointment.tenant_id == self.tenant_id, Appointment.reference == ref,
            Appointment.status == "confirmed",
        ))
        if not appt:
            return Result.fail(f"No active booking with reference '{reference}'. Use find_appointments "
                               "to look it up by the caller's number, or ask them to repeat the code.")
        if phone and appt.phone and appt.phone[-10:] != phone[-10:]:
            return Result.fail("That booking was made from a different phone number. Ask the caller to "
                               "call from that number, or take a message for the store.")
        if _aware(appt.start_at) < self._now():
            return Result.fail("That appointment is already in the past.")
        return appt

    async def _unique_ref(self, s) -> str:
        while True:
            ref = new_reference()
            taken = await s.scalar(select(Appointment.id).where(
                Appointment.tenant_id == self.tenant_id, Appointment.reference == ref))
            if not taken:
                return ref
