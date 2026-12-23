"""stdio <-> streamable-HTTP bridge for the agent MCP server.

nanobot refuses HTTP MCP servers on loopback (its SSRF guard), and whitelisting 127.0.0.1 would open every local
service to its web tools. So nanobot starts this bridge as a stdio server instead; it forwards each JSON-RPC message
to the agent endpoint with the bearer token from FLIPBOARD_AGENT_TOKEN and writes the replies back to stdout.
"""

from __future__ import annotations

import json
import os
import sys

import httpx

PROTOCOL_HEADER = "mcp-protocol-version"


def _replies(r: httpx.Response) -> list[str]:
    """JSON-RPC messages in a response: a JSON body or the data lines of an SSE stream."""
    kind = r.headers.get("content-type", "")
    if "text/event-stream" in kind:
        out, data = [], []
        for line in r.text.splitlines():
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                out.append("\n".join(data))
                data = []
        if data:
            out.append("\n".join(data))
        return out
    return [r.text] if r.text.strip() else []


def _error(msg: dict, text: str) -> str | None:
    if "id" not in msg or "method" not in msg:
        return None
    return json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": text}})


def run(url: str, token: str, stdin=sys.stdin, stdout=sys.stdout, client: httpx.Client | None = None) -> None:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    if client is None:
        with httpx.Client(timeout=httpx.Timeout(120, connect=5)) as client:
            return run(url, token, stdin, stdout, client)
    for line in stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        try:
            r = client.post(url, content=line.encode(), headers={**headers, "Content-Type": "application/json"})
            problem = f"HTTP {r.status_code}" if r.status_code >= 400 else None
        except httpx.HTTPError as e:
            problem = type(e).__name__
        if problem:
            reply = _error(msg, f"flipboard agent unavailable: {problem}")
            if reply:
                stdout.write(reply + "\n")
                stdout.flush()
            continue
        if sid := r.headers.get("mcp-session-id"):
            headers["Mcp-Session-Id"] = sid
        if msg.get("method") == "initialize":
            with_version = next((json.loads(x) for x in _replies(r) if '"protocolVersion"' in x), None)
            if with_version and (v := with_version.get("result", {}).get("protocolVersion")):
                headers[PROTOCOL_HEADER] = v
        for reply in _replies(r):
            stdout.write(reply.replace("\n", " ") + "\n")
        stdout.flush()


def main(url: str) -> None:
    token = os.environ.get("FLIPBOARD_AGENT_TOKEN", "").strip()
    if not token:
        sys.exit("FLIPBOARD_AGENT_TOKEN is not set")
    run(url, token)
