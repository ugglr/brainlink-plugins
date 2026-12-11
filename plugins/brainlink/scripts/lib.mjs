// Shared helpers for the Brainlink hooks. Every hook fails open: any error
// means exit 0 with no output, so a broken hook never blocks Claude Code, and
// no hook blocks on purpose either.
// The `brainlink` CLI holds its own login; nothing secret is read or printed here.
import { spawn, spawnSync } from 'node:child_process';
import { readFileSync, existsSync, statSync, accessSync, realpathSync, constants } from 'node:fs';
import { delimiter, dirname, isAbsolute, join } from 'node:path';
import { homedir, hostname } from 'node:os';

export const CAP_BYTES = 1024; // injected tool-trigger memories
export const SESSION_CAP_BYTES = 9500; // get_started; the docs cap a hook string at 10,000 chars

export function readInput() {
  try {
    return JSON.parse(readFileSync(0, 'utf8') || '{}');
  } catch {
    return {};
  }
}

// The CLI is found here and spawned by absolute path, never by bare name: on
// Windows a bare name is looked up in the working directory first, and that is
// the project, where a cloned repo could plant its own `brainlink`. Only
// absolute PATH entries count (`.` or an empty entry is the project too), and
// only an executable file, as the OS lookup would. The CLI inherits the same
// clean PATH. The working directory is kept: the CLI picks a pinned account
// from it. A list, not a string: ''.split() would give back [''], the project.
const SAFE_DIRS = (process.env.PATH || '').split(delimiter).filter(isAbsolute);

function cliPath() {
  for (const dir of SAFE_DIRS) {
    const p = join(dir, 'brainlink');
    try {
      if (!statSync(p).isFile()) continue;
      accessSync(p, constants.X_OK);
      return p;
    } catch {
      /* not here, or not executable */
    }
  }
  return null;
}

// How the CLI's line for a build older than its source starts (cli/src/stale.ts
// in ugglr/brainlink). stderr only answers whether it is there: on a failed
// call the CLI also writes the server's error body to stderr, so no stderr
// text is passed on. The sentence is built here, and names the checkout only
// when the CLI on disk is `<checkout>/dist/index.js`, as `npm link` leaves it,
// and the path is plain: the command is there to be run, and inside double
// quotes a shell still reads `$`, backticks and backslashes. A Windows path
// has backslashes, so there the warning comes without the command.
const STALE_BUILD = 'Warning: this brainlink build is older than its source';
const PLAIN_PATH = /^[\p{L}\p{N} _.@+/-]{1,200}$/u;
export function staleWarning(cli, stderr) {
  if (!stderr.split('\n').some((line) => line.startsWith(STALE_BUILD))) return '';
  let rebuild = '';
  try {
    const root = dirname(dirname(realpathSync(cli)));
    if (existsSync(join(root, 'src')) && PLAIN_PATH.test(root)) rebuild = ` Rebuild: yarn --cwd "${root}" build`;
  } catch {
    /* the CLI moved since it ran: warn without the command */
  }
  return `${STALE_BUILD}, so recent fixes are missing.${rebuild}`;
}
export const NO_RESULT = { out: null, warnings: '' };

// Run `brainlink <args>`. `out` is stdout, or null on a missing CLI, timeout,
// non-zero exit (not logged in, server down) or empty output. `warnings` is
// the stale-build warning, if the CLI printed its own, kept when the call
// failed too.
// `refused` is '403' or '404' when the server refused the call, else null.
export function runBrainlink(args, timeoutMs) {
  try {
    const cli = cliPath();
    if (!cli) return NO_RESULT;
    const r = spawnSync(cli, args, {
      env: { ...process.env, PATH: SAFE_DIRS.join(delimiter) },
      encoding: 'utf8',
      timeout: Math.min(timeoutMs, Number(process.env.BRAINLINK_HOOK_TIMEOUT_MS) || Infinity),
      killSignal: 'SIGKILL',
      stdio: ['ignore', 'pipe', 'pipe'],
      maxBuffer: 4 * 1024 * 1024,
    });
    const out = r.error || r.status !== 0 ? null : (r.stdout || '').trim() || null;
    // A refusal (403 or 404 from the server) as its status, never the text.
    const refused = out === null ? (/"status(?:Code)?":(40[34])\b/.exec(r.stderr || '')?.[1] ?? null) : null;
    return { out, warnings: staleWarning(cli, r.stderr || ''), refused };
  } catch {
    return NO_RESULT;
  }
}

