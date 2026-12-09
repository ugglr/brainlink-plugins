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
                    self.wfile.write(fake.body.encode())
                else:
                    text = json.dumps(fake.view)
                    self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": 1,
                        "result": {"content": [{"type": "text", "text": text}]}}).encode())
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

    def test_no_key(self):
        del os.environ[bl.KEY_ENV]
        self.assertFalse(self.p.is_available())
        self.p.initialize("abcdefghij")
        self.assertEqual(self.p.state, bl.State.NOT_CONFIGURED)
        out = self.p.system_prompt_block()
        self.assertIn("the API key is not configured", out)
        self.assertIn("hermes memory setup brainlink", out)
        self.assertEqual(self.fake.calls, [])

    def test_no_domain(self):
        del os.environ[bl.DOMAIN_ENV]
        self.assertFalse(self.p.is_available())
        self.p.initialize("abcdefghij")
        self.assertEqual(self.p.state, bl.State.NOT_CONFIGURED)
        self.assertIn("the domain is not configured", self.p.system_prompt_block())
        self.assertEqual(self.fake.calls, [])

    def test_neither(self):
        del os.environ[bl.DOMAIN_ENV], os.environ[bl.KEY_ENV]
        self.p.initialize("abcdefghij")
        self.assertIn("the API key and the domain are not configured".replace("are", "is"), self.p.system_prompt_block())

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


class CutTest(unittest.TestCase):
    def test_over_cap_drops_trailing_sections_whole_and_names_them(self):
        v = {"workingDomain": {"rules": [{"content": "KEEP ME"}], "pickUpHere": "p" * 300,
                               "openThreads": ["t" * 300]}, "skills": ["x" * 5000]}
        out = view.render(v, "t", "hermes/abc", cap=900)
        self.assertLessEqual(len(out.encode()), 900)
        self.assertIn("KEEP ME", out)
        self.assertIn("workingDomain.pickUpHere", out.split("\n")[1] + out)
        self.assertNotIn("x" * 100, out)
        last = out.splitlines()[-1]
        self.assertIn("left out", last)
        self.assertIn("skills", last)
        self.assertNotIn("pickUpHere", last)
        self.assertIn("get_started({ domain: 't', agent: 'hermes/abc' })", last)

    def test_cut_never_splits_a_section(self):
        v = {"workingDomain": {"rules": [{"content": "R"}], "pickUpHere": "p" * 600}}
        out = view.render(v, "t", "a", cap=400)
        self.assertNotIn("pppp", out)
        self.assertIn("workingDomain.pickUpHere", out.splitlines()[-1])

    def test_no_cut_no_note(self):
        out = view.render(VIEW, "t", "a")
        self.assertNotIn("left out", out)


class SetupTest(unittest.TestCase):
    def test_post_setup_writes_three_keys(self):
        saved, envs = [], {}
        with tempfile.TemporaryDirectory() as home:
            cfg = {"memory": {"memory_enabled": True, "user_profile_enabled": True}}
            for k in (bl.KEY_ENV, bl.DOMAIN_ENV, bl.URL_ENV):
                os.environ.pop(k, None)
            bl.BrainlinkProvider().post_setup(
                home, cfg, ask=lambda label, d: "mydomain" if "domain" in label else d,
                ask_secret=lambda label: "synapse_secret",
                save_config=lambda c: saved.append(c),
                save_env=lambda k, v, p: envs.__setitem__(k, (v, str(p))))
        self.assertIs(saved[0], cfg)
        self.assertIs(cfg["memory"]["memory_enabled"], False)
        self.assertIs(cfg["memory"]["user_profile_enabled"], False)
        self.assertEqual(cfg["skills"]["create_dir"], str(Path(home) / "skills-brainlink"))
        self.assertEqual(cfg["memory"]["provider"], "brainlink")
        self.assertEqual(envs[bl.KEY_ENV][0], "synapse_secret")
        self.assertEqual(envs[bl.DOMAIN_ENV][0], "mydomain")
        self.assertEqual(envs[bl.URL_ENV][0], bl.client.DEFAULT_URL)
        self.assertTrue(envs[bl.KEY_ENV][1].endswith(".env"))

    def test_post_setup_without_domain_changes_nothing(self):
        saved, envs = [], {}
        for k in (bl.KEY_ENV, bl.DOMAIN_ENV, bl.URL_ENV):
            os.environ.pop(k, None)
        cfg = {}
        bl.BrainlinkProvider().post_setup(
            tempfile.gettempdir(), cfg, ask=lambda label, d: d, ask_secret=lambda l: "synapse_k",
            save_config=saved.append, save_env=lambda k, v, p: envs.__setitem__(k, v))
        self.assertEqual((saved, envs, cfg), ([], {}, {}))


if __name__ == "__main__":
    unittest.main()
