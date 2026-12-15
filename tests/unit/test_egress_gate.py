"""The egress gate is asked before every model, MCP HTTP and HTTP tool call, fails closed, and
audits each refusal without content; network.mode: offline refuses what is not local."""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

import algen_agent_runtime.tools.builtin as builtin
import algen_agent_runtime.tools.http_api as http_api
from algen_agent_runtime import MeterCall
from algen_agent_runtime.config.settings import AppSettings
from algen_agent_runtime.events.bus import InMemoryAuditLog
from algen_agent_runtime.exceptions.errors import ConfigurationError, EgressDenied
from algen_agent_runtime.mcp.client import MCPClientManager
from algen_agent_runtime.mcp.contracts import (
    MCPSseServerConfig,
    MCPStdioServerConfig,
    MCPStreamableHttpServerConfig,
    mcp_server_is_local,
)
from algen_agent_runtime.models.base import ModelRouter
from algen_agent_runtime.models.providers.mock import MockModelProvider
from algen_agent_runtime.models.providers.openai_compatible import OpenAICompatibleProvider
from algen_agent_runtime.orchestration.container import build_container
from algen_agent_runtime.security import (
    EGRESS_AUDIT_ACTION,
    EgressGate,
    EgressGuard,
    EgressRequest,
    is_loopback_host,
)
from algen_agent_runtime.tools.builtin import http_tool
from algen_agent_runtime.tools.contracts import ToolContext
from algen_agent_runtime.tools.http_api import HttpToolConfig, http_api_tool
from algen_agent_runtime.types.contracts import (
    Message,
    ModelCapabilities,
    ModelProfile,
    ModelRequest,
    Role,
    RunRequest,
    RunStatus,
)

SECRET_PROMPT = "the merger closes on friday 7f3a9c"
CONTEXT = ToolContext(
    run_id="run-1",
    step_id="s",
    tenant_id="tenant-a",
    user_id="user-a",
    permissions=frozenset({"network.http"}),
    idempotency_key="k",
)
METER_CALL = MeterCall(tenant_id="tenant-a", user_id="user-a", run_id="run-1", purpose="step")


class Recorder:
    """An httpx transport handler that records every request and answers from ``reply``."""

    def __init__(self, reply: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.reply = reply or httpx.Response(500)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


class Gate:
    """Allows, refuses or breaks, and remembers what it was asked."""

    def __init__(self, decision: str = "allow", *, deny: frozenset[str] = frozenset()) -> None:
        self.decision = decision
        self.deny = deny
        self.asked: list[EgressRequest] = []

    async def check(self, request: EgressRequest) -> None:
        self.asked.append(request)
        if self.decision == "raise":
            raise RuntimeError("policy service unreachable")
        if self.decision == "deny" or request.registration_id in self.deny:
            raise EgressDenied("cloud calls are off for this tenant")
        if request.operation in self.deny:
            raise EgressDenied("refused")


CHAT_REPLY = httpx.Response(
    200,
    json={
        "id": "c",
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    },
)


def _cloud(recorder: Recorder) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        "cloud",
        "https://api.cloud.example/v1",
        None,
        "m",
        ModelCapabilities(chat=True, streaming=True, embeddings=True),
        client=recorder.client(),
    )


def _router(gate: EgressGate, recorder: Recorder, audit: InMemoryAuditLog) -> ModelRouter:
    router = ModelRouter(egress=EgressGuard(gate, audit=audit))
    router.register_provider(_cloud(recorder), registration_id="cloud")
    return router


PROFILES = (ModelProfile(name="d", provider="cloud", model="m"),)
REQUEST = ModelRequest(messages=(Message.text(Role.USER, SECRET_PROMPT),))


async def _stream(router: ModelRouter) -> list[Any]:
    return [event async for event in router.stream(REQUEST, PROFILES, meter_call=METER_CALL)]


async def _embed(router: ModelRouter) -> Any:
    return await router.embedding_provider("cloud").embed([SECRET_PROMPT], "embed-model")


# Model calls ---------------------------------------------------------------------------------


