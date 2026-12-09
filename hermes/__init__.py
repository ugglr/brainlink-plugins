"""Brainlink memory provider for Hermes Agent.

Loads the user's binding rules and resume point into the system prompt at session
start. Lifecycle only: Brainlink's tools reach the model through its MCP server.
"""
import getpass
import logging
import os
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from agent.memory_provider import MemoryProvider

from . import client, skills, view

log = logging.getLogger(__name__)

KEY_ENV, DOMAIN_ENV, URL_ENV = "BRAINLINK_API_KEY", "BRAINLINK_DOMAIN", "BRAINLINK_URL"


class State(Enum):
    NOT_CONFIGURED = "not configured"
    LOADED = "loaded"
    REJECTED = "key rejected"
    UNREACHABLE = "unreachable"
    ERROR = "error"


class Block(NamedTuple):
    """The whole session-start state: a named state, the text it renders, and the
    one skill-sync line (empty when sync has nothing to say)."""
    state: State
    text: str
    skills_notice: str = ""


def _notice(state: State, domain: str, agent: str, detail: str = "") -> str:
    call = view.get_started_call(domain, agent)
    if state is State.NOT_CONFIGURED:
        return (f"[Brainlink: {detail} is not configured, so no memory was loaded. "
                "Run `hermes memory setup brainlink`.]")
    if state is State.REJECTED:
        return ("[Brainlink: the API key was rejected, so no memory was loaded this session. "
                "Ask the owner to issue a new key; do not treat memory as empty.]")
    if state is State.UNREACHABLE:
        return (f"[Brainlink: unreachable, so no memory was loaded this session. "
                f"Call {call} yourself; do not treat memory as empty.]")
    return (f"[Brainlink: get_started failed ({detail}), so no memory was loaded. "
            f"Check the domain, then call {call} yourself; do not treat memory as empty.]")


