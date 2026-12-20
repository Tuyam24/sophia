"""Builds both engines with dummy keys to check the Pipecat wiring (no network calls)."""

import pytest

from app.agent.engines import build_engine
from app.agent.prompt import TenantContext, build_system_prompt
from app.agent.session import extract_transcript
from app.agent.tools import CallState, tools_schema
from app.config import Settings


def tenant(**kw) -> TenantContext:
    base = dict(
        id="t1", name="Sharma Electronics", business_type="electronics store", description="Phones and laptops",
        address="MG Road", timezone="Asia/Kolkata", hours={"mon-sat": "10-9"}, language="hinglish", greeting="",
        persona_instructions="", engine="realtime", voice_provider="openai", voice_id="marin", voice_speed=1.0,
        transfer_number=None, enabled_tools=["take_message", "book_appointment", "transfer_to_human", "end_call"],
        knowledge=[("Do you repair phones?", "Yes, same day.")],
    )
    base.update(kw)
    return TenantContext(**base)


SETTINGS = Settings(openai_api_key="x", deepgram_api_key="x", elevenlabs_api_key="x", sarvam_api_key="x",
                    database_url="sqlite+aiosqlite://")


def test_prompt_contains_store_facts():
    p = build_system_prompt(tenant())
    assert "Sharma Electronics" in p and "Do you repair phones?" in p and "Hinglish" in p
    assert "transfer_to_human" not in p  # no transfer number -> not offered


def test_transfer_tool_needs_number():
    names = [f.name for f in tools_schema(CallState(tenant(), "c", "1")).standard_tools]
    assert "transfer_to_human" not in names
    names = [f.name for f in tools_schema(CallState(tenant(transfer_number="+919000000000"), "c", "1")).standard_tools]
    assert "transfer_to_human" in names


@pytest.mark.parametrize("kw,expect_stt,expect_tts", [
    (dict(engine="realtime"), None, None),
    (dict(engine="cascaded", voice_provider="sarvam", voice_id="priya"), "SarvamSTTService", "SarvamTTSService"),
    (dict(engine="cascaded", voice_provider="elevenlabs", voice_id="abc", language="english"),
     "DeepgramSTTService", "ElevenLabsTTSService"),
])
def test_engine_builds(kw, expect_stt, expect_tts):
    parts = build_engine(CallState(tenant(**kw), "call-1", "919800000000"), SETTINGS)
    assert (type(parts.stt).__name__ if parts.stt else None) == expect_stt
    assert (type(parts.tts).__name__ if parts.tts else None) == expect_tts
    assert parts.context.tools  # tools attached to the shared context


def test_cascaded_llm_provider():
    t = tenant(engine="cascaded", voice_provider="sarvam", voice_id="priya")
    parts = build_engine(CallState(t, "c", "1"), SETTINGS)
    assert type(parts.llm).__name__ == "SarvamLLMService"
    parts = build_engine(CallState(t, "c", "1"), SETTINGS.model_copy(update={"llm_provider": "openai"}))
    assert type(parts.llm).__name__ == "OpenAILLMService"


def test_sarvam_only_english_uses_sarvam_stt():
    t = tenant(engine="cascaded", voice_provider="sarvam", voice_id="priya", language="english")
    parts = build_engine(CallState(t, "c", "1"), SETTINGS.model_copy(update={"deepgram_api_key": ""}))
    assert type(parts.stt).__name__ == "SarvamSTTService"


def test_extract_transcript():
    msgs = [
        {"role": "system", "content": "x"},
        {"role": "user", "content": "Store kab tak open hai?"},
        {"role": "assistant", "content": [{"type": "text", "text": "Raat 9 baje tak."}]},
        {"role": "assistant", "tool_calls": []},
    ]
    assert extract_transcript(msgs) == [
        {"role": "user", "text": "Store kab tak open hai?"},
        {"role": "assistant", "text": "Raat 9 baje tak."},
    ]


async def test_browser_serializer_round_trip():
    import json

    from pipecat.frames.frames import InputAudioRawFrame, InterruptionFrame, OutputAudioRawFrame
    from pipecat.processors.frame_processor import FrameProcessorSetup

    from app.telephony.browser import BrowserAudioSerializer

    ser = BrowserAudioSerializer()
    await ser.setup(FrameProcessorSetup(clock=None, task_manager=None, pipeline_worker=None, audio_in_sample_rate=16000,
                                        audio_out_sample_rate=24000))
    frame = await ser.deserialize(b"\x00\x01" * 320)
    assert isinstance(frame, InputAudioRawFrame) and frame.sample_rate == 16000
    assert await ser.deserialize("not audio") is None
    out = await ser.serialize(OutputAudioRawFrame(audio=b"\x00\x01" * 480, sample_rate=24000, num_channels=1))
    assert isinstance(out, bytes) and len(out) > 0
    assert json.loads(await ser.serialize(InterruptionFrame())) == {"type": "clear"}
