// SessionStart: get_started for the project's domain as additional context, and
// cache the binding rules for SubagentStart and memories tagged `when:<ToolName>`
// for PreToolUse, and fixes tagged `error-fix` for PostToolUseFailure. A fresh
// session also gets the last asks typed in another recent local transcript.
import { mkdirSync, readFileSync, writeFileSync, chmodSync, readdirSync, statSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { readInput, brainlink, emit, fitView, capBytes, cutBytes, domainState, parseItems, hitLine, failOpen, SESSION_CAP_BYTES } from './lib.mjs';
import { lastAsks } from './last-asks.mjs';
const FIXES_TTL_MS = 3600_000; // errorfixes.json is refetched when older (declared here: failOpen runs before the bottom of the file)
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
  cacheErrorFixes(join(dataDir, 'errorfixes.json'));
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

// Fixes tagged `error-fix` from the whole brain (no domain: a shell quirk is
// not one project's), each with its needle: the first backtick-quoted string of
// 8+ characters in its text, which PostToolUseFailure looks for in the error,
// locally. A fix with no needle cannot match and is skipped. One file shared by
// every session, refreshed at most hourly; a failed fetch keeps the old one,
// while an empty answer replaces it, so a fix deleted in the brain disappears.
function cacheErrorFixes(file) {
  try {
    if (Date.now() - JSON.parse(readFileSync(file, 'utf8')).fetchedAt < FIXES_TTL_MS) return;
  } catch {
    /* no cache yet, or unreadable: fetch */
  }
  let items;
  try {
    items = JSON.parse(call(['search', '--tags', 'error-fix', '--limit', '50'], 6000)).items;
  } catch {
    return; // no answer: keep what we have
  }
  if (!Array.isArray(items)) return;
  const fixes = [];
  for (const h of items) {
    const text = String(h?.preview ?? h?.content ?? '').replace(/\s+/g, ' ').trim();
    const needle = text.match(/`([^`]{8,})`/)?.[1];
    if (!h?.slug || !needle) continue;
    const date = String(h.createdAt ?? '').slice(0, 10);
    fixes.push({ slug: h.slug, date, line: cutBytes(`- ${h.slug} (${date}): ${text}`, 400), needle });
  }
  writeFileSync(file, JSON.stringify({ fetchedAt: Date.now(), fixes }), { mode: 0o600 });
}
