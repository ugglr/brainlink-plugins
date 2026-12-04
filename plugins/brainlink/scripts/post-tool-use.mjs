// PostToolUse: a nudge, never a block. Right after something durable may have
// happened (a commit, push, merge, PR or issue write; an MCP call that changes
// something elsewhere; the user answering a question), add one line asking
// Claude to save what the next session needs; whether anything is worth saving
// is Claude's call. State is two marker files whose mtimes are the clock, so
// nothing is read-modify-written: nudge-<sid>.json (touched at each nudge) and
// wrote-<sid>.json (touched at each Brainlink write, which says nothing). A
// nudge needs QUIET_MS since the last nudge AND WROTE_MS since the last
// Brainlink write; a merge is no exception. Why: the nudge exists to catch a
// session that is not writing, and a nudge on every merge trained agents to
// write filler notes to quiet it. The 15-minute rule is a bet: a session that
// writes to Brainlink will record the work at its own milestone. Subagents get
// none and record nothing. No network call.
import { writeFileSync, mkdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { readInput, domainState, emit, isWork, isBrainlinkWrite, isMcpMutation, failOpen, CAP_BYTES } from './lib.mjs';

const QUIET_MS = 30 * 60_000;
const WROTE_MS = 15 * 60_000;

const mtime = (f) => {
  try {
    return statSync(f).mtimeMs;
  } catch {
    return 0; // no marker yet this session
  }
};

failOpen(() => {
  const input = readInput();
  const dataDir = process.env.CLAUDE_PLUGIN_DATA;
  const { session_id: sid, tool_name: tool = '' } = input;
  if (!dataDir || !sid || !/^[\w-]+$/.test(sid) || input.agent_id) return;
  const domain = domainState(input.cwd).domain;
  if (!domain) return;
  const cmd = typeof input.tool_input?.command === 'string' ? input.tool_input.command : '';
  const nudgeFile = join(dataDir, `nudge-${sid}.json`);
  const wroteFile = join(dataDir, `wrote-${sid}.json`);
  const now = Date.now();
  const touch = (f) => {
    mkdirSync(dataDir, { recursive: true, mode: 0o700 });
    writeFileSync(f, '{}', { mode: 0o600 });
  };
  if (isBrainlinkWrite(tool, cmd, input.tool_input)) {
    touch(wroteFile);
    return;
  }
  const what = isWork(cmd)
    ? 'that shipped work'
    : tool === 'AskUserQuestion'
      ? 'the user just answered a question'
      : isMcpMutation(tool)
        ? `that changed something outside this session (${tool})`
        : null;
  if (!what) return;
  if (now - mtime(nudgeFile) < QUIET_MS || now - mtime(wroteFile) < WROTE_MS) return;
  touch(nudgeFile);
  emit(
    'PostToolUse',
    `Brainlink (${domain}): ${what}. If it holds something the next session needs (a decision, a measurement, the commit, a blocker, project state), save it; your call.`,
    CAP_BYTES,
  );
});
