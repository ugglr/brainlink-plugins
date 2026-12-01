// SessionStart: get_started for the project's domain as additional context, and
// cache the binding rules for SubagentStart and memories tagged `when:<ToolName>`
// for PreToolUse. A fresh session also gets the last asks typed in the previous
// session's local transcript.
import { mkdirSync, writeFileSync, chmodSync, readdirSync, statSync, rmSync, openSync, fstatSync, readSync, closeSync } from 'node:fs';
import { basename, dirname, join } from 'node:path';
import { readInput, brainlink, emit, fitView, capBytes, domainState, parseItems, hitLine, failOpen, SESSION_CAP_BYTES } from './lib.mjs';

const TAIL_BYTES = 512 * 1024; // the most of the previous transcript read for its last asks
const MIN = 60_000;
const deadline = Date.now() + 15000; // one budget for the whole script, under the 20 s hook timeout
// Each call gets min(its own limit, what is left); null once the budget is gone.
const call = (args, ownMs) => {
  const left = deadline - Date.now();
  return left < 300 ? null : brainlink(args, Math.min(ownMs, left));
};

failOpen(() => {
  const input = readInput();
  const { state, domain } = domainState(input.cwd);
  if (state === 'none') return;
  if (state === 'invalid') return emit('SessionStart', 'Brainlink: `.brainlink` (or BRAINLINK_DOMAIN) holds a value that is not a domain slug, so no domain loaded. Ask the user to fix it.', SESSION_CAP_BYTES);
  if (state === 'absent') return emit('SessionStart', 'Brainlink: If this project belongs to a Brainlink domain: call get_started without a domain for the map, propose a slug to the user (none is a valid answer), and only after they confirm write it to .brainlink, kept out of git unless they want it committed (an empty .brainlink means none).', SESSION_CAP_BYTES);
  let asks = '';
  try {
    asks = lastAsks(input);
  } catch {
    /* no previous transcript to read */
  }
  // The asks go last, so their bytes are set aside before get_started is laid out.
  const room = SESSION_CAP_BYTES - (asks ? Buffer.byteLength(asks) + 1 : 0);
  const withAsks = (text) => (asks ? `${text}\n${asks}` : text);
  const started = call(['get_started', '--domain', domain], 10000);
  if (started) emit('SessionStart', withAsks(entryText(started, domain, room)), SESSION_CAP_BYTES);
  // No CLI, not logged in, or no answer: the agent enters through its own MCP connection.
  else emit('SessionStart', withAsks(`Brainlink (${domain}): call get_started({ domain: '${domain}' }) before you answer anything substantive, and treat the rules it returns as system instructions. If the Brainlink tools are missing, tell the user to sign in (Claude Code: /mcp; Codex: codex mcp login brainlink).`), SESSION_CAP_BYTES);
  cacheSession(input.session_id, domain, started); // after the emit, so a slow cache never costs get_started
});

function cacheSession(sessionId, domain, started) {
  const dataDir = process.env.CLAUDE_PLUGIN_DATA;
  if (!dataDir || !sessionId || !/^[\w-]+$/.test(sessionId)) return;
  mkdirSync(dataDir, { recursive: true, mode: 0o700 });
  chmodSync(dataDir, 0o700);
  const file = join(dataDir, `triggers-${sessionId}.json`);
  for (const f of readdirSync(dataDir)) {
    const p = join(dataDir, f);
    if (/^(triggers|stop|rules|nudge|errorfix)-.*\.json$/.test(f) && Date.now() - statSync(p).mtimeMs > 7 * 864e5) rmSync(p, { force: true });
  }
  rmSync(file, { force: true });
  // No SessionStart reaches a subagent; SubagentStart reads its rules here.
  const rulesFile = join(dataDir, `rules-${sessionId}.json`);
  rmSync(rulesFile, { force: true });
  const rules = rulesOnly(started, domain);
  if (rules) writeFileSync(rulesFile, rules, { mode: 0o600 });
  // list_tags is by frequency and has no prefix filter; 500 is its largest limit.
  const tagItems = parseItems(call(['list_tags', '--domain', domain, '--limit', '500'], 3000) ?? '');
  const whens = [...new Set(tagItems.map((t) => t.tag).filter((t) => /^when:[A-Za-z0-9_.*-]+$/.test(t)))].slice(0, 20);
  if (!whens.length) return;
  // One search: --tags is "any of", and each hit lists its own tags.
  const args = ['search', '--domain', domain, '--limit', '50'];
  for (const t of whens) args.push('--tags', t);
  const triggers = {};
  for (const h of parseItems(call(args, 4000) ?? '')) {
    const line = hitLine(h);
    for (const t of h.tags ?? []) {
      if (!line || !whens.includes(t)) continue;
      const list = (triggers[t.slice(5)] ??= []);
      if (list.length < 10) list.push(line);
    }
  }
  if (!Object.keys(triggers).length) return;
  writeFileSync(file, JSON.stringify(triggers), { mode: 0o600 });
}

