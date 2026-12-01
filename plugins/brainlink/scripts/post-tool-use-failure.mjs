// PostToolUseFailure: when a tool call fails, recall a fix saved for an error
// like it (memories tagged `error-fix` in the working domain) and add at most
// two as context. One CLI search per failure, in the main session and in
// subagents, where most errors happen; a memory is shown once per session
// (`errorfix-<session>.json`). Benchmark arms (`bench-` agents) stay blind.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { readInput, brainlink, domainState, emit, parseItems, hitLine, failOpen, CAP_BYTES } from './lib.mjs';

const CLOSE = 0.3; // semanticDistance at or under this is usually a direct answer

failOpen(() => {
  const input = readInput();
  const dataDir = process.env.CLAUDE_PLUGIN_DATA;
  const sid = input.session_id;
  if (!dataDir || !/^[\w-]+$/.test(sid ?? '') || String(input.agent_type ?? '').startsWith('bench-')) return;
  const domain = domainState(input.cwd).domain;
  const q = errorQuery(input.error);
  if (!domain || !q) return;
  const file = join(dataDir, `errorfix-${sid}.json`);
  let shown = [];
  try {
    shown = JSON.parse(readFileSync(file, 'utf8')).shown ?? [];
  } catch {
    /* nothing shown yet this session */
  }
  const raw = brainlink(['search', '--domain', domain, '--tags', 'error-fix', '--q', q, '--limit', '5'], 2500);
  const hits = parseItems(raw ?? '')
    .filter((h) => typeof h.semanticDistance === 'number' && h.semanticDistance <= CLOSE && h.slug && !shown.includes(h.slug) && hitLine(h))
    .slice(0, 2);
  if (!hits.length) return;
  mkdirSync(dataDir, { recursive: true, mode: 0o700 });
  writeFileSync(file, JSON.stringify({ shown: [...shown, ...hits.map((h) => h.slug)] }), { mode: 0o600 });
  // Two whole lines must fit the cap: a long memory is cut, never left out.
  const line = (h) => {
    const chars = [...hitLine(h)];
    return chars.length > 400 ? `${chars.slice(0, 400).join('')}...` : chars.join('');
  };
  emit('PostToolUseFailure', `Brainlink: a fix saved for an error like this:\n${hits.map(line).join('\n')}`, CAP_BYTES);
});

// The error as a query: no `Exit code N` line, paths, hex ids or numbers, and
// nothing the lexical query syntax reads as an operator (quotes, a leading
// `-` excludes, OR); the first 300 characters.
function errorQuery(error) {
  return String(error ?? '')
    .replace(/^Exit code \d+\s*/, '')
    .replace(/\.\.\. \[\d+ characters truncated\] \.\.\./g, ' ')
    .replace(/(?:~|\.{1,2})?(?:\/[^\s/:'"]+)+\/?/g, ' ')
    .replace(/\b(?:0x)?[0-9a-f]{7,}\b/gi, ' ')
    .replace(/\d+/g, ' ')
    .replace(/"/g, ' ')
    .replace(/(^|\s)-+/g, '$1')
    .replace(/\bOR\b/g, 'or')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 300);
}
