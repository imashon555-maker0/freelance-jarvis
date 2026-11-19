"""MCP (Model Context Protocol) integration for Upwork's official server."""

from __future__ import annotations

from .transport import AuthRequired, McpError, StreamableHttpTransport
from .upwork import UpworkJobSource, UpworkMcpClient, job_from_upwork_record

__all__ = [
    "AuthRequired",
    "McpError",
    "StreamableHttpTransport",
    "UpworkJobSource",
    "UpworkMcpClient",
    "job_from_upwork_record",
]
