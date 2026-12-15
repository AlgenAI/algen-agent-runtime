"""Traccia governance reaches Traccia's policy enforcement point (0.2.0b6, issues #160 and #180).

These run the real traccia SDK (skipped without the ``traccia`` extra) with its HTTP session
replaced, so they prove which requests the Runtime makes Traccia send: the agent status check
before a run, ``POST /api/v1/policy/check`` before every model and tool call, and the settle
afterwards.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest

traccia = pytest.importorskip("traccia")
pep = pytest.importorskip("traccia.governance.pep")
policy = pytest.importorskip("traccia.governance.policy")
client_config = pytest.importorskip("traccia.client_config")
runtime_config = pytest.importorskip("traccia.runtime_config")
fail_mode = pytest.importorskip("traccia.governance.fail_mode")

from conftest import make_agent, make_runtime  # noqa: E402

from algen_agent_runtime.config.settings import AppSettings  # noqa: E402
from algen_agent_runtime.exceptions.errors import (  # noqa: E402
    ConfigurationError,
    GovernanceDeniedError,
)
from algen_agent_runtime.governance import GovernedModelCall  # noqa: E402
from algen_agent_runtime.models.base import ModelRouter  # noqa: E402
from algen_agent_runtime.models.providers.mock import (  # noqa: E402
    MockModelProvider,
    tool_call_response,
)
from algen_agent_runtime.observability.traccia_governance import (  # noqa: E402
    TracciaCallGovernor,
    traccia_vendor,
)
from algen_agent_runtime.orchestration.container import build_container  # noqa: E402
from algen_agent_runtime.tools.contracts import (  # noqa: E402
    SideEffect,
    Tool,
    ToolContext,
    ToolDefinition,
)
from algen_agent_runtime.types.contracts import RunRequest, RunStatus  # noqa: E402

PROMPT = "quarterly numbers for ACME-PROMPT-5521"
# A made-up key, split so secret scanners do not read it as one.
TOOL_SECRET = "sk-live-" + "9f8e7d6c5b4a"


class _Response:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self._body = body
        self.text = ""

    def json(self) -> Any:
        return self._body


class FakeTraccia:
    """Stands in for Traccia's API: records requests and answers with scripted decisions."""

    def __init__(self) -> None:
        self.status = "allowed"
        self.decisions: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.settles: list[dict[str, Any]] = []
        self.status_requests: list[str] = []

    def get(self, url: str, **_: Any) -> _Response:
        self.status_requests.append(url)
        return _Response(200, {"status": self.status})

    def post(self, url: str, *, json: dict[str, Any], **_: Any) -> _Response:
        if url.endswith(pep.SETTLE_PATH):
            self.settles.append(json)
            return _Response(200, {})
        self.checks.append(json)
        decision = self.decisions.pop(0) if self.decisions else {"effect": "allow"}
        return _Response(200, {"would_have": False, "reasons": [], **decision})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeTraccia:
    server = FakeTraccia()
    monkeypatch.setattr(policy._http_session, "get", server.get)
    monkeypatch.setattr(policy._http_session, "post", server.post)
    client_config.set_client_config("tr-test-key", "https://traccia.test/v2/traces")
    # Each test starts with no cached agent status (Traccia keeps one for 60 seconds).
    monkeypatch.setattr(policy, "_status_cache", policy.AgentStatusCache())
    fail_mode.clear_for_tests()
    yield server
    pep.flush_pending_settles(5)
    client_config.clear_client_config()


def governor(**kwargs: Any) -> TracciaCallGovernor:
    return TracciaCallGovernor(importlib.import_module, policy_fail_mode="closed", **kwargs)


def governed(agent_id: str = "screener") -> Any:
    return runtime_config.run_identity(agent_id=agent_id, pep_enabled=True, pep_fail_mode="closed")


def call(**updates: Any) -> GovernedModelCall:
    values: dict[str, Any] = {
        "registration_id": "claude",
        "vendor": "anthropic",
        "model": "claude-sonnet-5-5",
        "input_tokens": 1200,
        "max_output_tokens": 800,
    }
    values.update(updates)
    return GovernedModelCall(**values)


# --- the enforcement point -----------------------------------------------------------------------


async def test_a_model_call_is_checked_by_traccia(fake: FakeTraccia) -> None:
    with governed():
        grant = await governor().check_model_call(call())

    (check,) = fake.checks
    assert check["action"] == {"type": "llm_call", "name": "llm_call", "model": "claude-sonnet-5-5"}
    assert check["agent_id"] == "screener"
    assert check["context"]["vendor"] == "anthropic"
    assert check["context"]["max_tokens"] == 800
    # The router's estimate, give or take the estimator.
    assert 900 <= check["context"]["input_tokens"] <= 1500
    assert grant is not None and grant.model is None and grant.max_output_tokens is None


