"""Who may use an artifact: its owner, the user of its run, or an artifacts administrator.

An artifact belongs to a user of its tenant (``Artifact.user_id``): the uploader, or the user of
the run that produced it. The API routes apply :func:`artifact_owned_by` and, for listing,
:func:`list_user_artifacts`; a host that serves artifacts itself applies them the same way.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from algen_agent_runtime.exceptions.errors import CapabilityError
from algen_agent_runtime.types.contracts import Artifact, ArtifactDescriptor, ArtifactStatus

ARTIFACTS_ADMIN_SCOPE = "artifacts:admin"
"""The scope that lets a principal list, read and delete any artifact of its tenant."""


def artifact_owned_by(
    artifact: Artifact | ArtifactDescriptor, user_id: str, *, run_user_id: str | None = None
) -> bool:
    """Whether ``user_id`` may use ``artifact`` as its user.

    True when the artifact names ``user_id`` as its owner, or when ``run_user_id`` (the user of
    the artifact's run, which the caller looks up: the conversation's owner for a conversation
    turn, else the run's ``user_id``) is ``user_id``. An artifact stored before owners were
    recorded (``user_id`` is ``None``) and with no run belongs to nobody: only a principal with
    ``artifacts:admin`` may use it.
    """
    if not user_id:
        return False
    if artifact.user_id is not None and artifact.user_id == user_id:
        return True
    return artifact.run_id is not None and run_user_id is not None and run_user_id == user_id


async def list_user_artifacts(
    store: Any,
    tenant_id: str,
    user_id: str,
    *,
    run_id: str | None = None,
    status: ArtifactStatus | None = None,
    limit: int = 100,
) -> Sequence[ArtifactDescriptor]:
    """The artifacts ``user_id`` owns in the tenant, newest first.

    Uses the store's ``list_for_user`` (the memory, PostgreSQL and S3 stores have it). A store
    without it is listed for the tenant and filtered by owner, which may return fewer than
    ``limit`` and finds nothing in a store that does not keep ``user_id``.
    """
    list_for_user = getattr(store, "list_for_user", None)
    if list_for_user is not None:
        return tuple(
            await list_for_user(tenant_id, user_id, run_id=run_id, status=status, limit=limit)
        )
    listed = await store.list(tenant_id, run_id=run_id, status=status, limit=limit)
    return tuple(item for item in listed if item.user_id == user_id)


MAX_OWNER_ID_LENGTH = 256
"""The longest owner id :func:`backfill_artifact_owners` takes from an artifact's metadata."""


@dataclass(frozen=True)
class OwnerAssignment:
    """An artifact :func:`backfill_artifact_owners` gave (or, in a dry run, would give) an owner."""

    artifact_id: str
    tenant_id: str
    user_id: str


async def backfill_artifact_owners(
    store: Any,
    tenant_id: str,
    metadata_key: str,
    *,
    dry_run: bool = False,
    limit: int = 1000,
    audits: Any = None,
    actor_id: str = "system",
) -> tuple[OwnerAssignment, ...]:
    """Give the tenant's artifacts stored before owners were recorded (0.2.0b4) an owner, read
    from ``metadata[metadata_key]``, such as the ``uploaded_by`` a host wrote at upload.

    Only artifacts with no owner and no run change (one with a run belongs to the run's user),
    and only when the value, trimmed, is 1 to 256 characters. At most ``limit`` artifacts change
    per call, oldest first; call again until it returns nothing (a shorter batch is not the end:
    on PostgreSQL, artifacts another backfill running at the same time claimed drop out of it,
    and are never assigned twice). ``dry_run`` only reports what
    would change. Use a key your host wrote, never one a user could set at upload. With
    ``audits`` (an ``AuditLog``, such as ``container.runtime.audits``) each change is recorded as
    ``artifact.owner_assigned`` by ``actor_id``. Since 0.2.0b6; the memory, PostgreSQL and S3
    stores support it (``assign_owners_from_metadata``).
    """
    if not tenant_id:
        raise ValueError("tenant_id is required")
    key = metadata_key.strip()
    if not key:
        raise ValueError("metadata_key is required")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    assign = getattr(store, "assign_owners_from_metadata", None)
    if assign is None:
        raise CapabilityError(
            f"{type(store).__name__} cannot assign artifact owners (assign_owners_from_metadata)"
        )
    assigned = tuple(await assign(tenant_id, key, dry_run=dry_run, limit=limit))
    if audits is not None and not dry_run:
        from algen_agent_runtime.events.contracts import AuditEvent

        for item in assigned:
            await audits.append(
                AuditEvent(
                    action="artifact.owner_assigned",
                    outcome="completed",
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    resource_id=item.artifact_id,
                    metadata={"user_id": item.user_id, "metadata_key": key},
                )
            )
    return assigned


def owner_from_metadata(metadata: Mapping[str, str], metadata_key: str) -> str | None:
    """The owner id ``metadata[metadata_key]`` names, trimmed, or None when it names none."""
    value = metadata.get(metadata_key)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 0 < len(value) <= MAX_OWNER_ID_LENGTH else None
