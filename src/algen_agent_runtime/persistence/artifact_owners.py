"""Assign owners to artifacts stored before owners were recorded (0.2.0b4), from their metadata.

Shared by the PostgreSQL and S3 artifact stores, which keep their rows in the same table. Only
rows of the given tenant that have no owner and no run change: an artifact with a run already
belongs to the run's user (see :func:`algen_agent_runtime.artifacts.ownership.artifact_owned_by`).
"""

from __future__ import annotations

from typing import Any

from algen_agent_runtime.artifacts.ownership import MAX_OWNER_ID_LENGTH, OwnerAssignment

_CANDIDATES = (
    "SELECT id FROM algen_agent_runtime_artifacts "
    "WHERE tenant_id=$1 AND user_id IS NULL AND run_id IS NULL "
    "AND length(btrim(coalesce(metadata->>$2, ''))) BETWEEN 1 AND $4 "
    "ORDER BY created_at, id LIMIT $3"
)


async def assign_artifact_owners(
    database: Any, tenant_id: str, metadata_key: str, *, dry_run: bool, limit: int
) -> tuple[OwnerAssignment, ...]:
    """Set ``user_id`` to ``metadata[metadata_key]`` (trimmed) on the tenant's ownerless artifacts
    without a run, oldest first, at most ``limit``; with ``dry_run`` only report them."""
    if dry_run:
        rows = await database.fetch(
            "SELECT id, btrim(metadata->>$2) AS user_id FROM algen_agent_runtime_artifacts "
            f"WHERE id IN ({_CANDIDATES}) AND tenant_id=$1 ORDER BY created_at, id",
            tenant_id,
            metadata_key,
            limit,
            MAX_OWNER_ID_LENGTH,
        )
    else:
        rows = await database.fetch(
            "UPDATE algen_agent_runtime_artifacts SET user_id=btrim(metadata->>$2) "
            f"WHERE id IN ({_CANDIDATES} FOR UPDATE SKIP LOCKED) "
            "AND tenant_id=$1 AND user_id IS NULL AND run_id IS NULL "
            "RETURNING id, user_id",
            tenant_id,
            metadata_key,
            limit,
            MAX_OWNER_ID_LENGTH,
        )
    return tuple(
        OwnerAssignment(artifact_id=row["id"], tenant_id=tenant_id, user_id=row["user_id"])
        for row in rows
    )
