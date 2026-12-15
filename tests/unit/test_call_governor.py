"""An external governance service (``CallGovernor``) is asked before every run, model call and
tool call (0.2.0b6, issues #160 and #180).

Up to 0.2.0b5 ``telemetry.traccia.governance_enabled`` was accepted but nothing applied it: no run,
model call or tool call ever reached Traccia's policy enforcement point. These tests hold the
Runtime side of the contract with a recording governor; ``test_traccia_governance.py`` holds the
Traccia side.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from conftest import make_agent, make_runtime

from algen_agent_runtime.exceptions.errors import GovernanceDeniedError, ProviderError
from algen_agent_runtime.governance import CallGovernor, GovernedModelCall, ModelCallGrant
from algen_agent_runtime.models.base import ModelRouter
from algen_agent_runtime.models.providers.mock import MockModelProvider, tool_call_response
from algen_agent_runtime.tools.contracts import SideEffect, Tool, ToolContext, ToolDefinition
from algen_agent_runtime.types.contracts import (
    ErrorKind,
    Message,
    ModelProfile,
    ModelRequest,
    Role,
    RunRequest,
    RunStatus,
    ToolPolicy,
)

# A made-up key, split so secret scanners do not read it as one.
FAKE_KEY = "sk-live-" + "abc123def456"

OBJECT_WITH_KEY = {
    "type": "object",
    "properties": {"query": {"type": "string"}, "api_key": {"type": "string"}},
    "additionalProperties": False,
}


class RecordingGovernor:
    """Records every question; refuses what it is told to."""

    def __init__(
        self,
        *,
        refuse_run: bool = False,
        refuse_models: frozenset[str] = frozenset(),
        refuse_tools: frozenset[str] = frozenset(),
        reshape: ModelCallGrant | None = None,
    ) -> None:
        self.refuse_run = refuse_run
        self.refuse_models = refuse_models
        self.refuse_tools = refuse_tools
        self.reshape = reshape
        self.runs: list[str] = []
        self.model_calls: list[GovernedModelCall] = []
        self.settled: list[tuple[Any, str, int | None, int | None]] = []
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []

    async def check_run(self, *, agent_id: str, agent_name: str, tenant_id: str) -> None:
        self.runs.append(agent_id)
        if self.refuse_run:
            raise GovernanceDeniedError("governance.blocked", "agent blocked by policy")

    async def check_model_call(self, call: GovernedModelCall) -> ModelCallGrant | None:
        self.model_calls.append(call)
        if call.registration_id in self.refuse_models:
            raise GovernanceDeniedError("governance.blocked", "model boundary")
        if self.reshape is not None:
            return self.reshape
        return ModelCallGrant(handle=f"grant-{len(self.model_calls)}")

    async def settle_model_call(
        self,
        grant: ModelCallGrant | None,
        *,
        model: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> None:
        self.settled.append((grant.handle if grant else None, model, input_tokens, output_tokens))

    async def check_tool_call(
        self, *, tool: str, arguments: Mapping[str, Any], tenant_id: str, run_id: str
    ) -> None:
        self.tool_calls.append((tool, dict(arguments)))
        if tool in self.refuse_tools:
            raise GovernanceDeniedError("governance.blocked", "tool not allowed")


def request() -> ModelRequest:
    return ModelRequest(messages=(Message.text(Role.USER, "hello there"),), max_output_tokens=500)


class _Named(MockModelProvider):
    def __init__(self, provider_id: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.provider_id = provider_id  # type: ignore[misc]


def two_providers(governor: RecordingGovernor) -> tuple[ModelRouter, MockModelProvider, Any]:
    router = ModelRouter(governor=governor)
    first = MockModelProvider(["from first"])
    second = _Named("anthropic", ["from second"])
    router.register_provider(first, registration_id="primary")
    router.register_provider(second, registration_id="backup")
    return router, first, second


PROFILES = (
    ModelProfile(name="a", provider="primary", model="m-1"),
    ModelProfile(name="b", provider="backup", model="m-2"),
)


def test_the_governor_protocol_is_runtime_checkable() -> None:
    assert isinstance(RecordingGovernor(), CallGovernor)


# --- model calls ---------------------------------------------------------------------------------


async def test_each_model_call_is_checked_then_settled_with_its_usage() -> None:
    governor = RecordingGovernor()
    router, _first, _ = two_providers(governor)

    response = await router.generate(request(), PROFILES)

    assert response.message.text_content == "from first"
    (call,) = governor.model_calls
    assert call.registration_id == "primary"
    assert call.vendor == "mock"
    assert call.model == "m-1"
    assert call.max_output_tokens == 500
    assert call.input_tokens > 0
    assert governor.settled == [("grant-1", "m-1", 10, response.usage.output_tokens)]


async def test_a_refused_candidate_falls_back_and_is_never_sent() -> None:
    governor = RecordingGovernor(refuse_models=frozenset({"primary"}))
    router, first, _second = two_providers(governor)

    response = await router.generate(request(), PROFILES)

    assert response.message.text_content == "from second"
    assert first.requests == []
    assert [call.registration_id for call in governor.model_calls] == ["primary", "backup"]
    assert governor.model_calls[1].vendor == "anthropic"


async def test_when_every_candidate_is_refused_the_refusal_is_raised() -> None:
    governor = RecordingGovernor(refuse_models=frozenset({"primary", "backup"}))
    router, first, second = two_providers(governor)

    with pytest.raises(GovernanceDeniedError) as raised:
        await router.generate(request(), PROFILES)

    assert raised.value.code == "governance.blocked"
    assert first.requests == [] and second.requests == []
    assert governor.settled == []


async def test_a_failed_call_releases_what_the_check_reserved() -> None:
    governor = RecordingGovernor()
    router = ModelRouter(governor=governor)

    def fail(_: ModelRequest) -> Any:
        raise ProviderError("down", ErrorKind.UNAVAILABLE, retryable=True)

    router.register_provider(MockModelProvider(handler=fail), registration_id="primary")

    with pytest.raises(ProviderError):
        await router.generate(request(), PROFILES[:1])

    assert governor.settled == [("grant-1", "m-1", None, None)]


async def test_a_reshape_to_an_allowed_model_and_lower_cap_is_applied() -> None:
    governor = RecordingGovernor(
        reshape=ModelCallGrant(model="m-cheap", max_output_tokens=100, handle="r")
    )
    router, first, _ = two_providers(governor)

    await router.generate(request(), PROFILES[:1], frozenset({"primary/m-1", "primary/m-cheap"}))

    (sent,) = first.requests
    assert sent.model == "m-cheap"
    assert sent.max_output_tokens == 100


async def test_a_reshape_never_raises_the_output_cap() -> None:
    governor = RecordingGovernor(reshape=ModelCallGrant(max_output_tokens=9_000, handle="r"))
    router, first, _ = two_providers(governor)

    await router.generate(request(), PROFILES[:1])

    assert first.requests[0].max_output_tokens == 500


async def test_a_reshape_outside_the_allowlist_is_refused_and_released() -> None:
    governor = RecordingGovernor(reshape=ModelCallGrant(model="m-other", handle="r"))
    router, first, _ = two_providers(governor)

    with pytest.raises(GovernanceDeniedError) as raised:
        await router.generate(request(), PROFILES[:1], frozenset({"primary/m-1"}))

    assert raised.value.code == "governance.reshape_refused"
    assert first.requests == []
    assert governor.settled == [("r", "m-1", None, None)]


async def test_a_streamed_call_is_checked_and_settled() -> None:
    governor = RecordingGovernor()
    router, _first, _ = two_providers(governor)

    events = [event async for event in router.stream(request(), PROFILES)]

    assert events[-1].response is not None
    assert [call.streaming for call in governor.model_calls] == [True]
    handle, model, input_tokens, _output_tokens = governor.settled[0]
    assert (handle, model, input_tokens) == ("grant-1", "m-1", 10)


async def test_a_stream_refused_everywhere_raises_the_refusal() -> None:
    governor = RecordingGovernor(refuse_models=frozenset({"primary", "backup"}))
    router, _, _ = two_providers(governor)

    with pytest.raises(GovernanceDeniedError):
        async for _ in router.stream(request(), PROFILES):
            pass


async def test_without_a_governor_nothing_changes() -> None:
    router = ModelRouter()
    router.register_provider(MockModelProvider(["ok"]), registration_id="primary")

    response = await router.generate(request(), PROFILES[:1])

    assert response.message.text_content == "ok"


# --- runs ----------------------------------------------------------------------------------------


def run_request() -> RunRequest:
    return RunRequest(agent="test-agent", input="go", tenant_id="t", user_id="u")


async def test_a_blocked_agent_fails_before_its_first_model_call() -> None:
    provider = MockModelProvider(["never"])
    governor = RecordingGovernor(refuse_run=True)
    runtime = make_runtime(provider)
    runtime.call_governor = governor

    result = await runtime.run(run_request())

    assert result.status == RunStatus.FAILED
    assert result.error_type == "GovernanceDeniedError"
    assert provider.requests == []
    assert governor.runs == ["test-agent"]
    failed = [e for e in await runtime.events.history(result.run_id) if e.type == "run.failed"]
    assert failed[-1].data["reason"] == "governance_denied"
    assert failed[-1].data["code"] == "governance.blocked"


async def test_an_allowed_agent_runs_and_its_model_calls_are_governed() -> None:
    provider = MockModelProvider(["fine"])
    governor = RecordingGovernor()
    runtime = make_runtime(provider)
    runtime.call_governor = governor
    runtime.router = ModelRouter(governor=governor)
    runtime.router.register_provider(provider)

    result = await runtime.run(run_request())

    assert result.status == RunStatus.COMPLETED, result.error
    assert governor.runs == ["test-agent"]
    assert [call.purpose for call in governor.model_calls] == ["step"]
    assert governor.model_calls[0].run_id == result.run_id


async def test_a_model_call_refused_everywhere_fails_the_run_with_the_code() -> None:
    provider = MockModelProvider(["never"])
    governor = RecordingGovernor(refuse_models=frozenset({"mock"}))
    runtime = make_runtime(provider)
    runtime.router = ModelRouter(governor=governor)
    runtime.router.register_provider(provider)

    result = await runtime.run(run_request())

    assert result.status == RunStatus.FAILED
    assert provider.requests == []
    failed = [e for e in await runtime.events.history(result.run_id) if e.type == "run.failed"]
    assert failed[-1].data["code"] == "governance.blocked"


# --- tool calls ----------------------------------------------------------------------------------


def lookup_tool(calls: list[dict[str, Any]]) -> Tool:
    async def handler(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        calls.append(arguments)
        return {"ok": True}

    return Tool(
        ToolDefinition(
            name="crm.lookup",
            version="1",
            description="Look a customer up.",
            input_schema=OBJECT_WITH_KEY,
            output_schema={"type": "object"},
            side_effect=SideEffect.READ,
            idempotency="keyed",
        ),
        handler,
    )


def runtime_with_tool(governor: RecordingGovernor, calls: list[dict[str, Any]]) -> Any:
    provider = MockModelProvider(
        [
            tool_call_response("crm.lookup", {"query": "acme", "api_key": FAKE_KEY}),
            "done",
        ]
    )
    runtime = make_runtime(
        provider,
        make_agent(
            enabled_tools=frozenset({"crm.lookup"}),
            tool_policy=ToolPolicy(on_error="return_to_model"),
        ),
    )
    runtime.tools.register(lookup_tool(calls))
    runtime.tool_executor._governor = governor
    return runtime


async def test_a_tool_call_is_checked_with_credentials_masked() -> None:
    governor = RecordingGovernor()
    calls: list[dict[str, Any]] = []
    runtime = runtime_with_tool(governor, calls)

    result = await runtime.run(run_request())

    assert result.status == RunStatus.COMPLETED, result.error
    assert calls == [{"query": "acme", "api_key": FAKE_KEY}]
    ((tool, arguments),) = governor.tool_calls
    assert tool == "crm.lookup"
    assert arguments["query"] == "acme"
    assert FAKE_KEY not in repr(arguments)


async def test_a_refused_tool_call_is_never_run_or_recorded() -> None:
    governor = RecordingGovernor(refuse_tools=frozenset({"crm.lookup"}))
    calls: list[dict[str, Any]] = []
    runtime = runtime_with_tool(governor, calls)

    result = await runtime.run(run_request())

    assert calls == []
    assert list(await runtime.tool_executor.executions.list_for_runs("t", [result.run_id])) == []


async def test_a_resumed_run_is_checked_again() -> None:
    governor = RecordingGovernor()
    written: list[dict[str, Any]] = []

    async def handler(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        written.append(arguments)
        return {"ok": True}

    provider = MockModelProvider([tool_call_response("crm.update", {"query": "acme"}), "done"])
    runtime = make_runtime(provider, make_agent(enabled_tools=frozenset({"crm.update"})))
    runtime.tools.register(
        Tool(
            ToolDefinition(
                name="crm.update",
                version="1",
                description="Update a customer.",
                input_schema=OBJECT_WITH_KEY,
                output_schema={"type": "object"},
                side_effect=SideEffect.WRITE,
                idempotency="keyed",
            ),
            handler,
        )
    )
    runtime.call_governor = governor
    paused = await runtime.run(run_request())
    assert paused.status == RunStatus.AWAITING_APPROVAL, paused.error

    # Blocked in Traccia while the run waited for its approver.
    governor.refuse_run = True
    await runtime.resume(paused.run_id, "t", {"decision": "approved"})
    result = await runtime.wait(paused.run_id, "t")

    assert result.status == RunStatus.FAILED
    assert result.error_type == "GovernanceDeniedError"
    assert written == []
    assert governor.runs == ["test-agent", "test-agent"]