@pytest.mark.parametrize("decision", ["deny", "raise"])
async def test_a_refusing_or_failing_gate_sends_no_model_call(decision: str) -> None:
    recorder, audit = Recorder(CHAT_REPLY), InMemoryAuditLog()
    router = _router(Gate(decision), recorder, audit)

    with pytest.raises(EgressDenied) as generated:
        await router.generate(REQUEST, PROFILES, meter_call=METER_CALL)
    with pytest.raises(EgressDenied):
        await _stream(router)
    with pytest.raises(EgressDenied):
        await _embed(router)

    assert recorder.requests == []
    expected = "egress.denied" if decision == "deny" else "egress.gate_error"
    assert generated.value.code == expected
    events = await audit.list("tenant-a")
    assert [event.action for event in events] == [EGRESS_AUDIT_ACTION] * 2
    assert [event.metadata["operation"] for event in events] == ["generate", "stream"]
    # Embeddings are made outside a run here: audited under the egress tenant.
    (embed_event,) = await audit.list("_egress")
    assert embed_event.metadata["operation"] == "embed"
    for event in (*events, embed_event):
        assert event.outcome == "denied"
        assert event.metadata["reason"] == expected
        if decision == "raise":
            assert event.metadata["error_type"] == "RuntimeError"


async def test_a_failing_gate_does_not_leak_its_error_text() -> None:
    router = _router(Gate("raise"), Recorder(), InMemoryAuditLog())
    with pytest.raises(EgressDenied) as refused:
        await router.generate(REQUEST, PROFILES, meter_call=METER_CALL)
    assert "unreachable" not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


async def test_an_allowing_gate_lets_model_calls_through_and_is_told_who_calls() -> None:
    recorder, gate = Recorder(CHAT_REPLY), Gate()
    router = _router(gate, recorder, InMemoryAuditLog())

    response = await router.generate(REQUEST, PROFILES, meter_call=METER_CALL)

    assert response.message.text_content == "hello"
    assert len(recorder.requests) == 1
    (asked,) = gate.asked
    assert asked == EgressRequest(
        kind="model",
        registration_id="cloud",
        operation="generate",
        host="api.cloud.example",
        local=False,
        model="m",
        tenant_id="tenant-a",
        user_id="user-a",
        run_id="run-1",
        purpose="step",
    )


async def test_an_allowing_gate_lets_embeddings_through() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": [{"embedding": [0.5, 0.5]}]}))
    gate = Gate()
    router = _router(gate, recorder, InMemoryAuditLog())

    assert await _embed(router) == [[0.5, 0.5]]
    assert len(recorder.requests) == 1
    assert gate.asked[0].operation == "embed" and gate.asked[0].model == "embed-model"


async def test_a_refused_candidate_falls_back_to_the_next_one() -> None:
    recorder, gate = Recorder(CHAT_REPLY), Gate(deny=frozenset({"cloud"}))
    router = ModelRouter(egress=EgressGuard(gate))
    router.register_provider(_cloud(recorder), registration_id="cloud")
    router.register_provider(
        MockModelProvider(["from local"]), registration_id="lan", is_local=True
    )
    profiles = (
        ModelProfile(name="c", provider="cloud", model="m", routing_preference="ordered"),
        ModelProfile(name="l", provider="lan", model="m", routing_preference="ordered"),
    )

    response = await router.generate(REQUEST, profiles, meter_call=METER_CALL)

    assert response.message.text_content == "from local"
    assert recorder.requests == []
    assert [(asked.registration_id, asked.local) for asked in gate.asked] == [
        ("cloud", False),
        ("lan", True),
    ]


async def test_the_denial_audit_carries_no_content() -> None:
    audit = InMemoryAuditLog()
    router = _router(Gate("deny"), Recorder(), audit)
    with pytest.raises(EgressDenied):
        await router.generate(REQUEST, PROFILES, meter_call=METER_CALL)

    (event,) = await audit.list("tenant-a")
    assert event.actor_id == "user-a" and event.resource_id == "model:cloud"
    assert set(event.metadata) <= {
        "kind",
        "registration_id",
        "operation",
        "host",
        "local",
        "model",
        "tenant_id",
        "user_id",
        "run_id",
        "purpose",
        "tool",
        "reason",
        "error_type",
    }
    serialized = event.model_dump_json()
    assert SECRET_PROMPT not in serialized
    assert "cloud calls are off" not in serialized


