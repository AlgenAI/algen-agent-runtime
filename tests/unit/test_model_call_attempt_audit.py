"""Every model call attempt is audited as ``model.call``: ``retried``, ``failed`` or ``completed``.

Only a completed call was audited, so a call that failed, or failed and was retried, left no
audit record. Each attempt now records its outcome, provider, model, attempt number, the usage
when the provider reported one and the error kind; never the error text, which can quote the
prompt or a provider's response.
"""

from __future__ import annotations

import json
from typing import Any

from conftest import make_agent, make_runtime

from algen_agent_runtime.exceptions.errors import ProviderError
from algen_agent_runtime.models.base import ModelRouter
from algen_agent_runtime.models.providers.mock import MockModelProvider
from algen_agent_runtime.runtime.runtime import AgentRuntime
from algen_agent_runtime.types.contracts import (
    ErrorKind,
    FinishReason,
    Message,
    ModelProfile,
    ModelRequest,
    ModelResponse,
    RetryPolicy,
    Role,
    RunRequest,
    RunStatus,
    TokenUsage,
)

PROMPT = "summarise the quarterly numbers for ACME-SECRET-PROMPT-7731"
LEAK = "provider echoed ACME-SECRET-PROMPT-7731 in its error"


class _Flaky(MockModelProvider):
    """Raises the scripted errors first, then answers."""

    def __init__(self, errors: list[ProviderError], answer: str = "done") -> None:
        super().__init__([answer])
        self._errors = errors

    async def generate(self, request: ModelRequest) -> ModelResponse:
        if self._errors:
            self.requests.append(request)
            raise self._errors.pop(0)
        return await super().generate(request)


def _runtime(provider: MockModelProvider, max_attempts: int = 3) -> AgentRuntime:
    runtime = make_runtime(
        provider,
        make_agent(retry_policy=RetryPolicy(max_attempts=max_attempts, initial_backoff_seconds=0)),
    )
    # One failure must not open the circuit breaker, or the retry would find no candidate.
    router = ModelRouter()
    router.register_provider(provider)
    runtime.router = router
    return runtime


async def _model_calls(runtime: AgentRuntime) -> list[Any]:
    return [event for event in await runtime.audits.list("t") if event.action == "model.call"]


async def _run(runtime: AgentRuntime) -> Any:
    return await runtime.run(
        RunRequest(agent="test-agent", input=PROMPT, tenant_id="t", user_id="u")
    )


def _unavailable() -> ProviderError:
    return ProviderError(LEAK, ErrorKind.UNAVAILABLE, retryable=True, status_code=503)


async def test_a_retried_then_completed_call_leaves_two_records() -> None:
    runtime = _runtime(_Flaky([_unavailable()]))

    result = await _run(runtime)

    assert result.status == RunStatus.COMPLETED
    retried, completed = await _model_calls(runtime)
    assert retried.outcome == "retried"
    assert retried.resource_id == "mock/deterministic"
    assert retried.metadata["attempt"] == 1
    assert retried.metadata["max_attempts"] == 3
    assert retried.metadata["provider"] == "mock"
    assert retried.metadata["model"] == "deterministic"
    assert retried.metadata["error_kind"] == "unavailable"
    assert retried.metadata["error_type"] == "ProviderError"
    assert retried.metadata["usage"] is None
    assert retried.metadata["step_id"] == completed.metadata["step_id"]

    assert completed.outcome == "completed"
    assert completed.resource_id == "mock/deterministic"
    # The keys completed records always had, unchanged, and the new ones beside them.
    assert set(completed.metadata) >= {"step_id", "usage"}
    assert completed.metadata["usage"]["input_tokens"] > 0
    assert completed.metadata["attempt"] == 2
    assert completed.metadata["provider"] == "mock"
    assert completed.metadata["model"] == "deterministic"
    assert completed.metadata["cache_hit"] is False


