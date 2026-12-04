# Briefcast

An API that turns text, URLs, or agent logs into a short podcast-style audio
briefing (mp3) that cites its sources: two hosts talking (default) or one
narrator (`voices=1`).

**Status:** Stages 1–5 done: script writing (`script.py`), audio (`audio.py`),
input loading from text/files/URLs plus an agent-log recap mode (`sources.py`),
a FastAPI job API with SQLite storage (`main.py`, `jobs.py`, `db.py`), and an
MCP server for AI agents (`mcp_server.py`). Stage 6a (prepared, not deployed):
SSRF guard (`safe_http.py`), API size and rate limits, Dockerfile, and
`DEPLOY.md` for Google Cloud Run (deployed in us-east1, live at
https://briefcast.dev through a Cloud Run domain mapping, DEPLOY.md step 8). Stage 7: a private
podcast feed per API key (`feed.py`). Landing page at `/` with a sample
episode and an email waitlist. Free early access: self-serve sign-up (`signup.py`), 10 free episodes per
key. Billing (`billing.py`, Stripe, built in test mode, not deployed yet) is
off (`BILLING_ENABLED`). The public MCP client is `packages/briefcast-mcp`
(not on PyPI yet). Self-hosted mode (`SELF_HOSTED=true`, see below) runs the
same server for one person with their own Gemini key. Going public under
AGPL-3.0 is planned but not done (no LICENSE file yet).

## How it will work (planned pipeline)

1. **Ingest** ✅: accept raw text, files, URLs (fetched and reduced to readable text), or agent logs.
2. **Script** ✅: Gemini writes a short two-host dialogue, with each claim tied to a source.
3. **Audio** ✅: Gemini multi-speaker TTS voices both hosts (chunked if the script is long).
4. **Cleanup** ✅: ffmpeg trims silence, normalizes loudness and encodes the result to mp3.
5. **Store** ✅: SQLite records each briefing job (request, status, script, audio path).

## Gemini models and API

- Text: `gemini-3.6-flash` (default for now, see below), falling back
  automatically to `gemini-3.5-flash-lite`.
- TTS: `gemini-3.8-flash-tts`, falling back automatically to
  `gemini-3.8-flash-lite-tts`. Multi-speaker, up to 2 prebuilt
  voices per request, returns 24 kHz mono 16-bit WAV (base64 in
  `interaction.output_audio.data`).
- Defaults live in `config.py` and can be overridden in `.env`. Checked against
  https://ai.google.dev/gemini-api/docs/models and `/speech-generation` in Oct 2026.
- We use the SDK's newer `client.interactions.create(...)` API (what Google's docs
  now show), not `generate_content`. Structured JSON output goes through
  `response_format={"type": "text", "mime_type": "application/json", "schema": ...}`,
  and the reply text is in `interaction.output_text`.
- **Free-tier quotas are small**: about 20 requests per day per model (e.g.
  `gemini-3.6-flash`). Each `briefcast audio` run uses 1 script request plus
  1 TTS request per chunk. When a quota runs out, Google answers 429 with a
  `retry-after` of hours.

## Retries, timeouts, and the time limit (`gemini.py`)

Every Gemini call goes through these helpers. **Don't call the SDK without them.**

- `get_client()` switches off the SDK's own hidden retries for error responses
  (`HttpRetryOptions(attempts=1, http_status_codes=[599])`). Without this, the SDK
  obeys `retry-after` with no upper limit. On 2026-10-27 it slept 8.5 hours inside
  one call after the daily quota ran out, so a run hung for over an hour.
  `attempts=1` is the SDK's minimum (0 is bumped to 1); it still retries a
  dropped connection once.
- `with_retries` retries 429/500/503 **and dropped connections** (the SDK's
  `APIConnectionError`/`APITimeoutError`, httpx transport errors, Python's
  `ConnectionError`/`TimeoutError`, also when wrapped as `__cause__`) with
  backoff (2s, 4s, 8s), or Google's `retry-after` if longer, but only up to
  `MAX_RETRY_WAIT` (30s). A longer `retry-after` raises `QuotaExceeded`
  immediately. Errors with a real status (400, 401, 403...) are never retried.
- **Timeouts get only one retry** (`TIMEOUT_RETRIES`), then go to fallback. Other
  drops and busy errors get the full 4 tries; the two are counted separately.
- `with_fallback(models, call)` moves to the next model when one is still busy
  or dropping connections after retries, or out of quota. Both script and TTS use it.
- Each request has a 90s timeout (`REQUEST_TIMEOUT`). Real calls take about
  30-60s. A model that hangs every time costs at most 90 + 2 + 90 = 182s,
  leaving the fallback model about two minutes of the run limit.
