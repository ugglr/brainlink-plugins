// PreToolUse on SendMessage: a subagent idle past its prompt cache TTL gets its
// whole context rewritten by the next message. When that context is large, say
// so and what it costs. Informs only, never blocks; no network, no state files.
// Targets resolve by raw agent id only: a subagent's meta.json records no name.
import { openSync, readSync, fstatSync, closeSync, readFileSync } from 'node:fs';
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

// The last assistant entry's usage and model, and whether any entry wrote to the 1 hour cache.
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
    if (!u) continue;
    if ((u.cache_creation?.ephemeral_1h_input_tokens ?? 0) > 0) oneHour = true;
    last = { usage: u, model: e.message.model };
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
  const { text, mtimeMs } = tail(`${base}.jsonl`);
  const last = lastUsage(text);
  if (!last) return;
  const u = last.usage;
  const context = (u.input_tokens ?? 0) + (u.cache_read_input_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0);
  const ttlMin = last.oneHour ? 60 : 5;
  const idleMin = Math.floor((Date.now() - mtimeMs) / 60000);
  if (idleMin < ttlMin || context < MIN_CONTEXT) return;

  let meta = {};
  try {
    meta = JSON.parse(readFileSync(`${base}.meta.json`, 'utf8')) ?? {};
  } catch {
    /* no meta: no model fallback, not a reviewer */
  }
  const model = String(last.model || meta.model || meta.pickedEffortModel || '');
  const price = Object.entries(PRICE_PER_M).find(([k]) => model.includes(k))?.[1];
  const k = Math.round(context / 1000);
  const dollars = price ? ` (about $${((context * (last.oneHour ? 2 : 1.25) * price) / 1e6).toFixed(2)} at API prices)` : '';
  const type = String(meta.agentType ?? '');
  const advice = type.startsWith('dad') || type.includes('review')
    ? 'if you start a fresh reviewer instead, give it the prior verdict and its blockers and ask for a delta review.'
    : 'otherwise spawn a fresh agent briefed with the findings and file paths.';
  emit(
    'PreToolUse',
    `Brainlink: ${to} has been idle ${idleMin} min with ${k}k tokens of context. Its prompt cache lasts ${ttlMin} min, so this message rewrites about ${k}k tokens${dollars}. Fresh agents measured cheaper per fix round; quality unproven. Resume only if its context is worth that; ${advice}`,
    CAP_BYTES,
  );
});
