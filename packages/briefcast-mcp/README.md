# briefcast-mcp

Connects Claude Code (or another MCP client) to [Briefcast](https://briefcast.dev),
which turns your agent's work into a short two-host podcast episode in your
private feed.

Get a free early-access key at https://briefcast.dev, then run:

```bash
claude mcp add briefcast --scope user --env BRIEFCAST_API_KEY=YOUR_KEY -- uvx briefcast-mcp
```

Then ask Claude Code to "recap this session as a podcast."

Your text goes to Briefcast, which uses Google's Gemini to write and voice the
episode. See the [Privacy Policy](https://briefcast.dev/privacy) and
[Terms of Service](https://briefcast.dev/terms). Keep your key private, and don't use `--scope project`: that writes
the key into a file that may get committed.
