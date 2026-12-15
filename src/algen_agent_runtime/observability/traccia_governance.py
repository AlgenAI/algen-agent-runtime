"""Traccia's per-call policy enforcement for Runtime runs (``telemetry.traccia.governance_enabled``).

Traccia evaluates its policies (Spend Cap, Model Boundary, Loop Cap, approvals) per call, in
its policy enforcement point (``traccia.governance.pep``). Its own SDK reaches that point only
from patched official SDK clients and ``@observe(as_type="tool")`` functions, and the Runtime
uses neither: it calls providers over its own HTTP clients and runs tools through
``ToolExecutor``. Up to 0.2.0b5 no Runtime call was therefore ever checked (issues #160, #180).

``TracciaCallGovernor`` asks the same enforcement point directly:

- a run's drive starts only after ``check_agent_status`` (a blocked agent never starts);
- every model call is checked with ``enforce_llm_call_off_loop`` (which may reserve spend and
  reshape the model or output cap) and settled with ``finish_llm_call_in_background``;
- every tool call is checked with ``enforce_tool_call``, with credentials masked.

The blocking HTTP calls run off the event loop. Needs traccia 0.1.36 or later.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from algen_agent_runtime.exceptions.errors import ConfigurationError, GovernanceDeniedError
from algen_agent_runtime.governance.external import GovernedModelCall, ModelCallGrant
from algen_agent_runtime.observability.safe_logging import runtime_logger

logger = runtime_logger("algen_agent_runtime.traccia.governance")

T = TypeVar("T")

#: Traccia's ``llm.vendor`` for each provider type whose name differs (Spend Cap prices by it).
TRACCIA_VENDORS: Mapping[str, str] = {
    "gemini": "google_gemini",
    "azure_openai": "openai",
}

#: Traccia's reasons for a refusal that is not a policy decision: no answer with the fail mode
#: closed, or a rejected API key.
_UNAVAILABLE_REASONS = frozenset(
    {
        "check_error",
        "check_http_error",
        "policy_unavailable",
        "invalid_api_key",
        "permission_denied",
        "rejected",
    }
)

_REQUIRED = (
    ("traccia.governance.pep", "enforce_llm_call_off_loop"),
    ("traccia.governance.pep", "finish_llm_call_in_background"),
    ("traccia.governance.pep", "enforce_tool_call"),
    ("traccia.governance.policy", "check_agent_status"),
)


def traccia_vendor(provider_type: str) -> str:
    """Traccia's vendor name for a Runtime provider type."""
    return TRACCIA_VENDORS.get(provider_type, provider_type)


@dataclass(frozen=True)
class _Settlement:
    decision: Any
    target: Any
    vendor: str