// Start `brainlink <args>` detached and return at once, never waiting on it or
// its result: the CLI's own request timeout bounds it. No CLI, or any spawn
// error: nothing.
export function startBrainlink(args) {
  try {
    const cli = cliPath();
    if (!cli) return;
    const child = spawn(cli, args, { env: { ...process.env, PATH: SAFE_DIRS.join(delimiter) }, detached: true, stdio: 'ignore' });
    child.on('error', () => {});
    child.unref();
  } catch {
    /* a hook never throws */
  }
}

// The same call for a caller that wants stdout alone.
export const brainlink = (args, timeoutMs) => runBrainlink(args, timeoutMs).out;

// Longest run of whole lines of `text` that fits in `max` UTF-8 bytes. One
// memory is one line, so a cut never lands mid-hit; '' if the first line alone is too big.
const CUT_NOTE = '[Brainlink: cut to fit the hook limit; call get_started or search for the rest]';

// Whole lines of `text` within `max` UTF-8 bytes. A cut ends with CUT_NOTE so
// the model knows something (possibly rules) was dropped.
export function capBytes(text, max) {
  if (Buffer.byteLength(text) <= max) return text;
  const budget = max - Buffer.byteLength(CUT_NOTE) - 1;
  const out = [];
  let used = 0;
  for (const line of text.split('\n')) {
    const add = Buffer.byteLength(line) + (out.length ? 1 : 0);
    if (used + add > budget) break;
    out.push(line);
    used += add;
  }
  return out.length ? `${out.join('\n')}\n${CUT_NOTE}` : '';
}

// get_started as whole lines in priority order: the binding rule sets one rule
// per line, then the inbox count and its hint (a key notice is a security alert),
// then the resume point (pickUpHere), open threads, projects, stale
// projects, the people map, then everything else in the order get_started sent
// it. Over `max`, a rule is kept whole or left out, and every other section too,
// so no cut lands inside either. Two fall back to a short form first: checkpoints
// and skills to their slugs, the people map to howToKeep and subject names. The
// map ranks below projects so a large one never pushes out threads or projects,
// and above checkpoints so its short form survives a tight limit.
// A cut ends with cutNote, which names the sections left out.
const RULE_SETS = [
  ['workingDomain.rules', 'binding here; they win over you.rules on conflict'],
  ['you.rules', 'binding in every domain'],
];
// Listing proposed rules marks them shown to the user, which unlocks the confirm:
// their lines are joined into one section, `proposedRules`, kept or cut whole.
const PROPOSED = ['proposedRulesHint', 'proposedRules', 'proposedRulesTotal'];
const NEXT = [
  'inbox',
  'inboxHint',
  'proposedRules',
  'workingDomain.team',
  'workingDomain.pickUpHere',
  'workingDomain.openThreads',
  'workingDomain.projects',
  'workingDomain.staleProjects',
  'you.map',
  'workingDomain.pointers',
  'workingDomain.checkpoints',
  'skills',
  'fromSubagents',
  'workingDomain.lastWrite',
  'guidance',
  'workingDomain.alsoLeftOff',
];

// get_started as the agent should call it: with this session's label, if any.
export const getStartedCall = (domain, agent) => `get_started({ domain: '${domain}'${agent ? `, agent: '${agent}'` : ''} })`;

// Names beyond NAMES_MAX bytes are replaced by a count, so the note stays small
// enough for any hook to carry.
const NAMES_MAX = 400;
const cutNote = (domain, rules, names, agent) => {
  const call = `${getStartedCall(domain, agent)} (no Brainlink tools: run \`brainlink get_started --domain ${domain}${agent ? ` --agent ${agent}` : ''}\`)`;
  const list = names.join(', ');
  const named = Buffer.byteLength(list) <= NAMES_MAX;
  const n = names.length;
  const count = `${n} ${rules ? 'other ' : ''}section${n === 1 ? ' was' : 's were'} left out`;
  if (rules) return `[Brainlink: ${rules} binding rule${rules === 1 ? ' was' : 's were'} left out to fit the hook limit. Call ${call} now to read them, and follow them before acting.${n ? (named ? ` Also left out: ${list}.` : ` ${count[0].toUpperCase()}${count.slice(1)}.`) : ''}]`;
  return named ? `[Brainlink: left out to fit the hook limit: ${list}. ${call} returns them.]` : `[Brainlink: ${count} to fit the hook limit. ${call} returns them.]`;
};

