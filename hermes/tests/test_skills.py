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

    def put(self, slug, content, owned=True, kind="skill"):
        self.pages[slug] = {"slug": slug, "content": content, "kind": kind, "updatedAt": self.stamp(),
                            "properties": {skills.MARKER: True} if owned else {}}

    def tool(self, name, a):
        if name == "list_pages":
            return {"items": [{"slug": s, "kind": p["kind"], "updatedAt": p["updatedAt"],
                               **({"properties": p["properties"]} if p["properties"] else {})}
                              for s, p in self.pages.items() if p["kind"] == a.get("kind", p["kind"])]}, False
        if name == "get_page":
            p = self.pages.get(a["slugOrId"])
            return ({"found": False}, False) if not p else ({**p}, False)
        if name == "create_page":
            if a["slug"] in self.pages:
                return {"message": f"page slug '{a['slug']}' is already taken in this workspace", "statusCode": 409}, True
            self.put(a["slug"], a["content"], owned=bool(a.get("properties", {}).get(skills.MARKER)), kind=a["kind"])
            return {"slug": a["slug"], "kind": a["kind"], "created": True}, False   # no updatedAt, like the real receipt
        if name == "update_page":
            p = self.pages[a["slugOrId"]]
            if a["slugOrId"] in self.foreign:
                return {"message": "skill pages need owner", "statusCode": 403}, True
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
        self.dir = self.home / "skills-brainlink"
        self.dir.mkdir()

    def run_sync(self, **kw):
        return skills.sync(self.brain.url, "k", "d", "hermes/abc123", str(self.home), str(self.dir), **kw)

    def write(self, slug, text, sub=None):
        p = self.dir / (sub or slug) / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def rec(self, slug):
        return skills._load(self.home / skills.STATE_FILE)["skills"].get(slug)

    # --- decide: the table, as a pure function ---
    def test_decide_table(self):
        L, L2 = Local(Path("x"), "h1"), Local(Path("x"), "h2")
        R, R2, F = Remote("t1", True), Remote("t2", True), Remote("t1", False)
        S = lambda: Record(Mode.SYNCED, "x", "h1", "t1")
        cases = [
            (L, None, None, Action.CREATE), (L, F, None, Action.COLLIDE), (L, R, None, Action.COLLIDE),
            (None, R, None, Action.DOWNLOAD), (None, F, None, Action.NOOP), (None, None, None, Action.NOOP),
            (L2, R, S(), Action.UPDATE), (L, R2, S(), Action.PULL), (L2, R2, S(), Action.CONFLICT),
            (L, R, S(), Action.NOOP), (None, R, S(), Action.DETACH), (L, None, S(), Action.DETACH),
            (None, None, S(), Action.DETACH),
            (L2, R2, Record(Mode.DETACHED, "x", "h1", "t1"), Action.NOOP),
            (L2, R2, Record(Mode.COLLISION, "x", "h1", ""), Action.NOOP),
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
        r = self.rec("alpha")
        self.assertEqual((r.mode, r.updated_at), (Mode.SYNCED, page["updatedAt"]))

    def test_update_local_changed(self):
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        p.write_text(skill_text("alpha", body="v2"))
        self.run_sync()
        self.assertIn("v2", self.brain.pages["alpha"]["content"])
        self.assertIn("expectedUpdatedAt", next(a for n, a in self.brain.calls if n == "update_page"))

    def test_pull_remote_changed(self):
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

    def test_download_skips_pages_not_owned(self):
        self.brain.put("shared", skill_text("shared"), owned=False)
        self.run_sync()
        self.assertFalse((self.dir / "brainlink").exists())
        self.assertEqual(self.brain.count("get_page"), 0)

    def test_conflict_local_wins_with_notice(self):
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
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        p.unlink()
        note = self.run_sync()
        self.assertIn("alpha", note)
        self.assertEqual(self.rec("alpha").mode, Mode.DETACHED)
        self.assertIn("alpha", self.brain.pages)           # nothing deleted remotely
        self.assertEqual(self.run_sync(), "")              # noticed once
        self.assertFalse(p.exists())                       # and not recreated

    def test_detach_when_remote_deleted(self):
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        del self.brain.pages["alpha"]
        self.assertIn("alpha", self.run_sync())
        self.assertEqual(self.rec("alpha").mode, Mode.DETACHED)
        self.assertTrue(p.exists())                        # nothing deleted locally
        self.assertEqual(self.run_sync(), "")
        self.assertNotIn("alpha", self.brain.pages)        # never recreated

    def test_collision_with_foreign_page_skips_once(self):
        self.brain.put("alpha", "someone else's", owned=False)
        p = self.write("alpha", skill_text("alpha"))
        self.assertIn("alpha", self.run_sync())
        self.assertEqual(self.brain.pages["alpha"]["content"], "someone else's")
        self.assertEqual(self.rec("alpha").mode, Mode.COLLISION)
        self.assertEqual(self.run_sync(), "")
        self.assertEqual(self.brain.count("update_page"), 0)
        self.assertEqual(self.brain.pages["alpha"]["content"], "someone else's")
        self.assertTrue(p.exists())

    def test_collision_with_page_of_another_kind(self):
        self.brain.put("alpha", "a reference", kind="reference")   # list_pages(kind=skill) hides it
        self.write("alpha", skill_text("alpha"))
        self.assertIn("another kind", self.run_sync())
        self.assertEqual(self.brain.pages["alpha"]["content"], "a reference")
        self.assertEqual(self.rec("alpha").mode, Mode.COLLISION)

    def test_update_refused_as_not_owner_is_a_collision(self):
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        self.brain.foreign.add("alpha")
        p.write_text(skill_text("alpha", body="changed"))
        self.assertIn("not the owner", self.run_sync())
        self.assertEqual(self.rec("alpha").mode, Mode.COLLISION)

    def test_second_run_does_nothing(self):
        self.write("alpha", skill_text("alpha"))
        self.brain.put("beta", skill_text("beta"))
        self.run_sync()
        self.brain.calls.clear()
        state = (self.home / skills.STATE_FILE).read_text()
        self.assertEqual(self.run_sync(), "")
        self.assertEqual([n for n, _ in self.brain.calls], ["list_pages"])
        self.assertEqual((self.home / skills.STATE_FILE).read_text(), state)

    # --- failure behaviour ---
    def test_unreachable_fails_open_with_one_line(self):
        self.write("alpha", skill_text("alpha"))
        out = skills.sync("http://127.0.0.1:1/mcp", "k", "d", "a", str(self.home), str(self.dir))
        self.assertTrue(out.startswith("[Brainlink skills: sync skipped"))
        self.assertEqual(out.count("\n"), 0)

    def test_time_budget_stops_and_says_so(self):
        for n in "abc":
            self.write(n, skill_text(n))
        self.brain.slow = 0.25
        out = self.run_sync(budget_s=0.6)
        self.assertIn("time budget", out)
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

    def test_session_end_keeps_notices_for_next_start(self):
        p = self.write("alpha", skill_text("alpha"))
        self.run_sync()
        p.unlink()
        self.assertEqual(self.run_sync(drain_pending=False), "")
        self.assertIn("alpha", self.run_sync())
        self.assertEqual(self.run_sync(), "")

    def test_scan_nested_category_and_name_from_frontmatter(self):
        self.write("x", skill_text("My Skill"), sub="cat/dirname")
        self.assertEqual(list(skills.scan(self.dir)), ["my-skill"])

    def test_corrupt_state_never_raises(self):
        (self.home / skills.STATE_FILE).write_text("{nope")
        self.write("alpha", skill_text("alpha"))
        self.assertIsInstance(self.run_sync(), str)


class ProviderSyncTest(unittest.TestCase):
    """The provider wires sync after get_started and appends its one line."""
    def test_initialize_syncs_and_end_syncs(self):
        import os
        brain = FakeBrain()
        self.addCleanup(brain.close)
        brain.tool_orig = brain.tool
        brain.tool = lambda n, a: ({"workingDomain": {"rules": [{"content": "R1"}]}}, False) if n == "get_started" else brain.tool_orig(n, a)
        with tempfile.TemporaryDirectory() as home:
            old = dict(os.environ)
            self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
            os.environ.update({test_provider.bl.KEY_ENV: "k", test_provider.bl.DOMAIN_ENV: "d", test_provider.bl.URL_ENV: brain.url})
            d = Path(home) / "skills-brainlink" / "alpha"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(skill_text("alpha"))
            p = test_provider.bl.BrainlinkProvider()
            p.initialize("sess123456", hermes_home=home)
            self.assertIn("alpha", brain.pages)
            self.assertIn("R1", p.system_prompt_block())
            (d / "SKILL.md").write_text(skill_text("alpha", body="later"))
            p.on_session_end([])
            self.assertIn("later", brain.pages["alpha"]["content"])

    def test_no_sync_when_get_started_failed(self):
        import os
        brain = FakeBrain()
        self.addCleanup(brain.close)
        brain.tool = lambda n, a: ({"message": "nope", "statusCode": 404}, True)
        with tempfile.TemporaryDirectory() as home:
            old = dict(os.environ)
            self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
            os.environ.update({test_provider.bl.KEY_ENV: "k", test_provider.bl.DOMAIN_ENV: "d", test_provider.bl.URL_ENV: brain.url})
            p = test_provider.bl.BrainlinkProvider()
            p.initialize("sess123456", hermes_home=home)
            self.assertEqual([n for n, _ in brain.calls], ["get_started"])


if __name__ == "__main__":
    unittest.main()
