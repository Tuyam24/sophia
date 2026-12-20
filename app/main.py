import asyncio
import hmac
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, WebSocket
from fastapi.responses import FileResponse, Response
from loguru import logger
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import selectinload

from app.api.tenants import router as tenants_router
from app.config import get_settings
from app.db import create_all, sessionmaker
from app.models import CallLog, Message, PhoneNumber, Tenant
from app.schemas import normalize_number
from app.telephony.plivo import (
    SORRY_NO_ANSWER,
    SORRY_TECHNICAL,
    dial_xml,
    message_xml,
    stream_xml,
    valid_stream_token,
    verify_plivo_request,
)

WEAK_ADMIN_KEYS = {"", "change-me", "changeme", "admin", "password", "test"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _housekeeping() -> None:
    """Close call logs left open by a crash/restart, and delete transcripts past the retention period."""
    s = get_settings()
    async with sessionmaker()() as db:
        stale = _utcnow() - timedelta(seconds=s.max_call_seconds + 120)
        r = await db.execute(
            update(CallLog).where(CallLog.status == "in_progress", CallLog.started_at < stale)
            .values(status="failed", summary="Call was cut off (server restarted or crashed)")
        )
        purged = 0
        if s.call_log_retention_days > 0:
            cutoff = _utcnow() - timedelta(days=s.call_log_retention_days)
            purged = (await db.execute(delete(CallLog).where(CallLog.started_at < cutoff))).rowcount
        await db.commit()
    if r.rowcount or purged:
        logger.info(f"housekeeping: closed {r.rowcount} stale call logs, deleted {purged} old ones")


async def _housekeeping_loop() -> None:
    while True:
        try:
            await _housekeeping()
        except Exception:
            logger.exception("housekeeping failed")
        await asyncio.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    s = get_settings()
    if s.admin_api_key.strip().lower() in WEAK_ADMIN_KEYS or len(s.admin_api_key) < 12:
        raise RuntimeError("Set ADMIN_API_KEY in .env to a long random value (12+ characters), not the default.")
    if not s.verify_plivo_signature:
        logger.warning("VERIFY_PLIVO_SIGNATURE is off: anyone can call the /plivo webhooks. Use only for local tests.")
    await create_all()
    task = asyncio.create_task(_housekeeping_loop())
    yield
    task.cancel()


app = FastAPI(title="Sophia — AI Receptionist", version="0.3.0", lifespan=lifespan)
app.include_router(tenants_router)


def _xml(body: str) -> Response:
    return Response(content=body, media_type="application/xml")


async def _tenant(tenant_id: str) -> Tenant | None:
    async with sessionmaker()() as s:
        return await s.get(Tenant, tenant_id)


@app.get("/health")
async def health():
    return {"ok": True}


# ---------- Plivo webhooks (all signature-checked) ----------

@app.api_route("/plivo/answer", methods=["GET", "POST"])
async def plivo_answer(data: dict = Depends(verify_plivo_request)):
    """Set this as the Answer URL of your Plivo application. Every store number points here."""
    settings = get_settings()
    to_number = normalize_number(data.get("To", ""))
    from_number = normalize_number(data.get("From", ""))

    async with sessionmaker()() as s:
        row = await s.scalar(
            select(PhoneNumber).where(PhoneNumber.number == to_number).options(selectinload(PhoneNumber.tenant))
        )
        recent = 0
        if row and from_number:
            recent = await s.scalar(
                select(func.count()).select_from(CallLog).where(
                    CallLog.tenant_id == row.tenant_id, CallLog.from_number == from_number,
                    CallLog.started_at > _utcnow() - timedelta(hours=1),
                )
            )
    if not row:
        logger.warning(f"call to unassigned number {to_number}")
        return _xml(message_xml("Sorry, this number is not in service."))
    tenant: Tenant = row.tenant
    if tenant.status != "live":
        return _xml(message_xml(f"Sorry, {tenant.name} is not taking calls right now. Please try again later."))
    if settings.max_calls_per_caller_per_hour and recent >= settings.max_calls_per_caller_per_hour:
        logger.warning(f"{from_number} called {tenant.name} {recent} times in an hour; not starting the AI")
        return _xml(message_xml(f"Sorry, {tenant.name} cannot take more calls from this number right now. "
                                "Please try again later."))

    logger.info(f"call {data.get('CallUUID')} from {from_number} -> {tenant.name} ({tenant.engine})")
    return _xml(stream_xml(tenant.id, from_number))


@app.api_route("/plivo/dial/{tenant_id}", methods=["GET", "POST"])
async def plivo_dial(tenant_id: str, _data: dict = Depends(verify_plivo_request)):
    """XML for transfers: dials the store's own configured transfer number."""
    tenant = await _tenant(tenant_id)
    if not tenant or not tenant.transfer_number:
        return _xml(message_xml("Sorry, no one is available right now. Please call back later."))
    return _xml(dial_xml(normalize_number(tenant.transfer_number), tenant.id))


@app.api_route("/plivo/dial-status/{tenant_id}", methods=["GET", "POST"])
async def plivo_dial_status(tenant_id: str, data: dict = Depends(verify_plivo_request)):
    """Plivo calls this when the transfer ends. If staff never picked up, save a callback for them."""
    status = (data.get("DialStatus") or "").lower()
    tenant = await _tenant(tenant_id)
    if status == "completed" or not tenant:
        return _xml('<?xml version="1.0" encoding="UTF-8"?>\n<Response><Hangup/></Response>')
    caller = normalize_number(data.get("From", ""))
    logger.info(f"transfer for {tenant.name} not answered ({status}); saving callback for {caller}")
    async with sessionmaker()() as s:
        s.add(Message(tenant_id=tenant.id, call_uuid=data.get("CallUUID", ""), caller_name="",
                      callback_number=caller,
                      message=f"Caller asked for a person but the transfer was not answered ({status}). Call back."))
        await s.commit()
    return _xml(message_xml(SORRY_NO_ANSWER.get(tenant.language, SORRY_NO_ANSWER["hinglish"])))


@app.api_route("/plivo/fallback/{tenant_id}", methods=["GET", "POST"])
async def plivo_fallback(tenant_id: str, _data: dict = Depends(verify_plivo_request)):
    """Played by Plivo (not our AI) when the AI pipeline fails mid-call."""
    tenant = await _tenant(tenant_id)
    lang = tenant.language if tenant else "hinglish"
    return _xml(message_xml(SORRY_TECHNICAL.get(lang, SORRY_TECHNICAL["hinglish"])))


@app.api_route("/plivo/hangup", methods=["GET", "POST"])
async def plivo_hangup(data: dict = Depends(verify_plivo_request)):
    """Optional Hangup URL (useful for billing/usage metering later)."""
    logger.info(f"hangup {data.get('CallUUID')} duration={data.get('Duration')}")
    return {"ok": True}


@app.websocket("/ws/plivo/{tenant_id}/{from_number}")
async def plivo_stream(websocket: WebSocket, tenant_id: str, from_number: str, token: str = ""):
    # The token was signed into the URL we gave Plivo in /plivo/answer; without it, anyone could open
    # an AI call (and spend Sarvam credit) just by knowing a store id.
    if not valid_stream_token(tenant_id, from_number, token):
        logger.warning(f"rejected unsigned stream for tenant {tenant_id}")
        await websocket.close(code=4401)
        return
    # Imported lazily so the API can run (e.g. in tests) without loading audio models.
    from app.agent.session import run_call

    await websocket.accept()
    await run_call(websocket, tenant_id, "" if from_number == "unknown" else from_number)


# ---------- browser test calls (no phone line needed) ----------

TEST_PAGE = Path(__file__).parent / "static" / "test.html"


@app.get("/test", include_in_schema=False)
async def test_page():
    """Talk to a store's receptionist from the laptop mic. Works for draft stores too."""
    return FileResponse(TEST_PAGE)


@app.websocket("/ws/test/{tenant_id}")
async def browser_stream(websocket: WebSocket, tenant_id: str, key: str = ""):
    # Browsers cannot set headers on websockets, so the admin key comes as ?key=
    if not hmac.compare_digest(key, get_settings().admin_api_key):
        await websocket.close(code=4401)
        return
    from app.agent.session import run_browser_call

    await websocket.accept()
    await run_browser_call(websocket, tenant_id)
