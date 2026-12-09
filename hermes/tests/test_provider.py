import importlib.util
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# Hermes provides agent.memory_provider; stand in for it.
_agent = types.ModuleType("agent")
_mp = types.ModuleType("agent.memory_provider")
import abc
class MemoryProvider(abc.ABC):  # the abstract methods Hermes enforces
    @property
    @abc.abstractmethod
    def name(self): ...
    @abc.abstractmethod
    def is_available(self): ...
    @abc.abstractmethod
    def initialize(self, session_id, **kw): ...
    @abc.abstractmethod
    def get_tool_schemas(self): ...
_mp.MemoryProvider = MemoryProvider
sys.modules.setdefault("agent", _agent)
sys.modules["agent.memory_provider"] = _mp
_mp.spawn_context_thread = lambda target, *, name, daemon=True, args=(), kwargs=None: threading.Thread(
    target=target, args=args, kwargs=kwargs or {}, name=name, daemon=daemon)
_ss = types.ModuleType("agent.secret_scope")
_ss.get_secret = lambda name, default=None: os.environ.get(name, default)
sys.modules["agent.secret_scope"] = _ss
_ct = types.ModuleType("agent.credits_tracker")
class AgentNotice:
    def __init__(self, text, level="info", kind="sticky", key=None):
        self.text, self.level, self.key = text, level, key
_ct.AgentNotice = AgentNotice
sys.modules["agent.credits_tracker"] = _ct
SAVED = {"config": [], "env": {}}
_hc = types.ModuleType("hermes_cli.config")
_hc.save_config = lambda c: SAVED["config"].append(c)
_hc.save_env_value = lambda k, v, p=None: SAVED["env"].__setitem__(k, (v, str(p)))
_hcp = types.ModuleType("hermes_cli")
sys.modules["hermes_cli"] = _hcp
sys.modules["hermes_cli.config"] = _hc

_root = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "brainlink_hermes", _root / "__init__.py", submodule_search_locations=[str(_root)])
bl = importlib.util.module_from_spec(_spec)
sys.modules["brainlink_hermes"] = bl
_spec.loader.exec_module(bl)
from brainlink_hermes import view  # noqa: E402

VIEW = {
    "you": {"rules": [{"content": "USER RULE"}], "rulesTotal": 1},
    "workingDomain": {"slug": "t", "rules": [{"content": "DOMAIN RULE", "basis": "said"}],
                      "pickUpHere": {"title": "resume"}, "openThreads": []},
    "skills": [{"slug": "s1"}],
}


