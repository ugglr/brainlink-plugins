"""Own-skill sync: each SKILL.md under create_dir is one Brainlink skill page.

One page per skill, slug = the skill name, body = the whole file. Never deletes on
either side. Each skill has an explicit recorded mode (Mode); what to do next is a
pure function of (local file, remote page, record): `decide`.
"""
import hashlib
import contextlib
import json
import os
import re
import threading
import time
import unicodedata
import uuid
from enum import Enum
from pathlib import Path
from typing import NamedTuple, Optional

from . import client

MARKER = "hermesSync"          # page property that says "this page is a synced own skill"
BUDGET_S = 10.0
STATE_FILE = "brainlink-skills.json"
LOCK_FILE = "brainlink-skills.lock"       # flock: state file load/save, across processes
SYNC_LOCK_FILE = "brainlink-skills.sync.lock"   # flock, non-blocking: one sync at a time
SKILLS_DIR = "skills-brainlink"   # under hermes_home; setup points skills.create_dir here
_SLUG_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,119}$")


class Mode(Enum):
    """Per-skill sync state, stored in the state file."""
    SYNCED = "synced"
    DETACHED = "detached"      # deleted on one side: no longer synced, nothing deleted
    COLLISION = "collision"    # the slug belongs to a page that is not ours; decided again every run


class Action(Enum):
    NOOP = "noop"
    CREATE = "create"
    UPDATE = "update"          # local changed, remote did not
    CONFLICT = "conflict"      # both changed: local wins, page history keeps the remote edit
    PULL = "pull"              # remote changed, local did not
    DOWNLOAD = "download"      # remote only, no record
    DETACH = "detach"
    COLLIDE = "collide"
    ADOPT = "adopt"            # my own marked page, no record: take it into sync


class Local(NamedTuple):
    path: Path
    hash: str


class Remote(NamedTuple):
    updated_at: str
    owned: bool                # carries our marker AND the server says it is mine


class Record(NamedTuple):
    mode: Mode
    path: str
    hash: str
    updated_at: str


def decide(local: Optional[Local], remote: Optional[Remote], rec: Optional[Record]) -> Action:
    if rec is not None and rec.mode is Mode.DETACHED:
        return Action.NOOP
    if rec is None or rec.mode is Mode.COLLISION:
        # Nothing is synced yet (or a collision may have cleared): decide again from scratch.
        if local and remote is None:
            return Action.CREATE
        if local and remote.owned:
            return Action.ADOPT
        if local:
            return Action.COLLIDE
        if rec is None and remote and remote.owned:
            return Action.DOWNLOAD
        return Action.NOOP
    if not local or not remote:
        return Action.DETACH
    if not remote.owned:
        return Action.DETACH                     # the slug now belongs to someone else's page
    l_changed = local.hash != rec.hash
    if rec.updated_at == "" and remote.updated_at != "":
        # Starting version unknown (a create receipt without updatedAt): not "remote changed".
        return Action.UPDATE if l_changed else Action.PULL
    r_changed = remote.updated_at != rec.updated_at
    if l_changed and r_changed:
        return Action.CONFLICT
    if l_changed:
        return Action.UPDATE
    return Action.PULL if r_changed else Action.NOOP


def slugify(name: str) -> str:
    """Brainlink's normalizeSlug (backend/src/memory/normalizeSlug.ts), step for step."""
    t = unicodedata.normalize("NFKC", name).lower().strip()
    t = re.sub(r"[\s_.]+", "-", t)
    t = re.sub(r"[^a-z0-9-]", "", t)
    return re.sub(r"-+", "-", t).strip("-")


