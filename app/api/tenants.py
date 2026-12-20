"""Onboarding API: create a store, pick a voice, add FAQs, attach phone numbers, go live."""

from datetime import date

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.calendar import Calendar
from app.config import get_settings
from app.db import get_session
from app.models import Appointment, CallLog, KnowledgeItem, Message, PhoneNumber, Tenant
from app.schemas import (
    AppointmentOut,
    CallLogOut,
    KnowledgeIn,
    KnowledgeOut,
    MessageOut,
    PhoneNumberIn,
    TenantCreate,
    TenantOut,
    TenantUpdate,
    VoiceConfig,
    normalize_number,
)
from app.scheduling import Rules
from app.voices import list_voices


async def require_api_key(x_api_key: str = Header(...)):
    # MVP auth: one admin key. Replace with per-store user auth (e.g. Clerk/Supabase/JWT) for the dashboard.
    if x_api_key != get_settings().admin_api_key:
        raise HTTPException(status_code=401, detail="invalid API key")


router = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)])


async def _check_no_transfer_loop(session: AsyncSession, transfer_number: str | None, new_numbers=()) -> None:
    """A transfer number that is one of our own Plivo numbers would ring the AI again, forever."""
    if not transfer_number:
        return
    last10 = normalize_number(transfer_number)[-10:]
    ours = set(await session.scalars(select(PhoneNumber.number))) | {normalize_number(n) for n in new_numbers}
    if any(n[-10:] == last10 for n in ours if n):
        raise HTTPException(422, "transfer_number must be a staff phone, not one of the AI receptionist's numbers "
                                 "(that would loop the call back to the AI)")


def _out(t: Tenant) -> TenantOut:
    data = {c: getattr(t, c) for c in TenantOut.model_fields if c != "phone_numbers"}
    data["phone_numbers"] = ["+" + p.number for p in t.phone_numbers]
    return TenantOut(**data)


async def _get_tenant(session: AsyncSession, tenant_id: str) -> Tenant:
    tenant = await session.scalar(
        select(Tenant).where(Tenant.id == tenant_id).options(selectinload(Tenant.phone_numbers))
    )
    if not tenant:
        raise HTTPException(404, "tenant not found")
    return tenant


# ---------- voices ----------

@router.get("/voices")
async def get_voices(language: str | None = None, tier: str | None = None):
    return list_voices(language=language, tier=tier)


# ---------- tenants ----------

@router.post("/tenants", response_model=TenantOut, status_code=201)
async def create_tenant(body: TenantCreate, session: AsyncSession = Depends(get_session)):
    await _check_no_transfer_loop(session, body.transfer_number, [body.phone_number] if body.phone_number else [])
    data = body.model_dump(exclude={"phone_number"})
    tenant = Tenant(**data)
    if body.phone_number:
        tenant.phone_numbers.append(PhoneNumber(number=normalize_number(body.phone_number)))
    session.add(tenant)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "phone number is already assigned to another store")
    return _out(await _get_tenant(session, tenant.id))


@router.get("/tenants", response_model=list[TenantOut])
async def list_tenants(session: AsyncSession = Depends(get_session)):
    rows = await session.scalars(select(Tenant).options(selectinload(Tenant.phone_numbers)).order_by(Tenant.created_at))
    return [_out(t) for t in rows]


@router.get("/tenants/{tenant_id}", response_model=TenantOut)
async def get_tenant(tenant_id: str, session: AsyncSession = Depends(get_session)):
    return _out(await _get_tenant(session, tenant_id))


@router.patch("/tenants/{tenant_id}", response_model=TenantOut)
async def update_tenant(tenant_id: str, body: TenantUpdate, session: AsyncSession = Depends(get_session)):
    tenant = await _get_tenant(session, tenant_id)
    changes = body.model_dump(exclude_unset=True)

    # Validate the voice config as a whole (e.g. switching engine must come with a compatible provider)
    merged = {k: changes.get(k, getattr(tenant, k)) for k in ("engine", "voice_provider", "voice_id", "voice_speed")}
    try:
        VoiceConfig(**merged)
    except ValueError as e:
        raise HTTPException(422, str(e))

    tools = changes.get("enabled_tools", tenant.enabled_tools)
    transfer = changes.get("transfer_number", tenant.transfer_number)
    if "transfer_to_human" in tools and not transfer:
        raise HTTPException(422, "transfer_number is required when transfer_to_human is enabled")
    if "transfer_number" in changes:
        await _check_no_transfer_loop(session, transfer)

    if changes.get("status") == "live" and not tenant.phone_numbers:
        raise HTTPException(422, "attach a phone number before going live")

    for k, v in changes.items():
        setattr(tenant, k, v)
    await session.commit()
    return _out(await _get_tenant(session, tenant_id))


