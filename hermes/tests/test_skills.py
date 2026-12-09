import itertools
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import test_provider  # noqa: F401  (stubs agent.memory_provider and loads the package)
from brainlink_hermes import client, skills  # noqa: E402
from brainlink_hermes.skills import Action, Local, Mode, Record, Remote  # noqa: E402


class FakeBrain:
    """In-memory pages behind the real tool names and error shapes."""
    def __init__(self):
        self.pages = {}      # slug -> dict
        self.calls = []
        self.tick = itertools.count(1)
        self.foreign = set()  # slugs another owner holds: updates are refused
        self.slow = 0.0
        self.old_server = False   # no `mine` field
        self.receipt_updated_at = True
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["content-length"])))
                p = req["params"]
                fake.calls.append((p["name"], p["arguments"]))
                if fake.slow:
                    import time; time.sleep(fake.slow)
                out, err = fake.tool(p["name"], p["arguments"])
                res = {"content": [{"type": "text", "text": json.dumps(out)}]}
                if err:
                    res["isError"] = True
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                self.wfile.write(("event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": 1, "result": res}) + "\n\n").encode())
        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/mcp"
        threading.Thread(target=lambda: self.srv.serve_forever(poll_interval=0.01), daemon=True).start()

    def stamp(self):
        return f"2026-12-09T10:00:{next(self.tick):02d}.000Z"

    def put(self, slug, content, owned=True, kind="skill", mine=True):
        """owned = carries the marker; mine = the server says the caller wrote it."""
        self.pages[slug] = {"slug": slug, "content": content, "kind": kind, "updatedAt": self.stamp(),
                            **({"mine": True} if mine else {}), "properties": {skills.MARKER: True} if owned else {}}

    def tool(self, name, a):
        if name == "create_page" and getattr(self, "read_only", False):
            return {"message": "read-only key", "statusCode": 403, "code": "key_read_only"}, True
        if name == "list_pages" and getattr(self, "dead_key", False):
            return {"message": "unknown key", "code": "key_unknown"}, True
        if name == "list_pages":
            return {"items": [{"slug": s, "kind": p["kind"], "updatedAt": p["updatedAt"],
                               **({"mine": True} if p.get("mine") and not self.old_server else {}),
                               **({"properties": p["properties"]} if p["properties"] else {})}
                              for s, p in self.pages.items() if p["kind"] == a.get("kind", p["kind"])]}, False
        if name == "get_page":
            p = self.pages.get(a["slugOrId"])
            return ({"found": False}, False) if not p else ({**p}, False)
        if name == "create_page":
            if a["slug"] in self.pages:
                return {"message": f"page slug '{a['slug']}' is already taken in this workspace", "statusCode": 409}, True
            self.put(a["slug"], a["content"], owned=bool(a.get("properties", {}).get(skills.MARKER)), kind=a["kind"])
            r = {"slug": a["slug"], "kind": a["kind"], "created": True}
            if self.receipt_updated_at:    # Brainlink #891
                r["updatedAt"] = self.pages[a["slug"]]["updatedAt"]
            return r, False
        if name == "update_page":
            p = self.pages[a["slugOrId"]]
            if a["slugOrId"] in self.foreign:
                return {"message": "skill pages need owner", "statusCode": 403}, True
            if getattr(self, "read_only", False):
                return {"message": "read-only key", "statusCode": 403, "code": "key_read_only"}, True
            if "expectedUpdatedAt" in a and a["expectedUpdatedAt"] != p["updatedAt"]:
                return {"message": "page changed since you read it", "statusCode": 409}, True
            p["content"], p["updatedAt"] = a["content"], self.stamp()
            return {"slug": a["slugOrId"], "updatedAt": p["updatedAt"]}, False
        return {"message": "no tool"}, True

    def count(self, name):
        return sum(1 for n, _ in self.calls if n == name)

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


def skill_text(name, desc="Use when testing.", body="steps"):
    return f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\n{body}\n"


