# Briefcast

Turn text, web pages, or an AI agent's run log into a short two-host
podcast-style mp3 that cites its sources. Built on Gemini (script + multi-speaker
TTS) and ffmpeg.

```bash
brew install uv ffmpeg
uv sync
cp .env.example .env   # then add your GEMINI_API_KEY
uv run briefcast audio samples/heat_pumps.txt --minutes 3
```

See [CLAUDE.md](CLAUDE.md) for the full guide (CLI, web API, configuration).
To host the API on Google Cloud Run, follow [DEPLOY.md](DEPLOY.md).

## Use Briefcast from Claude / Cursor

Briefcast includes an MCP server, so an AI agent can make briefings itself. It
has two tools:

- `create_briefing`: any text or URLs to an mp3 (`two_host` or `agent_recap` mode, 1-15 minutes)
- `recap_agent_run`: "turn what you just did into an audio recap"

Both return the title, a 2-3 sentence summary, the duration, and the absolute
path of the mp3 (saved in `output/`). The tools never read local files: the agent
passes text or URLs. Each run takes about 1-2 minutes and uses your Gemini quota.

**Claude Code** (run once, from anywhere; use your own path to this folder):

```bash
claude mcp add briefcast --scope local -- uv run --directory /path/to/briefcast briefcast mcp
```

Use `--scope user` instead to have it in all your projects. Check it with
`claude mcp get briefcast`.

**Claude desktop**: add this to `claude_desktop_config.json` (Settings →
Developer → Edit Config), then restart the app:

```json
{
  "mcpServers": {
    "briefcast": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/briefcast", "briefcast", "mcp"]
    }
  }
}
```

If the app can't find `uv`, use its full path (from `which uv`), e.g.
`/opt/homebrew/bin/uv`.

**Cursor**: put the same `mcpServers` JSON in `~/.cursor/mcp.json` (or
`.cursor/mcp.json` in a project).

`--directory` matters: it makes the server run from this folder, so it finds
your `.env` and writes mp3s to this folder's `output/`.
