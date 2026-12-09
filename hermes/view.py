"""Render a get_started view as prompt text: rules first, whole sections, a named cut."""
import json

CAP_BYTES = 12000

RULE_SETS = [
    ("workingDomain.rules", "binding here; they win over you.rules on conflict"),
    ("you.rules", "binding in every domain"),
]
# Listing proposed rules marks them shown to the user, which unlocks the confirm:
# their lines are joined into one section, "proposedRules", kept or cut whole.
PROPOSED = ["proposedRulesHint", "proposedRules", "proposedRulesTotal"]
NEXT = [
    "inbox", "inboxHint",
    "proposedRules",
    "workingDomain.team",
    "workingDomain.pickUpHere", "workingDomain.openThreads", "workingDomain.projects",
    "workingDomain.staleProjects", "you.map", "workingDomain.pointers",
    "workingDomain.checkpoints", "skills", "fromSubagents", "workingDomain.lastWrite",
    "guidance", "workingDomain.alsoLeftOff",
]
# Bookkeeping of the reply, not context.
META = {
    "you.rulesTotal", "you.rulesPrecedence", "workingDomain.slug", "workingDomain.name",
    "workingDomain.rulesTotal", "workingDomain.rulesPrecedence",
    "workingDomain.topGoalsTotal", "workingDomain.hint", "enteredAt", "since", "includeHint",
}


def get_started_call(domain: str, agent: str) -> str:
    return f"get_started({{ domain: '{domain}', agent: '{agent}' }})"


def _rule_line(r) -> str:
    if not isinstance(r, dict) or not isinstance(r.get("content"), str):
        return json.dumps(r)
    note = "; ".join(x for x in (
        r.get("basis") and f"basis: {r['basis']}",
        r.get("scope") and f"scope: {r['scope']}",
        r.get("expiresAt") and f"expires {r['expiresAt']}",
    ) if x)
    text = f"{r['content']} ({note})" if note else r["content"]
    return "- " + text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\n  ")


def _flatten(view: dict) -> dict:
    out = {}
    for k, v in view.items():
        if k in ("you", "workingDomain") and isinstance(v, dict):
            for s, sv in v.items():
                out[f"{k}.{s}"] = sv
        else:
            out[k] = v
    return {k: v for k, v in out.items() if k not in META}


def sections(view: dict) -> list:
    """(name, text) pairs in priority order: the rule sets first, then the rest."""
    flat = _flatten(view)
    out = []
    for name, why in RULE_SETS:
        items = flat.get(name)
        if isinstance(items, list) and items:
            out.append((name, "\n".join([f"{name} ({why}):"] + [_rule_line(r) for r in items])))
    rule_names = {n for n, _ in RULE_SETS}
    text = {n: f"{n}: {json.dumps(v, ensure_ascii=False)}" for n, v in flat.items()}
    proposed = [n for n in PROPOSED if n in flat]
    if proposed:
        text["proposedRules"] = "\n".join(text[n] for n in proposed)
        for n in proposed:
            del flat[n]
        flat["proposedRules"] = None
    order = [n for n in NEXT if n in flat] + [n for n in flat if n not in NEXT and n not in rule_names]
    for n in order:
        out.append((n, text[n]))
    return out


def render(view: dict, domain: str, agent: str, cap: int = CAP_BYTES) -> str:
    header = (f"Brainlink memory for domain '{domain}': this is the result of {get_started_call(domain, agent)}, "
              "already called for you at session start, so do not call it again this session unless you need fresh state. "
              "The rules below are binding; follow them before acting.")
    secs = sections(view)
    rule_names = {n for n, _ in RULE_SETS}
    size = lambda s: len(s.encode("utf-8")) + 1
    for k in range(len(secs), -1, -1):
        body = [header] + [t for _, t in secs[:k]]
        left = [n for n, _ in secs[k:]]
        if left:
            body.append(
                f"[Brainlink: left out to fit the size limit: {', '.join(left)}. "
                f"Call {get_started_call(domain, agent)} to read them"
                + (", and follow the rules before acting" if any(n in rule_names for n in left) else "")
                + ".]")
        if sum(size(x) for x in body) <= cap:
            return "\n".join(body)
    return header
