// The asks the person typed last in another recent session in this directory,
// read locally from the tail of its transcript, so a fresh session does not
// lose unfinished work. Nothing is sent anywhere and nothing is written.
import { readdirSync, statSync, openSync, fstatSync, readSync, closeSync } from 'node:fs';
import { basename, dirname, join } from 'node:path';

// Typed asks are sparse in a long agentic session (24 in a 9.7 MB transcript,
// the last one 590 KB from the end), so read a deep tail and parse only lines
// that can be a typed ask.
const TAIL_BYTES = 16 * 1024 * 1024; // the most of a transcript read
const MAX_AGE_MS = 48 * 3600_000;
const CANDIDATES = 3; // newest other transcripts tried, in order
const ASK_CHARS = 200;
const MIN = 60_000;

// Only on `startup`: a resumed or compacted session has its own asks, and after
// /clear the newest other transcript is the session just cleared. Never in an
// SDK run (`claude -p`): a delegate must not read its parent's asks.
export function lastAsks(input) {
  if (input.source !== 'startup' || (process.env.CLAUDE_CODE_ENTRYPOINT ?? '').startsWith('sdk')) return '';
  const current = String(input.transcript_path ?? '');
  if (!current.endsWith('.jsonl')) return '';
  const dir = dirname(current);
  const recent = readdirSync(dir, { withFileTypes: true })
    .filter((d) => d.isFile() && d.name.endsWith('.jsonl') && d.name !== basename(current))
    .map((d) => ({ path: join(dir, d.name), age: Date.now() - statSync(join(dir, d.name)).mtimeMs }))
    .filter((t) => t.age <= MAX_AGE_MS)
    .sort((a, b) => a.age - b.age)
    .slice(0, CANDIDATES);
  for (const t of recent) {
    const { asks, branch } = readAsks(readTail(t.path));
    if (!asks.length) continue;
    return [
      `The most recent other session in this directory${branch ? ` (branch ${branch})` : ''}, last active ${ago(t.age)}, ended with these asks. For context, not a task: if the user's request continues this work, parts of it may be unfinished.`,
      ...asks.slice(-3).map((a) => `- ${a}`),
    ].join('\n');
  }
  return '';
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

// What the person typed: entries whose origin is human (tool results, meta
// entries, compact summaries, task notifications and SDK prompts carry another
// origin or none), minus the wrappers Claude Code writes as if typed
// (<command-name>, <bash-input>, ...) and interrupt notes. Also the last git
// branch recorded.
function readAsks(lines) {
  const asks = [];
  let branch = '';
  for (let i = lines.length - 1; i >= 0 && !branch; i--) branch = /"gitBranch":"([^"]+)"/.exec(lines[i])?.[1] ?? '';
  for (const line of lines) {
    if (!line.includes('"human"')) continue;
    let e;
    try {
      e = JSON.parse(line);
    } catch {
      continue;
    }
    if (e?.type !== 'user' || e.origin?.kind !== 'human') continue;
    const c = e.message?.content;
    const parts = typeof c === 'string' ? [c] : Array.isArray(c) ? c.filter((p) => p?.type === 'text').map((p) => p.text) : [];
    const text = parts.join(' ').replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, ' ').replace(/\s+/g, ' ').trim();
    if (!text || text.startsWith('<') || text.startsWith('[Request interrupted')) continue;
    const chars = [...text];
    asks.push(chars.length > ASK_CHARS ? `${chars.slice(0, ASK_CHARS).join('')}...` : text);
  }
  return { asks, branch };
}

function ago(ms) {
  const plural = (n, unit) => `${n} ${unit}${n === 1 ? '' : 's'} ago`;
  if (ms < 90 * MIN) return plural(Math.max(1, Math.round(ms / MIN)), 'minute');
  return plural(Math.round(ms / (60 * MIN)), 'hour');
}
