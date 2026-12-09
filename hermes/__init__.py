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

from . import client, view

log = logging.getLogger(__name__)

KEY_ENV, DOMAIN_ENV, URL_ENV = "BRAINLINK_API_KEY", "BRAINLINK_DOMAIN", "BRAINLINK_URL"


class State(Enum):
    NO_KEY = "no key"
    LOADED = "loaded"
    REJECTED = "key rejected"
    UNREACHABLE = "unreachable"
    ERROR = "error"


class Block(NamedTuple):
    """The whole session-start state: a named state and the text it renders."""
    state: State
    text: str


def _notice(state: State, domain: str, agent: str, detail: str = "") -> str:
    call = view.get_started_call(domain, agent)
    if state is State.NO_KEY:
        return ("[Brainlink: no API key is configured, so no memory was loaded. "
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
        self._block = Block(State.NO_KEY, "")
        self._key = ""
        self._domain = ""
        self._url = client.DEFAULT_URL
        self._session_id = ""

    @property
    def name(self) -> str:
        return "brainlink"

    @property
    def state(self) -> State:
        return self._block.state

    def is_available(self) -> bool:
        return bool(os.environ.get(KEY_ENV))

    def unavailable_reason(self) -> str:
        return f"{KEY_ENV} is not set. Run `hermes memory setup brainlink`."

    def _agent(self) -> str:
        return f"hermes/{self._session_id[:8]}"

    def _fetch(self) -> Block:
        """One get_started call mapped to a Block. Never raises."""
        agent = self._agent()
        if not self._key:
            return Block(State.NO_KEY, _notice(State.NO_KEY, self._domain, agent))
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
            return Block(State.UNREACHABLE, _notice(State.UNREACHABLE, self._domain, agent))

    def initialize(self, session_id: str, **kwargs) -> None:
        self._session_id = session_id or ""
        self._key = os.environ.get(KEY_ENV, "")
        self._domain = os.environ.get(DOMAIN_ENV, "") or "default"
        self._url = os.environ.get(URL_ENV, "") or client.DEFAULT_URL
        self._block = self._fetch()

    def system_prompt_block(self) -> str:
        return self._block.text

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "",
                          reset: bool = False, rewound: bool = False, **kwargs) -> None:
        self._session_id = new_session_id or self._session_id
        fresh = self._fetch()
        # A failed refresh keeps the previous view; with none, it shows the failure.
        if fresh.state is State.LOADED or self._block.state is not State.LOADED:
            self._block = fresh

    def get_tool_schemas(self):
        return []  # lifecycle only: Brainlink's tools come from its MCP server

    def get_config_schema(self):
        return [
            {"key": "api_key", "description": "Brainlink API key", "secret": True,
             "required": True, "env_var": KEY_ENV},
            {"key": "domain", "description": "Working domain", "env_var": DOMAIN_ENV, "default": "default"},
            {"key": "url", "description": "Brainlink MCP URL", "env_var": URL_ENV,
             "default": client.DEFAULT_URL},
        ]

    def post_setup(self, hermes_home, config, *, ask=None, ask_secret=None, save_config=None, save_env=None):
        """Own the whole setup: prompt, write .env, turn off the built-in memory, point
        skills.create_dir at a Brainlink-owned dir (part B syncs it), activate."""
        ask = ask or (lambda label, default: input(f"  {label} [{default}]: ").strip() or default)
        ask_secret = ask_secret or (lambda label: getpass.getpass(f"  {label}: ").strip())
        if save_config is None:
            from hermes_cli.config import save_config
        if save_env is None:
            save_env = _hermes_save_env
        key = os.environ.get(KEY_ENV, "") or ask_secret("Brainlink API key")
        domain = os.environ.get(DOMAIN_ENV, "") or ask("Working domain", "default")
        url = os.environ.get(URL_ENV, "") or ask("Brainlink MCP URL", client.DEFAULT_URL)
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