@router.delete("/tenants/{tenant_id}", status_code=204)
async def delete_tenant(tenant_id: str, session: AsyncSession = Depends(get_session)):
    tenant = await _get_tenant(session, tenant_id)
    await session.delete(tenant)
    await session.commit()


# ---------- phone numbers ----------

@router.post("/tenants/{tenant_id}/phone-numbers", response_model=TenantOut, status_code=201)
async def add_phone_number(tenant_id: str, body: PhoneNumberIn, session: AsyncSession = Depends(get_session)):
    tenant = await _get_tenant(session, tenant_id)
    taken = await session.scalars(select(Tenant.transfer_number).where(Tenant.transfer_number.is_not(None)))
    if any(t and normalize_number(t)[-10:] == normalize_number(body.number)[-10:] for t in taken):
        raise HTTPException(422, "this number is a store's transfer number; using it for the AI would loop calls")
    tenant.phone_numbers.append(PhoneNumber(number=normalize_number(body.number), label=body.label))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "phone number is already assigned to another store")
    return _out(await _get_tenant(session, tenant_id))


@router.delete("/tenants/{tenant_id}/phone-numbers/{number}", status_code=204)
async def remove_phone_number(tenant_id: str, number: str, session: AsyncSession = Depends(get_session)):
    row = await session.scalar(
        select(PhoneNumber).where(PhoneNumber.tenant_id == tenant_id, PhoneNumber.number == normalize_number(number))
    )
    if not row:
        raise HTTPException(404, "number not found")
    await session.delete(row)
    await session.commit()


# ---------- knowledge ----------

@router.get("/tenants/{tenant_id}/knowledge", response_model=list[KnowledgeOut])
async def list_knowledge(tenant_id: str, session: AsyncSession = Depends(get_session)):
    await _get_tenant(session, tenant_id)
    return list(await session.scalars(select(KnowledgeItem).where(KnowledgeItem.tenant_id == tenant_id)))


@router.post("/tenants/{tenant_id}/knowledge", response_model=list[KnowledgeOut], status_code=201)
async def add_knowledge(tenant_id: str, items: list[KnowledgeIn], session: AsyncSession = Depends(get_session)):
    await _get_tenant(session, tenant_id)
    rows = [KnowledgeItem(tenant_id=tenant_id, **i.model_dump()) for i in items]
    session.add_all(rows)
    await session.commit()
    return rows


@router.delete("/tenants/{tenant_id}/knowledge/{item_id}", status_code=204)
async def delete_knowledge(tenant_id: str, item_id: str, session: AsyncSession = Depends(get_session)):
    row = await session.scalar(
        select(KnowledgeItem).where(KnowledgeItem.tenant_id == tenant_id, KnowledgeItem.id == item_id)
    )
    if not row:
        raise HTTPException(404, "item not found")
    await session.delete(row)
    await session.commit()


# ---------- call activity ----------

@router.get("/tenants/{tenant_id}/calls", response_model=list[CallLogOut])
async def list_calls(tenant_id: str, limit: int = Query(50, le=200), session: AsyncSession = Depends(get_session)):
    q = select(CallLog).where(CallLog.tenant_id == tenant_id).order_by(CallLog.started_at.desc()).limit(limit)
    return list(await session.scalars(q))


@router.get("/tenants/{tenant_id}/messages", response_model=list[MessageOut])
async def list_messages(tenant_id: str, session: AsyncSession = Depends(get_session)):
    q = select(Message).where(Message.tenant_id == tenant_id).order_by(Message.created_at.desc())
    return list(await session.scalars(q))


@router.get("/tenants/{tenant_id}/appointments", response_model=list[AppointmentOut])
async def list_appointments(tenant_id: str, session: AsyncSession = Depends(get_session)):
    q = select(Appointment).where(Appointment.tenant_id == tenant_id).order_by(Appointment.start_at)
    return list(await session.scalars(q))


@router.get("/tenants/{tenant_id}/availability")
async def get_availability(tenant_id: str, day: date = Query(alias="date"),
                           session: AsyncSession = Depends(get_session)):
    """The same live free slots the receptionist offers callers."""
    t = await _get_tenant(session, tenant_id)
    cal = Calendar(t.id, Rules(hours=t.hours, timezone=t.timezone, slot_minutes=t.slot_minutes,
                               days_ahead=t.booking_days_ahead))
    r = await cal.availability(day, limit=100)
    return {"available": r.ok, **r.data}
