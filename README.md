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

## Add your feed to your podcast app

Every briefing you make through the hosted API (see [DEPLOY.md](DEPLOY.md))
also lands in your own private podcast feed, so it shows up on your phone
like any other show.

1. Get your feed links (they're tied to your API key):

   ```bash
   curl -H "Authorization: Bearer $KEY" https://YOUR-SERVICE.run.app/v1/feed
   ```

   This returns `feed_url` and `setup_url`. The easiest way: open
   **`setup_url` on your iPhone** and tap **Add to Apple Podcasts**. The page
   also has a button that copies the feed link for other apps.

2. Or add `feed_url` to your app yourself as a show "by URL":
   - **Apple Podcasts** (iPhone): *Library* tab → *•••* (top right) → *Follow a Show by URL...*
   - **Overcast**: *+* (top right) → *Add URL*
   - **Pocket Casts**: *Search* → paste the URL into the search box

New episodes appear the next time the app refreshes the feed (usually within
the hour; pull down to refresh sooner).

**Keep the URL secret.** Anyone who has it can listen, without needing your
API key. The feed is marked so Apple won't list it publicly. If the URL leaks,
replace it; the old one stops working at once, and your episodes move to the
new one:

```bash
curl -X POST -H "Authorization: Bearer $KEY" https://YOUR-SERVICE.run.app/v1/feed/rotate
```

Then add the new URL to your app and remove the old show.

To give the feed your own name (up to 60 characters; the default is
"My Briefcast"):

```bash
curl -X PATCH -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"title": "My Morning Briefing"}' https://YOUR-SERVICE.run.app/v1/feed
```

Each episode's show notes include its summary, 3-5 key points, and links to
the web pages it was made from.


## MCP server

The hosted service's public client is in
[packages/briefcast-mcp](packages/briefcast-mcp). What follows is the full
server, run from this folder.

Briefcast includes an MCP server, so an AI agent can make briefings itself. It
has two tools:

- `create_briefing`: any text or URLs to an mp3 (`two_host` or `agent_recap` mode, 1-15 minutes)
- `recap_agent_run`: "turn what you just did into an audio recap"

Both return the title, a 2-3 sentence summary, the duration, and the absolute
path of the mp3 (saved in `output/`).

From Claude Code, briefings are named after the project you're working in
(its GitHub repo name, or else its folder name): the hosts say it in the first
sentence, the title starts with "project — ", and podcast show notes list it.
Ask for a different name with the tools' optional `project` argument, e.g.
"make an audio recap, project name Billing".

To have agent briefings show up in your podcast feed too, point the MCP server
at your hosted API by adding two lines to `.env`: `REMOTE_API_URL` (your
service URL) and `REMOTE_API_KEY` (your Briefcast API key). The briefing is
then made in the cloud, a copy of the mp3 is still saved here, and the result
also includes `feed_url`. The tools never read local files: the agent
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
