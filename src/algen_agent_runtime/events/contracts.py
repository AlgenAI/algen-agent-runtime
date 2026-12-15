from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from algen_agent_runtime.types.contracts import utc_now

EventType = Literal[
    "run.started",
    "step.started",
    "context.retrieved",
    "context.compaction.assessed",
    "context.compacted",
    "context.tool_result_truncated",
    "context.working_state.updated",
    "context.skills.updated",
    "model.started",
    "model.delta",
    "model.delta.retracted",
    "model.completed",
    "model.retrying",
    "budget.refused",
    "tool.started",
    "tool.completed",
    "tool.refused",
    "tool.repeated",
    "tool.wrap_up",
    "tool.note",
    "tool.reconciliation_required",
    "tool.reconciled",
    "tool.compensation.started",
    "tool.compensation.completed",
    "tool.compensation.failed",
    "verification.completed",
    "policy.evaluated",
    "memory.written",
    "memory.learned.updated",
    "clarification.required",
    "approval.required",
    "credentials.required",
    "mcp.auth_required",
    "run.continued",
    "steer.delivered",
    "steer.undelivered",
    "run.completed",
    "run.failed",
    "run.cancelled",
]


#: Events that end a run.
RUN_END_EVENT_TYPES: frozenset[str] = frozenset({"run.completed", "run.failed", "run.cancelled"})
#: Events that pause a run until someone answers: an approval, a clarification, a tool call an
#: operator must reconcile, or (0.2.0b3) a recovered run that needs its caller's credentials.
RUN_PAUSE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "approval.required",
        "clarification.required",
        "tool.reconciliation_required",
        "credentials.required",
    }
)
#: Events after which a run's event stream (``AlgenAgentRuntimeClient.stream`` and
#: ``GET /v1/runs/{run_id}/events``) ends by default: the run ended or paused. After a pause,
#: follow the resumed run from the last event's ``sequence``, or follow it through its pauses
#: (``AlgenAgentRuntimeClient.follow``, ``?through_pauses=true``) to end on
#: ``RUN_END_EVENT_TYPES`` only.
STREAM_END_EVENT_TYPES: frozenset[str] = RUN_END_EVENT_TYPES | RUN_PAUSE_EVENT_TYPES

#: Conversation events (``ConversationService.events.subscribe``, ``GET /v1/conversations/{id}/events``)
#: after which an assistant message is stored with a status it keeps until someone acts: the
#: turn ended (``completed``, ``failed``, ``cancelled``, ``expired``) or paused for an approval,
#: input or credentials. Since 0.2.0b6.
MESSAGE_SETTLED_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "assistant.message.completed",
        "assistant.message.failed",
        "assistant.message.cancelled",
        "assistant.message.expired",
        "assistant.message.awaiting_approval",
        "assistant.message.awaiting_input",
        "assistant.message.awaiting_credentials",
    }
)
#: Conversation events after which the conversation's stored messages changed, so a UI that
#: shows them reloads them (``ConversationService.messages``, ``GET .../messages``): the user's
#: message was accepted, or an assistant message settled (``MESSAGE_SETTLED_EVENT_TYPES``).
#: Deltas are not stored and are not in it. Since 0.2.0b6.
MESSAGE_STORED_EVENT_TYPES: frozenset[str] = (
    frozenset({"conversation.message.accepted"}) | MESSAGE_SETTLED_EVENT_TYPES
)


class RunEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["1.0"] = "1.0"
    id: str = Field(default_factory=lambda: str(uuid4()))
    type: EventType
    run_id: str
    tenant_id: str
    session_id: str
    correlation_id: str
    conversation_id: str | None = None
    turn_id: str | None = None
    parent_run_id: str | None = None
    workflow_run_id: str | None = None
    step_id: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    sequence: int = Field(ge=1)
    timestamp: datetime = Field(default_factory=utc_now)
    data: dict[str, Any] = Field(default_factory=dict)


class AuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["1.0"] = "1.0"
    id: str = Field(default_factory=lambda: str(uuid4()))
    action: str
    outcome: str
    tenant_id: str
    actor_id: str
    resource_id: str
    timestamp: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)