def skill_name(text: str, fallback: str) -> str:
    """The frontmatter `name`, else the fallback (the directory name)."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for ln in lines[1:]:
            if ln.strip() == "---":
                break
            k, sep, v = ln.partition(":")
            if sep and k.strip() == "name" and v.strip().strip("\"'"):
                return v.strip().strip("\"'")
    return fallback


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def scan(create_dir: Path, skipped: Optional[list] = None) -> dict:
    """slug -> Local for every SKILL.md under create_dir (first path wins on a repeat).
    A name that normalizes to nothing falls back to the directory name; if that is empty
    too, the skill is skipped and its directory name goes to `skipped`."""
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
            slug = slugify(skill_name(data.decode("utf-8", "replace"), p.parent.name)) or slugify(p.parent.name)
            if _SLUG_OK.match(slug):
                found.setdefault(slug, Local(p, _hash(data)))
            elif skipped is not None:
                skipped.append(p.parent.name)
    return found


_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _state_lock(home: Path):
    """Short critical sections only (state file load, save, take_pending): threads and processes."""
    with _THREAD_LOCK:
        try:
            import fcntl
            home.mkdir(parents=True, exist_ok=True)
            f = open(home / LOCK_FILE, "a")
        except (ImportError, OSError):
            yield                                  # no flock here: threads still serialize
            return
        with f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


def _read_all(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) and raw.get("version") == 2 else {"version": 2, "scopes": {}}
    except (OSError, ValueError):
        return {"version": 2, "scopes": {}}


def _scope_key(url: str, domain: str) -> str:
    return f"{url}|{domain}"


def _load(path: Path, scope: str) -> dict:
    """One (url, domain) scope: its records, pending notices, and the key a read-only refusal was seen for."""
    raw = _read_all(path).get("scopes", {}).get(scope, {})
    try:
        recs = {s: Record(Mode(r["mode"]), r["path"], r["hash"], r["updated_at"])
                for s, r in raw.get("skills", {}).items()}
    except (KeyError, ValueError, TypeError, AttributeError):
        recs = {}
    return {"skills": recs, "pending": list(raw.get("pending", [])), "read_only_key": raw.get("read_only_key", "")}


def _save(path: Path, scope: str, st: dict) -> None:
    allst = _read_all(path)
    allst["scopes"][scope] = {
        "pending": st["pending"], "read_only_key": st["read_only_key"],
        "skills": {s: {"mode": r.mode.value, "path": r.path, "hash": r.hash, "updated_at": r.updated_at}
                   for s, r in st["skills"].items()}}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(allst, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _key_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def take_pending(url: str, domain: str, hermes_home: str) -> str:
    """Notices left by earlier runs (collisions, detaches, a background sync), as one line; clears them."""
    try:
        path, scope = Path(hermes_home) / STATE_FILE, _scope_key(url, domain)
        with _state_lock(Path(hermes_home)):
            st = _load(path, scope)
            if not st["pending"]:
                return ""
            line = f"[Brainlink skills: {'; '.join(st['pending'])}.]"
            st["pending"] = []
            _save(path, scope, st)
        return line
    except Exception:
        return ""


def _write_atomic(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".SKILL.md.tmp")
    tmp.write_bytes(text.encode())
    os.replace(tmp, path)
    return _hash(text.encode())


class _OutOfTime(Exception):
    pass


class _TooOld(Exception):
    pass


def sync(url: str, key: str, domain: str, agent: str, hermes_home: str,
         budget_s: float = BUDGET_S, clock=time.monotonic) -> None:
    """Run one sync of <hermes_home>/skills-brainlink. Never raises, never deletes.

    Every notice goes to the state file's pending list; the provider shows it at the
    next prompt build or session start (take_pending). Notices about collisions,
    detaches and conflicts are made once: when a record changes."""
    try:
        with _sync_slot(Path(hermes_home)) as free:
            if free:                             # else a sync is running: the next start catches up
                _sync(url, key, domain, agent, Path(hermes_home), budget_s, clock)
    except Exception as e:  # fails open
        _note(Path(hermes_home), url, domain, f"sync skipped ({type(e).__name__})")


_SYNC_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _sync_slot(home: Path):
    """Non-blocking: yields True when this call holds the one sync slot, False when another sync runs."""
    if not _SYNC_THREAD_LOCK.acquire(blocking=False):      # works everywhere, flock or not
        yield False
        return
    try:
        try:
            import fcntl
            home.mkdir(parents=True, exist_ok=True)
            f = open(home / SYNC_LOCK_FILE, "a")
        except (ImportError, OSError):
            yield True
            return
        with f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        _SYNC_THREAD_LOCK.release()


def _note(home: Path, url: str, domain: str, text: str) -> None:
    try:
        scope = _scope_key(url, domain)
        with _state_lock(home):
            st = _load(home / STATE_FILE, scope)
            st["pending"].append(text)
            _save(home / STATE_FILE, scope, st)
    except Exception:
        pass


def _sync(url, key, domain, agent, home, budget_s, clock) -> None:
    deadline = clock() + budget_s
    state_path, scope = home / STATE_FILE, _scope_key(url, domain)
    create_dir = home / SKILLS_DIR
    with _state_lock(home):
        st = _load(state_path, scope)
    if st["read_only_key"] == _key_id(key):
        return                                   # said once; a different key tries again
    notes = []                                   # this sync's new notices; the file's pending list is not ours to rewrite
    saved = [0]

    def call(name, args):
        left = deadline - clock()
        if left <= 0.1:
            raise _OutOfTime()
        return client.call_tool(url, key, name, {**args, "domain": domain}, timeout=left)

    def save():
        """Our records and key, plus only the notices added since the last save, on top of
        whatever pending the file holds now (take_pending may have shown and cleared some)."""
        with _state_lock(home):
            cur = _load(state_path, scope)
            _save(state_path, scope, {"skills": st["skills"], "read_only_key": st["read_only_key"],
                                      "pending": cur["pending"] + notes[saved[0]:]})
            saved[0] = len(notes)

    def finish():
        if st["skills"] or notes or st["read_only_key"] or saved[0]:
            save()

    try:
        listing = call("list_pages", {"kind": "skill"}).get("items", [])
        remotes = {i["slug"]: Remote(i.get("updatedAt", ""),
                                     bool((i.get("properties") or {}).get(MARKER)) and i.get("mine") is True)
                   for i in listing if isinstance(i, dict) and "slug" in i}
    except _OutOfTime:
        return
    except client.Rejected:
        notes.append("sync stopped: Brainlink rejected the API key")
        return finish()
    except client.ReadOnly:
        notes.append("sync stopped: this API key is read-only, so skills are not synced")
        st["read_only_key"] = _key_id(key)
        return finish()
    except (client.Unreachable, client.BadReply):
        return                                   # nothing to say about an outage; the next run retries

    skipped = []
    locals_ = scan(create_dir, skipped)
    for name in skipped:
        notes.append(f"skill in '{name}' was not synced: its name has no usable letters or digits")
    recs = st["skills"]
    failed, out_of_time, stopped = 0, False, False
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
        except _TooOld:
            notes.append("this Brainlink server is too old for skill sync (needs page ownership); skills are not synced")
            stopped = True
            break
        except client.Rejected:
            notes.append("sync stopped: Brainlink rejected the API key")
            stopped = True
            break
        except client.ReadOnly:
            notes.append("sync stopped: this API key is read-only, so skills are not synced")
            st["read_only_key"] = _key_id(key)
            stopped = True
            break
        except (client.Unreachable, client.BadReply, OSError):
            failed += 1
            continue
        if note:
            notes.append(note)
        save()
    if out_of_time:
        notes.append("sync stopped at its time budget, the rest runs next time")
    if failed:
        notes.append(f"{failed} skill{'s' if failed != 1 else ''} could not sync and will retry")
    finish()


def _not_owner(e) -> bool:
    return isinstance(e, client.BadReply) and e.status in (403, 409)


def _apply(action, slug, local, remote, rec, recs, call, agent, create_dir) -> str:
    """Do one action; returns a notice ('' for none). Raises on a failed call, leaving the record as it was."""
    was_collision = rec is not None and rec.mode is Mode.COLLISION
    if action is Action.CREATE:
        text = local.path.read_text(encoding="utf-8", errors="replace")
        name = skill_name(text, local.path.parent.name)
        try:
            page = call("create_page", {"slug": slug, "title": name[:200] or slug, "kind": "skill",
                                        "content": text, "properties": {MARKER: True}, "agent": agent})
        except client.BadReply as e:
            if _not_owner(e):    # 409: a page (maybe another kind, or a racing process) holds the slug
                recs[slug] = Record(Mode.COLLISION, str(local.path), local.hash, "")
                return "" if was_collision else (
                    f"skill '{slug}' was not synced: its page name is taken by a page that is not yours or of another kind")
            raise
        if not page.get("updatedAt"):    # a server older than Brainlink #891: no `mine`, it would detach next run
            raise _TooOld()
        recs[slug] = Record(Mode.SYNCED, str(local.path), local.hash, page["updatedAt"])
        return ""
    if action is Action.COLLIDE:
        recs[slug] = Record(Mode.COLLISION, str(local.path), local.hash, "")
        return "" if was_collision else (
            f"skill '{slug}' was not synced: a page with that name exists and is not yours")
    if action is Action.DETACH:
        recs[slug] = Record(Mode.DETACHED, rec.path, rec.hash, rec.updated_at)
        what = ("its page is no longer yours (the name now belongs to someone else's page)"
                if remote is not None and local is not None else "it was deleted on one side")
        return (f"skill '{slug}' is no longer synced: {what}; nothing was deleted "
                f"(to re-attach, delete its entry from the state file)")
    if action is Action.ADOPT:
        text = local.path.read_text(encoding="utf-8", errors="replace")
        page = call("get_page", {"slugOrId": slug})
        if page.get("content") == text:
            recs[slug] = Record(Mode.SYNCED, str(local.path), local.hash, page.get("updatedAt", remote.updated_at))
            return ""
        action = Action.CONFLICT                 # different: local wins, the page history keeps the other edit
    if action in (Action.UPDATE, Action.CONFLICT):
        text = local.path.read_text(encoding="utf-8", errors="replace")
        args = {"slugOrId": slug, "content": text, "agent": agent}
        if action is Action.UPDATE and rec.updated_at:   # "" = version unknown: nothing to guard with
            args["expectedUpdatedAt"] = rec.updated_at
        try:
            page = call("update_page", args)
        except client.BadReply as e:
            if e.status == 403:
                recs[slug] = Record(Mode.COLLISION, str(local.path), local.hash, "")
                return "" if was_collision else f"skill '{slug}' was not synced: you are not the owner of its page"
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