class BrainlinkProvider(MemoryProvider):
    def __init__(self):
        self._block = Block(State.NOT_CONFIGURED, "")
        self._key = ""
        self._domain = ""
        self._url = client.DEFAULT_URL
        self._session_id = ""
        self._home = ""
        self._syncs = True

    @property
    def name(self) -> str:
        return "brainlink"

    @property
    def state(self) -> State:
        return self._block.state

    @staticmethod
    def _missing() -> str:
        names = [n for n, e in (("the API key", KEY_ENV), ("the domain", DOMAIN_ENV)) if not os.environ.get(e)]
        return " and ".join(names)

    def is_available(self) -> bool:
        return not self._missing()

    def unavailable_reason(self) -> str:
        return f"{self._missing()} not set. Run `hermes memory setup brainlink`."

    def _agent(self) -> str:
        # The id's tail: its head is a prefix such as `local-` or a date.
        return f"hermes/{self._session_id[-6:]}"

    def _fetch(self) -> Block:
        """One get_started call mapped to a Block. Never raises."""
        agent = self._agent()
        missing = " and ".join(n for n, v in (("the API key", self._key), ("the domain", self._domain)) if not v)
        if missing:
            return Block(State.NOT_CONFIGURED, _notice(State.NOT_CONFIGURED, self._domain, agent, missing))
        try:
            v = client.get_started(self._url, self._key, self._domain, agent)
            return Block(State.LOADED, view.render(v, self._domain, agent))
        except client.Rejected:
            return Block(State.REJECTED, _notice(State.REJECTED, self._domain, agent))
        except client.Unreachable:
            return Block(State.UNREACHABLE, _notice(State.UNREACHABLE, self._domain, agent))
        except client.BadReply as e:
            return Block(State.ERROR, _notice(State.ERROR, self._domain, agent, str(e)))
        except Exception as e:  # a provider fails open
            log.warning("brainlink get_started: %s", e)
            return Block(State.ERROR, _notice(State.ERROR, self._domain, agent, type(e).__name__))

    def initialize(self, session_id: str, **kwargs) -> None:
        self._session_id = session_id or ""
        self._key = os.environ.get(KEY_ENV, "")
        self._domain = os.environ.get(DOMAIN_ENV, "")
        self._url = os.environ.get(URL_ENV, "") or client.DEFAULT_URL
        self._home = kwargs.get("hermes_home") or os.environ.get("HERMES_HOME", "")
        self._syncs = kwargs.get("agent_context") in (None, "primary", "cron")
        self._block = self._fetch()
        self._sync_skills(drain_pending=True)

    def _sync_skills(self, drain_pending: bool) -> None:
        """Part B. Only after a good get_started: the key and domain are then known to work."""
        if not (self._syncs and self._home and self._block.state is State.LOADED):
            return
        notice = skills.sync(self._url, self._key, self._domain, self._agent(), self._home,
                             str(Path(self._home) / "skills-brainlink"), drain_pending=drain_pending)
        if drain_pending:
            self._block = self._block._replace(skills_notice=notice)

    def system_prompt_block(self) -> str:
        b = self._block
        return f"{b.text}\n{b.skills_notice}" if b.skills_notice else b.text

    def on_session_end(self, messages) -> None:
        self._sync_skills(drain_pending=False)

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "",
                          reset: bool = False, rewound: bool = False, **kwargs) -> None:
        self._session_id = new_session_id or self._session_id
        fresh = self._fetch()
        # A failed refresh keeps the previous view; with none, it shows the failure.
        if fresh.state is State.LOADED or self._block.state is not State.LOADED:
            self._block = fresh._replace(skills_notice=self._block.skills_notice)

    def get_tool_schemas(self):
        return []  # lifecycle only: Brainlink's tools come from its MCP server

    def get_config_schema(self):
        return [
            {"key": "api_key", "description": "Brainlink API key", "secret": True,
             "required": True, "env_var": KEY_ENV},
            {"key": "domain", "description": "Working domain", "required": True,
             "env_var": DOMAIN_ENV},
            {"key": "url", "description": "Brainlink MCP URL", "env_var": URL_ENV,
             "default": client.DEFAULT_URL},
        ]

    def post_setup(self, hermes_home, config, *, ask=None, ask_secret=None, save_config=None, save_env=None):
        """Own the whole setup: prompt, write .env, turn off the built-in memory, point
        skills.create_dir at a Brainlink-owned dir (part B syncs it), activate."""
        ask = ask or (lambda label, default: input(f"  {label}{f' [{default}]' if default else ''}: ").strip() or default)
        ask_secret = ask_secret or (lambda label: getpass.getpass(f"  {label}: ").strip())
        if save_config is None:
            from hermes_cli.config import save_config
        if save_env is None:
            save_env = _hermes_save_env
        key = os.environ.get(KEY_ENV, "") or ask_secret("Brainlink API key")
        domain = os.environ.get(DOMAIN_ENV, "") or ask("Working domain (required)", "")
        url = os.environ.get(URL_ENV, "") or ask("Brainlink MCP URL", client.DEFAULT_URL)
        missing = " and ".join(n for n, v in (("an API key", key), ("a working domain", domain)) if not v)
        if missing:
            print(f"\n  Brainlink needs {missing}. Nothing was changed; run setup again.\n")
            return
        for env_key, val in ((KEY_ENV, key), (DOMAIN_ENV, domain), (URL_ENV, url)):
            if val:
                save_env(env_key, val, Path(hermes_home) / ".env")
        mem = config.setdefault("memory", {})
        mem["provider"] = "brainlink"
        mem["memory_enabled"] = False
        mem["user_profile_enabled"] = False
        config.setdefault("skills", {})["create_dir"] = str(Path(hermes_home) / "skills-brainlink")
        save_config(config)
        print("\n  Memory provider: brainlink\n  Start a new session to activate.\n")


def _hermes_save_env(key: str, value: str, path: Path) -> None:
    from hermes_cli.config import save_env_value
    save_env_value(key, value, path)


def register(ctx):
    ctx.register_memory_provider(BrainlinkProvider())
