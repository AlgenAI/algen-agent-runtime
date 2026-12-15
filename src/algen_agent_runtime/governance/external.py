"""Ask an external governance service before a run, each model call and each tool call.

A ``CallGovernor`` is how a service outside the Runtime (Traccia's policy enforcement point, a
company's own policy server) enforces its policies on what a run does, per call, rather than
only from the traces it receives afterwards. The Runtime asks it:

- ``check_run`` when a run's drive starts (a new run, a resumed or recovered run, a delegated
  child run), before its first step;
- ``check_model_call`` before every model call the ``ModelRouter`` dispatches, for each
  candidate it tries, and ``settle_model_call`` once that call has ended (with its usage, or
  with none when it failed, was cancelled or was refused afterwards);
- ``check_tool_call`` inside ``ToolExecutor.execute``, after the Runtime's own approval,
  permission, schema and ``before_tool`` checks and before the call is recorded or run.

Each check refuses by raising ``GovernanceDeniedError``. The Runtime's own policies, approvals
and permissions still apply: a governor can only refuse or narrow, never allow what they
refuse.

The governor sees what it needs to decide, never more: a model call carries the provider, model,
token estimate and output cap, not the messages; a tool call carries the tool name and its
arguments with credentials masked (``redact_parameters``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

__all__ = ["CallGovernor", "GovernedModelCall", "ModelCallGrant"]


@dataclass(frozen=True, kw_only=True)
class GovernedModelCall:
    """One model call the router is about to dispatch.

    ``registration_id`` is the provider's registration (its ``providers`` key); ``vendor`` is
    its type (``anthropic``, ``openai``, ``gemini``...). ``input_tokens`` is the router's
    estimate of the request (``estimate_request_tokens``); ``max_output_tokens`` its output cap,
    when it has one. The run fields are the ``MeterCall``'s, when the call is made for a run.
    """

    registration_id: str
    vendor: str
    model: str
    input_tokens: int
    max_output_tokens: int | None = None
    streaming: bool = False
    purpose: str = "other"
    tenant_id: str | None = None
    user_id: str | None = None
    run_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class ModelCallGrant:
    """A governor's answer to a model call it allows.

    ``model`` and ``max_output_tokens``, when set, ask the router to send the call to another
    model of the same provider or with a lower output cap (a reshape). The router applies a
    model only when the agent's ``model_allowlist`` allows it on that provider, and refuses the
    call with ``governance.reshape_refused`` otherwise; it applies an output cap only when it
    lowers the request's. ``handle`` is the governor's own state for ``settle_model_call``.
    """

    model: str | None = None
    max_output_tokens: int | None = None
    handle: Any = field(default=None, repr=False)


@runtime_checkable
class CallGovernor(Protocol):
    """An external policy service the Runtime asks before a run, model call and tool call."""

    async def check_run(self, *, agent_id: str, agent_name: str, tenant_id: str) -> None:
        """Return to let the run's drive start; raise ``GovernanceDeniedError`` to refuse it."""
        ...

    async def check_model_call(self, call: GovernedModelCall) -> ModelCallGrant | None:
        """Return a grant (or None) to allow the call; raise ``GovernanceDeniedError`` to
        refuse it. The router then tries its next candidate, if any."""
        ...

    async def settle_model_call(
        self,
        grant: ModelCallGrant | None,
        *,
        model: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> None:
        """Settle an allowed call once it has ended: with the tokens it used, or with none
        (``input_tokens`` and ``output_tokens`` None) to release what the check reserved, when
        the call failed or was cancelled. Must not raise."""
        ...

    async def check_tool_call(
        self, *, tool: str, arguments: Mapping[str, Any], tenant_id: str, run_id: str
    ) -> None:
        """Return to let the tool run; raise ``GovernanceDeniedError`` to refuse it.
        ``arguments`` have credential-named values masked."""
        ...
