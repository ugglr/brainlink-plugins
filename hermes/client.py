"""One JSON-RPC tools/call to Brainlink's stateless /mcp endpoint. Stdlib only."""
import json
import urllib.error
import urllib.request

DEFAULT_URL = "https://brainlink-synapse-z5zix.ondigitalocean.app/mcp"
TIMEOUT_S = 5


class Rejected(Exception):
    """The key was refused (401 or 403)."""


class ReadOnly(Exception):
    """The key can read but not write (tool-level 403, code key_read_only)."""


class Unreachable(Exception):
    """Timeout, network failure, or a 5xx."""


class BadReply(Exception):
    """Brainlink answered, but with a tool error or an unusable body.

    `status` is the HTTP-style code inside an error body (409 slug taken, 403 not
    the owner), or 0 when there is none."""

    def __init__(self, text: str, status: int = 0):
        super().__init__(text)
        self.status = status


def _payload(raw: str) -> dict:
    # Without a protocol-version header the endpoint answers an SSE frame
    # ("event: message", "data: {...}"); a plain JSON body is tolerated too.
    raw = raw.strip()
    if raw.startswith("event:") or raw.startswith("data:"):
        raw = next((ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")), "")
    return json.loads(raw)


def call_tool(url: str, key: str, name: str, args: dict, timeout: float = TIMEOUT_S) -> dict:
    """One bearer tools/call; the tool's text result parsed as a JSON object."""
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }).encode()
    try:
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "authorization": f"Bearer {key}",
        })
        with urllib.request.urlopen(req, timeout=max(0.1, min(timeout, TIMEOUT_S))) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 403):
            raise Rejected() from e
        if e.code >= 500:
            raise Unreachable() from e
        raise BadReply(f"HTTP {e.code}") from e
    except OSError as e:  # URLError, a refused connection and a timeout are all OSErrors
        raise Unreachable() from e
    except ValueError as e:  # a malformed URL: a configuration error, not an outage
        raise BadReply("malformed URL") from e
    try:
        msg = _payload(raw)
    except ValueError as e:
        raise BadReply("unreadable reply") from e
    if not isinstance(msg, dict):
        raise BadReply("unreadable reply")
    if "error" in msg:
        err = msg["error"] if isinstance(msg["error"], dict) else {}
        raise BadReply(str(err.get("message", "error"))[:200])
    result = msg.get("result") or {}
    parts = result.get("content") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if result.get("isError"):
        status = data.get("statusCode") if isinstance(data, dict) else 0
        code = data.get("code") if isinstance(data, dict) else None
        if code == "key_unknown":
            raise Rejected()
        if code == "key_read_only":
            raise ReadOnly()
        raise BadReply(text[:200] or f"{name} failed", status if isinstance(status, int) else 0)
    if not isinstance(data, dict):
        raise BadReply(f"{name} returned no JSON object")
    return data


def get_started(url: str, key: str, domain: str, agent: str) -> dict:
    return call_tool(url, key, "get_started", {"domain": domain, "agent": agent})
