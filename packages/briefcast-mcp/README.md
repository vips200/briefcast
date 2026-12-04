# briefcast-mcp

Connects Claude Code (or another MCP client) to [Briefcast](https://briefcast.dev),
which turns your agent's work into a short two-host podcast episode in your
private feed.

Get a free early-access key at https://briefcast.dev, then run:

```bash
claude mcp add briefcast --scope user --env BRIEFCAST_API_KEY=YOUR_KEY -- uvx briefcast-mcp
```

Then ask Claude Code to "recap this session as a podcast." Episodes end on
what needs you, e.g. "One thing needs you: the login test failed."

For one narrator instead of two hosts, ask for it ("recap this session as a
podcast, one voice"), or make it your default by adding
`--env BRIEFCAST_VOICES=1` to the command above.

Running your own Briefcast server? Add `--env BRIEFCAST_API_URL=https://your.server`.

Your text goes to Briefcast, which uses Google's Gemini to write and voice the
episode. See the [Privacy Policy](https://briefcast.dev/privacy) and
[Terms of Service](https://briefcast.dev/terms). Keep your key private, and don't use `--scope project`: that writes
the key into a file that may get committed.

## License

This client is licensed under the MIT License. See [LICENSE](LICENSE).
