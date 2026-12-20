from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.voices import validate_voice

Engine = Literal["realtime", "cascaded"]
Provider = Literal["openai", "elevenlabs", "sarvam"]
Language = Literal["english", "hindi", "hinglish"]
ToolName = Literal[
    "take_message", "check_availability", "book_appointment", "find_appointments",
    "reschedule_appointment", "cancel_appointment", "transfer_to_human", "end_call",
]
DEFAULT_TOOLS: list[str] = [
    "take_message", "check_availability", "book_appointment", "find_appointments",
    "reschedule_appointment", "cancel_appointment", "end_call",
]


class VoiceConfig(BaseModel):
    engine: Engine = "realtime"
    voice_provider: Provider = "openai"
    voice_id: str = "marin"
    voice_speed: float = Field(1.0, ge=0.5, le=1.5)

    @model_validator(mode="after")
    def _check(self):
        validate_voice(self.engine, self.voice_provider, self.voice_id)
        return self


class TenantBase(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    business_type: str = "retail store"
    description: str = ""
    address: str = ""
    timezone: str = "Asia/Kolkata"
    hours: dict[str, str] = Field(default_factory=dict, examples=[{"mon": "10:00-20:00", "sun": "closed"}])
    language: Language = "hinglish"
    greeting: str = ""
    persona_instructions: str = ""
    transfer_number: str | None = None
    slot_minutes: int = Field(30, ge=5, le=240, description="Length of one appointment slot")
    booking_days_ahead: int = Field(14, ge=1, le=90, description="How far ahead callers can book")
    enabled_tools: list[ToolName] = Field(default_factory=lambda: list(DEFAULT_TOOLS))


class TenantCreate(TenantBase, VoiceConfig):
    phone_number: str | None = Field(None, description="Plivo number in E.164, e.g. +918035551234")

    @model_validator(mode="after")
    def _transfer(self):
        if "transfer_to_human" in self.enabled_tools and not self.transfer_number:
            raise ValueError("transfer_number is required when transfer_to_human is enabled")
        return self


class TenantUpdate(BaseModel):
    """Partial update. Voice fields are validated together against the merged result in the API."""

    name: str | None = None
    business_type: str | None = None
    description: str | None = None
    address: str | None = None
    timezone: str | None = None
    hours: dict[str, str] | None = None
    language: Language | None = None
    greeting: str | None = None
    persona_instructions: str | None = None
    transfer_number: str | None = None
    slot_minutes: int | None = Field(None, ge=5, le=240)
    booking_days_ahead: int | None = Field(None, ge=1, le=90)
    enabled_tools: list[ToolName] | None = None
    engine: Engine | None = None
    voice_provider: Provider | None = None
    voice_id: str | None = None
    voice_speed: float | None = Field(None, ge=0.5, le=1.5)
    status: Literal["draft", "live", "paused"] | None = None


class TenantOut(TenantBase):
    model_config = ConfigDict(from_attributes=True)

    id: str
    engine: str
    voice_provider: str
    voice_id: str
    voice_speed: float
    status: str
    phone_numbers: list[str] = []
    created_at: datetime


class PhoneNumberIn(BaseModel):
    number: str = Field(description="E.164, e.g. +918035551234")
    label: str = "main"


class KnowledgeIn(BaseModel):
    question: str = Field(min_length=1)
    answer: str = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)


class KnowledgeOut(KnowledgeIn):
    model_config = ConfigDict(from_attributes=True)
    id: str


class CallLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    call_uuid: str
    from_number: str
    to_number: str
    engine: str
    status: str
    started_at: datetime
    ended_at: datetime | None
    duration_seconds: int
    transcript: list
    summary: str


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    call_uuid: str
    caller_name: str
    callback_number: str
    message: str
    created_at: datetime


class AppointmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    call_uuid: str
    reference: str
    customer_name: str
    phone: str
    service: str
    start_at: datetime | None
    end_at: datetime | None
    requested_time: str
    status: str
    created_at: datetime


def normalize_number(number: str) -> str:
    """Plivo sends numbers as digits without '+'. Store them the same way."""
    return "".join(ch for ch in number if ch.isdigit())