async def test_a_failing_audit_log_still_refuses() -> None:
    class BrokenAudit(InMemoryAuditLog):
        async def append(self, event: Any) -> None:
            raise OSError("disk full")

    router = _router(Gate("deny"), Recorder(), BrokenAudit())
    with pytest.raises(EgressDenied):
        await router.generate(REQUEST, PROFILES, meter_call=METER_CALL)


async def test_a_run_refused_by_the_gate_fails_and_is_audited() -> None:
    settings = AppSettings.model_validate(
        {
            "providers": {"mock": {"type": "mock", "default_model": "deterministic"}},
            "agents": [
                {
                    "name": "answerer",
                    "version": "1.0.0",
                    "description": "d",
                    "system_instructions": "Answer.",
                    "default_model": {"name": "d", "provider": "mock", "model": "deterministic"},
                }
            ],
        }
    )
    gate = Gate("deny")
    container = build_container(settings, egress_gate=gate)
    provider = container.runtime.router.provider("mock")
    assert isinstance(provider, MockModelProvider)
    provider.queue("never sent")

    result = await container.runtime.run(
        RunRequest(agent="answerer", input=SECRET_PROMPT, tenant_id="tenant-a", user_id="user-a")
    )

    assert result.status == RunStatus.FAILED
    assert provider.requests == []  # the provider was never called
    assert gate.asked[0].local is True and gate.asked[0].run_id == result.run_id
    denials = [
        event
        for event in await container.runtime.audits.list("tenant-a")
        if event.action == EGRESS_AUDIT_ACTION
    ]
    assert denials and SECRET_PROMPT not in json.dumps([e.model_dump(mode="json") for e in denials])
    await container.aclose()


# HTTP tools ----------------------------------------------------------------------------------