class TracciaCallGovernor:
    """A ``CallGovernor`` backed by Traccia's policy enforcement point.

    ``import_module`` loads the Traccia SDK (``importlib.import_module``); ``policy_fail_mode``
    is ``open`` or ``closed`` (``governance_fail_open``) and ``agent_id`` the Traccia agent
    every check is made for when set (``governance_agent_id``); otherwise each run's agent.
    """

    def __init__(
        self,
        import_module: Callable[[str], Any],
        *,
        policy_fail_mode: str,
        agent_id: str | None = None,
    ) -> None:
        self._import = import_module
        self._fail_mode = policy_fail_mode
        self._agent_id = agent_id
        self._modules: dict[str, Any] = {}

    def _function(self, module: str, name: str) -> Any:
        loaded = self._modules.get(module)
        if loaded is None:
            loaded = self._modules[module] = self._import(module)
        function = getattr(loaded, name, None)
        if function is None:
            raise ConfigurationError(
                f"Traccia governance needs traccia>=0.1.36 ({module}.{name} is missing); "
                "upgrade the traccia package"
            )
        return function

    def check_installed(self) -> None:
        """Fail at container build, not on the first run, when the SDK is too old."""
        for module, name in _REQUIRED:
            self._function(module, name)

    def _translate(self, exc: BaseException, what: str) -> GovernanceDeniedError | None:
        """The Runtime error for a Traccia refusal, or None when ``exc`` is not one."""
        policy = self._modules.get("traccia.governance.policy")
        if policy is None:
            policy = self._modules["traccia.governance.policy"] = self._import(
                "traccia.governance.policy"
            )
        if isinstance(exc, policy.ApprovalPending):
            return GovernanceDeniedError(
                "governance.approval_pending",
                f"Traccia queued {what} for an approval in Traccia; it was not run",
            )
        if not isinstance(exc, policy.AgentBlockedError):
            return None
        reasons = set(getattr(exc, "reasons", None) or ())
        unavailable = isinstance(exc, policy.GovernanceConfigError) or bool(
            reasons & _UNAVAILABLE_REASONS
        )
        # Traccia's message names the policy or the failure, never the prompt or arguments.
        if unavailable:
            return GovernanceDeniedError(
                "governance.unavailable", f"Traccia could not check {what}: {exc}"
            )
        return GovernanceDeniedError("governance.blocked", f"Traccia refused {what}: {exc}")

    async def _off_loop(self, function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        # A copy of this context: Traccia reads the run's agent and PEP switch from it.
        context = contextvars.copy_context()
        return await asyncio.to_thread(context.run, function, *args, **kwargs)

    async def check_run(self, *, agent_id: str, agent_name: str, tenant_id: str) -> None:
        check = self._function("traccia.governance.policy", "check_agent_status")
        target = self._agent_id or agent_id
        try:
            await self._off_loop(check, target, policy_fail_mode=self._fail_mode)
        except Exception as exc:
            denied = self._translate(exc, f"agent {target!r}")
            if denied is None:
                raise
            raise denied from None

    async def check_model_call(self, call: GovernedModelCall) -> ModelCallGrant | None:
        enforce = self._function("traccia.governance.pep", "enforce_llm_call_off_loop")
        vendor = traccia_vendor(call.vendor)
        # Traccia estimates the prompt from ``messages``. A stand-in of about the router's
        # estimate (one word a token) is sent to the estimator instead of the request, so its
        # text never reaches the policy check.
        kwargs: dict[str, Any] = {
            "model": call.model,
            "messages": [{"role": "user", "content": "x " * max(call.input_tokens, 1)}],
        }
        cap_key = "max_tokens"
        if call.max_output_tokens is not None:
            kwargs[cap_key] = call.max_output_tokens
        try:
            decision, target = await enforce(kwargs, vendor=vendor)
        except Exception as exc:
            denied = self._translate(exc, f"the call to {call.registration_id}/{call.model}")
            if denied is None:
                raise
            raise denied from None
        if decision is None:
            return None
        model = kwargs.get("model")
        cap = kwargs.get(cap_key, kwargs.get("max_completion_tokens"))
        return ModelCallGrant(
            model=model if isinstance(model, str) and model != call.model else None,
            max_output_tokens=cap
            if isinstance(cap, int) and cap != call.max_output_tokens
            else None,
            handle=_Settlement(decision, target, vendor),
        )

    async def settle_model_call(
        self,
        grant: ModelCallGrant | None,
        *,
        model: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> None:
        if grant is None or not isinstance(grant.handle, _Settlement):
            return
        settle = self._function("traccia.governance.pep", "finish_llm_call_in_background")
        handle = grant.handle
        try:
            if input_tokens is None and output_tokens is None:
                settle(handle.decision, target=handle.target, release=True)
            else:
                settle(
                    handle.decision,
                    target=handle.target,
                    model=model,
                    vendor=handle.vendor,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    actual_usd=cost_usd if cost_usd else None,
                )
        except Exception:
            # Settling is best effort (Traccia expires a reservation it never hears about).
            logger.warning("traccia_settle_failed", exc_info=True)

    async def check_tool_call(
        self, *, tool: str, arguments: Mapping[str, Any], tenant_id: str, run_id: str
    ) -> None:
        enforce = self._function("traccia.governance.pep", "enforce_tool_call")
        try:
            await self._off_loop(enforce, tool, dict(arguments))
        except Exception as exc:
            denied = self._translate(exc, f"tool {tool}")
            if denied is None:
                raise
            raise denied from None
