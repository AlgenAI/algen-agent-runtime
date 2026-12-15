from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from algen_agent_runtime.security.egress import is_loopback_host
from algen_agent_runtime.security.network import (
    OutboundNetwork,
    create_safe_http_client,
    validate_outbound_url,
)
from algen_agent_runtime.tools.contracts import (
    Tool,
    ToolContext,
    ToolDefinition,
)


class MCPClient(Protocol):
    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any: ...


def mcp_tool(definition: ToolDefinition, remote_name: str, client: MCPClient) -> Tool:
    async def execute(arguments: dict[str, Any], context: ToolContext) -> Any:
        return await client.call_tool(remote_name, arguments)

    # It runs elsewhere: its approval fingerprint covers the definition only.
    return Tool(definition, execute, source=None)


class _RemoteTool(Tool):
    """A ``remote_tool``: its own HTTP client posts to ``endpoint``, which the egress gate does
    not see, so an offline ``ToolRegistry`` refuses it unless it is local."""

    endpoint: str
    local: bool

    @property
    def is_local(self) -> bool:
        return self.local or is_loopback_host(urlsplit(self.endpoint).hostname)


def remote_tool(
    definition: ToolDefinition,
    endpoint: str,
    *,
    allowed_hosts: tuple[str, ...],
    allow_private_networks: bool = False,
    client: httpx.AsyncClient | None = None,
    outbound: OutboundNetwork | None = None,
    local: bool = False,
) -> Tool:
    """A tool that runs by POSTing its arguments to ``endpoint``.

    Its requests do not pass the egress gate. With ``network.mode: offline`` the container
    refuses it unless ``endpoint`` is on a loopback host or ``local`` is True (a service on
    infrastructure you control).
    """
    http_client = client or create_safe_http_client(
        allowed_hosts=allowed_hosts,
        allow_private_networks=allow_private_networks,
        follow_redirects=False,
        outbound=outbound,
    )

    async def execute(arguments: dict[str, Any], context: ToolContext) -> Any:
        await validate_outbound_url(endpoint, allowed_hosts, allow_private_networks)
        response = await http_client.post(
            endpoint,
            json={
                "arguments": arguments,
                "context": {
                    "run_id": context.run_id,
                    "step_id": context.step_id,
                    "tenant_id": context.tenant_id,
                    "idempotency_key": context.idempotency_key,
                },
            },
            headers={"Idempotency-Key": context.idempotency_key},
            timeout=definition.timeout_seconds,
        )
        response.raise_for_status()
        return response.json()

    # It runs elsewhere: its approval fingerprint covers the definition only.
    tool = _RemoteTool(definition, execute, source=None)
    tool.endpoint = endpoint
    tool.local = local
    return tool
