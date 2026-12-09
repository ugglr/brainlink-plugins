"""Brainlink memory provider for Hermes Agent.

Loads the user's binding rules and resume point into the system prompt at session
start. Lifecycle only: Brainlink's tools reach the model through its MCP server.
"""
import getpass
import logging
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from agent.memory_provider import MemoryProvider
from agent.secret_scope import get_secret

from . import client, skills, view

log = logging.getLogger(__name__)

KEY_ENV, DOMAIN_ENV, URL_ENV = "BRAINLINK_API_KEY", "BRAINLINK_DOMAIN", "BRAINLINK_URL"


class State(Enum):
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


def _secret(name: str) -> str:
    """A setting as this profile holds it. Never os.environ directly: on a multiplexed
    gateway or a routed cron run that holds another profile's values."""
    return (get_secret(name) or "").strip()


def _notice(state: State, domain: str, agent: str, detail: str = "") -> str:
    call = view.get_started_call(domain, agent)
    if state is State.REJECTED:
        return ("[Brainlink: the API key was rejected, so no memory was loaded this session. "
                "Ask the owner to issue a new key; do not treat memory as empty.]")
    if state is State.UNREACHABLE:
        return (f"[Brainlink: unreachable, so no memory was loaded this session. "
                f"Call {call} yourself; do not treat memory as empty.]")
    return (f"[Brainlink: get_started failed ({detail}), so no memory was loaded. "
            f"Check the domain, then call {call} yourself; do not treat memory as empty.]")


def _tell_user(callback, text: str) -> None:
    if not callback:
        return
    try:
        from agent.credits_tracker import AgentNotice
        callback(AgentNotice(text=text, level="error", key="brainlink"))
    except Exception as e:  # a notice is a courtesy
        log.debug("brainlink notice not delivered: %s", e)


class BrainlinkProvider(MemoryProvider):
    def __init__(self):
        self._block = Block(State.ERROR, "")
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
        return " and ".join(n for n, k in (("the API key", KEY_ENV), ("the domain", DOMAIN_ENV)) if not _secret(k))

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
        if not (self._key and self._domain):
            # is_available() keeps this from happening; a profile switch can still race it.
            missing = self._missing() or "the API key or the domain"
            return Block(State.ERROR, _notice(State.ERROR, self._domain, agent, f"{missing} not set"))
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
        self._key = _secret(KEY_ENV)
        self._domain = _secret(DOMAIN_ENV)
        self._url = _secret(URL_ENV) or client.DEFAULT_URL
        self._home = kwargs.get("hermes_home") or ""
        self._syncs = kwargs.get("agent_context") in (None, "primary", "cron")
        self._block = self._fetch()
        if self._block.state is State.REJECTED:
            _tell_user(kwargs.get("notice_callback"), "Brainlink rejected the API key; no memory was loaded.")
        elif self._block.state is State.ERROR and not self._domain:
            _tell_user(kwargs.get("notice_callback"), "Brainlink has no working domain; run `hermes memory setup brainlink`.")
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
            {"key": "domain", "description": "Working domain", "required": True, "env_var": DOMAIN_ENV},
            {"key": "url", "description": "Brainlink MCP URL", "env_var": URL_ENV,
             "default": client.DEFAULT_URL},
        ]

    def post_setup(self, hermes_home, config):
        """Own the whole setup: prompt (current values as defaults), check the connection,
        write .env, turn off the built-in memory, point skills.create_dir at a Brainlink-owned
        dir (skill sync reads it), activate."""
        from hermes_cli.config import save_config, save_env_value
        cur_key, cur_domain, cur_url = _secret(KEY_ENV), _secret(DOMAIN_ENV), _secret(URL_ENV)
        hint = f" (current: ...{cur_key[-4:]}, blank to keep)" if len(cur_key) > 4 else ""
        key = getpass.getpass(f"  Brainlink API key{hint}: ").strip() or cur_key
        domain = input(f"  Working domain{f' [{cur_domain}]' if cur_domain else ''}: ").strip() or cur_domain
        url_default = cur_url or client.DEFAULT_URL
        url = input(f"  Brainlink MCP URL [{url_default}]: ").strip() or url_default
        missing = " and ".join(n for n, v in (("an API key", key), ("a working domain", domain)) if not v)
        if missing:
            print(f"\n  Brainlink needs {missing}. Nothing was changed; run setup again.\n")
            return
        try:
            client.get_started(url, key, domain, "hermes/setup")
            print("  Connected to Brainlink.")
        except client.Rejected:
            print("  Warning: Brainlink rejected this key. Saving anyway.")
        except client.Unreachable:
            print("  Warning: Brainlink is unreachable (offline?). Saving anyway.")
        except client.BadReply as e:
            print(f"  Warning: get_started failed ({e}). Saving anyway.")
        for env_key, val in ((KEY_ENV, key), (DOMAIN_ENV, domain), (URL_ENV, url)):
            save_env_value(env_key, val, Path(hermes_home) / ".env")
        mem = config.setdefault("memory", {})
        mem["provider"] = "brainlink"
        mem["memory_enabled"] = False
        mem["user_profile_enabled"] = False
        config.setdefault("skills", {})["create_dir"] = str(Path(hermes_home) / "skills-brainlink")
        save_config(config)
        print("\n  Memory provider: brainlink\n  Start a new session to activate.\n")


def register(ctx):
    ctx.register_memory_provider(BrainlinkProvider())
