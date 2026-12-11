# Brainlink plugin for Claude Code and Codex

Brainlink is one shared memory for your AI clients and teammates. This plugin connects Claude Code and Codex to it.

| | Claude Code | Codex |
|---|---|---|
| Brainlink MCP tools (OAuth sign-in) | yes | yes |
| `brainlink` skill: call `get_started` first, follow workspace skills | yes | yes |
| Hook: nudge to save after shipped work | yes | not yet (Codex plugin hooks are unverified) |
| Hooks: rules at session start, subagent rules, tool triggers | with the `brainlink` CLI (not published yet); without it, one line asking the agent to call `get_started` | not yet |
| Hook: the domain board (which sessions work in this domain, on any machine, and the messages they leave each other) | with the `brainlink` CLI | not yet |
| Lean `worker` subagent (shell, file, web and Brainlink tools only) | yes | no (Claude Code agent definition) |

## Install

Claude Code:

```bash
claude plugin marketplace add ugglr/brainlink-plugins && claude plugin install brainlink@brainlink
```

Then run `/mcp`, select `plugin:brainlink:brainlink` and sign in to Brainlink in the browser.

Codex:

```bash
codex plugin marketplace add ugglr/brainlink-plugins && codex plugin add brainlink@brainlink
codex mcp login brainlink
```

Already connected to Brainlink another way (the claude.ai connector in Claude Code, the ChatGPT connector in Codex)? The plugin's server has the same URL, and in Claude Code it takes the connector's place, so sign in to it once with `/mcp`. To keep your connector instead, drop just the plugin's server and keep its hooks and skill:

- Claude Code, in `~/.claude/settings.json`: `"deniedMcpServers": [{ "serverName": "plugin:brainlink:brainlink" }]` (by name: a `serverUrl` entry would block the connector too).
- Codex, in `~/.codex/config.toml`: a `[mcp_servers.brainlink]` table with the same `url` and `enabled = false`.

No key is stored in the plugin or your config. Tell it which domain a project belongs to with a `.brainlink` file holding the domain slug at the repo root, or `BRAINLINK_DOMAIN`. To set it, run `echo your-domain > .brainlink` in the repo root.

The `brainlink` CLI is not published yet. Until it is, `SessionStart` adds one line asking the agent to call `get_started` itself, and the two hooks that read what the CLI fetched (`SubagentStart` rules, `PreToolUse` triggers) do nothing.

## What it ships