async def test_a_permanent_failure_leaves_a_failed_record() -> None:
    error = ProviderError(LEAK, ErrorKind.AUTHENTICATION, retryable=False, status_code=401)
    runtime = _runtime(_Flaky([error]))

    result = await _run(runtime)

    assert result.status == RunStatus.FAILED
    (failed,) = await _model_calls(runtime)
    assert failed.outcome == "failed"
    assert failed.metadata["attempt"] == 1
    assert failed.metadata["error_kind"] == "authentication"


async def test_the_last_retryable_attempt_is_failed_not_retried() -> None:
    runtime = _runtime(_Flaky([_unavailable(), _unavailable()]), max_attempts=2)

    result = await _run(runtime)

    assert result.status == RunStatus.FAILED
    assert [
        (event.outcome, event.metadata["attempt"]) for event in await _model_calls(runtime)
    ] == [
        ("retried", 1),
        ("failed", 2),
    ]


async def test_a_rejected_completion_records_its_usage() -> None:
    truncated = ModelResponse(
        message=Message.text(Role.ASSISTANT, "partial"),
        finish_reason=FinishReason.LENGTH,
        usage=TokenUsage(input_tokens=100, output_tokens=700),
        model="deterministic",
        provider="mock",
    )
    runtime = _runtime(MockModelProvider([truncated, "complete"]))

    result = await _run(runtime)

    assert result.output == "complete"
    retried, completed = await _model_calls(runtime)
    assert retried.outcome == "retried"
    assert retried.metadata["error_kind"] == "invalid_response"
    assert retried.metadata["usage"]["output_tokens"] == 700
    assert completed.metadata["attempt"] == 2


async def test_no_prompt_or_error_text_reaches_the_audit_record() -> None:
    runtime = _runtime(_Flaky([_unavailable(), _unavailable(), _unavailable()]))

    await _run(runtime)

    records = await _model_calls(runtime)
    assert [event.outcome for event in records] == ["retried", "retried", "failed"]
    payload = json.dumps([event.model_dump(mode="json") for event in records])
    assert "ACME-SECRET-PROMPT-7731" not in payload
    assert "echoed" not in payload


async def test_an_attempt_names_the_profile_the_router_called_not_none() -> None:
    # A default profile that names no provider or model is skipped by the router, which calls
    # the fallback: the record names the fallback, not "None/None".
    provider = _Flaky([_unavailable()])
    runtime = make_runtime(
        provider,
        make_agent(
            default_model=ModelProfile(name="any-chat"),
            fallback_models=(ModelProfile(name="local", provider="mock", model="deterministic"),),
            retry_policy=RetryPolicy(max_attempts=3, initial_backoff_seconds=0),
        ),
    )
    router = ModelRouter()
    router.register_provider(provider)
    runtime.router = router

    result = await _run(runtime)

    assert result.status == RunStatus.COMPLETED, result.error
    retried, _completed = await _model_calls(runtime)
    assert retried.resource_id == "mock/deterministic"
    assert retried.metadata["profile"] == "local"
    assert retried.metadata["provider"] == "mock"


async def test_an_attempt_with_no_named_model_names_the_profile() -> None:
    # No profile names a provider and model, so no model is called: the failed record names
    # the profile rather than "None/None".
    provider = _Flaky([])
    runtime = make_runtime(
        provider,
        make_agent(
            default_model=ModelProfile(name="any-chat"),
            retry_policy=RetryPolicy(max_attempts=2, initial_backoff_seconds=0),
        ),
    )
    router = ModelRouter()
    router.register_provider(provider)
    runtime.router = router

    result = await _run(runtime)

    assert result.status == RunStatus.FAILED
    (failed,) = await _model_calls(runtime)
    assert failed.outcome == "failed"
    assert failed.resource_id == "profile:any-chat"
    assert failed.metadata["profile"] == "any-chat"
    assert failed.metadata["provider"] is None
    assert failed.metadata["model"] is None
    assert "None" not in failed.resource_id
