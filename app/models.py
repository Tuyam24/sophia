import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Tenant(Base):
    """A store onboarded onto the platform. Everything else hangs off tenant_id."""

    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(200))
    business_type: Mapped[str] = mapped_column(String(100), default="retail store")
    description: Mapped[str] = mapped_column(Text, default="")
    address: Mapped[str] = mapped_column(Text, default="")
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata")
    # {"mon": "10:00-20:00", ..., "sun": "closed"}
    hours: Mapped[dict] = mapped_column(JSON, default=dict)

    # Conversation behaviour
    language: Mapped[str] = mapped_column(String(20), default="hinglish")  # english | hindi | hinglish
    greeting: Mapped[str] = mapped_column(Text, default="")
    persona_instructions: Mapped[str] = mapped_column(Text, default="")

    # Voice: engine decides the pipeline, provider/voice_id decides how it sounds
    engine: Mapped[str] = mapped_column(String(20), default="realtime")  # realtime | cascaded
    voice_provider: Mapped[str] = mapped_column(String(20), default="openai")  # openai | elevenlabs | sarvam
    voice_id: Mapped[str] = mapped_column(String(100), default="marin")
    voice_speed: Mapped[float] = mapped_column(Float, default=1.0)

    # Tools / escalation
    transfer_number: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Calendar: bookable slots are cut from `hours` in steps of slot_minutes
    slot_minutes: Mapped[int] = mapped_column(Integer, default=30)
    booking_days_ahead: Mapped[int] = mapped_column(Integer, default=14)

    enabled_tools: Mapped[list] = mapped_column(
        JSON,
        default=lambda: [
            "take_message", "check_availability", "book_appointment",
            "find_appointments", "reschedule_appointment", "cancel_appointment", "end_call",
        ],
    )

    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | live | paused
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    phone_numbers: Mapped[list["PhoneNumber"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    knowledge: Mapped[list["KnowledgeItem"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")


class PhoneNumber(Base):
    """Maps an inbound Plivo number to a tenant. This is how a call finds its store."""

    __tablename__ = "phone_numbers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    number: Mapped[str] = mapped_column(String(32), unique=True, index=True)  # E.164 without '+', as Plivo sends it
    label: Mapped[str] = mapped_column(String(100), default="main")

    tenant: Mapped[Tenant] = relationship(back_populates="phone_numbers")


class KnowledgeItem(Base):
    """FAQ / catalog snippets the receptionist can answer from."""

    __tablename__ = "knowledge_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    tags: Mapped[list] = mapped_column(JSON, default=list)

    tenant: Mapped[Tenant] = relationship(back_populates="knowledge")


class CallLog(Base):
    __tablename__ = "call_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    call_uuid: Mapped[str] = mapped_column(String(64), index=True)
    from_number: Mapped[str] = mapped_column(String(32), default="")
    to_number: Mapped[str] = mapped_column(String(32), default="")
    engine: Mapped[str] = mapped_column(String(20), default="")
    status: Mapped[str] = mapped_column(String(20), default="in_progress")  # in_progress | completed | transferred | failed
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    transcript: Mapped[list] = mapped_column(JSON, default=list)  # [{"role": "user"|"assistant", "text": "..."}]
    summary: Mapped[str] = mapped_column(Text, default="")


class Message(Base):
    """A message the receptionist took for the store (callback requests, leads)."""

    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    call_uuid: Mapped[str] = mapped_column(String(64), default="")
    caller_name: Mapped[str] = mapped_column(String(200), default="")
    callback_number: Mapped[str] = mapped_column(String(32), default="")
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Appointment(Base):
    """A booked slot on the store's calendar. Callers refer to it by its short `reference`."""

    __tablename__ = "appointments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    reference: Mapped[str] = mapped_column(String(8), index=True, default="")
    call_uuid: Mapped[str] = mapped_column(String(64), default="")
    customer_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(32), default="", index=True)
    service: Mapped[str] = mapped_column(String(200), default="")
    start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requested_time: Mapped[str] = mapped_column(String(100), default="")  # the slot as spoken to the caller
    status: Mapped[str] = mapped_column(String(20), default="confirmed")  # confirmed | cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
