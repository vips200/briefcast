"""App settings, loaded from environment variables (and a local .env file).

We use pydantic-settings so every setting has a type and a default in one place.
Anything in .env overrides the defaults below; real environment variables
override .env.
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Required for any Gemini call. Empty by default so the app can still
    # start (e.g. for /health) before you've added a key.
    gemini_api_key: str = ""

    # Model names live in config so we can swap them without touching code.
    # Current stable models per https://ai.google.dev/gemini-api/docs/models (Oct 2026).
    # gemini-3.8-flash is the recommended upgrade, but it was overloaded on
    # 2026-10-27 (requests hung), so we default to 3.6 until it settles down.
    script_model: str = "gemini-3.6-flash"
    # Used automatically if script_model is overloaded or its daily quota is
    # used up. Each model has its own free-tier quota.
    script_fallback_model: str = "gemini-3.5-flash-lite"
    tts_model: str = "gemini-3.8-flash-tts"
    # Used automatically if tts_model is overloaded (busy errors or timeouts).
    # Set it to the same value as tts_model to turn fallback off.
    tts_fallback_model: str = "gemini-3.8-flash-lite-tts"

    # Prebuilt Gemini voices for each host. Full list:
    # https://ai.google.dev/gemini-api/docs/speech-generation#voices
    # Puck ("Upbeat") suits curious, energetic Host A; Kore ("Firm") suits
    # skeptical Host B, and the two sound clearly different.
    host_a_voice: str = "Puck"
    host_b_voice: str = "Kore"

    # Hard cap on one whole run (load sources + script + audio), in seconds.
    # A normal 3-minute briefing takes about 1.5 minutes end to end.
    run_time_limit_seconds: int = 300

    # Where generated mp3s go, and where the SQLite database file lives.
    output_dir: Path = Path("output")
    database_path: Path = Path("data/briefcast.db")


# A single shared instance. Import it with: from briefcast.config import settings
settings = Settings()
