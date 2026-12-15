"""A model provider that rejects its credentials (#163): readiness, run.failed and the signal."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import make_agent, make_runtime
from structlog.testing import capture_logs

from algen_agent_runtime.api.app import create_app
from algen_agent_runtime.config.settings import AppSettings
from algen_agent_runtime.exceptions.errors import (
    CREDENTIALS_REJECTED_REASON,
    CapabilityError,
    ProviderError,
    provider_error_of,
    rejects_credentials,
)
from algen_agent_runtime.models.base import ModelRouter
from algen_agent_runtime.models.providers.adapters import AnthropicProvider
from algen_agent_runtime.models.providers.mock import MockModelProvider
from algen_agent_runtime.models.providers.openai_compatible import OpenAICompatibleProvider
from algen_agent_runtime.orchestration.container import build_container
from algen_agent_runtime.types.contracts import (
    ErrorKind,
    Message,
    ModelCapabilities,
    ModelProfile,
    ModelRequest,
    ModelResponse,
    ProviderHealthCheck,
    Role,
    RunRequest,
    RunStatus,
)

REQUEST = ModelRequest(messages=(Message.text(Role.USER, "x"),))
PROFILE = (ModelProfile(name="p", provider="primary", model="m"),)


class FakeSecrets:
    async def get(self, reference: str) -> str:
        return "fake-key-for-tests"


def _answering(status: int | None) -> httpx.AsyncClient:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        if status is None:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(status, json={"error": {"message": "nope"}})

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


def _compatible(status: int | None) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        "compat", "https://compat.example.test/v1", None, "m", ModelCapabilities(),
        client=_answering(status),
    )  # fmt: skip


def _anthropic(status: int | None) -> AnthropicProvider:
    return AnthropicProvider(
        "env://FAKE_KEY", "m", "https://anthropic.example.test/v1",
        secret_provider=FakeSecrets(), client=_answering(status),
    )  # fmt: skip


@pytest.mark.parametrize("build", [_compatible, _anthropic], ids=["compatible", "anthropic"])
@pytest.mark.parametrize(
    ("status", "healthy", "reason"),
    [
        (200, True, None),
        # A gateway without /models, a key that works but is rate limited: still up.
        (404, True, None),
        (429, True, None),
        (401, False, "authentication"),
        (403, False, "authorization"),
        (503, False, "unavailable"),
        (None, False, "unreachable"),
    ],
)
async def test_the_probe_says_why_a_provider_is_down(
    build: Any, status: int | None, healthy: bool, reason: str | None
) -> None:
    provider = build(status)
    assert await provider.health_check() == ProviderHealthCheck(healthy=healthy, reason=reason)
    assert await provider.health() is healthy


class RejectedKey(MockModelProvider):
    provider_id = "anthropic"

    async def health(self) -> bool:
        return False

    async def health_check(self) -> ProviderHealthCheck:
        return ProviderHealthCheck(healthy=False, reason="authentication")


async def test_readiness_reports_a_rejected_key_with_its_reason() -> None:
    settings = AppSettings.model_validate(
        {
            "providers": {"mock": {"type": "mock", "default_model": "deterministic"}},
            "runtime": {"readiness": {"model_providers": "all"}},
        }
    )
    container = build_container(settings)
    container.runtime.router.register_provider(RejectedKey())
    app = create_app(settings, container)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/health/ready")
    body = response.json()

    assert response.status_code == 503
    assert body["dependencies"]["provider.anthropic"]["status"] == "down"
    assert body["dependencies"]["provider.anthropic"]["reason"] == "authentication"
    assert body["providers"]["anthropic"] is False
    assert "provider.anthropic" in body["failing"]


def _rejecting(kind: ErrorKind = ErrorKind.AUTHENTICATION) -> MockModelProvider:
    def handler(request: ModelRequest) -> ModelResponse:
        raise ProviderError(
            "anthropic returned HTTP 401: invalid x-api-key", kind, False, status_code=401
        )

    return MockModelProvider(handler=handler)


async def test_the_router_signals_a_rejection_once_and_its_recovery() -> None:
    accepted = {"now": False}

    def handler(request: ModelRequest) -> ModelResponse:
        if not accepted["now"]:
            raise ProviderError("bad key", ErrorKind.AUTHENTICATION, False, status_code=401)
        return ModelResponse(
            message=Message.text(Role.ASSISTANT, "fine"), model="m", provider="mock"
        )

    router = ModelRouter(circuit_failure_threshold=100)
    router.register_provider(MockModelProvider(handler=handler), registration_id="primary")
    with capture_logs() as logs:
        for _ in range(3):
            with pytest.raises(ProviderError):
                await router.generate(REQUEST, PROFILE)
        accepted["now"] = True
        await router.generate(REQUEST, PROFILE)
        await router.generate(REQUEST, PROFILE)

    events = [entry for entry in logs if "credentials" in entry["event"]]
    assert [entry["event"] for entry in events] == [
        "model_provider_credentials_rejected",
        "model_provider_credentials_accepted",
    ]
    assert events[0]["provider"] == "primary"
    assert events[0]["error_kind"] == "authentication"
    assert events[0]["status_code"] == 401
    assert router._health["primary"].credentials_rejected is None


async def test_other_errors_leave_the_rejection_state_alone() -> None:
    router = ModelRouter(circuit_failure_threshold=100)
    router.register_provider(_rejecting(ErrorKind.RATE_LIMIT), registration_id="primary")
    with capture_logs() as logs, pytest.raises(ProviderError):
        await router.generate(REQUEST, PROFILE)
    assert not [entry for entry in logs if "credentials" in entry["event"]]
    assert router._health["primary"].credentials_rejected is None


@pytest.mark.parametrize("streaming", [False, True])
async def test_an_open_circuit_still_says_the_credentials_were_rejected(streaming: bool) -> None:
    router = ModelRouter(circuit_failure_threshold=1, circuit_reset_seconds=300)
    router.register_provider(_rejecting(), registration_id="primary")
    with pytest.raises(ProviderError):
        await router.generate(REQUEST, PROFILE)

    # The circuit is open now: no call is made, and the error still names the cause.
    with pytest.raises(ProviderError) as captured:
        if streaming:
            async for _ in router.stream(REQUEST, PROFILE):
                pass
        else:
            await router.generate(REQUEST, PROFILE)
    assert captured.value.error_kind == ErrorKind.AUTHENTICATION
    assert captured.value.retryable is False
    assert "credentials were rejected: primary" in str(captured.value)


async def test_an_open_circuit_for_another_reason_is_unchanged() -> None:
    router = ModelRouter(circuit_failure_threshold=1, circuit_reset_seconds=300)
    router.register_provider(_rejecting(ErrorKind.UNAVAILABLE), registration_id="primary")
    with pytest.raises(ProviderError):
        await router.generate(REQUEST, PROFILE)
    with pytest.raises(CapabilityError):
        await router.generate(REQUEST, PROFILE)


async def test_a_run_failed_by_a_rejected_key_says_so_on_run_failed() -> None:
    runtime = make_runtime(_rejecting(), make_agent())
    result = await runtime.run(
        RunRequest(agent="test-agent", input="go", tenant_id="t", user_id="u")
    )
    assert result.status == RunStatus.FAILED
    failed = (await runtime.events.history(result.run_id))[-1]
    assert failed.type == "run.failed"
    assert failed.data["reason"] == CREDENTIALS_REJECTED_REASON
    assert failed.data["error_kind"] == "authentication"
    assert failed.data["retryable"] is False


async def test_a_run_failed_by_another_provider_error_carries_its_kind_only() -> None:
    def handler(request: ModelRequest) -> ModelResponse:
        raise ProviderError("garbled", ErrorKind.INVALID_RESPONSE, False)

    runtime = make_runtime(MockModelProvider(handler=handler), make_agent())
    result = await runtime.run(
        RunRequest(agent="test-agent", input="go", tenant_id="t", user_id="u")
    )
    failed = (await runtime.events.history(result.run_id))[-1]
    assert failed.type == "run.failed"
    assert failed.data["error_kind"] == "invalid_response"
    assert "reason" not in failed.data


def test_the_provider_error_is_found_through_the_cause_chain() -> None:
    cause = ProviderError("forbidden", ErrorKind.AUTHORIZATION, False, status_code=403)
    try:
        try:
            raise cause
        except ProviderError as exc:
            raise RuntimeError("step failed") from exc
    except RuntimeError as wrapped:
        assert provider_error_of(wrapped) is cause
    assert rejects_credentials(cause)
    assert not rejects_credentials(ProviderError("slow", ErrorKind.RATE_LIMIT, True))
    assert provider_error_of(ValueError("no provider")) is None