class Fake:
    """Programmable in-process MCP server; records each request."""
    def __init__(self):
        self.calls = []
        self.status = 200
        self.body = None  # raw reply override
        self.sse = True   # production answers "event: message" frames
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                n = int(self.headers["content-length"])
                req = json.loads(self.rfile.read(n))
                fake.calls.append((self.headers.get("authorization"), req))
                self.send_response(fake.status)
                self.send_header("content-type", "application/json")
                self.end_headers()
                if fake.body is not None:
                    out = fake.body
                else:
                    out = json.dumps({"jsonrpc": "2.0", "id": 1,
                        "result": {"content": [{"type": "text", "text": json.dumps(fake.view)}]}})
                if fake.sse and out.lstrip().startswith("{"):
                    out = f"event: message\ndata: {out}\n\n"
                self.wfile.write(out.encode())
        self.view = VIEW
        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/mcp"
        threading.Thread(target=lambda: self.srv.serve_forever(poll_interval=0.01), daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class ProviderTest(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.addCleanup(self.fake.close)
        self._env = dict(os.environ)
        os.environ.update({bl.KEY_ENV: "synapse_k", bl.DOMAIN_ENV: "t", bl.URL_ENV: self.fake.url})
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))
        self.p = bl.BrainlinkProvider()

    def test_unavailable_without_key_or_domain_names_what_is_missing(self):
        del os.environ[bl.KEY_ENV]
        self.assertFalse(self.p.is_available())
        self.assertIn("the API key not set", self.p.unavailable_reason())
        os.environ[bl.KEY_ENV] = "k"
        del os.environ[bl.DOMAIN_ENV]
        self.assertFalse(self.p.is_available())
        self.assertIn("the domain not set", self.p.unavailable_reason())
        del os.environ[bl.KEY_ENV]
        self.assertIn("the API key and the domain not set", self.p.unavailable_reason())
        os.environ.update({bl.KEY_ENV: "k", bl.DOMAIN_ENV: "d"})
        self.assertTrue(self.p.is_available())

    def test_settings_are_read_through_get_secret_not_os_environ(self):
        seen = []
        old = bl.get_secret
        bl.get_secret = lambda n, d=None: (seen.append(n), {"BRAINLINK_API_KEY": "scoped", "BRAINLINK_DOMAIN": "dom",
                                                            "BRAINLINK_URL": self.fake.url}.get(n, d))[1]
        self.addCleanup(setattr, bl, "get_secret", old)
        os.environ.clear()
        self.assertTrue(self.p.is_available())
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.LOADED)
        self.assertEqual(self.fake.calls[0][0], "Bearer scoped")
        self.assertIn("BRAINLINK_URL", seen)

    def test_json_reply_is_read_too(self):
        self.fake.sse = False
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.LOADED)

    def test_rejected_by_tool_level_key_unknown(self):
        self.fake.body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "isError": True, "content": [{"type": "text", "text": json.dumps({"code": "key_unknown", "message": "x"})}]}})
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.REJECTED)

    def test_tool_level_403_without_key_unknown_is_not_a_rejection(self):
        self.fake.body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "isError": True, "content": [{"type": "text", "text": json.dumps({"message": "x", "statusCode": 403})}]}})
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.ERROR)

    def test_api_key_text_in_an_error_is_not_a_rejection(self):
        self.fake.body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"message": "Missing API key"}})
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.ERROR)

    def test_malformed_url_is_error_not_unreachable(self):
        os.environ[bl.URL_ENV] = "not a url"
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.ERROR)
        self.assertIn("malformed URL", self.p.system_prompt_block())

    def test_notice_callback_on_rejected(self):
        got = []
        self.fake.status, self.fake.body = 401, "{}"
        self.p.initialize("s1234567", notice_callback=got.append)
        self.assertEqual(len(got), 1)
        self.assertIn("rejected", got[0].text)

    def test_no_callback_is_fine(self):
        self.fake.status, self.fake.body = 401, "{}"
        self.p.initialize("s1234567")

    def test_unexpected_exception_is_error_with_type(self):
        from brainlink_hermes import client
        old = client.get_started
        def boom(*a): raise KeyError("x")
        client.get_started = boom
        self.addCleanup(setattr, client, "get_started", old)
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.ERROR)
        self.assertIn("KeyError", self.p.system_prompt_block())

    def test_loaded_one_call_with_shape(self):
        self.assertTrue(self.p.is_available())
        self.p.initialize("2026-12-09-abcdefghij-3cffd8")
        self.assertEqual(self.p.state, bl.State.LOADED)
        self.assertEqual(len(self.fake.calls), 1)
        auth, req = self.fake.calls[0]
        self.assertEqual(auth, "Bearer synapse_k")
        self.assertEqual(req["method"], "tools/call")
        self.assertEqual(req["params"]["name"], "get_started")
        self.assertEqual(req["params"]["arguments"], {"domain": "t", "agent": "hermes/3cffd8"})
        self.assertEqual(self.p.system_prompt_block(), self.p.system_prompt_block())
        self.assertEqual(len(self.fake.calls), 1)

    def test_rules_first_then_binding_labels(self):
        self.p.initialize("s1234567")
        t = self.p.system_prompt_block()
        d, u, pick, sk = (t.index(x) for x in ("DOMAIN RULE", "USER RULE", "pickUpHere", "skills:"))
        self.assertTrue(d < u < pick < sk)
        self.assertIn("workingDomain.rules (binding here", t)
        self.assertIn("you.rules (binding in every domain", t)
        self.assertNotIn("rulesTotal", t)

    def test_key_rejected(self):
        for code in (401, 403):
            self.fake.status = code
            self.fake.body = "{}"
            self.p.initialize("s1234567")
            self.assertEqual(self.p.state, bl.State.REJECTED)
            self.assertIn("rejected", self.p.system_prompt_block())

    def test_unreachable_5xx(self):
        self.fake.status = 503
        self.fake.body = "oops"
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.UNREACHABLE)
        self.assertIn("Brainlink: unreachable", self.p.system_prompt_block())
        self.assertIn("get_started", self.p.system_prompt_block())

    def test_unreachable_dead_port(self):
        os.environ[bl.URL_ENV] = "http://127.0.0.1:1/mcp"
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.UNREACHABLE)

    def test_unreachable_timeout(self):
        from brainlink_hermes import client
        old = client.TIMEOUT_S
        client.TIMEOUT_S = 0.2
        self.addCleanup(setattr, client, "TIMEOUT_S", old)
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)  # accepts the connection, never answers
        self.addCleanup(s.close)
        os.environ[bl.URL_ENV] = f"http://127.0.0.1:{s.getsockname()[1]}/mcp"
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.UNREACHABLE)

    def test_error_reply_names_it(self):
        self.fake.body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "isError": True, "content": [{"type": "text", "text": "unknown domain nope"}]}})
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.ERROR)
        self.assertIn("unknown domain nope", self.p.system_prompt_block())

    def test_garbage_reply_never_raises(self):
        self.fake.body = "<html>"
        self.p.initialize("s1234567")
        self.assertEqual(self.p.state, bl.State.ERROR)

    def test_refreshed(self):
        self.p.initialize("s1234567")
        self.fake.view = {"workingDomain": {"rules": [{"content": "NEW RULE"}]}}
        self.p.on_session_switch("s7654321", reset=True)
        self.assertEqual(self.p.state, bl.State.LOADED)
        self.assertIn("NEW RULE", self.p.system_prompt_block())
        self.assertEqual(self.fake.calls[-1][1]["params"]["arguments"]["agent"], "hermes/654321")

    def test_refresh_failed_keeps_previous(self):
        self.p.initialize("s1234567")
        before = self.p.system_prompt_block()
        self.fake.status, self.fake.body = 503, "x"
        self.p.on_session_switch("s7654321")
        self.assertEqual(self.p.state, bl.State.LOADED)
        self.assertEqual(self.p.system_prompt_block(), before)

    def test_refresh_failed_without_previous_shows_failure(self):
        self.fake.status, self.fake.body = 503, "x"
        self.p.initialize("s1234567")
        self.p.on_session_switch("s7654321")
        self.assertEqual(self.p.state, bl.State.UNREACHABLE)
        self.assertIn("unreachable", self.p.system_prompt_block())


