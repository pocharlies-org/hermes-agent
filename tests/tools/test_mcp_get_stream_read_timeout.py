"""The MCP notification stream must never be cut for being idle (SC-7418).

Streamable HTTP keeps one long-lived GET open per session purely to receive
server-initiated notifications. A server with nothing to announce sends zero
bytes on it — that is normal, not a dead connection. The httpx client hermes
hands the SDK carries a 300s read timeout meant for request/response traffic,
and it applied to that GET too: every quiet session's stream was closed by the
client at exactly 300 000 ms (measured on the production gateway: all 22 routes
closing in the same second, ``duration=300000ms``, ``http.status=200`` — the
server cut nothing). The SDK retries the GET twice, gives up, and the whole MCP
session is rebuilt with a fresh ``initialize`` — which is the disconnect/reconnect
loop users see every few minutes.

So the two deadlines must not be the same one: the read deadline applied to the
notification stream is unbounded, the read deadline applied to ordinary requests
stays bounded.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest


class _CapturingAsyncClient:
    """Stands in for the SDK's httpx client and records the read deadline each
    request actually gets — httpx falls back to the client default when a request
    passes no ``timeout``, which is exactly how the GET stream inherited 300s."""

    instances: list = []

    def __init__(self, **kwargs):
        self.default_timeout = kwargs.get("timeout")
        self.get_stream_read = "never-called"
        self.get_stream_connect = "never-called"
        _CapturingAsyncClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def sse(self, url, **kwargs):
        timeout = kwargs.get("timeout")
        applied = self.default_timeout if timeout is None else timeout
        self.get_stream_read = getattr(applied, "read", "no-timeout-object")
        self.get_stream_connect = getattr(applied, "connect", "no-timeout-object")
        return _empty_async_ctx()


def _empty_async_ctx():
    class _Ctx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    return _Ctx()


def _run_transport(server_config: dict):
    from tools.mcp_tool import MCPServerTask, sdk_httpx

    server = MCPServerTask("remote")
    _CapturingAsyncClient.instances = []

    class _FakeTransport:
        async def __aenter__(self):
            client = _CapturingAsyncClient.instances[-1]
            client.sse(server_config["url"])  # what handle_get_stream does
            return MagicMock(), MagicMock()

        async def __aexit__(self, *a):
            return False

    def _fake_streamable_http_client(url, http_client=None):
        return _FakeTransport()

    async def _discover_tools(self):
        self._shutdown_event.set()

    async def _drive():
        with patch("tools.mcp_tool._MCP_HTTP_AVAILABLE", True), \
             patch("tools.mcp_tool._MCP_NEW_HTTP", True), \
             patch.object(sdk_httpx(), "AsyncClient", _CapturingAsyncClient), \
             patch("tools.mcp_tool.streamable_http_client", _fake_streamable_http_client), \
             patch("tools.mcp_tool.ClientSession", MagicMock()), \
             patch.object(MCPServerTask, "_discover_tools", _discover_tools):
            await server._run_http(server_config)

    asyncio.run(_drive())
    assert _CapturingAsyncClient.instances, "no http client was built for the transport"
    return _CapturingAsyncClient.instances[-1]


def test_the_idle_notification_stream_is_never_cut_by_a_read_deadline():
    client = _run_transport({"url": "https://example.com/mcp"})

    assert client.get_stream_read is None, (
        "the GET notification stream inherits a read deadline; an idle-but-healthy "
        "server will have its stream closed and its session rebuilt")


def test_ordinary_requests_keep_a_read_deadline():
    """Freeing the stream must not unbound the request/response path."""
    client = _run_transport({"url": "https://example.com/mcp"})

    assert client.default_timeout is not None
    assert client.default_timeout.read is not None


@pytest.mark.parametrize("connect_timeout", [5, 30])
def test_the_stream_still_bounds_how_long_it_may_take_to_connect(connect_timeout):
    """No read deadline is not the same as no deadline at all: a stream that never
    gets its headers must still fail within the connect budget."""
    client = _run_transport({"url": "https://example.com/mcp", "connect_timeout": connect_timeout})

    assert client.get_stream_read is None
    assert client.get_stream_connect == connect_timeout