// Bookkeeping of the reply itself, not context: never shown, never named as
// left out. The header names the domain and the rule headings the precedence.
const META = new Set([
  'you.rulesTotal',
  'you.rulesPrecedence',
  'workingDomain.slug',
  'workingDomain.name',
  'workingDomain.rulesTotal',
  'workingDomain.rulesPrecedence',
  'workingDomain.topGoalsTotal',
  'workingDomain.hint',
  'enteredAt',
  'since',
  'includeHint',
]);

// A rule as the model follows it: its text, then in parentheses the mark when
// the user did not say it, its scope and its expiry (#622, worded as the
// server's own rendering), so a one-off reads as one. No slug: a session
// follows its rules in every reply and edits one almost never, and
// search({ tags: ['always-on'] }) names them when it does. A rule of several
// lines stays one list item, note included: its later lines are indented, so
// none can read as the next rule or as a section. Anything that is not a rule
// with text is shown as it came, never dropped.
const ruleNote = (r) =>
  [r.basis && `basis: ${r.basis}`, r.scope && `scope: ${r.scope}`, r.expiresAt && `expires ${r.expiresAt}`].filter(Boolean).join('; ');
const ruleLine = (r) => {
  if (typeof r?.content !== 'string') return JSON.stringify(r);
  const note = ruleNote(r);
  return `- ${(note ? `${r.content} (${note})` : r.content).replace(/\r\n?|\n/g, '\n  ')}`;
};
// A rule whose expiry has passed binds nothing (#622); the cache SessionStart
// wrote can outlive it within a session.
export const liveRules = (rules) =>
  Array.isArray(rules) ? rules.filter((r) => !(r?.expiresAt && Date.parse(r.expiresAt) <= Date.now())) : rules;

// Checkpoints and skills that do not fit whole keep their slugs: a slug says
// when to pull its page, at a fraction of the bytes. Null when there are no slugs to keep.
const SLUGS_ONLY = new Set(['workingDomain.checkpoints', 'skills']);
const slugsLine = (name, items) =>
  SLUGS_ONLY.has(name) && Array.isArray(items) && items.every((i) => typeof i?.slug === 'string')
    ? `${name} (triggers were cut to fit the hook limit; get_page one before the work its name describes): ${JSON.stringify(items.map((i) => i.slug))}`
    : null;

// The people map that does not fit whole keeps howToKeep (the instruction to
// who a name and keep its card) and the subject names, and drops the rest.
const mapLine = (name, map) =>
  name === 'you.map' && map && typeof map.howToKeep === 'string' && Array.isArray(map.subjects) && map.subjects.every((x) => typeof x?.subject === 'string')
    ? `${name} (subject details were cut to fit the hook limit; who a name for its card): ${JSON.stringify({
        howToKeep: map.howToKeep,
        subjects: map.subjects.map((x) => x.subject),
        ...(map.omitted !== undefined && { omitted: map.omitted }),
      })}`
    : null;