- `.mcp.json`: remote HTTP MCP server at the hosted Brainlink `/mcp/oauth` endpoint.
- `skills/brainlink/SKILL.md`: tells Claude to call `get_started({ domain })` first and follow workspace skills (`/brainlink:brainlink`).
- `agents/worker.md` (Claude Code only): a lean worker subagent (`brainlink:worker`) with shell, file, web and Brainlink tools only. Without the installed skills, sub-agents and other MCP servers, its first call measured 6.7k tokens against 31.3k for `general-purpose` on a machine with many plugins (empty directory, trivial brief), about 24.5k fewer tokens re-read on every call; in a real repo both carry the same extra CLAUDE.md and git context. It reports any tool a task needed that it lacked.
- `hooks/hooks.json` and `scripts/`: hooks that deliver memory through the local `brainlink` CLI when it is installed and logged in. The CLI holds the login; nothing secret is stored in the plugin. Every hook fails open (exit 0) when the CLI is missing, not logged in, slow or failing, so it never blocks a session or a tool call.
  - `SessionStart`: runs `get_started` for the project's domain and adds it as context, passing this session's board label (host/first 8 of the session id, at most 80 characters) as `agent`, so `pickUpHere` tells this session's notes from another live session's; without a working CLI it adds one line asking the agent to call `get_started` itself, with that label. The domain is `BRAINLINK_DOMAIN`, else the first line of the nearest `.brainlink` file at or above the working directory, up to the repo root or your home folder; with neither, it adds one conditional line: call `get_started` without a domain for the map, propose a slug, and write it to `.brainlink` only after the user confirms. An empty `.brainlink` means no domain and silences it; a non-slug one gets a one-line warning. When the CLI says on stderr that its build is older than its source, a one-line warning is added after the entry, since a hook drops stderr otherwise; the line is the hook's own, with the rebuild command for the checkout the CLI sits in when that is a plain path, and no stderr text is passed on. Over the 9,500-byte hook limit it keeps whole items in priority order: the domain's rules, then yours, then the inbox count and its hint (`inbox`, `inboxHint`, which carries the key-notice security alert), then the proposed rules the user has yet to confirm (`proposedRulesHint`, `proposedRules`, `proposedRulesTotal`, kept or cut together: listing them marks them shown, so cutting them would leave the user never asked), then the resume point (`pickUpHere`), open threads, projects, the people map, checkpoints, skills, `fromSubagents` (what subagents saved under a `brief` handoff), the last write, the guidance and the rest. Each rule is a plain line: its text, then a `basis` mark when the user did not say it, its `scope` and when it expires, if set. No slug, which saved 518 to 1,166 bytes a session across nine domains measured on 2026-12-03; `search({ tags: ['always-on'] })` names the rules when one needs editing. A rule or section that does not fit is left out whole, never cut; checkpoints and skills first fall back to their slugs, and the people map to its `howToKeep` instruction and subject names, and a last line names the sections left out (and, if rules were left out, says how many and to call `get_started` now). A cloned repo's `.brainlink` chooses which domain loads, so treat that file like any other repo config. On `startup` (not `resume`, `compact`, `clear`, or an SDK run) with a domain set, it also reads the tail of Claude Code's local prompt history (`history.jsonl`) and appends the last 3 asks you typed in your last other session in this directory (within 48 hours), as context, so a new session does not lose unfinished work; this reads a file already on your machine, sends nothing anywhere and writes nothing. Once per session it also fetches the fixes tagged `error-fix` from every domain the CLI's account for this directory can see (so a pinned work or personal account keeps its own fixes) and caches them for `PostToolUseFailure` in `${CLAUDE_PLUGIN_DATA}/errorfix-<session>.json` (mode 0600, deleted after 7 days).
  - `SubagentStart`: SessionStart does not reach subagents, so each one gets the binding rules SessionStart cached for the session (`${CLAUDE_PLUGIN_DATA}/rules-<session>.json`, mode 0600, deleted after 7 days), less any whose expiry has passed since, plus a line asking it to save durable findings, or report them when it has no Brainlink tools, and one naming the parent session's board label to pass as `agent`, so the parent's live `pickUpHere` reads as the subagent's own work (#872). It only reads that file: no network call. Agents whose type starts with `bench-` get nothing, so benchmark arms stay blind.
  - `PreToolUse`: prints memories tagged `when:<ToolName>` (stored as `when-<tool>`) before a matching tool call, capped at 1 KB.
  - `PreToolUse` on `SendMessage`: a receipt, not a warning. SendMessage resumes the subagent inside the call, so this context arrives after the wake; the hook runs first only to read how long the subagent sat idle. When the message woke a finished subagent (by its raw agent id) idle past its prompt cache lifetime (5 minutes, or 1 hour when its transcript shows 1-hour cache writes) with 100k+ tokens of context, it adds one line with the idle time, the tokens the wake rewrote and their rough API price, and advice for the next round: a fresh agent briefed with the findings (naming its worktree when that still exists), or for a reviewer, a fresh re-review given the prior verdict and the commit. It only reads the subagent's local transcript and meta file: no network call, no state, never a block; `bench-` agents get nothing.
  - `PostToolUse`: a nudge, never a block. Right after something durable may have happened (a commit, push, merge, or PR or issue write; an MCP call whose name's first verb writes, such as `create`, `schedule`, `apps-update` or `update-many`, while `get_post` reads; the user answering an `AskUserQuestion`), it adds one line asking Claude to save what the next session needs; whether anything is worth saving is Claude's call. It nudges only when 30 minutes have passed since the last nudge and 15 minutes since your last Brainlink write (an MCP write tool or a `brainlink save`-style CLI command, which itself says nothing), so a session that is writing is left alone and a merge is no exception (state in `${CLAUDE_PLUGIN_DATA}/nudge-<session>.json`). Brainlink's own tools and subagents never get one. It runs for `Bash`, `AskUserQuestion` and MCP tools only, and makes no network call.
  - `PostToolUseFailure`: when a tool call fails, in the main session or a subagent (not `bench-` agents, interrupts or Brainlink's own tools), it adds up to two cached `error-fix` memories whose quoted error text (the first backtick-quoted string of 8+ characters) occurs in the error, capped at 1 KB, each shown once per agent (the main session and each subagent). It makes no network call: it matches locally against the fixes cached at session start, so no error text leaves the machine.

### Tool triggers: the `when:` tag convention

No schema change: tag a memory `when:Bash` and it is shown before every `Bash` call. The server stores tags normalized (lowercase, `_` and spaces to `-`, anything outside `[a-z0-9-]` dropped, a leading `when:` kept as `when-`), so `when:Bash` is stored as `when-bash` and `when:mcp__mattermost__create_post` as `when-mcp-mattermost-create-post`; tagging the stored form directly works the same. A trigger tag `when-<t>` matches a tool when the tool's name, normalized the same way, equals `<t>` or starts with `<t>-`. There is no wildcard: a shorter tag is a prefix, so `when:mcp__github` (stored `when-mcp-github`) covers every `mcp__github__*` tool (and also `mcp__github_enterprise__*`, since `_` and `-` normalize alike), and `when-bash` matches `Bash` but not `BashOutput`. `SessionStart` fetches these memories once per session into `${CLAUDE_PLUGIN_DATA}/triggers-<session>.json` (up to 20 distinct trigger tags from `list_tags --prefix when-`, then one `search` for the 50 newest of those memories; 10 per tag; file mode 0600, files older than 7 days are deleted; no trigger tags, no search and no file), and `PreToolUse` only reads that file, so it makes no network call. A memory saved mid-session appears from the next session. Argument matching is not supported, only the tool name.

Hook contract: [hooks reference](https://code.claude.com/docs/en/hooks) (`hookSpecificOutput.additionalContext`), [plugin hooks and `CLAUDE_PLUGIN_DATA`](https://code.claude.com/docs/en/plugins-reference). Tests: `node --test test/hooks.test.mjs` from the plugin folder (stub `brainlink` on PATH).

Prefer a key instead of OAuth? Drop the plugin's server as above, make a key in Brainlink's Settings, and add it yourself: `claude mcp add --scope user --transport http brainlink https://brainlink-synapse-z5zix.ondigitalocean.app/mcp --header 'Authorization: Bearer YOUR_KEY'`.

License: MIT.

Validate locally: `claude plugin validate ./plugins/brainlink` and `claude plugin validate .`
