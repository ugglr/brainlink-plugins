"""Own-skill sync: each SKILL.md under create_dir is one Brainlink skill page.

One page per skill, slug = the skill name, body = the whole file. Never deletes on
either side. Each skill has an explicit recorded mode (Mode); what to do next is a
pure function of (local file, remote page, record): `decide`.
"""
import hashlib
import json
import os
import re
import time
from enum import Enum
from pathlib import Path
from typing import NamedTuple, Optional

from . import client

MARKER = "hermesSync"          # page property that says "this page is a synced own skill"
BUDGET_S = 10.0
STATE_FILE = "brainlink-skills.json"
_SLUG_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,119}$")


class Mode(Enum):
    """Per-skill sync state, stored in the state file."""
    SYNCED = "synced"
    DETACHED = "detached"      # deleted on one side: no longer synced, nothing deleted
    COLLISION = "collision"    # the slug belongs to a page we do not own, or is unrecorded


class Action(Enum):
    NOOP = "noop"
    CREATE = "create"
    UPDATE = "update"          # local changed, remote did not
    CONFLICT = "conflict"      # both changed: local wins, page history keeps the remote edit
    PULL = "pull"              # remote changed, local did not
    DOWNLOAD = "download"      # remote only, no record
    DETACH = "detach"
    COLLIDE = "collide"


class Local(NamedTuple):
    path: Path
    hash: str


class Remote(NamedTuple):
    updated_at: str
    owned: bool                # carries our marker


class Record(NamedTuple):
    mode: Mode
    path: str
    hash: str
    updated_at: str


def decide(local: Optional[Local], remote: Optional[Remote], rec: Optional[Record]) -> Action:
    if rec is None:
        if local and remote is None:
            return Action.CREATE
        if local and remote:
            return Action.COLLIDE
        if remote and remote.owned:
            return Action.DOWNLOAD
        return Action.NOOP
    if rec.mode is not Mode.SYNCED:
        return Action.NOOP
    if not local or not remote:
        return Action.DETACH
    l_changed, r_changed = local.hash != rec.hash, remote.updated_at != rec.updated_at
    if l_changed and r_changed:
        return Action.CONFLICT
    if l_changed:
        return Action.UPDATE
    return Action.PULL if r_changed else Action.NOOP


