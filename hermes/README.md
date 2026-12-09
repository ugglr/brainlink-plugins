# Brainlink memory provider for Hermes Agent

Loads your Brainlink binding rules and resume point into every Hermes session through Hermes's own lifecycle, so memory does not depend on the model choosing to call a tool.

## Install

    hermes plugins install ugglr/brainlink-plugins/hermes
    hermes memory setup brainlink

Setup asks for an API key (stored in `.env` as `BRAINLINK_API_KEY`), a working domain (`BRAINLINK_DOMAIN`) and the MCP URL (`BRAINLINK_URL`, default: the hosted Brainlink). It sets `memory.provider: brainlink`, turns off Hermes's built-in memory (`memory.memory_enabled` and `memory.user_profile_enabled` false), and points `skills.create_dir` at `<hermes_home>/skills-brainlink`. A re-run prompts again with the current values as defaults, then makes one `get_started` call to check them (it saves even if that fails, in case you are offline).

## What it does

- At session start it makes one `get_started` call (5 s timeout) and puts the result in the system prompt: your rules first (labelled binding), then the resume point, threads and the rest. Over 12,000 bytes, whole trailing sections are dropped and named in one closing line.
- A new or resumed session refetches. A failed refetch keeps the previous text.
- Cron runs get the same text.
- Failures never raise. The prompt gets one line instead: key rejected, Brainlink unreachable (call `get_started` yourself, do not treat memory as empty), or the error Brainlink returned. A missing key or domain keeps the provider inactive (`hermes memory status` says which).

Brainlink's tools (search, save and the rest) come from its MCP server, which this plugin does not replace. Add it to `mcp_servers` as usual.

## What it does not do

- Subagents get no rules. Hermes runs them without a memory provider, so there is no hook to inject into.
- No per-turn recall, no fact extraction, no OAuth (a static key only).
- Skill sync is not built yet.

## Tests

    cd hermes && python3 -m unittest discover -s tests

Stdlib only, against an in-process fake server.