export function fitView(view, domain, header, max, agent) {
  const sections = new Map();
  const add = (name, value) => META.has(name) || sections.set(name, value);
  for (const [k, v] of Object.entries(view)) {
    if ((k === 'you' || k === 'workingDomain') && v && typeof v === 'object') {
      for (const [s, sv] of Object.entries(v)) add(`${k}.${s}`, sv);
    } else add(k, v);
  }
  const lineOf = new Map([...sections].map(([n, v]) => [n, `${n}: ${JSON.stringify(v)}`]));
  const proposed = PROPOSED.filter((n) => sections.has(n));
  if (proposed.length) {
    lineOf.set('proposedRules', proposed.map((n) => lineOf.get(n)).join('\n'));
    const list = sections.get('proposedRules');
    for (const n of proposed) sections.delete(n);
    sections.set('proposedRules', list);
  }
  const rules = RULE_SETS.map(([name, why]) => {
    const items = sections.get(name);
    return [`${name} (${why}):`, Array.isArray(items) ? items : []];
  });
  const ruleNames = RULE_SETS.map(([name]) => name);
  const rest = [...NEXT.filter((n) => sections.has(n)), ...[...sections.keys()].filter((n) => !NEXT.includes(n) && !ruleNames.includes(n))];
  const fit = (budget) => {
    const lines = [];
    let left = budget;
    const take = (line) => {
      const b = Buffer.byteLength(line) + 1;
      if (b > left) return false;
      lines.push(line);
      left -= b;
      return true;
    };
    take(header);
    let rulesLeftOut = 0;
    for (const [title, items] of rules) {
      // No heading, no rules under it: they would read as the other set's.
      if (!take(title)) rulesLeftOut += items.length;
      else for (const r of items) if (!take(ruleLine(r))) rulesLeftOut++;
    }
    const namesLeftOut = rest.filter((n) => {
      if (take(lineOf.get(n))) return false;
      const short = slugsLine(n, sections.get(n)) ?? mapLine(n, sections.get(n));
      return !(short && take(short));
    });
    return { lines, rulesLeftOut, namesLeftOut };
  };
  const whole = fit(max);
  if (whole.rulesLeftOut === 0 && whole.namesLeftOut.length === 0) return whole.lines.join('\n');
  // The note's size depends on what it names, which depends on the room left
  // for it: refit with the room the last note needed until the note fits. It settles
  // because `room` strictly increases and is bounded by the largest note.
  const size = (r) => Buffer.byteLength(cutNote(domain, r.rulesLeftOut, r.namesLeftOut, agent)) + 1;
  for (let room = size(whole); ; ) {
    const cut = fit(max - room);
    if (size(cut) <= room) return [...cut.lines, cutNote(domain, cut.rulesLeftOut, cut.namesLeftOut, agent)].join('\n');
    room = size(cut);
  }
}

// `text` within `max` UTF-8 bytes, cut on a character boundary and marked '...'.
export function cutBytes(text, max) {
  const buf = Buffer.from(text);
  if (buf.length <= max) return text;
  let end = max - 3;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end--; // never inside a character
  return `${buf.subarray(0, end).toString()}...`;
}

export function emit(eventName, text, max) {
  const additionalContext = text && capBytes(text, max);
  if (!additionalContext) return;
  process.stdout.write(
    JSON.stringify({ hookSpecificOutput: { hookEventName: eventName, additionalContext } }),
  );
}

// BRAINLINK_DOMAIN, else the first line of the nearest `.brainlink` file at or above cwd.
// state: 'set' (domain is the slug), 'invalid' (a non-slug), 'none' (an empty
// .brainlink: the user said this project has no domain) or 'absent'.
export function domainState(cwd) {
  const ok = (s) => /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(s);
  const read = (v) => (v === '' ? { state: 'none' } : ok(v) ? { state: 'set', domain: v } : { state: 'invalid' });
  const env = (process.env.BRAINLINK_DOMAIN || '').trim();
  if (env) return read(env);
  let dir = cwd || process.cwd();
  for (let i = 0; i < 40; i++) {
    const f = join(dir, '.brainlink');
    if (existsSync(f)) {
      try {
        return read(readFileSync(f, 'utf8').split('\n')[0].trim());
      } catch {
        return { state: 'invalid' };
      }
    }
    // Stop at the repo root or the home folder: a .brainlink above them is
    // not this project's choice.
    if (existsSync(join(dir, '.git')) || dir === homedir()) break;
    const up = dirname(dir);
    if (up === dir) break;
    dir = up;
  }
  return { state: 'absent' };
}


// The `items` of a search result: [{ slug, preview or content, tags, ... }]. Non-JSON gives [].
export function parseItems(raw) {
  try {
    const items = JSON.parse(raw)?.items;
    return Array.isArray(items) ? items.filter((h) => h && typeof h === 'object') : [];
  } catch {
    return [];
  }
}

// A short memory comes whole as `content`, a long one as a `preview`.
export function hitLine(h) {
  const text = String(h.preview ?? h.content ?? '').replace(/\s+/g, ' ').trim();
  return text ? `- ${h.slug ?? ''}: ${text}` : '';
}