- `run_with_time_limit` caps a whole CLI run at `RUN_TIME_LIMIT_SECONDS` (300s).
  It runs the work in a daemon thread and stops waiting at the deadline, which is
  the only reliable way to escape a call stuck inside a library. A normal 3-minute
  briefing takes about 45-90s.
- The CLI prints progress with elapsed seconds to stderr, so you can see which
  step is slow. Don't pipe runs through `tail` (it hides progress until the end).
- **Token usage**: `with_fallback` logs every successful call's tokens
  (`Gemini call <model>: N input, N output, N thinking tokens`, from
  `interaction.usage`) to the `briefcast.gemini` logger: model name and
  numbers only, never text or keys. Output does *not* include thinking (a
  real reply: 7 + 1 + 149 thinking = 157 total), and both are billed at the
  output price. Wrap a run in `with track_usage() as calls:` (thread-local,
  since a run lives in one thread) to collect them; `usage_summary(calls)`
  gives totals per model. The API logs `Job <id> Gemini usage: ...` when a
  job finishes, the MCP server `Briefing Gemini usage: ...`, and
  `briefcast audio` prints a `Gemini usage:` progress line. On Cloud Run,
  find them with `gcloud run services logs read briefcast --region us-east1
  | grep "Gemini usage"`.
- **Never enable DEBUG logging for the SDK**: it logs full request headers,
  including the API key.
- `gemini-3.8-flash` is the docs-recommended text model and the planned upgrade,
  but on 2026-10-27 it was overloaded (even tiny requests timed out) while
  `gemini-3.6-flash` answered in seconds. So 3.6 is the default. To try 3.8, set
  `SCRIPT_MODEL=gemini-3.8-flash` in `.env`.

## Script format (Stage 1)

`write_script(sources, minutes=5, mode="two_host", focus=None, project=None,
voices=2)` returns:

```json
{"title": "...",
 "summary": "2-3 sentences on what the episode covers",
 "key_points": ["3-5 one-sentence takeaways, for show notes"],
 "needs_you": "One thing needs you: the login test failed.",
 "turns": [{"speaker": "Host A", "text": "..."}],
 "citations": [{"claim": "...", "source_index": 1}]}
```

- `source_index` is **1-based** (Source 1 = `sources[0]`), matching how the
  prompt labels sources and how the hosts say them out loud.
- Host A is curious and energetic; Host B is skeptical and detail-oriented. They
  disagree and interrupt each other (an interrupted turn ends with `--`).
- Target length is 150 spoken words per minute.
- Every episode ends with a sign-off: a one-sentence takeaway, then a brief
  goodbye ("That's your Briefcast."), no new facts. Two voices: the last two
  turns, under 25 words. In `agent_recap` the takeaway is the "what needs
  you" line (below) and the limit is 40 words.
- Modes (`script.MODES`): `two_host` (general briefing) and `agent_recap`.
  `script.system_instruction(mode, voices)` builds the prompt from parts: an
  intro per mode and voice count, `TWO_VOICE_STYLE` or `ONE_VOICE_STYLE`,
  `ACCURACY_RULES` (accuracy, citations, write for the ear), and the ending.
  `SYSTEM_INSTRUCTIONS[mode]` is the two-voice one.
- **Voices** (`script.VOICES`): 2 (default) = Host A and Host B; 1 = one
  narrator who plainly explains it, no back-and-forth. One-voice scripts use
  `NarratorScript` (every turn's speaker is `"Narrator"`, sent to Gemini as an
  `enum`). `DEFAULT_VOICES` (1 or 2) is used when a request doesn't say.
- **What needs you** (`agent_recap` only, rule `NEEDS_YOU`): the episode ends
  on one sentence you can act on from a phone: "One thing needs you: ..."
  (up to three things), or "Nothing needs you right now." Gemini copies it to
  `needs_you`; `ensure_needs_you` puts it in the last turn if the ending never
  says "needs you". It's `""` for `two_host`. It's shown first in show notes,
  returned by both MCP servers, and printed by the CLI.
- `agent_recap` treats sources as an AI agent's run log. Host A walks through
  what the agent did and Host B is the skeptical reviewer. The episode covers the
  goal, the steps, what worked, what failed, and ends on what needs a human's
  attention. Code, commands, stack traces and paths are paraphrased, never read out.

## Web API (Stage 4)

`uv run briefcast serve` starts it at http://127.0.0.1:8000 (add `--reload`
while editing code; it's off by default because a reload marks running jobs failed).

- `POST /v1/briefings` with `{inputs, mode, minutes (1-15), focus?, webhook_url?,
  project?, voices? (1|2)}` stores a queued job and returns **202** `{id, status: "queued"}` at
  once. `project` (max 200 chars, tidied and cut to 60 by `script.clean_project`)
  is passed to `write_script`; GET returns it too. A missing `voices` is
  stored as `DEFAULT_VOICES` (2 unless changed), and GET returns it.
