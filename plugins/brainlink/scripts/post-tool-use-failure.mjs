// PostToolUseFailure: when a tool call fails, show a fix saved for that error.
// SessionStart caches the fixes tagged `error-fix` in `errorfix-<session>.json`,
// each with a needle (the backtick-quoted part of the error it fixes); this hook
// only reads that file and looks for each needle in the error text, so no
// error text leaves the machine and no network call happens here. In the main
// session and in subagents, where most errors happen; benchmark arms (`bench-`
// agents) stay blind. At most two fixes per failure, each shown once per agent
// (subagents share their parent's session id, so `shown` is keyed by agent).
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { readInput, emit, capBytes, failOpen, CAP_BYTES } from './lib.mjs';

failOpen(() => {
  const input = readInput();
  const dataDir = process.env.CLAUDE_PLUGIN_DATA;
  const sid = input.session_id;
  const error = String(input.error ?? '');
  if (!dataDir || !/^[\w-]+$/.test(sid ?? '') || String(input.agent_type ?? '').startsWith('bench-')) return;
  if (input.is_interrupt || !error || String(input.tool_name ?? '').includes('brainlink')) return;
  const file = join(dataDir, `errorfix-${sid}.json`);
  const cache = JSON.parse(readFileSync(file, 'utf8')); // no file: no fixes this session
  const fixes = Array.isArray(cache.fixes) ? cache.fixes : [];
  const shown = Array.isArray(cache.shown) ? cache.shown : [];
  const key = (f) => `${input.agent_id ?? 'main'}:${f.slug}`;
  const lower = error.replace(/\s+/g, ' ').toLowerCase(); // collapsed as the fix text is
  const picked = fixes
    .filter((f) => f?.needle && f.line && !shown.includes(key(f)) && lower.includes(String(f.needle).toLowerCase()))
    .slice(0, 2);
  if (!picked.length) return;
  const text = capBytes(`Brainlink: a fix saved for an error like this:\n${picked.map((f) => f.line).join('\n')}`, CAP_BYTES);
  const emitted = picked.filter((f) => text.split('\n').includes(f.line));
  if (!emitted.length) return;
  writeFileSync(file, JSON.stringify({ ...cache, shown: [...shown, ...emitted.map(key)] }), { mode: 0o600 });
  emit('PostToolUseFailure', text, CAP_BYTES);
});
