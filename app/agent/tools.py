"""Tools (function calls) the receptionist can use. Same tools work for both engines."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import EndWorkerFrame
from pipecat.services.llm_service import FunctionCallParams

from app.agent.prompt import TenantContext
from app.calendar import Calendar
from app.db import sessionmaker
from app.models import Message
from app.scheduling import Rules, parse_local, spoken


@dataclass
class CallState:
    tenant: TenantContext
    call_uuid: str
    from_number: str
    status: str = "completed"
    # Injected by the telephony layer so tools stay provider-agnostic
    transfer: Callable[[], Awaitable[bool]] | None = None
    events: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # AI service failures during the call
    caller_hung_up: bool = False
    fallback_played: bool = False  # Plivo is now speaking our "technical problem" message
    # Injected by the telephony layer: tell the caller something broke (before the call is ended)
    on_failure: Callable[[str], Awaitable[None]] | None = None
    silence_prompts: int = 0  # how many times we asked "are you still there?"


def clean_phone(raw: str | None) -> str:
    """Digits only; drops a leading +91/91/0 from Indian numbers so '+91 98450 12345' -> '9845012345'."""
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def _phone_problem(raw: str | None, fallback: str) -> tuple[str, str | None]:
    """Return (number to save, problem for the model to fix or None)."""
    if not raw:
        if fallback and fallback != "browser-test":
            return fallback, None
        return "", "No phone number given and caller ID is hidden. Ask the caller for their number."
    digits = clean_phone(raw)
    if len(digits) < 10:
        return digits, (f"The number '{raw}' has only {len(digits)} digits. Ask the caller to repeat "
                        "their full 10-digit number, then read it back digit by digit.")
    return digits, None


SCHEMAS: dict[str, FunctionSchema] = {
    "take_message": FunctionSchema(
        name="take_message",
        description="Save a message or callback request for the store staff.",
        properties={
            "caller_name": {"type": "string", "description": "Caller's name"},
            "callback_number": {"type": "string", "description": "Number to call back, digits only"},
            "message": {"type": "string", "description": "What the caller wants, in a short English summary"},
        },
        required=["caller_name", "message"],
    ),
    "check_availability": FunctionSchema(
        name="check_availability",
        description="Live free appointment slots on a date. If that day is full or closed, returns the "
        "next day that has room.",
        properties={
            "date": {"type": "string", "description": "YYYY-MM-DD"},
            "around_time": {"type": "string", "description": "Optional preferred time, 24-hour HH:MM"},
        },
        required=["date"],
    ),
    "book_appointment": FunctionSchema(
        name="book_appointment",
        description="Book a free slot on the store calendar, after the caller has confirmed the details.",
        properties={
            "customer_name": {"type": "string"},
            "phone": {"type": "string", "description": "Customer phone, digits only. Omit to use caller ID."},
            "service": {"type": "string", "description": "What the appointment is for"},
            "date": {"type": "string", "description": "YYYY-MM-DD"},
            "time": {"type": "string", "description": "Slot start, 24-hour HH:MM, from check_availability"},
        },
        required=["customer_name", "date", "time"],
    ),
    "find_appointments": FunctionSchema(
        name="find_appointments",
        description="List the caller's upcoming bookings, found by phone number.",
        properties={"phone": {"type": "string", "description": "Digits only. Omit to use caller ID."}},
        required=[],
    ),
    "reschedule_appointment": FunctionSchema(
        name="reschedule_appointment",
        description="Move an existing booking to a new free slot.",
        properties={
            "reference": {"type": "string", "description": "4-character booking reference"},
            "date": {"type": "string", "description": "New date, YYYY-MM-DD"},
            "time": {"type": "string", "description": "New start, 24-hour HH:MM"},
        },
        required=["reference", "date", "time"],
    ),
    "cancel_appointment": FunctionSchema(
        name="cancel_appointment",
        description="Cancel an existing booking, after the caller confirms.",
        properties={"reference": {"type": "string", "description": "4-character booking reference"}},
        required=["reference"],
    ),
    "transfer_to_human": FunctionSchema(
        name="transfer_to_human",
        description="Transfer the call to a staff member at the store.",
        properties={"reason": {"type": "string", "description": "Why the caller needs a human"}},
        required=["reason"],
    ),
    "end_call": FunctionSchema(
        name="end_call",
        description="Hang up after you have said goodbye and the caller has nothing else.",
        properties={},
        required=[],
    ),
}


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def calendar_for(state: CallState) -> Calendar:
    t = state.tenant
    return Calendar(t.id, Rules(hours=t.hours, timezone=t.timezone, slot_minutes=t.slot_minutes,
                                days_ahead=t.booking_days_ahead))


def tools_schema(state: CallState) -> ToolsSchema | None:
    names = [n for n in state.tenant.enabled_tools if n in SCHEMAS]
    if "transfer_to_human" in names and not state.tenant.transfer_number:
        names.remove("transfer_to_human")
    return ToolsSchema(standard_tools=[SCHEMAS[n] for n in names]) if names else None


def register_tools(llm, state: CallState) -> None:
    """Register handlers on a Pipecat LLM service (cascaded LLM or realtime S2S service)."""

    async def take_message(params: FunctionCallParams):
        a = params.arguments
        number, problem = _phone_problem(a.get("callback_number"), state.from_number)
        if problem:
            await params.result_callback({"saved": False, "problem": problem})
            return
        async with sessionmaker()() as s:
            s.add(Message(
                tenant_id=state.tenant.id, call_uuid=state.call_uuid,
                caller_name=a.get("caller_name", ""),
                callback_number=number,
                message=a.get("message", ""),
            ))
            await s.commit()
        state.events.append({"tool": "take_message", **a})
        await params.result_callback({"saved": True})

    calendar = calendar_for(state)

    def caller_phone(raw: str | None) -> str:
        return clean_phone(raw) or ("" if state.from_number == "browser-test" else clean_phone(state.from_number))

    async def check_availability(params: FunctionCallParams):
        a = params.arguments
        try:
            day = date.fromisoformat(str(a.get("date", "")).strip())
        except ValueError:
            await params.result_callback({"problem": f"Date '{a.get('date')}' is not YYYY-MM-DD."})
            return
        r = await calendar.availability(day, around=a.get("around_time"))
        await params.result_callback({"available": r.ok, **r.data})

    async def book_appointment(params: FunctionCallParams):
        a = params.arguments
        number, problem = _phone_problem(a.get("phone"), state.from_number)
        if problem:
            await params.result_callback({"booked": False, "problem": problem})
            return
        start, problem = parse_local(a.get("date", ""), a.get("time", ""), state.tenant.timezone)
        if problem:
            await params.result_callback({"booked": False, "problem": problem})
            return
        key = (a.get("customer_name", "").strip().lower(), start.isoformat())
        for e in state.events:
            if e.get("tool") == "book_appointment" and e.get("_key") == key:
                # The model sometimes calls the tool twice for one booking; keep a single row.
                await params.result_callback({"booked": True, "reference": e["reference"], "when": e["when"],
                                              "note": "Already booked on this call. Don't book it again."})
                return
        r = await calendar.book(start=start, name=a.get("customer_name", ""), phone=number,
                                service=a.get("service", ""), call_uuid=state.call_uuid)
        if r.ok:
            state.events.append({"tool": "book_appointment", "_key": key, **a, **r.data})
            r.data["note"] = "Tell the caller the reference letter by letter and confirm the time."
        await params.result_callback({"booked": r.ok, **r.data})

    async def find_appointments(params: FunctionCallParams):
        phone = caller_phone(params.arguments.get("phone"))
        if not phone:
            await params.result_callback({"problem": "Caller ID is hidden. Ask for the number they booked with."})
            return
        rows = await calendar.find(phone)
        tz = calendar.tz
        await params.result_callback({"appointments": [
            {"reference": r.reference, "when": spoken(_as_utc(r.start_at).astimezone(tz)),
             "service": r.service, "name": r.customer_name} for r in rows
        ] or "none found for this number"})

    async def reschedule_appointment(params: FunctionCallParams):
        a = params.arguments
        start, problem = parse_local(a.get("date", ""), a.get("time", ""), state.tenant.timezone)
        if problem:
            await params.result_callback({"rescheduled": False, "problem": problem})
            return
        r = await calendar.reschedule(a.get("reference", ""), start, caller_phone(None))
        if r.ok:
            state.events.append({"tool": "reschedule_appointment", **r.data})
        await params.result_callback({"rescheduled": r.ok, **r.data})

    async def cancel_appointment(params: FunctionCallParams):
        r = await calendar.cancel(params.arguments.get("reference", ""), caller_phone(None))
        if r.ok:
            state.events.append({"tool": "cancel_appointment", **r.data})
        await params.result_callback({"cancelled": r.ok, **r.data})

    async def transfer_to_human(params: FunctionCallParams):
        number = state.tenant.transfer_number
        ok = bool(number and state.transfer and await state.transfer())
        state.events.append({"tool": "transfer_to_human", "ok": ok, **params.arguments})
        if ok:
            state.status = "transferred"
            await params.result_callback({"transferred": True})
        else:
            await params.result_callback({"transferred": False,
                                          "note": "Transfer failed. Apologise and offer to take a message."})

    async def end_call(params: FunctionCallParams):
        state.events.append({"tool": "end_call"})
        await params.result_callback({"ok": True})
        # Graceful end: flushes any queued goodbye audio, then the serializer hangs up the Plivo call.
        await params.llm.push_frame(EndWorkerFrame(reason="end_call tool"))

    handlers = {
        "take_message": take_message,
        "check_availability": check_availability,
        "book_appointment": book_appointment,
        "find_appointments": find_appointments,
        "reschedule_appointment": reschedule_appointment,
        "cancel_appointment": cancel_appointment,
        "transfer_to_human": transfer_to_human,
        "end_call": end_call,
    }
    schema = tools_schema(state)
    for fn in (schema.standard_tools if schema else []):
        llm.register_function(fn.name, handlers[fn.name])
    logger.debug(f"[{state.call_uuid}] tools: {[f.name for f in (schema.standard_tools if schema else [])]}")
