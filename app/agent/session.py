"""Runs one call: load tenant -> build engine -> run Pipecat pipeline -> save call log.

A call comes from Plivo (a real phone line) or from the /test page in a browser.
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone

from fastapi import WebSocket
from loguru import logger
from pipecat.frames.frames import EndFrame, LLMMessagesAppendFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.workers.runner import WorkerRunner
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.agent.engines import build_engine
from app.agent.prompt import TenantContext, default_greeting
from app.agent.tools import CallState
from app.config import get_settings
from app.db import sessionmaker
from app.models import CallLog, Message, Tenant
from app.telephony.browser import BrowserAudioSerializer
from app.telephony.plivo import ReceptionistPlivoSerializer, play_fallback, transfer_call


async def load_tenant(tenant_id: str) -> TenantContext | None:
    async with sessionmaker()() as s:
        t = await s.scalar(select(Tenant).where(Tenant.id == tenant_id).options(selectinload(Tenant.knowledge)))
        return TenantContext.from_model(t) if t else None


def extract_transcript(messages: list) -> list[dict]:
    """Turn LLMContext messages into a simple [{role, text}] transcript for the dashboard."""
    out = []
    for m in messages:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        if isinstance(content, str) and content.strip():
            out.append({"role": m["role"], "text": content.strip()})
    return out


async def run_call(websocket: WebSocket, tenant_id: str, from_number: str) -> None:
    """A real phone call streamed by Plivo."""
    settings = get_settings()
    tenant = await load_tenant(tenant_id)
    if not tenant:
        logger.warning(f"websocket for unknown tenant {tenant_id}")
        await websocket.close()
        return

    # Plivo's first messages carry the stream/call IDs the serializer needs.
    transport_type, call_data = await parse_telephony_websocket(websocket)
    if transport_type != "plivo":
        logger.warning(f"expected plivo stream, got {transport_type}")
        await websocket.close()
        return
    call_uuid = call_data["call_id"] or ""

    state = CallState(tenant=tenant, call_uuid=call_uuid, from_number=from_number)

    async def _transfer() -> bool:
        await asyncio.sleep(1.5)  # let "connecting you now" finish playing before the stream is cut
        return await transfer_call(call_uuid, tenant.id)

    state.transfer = _transfer

    async def _on_failure(_error: str) -> None:
        # Plivo speaks the sorry message itself, so it works even with every AI service down.
        state.fallback_played = await play_fallback(call_uuid, tenant.id)

    state.on_failure = _on_failure

    serializer = ReceptionistPlivoSerializer(
        stream_id=call_data["stream_id"],
        call_id=call_uuid,
        auth_id=settings.plivo_auth_id,
        auth_token=settings.plivo_auth_token,  # lets the serializer hang up on EndFrame
        state=state,
    )
    await _run_pipeline(websocket, serializer, state)


async def run_browser_call(websocket: WebSocket, tenant_id: str) -> None:
    """A test call from the /test page: same engine, prompt and tools, no phone line."""
    tenant = await load_tenant(tenant_id)
    if not tenant:
        await websocket.close(code=4404)
        return
    state = CallState(tenant=tenant, call_uuid=f"browser-{uuid.uuid4().hex[:12]}", from_number="browser-test")

    async def _no_transfer() -> bool:
        logger.info(f"[{state.call_uuid}] transfer requested (not possible in a browser test)")
        return False

    state.transfer = _no_transfer

    async def _on_failure(error: str) -> None:
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": _friendly_error(error)}))
        except Exception:
            pass

    state.on_failure = _on_failure
    await _run_pipeline(websocket, BrowserAudioSerializer(), state)


async def _run_pipeline(websocket: WebSocket, serializer, state: CallState) -> None:
    settings = get_settings()
    tenant = state.tenant
    call_uuid = state.call_uuid
    from_number = state.from_number

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
            session_timeout=settings.max_call_seconds,
        ),
    )

    engine = build_engine(state, settings)
    processors = [transport.input()]
    if engine.stt:
        processors.append(engine.stt)
    processors += [engine.aggregators.user(), engine.llm]
    if engine.tts:
        processors.append(engine.tts)
    processors += [transport.output(), engine.aggregators.assistant()]

    worker = PipelineWorker(Pipeline(processors), params=engine.pipeline_params, idle_timeout_secs=60)

    started = datetime.now(timezone.utc)
    async with sessionmaker()() as s:
        log = CallLog(tenant_id=tenant.id, call_uuid=call_uuid, from_number=from_number,
                      engine=tenant.engine, started_at=started)
        s.add(log)
        await s.commit()
        log_id = log.id

    @transport.event_handler("on_client_connected")
    async def on_connected(_transport, _client):
        greeting = default_greeting(tenant)
        if engine.tts:
            # Cascaded: speak the greeting straight away (it is still added to the context).
            # Going through the LLM first cost ~1-2 s of silence at the start of every call.
            await worker.queue_frame(TTSSpeakFrame(greeting))
            return
        # Realtime: the speech-to-speech model has no separate TTS, so ask it to say the greeting.
        await worker.queue_frame(
            LLMMessagesAppendFrame(
                messages=[{"role": "user", "content": f"[Call connected] Greet the caller with: \"{greeting}\""}],
                run_llm=True,
            )
        )

    async def _note(text: str):
        """Tell the model something happened (shown to it as a bracketed note, hidden from transcripts)."""
        await worker.queue_frame(LLMMessagesAppendFrame(messages=[{"role": "user", "content": text}], run_llm=True))

    @engine.aggregators.user().event_handler("on_user_turn_idle")
    async def on_caller_silent(_aggregator):
        state.silence_prompts += 1
        if state.silence_prompts <= 2:
            await _note("[Caller silent]")
            return
        # Third silence in a row: end politely instead of keeping a paid line open.
        logger.info(f"[{call_uuid}] caller silent, ending call")
        state.events.append({"tool": "silence_hangup"})
        if engine.tts:
            await worker.queue_frames([TTSSpeakFrame(SILENCE_GOODBYE.get(tenant.language, SILENCE_GOODBYE["hinglish"])),
                                       EndFrame()])
        else:
            await _note("[Caller silent] The caller is not responding. Say a short goodbye and use end_call.")

    @engine.aggregators.user().event_handler("on_user_turn_started")
    async def on_caller_spoke(_aggregator, *_args):
        state.silence_prompts = 0

    async def _wrap_up_timer():
        await asyncio.sleep(max(0, settings.max_call_seconds - 45))
        await _note("[Time almost up]")

    end_tasks: list[asyncio.Task] = []

    @worker.event_handler("on_pipeline_error")
    async def on_error(_worker, frame):
        # Only errors that break a service (e.g. Sarvam down, key out of credit) count as a failed call.
        proc = getattr(frame, "processor", None)
        if proc is None or not getattr(proc, "is_usable", True):
            first = not state.errors
            state.errors.append(str(getattr(frame, "error", frame)))
            if first:
                # Pipecat keeps the call open with a broken service, so the caller would sit in silence.
                # End it: the serializer then plays Plivo's own "technical problem" message instead.
                logger.error(f"[{call_uuid}] AI service failed, ending call: {state.errors[0][:200]}")

                async def _fail():
                    state.status = "failed"
                    if state.on_failure:
                        await state.on_failure(state.errors[0])
                    await worker.cancel()

                end_tasks.append(asyncio.create_task(_fail()))

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(_transport, _client):
        state.caller_hung_up = True
        await worker.cancel()

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    status = "completed"
    wrap_up = asyncio.create_task(_wrap_up_timer())
    try:
        await runner.run()
        status = state.status
        if state.errors and status == "completed" and not state.caller_hung_up:
            status = "failed"
    except Exception:
        logger.exception(f"[{call_uuid}] call failed")
        status = "failed"
    finally:
        wrap_up.cancel()
        ended = datetime.now(timezone.utc)
        transcript = [t for t in extract_transcript(engine.context.get_messages())
                      if not t["text"].startswith("[")]  # our bracketed notes to the model
        if status == "failed" and state.from_number and state.from_number != "browser-test":
            # The caller was told the store will call back, so make sure the store knows.
            state.events.append({"tool": "failed"})
            async with sessionmaker()() as s:
                s.add(Message(tenant_id=tenant.id, call_uuid=call_uuid, caller_name="",
                              callback_number=state.from_number,
                              message="Call failed because of a technical problem. Please call this customer back."))
                await s.commit()
        async with sessionmaker()() as s:
            log = await s.get(CallLog, log_id)
            if log:
                log.status = status
                log.ended_at = ended
                log.duration_seconds = int((ended - started).total_seconds())
                log.transcript = transcript
                log.summary = "; ".join(_event_summary(e) for e in state.events)
                await s.commit()
        logger.info(f"[{call_uuid}] call ended: {status}, {len(transcript)} turns")


def _friendly_error(error: str) -> str:
    if "403" in error or "401" in error:
        return "Sarvam rejected the request: check SARVAM_API_KEY in .env and your Sarvam credits."
    if "429" in error:
        return "Sarvam rate limit hit: too many calls at once, or credits used up."
    return error[:200]


def _event_summary(e: dict) -> str:
    tool = e.get("tool")
    if tool == "take_message":
        return f"Message from {e.get('caller_name', 'caller')}: {e.get('message', '')}"
    if tool == "book_appointment":
        return f"Booked {e.get('customer_name', '')} for {e.get('when', '')} (ref {e.get('reference', '')})"
    if tool == "reschedule_appointment":
        return f"Moved booking {e.get('reference', '')} from {e.get('from', '')} to {e.get('to', '')}"
    if tool == "cancel_appointment":
        return f"Cancelled booking {e.get('reference', '')} ({e.get('cancelled', '')})"
    if tool == "transfer_to_human":
        return "Transferred to staff" if e.get("ok") else "Transfer attempted but failed"
    if tool == "silence_hangup":
        return "Caller stayed silent; call ended"
    if tool == "failed":
        return "Technical failure; callback message saved"
    return "Caller hung up / call ended" if tool == "end_call" else str(e)


SILENCE_GOODBYE = {
    "english": "I can't hear you, so I'll end the call now. Please call us again. Goodbye!",
    "hindi": "Aapki awaaz nahi aa rahi, isliye main call band kar rahi hoon. Kripya dobara call kijiye. Dhanyavaad!",
    "hinglish": "Aapki awaaz nahi aa rahi, isliye call end kar rahi hoon. Please dobara call kijiye. Thank you!",
}
