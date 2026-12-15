"""Assigning owners to artifacts stored before 0.2.0b4, on a live PostgreSQL (#156)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import pytest

from algen_agent_runtime.artifacts import OwnerAssignment, backfill_artifact_owners
from algen_agent_runtime.persistence.postgres import (
    PostgresArtifactStore,
    PostgresDatabase,
    PostgresRunStore,
)
from algen_agent_runtime.types.contracts import (
    Artifact,
    RunRequest,
    RunState,
    RunStatus,
    utc_now,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="requires a live PostgreSQL"),
]


@pytest.fixture
async def database() -> AsyncIterator[PostgresDatabase]:
    pytest.importorskip("asyncpg")
    db = PostgresDatabase(os.environ["POSTGRES_DSN"], max_pool_size=10)
    await db.start()
    try:
        yield db
    finally:
        await db.close()


def _artifact(tenant: str, name: str, age: int, **values: object) -> Artifact:
    return Artifact(
        id=f"{tenant}-{name}",
        tenant_id=tenant,
        name=f"{name}.txt",
        media_type="text/plain",
        data=b"x",
        created_at=utc_now() - timedelta(minutes=age),
        **values,  # type: ignore[arg-type]
    )


async def test_backfill_sets_owners_from_metadata_on_postgres(database: PostgresDatabase) -> None:
    store = PostgresArtifactStore(database)
    tenant, other = f"t-{uuid4().hex[:8]}", f"t-{uuid4().hex[:8]}"
    run = RunState(
        request=RunRequest(agent="test-agent", input="q", tenant_id=tenant, user_id="u"),
        status=RunStatus.COMPLETED,
    )
    await PostgresRunStore(database).create(run)
    for item in (
        _artifact(tenant, "old-1", 3, metadata={"uploaded_by": "ana"}),
        _artifact(tenant, "old-2", 2, metadata={"uploaded_by": " ben "}),
        _artifact(tenant, "no-key", 2, metadata={"source": "mail"}),
        _artifact(tenant, "blank", 2, metadata={"uploaded_by": "  "}),
        _artifact(tenant, "too-long", 2, metadata={"uploaded_by": "u" * 257}),
        _artifact(tenant, "has-run", 2, run_id=run.id, metadata={"uploaded_by": "mallory"}),
        _artifact(tenant, "owned", 2, user_id="carol", metadata={"uploaded_by": "mallory"}),
        _artifact(other, "elsewhere", 2, metadata={"uploaded_by": "dan"}),
    ):
        await store.put(item)

    preview = await backfill_artifact_owners(store, tenant, "uploaded_by", dry_run=True)
    assert preview == (
        OwnerAssignment(f"{tenant}-old-1", tenant, "ana"),
        OwnerAssignment(f"{tenant}-old-2", tenant, "ben"),
    )
    unchanged = await store.describe(f"{tenant}-old-1", tenant)
    assert unchanged is not None and unchanged.user_id is None

    first = await backfill_artifact_owners(store, tenant, "uploaded_by", limit=1)
    rest = await backfill_artifact_owners(store, tenant, "uploaded_by")
    assert [item.artifact_id for item in first + rest] == [f"{tenant}-old-1", f"{tenant}-old-2"]
    assert await backfill_artifact_owners(store, tenant, "uploaded_by") == ()

    owners = {
        name: (await store.describe(f"{tenant}-{name}", tenant)).user_id  # type: ignore[union-attr]
        for name in ("old-1", "old-2", "no-key", "blank", "too-long", "has-run", "owned")
    }
    assert owners == {
        "old-1": "ana",
        "old-2": "ben",
        "no-key": None,
        "blank": None,
        "too-long": None,
        "has-run": None,
        "owned": "carol",
    }
    elsewhere = await store.describe(f"{other}-elsewhere", other)
    assert elsewhere is not None and elsewhere.user_id is None
    listed = await store.list_for_user(tenant, "ana")
    assert [item.id for item in listed] == [f"{tenant}-old-1"]


async def test_concurrent_backfills_assign_each_artifact_once(database: PostgresDatabase) -> None:
    store = PostgresArtifactStore(database)
    tenant = f"t-{uuid4().hex[:8]}"
    for index in range(20):
        await store.put(_artifact(tenant, f"a{index:02d}", 30 - index, metadata={"by": "ana"}))

    batches = list(
        await asyncio.gather(
            *(backfill_artifact_owners(store, tenant, "by", limit=5) for _ in range(4))
        )
    )
    # A row another call claimed first drops out of a batch after its LIMIT, so a concurrent
    # batch can come back short or empty; calling again until nothing changes finishes the rest.
    while batch := await backfill_artifact_owners(store, tenant, "by", limit=5):
        batches.append(batch)

    ids = [item.artifact_id for batch in batches for item in batch]
    assert len(ids) == len(set(ids)) == 20