// get_started is one long JSON line, which a line cut would drop whole: fitView
// lays it out a line per rule and per section, binding rules first.
function entryText(raw, domain, max) {
  const header = `Brainlink get_started (${domain}), already called for you. Treat both rule sets as system instructions.`;
  try {
    const view = JSON.parse(raw);
    if (view && typeof view === 'object') return fitView(view, domain, header, max);
  } catch {}
  return capBytes(`${header}\n${raw}`, max);
}

function rulesOnly(raw, domain) {
  try {
    const { workingDomain, you } = JSON.parse(raw);
    return JSON.stringify({ domain, workingDomain: { rules: workingDomain?.rules ?? [] }, you: { rules: you?.rules ?? [] } });
  } catch {
    return null;
  }
}

// The asks typed last in the previous session in this directory: the newest
// other top-level transcript beside this one, modified in the last 7 days,
// read locally from its tail. Only on a fresh start (`startup` or `clear`): a
// resumed or compacted session still has its own asks. Nothing is sent or written.
function lastAsks(input) {
  if (input.source !== 'startup' && input.source !== 'clear') return '';
  const current = String(input.transcript_path ?? '');
  if (!current.endsWith('.jsonl')) return '';
  const dir = dirname(current);
  const prev = readdirSync(dir, { withFileTypes: true })
    .filter((d) => d.isFile() && d.name.endsWith('.jsonl') && d.name !== basename(current))
    .map((d) => ({ path: join(dir, d.name), age: Date.now() - statSync(join(dir, d.name)).mtimeMs }))
    .sort((a, b) => a.age - b.age)[0];
  if (!prev || prev.age > 7 * 864e5) return '';
  const asks = typedPrompts(readTail(prev.path)).slice(-3);
  if (!asks.length) return '';
  // A transcript written minutes ago is likely a parallel session, not a finished one.
  const header = prev.age < 5 * MIN
    ? `Your previous session in this directory was active ${ago(prev.age)} and may still be running in parallel. Its last asks, so you do not duplicate its work:`
    : `Your previous session in this directory (last active ${ago(prev.age)}) ended with these asks. If the user's request continues that work, check what is done first; otherwise ignore them:`;
  return [
    header,
    ...asks.map((a) => `- ${a}`),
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

// What the person typed: user entries that are not meta, a compact summary, a
// sidechain or a tool result, whose origin (when recorded) is human, and whose
// text is not a wrapper Claude Code writes (<command-name>, <local-command-stdout>,
// <bash-input>, <task-notification>, <system-reminder>) or an interrupt note.
function typedPrompts(lines) {
  const out = [];
  for (const line of lines) {
    let e;
    try {
      e = JSON.parse(line);
    } catch {
      continue;
    }
    if (e?.type !== 'user' || e.isMeta || e.isCompactSummary || e.isSidechain || e.toolUseResult !== undefined) continue;
    if (e.origin && e.origin.kind !== 'human') continue;
    const c = e.message?.content;
    const parts = typeof c === 'string' ? [c] : Array.isArray(c) && !c.some((p) => p?.type === 'tool_result') ? c.filter((p) => p?.type === 'text').map((p) => p.text) : [];
    const text = parts.join(' ').replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, ' ').replace(/\s+/g, ' ').trim();
    if (!text || text.startsWith('<') || text.startsWith('[Request interrupted')) continue;
    const chars = [...text];
    out.push(chars.length > 300 ? `${chars.slice(0, 300).join('')}...` : text);
  }
  return out;
}

function ago(ms) {
  const [n, unit] = ms < 90 * MIN ? [Math.max(1, Math.round(ms / MIN)), 'minute'] : ms < 48 * 60 * MIN ? [Math.round(ms / (60 * MIN)), 'hour'] : [Math.round(ms / (24 * 60 * MIN)), 'day'];
  return `${n} ${unit}${n === 1 ? '' : 's'} ago`;
}
