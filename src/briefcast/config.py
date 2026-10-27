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
    tts_model: str = "gemini-3.8-flash-tts"

    # Where generated mp3s go, and where the SQLite database file lives.
    output_dir: Path = Path("output")
    database_path: Path = Path("data/briefcast.db")


# A single shared instance. Import it with: from briefcast.config import settings
settings = Settings()