@pytest.fixture
def resolved(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record outbound URL checks (DNS resolution) instead of resolving real hosts."""
    checked: list[str] = []

    async def check(url: str, allowed: tuple[str, ...], private: bool) -> list[str]:
        checked.append(url)
        return ["93.184.216.34"]

    monkeypatch.setattr(builtin, "validate_outbound_url", check)
    monkeypatch.setattr(http_api, "validate_outbound_url", check)
    return checked


@pytest.mark.parametrize("decision", ["deny", "raise"])
async def test_core_http_refused_by_the_gate_sends_nothing(
    decision: str, resolved: list[str]
) -> None:
    recorder, audit = Recorder(httpx.Response(200)), InMemoryAuditLog()
    tool = http_tool(
        allowed_hosts=("api.example.com",),
        client=recorder.client(),
        egress=EgressGuard(Gate(decision), audit=audit),
    )
    with pytest.raises(EgressDenied):
        await tool.execute({"url": "https://api.example.com/x?q=secret"}, CONTEXT)
    assert recorder.requests == [] and resolved == []
    (event,) = await audit.list("tenant-a")
    assert event.resource_id == "http:core.http" and event.metadata["host"] == "api.example.com"
    assert "secret" not in event.model_dump_json()


async def test_core_http_allowed_by_the_gate_is_sent(resolved: list[str]) -> None:
    recorder, gate = Recorder(httpx.Response(200, text="ok")), Gate()
    tool = http_tool(
        allowed_hosts=("api.example.com",), client=recorder.client(), egress=EgressGuard(gate)
    )
    result = await tool.execute({"url": "https://api.example.com/x"}, CONTEXT)
    assert result["body"] == "ok" and len(recorder.requests) == 1
    (asked,) = gate.asked
    assert (asked.kind, asked.tool, asked.run_id, asked.local) == (
        "http",
        "core.http",
        "run-1",
        False,
    )


async def test_declared_http_tool_refused_by_the_gate_sends_nothing(resolved: list[str]) -> None:
    recorder = Recorder(httpx.Response(200, json={}))

    async def secrets(reference: str) -> str:
        raise AssertionError("not reached")

    tool = http_api_tool(
        HttpToolConfig.model_validate(
            {"name": "status.read", "description": "s", "url": "https://api.example.com/status"}
        ),
        allowed_hosts=("api.example.com",),
        secrets=secrets,
        client=recorder.client(),
        egress=EgressGuard(Gate("deny")),
    )
    with pytest.raises(EgressDenied):
        await tool.execute({}, CONTEXT)
    assert recorder.requests == [] and resolved == []


# MCP -----------------------------------------------------------------------------------------


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def initialize(self) -> None:
        pass

    async def list_tools(self, cursor: str | None = None) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            tools=[SimpleNamespace(name="echo", description="e", inputSchema=None)]
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        from types import SimpleNamespace

        self.calls.append(name)
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text="echoed")])


REMOTE = MCPStreamableHttpServerConfig(name="remote", url="https://mcp.example.com/mcp")


@pytest.mark.parametrize("decision", ["deny", "raise"])
async def test_mcp_http_refused_by_the_gate_sends_nothing(decision: str) -> None:
    pytest.importorskip("mcp")
    recorder, audit = Recorder(), InMemoryAuditLog()

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return recorder.client()

    manager = MCPClientManager(
        (REMOTE,), http_client_factory=factory, egress=EgressGuard(Gate(decision), audit=audit)
    )
    with pytest.raises(EgressDenied):
        await manager.discover_tools()
    assert recorder.requests == []
    (event,) = await audit.list("_egress")
    assert event.resource_id == "mcp:remote" and event.metadata["operation"] == "connect"
    await manager.close()


async def test_mcp_http_allowed_by_the_gate_reaches_the_transport() -> None:
    pytest.importorskip("mcp")
    recorder = Recorder(httpx.Response(503))

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return recorder.client()

    gate = Gate()
    manager = MCPClientManager((REMOTE,), http_client_factory=factory, egress=EgressGuard(gate))
    with pytest.raises(BaseException) as failed:
        await manager.discover_tools()
    assert not isinstance(failed.value, EgressDenied)
    assert recorder.requests and recorder.requests[0].url.host == "mcp.example.com"
    assert gate.asked[0].host == "mcp.example.com" and gate.asked[0].local is False
    await manager.close()


async def test_mcp_tool_call_refused_by_the_gate_never_reaches_the_server() -> None:
    session = FakeSession()

    async def session_factory(config: Any, stack: AsyncExitStack) -> Any:
        return session

    gate = Gate(deny=frozenset({"call_tool"}))
    manager = MCPClientManager((REMOTE,), session_factory=session_factory, egress=EgressGuard(gate))
    (tool,) = await manager.discover_tools()
    with pytest.raises(EgressDenied):
        await tool.execute({}, CONTEXT)
    assert session.calls == []
    asked = gate.asked[-1]
    assert (asked.operation, asked.tenant_id, asked.run_id, asked.tool) == (
        "call_tool",
        "tenant-a",
        "run-1",
        tool.definition.name,
    )

    gate.deny = frozenset()
    assert (await tool.execute({}, CONTEXT))["text"] == "echoed"
    assert session.calls == ["echo"]


async def test_stdio_mcp_servers_are_not_asked_about() -> None:
    session = FakeSession()

    async def session_factory(config: Any, stack: AsyncExitStack) -> Any:
        return session

    gate = Gate("deny")
    manager = MCPClientManager(
        (MCPStdioServerConfig(name="local", command="/bin/true"),),
        session_factory=session_factory,
        egress=EgressGuard(gate),
    )
    (tool,) = await manager.discover_tools()
    await tool.execute({}, CONTEXT)
    assert gate.asked == [] and session.calls == ["echo"]


# Offline mode --------------------------------------------------------------------------------


@pytest.mark.parametrize("provider_type", ["anthropic", "openai"])
def test_offline_refuses_a_hosted_provider_at_start(provider_type: str) -> None:
    with pytest.raises(ValidationError, match=r"network.mode is offline.*claude \("):
        AppSettings.model_validate(
            {
                "network": {"mode": "offline"},
                "providers": {
                    "claude": {
                        "type": provider_type,
                        "default_model": "m",
                        "api_key": "env://KEY",
                    }
                },
            }
        )


def test_offline_accepts_local_providers_and_builds() -> None:
    settings = AppSettings.model_validate(
        {
            "network": {"mode": "offline"},
            "providers": {
                "ollama": {"type": "ollama", "default_model": "llama3"},
                "on_prem": {
                    "type": "openai_compatible",
                    "default_model": "m",
                    "base_url": "http://gpu-01.internal:8000/v1",
                    "local": True,
                },
                "mock": {"type": "mock", "default_model": "deterministic"},
            },
            "mcp_servers": [
                {"name": "loop", "transport": "streamable_http", "url": "http://127.0.0.1:9/mcp"},
                {
                    "name": "lan",
                    "transport": "sse",
                    "url": "https://tools.internal/sse",
                    "local": True,
                },
            ],
        }
    )
    container = build_container(settings)
    assert container.egress is not None and container.egress.offline
    assert container.runtime.router.registration_ids() == ("mock", "ollama", "on_prem")


def test_network_mode_defaults_to_online() -> None:
    settings = AppSettings.model_validate(
        {"providers": {"c": {"type": "anthropic", "default_model": "m", "api_key": "env://K"}}}
    )
    assert settings.network.mode == "online"


def test_offline_refuses_a_remote_mcp_http_server_at_start() -> None:
    with pytest.raises(ValidationError, match=r"MCP HTTP servers that are not local: remote"):
        AppSettings.model_validate(
            {
                "network": {"mode": "offline"},
                "mcp_servers": [
                    {"name": "remote", "transport": "streamable_http", "url": REMOTE.url}
                ],
            }
        )


def test_local_true_on_a_hosted_provider_needs_its_own_endpoint() -> None:
    with pytest.raises(ValidationError, match="local: true needs base_url"):
        AppSettings.model_validate(
            {
                "providers": {
                    "c": {
                        "type": "anthropic",
                        "default_model": "m",
                        "api_key": "env://K",
                        "local": True,
                    }
                }
            }
        )


def test_offline_router_and_mcp_client_refuse_what_is_not_local() -> None:
    offline = EgressGuard(offline=True)
    router = ModelRouter(egress=offline)
    with pytest.raises(ConfigurationError, match="offline: model provider 'cloud' is not local"):
        router.register_provider(_cloud(Recorder()), registration_id="cloud")
    router.register_provider(MockModelProvider(), registration_id="lan", is_local=True)

    with pytest.raises(ConfigurationError, match="offline: MCP server 'remote' is not local"):
        MCPClientManager((REMOTE,), egress=offline)
    manager = MCPClientManager(egress=offline)
    manager.add_server(MCPSseServerConfig(name="loop", url="http://localhost:9/sse"))
    with pytest.raises(ConfigurationError):
        manager.add_server(REMOTE)


async def test_offline_refuses_http_tool_requests_to_hosts_that_are_not_local(
    resolved: list[str],
) -> None:
    recorder, audit = Recorder(httpx.Response(200)), InMemoryAuditLog()
    tool = http_tool(
        allowed_hosts=("api.example.com", "localhost"),
        client=recorder.client(),
        egress=EgressGuard(offline=True, audit=audit),
    )
    with pytest.raises(EgressDenied) as refused:
        await tool.execute({"url": "https://api.example.com/"}, CONTEXT)
    assert refused.value.code == "egress.offline" and recorder.requests == []
    (event,) = await audit.list("tenant-a")
    assert event.metadata["reason"] == "egress.offline"

    await tool.execute({"url": "http://localhost:8080/"}, CONTEXT)
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        ("localhost", True),
        ("api.localhost", True),
        ("127.0.0.1", True),
        ("127.8.0.1", True),
        ("[::1]", True),
        ("::1", True),
        ("10.0.0.1", False),
        ("example.com", False),
        ("localhost.example.com", False),
        ("", False),
        (None, False),
    ],
)
def test_is_loopback_host(host: str | None, loopback: bool) -> None:
    assert is_loopback_host(host) is loopback


def test_mcp_server_locality() -> None:
    assert mcp_server_is_local(MCPStdioServerConfig(name="s1", command="/bin/true"))
    assert mcp_server_is_local(MCPSseServerConfig(name="s2", url="http://127.0.0.1:1/sse"))
    assert not mcp_server_is_local(REMOTE)
    assert mcp_server_is_local(REMOTE.model_copy(update={"local": True}))


# Offline mode: what the gate cannot see is refused at start (review on #177) -------------------


def _offline_agent(plugins: tuple[str, ...]) -> dict[str, Any]:
    return {
        "name": "helper",
        "version": "1.0.0",
        "description": "d",
        "system_instructions": "s",
        "default_model": {"name": "m", "provider": "ollama", "model": "llama3"},
        "domain_plugins": list(plugins),
    }


def _offline(**extra: Any) -> dict[str, Any]:
    return {
        "network": {"mode": "offline", **extra.pop("network", {})},
        "providers": {"ollama": {"type": "ollama", "default_model": "llama3"}},
        **extra,
    }


def test_offline_refuses_a_plugin_the_operator_has_not_listed() -> None:
    # A connector's own HTTP, IMAP or database client never reaches the gate.
    with pytest.raises(ValidationError, match=r"not listed in network.offline_plugins: gmail"):
        AppSettings.model_validate(
            _offline(
                agents=[_offline_agent(("gmail", "files"))], network={"offline_plugins": ["files"]}
            )
        )


def test_offline_accepts_plugins_the_operator_listed() -> None:
    settings = AppSettings.model_validate(
        _offline(agents=[_offline_agent(("files",))], network={"offline_plugins": ["files"]})
    )
    assert settings.network.offline_plugins == ("files",)


def test_offline_plugins_are_not_checked_online() -> None:
    settings = AppSettings.model_validate(
        {
            "providers": {"ollama": {"type": "ollama", "default_model": "llama3"}},
            "agents": [_offline_agent(("gmail",))],
        }
    )
    assert settings.network.mode == "online"


def test_offline_refuses_a_notification_webhook_that_is_not_local() -> None:
    with pytest.raises(ValidationError, match="workflow_notifications webhook that is not local"):
        AppSettings.model_validate(
            _offline(workflow_notifications={"webhook_url": "https://hooks.example.com/algen"})
        )


@pytest.mark.parametrize(
    "notifications",
    [
        {"webhook_url": "https://127.0.0.1:8443/algen"},
        {"webhook_url": "https://ops.internal/algen", "local": True},
    ],
)
def test_offline_accepts_a_loopback_or_local_notification_webhook(
    notifications: dict[str, Any],
) -> None:
    settings = AppSettings.model_validate(_offline(workflow_notifications=notifications))
    assert settings.workflow_notifications is not None


async def test_an_egress_refusal_releases_the_governance_grant_and_falls_back() -> None:
    # Governance is asked first and may reserve spend; the egress gate then refuses the
    # candidate, so its grant is released and the next candidate answers.
    from test_call_governor import PROFILES as GOVERNED
    from test_call_governor import RecordingGovernor, request

    governor = RecordingGovernor()
    router = ModelRouter(governor=governor, egress=EgressGuard(Gate(deny=frozenset({"primary"}))))
    router.register_provider(MockModelProvider(["from first"]), registration_id="primary")
    router.register_provider(MockModelProvider(["from second"]), registration_id="backup")

    response = await router.generate(request(), GOVERNED)

    assert response.message.text_content == "from second"
    released, used = governor.settled
    assert released == ("grant-1", "m-1", None, None)
    assert used[0] == "grant-2" and used[1] == "m-2"