def slugify(name: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", name.lower())).strip("-")[:120]


def parse(text: str, fallback: str) -> dict:
    """name and description from the frontmatter; the first body line stands in for a missing description."""
    out = {}
    lines = text.splitlines()
    body = lines
    if lines and lines[0].strip() == "---":
        end = next((i for i, ln in enumerate(lines[1:], 1) if ln.strip() == "---"), None)
        if end:
            for ln in lines[1:end]:
                k, sep, v = ln.partition(":")
                if sep and k.strip() in ("name", "description"):
                    out[k.strip()] = v.strip().strip("\"'")
            body = lines[end + 1:]
    name = out.get("name") or fallback
    desc = out.get("description") or next((x.strip() for x in body if x.strip() and not x.startswith("#")), "")
    return {"name": name, "description": desc}


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def scan(create_dir: Path) -> dict:
    """slug -> Local for every SKILL.md under create_dir (first path wins on a repeat)."""
    found = {}
    if not create_dir.is_dir():
        return found
    for root, dirs, files in os.walk(create_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        if "SKILL.md" in files:
            p = Path(root) / "SKILL.md"
            try:
                data = p.read_bytes()
            except OSError:
                continue
            slug = slugify(parse(data.decode("utf-8", "replace"), p.parent.name)["name"])
            if _SLUG_OK.match(slug):
                found.setdefault(slug, Local(p, _hash(data)))
    return found


def _load(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text())
        recs = {s: Record(Mode(r["mode"]), r["path"], r["hash"], r["updated_at"])
                for s, r in raw.get("skills", {}).items()}
        return {"skills": recs, "pending": list(raw.get("pending", []))}
    except (OSError, ValueError, KeyError, TypeError):
        return {"skills": {}, "pending": []}


def _save(path: Path, st: dict) -> None:
    data = {"version": 1, "pending": st["pending"],
            "skills": {s: {"mode": r.mode.value, "path": r.path, "hash": r.hash, "updated_at": r.updated_at}
                       for s, r in st["skills"].items()}}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def _write_atomic(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".SKILL.md.tmp")
    tmp.write_bytes(text.encode())
    os.replace(tmp, path)
    return _hash(text.encode())


class _OutOfTime(Exception):
    pass


def sync(url: str, key: str, domain: str, agent: str, hermes_home: str, create_dir: str,
         budget_s: float = BUDGET_S, drain_pending: bool = True, clock=time.monotonic) -> str:
    """Run one sync. Returns one notice line ('' when there is nothing to say). Never raises.

    Notices about collisions, detaches and conflicts are said once: when the record
    changes. A run that cannot say them (session end) keeps them in the state file for
    the next start."""
    try:
        return _sync(url, key, domain, agent, Path(hermes_home), Path(create_dir), budget_s, drain_pending, clock)
    except Exception as e:  # fails open
        return f"[Brainlink skills: sync skipped ({type(e).__name__}).]"


def _sync(url, key, domain, agent, home, create_dir, budget_s, drain_pending, clock) -> str:
    deadline = clock() + budget_s
    state_path = home / STATE_FILE
    st = _load(state_path)
    notes = []
    if drain_pending:
        notes += st["pending"]
        st["pending"] = []

    def call(name, args):
        left = deadline - clock()
        if left <= 0.1:
            raise _OutOfTime()
        return client.call_tool(url, key, name, {**args, "domain": domain}, timeout=left)

    failed, out_of_time = 0, False
    try:
        listing = call("list_pages", {"kind": "skill"}).get("items", [])
        remotes = {i["slug"]: Remote(i.get("updatedAt", ""), bool((i.get("properties") or {}).get(MARKER)))
                   for i in listing if isinstance(i, dict) and "slug" in i}
    except _OutOfTime:
        return "[Brainlink skills: sync skipped (out of time).]"
    except (client.Rejected, client.Unreachable, client.BadReply):
        return "[Brainlink skills: sync skipped, Brainlink did not answer.]"

    locals_ = scan(create_dir)
    recs = st["skills"]
    for slug in sorted(set(locals_) | {s for s, r in remotes.items() if r.owned} | set(recs)):
        local, remote, rec = locals_.get(slug), remotes.get(slug), recs.get(slug)
        action = decide(local, remote, rec)
        if action is Action.NOOP:
            continue
        try:
            note = _apply(action, slug, local, remote, rec, recs, call, agent, create_dir)
        except _OutOfTime:
            out_of_time = True
            break
        except (client.Rejected, client.Unreachable):
            failed += 1
            continue
        except client.BadReply:
            failed += 1
            continue
        except OSError:
            failed += 1
            continue
        if note:
            notes.append(note)
        _save(state_path, st)
    transient = []
    if out_of_time:
        transient.append("sync stopped at its time budget, the rest runs next time")
    if failed:
        transient.append(f"{failed} skill{'s' if failed != 1 else ''} could not sync and will retry")
    if drain_pending:
        notes += transient
    else:
        # No prompt to put these in: keep them for the next start.
        st["pending"] += notes
        notes = []
    if recs or st["pending"]:
        _save(state_path, st)
    return f"[Brainlink skills: {'; '.join(notes)}.]" if notes else ""


def _apply(action, slug, local, remote, rec, recs, call, agent, create_dir) -> str:
    """Do one action; returns a notice ('' for none). Raises on a failed call, leaving the record as it was."""
    if action is Action.CREATE:
        text = local.path.read_text(errors="replace")
        meta = parse(text, local.path.parent.name)
        try:
            page = call("create_page", {"slug": slug, "title": meta["name"][:200] or slug, "kind": "skill",
                                        "content": text, "properties": {MARKER: True}, "agent": agent})
        except client.BadReply as e:
            if e.status in (403, 409):
                recs[slug] = Record(Mode.COLLISION, str(local.path), local.hash, "")
                return f"skill '{slug}' was not synced: that page name belongs to a page you do not own or of another kind"
            raise
        recs[slug] = Record(Mode.SYNCED, str(local.path), local.hash, _updated(call, slug, page))
        return ""
    if action is Action.COLLIDE:
        recs[slug] = Record(Mode.COLLISION, str(local.path), local.hash, "")
        return f"skill '{slug}' was not synced: a page with that name already exists and was not synced from this machine"
    if action is Action.DETACH:
        recs[slug] = Record(Mode.DETACHED, rec.path, rec.hash, rec.updated_at)
        return f"skill '{slug}' was deleted on one side and is no longer synced; nothing was deleted"
    if action in (Action.UPDATE, Action.CONFLICT):
        text = local.path.read_text(errors="replace")
        args = {"slugOrId": slug, "content": text, "agent": agent}
        if action is Action.UPDATE:
            args["expectedUpdatedAt"] = rec.updated_at
        try:
            page = call("update_page", args)
        except client.BadReply as e:
            if e.status == 403:
                recs[slug] = Record(Mode.COLLISION, str(local.path), local.hash, "")
                return f"skill '{slug}' was not synced: you are not the owner of its page"
            raise
        recs[slug] = Record(Mode.SYNCED, str(local.path), local.hash, page.get("updatedAt", ""))
        return (f"skill '{slug}' changed in both places: your local file was kept as the page "
                f"(the other edit is in the page history)") if action is Action.CONFLICT else ""
    # PULL and DOWNLOAD both write the page body to a file.
    page = call("get_page", {"slugOrId": slug})
    if page.get("kind") != "skill" or not isinstance(page.get("content"), str):
        raise client.BadReply("not a skill page")
    path = local.path if action is Action.PULL else Path(create_dir) / "brainlink" / slug / "SKILL.md"
    h = _write_atomic(path, page["content"])
    recs[slug] = Record(Mode.SYNCED, str(path), h, page.get("updatedAt", ""))
    return ""


def _updated(call, slug, created) -> str:
    # create_page's receipt carries no updatedAt: read it from the list-free get_page metadata.
    if created.get("updatedAt"):
        return created["updatedAt"]
    meta = call("get_page", {"slugOrId": slug, "ifChangedSince": "2999-01-01T00:00:00Z"})
    return meta.get("updatedAt", "")