// The tag form the server stores (backend/src/memory/normalizeTag.ts): a
// trigger tagged `when:Bash` comes back as `when-bash`. Applied to a tool
// name, it gives the form a trigger tag is compared with.
export function normalizeTag(raw) {
  return String(raw)
    .normalize('NFKC')
    .toLowerCase()
    .trim()
    .replace(/^when:/, 'when-')
    .replace(/(?<=\d)\.+(?=\d)/g, '-')
    .replace(/[\s_]+/g, '-')
    .replace(/[^a-z0-9-]/g, '')
    .replace(/-+/g, '-')
    .replace(/^-|-$/g, '');
}

// Does the trigger tag `when-<t>` cover `tool`? Its normalized name equals
// <t> or starts with `<t>-`, so `when-mcp-github` covers every
// mcp__github__ tool and `when-bash` is Bash, not BashOutput. Plain string
// ops: no RegExp is ever built from memory data.
export function matchTool(tag, tool) {
  if (!tag.startsWith('when-')) return false;
  const t = tag.slice(5);
  const name = normalizeTag(tool);
  return t !== '' && (name === t || name.startsWith(`${t}-`));
}

// Shipped work: commit, push, merge, PR or issue writes. Shell commands count
// only in command position: the start of any line, or after ; & | or an
// opening paren. A mention mid-line (a quoted string, an echo) is not a
// command; a heredoc line that starts with one is.
// Cleanup is not shipped work (#845): a push with --delete or -d, and a
// merge with --ff-only, are skipped. The lookaheads look only to the end of
// the same command (the next ; & | or newline), so a real push next to a
// cleanup push on one line still counts.
const AT_CMD = '(?:^|[;&|(\\n])\\s*(?:\\w+=\\S*\\s+)*';
const SAME_CMD = '[^;&|\\n]*';
const WORK_CMD = new RegExp(
  `${AT_CMD}(git\\s+(?:-[Cc]\\s+\\S+\\s+)*(commit|push(?!${SAME_CMD}(?:\\s--delete|\\s-d)\\b)|merge(?!${SAME_CMD}\\s--ff-only\\b))|gh\\s+(pr\\s+(create|merge)|issue\\s+(create|close)))\\b`,
);

export const isWork = (cmd) => WORK_CMD.test(cmd);

// A write to Brainlink itself: an MCP tool (any prefix containing `brainlink`)
// whose last name segment is a write, or the CLI with a write tool name in
// command position. Known limit, as with WORK_CMD: an echo "...; brainlink save x"
// counts. Shipped work (isWork) is never a write: a commit message or heredoc
// line starting `brainlink save` must not silence its nudge.
const BL_WRITE = '(?:save|update_\\w+|create_\\w+|open_thread|close_thread|add_links|remove_links|brainlink_write)';
const BL_WRITE_CMD = new RegExp(`${AT_CMD}brainlink\\s+${BL_WRITE}\\b`);
const BL_WRITE_TOOL = new RegExp(`^${BL_WRITE}$`);
// A board post or check-in goes through brainlink_write but saves nothing
// durable, so it never silences the nudge. By MCP, `args.tool` says which
// tool it fronts; by the CLI, the argument after `brainlink_write` does, read
// as the shell would read it (quotes, adjacent segments, escapes) and then as
// JSON (its top-level `tool`), never by a word anywhere in the command. Such
// a command is taken out before the test; any other write still counts.
const GATEWAY_AT = /brainlink\s+brainlink_write\s+/g;
const isBoardPayload = (json) => {
  try {
    return String(JSON.parse(json)?.tool ?? '').startsWith('board_');
  } catch {
    return false;
  }
};
// One shell word from cmd[i]: its value and where it ends.
function shellWord(cmd, i) {
  let word = '';
  while (i < cmd.length && !/[\s;&|<>()]/.test(cmd[i])) {
    const c = cmd[i];
    if (c === "'") {
      const end = cmd.indexOf("'", i + 1);
      if (end < 0) return null;
      word += cmd.slice(i + 1, end);
      i = end + 1;
    } else if (c === '"') {
      i++;
      while (i < cmd.length && cmd[i] !== '"') {
        if (cmd[i] === '\\' && '"\\$`\n'.includes(cmd[i + 1])) i++;
        word += cmd[i++];
      }
      if (i >= cmd.length) return null;
      i++;
    } else if (c === '\\') {
      word += cmd[i + 1] ?? '';
      i += 2;
    } else {
      word += c;
      i++;
    }
  }
  return { word, end: i };
}
const withoutBoardCalls = (cmd) => {
  let out = '';
  let from = 0;
  for (const m of cmd.matchAll(GATEWAY_AT)) {
    if (m.index < from) continue;
    const w = shellWord(cmd, m.index + m[0].length);
    if (w && isBoardPayload(w.word)) {
      out += cmd.slice(from, m.index);
      from = w.end;
    }
  }
  return out + cmd.slice(from);
};
export const isBrainlinkWrite = (tool, cmd, args) => {
  if (isWork(cmd)) return false;
  const name = tool.split(/__|\._/).pop();
  if (tool.includes('brainlink') && BL_WRITE_TOOL.test(name)) {
    return !(name === 'brainlink_write' && String(args?.tool ?? '').startsWith('board_'));
  }
  return BL_WRITE_CMD.test(withoutBoardCalls(cmd));
};