- `GET /v1/briefings/{id}` returns status (`queued`/`running`/`done`/`failed`),
  title, script, `duration_seconds`, `error`, and `audio_url` when done.
- `GET /files/{id}.mp3` serves the audio. `GET /health` returns `{"ok": true}`.
- **Auth**: every `/v1` and `/files` route needs `Authorization: Bearer <key>`,
  with keys from `BRIEFCAST_API_KEYS` (comma separated) or from `POST /signup`
  (looked up by hash in `api_keys`). No keys at all = everyone gets 401. Callers only see their own jobs (others' ids give 404). The DB
  stores a sha256 of the token (`owner`), never the token.
- **Inputs are text or URLs only**: the API calls `load_sources(...,
  allow_files=False)`, so a path like `.env` is treated as text, never read.
- **Idempotency**: an `Idempotency-Key` header is unique per caller (a SQLite
  UNIQUE constraint). A repeat returns the existing job with **200** instead of
  paying Gemini again.
- **Queue** (`jobs.py`): one worker thread runs one job at a time, under the
  same `RUN_TIME_LIMIT_SECONDS` cap and model fallback as the CLI. mp3s go to
  `output/<job id>.mp3`.
- **Restart**: at startup, jobs left `running` are marked `failed` (not rerun,
  since they may have spent credits) and `queued` jobs are queued again.
- **Webhooks**: when a job ends, its JSON is POSTed to `webhook_url` in a
  separate thread (10s timeout, one retry, failures only logged). Webhooks go
  through `safe_http` too and don't follow redirects.
- **Limits** (Stage 6a): inputs + focus over `MAX_INPUT_CHARS` (100k) get
  **413**; the same cap is checked again after URLs are fetched (the job
  fails). Each API key may create `RATE_LIMIT_PER_HOUR` (10, 0 = off) jobs per
  rolling hour, counted from the jobs table; over that is **429** with
  `Retry-After`. Idempotent repeats are answered before the rate check.
- `audio_url` is built from `PUBLIC_BASE_URL` (trailing slash ignored).
- Logging: only the `briefcast` logger is set to INFO. Never set the root
  logger or the SDK to DEBUG, and never log tokens or webhook URLs.
- Tests fake `jobs.write_script` and `jobs.render_audio` and point the DB and
  output folder at `tmp_path`.

## Podcast feed (Stage 7, `feed.py`)

- `GET /v1/feed` (bearer) returns `{feed_url, setup_url, title}`;
  `PATCH /v1/feed {"title"}` renames the feed (control/invisible chars
  dropped, spaces squeezed, 1-60 chars, else 422; default "My Briefcast");
  `GET /v1/feed/setup` returns `{setup_url}`; `POST /v1/feed/rotate`
  returns a new URL and the old one starts giving 404.
- `GET|HEAD /feed/{token}/setup`: phone page with an "Add to Apple Podcasts"
  button (`podcast://host/path`, https feeds only) and a copy-link button.
  Same 404 and rate limit as the feed; sent with no-store, no-referrer,
  noindex and a strict CSP, since its URL holds the token.
- Feed token = HMAC-SHA256(API key, `briefcast-feed:<generation>`), base64url,
  43 chars. It can't be reversed into the API key. Per-key settings live in
  `output/feeds/<owner>.json`: `generation` (rotations so far, absent = 0)
  and `title`, so both survive restarts. Lookups try every configured key
  with `compare_digest`.
- Channel: `itunes:author` "Briefcast", and `itunes:owner` (name Briefcast,
  email `CONTACT_EMAIL`, which the fetch User-Agent also uses).
- `GET|HEAD /feed/{token}.xml`: RSS 2.0 + iTunes tags, newest 100 episodes,
  `itunes:block` Yes. `GET|HEAD /feed/{token}/{job_id}.mp3` needs no header;
  Starlette's FileResponse does Range (206). Job ids must be 32 hex chars and
  belong to the token's owner. `/static/cover.png` (1400x1400) is public;
  regenerate it with `uv run --with pillow python scripts/make_cover.py`.
- When a job finishes, `jobs.py` writes `output/<job id>.episode.json` (id,
  owner, title, project, summary, key_points, sources [{url, title}],
  duration_seconds, created_at, size). Show notes (`feed.show_notes_html`:
  "Project: X" line if set, summary, key points, linked sources, all
  HTML-escaped) go in `<description>` and
  `<content:encoded>`. Key points come from the script's own `key_points`
  (same Gemini call), else its citation claims (`script.key_points_of`).
  Source links come from the "Web page:" header (`sources.source_link`).
  Episodes saved before show notes existed just show their summary. The feed is
  built only from these files (cached in memory once read), never SQLite,
  so it survives Cloud Run restarts. They store the owner (sha256 of the
  API key), not a feed-token hash, so rotating keeps the episodes.
- Unknown tokens give 404, never 401. Rate limit: `FEED_RATE_LIMIT_PER_MINUTE`
  (120) per owner, in memory, plus one shared allowance for unknown tokens.
- Feed tokens are secrets: a filter on `uvicorn.access` (`main._HideFeedTokens`)
  replaces them with `[token]`. Cloud Run's own request logs still record
  full URLs (in your project only).
- Briefings made before Stage 7, or by the CLI, have no episode file and
  aren't in the feed.

## Landing page and waitlist

- `GET|HEAD /` serves `static/index.html` (one file, inline CSS and JS, no
  external requests) with a strict CSP and a 5-minute public cache.
- `GET|HEAD /static/sample.mp3` is a public sample episode, made by Briefcast
  from `samples/agent_run.log` (a made-up run). Never put a real feed URL,
  feed token or private episode on this page (a test checks for feed links).
  The sample is allowed in git by a `!` line in `.gitignore`.
- `GET|HEAD /static/demo.mp4` and `/static/demo-poster.jpg`: the "Hear a real
  episode" video under the hero (16 MB, public, Range works). The poster is
  a frame of the video, taken with ffmpeg at 60s.
- The page's main form posts to `/signup` (see below); the waitlist is now
  the smaller "keep me posted" form under it.
- `POST /waitlist` takes a normal form post (`email`, plus a hidden `website`
  honeypot), parsed with `parse_qs` so we don't need python-multipart. With
  `Accept: application/json` it answers JSON (the page's script), otherwise a
  small thank-you page. Emails are lowercased and stored in the `waitlist`
  table (`INSERT OR IGNORE`, same answer for repeats). New signups are capped
  at `WAITLIST_LIMIT_PER_HOUR` (100) for everyone together. Emails are never
  logged. Read them with
  `sqlite3 data/briefcast.db "SELECT * FROM waitlist"` (on Cloud Run the
  database lives in Litestream's backup).

## Self-serve sign-up (`signup.py`)

- `POST /signup` (form post like `/waitlist`, same honeypot) makes a key
  (`bc_` + 32 random bytes) and returns it once, with `setup_command` and
  `setup_url`. JSON for the page's script, a small no-store page otherwise.
  The key itself is never stored or logged.
- `api_keys` table: `owner` (sha256 of the key, so jobs, billing and feeds
  work unchanged), `email`, `email_key` (lowercased, no +tag, no Gmail dots;
  UNIQUE, one key per inbox), `feed_token_hash`, `created_at`, `revoked_at`.
  A repeat email gets 409. Keys can't be shown again.
- Limits: `SIGNUP_LIMIT_PER_IP_PER_DAY` (3, in memory, so no IPs are stored;
  the last `X-Forwarded-For` entry, IPv6 per /64), `SIGNUP_LIMIT_PER_HOUR`
  (30, everyone, from the database), `SIGNUPS_OPEN=false` stops new keys.
- Free keys also get: `FREE_MAX_MINUTES` (5, else 422) and
  `DAILY_EPISODE_LIMIT` (50 jobs per rolling 24h from all non-exempt keys,
  failed jobs included; over that free keys get 429; 0 = off).
- `POST /v1/admin/keys/revoke {email}` (exempt keys only, others get 404)
  revokes a key and frees the email. Also the fix for a lost key: they sign
  up again and get a new feed and a new count of 10.
- Emails to contact: `SELECT email FROM api_keys UNION SELECT email FROM
  waitlist`. Nothing sends email automatically.
- Tests are in `test_signup.py`.

## Public MCP client (`packages/briefcast-mcp`)

A separate small package (httpx + mcp only, its own `pyproject.toml` and
tests) so the server code stays private. Install line:
`claude mcp add briefcast --scope user --env BRIEFCAST_API_KEY=... -- uvx
briefcast-mcp`. Optional `BRIEFCAST_VOICES=1|2` sets its default; `voices`
is sent only when the tool argument or that setting gives one. Never suggest `--scope project`: that commits the key.
It posts to `BRIEFCAST_API_URL` (default https://briefcast.dev), polls for up
to 15 minutes, then returns `status: "still_working"` so agents don't retry
and spend a second episode. It saves no files. Project names work as in
`mcp_server.py`. Run its tests with
`uv run --directory packages/briefcast-mcp pytest`.

## Self-hosted mode (`SELF_HOSTED=true`)

For someone running Briefcast for themselves with their own `GEMINI_API_KEY`
and keys in `BRIEFCAST_API_KEYS`. False (the default) is briefcast.dev,
unchanged.

- Routes with `dependencies=[HostedOnly]` answer 404: `/privacy`, `/terms`,
  the sample mp3 and demo video, `/waitlist`, `/signup`, `/v1/billing/*`,
  `/stripe/webhook`, `/billing/*`. `/` is a short plain page
  (`SELF_HOSTED_PAGE`), not the briefcast.dev landing page.
- `billing.account_view` treats every key as `unlimited`, so
  `FREE_EPISODES`, `FREE_MAX_MINUTES` and `DAILY_EPISODE_LIMIT` don't apply.
  `RATE_LIMIT_PER_HOUR` still does (it protects your quota; 0 = off).
- Startup logs `Mode: self-hosted` and warns (names only) if
  `GEMINI_API_KEY` or `BRIEFCAST_API_KEYS` is empty, or `CONTACT_EMAIL` is
  still `config.DEFAULT_CONTACT_EMAIL`.
- `briefcast serve --host 0.0.0.0 --port N` makes it reachable from a phone.
- Episodes saved locally: the CLI, or the MCP server without `REMOTE_API_URL`.
- Tests: `tests/test_self_hosted.py`.

## Privacy, terms and retention

- `GET|HEAD /privacy` and `/terms` serve `static/privacy.html` and `terms.html`
  (the landing page's CSP and cache). They describe what the code really does:
  when storage, logging, sharing or free limits change, update them too.
- `jobs.delete_old_inputs` runs at startup and every 6 hours. After
  `INPUT_RETENTION_DAYS` (30, 0 = off) it blanks `inputs`, `focus` and
  `webhook_url` in the `request` of done and failed jobs (`db.delete_old_inputs`,
  with `secure_delete`). Audio, scripts, show notes and job records stay.
  The policy promises 30 days, and a test ties the two together.
- `POST /v1/admin/users/delete {email}` or `{key_hash}` (exempt keys only,
  others get 404; `signup.delete_user`) is how privacy requests are done. It
  turns off the key, drops queued jobs, then deletes the mp3s, episode files,
  feed settings, then the rows in `jobs`, `accounts`, `api_keys` and
  `waitlist`. Rerunning it finishes a partial delete. 409 if an episode is
  running (try again) or for an exempt or `BRIEFCAST_API_KEYS` key. It can't
  be undone. Someone deleted can sign up again and gets 10 new episodes.
- Run by Terry Rossi (sole proprietor), for US users, under Florida law: both
  pages say so.
- **Every email to users or the waitlist must end with this unsubscribe line**
  (nothing sends email automatically yet, so this is for hand-sent ones and
  any future sender): "Don't want these emails? Reply 'unsubscribe' or write
  to hello@briefcast.dev and we'll take you off the list." Marketing emails
  also need a postal address (CAN-SPAM).

## Billing (`billing.py`, Stripe)

**Off during free early access**: with `BILLING_ENABLED` false (the default)
the 402 uses the friendly early-access message and `/v1/billing/checkout`
answers 503, even if Stripe settings are present. `mcp_server.py` passes that
402 message on when checkout fails. The rest of this section is what happens
once it's on.

- A user is an API key, known only by its hash (`owner`), so self-serve
  sign-up can hand out keys later without touching billing.
- **Limit**: `POST /v1/briefings` answers **402** once a free owner has
  `FREE_EPISODES` (10, 0 = off) episodes: `db.episode_count` counts done,
  queued and running jobs (not failed). Checked after the idempotency
  repeat and before the rate limit. `BILLING_EXEMPT_KEYS` = sha256 hashes
  of unlimited keys (the owner's own).
- **Paid** = subscription status `active`, `trialing` or `past_due` (grace
  while Stripe retries a failed card). State lives in the `accounts` table
  (owner, Stripe customer, subscription, status); no row = free.
- `GET /v1/account` (plan, episodes used/left), `POST /v1/billing/checkout`
  (Stripe Checkout in subscription mode, `client_reference_id` and
  subscription metadata = owner hash, never the key), `POST
  /v1/billing/portal` (Customer Portal; 404 before subscribing),
  `GET /billing/success` and `/billing/cancelled` pages.
- **Webhook** `POST /stripe/webhook` (no bearer): the `Stripe-Signature`
  is checked against `STRIPE_WEBHOOK_SECRET` on the raw body (400 if bad).
  Handles `checkout.session.completed`, `customer.subscription.*`,
  `invoice.paid`, `invoice.payment_failed`. It always re-fetches the
  subscription from Stripe (events arrive out of order), ignores an old
  subscription ending while a newer one is paid, and stores handled event
  ids in `stripe_events` only after success (so a 500 lets Stripe retry).
- Settings: `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` (secrets: `.env`
  locally, Secret Manager on Cloud Run), `STRIPE_PRICE_ID`. Test vs live =
  only these values. Startup logs `Stripe mode: test|live|off` (from the
  key prefix). Never log keys; Stripe errors are logged by type only.
- MCP remote mode: a 402 makes the tool fetch `/v1/billing/checkout` with
  its own key and return "Subscribe ... ($7/month): <link>".
- Tests (`test_billing.py`) fake `billing._create_checkout_session`,
  `_create_portal_session` and `_get_subscription`, and sign webhook
  payloads themselves. `test_api.py` sets `free_episodes` to 0.

## MCP server (Stage 5)

`uv run briefcast mcp` runs an MCP server over stdio (`mcp_server.py`), built on
the official `mcp` SDK. In mcp 2.x, FastMCP is called `MCPServer`
(`mcp.server.mcpserver`). Setup for Claude Code / desktop / Cursor is in README.md.

- Tools: `create_briefing(inputs, mode="agent_recap", minutes=3, focus=None,
  project=None, voices=None)` and `recap_agent_run(log_text, focus=None,
  project=None, voices=None)` (agent_recap, 3 minutes). `voices` 1 or 2; the
  description tells agents to pick 1 when the user asks for "one voice".
  Both return `{title, summary, needs_you, voices, duration_seconds,
  mp3_path, project}` (absolute path in `output/`, with the script JSON next to it).
- **Project names**: Claude Code sets `CLAUDE_PROJECT_DIR` (and `CLAUDECODE=1`)
  for the MCP servers it starts, even with `uv run --directory`; we read it as
  `settings.claude_project_dir`. `detect_project`: the tool's `project`
  argument, else that folder's git `origin` repo name, else its git top folder
  name, else the folder name; no `CLAUDE_PROJECT_DIR` = no project. MCP
  "roots" aren't used (deprecated in the 2026-07-28 spec). Then
  `script.apply_project` makes the title `"<project> — <title>"` and, if the
  first sentence doesn't name it, prepends "Today we're talking about X."
  (the prompt asks Gemini to say it first anyway). Remote mode sends
  `project` to the API. Tests set `claude_project_dir` to "" (they may run
  inside Claude Code).
- `summary` comes from the script itself (`Script.summary`, written by Gemini in
  the same call). If it's empty, the first citation claims are used instead
  (`script.summary_of`).
- Same rules as the API: `allow_files=False`, minutes 1-15 (in the tool schema),
  same `run_with_time_limit` cap and model fallback.
- Progress: `render_audio(..., on_chunk=...)` feeds `ctx.report_progress`
  (loading, script written, audio chunk X of Y, done). MCP requires progress
  values to keep rising.
- Every failure is raised as a `ToolError` with a friendly message
  (`_friendly_error`), with the Gemini key and API keys redacted.
- **Remote mode** (Stage 7): with `REMOTE_API_URL` and `REMOTE_API_KEY` set,
  the tools POST to the hosted API instead of running locally, poll every 5s,
  download `/files/{id}.mp3` (never `audio_url`, so the key only goes to
  REMOTE_API_URL), and return `feed_url` too. Without them `feed_url` is null.
  Tests fake the API with `mcp_server._remote_transport` (an httpx.MockTransport).
- stdout is the protocol channel. Our output goes to stderr, and the SDK also
  points fd 1 at stderr while it runs. The `briefcast` logger is INFO with
  `propagate=False` (otherwise the SDK's root handler prints each line twice);
  the server's own log level is WARNING. Never DEBUG.
- Tests use an in-process `mcp.Client(mcp_server.mcp)` and fake
  `mcp_server.write_script` / `mcp_server.render_audio`. One test launches
  `briefcast mcp` over real stdio to check stdout stays clean.

## Sources (Stage 3)

`load_sources(inputs)` turns a mix of inputs into a list of source strings:

- **URL** (`http://` or `https://`): fetched with httpx (20s timeout, an honest
  `Briefcast/0.1 (...; contact: ...)` User-Agent per Wikipedia's policy, follows redirects). For HTML, trafilatura extracts the main text and
  drops nav/ads/footers/comments. Plain-text and JSON responses are used as-is.
  Each source starts with a `Web page: <title> (<url>)` line so hosts can name it.
- **SSRF guard** (`safe_http.py`, used by URL fetches and webhooks): only
  http/https; the host is resolved and refused if *any* IP isn't public
  (`ipaddress.is_global`: blocks loopback, private, link-local/metadata,
  CGNAT, fc00::/7, IPv4-mapped IPv6...). The request then connects to the
  checked IP (Host header + TLS SNI keep the real name), so DNS rebinding
  can't swap the address. Redirects are followed by hand, max 5, each hop
  checked. This applies to the CLI and MCP server too.
- `load_sources(..., max_total_chars=N)` fails if all sources together are
  longer than N after fetching (the API passes `MAX_INPUT_CHARS`).
- **File**: `.txt`, `.md`, `.json`, `.log`. `.txt`/`.md` can hold several
  sources split by a line containing only `---`; `.log` and `.json` never split
  (JSON gets re-indented).
- **Anything else** is plain text. A single word ending in an extension that
  isn't an existing file (e.g. `notes_typo.txt`) is an error, not text.
- Each source is capped at 40,000 characters (`MAX_CHARS_PER_SOURCE`, ~10k
  tokens). Longer ones keep the first quarter and last three quarters, since
  logs end with the result.
- Tests fake HTTP by replacing `sources._http_get`. `test_safe_http.py`
  fakes DNS (`safe_http._resolve`) and HTTP (`safe_http._transport` set to an
  `httpx.MockTransport`).

## Audio (Stage 2)

`render_audio(script, out_path, on_chunk=None)` returns `{"path": str, "duration_seconds": float}`.

- Voices: Host A = `Puck` (upbeat), Host B = `Kore` (firm). Change them with
  `HOST_A_VOICE` / `HOST_B_VOICE` in `.env`. A narrator script (all turns
  `"Narrator"`, see `audio.is_one_voice`) is read by `NARRATOR_VOICE`
  (`Charon`, "informative"): plain text items with no speaker tags and
  `speech_config: [{"voice": ...}]`, the SDK's single-voice form. Not yet
  checked against the live API (the local key was rejected on 2026-12-04).
- Turns are grouped into chunks of at most 450 words (`MAX_WORDS_PER_CHUNK`),
  split only between turns. Google doesn't publish a TTS length limit, so this
  is a conservative guess. Each chunk is one TTS request, and the WAVs are joined
  with Python's `wave` module.
- ffmpeg: trim leading/trailing silence below -50 dB (keeping 0.15s), apply
  `loudnorm` at -16 LUFS, then encode a 44.1 kHz mono VBR mp3. One-pass loudnorm
  lands close to the target, not exactly on it (measured -16.8 LUFS).
- After loudnorm, `apad` adds 0.6s of silence at the end (`END_PAD`) so the
  goodbye doesn't feel cut off.
- TTS speaks a bit faster than 150 wpm: a 3-minute script (~430 words) came
  out at about 2:30.
- `briefcast audio` writes `output/<input-name>-<timestamp>.mp3`, plus a `.json`
  file with the script and citations.

## Stack

- Python 3.11, managed with **uv** (dependencies, virtualenv, running commands)
- **FastAPI** + **uvicorn** for the HTTP API
- **google-genai** SDK for Gemini script writing and multi-speaker TTS
- **mcp** (official MCP Python SDK, 2.x) for the agent-facing MCP server
- **stripe** (official Python SDK) for subscriptions and webhook signatures
- **ffmpeg** (system binary, not a Python package) for audio cleanup
- **SQLite** (Python's built-in `sqlite3`) for storage
- **pydantic-settings** for typed config from `.env`
- **httpx** for fetching URLs (also used by FastAPI's TestClient), **trafilatura**
  for extracting readable text from web pages
- Dev: **pytest** for tests, **ruff** for lint/format

## Folder layout

```
briefcast/
├── CLAUDE.md            # this file: project guide, keep it updated
├── README.md            # short intro + MCP setup for Claude / Cursor
├── DEPLOY.md            # step-by-step Google Cloud Run deploy (gcloud, Secret Manager)
├── Dockerfile           # API image: Python 3.11 slim + ffmpeg + Litestream, listens on $PORT
├── start.sh             # container start command (Litestream + uvicorn on Cloud Run)
├── litestream.yml       # Litestream: back up SQLite to the Cloud Storage bucket
├── .dockerignore        # keeps .env, output/, data/, .git, tests out of the image
├── .gcloudignore        # keeps .env etc. from being uploaded by `gcloud run deploy`
├── pyproject.toml       # dependencies and tool config (edit deps via `uv add`)
├── uv.lock              # exact pinned versions, commit it
├── .python-version      # tells uv to use Python 3.11
├── .env.example         # template for .env (copy it, add your key)
├── src/briefcast/
│   ├── __init__.py      # package version
│   ├── config.py        # Settings class, reads .env
│   ├── cli.py           # `briefcast` command (serve, script, audio)
│   ├── db.py            # SQLite job storage for the API
│   ├── gemini.py        # shared Gemini client, retries, timeout, model fallback
│   ├── jobs.py          # background worker queue, webhooks
│   ├── main.py          # FastAPI app: endpoints and bearer auth
│   ├── mcp_server.py    # Stage 5: MCP server (stdio) for AI agents
│   ├── safe_http.py     # HTTP that refuses private/local addresses (SSRF guard)
│   ├── feed.py          # Stage 7: private podcast feed (tokens, episodes, RSS)
│   ├── billing.py       # Stripe: free episode limit, checkout, webhook
│   ├── signup.py        # self-serve API keys: email -> key, limits
│   ├── static/cover.png # podcast cover art (1400x1400)
│   ├── static/index.html # the landing page at /
│   ├── static/privacy.html, terms.html # the legal pages
│   ├── static/sample.mp3 # public sample episode for the landing page
│   ├── static/demo.mp4  # public demo video for the landing page (+ demo-poster.jpg)
│   ├── script.py        # Stage 1: sources -> two-host script via Gemini
│   ├── audio.py         # Stage 2: script -> mp3 via Gemini TTS + ffmpeg
│   └── sources.py       # Stage 3: text / files / URLs -> source texts
├── packages/briefcast-mcp/ # the public MCP client, published separately to PyPI
├── scripts/make_cover.py # draws static/cover.png (run with --with pillow)
├── samples/             # example inputs for trying things out
│   ├── heat_pumps.txt   # two articles, split by ---
│   └── agent_run.log    # a coding agent's run log, for --mode agent_recap
├── tests/               # offline tests (they never call Gemini)
├── output/              # generated mp3s + script JSON (gitignored, created at runtime)
└── data/                # SQLite database file (gitignored, created at runtime)
```

We use the `src/` layout so tests import the installed package rather than
whatever happens to be in the current folder. This catches packaging mistakes early.

## Setup

```bash
brew install uv ffmpeg   # one-time, macOS
uv sync                  # creates .venv and installs everything from uv.lock
cp .env.example .env     # then put your GEMINI_API_KEY in .env
```

## Running

```bash
uv run briefcast serve                                # API server at http://127.0.0.1:8000
uv run briefcast serve --host 0.0.0.0 --port 8000     # reachable from other devices (self-hosting)
uv run briefcast mcp                                  # MCP server over stdio (for agents)
uv run briefcast script samples/heat_pumps.txt --minutes 3   # print a script
uv run briefcast script FILE --focus "costs" --json  # optional angle, raw JSON output
uv run briefcast audio samples/heat_pumps.txt --minutes 3    # script + mp3 into output/
uv run briefcast audio https://example.com/a notes.md "some text" --minutes 3  # mix inputs
uv run briefcast audio samples/agent_run.log --mode agent_recap --minutes 3
uv run briefcast audio samples/agent_run.log --mode agent_recap --voices 1   # one narrator
uv run pytest            # run tests
uv run ruff check .      # lint
uv run ruff format .     # auto-format
```

Interactive API docs (generated by FastAPI) are at http://127.0.0.1:8000/docs.

## Hosting (Stage 6a)

See DEPLOY.md. Key facts: the container runs `start.sh`, which starts
`uvicorn briefcast.main:app --host 0.0.0.0 --port $PORT` (one process, since
the queue is in memory). Cloud Run must use `--max-instances=1` and
`--no-cpu-throttling` (jobs run after the 202 response). Secrets come only
from env vars, filled from Secret Manager. Cloud Run's disk is in memory and
is wiped on restart, so:

- mp3s and episode files go to the bucket `briefcast-audio-<project>`,
  mounted at `/mnt/output` (`OUTPUT_DIR`).
- SQLite stays on local disk (`/app/data/briefcast.db`) and **Litestream**
  (0.5.17, copied into the image) streams every change to
  `gs://<bucket>/litestream/briefcast.db` and restores it when a fresh
  container starts (`litestream.yml`, `restore-if-db-not-exists`). On Cloud
  Run (`K_SERVICE` set) `start.sh` runs uvicorn under
  `litestream replicate -exec`, and gets the project id from the metadata
  server (or `LITESTREAM_BUCKET`); anywhere else it runs uvicorn alone.
- `db.init()` puts the database in WAL mode, which Litestream needs.
- Never put SQLite itself on the bucket mount. Avoid deploying while a job
  is running: old and new containers overlap for a moment and both would
  write to the backup.

`script` and `audio` take one or more inputs (files, URLs, or quoted text) and
`--mode two_host|agent_recap`. Output files are named after the first input
(a URL uses its domain).

## Conventions

- Keep it simple and readable. Prefer plain functions and the standard library
  over extra dependencies and abstractions.
- Add a short comment wherever a choice isn't obvious (the project owner is a
  beginner-intermediate builder).
- All settings go through `briefcast.config.settings`. Never read `os.environ` directly.
- Add dependencies with `uv add <pkg>` (or `uv add --dev <pkg>`), not pip.
- Secrets live only in `.env`, which is gitignored. Never print or log the API key.
- Tests must not call Gemini. Test prompt building and validation offline, and
  fake `audio.synthesize_chunk` with generated WAVs. Tests may run local ffmpeg.
- Tests must not hit the network: fake `sources._http_get`.
- Keep this file updated when the stack, layout, or run commands change.
