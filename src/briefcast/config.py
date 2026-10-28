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

    # Bearer tokens allowed to call the API, comma separated. Empty means no
    # one can call /v1 or /files (the API refuses everyone rather than
    # allowing everyone).
    briefcast_api_keys: str = ""

    # The address people use to reach the API, used to build the full
    # audio_url in job JSON (and in webhooks, where there's no incoming
    # request to take the address from). When hosted, set it to the public
    # URL, e.g. https://briefcast-abc123-uc.a.run.app
    public_base_url: str = "http://127.0.0.1:8000"

    # Who runs this Briefcast. Sent in the User-Agent when fetching web pages
    # (Wikipedia's policy asks bots for a contact) and listed as the podcast
    # feed's itunes:owner.
    contact_email: str = "chrisofmel@gmail.com"

    # Abuse limits for the API (the CLI and MCP server run locally and skip them).
    # Most characters one briefing may use: checked on the request's inputs,
    # and again after URLs are fetched (each page can add up to 40,000).
    max_input_chars: int = 100_000
    # Briefings each API key may create per rolling hour. 0 turns it off.
    # Each one costs Gemini requests, so this protects your quota and bill.
    rate_limit_per_hour: int = 10
    # Requests per minute to the private podcast feed and its mp3s, per feed
    # (unknown feed tokens share one allowance). Podcast apps download audio
    # in many small Range requests, so this is generous.
    feed_rate_limit_per_minute: int = 120
    # New waitlist signups accepted per rolling hour, from everyone together
    # (the form is public, so this stops a script from filling the table).
    waitlist_limit_per_hour: int = 100

    # For the MCP server: the hosted Briefcast API and one of its API keys.
    # When both are set, MCP briefings are made by the API (so they show up in
    # your podcast feed) instead of on this machine.
    remote_api_url: str = ""
    remote_api_key: str = ""

    # Set by Claude Code (not by you) for the MCP servers it starts: the folder
    # of the project you're working in. The MCP server names the briefing
    # after that project. Empty when the MCP server runs anywhere else.
    claude_project_dir: str = ""

    @property
    def api_keys(self) -> list[str]:
        """BRIEFCAST_API_KEYS split into a list, ignoring blanks and spaces."""
        return [k.strip() for k in self.briefcast_api_keys.split(",") if k.strip()]


# A single shared instance. Import it with: from briefcast.config import settings
settings = Settings()
