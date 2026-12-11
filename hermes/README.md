# Brainlink memory provider for Hermes Agent

Loads your Brainlink binding rules and resume point into every Hermes session through Hermes's own lifecycle, so memory does not depend on the model choosing to call a tool.

## Install

    hermes plugins install ugglr/brainlink-plugins/hermes
    hermes memory setup brainlink

Setup asks for an API key (stored in `.env` as `BRAINLINK_API_KEY`), a working domain (`BRAINLINK_DOMAIN`) and the MCP URL (`BRAINLINK_URL`, default: the hosted Brainlink). It sets `memory.provider: brainlink`, turns off Hermes's built-in memory (`memory.memory_enabled` and `memory.user_profile_enabled` false), and points `skills.create_dir` at `<hermes_home>/skills-brainlink`. A re-run prompts again with the current values as defaults, then makes one `get_started` call to check them (it saves anyway only if Brainlink is unreachable, in case you are offline; a rejected key or unknown domain changes nothing).

## What it does

- At session start it makes one `get_started` call (5 s timeout) and puts the result in the system prompt: your rules first (labelled binding), then the inbox count and its hint, then the proposed rules awaiting the user's confirmation with their hint and total, then the resume point, threads and the rest. Over 12,000 bytes, whole trailing sections are dropped and named in one closing line.
- A new or resumed session refetches. A failed refetch keeps the previous text.
- Cron runs get the same text.
- Failures never raise. The prompt gets one line instead: key rejected, Brainlink unreachable (call `get_started` yourself, do not treat memory as empty), or the error Brainlink returned. A missing key or domain keeps the provider inactive (`hermes memory status` says which).

Brainlink's tools (search, save and the rest) come from its MCP server, which this plugin does not replace. Add it to `mcp_servers` as usual.

## Skill sync

What syncs: every `SKILL.md` under `<hermes_home>/skills-brainlink` (setup points `skills.create_dir` there, so skills Hermes creates land in it) becomes a skill page in your working domain. Slug = the skill name, body = the whole file. Pages it creates carry the property `hermesSync`. Only the primary agent syncs (not cron, subagents or flushes), on a background thread after `get_started` and again at session end, within about 10 seconds. It never deletes on either side.

- Changed only here: the page is updated. Changed only in Brainlink: the file is rewritten. Changed in both: the file wins and the page history keeps the other edit (one notice).
- A page of yours with the `hermesSync` mark and no local file (a fresh machine) is downloaded to `skills-brainlink/brainlink/<slug>/SKILL.md`. A teammate's page is never downloaded, pulled, updated or adopted, even if marked: the server must say the page is yours (`mine: true`, sent only on your own pages). Skill sync needs a Brainlink server that sends `mine` on page reads.
- A local skill whose page already exists and is yours (for example after losing the state file) is adopted: same content, nothing is written; different content, the file wins.
- Skill sync needs a Brainlink server with page ownership (#891). An older server answers a page create without `updatedAt`, so each session the sync creates at most one page, stops with the notice "this Brainlink server is too old for skill sync" and leaves the skills it created as collisions. Nothing is lost: after the server is upgraded, the next sync adopts those pages.
- The slug is Brainlink's own normalization of the skill name (a name with no letters or digits falls back to the directory name; if that is empty too, the skill is skipped with a notice).
- A synced skill whose page stops being yours (your page was deleted and a teammate reused the slug) is detached with one notice; nothing is touched.
- A slug held by a page that is not yours, or of another kind, is skipped with one notice, and decided again every run, so it starts syncing once the blocker is gone.
- A read-only key stops the sync with one notice and does not retry until the key changes. A rejected key stops it with one notice.
- Renaming a skill is a delete plus a create: the old page detaches and the new name gets a new page.

State is `<hermes_home>/brainlink-skills.json`, one section per Brainlink URL and domain, so changing the domain starts fresh there and leaves the old records alone. Each skill has a mode: `synced`, `detached` or `collision`. Detached means the skill was deleted on one side: it is no longer synced and nothing was deleted anywhere. To re-attach it, delete its entry from the state file. Two processes on one profile (a gateway and a TUI) are safe: the file is locked while read and written (`brainlink-skills.lock`), and only one sync runs at a time (a second one skips and the next start catches up). Notices are kept in the same file and shown at the next prompt build or session start.

## What it does not do

- Subagents get no rules. Hermes runs them without a memory provider, so there is no hook to inject into.
- No per-turn recall, no fact extraction, no OAuth (a static key only).
- Shared skills are not files: they stay in the `get_started` view and are read with `get_page`.

## Tests

    cd hermes && python3 -m unittest discover -s tests

Stdlib only, against an in-process fake server.
