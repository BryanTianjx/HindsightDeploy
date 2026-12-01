"""MCP (Streamable HTTP) client helper for the Hindsight External API.

The MCP session id lives in the `mcp-session-id` RESPONSE HEADER, not in the
body. The server answers with an SSE stream, so the payload is read out of
the `data:` lines.
"""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Dict, List, Tuple

PROTOCOL_VERSION = "2024-11-05"


def _post(url: str, payload: Dict[str, Any], session_id: str = "") -> Tuple[int, Dict[str, str], str]:
    """POST a JSON-RPC request and return (status, headers, body)."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    if session_id:
        req.add_header("mcp-session-id", session_id)
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read().decode("utf-8", "replace")
        return resp.status, dict(resp.headers), body


def _parse_sse(body: str) -> Dict[str, Any]:
    """Extract the JSON payload from an SSE stream body."""
    for line in body.splitlines():
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if chunk:
                try:
                    return json.loads(chunk)
                except json.JSONDecodeError:
                    continue
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {}


def mcp_handshake(base_url: str) -> str:
    """Initialize an MCP session and return its session id."""
    url = f"{base_url.rstrip('/')}/mcp/"
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "hindsight-deploy", "version": "1.0"},
        },
    }
    _, headers, _ = _post(url, payload)
    for key, value in headers.items():
        if key.lower() == "mcp-session-id":
            return value
    raise RuntimeError("MCP server did not return an mcp-session-id header")


def mcp_tools(base_url: str, session_id: str) -> List[str]:
    """List the MCP tools the server advertises."""
    url = f"{base_url.rstrip('/')}/mcp/"
    payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    _, _, body = _post(url, payload, session_id)
    doc = _parse_sse(body)
    return [t.get("name") for t in doc.get("result", {}).get("tools", []) if t.get("name")]


def mcp_call(
    base_url: str,
    session_id: str,
    tool: str,
    arguments: Dict[str, Any],
    call_id: int = 3,
) -> Dict[str, Any]:
    """Invoke an MCP tool and return the parsed result."""
    url = f"{base_url.rstrip('/')}/mcp/"
    payload = {
        "jsonrpc": "2.0",
        "id": call_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    _, _, body = _post(url, payload, session_id)
    return _parse_sse(body)


def mcp_text(result: Dict[str, Any]) -> str:
    """Extract the text payload of an MCP tool result.

    The server returns ``{"content": [{"type": "text", "text": "<json>"}]}``;
    the text is itself JSON for the structured tools. This helper unwraps
    one level and parses the inner JSON when possible.
    """
    content = result.get("result", {}).get("content") if "result" in result else None
    if not isinstance(content, list):
        return ""
    chunks = [str(item.get("text", "")) for item in content
              if isinstance(item, dict) and item.get("type") == "text"]
    return "\n".join(chunk for chunk in chunks if chunk)


def mcp_json(result: Dict[str, Any]) -> Dict[str, Any]:
    """The MCP tool result as a parsed JSON object (empty dict on failure)."""
    text = mcp_text(result)
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ── P2-8: recall latency and token consumption over MCP ────────────────

def mcp_recall_timed(base_url: str, session_id: str, bank_id: str, query: str,
                     budget: str = "mid", call_id: int = 3) -> Dict[str, Any]:
    """Run the MCP ``recall`` tool and measure the client-side latency.

    The MCP ``recall`` tool returns the same payload as the REST endpoint:
    results, and a ``trace`` that the upstream leaves empty unless tracing
    is enabled. The wall-clock latency is therefore measured here.

    The MCP protocol has no token accounting of its own — the server does
    not return the LLM token usage with the recall result. Token usage is
    available through the REST ``llm-requests`` endpoints (see
    :meth:`hindsight_deploy.memory.api_client.HindsightClient.token_usage`)
    or the Prometheus counters; this function does not fabricate a number
    for it.
    """
    arguments: Dict[str, Any] = {"bank_id": bank_id, "query": query}
    if budget:
        arguments["budget"] = budget
    started = time.monotonic()
    result = mcp_call(base_url, session_id, "recall", arguments, call_id=call_id)
    elapsed = time.monotonic() - started
    payload = mcp_json(result)
    payload["client_latency"] = {
        "seconds": round(elapsed, 4),
        "budget": budget,
        "source": "client-side wall clock around the MCP recall tool call",
    }
    payload["token_usage_exposed"] = False
    payload["token_usage_note"] = (
        "MCP 协议不返回 LLM token 用量；请用 REST llm-requests 端点或 "
        "Prometheus hindsight_llm_tokens_* 计数器采集"
    )
    return payload


def mcp_recall_results(payload: Dict[str, Any]) -> list:
    """The result list of a recall payload (empty when absent)."""
    results = payload.get("results")
    return list(results) if isinstance(results, list) else []


__all__ = ["mcp_handshake", "mcp_tools", "mcp_call", "mcp_text", "mcp_json",
           "mcp_recall_timed", "mcp_recall_results"]
