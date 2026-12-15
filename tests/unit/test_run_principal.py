"""A run's principal narrows the agent's tool permissions, keys cached tool results, and is
never stored; ToolContext's repr shows no secrets."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from conftest import make_agent, make_runtime

from algen_agent_runtime.cache import CachePolicy, CacheScope, CacheService, InMemoryCacheStore
from algen_agent_runtime.exceptions.errors import PolicyDeniedError
from algen_agent_runtime.models.providers.mock import MockModelProvider, tool_call_response
from algen_agent_runtime.policies.engine import CompositePolicyEngine
from algen_agent_runtime.runtime.runtime import AgentRuntime
from algen_agent_runtime.tools.contracts import (
    Idempotency,
    SideEffect,
    Tool,
    ToolContext,
    ToolDefinition,
)
from algen_agent_runtime.tools.executor import ToolExecutor
from algen_agent_runtime.tools.registry import ToolRegistry
from algen_agent_runtime.types.contracts import (
    PrincipalReference,
    RunPrincipal,
    RunRequest,
    RunState,
    RunStatus,
)

ROLE = "role-auditor-5d1e"
PERMISSION_MARK = "ledger.export-9b2c"


def _docs_tool(calls: list[RunPrincipal | None], *, approval: bool = False) -> Tool:
    def read(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        calls.append(context.principal)
        return {"documents": ["handbook"]}

    return Tool(
        ToolDefinition(
            name="docs.search",
            version="1",
            description="Search the documents the user may read",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            required_permissions=frozenset({"docs.read"}),
            side_effect=SideEffect.READ,
            idempotency=Idempotency.IDEMPOTENT,
            requires_approval=approval,
        ),
        read,
    )


def _runtime(agent_permissions: frozenset[str], calls: list[RunPrincipal | None]) -> AgentRuntime:
    provider = MockModelProvider([tool_call_response("docs.search", {}), "done"])
    runtime = make_runtime(
        provider,
        make_agent(enabled_tools=frozenset({"docs.search"}), tool_permissions=agent_permissions),
    )
    runtime.tools.register(_docs_tool(calls))
    return runtime


def _request(principal: RunPrincipal | None) -> RunRequest:
    return RunRequest(
        agent="test-agent", input="find it", tenant_id="t", user_id="alice", principal=principal
    )


async def test_a_principal_without_the_permission_is_refused_the_tool() -> None:
    calls: list[RunPrincipal | None] = []
    runtime = _runtime(frozenset({"docs.read"}), calls)
    principal = RunPrincipal(id="alice", permissions=frozenset({"tickets.read"}))

    result = await runtime.run(_request(principal))

    # Refused like a tool the agent itself may not call (tool_policy.on_error decides the rest).
    assert result.status == RunStatus.FAILED
    assert result.error_type == "PolicyDeniedError" and "docs.read" in (result.error or "")
    assert calls == []


async def test_a_principal_with_the_permission_runs_the_tool_and_is_shown_to_it() -> None:
    calls: list[RunPrincipal | None] = []
    runtime = _runtime(frozenset({"docs.read"}), calls)
    principal = RunPrincipal(
        id="alice", roles=frozenset({"reader"}), permissions=frozenset({"docs.read"})
    )

    await runtime.run(_request(principal))

    assert calls == [principal]


async def test_the_agent_still_caps_a_broader_principal() -> None:
    calls: list[RunPrincipal | None] = []
    runtime = _runtime(frozenset({"tickets.read"}), calls)
    principal = RunPrincipal(id="admin", permissions=frozenset({"docs.read", "tickets.read"}))

    result = await runtime.run(_request(principal))

    assert result.status == RunStatus.FAILED and result.error_type == "PolicyDeniedError"
    assert calls == []


async def test_without_a_principal_the_agent_permissions_apply_as_before() -> None:
    calls: list[RunPrincipal | None] = []
    runtime = _runtime(frozenset({"docs.read"}), calls)

    await runtime.run(_request(None))

    assert calls == [None]


async def test_the_principal_is_never_stored_only_its_id_and_fingerprint() -> None:
    calls: list[RunPrincipal | None] = []
    runtime = _runtime(frozenset({"docs.read"}), calls)
    principal = RunPrincipal(
        id="alice", roles=frozenset({ROLE}), permissions=frozenset({"docs.read", PERMISSION_MARK})
    )

    result = await runtime.run(_request(principal))

    stored = await runtime.runs.get(result.run_id, "t")
    assert stored is not None
    assert stored.request.principal is None
    assert stored.principal == PrincipalReference(id="alice", fingerprint=principal.fingerprint)
    persisted = [
        stored.model_dump_json(),
        RunState.model_validate_json(stored.model_dump_json()).model_dump_json(),
        *(event.model_dump_json() for event in await runtime.events.history(result.run_id)),
        *(event.model_dump_json() for event in await runtime.audits.list("t")),
    ]
    for text in persisted:
        assert ROLE not in text and PERMISSION_MARK not in text
    assert principal.fingerprint in persisted[0]
    # The request itself never serializes it either.
    assert "principal" not in _request(principal).model_dump()
    assert ROLE not in repr(_request(principal)) and ROLE not in repr(principal)
    # It is released once the run has ended.
    assert result.run_id not in runtime._principals


async def test_a_run_whose_principal_this_process_lost_runs_tools_without_permissions() -> None:
    runtime = _runtime(frozenset({"docs.read", "context.read"}), [])
    agent = runtime.agents.get("test-agent")
    principal = RunPrincipal(id="alice", permissions=frozenset({"docs.read"}))
    state = RunState(request=_request(None), principal=principal.reference())

    # Another replica, or this one after a restart: only the stored reference is left.
    lost = runtime._tool_principal(state)
    assert lost == RunPrincipal(id="alice", permissions=frozenset())
    # Only the permissions that reach the run's own state are left.
    assert runtime._tool_permissions(state, agent) == frozenset({"context.read"})

    # resume passes it again: the same id is accepted, another one refused.
    runtime._adopt_principal(state, principal)
    assert runtime._tool_permissions(state, agent) == frozenset({"docs.read", "context.read"})
    with pytest.raises(PolicyDeniedError):
        runtime._adopt_principal(state, RunPrincipal(id="mallory", permissions=frozenset()))


async def test_a_cached_result_is_kept_per_principal_at_tenant_scope() -> None:
    calls: list[RunPrincipal | None] = []
    registry = ToolRegistry()
    registry.register(_docs_tool(calls))
    cache = CacheService(
        InMemoryCacheStore(), {"tool_results": CachePolicy(enabled=True, scope=CacheScope.TENANT)}
    )
    executor = ToolExecutor(registry, CompositePolicyEngine(), cache=cache)
    alice = RunPrincipal(id="alice", permissions=frozenset({"docs.read"}))
    bob = RunPrincipal(id="bob", permissions=frozenset({"docs.read"}))

    def context(principal: RunPrincipal, key: str) -> ToolContext:
        return ToolContext(
            run_id="r",
            step_id="s",
            tenant_id="t",
            user_id=principal.id,
            permissions=frozenset({"docs.read"}),
            idempotency_key=key,
            principal=principal,
        )

    await executor.execute("docs.search", {}, context(alice, "k1"))
    for_bob = await executor.execute("docs.search", {}, context(bob, "k2"))
    again_for_alice = await executor.execute("docs.search", {}, context(alice, "k3"))

    # Same tool, arguments, tenant and permissions: bob's call is not served alice's result.
    assert not for_bob.metadata.get("runtime_cache_hit")
    assert calls == [alice, bob]
    # Alice's own result is still cached.
    assert again_for_alice.metadata.get("runtime_cache_hit") is True


def test_tool_context_repr_hides_secrets_and_the_principal() -> None:
    context = ToolContext(
        run_id="r",
        step_id="s",
        tenant_id="t",
        user_id="u",
        permissions=frozenset(),
        idempotency_key="k",
        secrets={"api_key": "fake-key-aaaa"},
        credentials={"authorization": "Bearer eyJhbGciOi.secret"},
        principal=RunPrincipal(id="u", roles=frozenset({ROLE}), permissions=frozenset()),
    )
    text = repr(context) + str(context)
    assert "fake-key-aaaa" not in text
    assert "eyJhbGciOi" not in text
    assert ROLE not in text
    # Still readable by the tool.
    assert context.secrets["api_key"] == "fake-key-aaaa"
    assert context.principal is not None and context.principal.roles == {ROLE}


def test_the_principal_is_read_only() -> None:
    principal = RunPrincipal(id="u", permissions=frozenset({"docs.read"}))
    with pytest.raises(ValueError):
        principal.permissions = frozenset({"admin"})  # type: ignore[misc]
    assert principal.fingerprint == RunPrincipal(id="u", permissions={"docs.read"}).fingerprint
    assert principal.fingerprint != RunPrincipal(id="u", permissions=frozenset()).fingerprint


async def _paused_for_approval(principal: RunPrincipal) -> tuple[AgentRuntime, str, list[Any]]:
    calls: list[RunPrincipal | None] = []
    provider = MockModelProvider([tool_call_response("docs.search", {}), "done"])
    runtime = make_runtime(
        provider,
        make_agent(enabled_tools=frozenset({"docs.search"}), tool_permissions={"docs.read"}),
    )
    runtime.tools.register(_docs_tool(calls, approval=True))
    state = await runtime.start(_request(principal))
    for _ in range(400):
        state = await runtime.status(state.id, "t")
        if state.status == RunStatus.AWAITING_APPROVAL:
            return runtime, state.id, calls
        await asyncio.sleep(0.005)
    raise AssertionError(f"run is {state.status}, not awaiting approval")


async def test_a_run_resumed_in_the_same_process_keeps_its_principal() -> None:
    principal = RunPrincipal(id="alice", permissions=frozenset({"docs.read"}))
    runtime, run_id, calls = await _paused_for_approval(principal)

    await runtime.resume(run_id, "t", {"decision": "approved"}, decided_by="carol")

    assert (await runtime.wait(run_id, "t")).status == RunStatus.COMPLETED
    assert calls == [principal]
    await runtime.shutdown(grace_seconds=5)


async def test_a_run_resumed_elsewhere_needs_its_principal_again() -> None:
    principal = RunPrincipal(id="alice", permissions=frozenset({"docs.read"}))
    runtime, run_id, calls = await _paused_for_approval(principal)
    runtime._principals.clear()  # as another replica, or this one after a restart, sees it

    with pytest.raises(PolicyDeniedError):
        await runtime.resume(
            run_id,
            "t",
            {"decision": "approved"},
            principal=RunPrincipal(id="mallory", permissions=frozenset({"docs.read"})),
        )
    await runtime.resume(run_id, "t", {"decision": "approved"}, principal=principal)

    assert (await runtime.wait(run_id, "t")).status == RunStatus.COMPLETED
    assert calls == [principal]
    await runtime.shutdown(grace_seconds=5)


async def test_a_run_resumed_elsewhere_without_its_principal_gets_no_permissions() -> None:
    principal = RunPrincipal(id="alice", permissions=frozenset({"docs.read"}))
    runtime, run_id, calls = await _paused_for_approval(principal)
    runtime._principals.clear()

    await runtime.resume(run_id, "t", {"decision": "approved"})

    result = await runtime.wait(run_id, "t")
    assert result.status == RunStatus.FAILED and result.error_type == "PolicyDeniedError"
    assert calls == []
    await runtime.shutdown(grace_seconds=5)


async def test_a_delegated_child_run_acts_for_the_same_principal() -> None:
    from algen_agent_runtime.tools.subagent import subagent_tool

    calls: list[RunPrincipal | None] = []
    runtime = make_runtime(
        MockModelProvider(
            [
                tool_call_response("core.subagent", {"agent": "child-agent", "input": "look"}),
                tool_call_response("docs.search", {}),
                "child done",
                "parent done",
            ]
        ),
        make_agent(
            enabled_tools=frozenset({"core.subagent", "docs.search"}),
            tool_permissions=frozenset({"agents.delegate", "docs.read"}),
            delegates=frozenset({"child-agent"}),
        ),
    )
    runtime.agents.register(
        make_agent(
            name="child-agent",
            enabled_tools=frozenset({"docs.search"}),
            tool_permissions=frozenset({"docs.read"}),
        )
    )
    runtime.tools.register(subagent_tool(runtime))
    runtime.tools.register(_docs_tool(calls))
    principal = RunPrincipal(id="alice", permissions=frozenset({"agents.delegate", "docs.read"}))

    result = await runtime.run(_request(principal))

    assert result.status == RunStatus.COMPLETED, result.error
    assert calls == [principal]
    [child] = [
        run
        for run in runtime.runs._runs.values()  # type: ignore[attr-defined]
        if run.request.parent_run_id == result.run_id
    ]
    assert child.principal == principal.reference()


async def test_a_paused_run_forgets_the_step_it_streamed() -> None:
    # Pausing clears the run's streamed step, as before principals: a resumed run must not
    # retract text from a step before the pause.
    from test_stream_text_guard import ChunkedProvider  # type: ignore[import-not-found]

    from algen_agent_runtime.types.contracts import (
        FinishReason,
        Message,
        ModelResponse,
        Role,
        ToolCall,
    )

    preamble = ModelResponse(
        message=Message.text(Role.ASSISTANT, "Let me check the documents first."),
        tool_calls=(ToolCall(name="docs.search", arguments={}),),
        finish_reason=FinishReason.TOOL_CALLS,
        model="deterministic",
        provider="mock",
    )
    runtime = make_runtime(
        ChunkedProvider([preamble, "done"]),
        make_agent(enabled_tools=frozenset({"docs.search"}), tool_permissions={"docs.read"}),
    )
    runtime.tools.register(_docs_tool([], approval=True))
    principal = RunPrincipal(id="alice", permissions=frozenset({"docs.read"}))
    request = _request(principal).model_copy(update={"stream": True})
    state = await runtime.start(request)
    for _ in range(400):
        state = await runtime.status(state.id, "t")
        if state.status == RunStatus.AWAITING_APPROVAL:
            break
        await asyncio.sleep(0.005)
    assert state.status == RunStatus.AWAITING_APPROVAL
    events = list(await runtime.events.history(state.id))
    assert any(event.type == "model.delta" for event in events)

    assert state.id not in runtime._streamed_steps
    await runtime.shutdown(grace_seconds=5)
