"""Minimal MCP client over the Streamable HTTP transport.

The spec has churned (sessions and the initialize handshake were removed in 2026-07-28),
so this client is deliberately tolerant:

  * it sends `initialize` first and adopts the returned `Mcp-Session-Id` if there is one;
  * it sends the older `MCP-Protocol-Version` header AND the newer `Mcp-Method` / `Mcp-Name`
    headers, because servers ignore what they do not use and reject what they need;
  * it accepts either a plain JSON response or an SSE stream, since the server chooses
    per request.

Every JSON-RPC message from the client is its own HTTP POST, per spec.
"""

from __future__ import annotations

import json
from typing import Any, Callable

DEFAULT_PROTOCOL_VERSION = "2025-11-25"


class McpError(RuntimeError):
    """A JSON-RPC level error from the server."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


class AuthRequired(McpError):
    """401 challenge: the caller must run the OAuth flow, then retry."""

    def __init__(self, message: str, resource_metadata: str | None = None) -> None:
        super().__init__(-32001, message)
        self.resource_metadata = resource_metadata


def _parse_sse(text: str, request_id: Any) -> dict[str, Any] | None:
    """Pull the frame whose JSON-RPC id matches the request out of an SSE stream."""
    for frame in text.split("\n\n"):
        data_lines = [
            line[5:].lstrip() for line in frame.splitlines() if line.startswith("data:")
        ]
        if not data_lines:
            continue
        try:
            message = json.loads("\n".join(data_lines))
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            return message
    return None


class StreamableHttpTransport:
    def __init__(
        self,
        url: str,
        *,
        token_provider: Callable[[], str | None] | None = None,
        client_name: str = "gigloop",
        client_version: str = "0.1.0",
        timeout: float = 60.0,
    ) -> None:
        self.url = url
        self.token_provider = token_provider
        self.client_name = client_name
        self.client_version = client_version
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol_version: str | None = None
        self._next_id = 0
        self._started = False

    # --- plumbing ---------------------------------------------------------
    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _headers(self, *, method: str | None = None, tool_name: str | None = None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        token = self.token_provider() if self.token_provider else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        # Newer revisions require these; older ones ignore them.
        if method:
            headers["Mcp-Method"] = method
        if tool_name:
            headers["Mcp-Name"] = tool_name
        return headers

    def _post(
        self,
        payload: dict[str, Any],
        *,
        method: str | None = None,
        tool_name: str | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        import httpx

        response = httpx.post(
            self.url,
            json=payload,
            headers=self._headers(method=method, tool_name=tool_name),
            timeout=self.timeout,
            follow_redirects=False,
        )

        if response.status_code == 401:
            challenge = response.headers.get("WWW-Authenticate", "")
            # The header is `Bearer resource_metadata="…"`, so the scheme prefix and any
            # realm/realm-like parameters have to be skipped, not just the parameter name.
            import re as _re

            match = _re.search(r'resource_metadata\s*=\s*"?([^",\s]+)"?', challenge)
            resource_metadata = match.group(1) if match else None
            raise AuthRequired(
                "the MCP server requires authorisation; run `gigloop upwork login`",
                resource_metadata=resource_metadata,
            )

        if response.status_code == 202:
            return 202, None

        if response.status_code == 403:
            # Upwork answers 403 when the sign-in expired or lost its scope. Treat it
            # like a 401 so the caller gets the re-login hint, not a raw status code.
            raise AuthRequired(
                "Upwork refused the request (HTTP 403). Your sign-in may have expired; "
                "run `gigloop upwork login` in the black window. "
                f"Server said: {response.text[:200]}"
            )

        if response.status_code >= 400:
            raise McpError(
                -32000,
                f"HTTP {response.status_code} from MCP endpoint: {response.text[:300]}",
            )

        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self.session_id = session_id

        content_type = response.headers.get("Content-Type", "application/json")
        request_id = payload.get("id")
        if "text/event-stream" in content_type:
            return response.status_code, _parse_sse(response.text, request_id)
        if not response.text.strip():
            return response.status_code, None
        return response.status_code, response.json()

    def _rpc(self, method: str, params: dict[str, Any] | None = None,
             *, tool_name: str | None = None) -> Any:
        request_id = self._new_id()
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params

        _, message = self._post(payload, method=method, tool_name=tool_name)
        if message is None:
            raise McpError(-32000, f"empty response for {method}")
        if "error" in message and message["error"]:
            error = message["error"]
            raise McpError(
                int(error.get("code", -32000)), str(error.get("message", "unknown")), error.get("data")
            )
        return message.get("result", {})

    def _notify(self, method: str) -> None:
        self._post({"jsonrpc": "2.0", "method": method}, method=method)

    # --- protocol ---------------------------------------------------------
    def start(self) -> dict[str, Any]:
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": DEFAULT_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": self.client_version},
            },
        )
        self.protocol_version = result.get("protocolVersion", DEFAULT_PROTOCOL_VERSION)
        try:
            self._notify("notifications/initialized")
        except McpError:
            # Servers predating the notification, or rejecting it, are fine to proceed past.
            pass
        self._started = True
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        if not self._started:
            self.start()
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):  # bounded pagination
            params = {"cursor": cursor} if cursor else {}
            result = self._rpc("tools/list", params)
            tools.extend(result.get("tools", []))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._started:
            self.start()
        return self._rpc("tools/call", {"name": name, "arguments": arguments}, tool_name=name)

    def close(self) -> None:
        if not self.session_id:
            return
        try:
            import httpx

            httpx.delete(self.url, headers=self._headers(), timeout=10.0)
        except Exception:  # noqa: BLE001 - closing is best-effort
            pass
        finally:
            self.session_id = None
