from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Core
    database_url: str = "postgresql+asyncpg://receptionist:receptionist@localhost:5432/receptionist"
    public_base_url: str = "https://your-ngrok-domain.ngrok-free.app"  # where Plivo can reach us
    admin_api_key: str = "change-me"  # simple API key for the onboarding API (replace with real auth)

    # Telephony
    plivo_auth_id: str = ""
    plivo_auth_token: str = ""
    verify_plivo_signature: bool = True  # reject /plivo/* webhooks without a valid X-Plivo-Signature-V3
    transfer_ring_seconds: int = 25  # how long staff's phone rings before the caller gets a fallback
    max_calls_per_caller_per_hour: int = 10  # stops one number (spam/robocall) from running up costs

    # AI providers
    openai_api_key: str = ""
    openai_realtime_model: str = "gpt-realtime-2.1"
    openai_llm_model: str = "gpt-4.1-mini"
    # LLM behind the cascaded engine: "sarvam" (no OpenAI key needed) or "openai"
    llm_provider: str = "sarvam"
    sarvam_llm_model: str = "sarvam-105b-conversations"  # sarvam-105b reasons first: ~1-2 s slower per reply
    deepgram_api_key: str = ""
    elevenlabs_api_key: str = ""
    sarvam_api_key: str = ""

    # Turn taking (cascaded engine). Silence before the caller counts as "stopped talking";
    # the smart-turn model then decides if they finished. If it thinks they did not, wait at
    # most smart_turn_stop_secs (Pipecat's default of 3 s felt like the bot froze).
    vad_stop_secs: float = 0.5  # 0.2 cut callers off at commas; 0.5 measured ~1.05 s replies, no cut-offs
    smart_turn_stop_secs: float = 1.0

    # Call limits
    max_call_seconds: int = 600  # the caller is told to wrap up 45 s before this
    user_idle_secs: float = 8.0  # silence after the bot speaks before it asks "are you there?"

    # Privacy: call logs (transcripts) older than this are deleted. 0 keeps them forever.
    call_log_retention_days: int = 90


@lru_cache
def get_settings() -> Settings:
    return Settings()
