"""Voice catalog shown in the onboarding voice picker.

Engine/provider rules:
  * realtime  -> provider must be "openai" (speech-to-speech model voices)
  * cascaded  -> provider is "elevenlabs" (any voice ID, incl. cloned voices) or "sarvam" (Indian voices)
"""

from dataclasses import asdict, dataclass

ENGINE_PROVIDERS: dict[str, set[str]] = {
    "realtime": {"openai"},
    "cascaded": {"elevenlabs", "sarvam"},
}

LANGUAGES = {"english", "hindi", "hinglish"}


@dataclass(frozen=True)
class Voice:
    provider: str
    voice_id: str
    name: str
    gender: str
    tier: str  # standard | premium
    languages: tuple[str, ...]
    description: str = ""


CATALOG: list[Voice] = [
    # Standard tier: OpenAI realtime voices (multilingual; test Hindi/Hinglish quality per voice)
    Voice("openai", "marin", "Marin", "female", "standard", ("english", "hindi", "hinglish"), "Warm, natural"),
    Voice("openai", "cedar", "Cedar", "male", "standard", ("english", "hindi", "hinglish"), "Calm, natural"),
    Voice("openai", "coral", "Coral", "female", "standard", ("english", "hindi", "hinglish"), "Bright, friendly"),
    Voice("openai", "sage", "Sage", "female", "standard", ("english", "hindi", "hinglish"), "Soft, measured"),
    Voice("openai", "ash", "Ash", "male", "standard", ("english", "hindi", "hinglish"), "Clear, confident"),
    Voice("openai", "verse", "Verse", "male", "standard", ("english", "hindi", "hinglish"), "Expressive"),
    # Premium tier: Sarvam (Indian voices, strong Hindi/Hinglish), bulbul:v3 speakers
    Voice("sarvam", "priya", "Priya", "female", "premium", ("hindi", "hinglish", "english"), "Indian, friendly"),
    Voice("sarvam", "ritu", "Ritu", "female", "premium", ("hindi", "hinglish", "english"), "Indian, professional"),
    Voice("sarvam", "kavya", "Kavya", "female", "premium", ("hindi", "hinglish", "english"), "Indian, young"),
    Voice("sarvam", "shubh", "Shubh", "male", "premium", ("hindi", "hinglish", "english"), "Indian, neutral"),
    Voice("sarvam", "rahul", "Rahul", "male", "premium", ("hindi", "hinglish", "english"), "Indian, warm"),
    Voice("sarvam", "aditya", "Aditya", "male", "premium", ("hindi", "hinglish", "english"), "Indian, confident"),
    # Premium tier: ElevenLabs. Stores can also paste any voice ID from their ElevenLabs library or a cloned voice.
    Voice("elevenlabs", "custom", "Custom / cloned voice", "any", "premium", ("english", "hindi", "hinglish"),
          "Paste any ElevenLabs voice ID"),
]


def list_voices(language: str | None = None, tier: str | None = None) -> list[dict]:
    voices = CATALOG
    if language:
        voices = [v for v in voices if language in v.languages]
    if tier:
        voices = [v for v in voices if v.tier == tier]
    return [asdict(v) for v in voices]


def validate_voice(engine: str, provider: str, voice_id: str) -> None:
    if engine not in ENGINE_PROVIDERS:
        raise ValueError(f"engine must be one of {sorted(ENGINE_PROVIDERS)}")
    if provider not in ENGINE_PROVIDERS[engine]:
        raise ValueError(
            f"voice provider '{provider}' is not available with the '{engine}' engine "
            f"(allowed: {sorted(ENGINE_PROVIDERS[engine])})"
        )
    if not voice_id:
        raise ValueError("voice_id is required")
    if provider == "elevenlabs":
        if voice_id == "custom":
            raise ValueError("paste a real ElevenLabs voice ID instead of 'custom'")
        return  # any ElevenLabs voice ID (library or cloned) is allowed
    known = {v.voice_id for v in CATALOG if v.provider == provider}
    if voice_id not in known:
        raise ValueError(f"unknown {provider} voice '{voice_id}' (choose from {sorted(known)})")