async def test_a_model_call_outside_a_governed_run_is_not_checked(fake: FakeTraccia) -> None:
    grant = await governor().check_model_call(call())

    assert grant is None
    assert fake.checks == []


async def test_a_deny_refuses_the_call(fake: FakeTraccia) -> None:
    fake.decisions.append({"effect": "deny", "reasons": ["spend_cap"]})

    with governed(), pytest.raises(GovernanceDeniedError) as raised:
        await governor().check_model_call(call())

    assert raised.value.code == "governance.blocked"


async def test_a_reshape_comes_back_as_a_grant(fake: FakeTraccia) -> None:
    fake.decisions.append(
        {
            "effect": "reshape",
            "obligations": {"cheaper_model": "claude-haiku-5-5", "clamp_max_tokens": 300},
        }
    )

    with governed():
        grant = await governor().check_model_call(call())

    assert grant is not None
    assert grant.model == "claude-haiku-5-5"
    assert grant.max_output_tokens == 300


async def test_no_answer_with_the_fail_mode_closed_refuses(
    fake: FakeTraccia, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(url: str, **_: Any) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr(policy._http_session, "post", unreachable)

    with governed(), pytest.raises(GovernanceDeniedError) as raised:
        await governor().check_model_call(call())

    assert raised.value.code == "governance.unavailable"


async def test_a_spend_reservation_is_settled_with_the_usage(fake: FakeTraccia) -> None:
    fake.decisions.append({"effect": "allow", "obligations": {"reserved_usd": 0.02}})
    traccia_governor = governor()

    with governed():
        grant = await traccia_governor.check_model_call(call())
        await traccia_governor.settle_model_call(
            grant, model="claude-sonnet-5-5", input_tokens=1100, output_tokens=240
        )
    pep.flush_pending_settles(5)

    (settle,) = fake.settles
    assert settle["reserved_usd"] == 0.02
    assert settle["release"] is False
    assert (settle["input_tokens"], settle["output_tokens"]) == (1100, 240)
    assert settle["vendor"] == "anthropic"


async def test_a_failed_call_releases_its_reservation(fake: FakeTraccia) -> None:
    fake.decisions.append({"effect": "allow", "obligations": {"reserved_usd": 0.02}})
    traccia_governor = governor()

    with governed():
        grant = await traccia_governor.check_model_call(call())
        await traccia_governor.settle_model_call(grant, model="claude-sonnet-5-5")
    pep.flush_pending_settles(5)

    (settle,) = fake.settles
    assert settle["release"] is True


async def test_a_tool_call_is_checked_with_its_masked_arguments(fake: FakeTraccia) -> None:
    with governed():
        await governor().check_tool_call(
            tool="crm.lookup",
            arguments={"customer_id": "c-1", "api_key": "[REDACTED]"},
            tenant_id="t",
            run_id="r",
        )

    (check,) = fake.checks
    assert check["action"] == {"type": "tool_call", "name": "crm.lookup"}
    assert check["context"]["input"]["customer_id"] == "c-1"


async def test_an_approval_queued_in_traccia_refuses_the_tool(fake: FakeTraccia) -> None:
    fake.decisions.append({"effect": "queue", "approval_id": "ap-1"})

    with governed(), pytest.raises(GovernanceDeniedError) as raised:
        await governor().check_tool_call(tool="crm.delete", arguments={}, tenant_id="t", run_id="r")

    assert raised.value.code == "governance.approval_pending"


async def test_a_hard_blocked_agent_is_refused(fake: FakeTraccia) -> None:
    fake.status = "hard_block"

    with pytest.raises(GovernanceDeniedError) as raised:
        await governor().check_run(agent_id="screener", agent_name="Screener", tenant_id="t")

    assert raised.value.code == "governance.blocked"
    assert fake.status_requests == ["https://traccia.test/api/v1/agents/screener/status"]


async def test_governance_agent_id_overrides_the_run_agent(fake: FakeTraccia) -> None:
    await governor(agent_id="all-agents").check_run(
        agent_id="screener", agent_name="S", tenant_id="t"
    )

    assert fake.status_requests[-1].endswith("/agents/all-agents/status")


def test_vendor_names_follow_traccia() -> None:
    assert traccia_vendor("gemini") == "google_gemini"
    assert traccia_vendor("azure_openai") == "openai"
    assert traccia_vendor("anthropic") == "anthropic"


def test_an_old_traccia_is_refused_at_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(pep, "enforce_llm_call_off_loop")

    with pytest.raises(ConfigurationError, match=r"traccia>=0\.1\.36"):
        governor().check_installed()


# --- a whole run ---------------------------------------------------------------------------------


async def test_a_run_reaches_traccia_for_its_run_model_and_tool_calls(fake: FakeTraccia) -> None:
    """#180: a run with governance on asks Traccia before the run, each model call and each tool
    call, and never sends it the prompt or a credential."""
    calls: list[dict[str, Any]] = []

    async def handler(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        calls.append(arguments)
        return {"ok": True}

    provider = MockModelProvider(
        [tool_call_response("crm.lookup", {"customer_id": "c-1", "api_key": TOOL_SECRET}), "done"]
    )
    runtime = make_runtime(provider, make_agent(enabled_tools=frozenset({"crm.lookup"})))
    runtime.tools.register(
        Tool(
            ToolDefinition(
                name="crm.lookup",
                version="1",
                description="Look a customer up.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "customer_id": {"type": "string"},
                        "api_key": {"type": "string"},
                    },
                },
                output_schema={"type": "object"},
                side_effect=SideEffect.READ,
                idempotency="keyed",
            ),
            handler,
        )
    )
    traccia_governor = governor()
    runtime.call_governor = traccia_governor
    runtime.router = ModelRouter(governor=traccia_governor)
    runtime.router.register_provider(provider)
    runtime.tool_executor._governor = traccia_governor

    with governed("screener"):
        result = await runtime.run(
            RunRequest(agent="test-agent", input=PROMPT, tenant_id="t", user_id="u")
        )

    assert result.status == RunStatus.COMPLETED, result.error
    assert calls and calls[0]["api_key"] == TOOL_SECRET
    assert fake.status_requests == ["https://traccia.test/api/v1/agents/test-agent/status"]
    assert [check["action"]["type"] for check in fake.checks] == [
        "llm_call",
        "tool_call",
        "llm_call",
    ]
    sent = repr(fake.checks)
    assert "ACME-PROMPT-5521" not in sent
    assert TOOL_SECRET not in sent


