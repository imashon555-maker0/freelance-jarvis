from __future__ import annotations

import pytest

from gigloop.mcp.fake_server import FakeMcpServer
from gigloop.mcp.transport import AuthRequired, McpError, StreamableHttpTransport


@pytest.fixture()
def server():
    with FakeMcpServer() as fake:
        yield fake


def test_unauthorised_request_raises_auth_required(server: FakeMcpServer) -> None:
    transport = StreamableHttpTransport(server.mcp_url, token_provider=lambda: None)
    with pytest.raises(AuthRequired) as excinfo:
        transport.start()
    # The challenge must carry the metadata URL, or the login flow cannot start.
    assert excinfo.value.resource_metadata is not None
    assert "oauth-protected-resource" in excinfo.value.resource_metadata


def test_initialize_captures_session_and_version(server: FakeMcpServer) -> None:
    transport = StreamableHttpTransport(
        server.mcp_url, token_provider=lambda: "fake-access-token"
    )
    result = transport.start()
    assert result["serverInfo"]["name"] == "fake-upwork"
    assert transport.session_id == "sess-123"
    assert transport.protocol_version == "2025-11-25"


def test_list_tools(server: FakeMcpServer) -> None:
    transport = StreamableHttpTransport(
        server.mcp_url, token_provider=lambda: "fake-access-token"
    )
    names = {tool["name"] for tool in transport.list_tools()}
    # The live server namespaces its tools (upwork__*), so the fake does too.
    assert {"upwork__find_jobs", "upwork__manage_proposals", "upwork__confirm_preview"} <= names


def test_call_tool_returns_structured_content(server: FakeMcpServer) -> None:
    transport = StreamableHttpTransport(
        server.mcp_url, token_provider=lambda: "fake-access-token"
    )
    result = transport.call_tool(
        "upwork__find_jobs", {"action": "search", "params": {"query": "x"}}
    )
    assert "structuredContent" in result
    assert isinstance(result["structuredContent"]["jobs"], list)


def test_jsonrpc_error_is_raised(server: FakeMcpServer) -> None:
    transport = StreamableHttpTransport(
        server.mcp_url, token_provider=lambda: "fake-access-token"
    )
    with pytest.raises(McpError):
        transport._rpc("totally/unknown")


def test_sse_response_is_parsed() -> None:
    from gigloop.mcp.transport import _parse_sse

    body = (
        'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
        'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
    )
    assert _parse_sse(body, 7) == {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}
    assert _parse_sse(body, 99) is None
