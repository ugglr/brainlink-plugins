// PreToolUse on SendMessage: a finished subagent idle past its prompt cache TTL
// gets its whole context rewritten by the message. The mtime must be read here,
// before the wake, but SendMessage resumes the agent inside the call, so the
// context lands after it: a receipt for this wake and advice for the next one.
// Never blocks; no network, no state files. Targets resolve by raw agent id
// only, a deliberate scope (meta.json records a name only for named agents).
import { openSync, readSync, fstatSync, closeSync, readFileSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { readInput, emit, failOpen, CAP_BYTES } from './lib.mjs';

const TAIL_BYTES = 256 * 1024;
const MIN_CONTEXT = 100_000;
const PRICE_PER_M = { opus: 4, sonnet: 2 }; // input $/M; a rewrite costs 1.25x (5 min TTL) or 2x (1 hour TTL)

function tail(path) {
  const fd = openSync(path, 'r');
  try {
    const { size, mtimeMs } = fstatSync(fd);
    const len = Math.min(size, TAIL_BYTES);
    const buf = Buffer.alloc(len);
    readSync(fd, buf, 0, len, size - len);
    return { text: buf.toString('utf8'), mtimeMs };
  } finally {
    closeSync(fd);
  }
}

// The last real assistant entry's context and model (an API-error ending is
// <synthetic> or has zero usage), and whether any entry wrote to the 1 hour cache.
function lastUsage(text) {
  let last = null;
  let oneHour = false;
  for (const line of text.split('\n')) {
    let e;
    try {
      e = JSON.parse(line);
    } catch {
      continue; // the cut first line, or garbage
    }
    const u = e?.type === 'assistant' ? e.message?.usage : null;
    if (!u || e.message.model === '<synthetic>') continue;
    const context = (u.input_tokens ?? 0) + (u.cache_read_input_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0);
    if (context === 0) continue;
    if ((u.cache_creation?.ephemeral_1h_input_tokens ?? 0) > 0) oneHour = true;
    last = { context, model: String(e.message.model ?? '') };
  }
  return last && { ...last, oneHour };
}

failOpen(() => {
  const input = readInput();
  const { session_id: sid, transcript_path: tp, agent_type: caller } = input;
  const to = input.tool_input?.to;
  if (String(caller ?? '').startsWith('bench-')) return;
  if (!tp || !sid || !/^[\w-]+$/.test(sid) || typeof to !== 'string' || !/^a[0-9a-f]+$/.test(to)) return;
  const base = join(dirname(tp), sid, 'subagents', `agent-${to}`);
  const meta = JSON.parse(readFileSync(`${base}.meta.json`, 'utf8'));
  if (meta?.finished !== true) return; // a running agent mid-tool has a stale mtime, not a cold cache
  const { text, mtimeMs } = tail(`${base}.jsonl`);
  const last = lastUsage(text);
  if (!last) return;
  const ttlMin = last.oneHour ? 60 : 5;
  const idleMin = Math.floor((Date.now() - mtimeMs) / 60000);
  if (idleMin < ttlMin || last.context < MIN_CONTEXT) return;

  const price = Object.entries(PRICE_PER_M).find(([name]) => last.model.includes(name))?.[1];
  const k = Math.round(last.context / 1000);
  const dollars = price
    ? ` (the rewrite alone about $${((last.context * (last.oneHour ? 2 : 1.25) * price) / 1e6).toFixed(2)} at API prices)`
    : '';
  const type = String(meta.agentType ?? '');
  // A kept worktree had changes (commits or edits); a path removed since is not named.
  const worktree = typeof meta.worktreePath === 'string' && meta.worktreePath && existsSync(meta.worktreePath) ? `; its worktree is ${meta.worktreePath}` : '';
  const advice = type.startsWith('dad') || type.includes('review')
    ? 'For a fresh re-review, give it the prior verdict verbatim and the commit it reviewed; fresh re-reviews are unmeasured.'
    : `For the next round on a cold agent this size, a fresh agent briefed with the findings and file paths measured cheaper per fix round (quality unproven)${worktree}.`;
  emit(
    'PreToolUse',
    `Brainlink: this message woke ${to} after ${idleMin} min idle (cache lasts ${ttlMin} min), rewriting about ${k}k tokens${dollars}. ${advice}`,
    CAP_BYTES,
  );
});
