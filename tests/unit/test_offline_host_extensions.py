"""network.mode: offline refuses at start the host extensions the egress gate cannot see.

A ``remote_tool`` and an ``HTTPModelService`` open their own HTTP clients, and a host toolkit
its own client: none of their requests reach the gate. Offline mode refuses them unless they
are local (a loopback endpoint, ``local=True``) or, for a toolkit, listed in
``network.offline_plugins`` (review on #177).
"""

from __future__ import annotations

from typing import Any

import pytest

from algen_agent_runtime.config.settings import AppSettings
from algen_agent_runtime.exceptions.errors import ConfigurationError
from algen_agent_runtime.model_services.contracts import ModelServiceKind, ModelServiceManifest
from algen_agent_runtime.model_services.http import HTTPModelService
from algen_agent_runtime.model_services.registry import ModelServiceRegistry
from algen_agent_runtime.orchestration.container import build_container
from algen_agent_runtime.tools.adapters import remote_tool
from algen_agent_runtime.tools.authoring import Toolkit
from algen_agent_runtime.tools.contracts import (
    Idempotency,
    SideEffect,
    ToolDefinition,
)
from algen_agent_runtime.tools.registry import ToolRegistry

DEFINITION = ToolDefinition(
    name="ext.lookup",
    version="1.0.0",
    description="Looks a record up in another service",
    input_schema={},
    output_schema={},
    required_permissions=frozenset({"network.http"}),
    side_effect=SideEffect.READ,
    idempotency=Idempotency.KEYED,
)
MANIFEST = ModelServiceManifest(
    name="forecast",
    version="1.0.0",
    kind=ModelServiceKind.FORECAST,
    description="Forecast service",
    input_schema={"type": "object"},
    output_schema={"type": "object"},
)


def _settings(mode: str = "offline", **network: Any) -> AppSettings:
    return AppSettings.model_validate(
        {
            "network": {"mode": mode, **network},
            "providers": {"ollama": {"type": "ollama", "default_model": "llama3"}},
        }
    )


def _remote(endpoint: str, **options: Any) -> Any:
    return remote_tool(DEFINITION, endpoint, allowed_hosts=("tools.example.com",), **options)


def _service(endpoint: str, **options: Any) -> HTTPModelService:
    return HTTPModelService(MANIFEST, endpoint, **options)


def _toolkit(name: str = "crm") -> Toolkit:
    kit = Toolkit(name)

    @kit.tool()
    async def find(query: str) -> str:
        """Find a record."""
        return query

    return kit


# remote_tool -----------------------------------------------------------------------------------


def test_offline_refuses_a_remote_tool_that_is_not_local() -> None:
    with pytest.raises(
        ConfigurationError, match=r"offline: remote tool 'ext\.lookup' is not local"
    ):
        build_container(_settings(), additional_tools=[_remote("https://tools.example.com/run")])


@pytest.mark.parametrize(
    ("endpoint", "options"),
    [("http://127.0.0.1:9000/run", {}), ("https://tools.internal/run", {"local": True})],
)
def test_offline_accepts_a_loopback_or_local_remote_tool(
    endpoint: str, options: dict[str, Any]
) -> None:
    container = build_container(_settings(), additional_tools=[_remote(endpoint, **options)])
    assert "ext.lookup" in {tool.definition.name for tool in container.tools.list()}


def test_an_offline_tool_registry_refuses_a_remote_tool_registered_later() -> None:
    registry = ToolRegistry(offline=True)
    with pytest.raises(ConfigurationError, match=r"remote tool 'ext\.lookup' is not local"):
        registry.register(_remote("https://tools.example.com/run"))
    assert registry.list() == ()


def test_a_remote_tool_is_not_checked_online() -> None:
    container = build_container(
        _settings("online"), additional_tools=[_remote("https://tools.example.com/run")]
    )
    assert "ext.lookup" in {tool.definition.name for tool in container.tools.list()}


# HTTPModelService ------------------------------------------------------------------------------


def test_offline_refuses_an_http_model_service_that_is_not_local() -> None:
    container = build_container(_settings())
    with pytest.raises(
        ConfigurationError, match=r"offline: model service 'forecast@1\.0\.0' is not local"
    ):
        container.model_services.register(_service("https://models.example.com/predict"))
    assert container.model_services.discover() == ()


def test_offline_refuses_an_http_model_service_whose_health_check_is_not_local() -> None:
    registry = ModelServiceRegistry(offline=True)
    with pytest.raises(ConfigurationError, match="is not local"):
        registry.register(
            _service("http://127.0.0.1:9000/predict", health_endpoint="https://status.example.com/")
        )


@pytest.mark.parametrize(
    ("endpoint", "options"),
    [
        ("http://localhost:9000/predict", {"health_endpoint": "http://127.0.0.1:9000/healthz"}),
        ("https://models.internal/predict", {"local": True}),
    ],
)
def test_offline_accepts_a_loopback_or_local_http_model_service(
    endpoint: str, options: dict[str, Any]
) -> None:
    container = build_container(_settings())
    container.model_services.register(_service(endpoint, **options))
    assert [manifest.name for manifest in container.model_services.discover()] == ["forecast"]


def test_an_http_model_service_is_not_checked_online() -> None:
    registry = ModelServiceRegistry()
    registry.register(_service("https://models.example.com/predict"))
    assert len(registry.discover()) == 1


# Host toolkits ---------------------------------------------------------------------------------


def test_offline_refuses_a_host_toolkit_not_listed_in_offline_plugins() -> None:
    with pytest.raises(
        ConfigurationError, match=r"offline: toolkit 'crm' is not listed in network.offline_plugins"
    ):
        build_container(_settings(), additional_tools=[_toolkit("crm")])


def test_offline_accepts_a_host_toolkit_the_operator_listed() -> None:
    container = build_container(
        _settings(offline_plugins=["crm"]), additional_tools=[_toolkit("crm")]
    )
    assert "crm.find" in {tool.definition.name for tool in container.tools.list()}


# A fully local configuration still starts ------------------------------------------------------


def test_a_fully_local_offline_configuration_starts() -> None:
    settings = AppSettings.model_validate(
        {
            "network": {"mode": "offline", "offline_plugins": ["crm"]},
            "providers": {"ollama": {"type": "ollama", "default_model": "llama3"}},
            "mcp_servers": [
                {"name": "loop", "transport": "streamable_http", "url": "http://127.0.0.1:9/mcp"}
            ],
            "workflow_notifications": {"webhook_url": "https://127.0.0.1:8443/algen"},
        }
    )
    container = build_container(
        settings,
        additional_tools=[_remote("http://127.0.0.1:9000/run"), _toolkit("crm")],
    )
    container.model_services.register(_service("https://models.internal/predict", local=True))

    assert container.egress is not None and container.egress.offline
    names = {tool.definition.name for tool in container.tools.list()}
    assert {"ext.lookup", "crm.find"} <= names
    assert len(container.model_services.discover()) == 1
