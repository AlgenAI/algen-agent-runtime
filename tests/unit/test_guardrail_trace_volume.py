"""Guardrail and tool spans that say what happened, without one span per streamed check (#164)."""

from __future__ import annotations

from typing import Any

from conftest import make_agent, make_runtime
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from test_stream_text_guard import (  # type: ignore[import-not-found]
    CARD,
    PROSE,
    SECRET,
    ChunkedProvider,
    _events,
    _request,
    _streamed,
)

from algen_agent_runtime.models.providers.mock import MockModelProvider, tool_call_response
from algen_agent_runtime.policies.contracts import PolicyAction
from algen_agent_runtime.policies.engine import CompositePolicyEngine, SecretRedactionPolicy
from algen_agent_runtime.runtime.runtime import AgentRuntime
from algen_agent_runtime.runtime.stream_guard import StreamTextGuard
from algen_agent_runtime.tools.contracts import (
    SideEffect,
    Tool,
    ToolContext,
    ToolDefinition,
    ToolResult,
)
from algen_agent_runtime.types.contracts import RunRequest, RunStatus


def traced(runtime: AgentRuntime) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    runtime._tracer = provider.get_tracer("algen_agent_runtime.runtime")
    runtime.policies._tracer = provider.get_tracer("algen_agent_runtime.guardrails")  # type: ignore[attr-defined]
    return exporter


def named(exporter: InMemorySpanExporter, prefix: str) -> list[ReadableSpan]:
    return [span for span in exporter.get_finished_spans() if span.name.startswith(prefix)]


def parent_name(exporter: InMemorySpanExporter, span: ReadableSpan) -> str | None:
    by_id = {item.context.span_id: item for item in exporter.get_finished_spans() if item.context}
    parent = by_id.get(span.parent.span_id) if span.parent else None
    return parent.name if parent else None


async def test_streamed_checks_get_no_span_each_and_are_counted_on_the_model_call() -> None:
    answer = f"{PROSE}Your key is api_key={SECRET} and the card {CARD} is on file. {PROSE}"
    runtime = make_runtime(ChunkedProvider([answer]), make_agent())
    exporter = traced(runtime)

    result = await runtime.run(_request())

    assert result.status == RunStatus.COMPLETED, result.error
    # The checks still ran: the streamed text is masked.
    streamed = _streamed(await _events(runtime, result.run_id))
    assert SECRET not in streamed and "[REDACTED]" in streamed
    (call,) = named(exporter, "agent.model.call")
    guardrails = named(exporter, "guardrail.")
    assert guardrails, "the whole answer is still checked and traced"
    assert all(parent_name(exporter, span) != "agent.model.call" for span in guardrails)
    attributes = call.attributes or {}
    assert attributes["guardrail.stream.checks"] > 1
    assert attributes["guardrail.stream.releases"] > 1
    assert attributes["guardrail.stream.withheld"] is False


async def test_the_engine_still_applies_policies_it_does_not_trace() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    engine = CompositePolicyEngine([SecretRedactionPolicy()])
    engine._tracer = provider.get_tracer("g")  # type: ignore[attr-defined]
    text = f"api_key={SECRET}"

    streamed = await engine.evaluate("after_model", text, {"streaming": True})
    whole = await engine.evaluate("after_model", text, {})

    assert streamed.action == whole.action == PolicyAction.REDACT
    assert streamed.value == whole.value and SECRET not in str(streamed.value)
    assert [span.name for span in exporter.get_finished_spans()] == ["guardrail.secrets"]


async def test_the_stream_guard_counts_its_checks_and_releases() -> None:
    seen: list[str] = []

    async def check(text: str) -> str | None:
        seen.append(text)
        return text

    guard = StreamTextGuard(check, holdback=4, context=4)
    guard.add("hello there general kenobi ")
    first = await guard.release()
    guard.add("and goodbye")
    rest = await guard.release(final=True)

    assert first + rest == "hello there general kenobi and goodbye"
    assert guard.checks == len(seen) > 0
    assert guard.releases == 2


def failing_tool() -> Tool:
    async def handler(arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        return ToolResult(value={"error": "account api_key=hidden is locked"}, failed=True)

    return Tool(
        ToolDefinition(
            name="api.read",
            version="1.0.0",
            description="Reads",
            output_schema={"type": "object"},
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            side_effect=SideEffect.READ,
        ),
        handler,
    )


async def test_a_tool_that_reports_a_failure_is_an_error_span_and_agent_type_is_on_every_span() -> (
    None
):
    provider = MockModelProvider([tool_call_response("api.read", {}), "it failed"])
    runtime = make_runtime(provider, make_agent(enabled_tools=frozenset({"api.read"})))
    runtime.tools.register(failing_tool())
    exporter = traced(runtime)

    result = await runtime.run(
        RunRequest(agent="test-agent", input="go", tenant_id="t", user_id="u")
    )

    assert result.status == RunStatus.COMPLETED, result.error
    (tool_span,) = named(exporter, "agent.tool.call")
    assert tool_span.attributes is not None and tool_span.attributes["tool.status"] == "failed"
    assert tool_span.status.status_code == StatusCode.ERROR
    assert tool_span.status.description == "tool reported a failure"
    runtime_spans = [
        span for span in exporter.get_finished_spans() if span.name.startswith("agent.")
    ]
    assert {(span.attributes or {}).get("agent.type") for span in runtime_spans} == {"agent"}
