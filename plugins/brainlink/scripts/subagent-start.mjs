// SubagentStart: no SessionStart reaches a subagent, so each gets the binding
// rules SessionStart cached for this session. A file read only: no network
// call per subagent.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { readInput, emit, fitView, failOpen, liveRules, sessionLabel, SESSION_CAP_BYTES } from './lib.mjs';

failOpen(() => {
  const input = readInput();
  // Benchmark arms (agent types starting `bench-`) must stay blind to the brain.
  if (String(input.agent_type ?? '').startsWith('bench-')) return;
  const dir = process.env.CLAUDE_PLUGIN_DATA;
  if (!dir || !/^[\w-]+$/.test(input.session_id ?? '')) return;
  const raw = readFileSync(join(dir, `rules-${input.session_id}.json`), 'utf8');
  const { domain, ...rules } = JSON.parse(raw);
  if (rules.workingDomain) rules.workingDomain = { ...rules.workingDomain, rules: liveRules(rules.workingDomain.rules) };
  if (rules.you) rules.you = { ...rules.you, rules: liveRules(rules.you.rules) };
  // #872: the parent's label, so get_started reads the parent's live note as
  // this subagent's own work, not another session's. The session id is
  // checked above, so there always is one.
  const label = sessionLabel(input.session_id, domain);
  const ask = ` Your parent session is '${label}': pass that as agent on get_started, update_project_state and saves tagged handoff.`;
  const header = `Brainlink (${domain}): binding rules for this subagent; where the two sets conflict, the domain's win. Durable findings (a decision, a measurement, a blocker): save them if you have Brainlink tools, else include them in your report.${ask}`;
  emit('SubagentStart', fitView(rules, domain, header, SESSION_CAP_BYTES, label), SESSION_CAP_BYTES);
});
