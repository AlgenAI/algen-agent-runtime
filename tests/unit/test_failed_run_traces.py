"""A run that fails reads as failed in its trace (#168).

Up to 0.2.0b5 a run that failed on a provider error left its ``agent.run`` span status unset (an
exporter such as Traccia then reports OK), counted no model call, left the failed
``agent.model.call`` span without ``span.type=LLM`` or a model, and recorded each exception
twice on a Traccia span.
"""

from __future__ import annotations

from typing import Any

from conftest import make_agent, make_runtime
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from algen_agent_runtime.exceptions.errors import ProviderError
from algen_agent_runtime.models.providers.mock import MockModelProvider
from algen_agent_runtime.observability.safe_spans import record_exception
from algen_agent_runtime.runtime.runtime import AgentRuntime
from algen_agent_runtime.types.contracts import (
    ErrorKind,
    ModelRequest,
    RetryPolicy,
    RunRequest,
    RunStatus,
)

# A made-up key, split so secret scanners do not read it as one.
FAKE_KEY = "sk-live-" + "0a1b2c3d4e5f6a7b8c9d"
LEAK = f"provider echoed {FAKE_KEY} in its error"


def traced(runtime: AgentRuntime) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    runtime._tracer = provider.get_tracer("algen_agent_runtime.runtime")
    return exporter


def spans(exporter: InMemorySpanExporter, name: str) -> list[ReadableSpan]:
    return [span for span in exporter.get_finished_spans() if span.name == name]


def refusing(retryable: bool = False) -> MockModelProvider:
    def refuse(_: ModelRequest) -> Any:
        raise ProviderError(
            f"anthropic returned HTTP 400: {LEAK}",
            ErrorKind.INVALID_REQUEST if not retryable else ErrorKind.UNAVAILABLE,
            retryable=retryable,
            status_code=400 if not retryable else 503,
        )

    return MockModelProvider(handler=refuse)


async def run(runtime: AgentRuntime) -> Any:
    return await runtime.run(RunRequest(agent="test-agent", input="go", tenant_id="t", user_id="u"))


async def test_a_failed_run_span_has_error_status_with_the_masked_error() -> None:
    runtime = make_runtime(refusing())
    exporter = traced(runtime)

    result = await run(runtime)

    assert result.status == RunStatus.FAILED
    (root,) = spans(exporter, "agent.run")
    assert root.status.status_code == StatusCode.ERROR
    assert root.status.description is not None
    assert root.status.description.startswith("ProviderError: ")
    assert FAKE_KEY not in root.status.description


async def test_a_completed_run_span_status_is_unchanged() -> None:
    runtime = make_runtime(MockModelProvider(["fine"]))
    exporter = traced(runtime)

    result = await run(runtime)

    assert result.status == RunStatus.COMPLETED
    (root,) = spans(exporter, "agent.run")
    assert root.status.status_code == StatusCode.UNSET
    assert root.attributes is not None
    assert "agent.run.model_call_failures" not in root.attributes


async def test_failed_model_call_attempts_are_counted_on_the_run_span() -> None:
    runtime = make_runtime(
        refusing(retryable=True),
        make_agent(retry_policy=RetryPolicy(max_attempts=2, initial_backoff_seconds=0)),
    )
    exporter = traced(runtime)

    result = await run(runtime)

    assert result.status == RunStatus.FAILED
    (root,) = spans(exporter, "agent.run")
    assert root.attributes is not None
    assert root.attributes["agent.run.model_calls"] == 0
    assert root.attributes["agent.run.model_call_failures"] >= 1
    assert runtime._model_call_failures == {}


async def test_a_failed_model_call_span_is_an_llm_span_with_the_requested_model() -> None:
    runtime = make_runtime(refusing())
    exporter = traced(runtime)

    await run(runtime)

    (call,) = spans(exporter, "agent.model.call")
    assert call.status.status_code == StatusCode.ERROR
    assert call.attributes is not None
    assert call.attributes["span.type"] == "LLM"
    assert call.attributes["llm.vendor"] == "mock"
    assert call.attributes["llm.model"] == "deterministic"
    assert call.attributes["gen_ai.request.model"] == "deterministic"


class _TracciaLikeSpan:
    """Like a Traccia span: keeps its own events and forwards ``add_event`` to the OTel span."""

    def __init__(self, inner: Any) -> None:
        self._otel_span = inner
        self.events: list[Any] = []
        self.status = None

    def is_recording(self) -> bool:
        return True

    def add_event(self, name: str, attributes: dict[str, Any] | None = None) -> None:
        self.events.append((name, attributes))
        self._otel_span.add_event(name, attributes)

    def set_status(self, status: Any, description: str | None = None) -> None:
        self._otel_span.set_status(status, description)


def test_an_exception_is_recorded_once_on_a_traccia_span() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("t").start_as_current_span("agent.step") as inner:
        record_exception(_TracciaLikeSpan(inner), ProviderError(LEAK, ErrorKind.UNKNOWN))

    (span,) = exporter.get_finished_spans()
    events = [event for event in span.events if event.name == "exception"]
    assert len(events) == 1
    assert FAKE_KEY not in repr(events[0].attributes)
    assert span.status.status_code == StatusCode.ERROR
