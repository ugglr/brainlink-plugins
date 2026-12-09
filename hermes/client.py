"""One JSON-RPC tools/call to Brainlink's stateless /mcp endpoint. Stdlib only."""
import json
import urllib.error
import urllib.request

DEFAULT_URL = "https://brainlink-synapse-z5zix.ondigitalocean.app/mcp"
TIMEOUT_S = 5


class Rejected(Exception):
    """The key was refused (401 or 403)."""


class Unreachable(Exception):
    """Timeout, network failure, or a 5xx."""


class BadReply(Exception):
    """Brainlink answered, but not with a usable get_started view."""


def _payload(raw: str) -> dict:
    # The endpoint answers JSON; tolerate an SSE frame ("data: {...}") too.
    raw = raw.strip()
    if raw.startswith("event:") or raw.startswith("data:"):
        raw = next((ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")), "")
    return json.loads(raw)


def get_started(url: str, key: str, domain: str, agent: str) -> dict:
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_started", "arguments": {"domain": domain, "agent": agent}},
    }).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "authorization": f"Bearer {key}",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 403):
            raise Rejected() from e
        if e.code >= 500:
            raise Unreachable() from e
        raise BadReply(f"HTTP {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:  # timeout is an OSError
        raise Unreachable() from e
    try:
        msg = _payload(raw)
    except ValueError as e:
        raise BadReply("unreadable reply") from e
    if not isinstance(msg, dict):
        raise BadReply("unreadable reply")
    if "error" in msg:
        err = msg["error"] if isinstance(msg["error"], dict) else {}
        text = str(err.get("message", "error"))
        if "api key" in text.lower() or "unauthor" in text.lower():
            raise Rejected()
        raise BadReply(text[:200])
    result = msg.get("result") or {}
    parts = result.get("content") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    if result.get("isError"):
        raise BadReply(text[:200] or "get_started failed")
    try:
        view = json.loads(text)
    except ValueError as e:
        raise BadReply("get_started returned no JSON") from e
    if not isinstance(view, dict):
        raise BadReply("get_started returned no JSON object")
    return view