class SkillsTest(unittest.TestCase):
    def setUp(self):
        self.brain = FakeBrain()
        self.addCleanup(self.brain.close)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        self.dir = self.home / skills.SKILLS_DIR
        self.dir.mkdir()
        self.domain = "d"

    def run_sync(self, key="k", **kw):
        """One sync; returns the notice line it left (the provider shows it later)."""
        skills.sync(self.brain.url, key, self.domain, "hermes/abc123", str(self.home), **kw)
        return skills.take_pending(self.brain.url, self.domain, str(self.home))

    def write(self, slug, text, sub=None):
        p = self.dir / (sub or slug) / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def rec(self, slug, domain=None):
        return skills._load(self.home / skills.STATE_FILE, skills._scope_key(self.brain.url, domain or self.domain))["skills"].get(slug)

    # --- decide: the table, as a pure function ---
    def test_decide_table(self):
        L, L2 = Local(Path("x"), "h1"), Local(Path("x"), "h2")
        R, R2, F = Remote("t1", True), Remote("t2", True), Remote("t1", False)
        S = lambda: Record(Mode.SYNCED, "x", "h1", "t1")
        C = Record(Mode.COLLISION, "x", "h1", "")
        U = lambda: Record(Mode.SYNCED, "x", "h1", "")      # starting version unknown
        cases = [
            (L, None, None, Action.CREATE), (L, F, None, Action.COLLIDE), (L, R, None, Action.ADOPT),
            (None, R, None, Action.DOWNLOAD), (None, F, None, Action.NOOP), (None, None, None, Action.NOOP),
            (L2, R, S(), Action.UPDATE), (L, R2, S(), Action.PULL), (L2, R2, S(), Action.CONFLICT),
            (L, R, S(), Action.NOOP), (None, R, S(), Action.DETACH), (L, None, S(), Action.DETACH),
            (None, None, S(), Action.DETACH),
            (L2, R, U(), Action.UPDATE), (L, R, U(), Action.PULL),
            # my page was deleted and a teammate reused the slug
            (L, F, S(), Action.DETACH), (L2, F, S(), Action.DETACH),
            (L2, R2, Record(Mode.DETACHED, "x", "h1", "t1"), Action.NOOP),
            # a collision is decided again every run
            (L, None, C, Action.CREATE), (L, R, C, Action.ADOPT), (L, F, C, Action.COLLIDE), (None, R, C, Action.NOOP),
        ]
        for local, remote, rec, want in cases:
            self.assertEqual(skills.decide(local, remote, rec), want, (local, remote, rec))

    # --- each row against the fake server ---
    def test_create(self):
        self.write("alpha", skill_text("alpha"))
        self.assertEqual(self.run_sync(), "")
        page = self.brain.pages["alpha"]
        self.assertEqual(page["content"], skill_text("alpha"))
        self.assertEqual(page["kind"], "skill")
        self.assertTrue(page["properties"][skills.MARKER])
        args = next(a for n, a in self.brain.calls if n == "create_page")
        self.assertEqual((args["slug"], args["title"], args["domain"]), ("alpha", "alpha", "d"))
        self.assertEqual(self.brain.count("get_page"), 0)        # no extra read for updatedAt
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)
        self.assertEqual(self.rec("alpha").updated_at, self.brain.pages["alpha"]["updatedAt"])

    def unknown_version(self, slug):
        """Make the record look like one whose starting version is unknown."""
        p = self.home / skills.STATE_FILE
        raw = json.loads(p.read_text())
        raw["scopes"][skills._scope_key(self.brain.url, self.domain)]["skills"][slug]["updated_at"] = ""
        p.write_text(json.dumps(raw))

    def test_receipt_without_updated_at_means_old_server_records_nothing_and_stops(self):
        self.brain.receipt_updated_at = False
        self.write("alpha", skill_text("alpha"))
        self.write("beta", skill_text("beta"))
        note = self.run_sync()
        self.assertIn("too old for skill sync", note)
        self.assertEqual(self.brain.count("create_page"), 1)     # stopped at the first
        self.assertIsNone(self.rec("alpha"))
        self.assertEqual(note.count("too old"), 1)

    def test_create_uses_receipt_updated_at_when_present(self):
        self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.assertEqual(self.rec("alpha").updated_at, self.brain.pages["alpha"]["updatedAt"])
        self.brain.calls.clear()
        self.run_sync()
        self.assertEqual([n for n, _ in self.brain.calls], ["list_pages"])

    def test_empty_updated_at_settles_on_the_next_run_without_data_loss(self):
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.unknown_version("alpha")
        self.run_sync()                                  # PULL of the identical body
        self.assertEqual(p.read_text(), skill_text("alpha"))
        self.assertEqual(self.rec("alpha").updated_at, self.brain.pages["alpha"]["updatedAt"])
        self.brain.calls.clear()
        self.run_sync()
        self.assertEqual([n for n, _ in self.brain.calls], ["list_pages"])

    def test_unknown_version_local_edit_updates_without_notice_or_guard(self):
        self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.unknown_version("alpha")
        self.write("alpha", skill_text("alpha", body="edited"))
        self.assertEqual(self.run_sync(), "")
        update = next(a for n, a in self.brain.calls if n == "update_page")
        self.assertNotIn("expectedUpdatedAt", update)
        self.assertIn("edited", self.brain.pages["alpha"]["content"])
        self.assertEqual(self.rec("alpha").updated_at, self.brain.pages["alpha"]["updatedAt"])

    def test_synced_page_that_stops_being_mine_detaches_once(self):
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.brain.pages["alpha"].pop("mine")            # teammate reused the slug
        self.brain.pages["alpha"]["content"] = "theirs"
        self.brain.pages["alpha"]["updatedAt"] = self.brain.stamp()
        self.brain.calls.clear()
        note = self.run_sync()
        self.assertIn("no longer yours", note)
        self.assertEqual(self.rec("alpha").mode, Mode.DETACHED)
        self.assertEqual(p.read_text(encoding="utf-8"), skill_text("alpha"))
        self.assertEqual(self.brain.pages["alpha"]["content"], "theirs")
        self.assertEqual(self.brain.count("update_page") + self.brain.count("get_page"), 0)
        self.assertEqual(self.run_sync(), "")

    def test_non_ascii_round_trips_as_utf8(self):
        text = skill_text("aao", body="Smörgåsröra på svenska: åäö ÅÄÖ")
        p = self.write("aao", text)
        p.write_bytes(text.encode("utf-8"))
        self.run_sync()
        self.assertEqual(self.brain.pages["aao"]["content"], text)
        self.brain.pages["aao"]["content"] = text + "ö\n"
        self.brain.pages["aao"]["updatedAt"] = self.brain.stamp()
        self.run_sync()
        self.assertEqual(p.read_bytes().decode("utf-8"), text + "ö\n")

    def test_notice_shown_mid_sync_is_not_shown_again(self):
        self.brain.put("alpha", "someone else's", owned=False)
        self.write("alpha", skill_text("alpha"))         # collision notice
        self.write("beta", skill_text("beta"))
        self.write("gamma", skill_text("gamma"))
        seen = []
        orig = self.brain.tool
        def tool(n, a):
            if n == "create_page" and a["slug"] == "gamma":
                seen.append(skills.take_pending(self.brain.url, self.domain, str(self.home)))
            return orig(n, a)
        self.brain.tool = tool
        skills.sync(self.brain.url, "k", self.domain, "hermes/abc123", str(self.home))
        seen.append(skills.take_pending(self.brain.url, self.domain, str(self.home)))
        seen.append(skills.take_pending(self.brain.url, self.domain, str(self.home)))
        joined = " ".join(seen)
        self.assertEqual(joined.count("'alpha' was not synced"), 1)
        self.assertEqual(seen[-1], "")

    def test_overlapping_syncs_without_fcntl_create_once(self):
        import sys
        old = sys.modules.get("fcntl")
        sys.modules["fcntl"] = None
        def restore():
            if old is None: sys.modules.pop("fcntl", None)
            else: sys.modules["fcntl"] = old
        self.addCleanup(restore)
        self.brain.slow = 0.2
        self.write("alpha", skill_text("alpha"))
        ts = [threading.Thread(target=skills.sync, args=(self.brain.url, "k", self.domain, "a", str(self.home)))
              for _ in range(2)]
        [t.start() for t in ts]; [t.join(10) for t in ts]
        self.assertEqual(self.brain.count("create_page"), 1)
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)

    def test_slugs_match_the_servers_normalize_slug(self):
        for raw, want in [(" D-019 ", "d-019"), ("norban  pricing_policy", "norban-pricing-policy"),
                          ("ci-deploy-prod-v1.5.0", "ci-deploy-prod-v1-5-0"), ("ci-deploy-prod-v15.0", "ci-deploy-prod-v15-0"),
                          ("LT-001 \u2605 Northstar", "lt-001-northstar"), ("---d-019---", "d-019"), ("a   --  b", "a-b"),
                          ("\uff24-\uff10\uff11\uff19", "d-019"), ("\u2605\u2605\u2605", ""), ("   ", ""),
                          ("it's fine", "its-fine")]:
            self.assertEqual(skills.slugify(raw), want, raw)

    def test_empty_name_falls_back_to_dir_name_else_is_skipped_with_a_notice(self):
        self.write("x", skill_text("\u2605\u2605"), sub="My_Dir")
        self.write("y", skill_text("\u2605"), sub="\u2605")
        skipped = []
        self.assertEqual(list(skills.scan(self.dir, skipped)), ["my-dir"])
        self.assertEqual(skipped, ["\u2605"])
        self.assertIn("not synced", self.run_sync())

    def test_overlapping_sync_is_skipped(self):
        self.write("alpha", skill_text("alpha"))
        with skills._sync_slot(self.home) as free:
            self.assertTrue(free)
            self.run_sync()                              # another sync holds the slot
            self.assertEqual(self.brain.calls, [])
        self.run_sync()
        self.assertIn("alpha", self.brain.pages)

    def test_update_local_changed(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        p.write_text(skill_text("alpha", body="v2"))
        self.run_sync()
        self.assertIn("v2", self.brain.pages["alpha"]["content"])
        self.assertIn("expectedUpdatedAt", next(a for n, a in self.brain.calls if n == "update_page"))

    def test_pull_remote_changed(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.brain.put("alpha", skill_text("alpha", body="edited in brainlink"))
        self.assertEqual(self.run_sync(), "")
        self.assertIn("edited in brainlink", p.read_text())
        self.assertEqual(self.rec("alpha").updated_at, self.brain.pages["alpha"]["updatedAt"])

    def test_download_fresh_machine(self):
        self.brain.put("beta", skill_text("beta"))
        self.run_sync()
        p = self.dir / "brainlink" / "beta" / "SKILL.md"
        self.assertEqual(p.read_text(), skill_text("beta"))
        self.assertEqual(self.rec("beta").mode, Mode.SYNCED)

    def test_download_skips_pages_without_the_marker(self):
        self.brain.put("shared", skill_text("shared"), owned=False)
        self.run_sync()
        self.assertFalse((self.dir / "brainlink").exists())
        self.assertEqual(self.brain.count("get_page"), 0)

    def test_teammates_marked_page_is_never_downloaded_or_adopted(self):
        self.brain.put("theirs", skill_text("theirs"), owned=True, mine=False)
        self.write("mine-too", skill_text("mine-too"))
        self.brain.put("mine-too", "teammate body", owned=True, mine=False)
        note = self.run_sync()
        self.assertFalse((self.dir / "brainlink" / "theirs").exists())
        self.assertEqual(self.brain.pages["mine-too"]["content"], "teammate body")   # not overwritten
        self.assertEqual(self.brain.count("get_page") + self.brain.count("update_page"), 0)
        self.assertEqual(self.rec("mine-too").mode, Mode.COLLISION)
        self.assertIn("mine-too", note)

    def test_older_server_without_mine_downloads_and_adopts_nothing(self):
        self.brain.old_server = True
        self.brain.put("beta", skill_text("beta"))
        self.write("alpha", skill_text("alpha"))
        self.brain.put("alpha", skill_text("alpha"))
        self.run_sync()
        self.assertFalse((self.dir / "brainlink").exists())
        self.assertEqual(self.brain.count("get_page") + self.brain.count("update_page"), 0)

    def test_adopt_same_content_records_synced_and_writes_nothing(self):
        self.write("alpha", skill_text("alpha"))
        self.brain.put("alpha", skill_text("alpha"))
        self.assertEqual(self.run_sync(), "")
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)
        self.assertEqual((self.brain.count("create_page"), self.brain.count("update_page")), (0, 0))

    def test_adopt_different_content_local_wins_with_conflict_notice(self):
        self.write("alpha", skill_text("alpha", body="local"))
        self.brain.put("alpha", skill_text("alpha", body="remote"))
        note = self.run_sync()
        self.assertIn("both places", note)
        self.assertIn("local", self.brain.pages["alpha"]["content"])
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)

    def test_lost_state_file_adopts_without_collision(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        (self.home / skills.STATE_FILE).unlink()
        self.assertEqual(self.run_sync(), "")
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)
        self.assertEqual(self.brain.count("update_page"), 0)

    def test_conflict_local_wins_with_notice(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        p.write_text(skill_text("alpha", body="local edit"))
        self.brain.put("alpha", skill_text("alpha", body="remote edit"))
        note = self.run_sync()
        self.assertIn("alpha", note)
        self.assertIn("both places", note)
        self.assertIn("local edit", self.brain.pages["alpha"]["content"])
        self.assertNotIn("expectedUpdatedAt", [a for n, a in self.brain.calls if n == "update_page"][-1])

    def test_detach_when_local_deleted(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        p.unlink()
        note = self.run_sync()
        self.assertIn("alpha", note)
        self.assertIn("re-attach", note)
        self.assertEqual(self.rec("alpha").mode, Mode.DETACHED)
        self.assertIn("alpha", self.brain.pages)           # nothing deleted remotely
        self.assertEqual(self.run_sync(), "")              # noticed once
        self.assertFalse(p.exists())                       # and not recreated

    def test_detach_when_remote_deleted(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        del self.brain.pages["alpha"]
        self.assertIn("alpha", self.run_sync())
        self.assertEqual(self.rec("alpha").mode, Mode.DETACHED)
        self.assertTrue(p.exists())                        # nothing deleted locally
        self.assertEqual(self.run_sync(), "")
        self.assertNotIn("alpha", self.brain.pages)        # never recreated

    def test_reattach_by_deleting_the_state_entry(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        del self.brain.pages["alpha"]
        self.run_sync()
        (self.home / skills.STATE_FILE).unlink()
        self.run_sync()
        self.assertIn("alpha", self.brain.pages)

    def test_collision_with_foreign_page_notices_once_and_changes_nothing(self):
        self.brain.put("alpha", "someone else's", owned=False)
        p = self.write("alpha", skill_text("alpha"))
        self.assertIn("alpha", self.run_sync())
        self.assertEqual(self.brain.pages["alpha"]["content"], "someone else's")
        self.assertEqual(self.rec("alpha").mode, Mode.COLLISION)
        self.assertEqual(self.run_sync(), "")
        self.assertEqual((self.brain.count("update_page"), self.brain.count("create_page")), (0, 0))
        self.assertTrue(p.exists())

    def test_collision_is_not_final_create_once_the_blocker_is_gone(self):
        self.brain.put("alpha", "someone else's", owned=False)
        self.write("alpha", skill_text("alpha"))
        self.run_sync()
        del self.brain.pages["alpha"]
        self.assertEqual(self.run_sync(), "")
        self.assertEqual(self.brain.pages["alpha"]["content"], skill_text("alpha"))
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)

    def test_collision_is_not_final_adopt_once_it_is_mine(self):
        self.brain.put("alpha", skill_text("alpha"), owned=False)
        self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.brain.pages["alpha"]["properties"] = {skills.MARKER: True}     # now marked, and mine
        self.assertEqual(self.run_sync(), "")
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)

    def test_collision_with_page_of_another_kind(self):
        self.brain.put("alpha", "a reference", kind="reference")   # list_pages(kind=skill) hides it
        self.write("alpha", skill_text("alpha"))
        self.assertIn("another kind", self.run_sync())
        self.assertEqual(self.brain.pages["alpha"]["content"], "a reference")
        self.assertEqual(self.rec("alpha").mode, Mode.COLLISION)
        self.assertEqual(self.run_sync(), "")

    def test_update_refused_as_not_owner_is_a_collision(self):
        self.brain.receipt_updated_at = True
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.brain.foreign.add("alpha")
        p.write_text(skill_text("alpha", body="changed"))
        self.assertIn("not the owner", self.run_sync())
        self.assertEqual(self.rec("alpha").mode, Mode.COLLISION)

    def test_second_run_does_nothing(self):
        self.brain.receipt_updated_at = True
        self.write("alpha", skill_text("alpha"))
        self.brain.put("beta", skill_text("beta"))
        self.run_sync()
        self.brain.calls.clear()
        state = (self.home / skills.STATE_FILE).read_text()
        self.assertEqual(self.run_sync(), "")
        self.assertEqual([n for n, _ in self.brain.calls], ["list_pages"])
        self.assertEqual((self.home / skills.STATE_FILE).read_text(), state)

    def test_domain_change_keeps_old_records_and_syncs_the_new_domain(self):
        self.brain.receipt_updated_at = True
        self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.domain = "other"
        self.brain.pages.clear()
        self.assertEqual(self.run_sync(), "")
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)               # created in the new domain
        self.assertIn("alpha", self.brain.pages)
        self.assertEqual(self.rec("alpha", "d").mode, Mode.SYNCED)          # the old scope is untouched
        self.assertEqual(self.brain.calls[-1][1]["domain"], "other")

    # --- keys and failure behaviour ---
    def test_dead_key_stops_with_a_notice(self):
        self.write("alpha", skill_text("alpha"))
        self.brain.dead_key = True
        self.assertIn("rejected", self.run_sync())
        self.assertEqual(self.brain.pages, {})

    def test_read_only_key_stops_with_one_notice_and_no_retry(self):
        self.write("alpha", skill_text("alpha"))
        self.brain.read_only = True
        self.assertIn("read-only", self.run_sync())
        n = len(self.brain.calls)
        self.assertEqual(self.run_sync(), "")
        self.assertEqual(len(self.brain.calls), n)                          # not retried every session
        self.brain.read_only = False
        self.run_sync(key="a new key")                                      # a different key tries again
        self.assertIn("alpha", self.brain.pages)

    def test_unreachable_fails_open(self):
        self.write("alpha", skill_text("alpha"))
        skills.sync("http://127.0.0.1:1/mcp", "k", "d", "a", str(self.home))
        self.assertEqual(skills.take_pending("http://127.0.0.1:1/mcp", "d", str(self.home)), "")

    def test_time_budget_stops_and_says_so(self):
        self.brain.receipt_updated_at = True
        for n in "abc":
            self.write(n, skill_text(n))
        self.brain.slow = 0.25
        out = self.run_sync(budget_s=0.6)
        self.assertIn("time budget", out)
        self.brain.slow = 0
        self.run_sync()      # the rest runs next time, with room
        self.assertEqual(sorted(self.brain.pages), ["a", "b", "c"])

    def test_failed_call_retries_next_run(self):
        self.write("alpha", skill_text("alpha"))
        old = self.brain.tool
        self.brain.tool = lambda n, a: ({"message": "boom", "statusCode": 500}, True) if n == "create_page" else old(n, a)
        self.assertIn("retry", self.run_sync())
        self.assertIsNone(self.rec("alpha"))
        self.brain.tool = old
        self.run_sync()
        self.assertEqual(self.rec("alpha").mode, Mode.SYNCED)

    def test_scan_nested_category_and_name_from_frontmatter(self):
        self.write("x", skill_text("My Skill"), sub="cat/dirname")
        self.assertEqual(list(skills.scan(self.dir)), ["my-skill"])

    def test_corrupt_state_never_raises(self):
        (self.home / skills.STATE_FILE).write_text("{nope")
        self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.assertIn("alpha", self.brain.pages)


class ProviderSyncTest(unittest.TestCase):
    """The provider runs sync off the start path, primary only, and shows its notices later."""
    def env(self, brain, home):
        import os
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ.update({test_provider.bl.KEY_ENV: "k", test_provider.bl.DOMAIN_ENV: "d", test_provider.bl.URL_ENV: brain.url})

    def brain_with_view(self):
        brain = FakeBrain()
        self.addCleanup(brain.close)
        brain.tool_orig = brain.tool
        brain.tool = lambda n, a: ({"workingDomain": {"rules": [{"content": "R1"}]}}, False) if n == "get_started" else brain.tool_orig(n, a)
        return brain

    def test_initialize_does_not_wait_for_sync_and_end_syncs(self):
        brain = self.brain_with_view()
        with tempfile.TemporaryDirectory() as home:
            self.env(brain, home)
            d = Path(home) / skills.SKILLS_DIR / "alpha"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(skill_text("alpha"))
            brain.slow = 0.3
            p = test_provider.bl.BrainlinkProvider()
            import time
            t0 = time.monotonic()
            p.initialize("sess123456", hermes_home=home, agent_context="primary")
            self.assertLess(time.monotonic() - t0, 0.5)            # get_started only, one slow call
            t1 = time.monotonic()
            self.assertIn("R1", p.system_prompt_block())
            self.assertLess(time.monotonic() - t1, 0.2)            # never waits for the running sync
            brain.slow = 0
            p._sync_thread.join(5)
            self.assertIn("alpha", brain.pages)
            (d / "SKILL.md").write_text(skill_text("alpha", body="later"))
            p.on_session_end([])
            self.assertIn("later", brain.pages["alpha"]["content"])

    def test_background_notices_show_at_the_next_prompt_build(self):
        brain = self.brain_with_view()
        brain.put("alpha", "someone else's", owned=False)
        with tempfile.TemporaryDirectory() as home:
            self.env(brain, home)
            d = Path(home) / skills.SKILLS_DIR / "alpha"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(skill_text("alpha"))
            p = test_provider.bl.BrainlinkProvider()
            p.initialize("sess123456", hermes_home=home, agent_context="primary")
            p._sync_thread.join(5)
            out = p.system_prompt_block()
            self.assertIn("[Brainlink skills:", out)
            self.assertIn("alpha", out)
            self.assertEqual(out, p.system_prompt_block())          # stable once shown

    def test_no_sync_outside_primary(self):
        for ctx in ("cron", "subagent", "flush", None):
            brain = self.brain_with_view()
            with tempfile.TemporaryDirectory() as home:
                self.env(brain, home)
                p = test_provider.bl.BrainlinkProvider()
                p.initialize("sess123456", hermes_home=home, agent_context=ctx)
                p.on_session_end([])
                self.assertEqual([n for n, _ in brain.calls], ["get_started"], ctx)

    def test_no_sync_when_get_started_failed(self):
        brain = FakeBrain()
        self.addCleanup(brain.close)
        brain.tool = lambda n, a: ({"message": "nope", "statusCode": 404}, True)
        with tempfile.TemporaryDirectory() as home:
            self.env(brain, home)
            p = test_provider.bl.BrainlinkProvider()
            p.initialize("sess123456", hermes_home=home, agent_context="primary")
            self.assertEqual([n for n, _ in brain.calls], ["get_started"])


if __name__ == "__main__":
    unittest.main()
