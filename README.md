# Briefcast

Turn text, web pages, or an AI agent's run log into a short podcast-style
mp3 that cites its sources: two hosts talking (the default) or one narrator.
Built on Gemini (script + TTS) and ffmpeg.

```bash
brew install uv ffmpeg
uv sync
cp .env.example .env   # then add your GEMINI_API_KEY
uv run briefcast audio samples/heat_pumps.txt --minutes 3
```

See [CLAUDE.md](CLAUDE.md) for the full guide (CLI, web API, configuration).
To host the API on Google Cloud Run, follow [DEPLOY.md](DEPLOY.md).

## One voice or two

Episodes have two hosts talking by default. For a single narrator who just
explains it plainly, with no back-and-forth:

- CLI: add `--voices 1`
- API: send `"voices": 1` in `POST /v1/briefings`
- MCP: ask in your own words, e.g. "recap this session as a podcast, one voice"
- To make one voice your default, set `DEFAULT_VOICES=1` in `.env` (or
  `BRIEFCAST_VOICES=1` for the `briefcast-mcp` client).

## What needs you

An agent recap (`--mode agent_recap`, or `recap_agent_run` over MCP) goes
through what the agent did, what worked and what broke, and always ends on
one short line you can act on from your phone, such as "One thing needs you:
the login test failed." or "Nothing needs you right now." That line is also
returned as `needs_you` and shown first in the episode's show notes.

## Self-hosting with your own Gemini key

You don't need briefcast.dev: everything runs on your own machine or server,
with your own `GEMINI_API_KEY` (free tier: about 20 requests a day per model).

**Episodes saved locally.** Just use the CLI, or the MCP server below without
`REMOTE_API_URL`. mp3s (and their scripts) go to `output/`.

**Your own private podcast feed.** Run the API yourself in self-hosted mode,
which turns off what only the hosted service needs (sign-up, waitlist,
billing, the free-episode limits, and briefcast.dev's own pages). In `.env`:

```bash
SELF_HOSTED=true
GEMINI_API_KEY=...                  # yours
BRIEFCAST_API_KEYS=...              # make one: python3 -c "import secrets; print(secrets.token_urlsafe(32))"
CONTACT_EMAIL=you@example.com       # sent to websites you fetch, and your feed's owner
PUBLIC_BASE_URL=https://your.server # the address your phone's podcast app will use
```

```bash
uv run briefcast serve --host 0.0.0.0 --port 8000
```

Put it behind HTTPS if it's reachable from the internet (Apple Podcasts'
one-tap setup needs an https feed). Then follow "Add your feed to your
podcast app" below with your own server's address, and point your agents at
it with `REMOTE_API_URL` / `REMOTE_API_KEY` (this repo's MCP server) or
`BRIEFCAST_API_URL` / `BRIEFCAST_API_KEY` (the `briefcast-mcp` client).
The Docker image ([Dockerfile](Dockerfile)) works too: pass the same
settings as environment variables.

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
the web pages it was made from. Agent recaps start with their "what needs
you" line.


## MCP server

The hosted service's public client is in
[packages/briefcast-mcp](packages/briefcast-mcp). What follows is the full
server, run from this folder.

Briefcast includes an MCP server, so an AI agent can make briefings itself. It
has two tools:

- `create_briefing`: any text or URLs to an mp3 (`two_host` or `agent_recap` mode, 1-15 minutes)
- `recap_agent_run`: "turn what you just did into an audio recap"

Both take an optional `voices` (1 = one narrator, 2 = two hosts) and return
the title, a 2-3 sentence summary, the "what needs you" line (recaps), the
duration, and the absolute path of the mp3 (saved in `output/`).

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

## License

Briefcast is licensed under the GNU Affero General Public License v3.0 only
(AGPL-3.0-only). See [LICENSE](LICENSE).

**Trademarks:** the AGPL license covers the code, not the Briefcast name,
logo, or cover art. Those are not licensed under AGPL-3.0.
