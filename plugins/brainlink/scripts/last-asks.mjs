// The asks the person typed last in another recent session in this directory,
// from Claude Code's own prompt history (`history.jsonl`: display, project,
// sessionId, timestamp; interactive prompts only, SDK runs write none), so a
// fresh session does not lose unfinished work. Read locally; nothing is sent
// anywhere and nothing is written.
import { openSync, fstatSync, readSync, closeSync } from 'node:fs';
import { dirname, join } from 'node:path';

const TAIL_BYTES = 256 * 1024;
const MAX_AGE_MS = 48 * 3600_000;
const ASK_CHARS = 200;
const MIN = 60_000;

// Only on `startup`: a resumed or compacted session has its own asks, and after
// /clear the last other session is the one just cleared. Never in an SDK run
// (`claude -p`): a delegate must not read its parent's asks.
export function lastAsks(input) {
  if (input.source !== 'startup' || (process.env.CLAUDE_CODE_ENTRYPOINT ?? '').startsWith('sdk')) return '';
  const transcript = String(input.transcript_path ?? '');
  if (!transcript || !input.cwd) return '';
  // <config dir>/projects/<project>/<session>.jsonl: the history file sits in
  // the config dir, which follows CLAUDE_CONFIG_DIR where the home folder would not.
  const history = join(dirname(dirname(dirname(transcript))), 'history.jsonl');
  const prompts = [];
  for (const line of readTail(history)) {
    let e;
    try {
      e = JSON.parse(line);
    } catch {
      continue;
    }
    if (e?.project !== input.cwd || !e.sessionId || e.sessionId === input.session_id) continue;
    // Not a slash command, a `!` shell command or a line of only paste or image placeholders.
    if (typeof e.display !== 'string' || !e.display.trim() || /^[/!]/.test(e.display) || /^(\[(Pasted text #\d+( \+\d+ lines)?|Image #\d+)\]\s*)+$/.test(e.display.trim())) continue;
    if (!(Date.now() - e.timestamp <= MAX_AGE_MS)) continue;
    prompts.push(e);
  }
  const last = prompts.at(-1);
  if (!last) return '';
  const asks = prompts.filter((e) => e.sessionId === last.sessionId).slice(-3);
  return [
    `Your last session in this directory (last active ${ago(Date.now() - last.timestamp)}) ended with these asks. For context, not a task: if the user's request continues this work, parts of it may be unfinished.`,
    ...asks.map((e) => `- ${cut(e.display.replace(/\s+/g, ' ').trim())}`),
  ].join('\n');
}

// The last TAIL_BYTES of a file as lines; a first line cut by the read is dropped.
function readTail(path) {
  const fd = openSync(path, 'r');
  try {
    const size = fstatSync(fd).size;
    const start = Math.max(0, size - TAIL_BYTES);
    const buf = Buffer.alloc(size - start);
    readSync(fd, buf, 0, buf.length, start);
    const lines = buf.toString('utf8').split('\n');
    return start ? lines.slice(1) : lines;
  } finally {
    closeSync(fd);
  }
}

function cut(text) {
  const chars = [...text];
  return chars.length > ASK_CHARS ? `${chars.slice(0, ASK_CHARS).join('')}...` : text;
}

function ago(ms) {
  const plural = (n, unit) => `${n} ${unit}${n === 1 ? '' : 's'} ago`;
  if (ms < 90 * MIN) return plural(Math.max(1, Math.round(ms / MIN)), 'minute');
  return plural(Math.round(ms / (60 * MIN)), 'hour');
}