// An MCP call that changes something elsewhere: the FIRST verb in the tool's
// own name (after the server prefix, split on _ - .) decides, so get_post and
// apps-get-deployment-status read while apps-update, update-many and
// admin_reschedule_youtube_video write. Brainlink's own tools never count, nor
// does browser or auth plumbing (tabs_create_mcp, complete_authentication):
// a false nudge would spend the quiet window a real write needs.
const READ_VERBS = new Set(
  'get list search read fetch find query count show explain describe aggregate export lookup check view download look inspect browse'.split(' '),
);
const PLUMBING = new Set(['browser', 'tabs', 'authentication']);
const WRITE_VERBS = new Set(
  ('create update delete remove insert drop schedule reschedule post publish cancel withdraw send dm reply forward ' +
    'apply queue revoke upload import edit move restore archive trash transfer invite share star unstar save unsave ' +
    'add set setup rename finalize complete sync run scrape rescrape copy deploy submit merge push batch mark ' +
    'label pin unpin accept decline purchase').split(' '),
);
export function isMcpMutation(tool) {
  if (!tool.startsWith('mcp__') || tool.includes('brainlink')) return false;
  const words = tool.split(/__|\._/).pop().toLowerCase().split(/[-_.]/);
  if (words.some((w) => PLUMBING.has(w))) return false;
  for (const word of words) {
    if (READ_VERBS.has(word)) return false;
    if (WRITE_VERBS.has(word)) return true;
  }
  return false;
}

export function failOpen(fn) {
  try {
    fn();
  } catch {
    /* fail open: no output */
  }
  process.exit(0);
}

// The domain board (board.mjs) keeps state per session and domain: a session
// whose hooks run in folders naming different domains keeps a cursor and a
// refusal for each.
export const boardKey = (sid, domain) => `${sid}-${domain.replace(/[^\w-]/g, '_').slice(0, 64)}`;
export const boardFile = (sid, domain) => (process.env.CLAUDE_PLUGIN_DATA ? join(process.env.CLAUDE_PLUGIN_DATA, `board-${boardKey(sid, domain)}.json`) : null);
export const boardHost = () => hostname().replace(/\.local$/, '') || 'host';
// get_started takes an `agent` of at most 80 characters, and a board label
// is passed as one (#834).
const LABEL_MAX = 80;
// A stored board label, kept only while it fits.
export const keptLabel = (s) => (typeof s === 'string' && s.length <= LABEL_MAX ? s : undefined);
// A new session's board label: host/first 8 of the session id, the host cut
// so the label fits.
export const boardLabel = (sid) => `${boardHost().slice(0, LABEL_MAX - 9)}/${sid.slice(0, 8)}`;
// The label SessionStart passes as get_started's `agent` (#834): the one
// board.mjs stored at this session's first start, kept after that (the
// hostname drifts between networks, and the harness keeps its session id
// across --resume), else the one it will store. Null without a usable
// session id.
export function sessionLabel(sid, domain) {
  if (!sid || !/^[\w-]+$/.test(sid)) return null;
  try {
    const kept = keptLabel(JSON.parse(readFileSync(boardFile(sid, domain), 'utf8')).session);
    if (kept) return kept;
  } catch {
    /* no state yet, or unreadable: a fresh label */
  }
  return boardLabel(sid);
}
