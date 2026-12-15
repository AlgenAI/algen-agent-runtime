"""Host gaps from #156 (0.2.0b6): public helpers hosts imported from private modules or wrote
themselves."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from algen_agent_runtime.artifacts import (
    OwnerAssignment,
    artifact_owned_by,
    backfill_artifact_owners,
)
from algen_agent_runtime.config.settings import AppSettings
from algen_agent_runtime.events.bus import InMemoryAuditLog
from algen_agent_runtime.events.contracts import (
    MESSAGE_SETTLED_EVENT_TYPES,
    MESSAGE_STORED_EVENT_TYPES,
    RUN_END_EVENT_TYPES,
)
from algen_agent_runtime.exceptions.errors import CapabilityError, PolicyDeniedError
from algen_agent_runtime.persistence.memory import InMemoryArtifactStore
from algen_agent_runtime.types.contracts import Artifact, RunStatus, utc_now
from algen_agent_runtime.workflows.contracts import WorkflowStatus

# --- 1. The SSRF-safe HTTP helpers are public ---------------------------------------------


def test_the_safe_http_helpers_are_exported_from_security() -> None:
    import algen_agent_runtime.security as security
    from algen_agent_runtime.security import network

    assert security.create_safe_http_client is network.create_safe_http_client
    assert security.validate_outbound_url is network.validate_outbound_url
    assert {"create_safe_http_client", "validate_outbound_url"} <= set(security.__all__)


async def test_the_exported_url_check_refuses_a_private_address() -> None:
    from algen_agent_runtime.security import validate_outbound_url

    with pytest.raises(PolicyDeniedError):
        await validate_outbound_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(PolicyDeniedError):
        await validate_outbound_url("http://127.0.0.1:8080/admin")


# --- 2. WorkflowService takes an agent runner ---------------------------------------------


def workflow_settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "providers": {"mock": {"type": "mock", "default_model": "deterministic"}},
            "api": {"rate_limiting": {"enabled": False}},
            "agents": [
                {
                    "name": "worker",
                    "version": "1.0.0",
                    "description": "Works",
                    "system_instructions": "Do the work.",
                    "default_model": {"name": "d", "provider": "mock", "model": "deterministic"},
                }
            ],
            "workflows": {
                "report": {
                    "name": "report",
                    "version": "1.0.0",
                    "output_key": "report",
                    "nodes": [
                        {
                            "id": "work",
                            "kind": "agent",
                            "agent": "worker",
                            "output_key": "report",
                            "input_template": "{{input}}",
                        }
                    ],
                }
            },
        }
    )


def offline_runner(calls: list[Any]) -> Any:
    async def run_agent(request: Any, context: Any) -> Any:
        calls.append((request.agent, request.input, context.node.id))
        return SimpleNamespace(
            run_id=f"offline-{len(calls)}",
            status=RunStatus.COMPLETED,
            output=f"offline answer to {request.input}",
            error=None,
        )

    return run_agent


async def finished(read: Any) -> Any:
    for _ in range(200):
        state = await read()
        if state.status not in {WorkflowStatus.PENDING, WorkflowStatus.RUNNING}:
            return state
        await asyncio.sleep(0.01)
    raise AssertionError("the workflow did not finish")


async def test_the_workflow_service_runs_agent_steps_with_the_given_runner() -> None:
    from algen_agent_runtime.orchestration.container import build_container
    from algen_agent_runtime.workflows.service import WorkflowService

    settings = workflow_settings()
    container = build_container(settings)
    calls: list[Any] = []
    service = WorkflowService(settings, container, agent_runner=offline_runner(calls))
    try:
        started = await service.start(
            "report", tenant_id="acme", user_id="clerk", input_text="sales"
        )
        state = await finished(lambda: service.status(started.id, "acme"))
    finally:
        await service.drain()
        await container.aclose()

    assert state.status == WorkflowStatus.COMPLETED
    assert state.values["report"] == "offline answer to sales"
    assert calls == [("worker", "sales", "work")]


async def test_create_app_gives_the_workflow_routes_the_runner() -> None:
    httpx = pytest.importorskip("httpx")
    from algen_agent_runtime.api.app import create_app

    calls: list[Any] = []
    app = create_app(workflow_settings(), workflow_agent_runner=offline_runner(calls))
    headers = {"x-tenant-id": "acme", "x-user-id": "clerk", "x-scopes": "runs:read runs:write"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        started = await client.post(
            "/v1/workflows/report/runs", json={"input": "q3"}, headers=headers
        )
        assert started.status_code == 202, started.text
        run_id = started.json()["workflow_id"]

        async def read() -> Any:
            response = await client.get(f"/v1/workflows/runs/{run_id}", headers=headers)
            body = response.json()
            return SimpleNamespace(status=WorkflowStatus(body["status"]), output=body["output"])

        state = await finished(read)

    assert state.status == WorkflowStatus.COMPLETED
    assert state.output == "offline answer to q3"
    assert calls == [("worker", "q3", "work")]


# --- 6. Owners for artifacts stored before 0.2.0b4 ----------------------------------------


def artifact(
    artifact_id: str,
    *,
    tenant: str = "acme",
    run_id: str | None = None,
    user_id: str | None = None,
    metadata: dict[str, str] | None = None,
    age: int = 0,
) -> Artifact:
    return Artifact(
        id=artifact_id,
        tenant_id=tenant,
        run_id=run_id,
        user_id=user_id,
        name=f"{artifact_id}.txt",
        media_type="text/plain",
        data=b"x",
        metadata=metadata or {},
        created_at=utc_now() - timedelta(minutes=age),
    )


async def legacy_store() -> InMemoryArtifactStore:
    store = InMemoryArtifactStore()
    for item in (
        artifact("old-1", metadata={"uploaded_by": "ana"}, age=3),
        artifact("old-2", metadata={"uploaded_by": "  ben  "}, age=2),
        artifact("no-key", metadata={"source": "mail"}, age=2),
        artifact("blank", metadata={"uploaded_by": "   "}, age=2),
        artifact("too-long", metadata={"uploaded_by": "u" * 257}, age=2),
        artifact("has-run", run_id="run-1", metadata={"uploaded_by": "mallory"}, age=2),
        artifact("owned", user_id="carol", metadata={"uploaded_by": "mallory"}, age=2),
        artifact("other-tenant", tenant="globex", metadata={"uploaded_by": "dan"}, age=2),
    ):
        await store.put(item)
    return store


async def test_backfill_assigns_owners_only_to_ownerless_artifacts_without_a_run() -> None:
    store = await legacy_store()
    audits = InMemoryAuditLog()

    assigned = await backfill_artifact_owners(
        store, "acme", "uploaded_by", audits=audits, actor_id="ops"
    )

    assert assigned == (
        OwnerAssignment("old-1", "acme", "ana"),
        OwnerAssignment("old-2", "acme", "ben"),
    )
    old = await store.get("old-1", "acme")
    assert old is not None and artifact_owned_by(old, "ana")
    for untouched, owner in (
        ("no-key", None),
        ("blank", None),
        ("too-long", None),
        ("has-run", None),
        ("owned", "carol"),
    ):
        stored = await store.get(untouched, "acme")
        assert stored is not None and stored.user_id == owner, untouched
    other = await store.get("other-tenant", "globex")
    assert other is not None and other.user_id is None
    events = await audits.list("acme")
    assert [(e.action, e.resource_id, e.actor_id, e.metadata["user_id"]) for e in events] == [
        ("artifact.owner_assigned", "old-1", "ops", "ana"),
        ("artifact.owner_assigned", "old-2", "ops", "ben"),
    ]
    # Nothing is left to assign, so a second call changes nothing.
    assert await backfill_artifact_owners(store, "acme", "uploaded_by") == ()


async def test_a_dry_run_reports_without_changing_and_limit_bounds_a_batch() -> None:
    store = await legacy_store()
    audits = InMemoryAuditLog()

    preview = await backfill_artifact_owners(
        store, "acme", "uploaded_by", dry_run=True, audits=audits
    )
    assert [item.artifact_id for item in preview] == ["old-1", "old-2"]
    stored = await store.get("old-1", "acme")
    assert stored is not None and stored.user_id is None
    assert not await audits.list("acme")

    first = await backfill_artifact_owners(store, "acme", "uploaded_by", limit=1)
    assert [item.artifact_id for item in first] == ["old-1"]
    second = await backfill_artifact_owners(store, "acme", "uploaded_by", limit=1)
    assert [item.artifact_id for item in second] == ["old-2"]


async def test_backfill_refuses_bad_arguments_and_stores_without_support() -> None:
    store = await legacy_store()
    with pytest.raises(ValueError, match="tenant_id"):
        await backfill_artifact_owners(store, "", "uploaded_by")
    with pytest.raises(ValueError, match="metadata_key"):
        await backfill_artifact_owners(store, "acme", " ")
    with pytest.raises(ValueError, match="limit"):
        await backfill_artifact_owners(store, "acme", "uploaded_by", limit=0)
    with pytest.raises(CapabilityError, match="assign_owners_from_metadata"):
        await backfill_artifact_owners(object(), "acme", "uploaded_by")


def test_the_cli_backfills_in_batches_and_prints_what_changed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from algen_agent_runtime import cli

    store = asyncio.run(legacy_store())
    audits = InMemoryAuditLog()

    async def aclose() -> None:
        return None

    container = SimpleNamespace(
        artifacts=store, runtime=SimpleNamespace(audits=audits), aclose=aclose
    )
    monkeypatch.setattr(
        "algen_agent_runtime.orchestration.container.build_container", lambda settings: container
    )
    monkeypatch.setattr(cli, "_settings_from_config", lambda config: None)
    args = cli.build_parser().parse_args(
        [
            "artifacts",
            "backfill-owners",
            "--tenant",
            "acme",
            "--from-metadata",
            "uploaded_by",
            "--batch-size",
            "1",
        ]
    )

    assert cli._run_artifacts(args) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["count"] == 2 and report["dry_run"] is False
    assert [item["artifact_id"] for item in report["artifacts"]] == ["old-1", "old-2"]
    assert [event.actor_id for event in asyncio.run(audits.list("acme"))] == ["cli", "cli"]


def test_the_cli_keeps_going_after_a_short_batch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # On PostgreSQL a concurrent backfill can make a batch short (rows it claimed first drop
    # out), so only an empty batch ends the loop.
    from algen_agent_runtime import cli
    from algen_agent_runtime.artifacts.ownership import OwnerAssignment

    replies = [
        (OwnerAssignment("a1", "acme", "ana"),),
        (OwnerAssignment("a2", "acme", "ana"), OwnerAssignment("a3", "acme", "bo")),
        (),
    ]
    calls: list[int] = []

    async def backfill(*_: Any, limit: int, **__: Any) -> tuple[OwnerAssignment, ...]:
        calls.append(limit)
        return replies.pop(0)

    async def aclose() -> None:
        return None

    container = SimpleNamespace(
        artifacts=object(), runtime=SimpleNamespace(audits=None), aclose=aclose
    )
    monkeypatch.setattr(
        "algen_agent_runtime.orchestration.container.build_container", lambda settings: container
    )
    monkeypatch.setattr(
        "algen_agent_runtime.artifacts.ownership.backfill_artifact_owners", backfill
    )
    monkeypatch.setattr(cli, "_settings_from_config", lambda config: None)
    args = cli.build_parser().parse_args(
        [
            "artifacts",
            "backfill-owners",
            "--tenant",
            "acme",
            "--from-metadata",
            "by",
            "--batch-size",
            "2",
        ]
    )

    assert cli._run_artifacts(args) == 0

    assert calls == [2, 2, 2]
    report = json.loads(capsys.readouterr().out)
    assert [item["artifact_id"] for item in report["artifacts"]] == ["a1", "a2", "a3"]


# --- 7. Conversation events that mean a message was stored --------------------------------


def test_message_settled_events_are_every_status_a_turn_stores() -> None:
    from algen_agent_runtime.conversations.service import _EVENT_BY_STATUS

    assert set(_EVENT_BY_STATUS.values()) == MESSAGE_SETTLED_EVENT_TYPES
    assert (
        MESSAGE_STORED_EVENT_TYPES
        == {"conversation.message.accepted"} | MESSAGE_SETTLED_EVENT_TYPES
    )
    assert not MESSAGE_STORED_EVENT_TYPES & RUN_END_EVENT_TYPES
    assert "assistant.message.delta" not in MESSAGE_STORED_EVENT_TYPES


async def test_a_turns_stored_message_events_are_in_the_set() -> None:
    from test_conversation_turns import (  # type: ignore[import-not-found]
        TENANT,
        USER,
        Seen,
        build,
        events,
        settled,
        start,
    )

    from algen_agent_runtime.models.providers.mock import MockModelProvider

    service, _, _ = build(MockModelProvider(["hello back"]), Seen())
    conversation_id = await start(service)
    await service.submit(conversation_id, TENANT, USER, "hello")
    await settled(service, conversation_id)

    stored = [
        event.type
        for event in await events(service, conversation_id)
        if event.type in MESSAGE_STORED_EVENT_TYPES
    ]
    assert stored == ["conversation.message.accepted", "assistant.message.completed"]


# --- 8. AesGcmCipher for a host's own secrets ---------------------------------------------


def test_a_host_seals_opens_and_rotates_its_own_secret() -> None:
    pytest.importorskip("cryptography")
    from algen_agent_runtime.security import AesGcmCipher, DecryptionError, generate_key

    environment = {"HOST_KEY": generate_key()}
    cipher = AesGcmCipher.from_references("env://HOST_KEY", environment=environment)
    row = b"tenant=acme;user=ana;secret=outlook_refresh"
    sealed = cipher.encrypt(b"refresh-token-value", row)
    assert b"refresh-token-value" not in sealed.encode()
    assert cipher.decrypt(sealed, row) == b"refresh-token-value"
    assert cipher.needs_rotation(sealed) is False
    with pytest.raises(DecryptionError):
        cipher.decrypt(sealed, b"tenant=globex;user=ana;secret=outlook_refresh")

    # Rotation: the new key seals; the old one still opens, and the value is re-sealed on read.
    environment["HOST_KEY_NEW"] = generate_key()
    rotated = AesGcmCipher.from_references(
        "env://HOST_KEY_NEW", previous=["env://HOST_KEY"], environment=environment
    )
    assert rotated.needs_rotation(sealed) is True
    resealed = rotated.encrypt(rotated.decrypt(sealed, row), row)
    assert rotated.needs_rotation(resealed) is False
    with pytest.raises(DecryptionError):
        cipher.decrypt(resealed, row)
    with pytest.raises(DecryptionError):
        rotated.needs_rotation("not-a-sealed-value")