class NextOrderTest(unittest.TestCase):
    def test_inbox_proposed_team_pickup_order(self):
        v = {"inbox": {"count": 1}, "inboxHint": "ih",
             "proposedRules": [{"id": "r1", "content": "c"}], "proposedRulesHint": "ph",
             "proposedRulesTotal": 1,
             "workingDomain": {"rules": [{"content": "R"}], "pickUpHere": "p",
                               "team": {"forYou": [], "note": "n"}}}
        out = view.render(v, "t", "hermes/abc")
        pos = [out.index(x) for x in ("inbox:", "inboxHint:", "proposedRules", "workingDomain.team", "workingDomain.pickUpHere")]
        self.assertEqual(pos, sorted(pos))


class CutTest(unittest.TestCase):
    def test_over_cap_drops_trailing_sections_whole_and_names_them(self):
        v = {"workingDomain": {"rules": [{"content": "KEEP ME"}], "pickUpHere": "p" * 300,
                               "openThreads": ["t" * 300]}, "skills": ["x" * 5000]}
        out = view.render(v, "t", "hermes/abc", cap=900)
        self.assertLessEqual(len(out.encode()), 900)
        self.assertIn("KEEP ME", out)
        self.assertIn("workingDomain.pickUpHere", out)
        self.assertIn("workingDomain.openThreads", out)
        self.assertNotIn("x" * 100, out)
        last = out.splitlines()[-1]
        self.assertIn("left out", last)
        self.assertIn("skills", last)
        self.assertNotIn("pickUpHere", last)
        self.assertIn("get_started({ domain: 't', agent: 'hermes/abc' })", last)

    def test_cut_never_splits_a_section(self):
        v = {"workingDomain": {"rules": [{"content": "R"}], "pickUpHere": "p" * 600}}
        out = view.render(v, "t", "a", cap=600)
        self.assertNotIn("pppp", out)
        self.assertIn("workingDomain.pickUpHere", out.splitlines()[-1])

    def test_inbox_hint_survives_a_long_resume_point(self):
        hint = "brainlink_read({ tool: 'get_inbox' }); a `kind: 'key-notice'` item is a security alert: tell the user."
        v = {"workingDomain": {"rules": [{"content": "KEEP ME"}], "pickUpHere": "p" * 11800},
             "inbox": 2, "inboxHint": hint}
        out = view.render(v, "t", "a")
        self.assertLessEqual(len(out.encode()), view.CAP_BYTES)
        lines = out.splitlines()
        self.assertIn("inbox: 2", lines)
        self.assertIn("inboxHint: " + json.dumps(hint, ensure_ascii=False), lines)
        self.assertIn("workingDomain.pickUpHere", lines[-1])

    def test_proposed_rules_and_hint_lead_and_are_not_cut(self):
        hint = "Ask the user about each proposed rule; confirm only on their explicit yes."
        pr = [{"id": "r1", "slug": "p1", "domain": "t", "content": "Always squash", "createdAt": "2026-12-01", "binds": False}]
        v = {"workingDomain": {"rules": [{"content": "KEEP ME"}], "pickUpHere": "p" * 11800},
             "proposedRules": pr, "proposedRulesTotal": 1, "proposedRulesHint": hint}
        out = view.render(v, "t", "a")
        self.assertLessEqual(len(out.encode()), view.CAP_BYTES)
        lines = out.splitlines()
        self.assertIn("proposedRulesHint: " + json.dumps(hint, ensure_ascii=False), lines)
        self.assertTrue(any(l.startswith("proposedRules: ") for l in lines))
        self.assertIn("proposedRulesTotal: 1", lines)
        self.assertIn("workingDomain.pickUpHere", lines[-1])
        self.assertNotIn("proposedRules", lines[-1])

    def test_proposed_rules_section_is_cut_whole_or_kept_whole(self):
        v = {"workingDomain": {"rules": [{"content": "KEEP ME"}]},
             "proposedRules": [{"id": "r1", "content": "x" * 300}], "proposedRulesTotal": 1,
             "proposedRulesHint": "h" * 100, "skills": [{"slug": "s"}]}
        base = len(view.render({"workingDomain": v["workingDomain"]}, "t", "a").encode())
        cut = view.render(v, "t", "a", cap=base + 400)
        body = "\n".join(cut.splitlines()[:-1])
        for n in ("proposedRulesHint:", "proposedRules:", "proposedRulesTotal:"):
            self.assertNotIn(n, body)
        self.assertIn("proposedRules", cut.splitlines()[-1])
        whole = view.render(v, "t", "a")
        lines = whole.splitlines()
        self.assertTrue(any(l.startswith("proposedRulesHint: ") for l in lines))
        self.assertTrue(any(l.startswith("proposedRules: ") for l in lines))
        self.assertIn("proposedRulesTotal: 1", lines)
        self.assertNotIn("left out", whole)

    def test_no_cut_no_note(self):
        out = view.render(VIEW, "t", "a")
        self.assertNotIn("left out", out)

    def test_header_says_get_started_was_already_called(self):
        out = view.render(VIEW, "t", "hermes/abc")
        header = out.splitlines()[0]
        self.assertIn("this is the result of get_started({ domain: 't', agent: 'hermes/abc' })", header)
        self.assertIn("already called for you at session start", header)
        self.assertIn("do not call it again this session", header)
        self.assertIn("The rules below are binding", header)


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.addCleanup(self.fake.close)
        self._env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))
        for k in (bl.KEY_ENV, bl.DOMAIN_ENV, bl.URL_ENV):
            os.environ.pop(k, None)
        SAVED["config"].clear()
        SAVED["env"].clear()

    def run_setup(self, home, cfg, key, *answers):
        from unittest import mock
        with mock.patch("getpass.getpass", return_value=key) as gp, \
                mock.patch("builtins.input", side_effect=list(answers)) as inp:
            bl.BrainlinkProvider().post_setup(home, cfg)
        return gp, inp

    def test_post_setup_writes_three_keys(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = {"memory": {"memory_enabled": True, "user_profile_enabled": True}}
            self.run_setup(home, cfg, "synapse_secret", "mydomain", self.fake.url)
        self.assertIs(SAVED["config"][0], cfg)
        self.assertIs(cfg["memory"]["memory_enabled"], False)
        self.assertIs(cfg["memory"]["user_profile_enabled"], False)
        self.assertEqual(cfg["skills"]["create_dir"], str(Path(home) / "skills-brainlink"))
        self.assertEqual(cfg["memory"]["provider"], "brainlink")
        self.assertEqual(SAVED["env"][bl.KEY_ENV][0], "synapse_secret")
        self.assertEqual(SAVED["env"][bl.DOMAIN_ENV][0], "mydomain")
        self.assertTrue(SAVED["env"][bl.KEY_ENV][1].endswith(".env"))
        self.assertEqual(self.fake.calls[0][0], "Bearer synapse_secret")   # the connection check

    def test_rerun_prompts_with_current_values_as_defaults(self):
        os.environ.update({bl.KEY_ENV: "synapse_current1234", bl.DOMAIN_ENV: "olddom", bl.URL_ENV: self.fake.url})
        with tempfile.TemporaryDirectory() as home:
            gp, inp = self.run_setup(home, {}, "", "", "")          # all blank: keep everything
        self.assertIn("current: ...1234", gp.call_args[0][0])
        self.assertIn("[olddom]", inp.call_args_list[0][0][0])
        self.assertIn(f"[{self.fake.url}]", inp.call_args_list[1][0][0])
        self.assertEqual(SAVED["env"][bl.KEY_ENV][0], "synapse_current1234")
        self.assertEqual(SAVED["env"][bl.DOMAIN_ENV][0], "olddom")
        self.assertEqual(len(SAVED["config"]), 1)

    def test_without_domain_or_key_changes_nothing(self):
        for key, dom in (("synapse_k", ""), ("", "dom")):
            cfg = {}
            self.run_setup(tempfile.gettempdir(), cfg, key, dom, self.fake.url)
            self.assertEqual((SAVED["config"], SAVED["env"], cfg), ([], {}, {}))
        self.assertEqual(self.fake.calls, [])

    def test_rejected_key_or_unknown_domain_changes_nothing(self):
        for status, body in ((401, "{}"), (200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                "isError": True, "content": [{"type": "text", "text": "{\"code\":\"working_domain_not_found\"}"}]}}))):
            self.fake.status, self.fake.body = status, body
            cfg = {}
            self.run_setup(tempfile.gettempdir(), cfg, "synapse_k", "dom", self.fake.url)
            self.assertEqual((SAVED["config"], SAVED["env"], cfg), ([], {}, {}))

    def test_unreachable_connection_check_still_saves(self):
        with tempfile.TemporaryDirectory() as home:
            self.run_setup(home, {}, "synapse_k", "dom", "http://127.0.0.1:1/mcp")
        self.assertEqual(len(SAVED["config"]), 1)
        self.assertEqual(SAVED["env"][bl.DOMAIN_ENV][0], "dom")


if __name__ == "__main__":
    unittest.main()