async def test_a_run_denied_at_its_first_model_call_fails_with_the_code(fake: FakeTraccia) -> None:
    provider = MockModelProvider(["never"])
    runtime = make_runtime(provider)
    traccia_governor = governor()
    runtime.router = ModelRouter(governor=traccia_governor)
    runtime.router.register_provider(provider)
    fake.decisions.append({"effect": "deny", "reasons": ["model_boundary"]})

    with governed():
        result = await runtime.run(
            RunRequest(agent="test-agent", input="go", tenant_id="t", user_id="u")
        )

    assert result.status == RunStatus.FAILED
    assert provider.requests == []
    assert result.error_type == "GovernanceDeniedError"


# --- the container -------------------------------------------------------------------------------


def governed_settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "providers": {"mock": {"type": "mock", "default_model": "deterministic"}},
            "telemetry": {
                "traccia": {
                    "enabled": True,
                    "api_key": "env://TRACCIA_API_KEY",
                    "governance_enabled": True,
                }
            },
        }
    )


def test_the_container_wires_traccia_governance_everywhere() -> None:
    container = build_container(governed_settings(), environment={"TRACCIA_API_KEY": "k"})

    governor_in_use = container.runtime.call_governor
    assert isinstance(governor_in_use, TracciaCallGovernor)
    assert container.runtime.router._governor is governor_in_use
    assert container.runtime.tool_executor._governor is governor_in_use


def test_without_governance_the_container_asks_nobody() -> None:
    settings = AppSettings.model_validate(
        {"providers": {"mock": {"type": "mock", "default_model": "deterministic"}}}
    )
    container = build_container(settings)

    assert container.runtime.call_governor is None
    assert container.runtime.router._governor is None


def test_a_second_governor_next_to_traccia_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="call_governor"):
        build_container(
            governed_settings(),
            environment={"TRACCIA_API_KEY": "k"},
            call_governor=governor(),
        )


def test_the_run_scope_turns_traccia_checks_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from algen_agent_runtime.observability.traccia_adapter import TracciaObservabilityAdapter

    settings = governed_settings().telemetry.traccia
    adapter = TracciaObservabilityAdapter(settings, "svc", environment={"TRACCIA_API_KEY": "k"})
    adapter._module = traccia
    adapter._started = True

    with adapter.run_scope(agent_id="screener", agent_name="Screener", tenant_id="t"):
        assert runtime_config.pep_enabled() is True
        assert runtime_config.pep_fail_mode() == "closed"
        assert runtime_config.get_agent_id() == "screener"
    assert runtime_config.pep_enabled() is False
