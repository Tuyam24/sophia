"""Engine abstraction: one function per engine that returns the AI part of the pipeline.

    realtime : transport.in -> user ctx -> OpenAI Realtime (speech-to-speech) -> transport.out -> assistant ctx
    cascaded : transport.in -> STT -> user ctx -> LLM -> TTS -> transport.out -> assistant ctx
               (Sarvam STT + LLM + TTS by default; see LLM_PROVIDER)

Both engines share the same LLMContext, tools and transcript handling, so the rest of the system
does not care which one a store uses.
"""

from dataclasses import dataclass

from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.pipeline.worker import PipelineParams
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.transcriptions.language import Language
from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from app.agent.prompt import TenantContext, build_system_prompt
from app.agent.tools import CallState, register_tools, tools_schema
from app.config import Settings


@dataclass
class EngineParts:
    stt: object | None
    llm: object
    tts: object | None
    context: LLMContext
    aggregators: LLMContextAggregatorPair
    pipeline_params: PipelineParams


def _language(t: TenantContext) -> Language:
    return Language.EN_IN if t.language == "english" else Language.HI_IN


def build_realtime(state: CallState, settings: Settings) -> EngineParts:
    from pipecat.services.openai.realtime import events
    from pipecat.services.openai.realtime.llm import OpenAIRealtimeLLMService

    t = state.tenant
    prompt = build_system_prompt(t)
    session = events.SessionProperties(
        audio=events.AudioConfiguration(
            input=events.AudioInput(
                # Transcription is only for call logs; the model listens to raw audio.
                transcription=events.InputAudioTranscription(),
                turn_detection=events.SemanticTurnDetection(eagerness="medium"),
            ),
            output=events.AudioOutput(voice=t.voice_id, speed=t.voice_speed),
        ),
    )
    llm = OpenAIRealtimeLLMService(
        api_key=settings.openai_api_key,
        settings=OpenAIRealtimeLLMService.Settings(
            model=settings.openai_realtime_model,
            system_instruction=prompt,
            session_properties=session,
        ),
    )
    register_tools(llm, state)

    context = _context(state)
    aggregators = LLMContextAggregatorPair(
        context, realtime_service_mode=True,
        user_params=LLMUserAggregatorParams(user_idle_timeout=settings.user_idle_secs),
    )
    return EngineParts(
        stt=None, llm=llm, tts=None, context=context, aggregators=aggregators,
        # The Plivo serializer resamples 8 kHz phone audio to/from these rates.
        pipeline_params=PipelineParams(audio_in_sample_rate=24000, audio_out_sample_rate=24000),
    )


def _build_stt(t: TenantContext, settings: Settings):
    # Sarvam handles every language; Deepgram is used for English only when its key is set.
    use_deepgram = t.language == "english" and settings.deepgram_api_key
    if not use_deepgram:
        from pipecat.services.sarvam.stt import SarvamSTTService

        # codemix keeps English words in Latin script inside Hindi speech -> better LLM input for Hinglish
        return SarvamSTTService(
            api_key=settings.sarvam_api_key,
            mode="codemix" if t.language == "hinglish" else "transcribe",
            settings=SarvamSTTService.Settings(language=_language(t)),
        )
    from pipecat.services.deepgram.stt import DeepgramSTTService

    return DeepgramSTTService(
        api_key=settings.deepgram_api_key,
        settings=DeepgramSTTService.Settings(model="nova-3", language=_language(t)),
    )


def _build_tts(t: TenantContext, settings: Settings):
    if t.voice_provider == "sarvam":
        from pipecat.services.sarvam.tts import SarvamTTSService

        return SarvamTTSService(
            api_key=settings.sarvam_api_key,
            settings=SarvamTTSService.Settings(
                model="bulbul:v3", voice=t.voice_id, language=_language(t), pace=t.voice_speed,
                min_buffer_size=30,  # lowest Sarvam accepts; default 50 holds short sentences back
            ),
        )
    if t.voice_provider == "elevenlabs":
        from pipecat.services.elevenlabs.tts import ElevenLabsTTSService

        return ElevenLabsTTSService(
            api_key=settings.elevenlabs_api_key,
            settings=ElevenLabsTTSService.Settings(
                model="eleven_flash_v2_5", voice=t.voice_id, speed=t.voice_speed
            ),
        )
    raise ValueError(f"voice provider '{t.voice_provider}' is not supported by the cascaded engine")


def _build_llm(t: TenantContext, settings: Settings):
    prompt = build_system_prompt(t)
    if settings.llm_provider == "sarvam":
        from pipecat.services.sarvam.llm import SarvamLLMService

        return SarvamLLMService(
            api_key=settings.sarvam_api_key,
            settings=SarvamLLMService.Settings(
                model=settings.sarvam_llm_model, system_instruction=prompt, temperature=0.4
            ),
        )
    if settings.llm_provider == "openai":
        from pipecat.services.openai.llm import OpenAILLMService

        return OpenAILLMService(
            api_key=settings.openai_api_key,
            settings=OpenAILLMService.Settings(
                model=settings.openai_llm_model, system_instruction=prompt, temperature=0.4
            ),
        )
    raise ValueError(f"LLM_PROVIDER must be 'sarvam' or 'openai', not '{settings.llm_provider}'")


def build_cascaded(state: CallState, settings: Settings) -> EngineParts:
    t = state.tenant
    llm = _build_llm(t, settings)
    register_tools(llm, state)

    context = _context(state)
    turn_end = TurnAnalyzerUserTurnStopStrategy(
        turn_analyzer=LocalSmartTurnAnalyzerV3(params=SmartTurnParams(stop_secs=settings.smart_turn_stop_secs))
    )
    aggregators = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=settings.vad_stop_secs)),
            user_turn_strategies=UserTurnStrategies(stop=[turn_end]),
            user_idle_timeout=settings.user_idle_secs,  # fires on_user_turn_idle ("are you there?")
        ),
    )
    return EngineParts(
        stt=_build_stt(t, settings), llm=llm, tts=_build_tts(t, settings),
        context=context, aggregators=aggregators,
        pipeline_params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000),
    )


def _context(state: CallState) -> LLMContext:
    schema = tools_schema(state)
    return LLMContext(tools=schema) if schema else LLMContext()


ENGINES = {"realtime": build_realtime, "cascaded": build_cascaded}


def build_engine(state: CallState, settings: Settings) -> EngineParts:
    try:
        return ENGINES[state.tenant.engine](state, settings)
    except KeyError:
        raise ValueError(f"unknown engine '{state.tenant.engine}'")
