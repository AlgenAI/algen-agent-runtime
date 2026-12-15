"""One gate in front of every outbound call the Runtime makes for a run.

A deployment that must decide, per tenant, user or destination, whether a call may leave the
machine gives the Runtime an ``EgressGate``. The Runtime asks it before:

- every model provider call the ``ModelRouter`` dispatches (``generate``, ``stream``) and every
  embedding call made through ``ModelRouter.embedding_provider`` (learned memory, retrieval);
- every MCP HTTP or SSE connection and every MCP tool call on one (stdio servers run locally
  and are not asked about);
- every ``core.http`` request and every request of a manifest ``http_tools`` tool.

The gate sees an ``EgressRequest``: what kind of call, to which registration and host, for which
tenant, user and run, and why; never the prompt, the arguments or any other content. It refuses
by raising ``EgressDenied``. It fails closed: any other exception it raises refuses the call
too. Nothing is sent for a refused call, and each refusal is audited as ``egress.denied``.

``network.mode: offline`` refuses, when the container is built, every model provider and MCP
HTTP server that is not local, and what the gate cannot see: a host toolkit not listed in
``network.offline_plugins`` and a ``remote_tool`` or ``HTTPModelService`` that is not local. It
refuses at call time any request whose destination is not local, whether or not a gate is
configured.
"""

from __future__ import annotations

import ipaddress
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

from algen_agent_runtime.exceptions.errors import EgressDenied

if TYPE_CHECKING:
    from algen_agent_runtime.types.interfaces import AuditLog

__all__ = [
    "EGRESS_AUDIT_ACTION",
    "EGRESS_AUDIT_TENANT",
    "EgressDenied",
    "EgressGate",
    "EgressGuard",
    "EgressKind",
    "EgressRequest",
    "is_loopback_host",
]

#: The audit action of a refused outbound call.
EGRESS_AUDIT_ACTION = "egress.denied"
#: The audit tenant of a refused call made outside any tenant (container start, discovery).
EGRESS_AUDIT_TENANT = "_egress"

EgressKind = Literal["model", "mcp", "http"]


@dataclass(frozen=True, kw_only=True)
class EgressRequest:
    """One outbound call the Runtime is about to make. It never carries content.

    ``kind`` is ``model`` (a model provider), ``mcp`` (an MCP HTTP or SSE server) or ``http``
    (``core.http`` or a manifest HTTP tool). ``registration_id`` names what is called: the
    provider's registration id (its ``providers`` key), the MCP server's name or the HTTP tool's
    name. ``operation`` is ``generate``, ``stream`` or ``embed`` for a model, ``connect`` or
    ``call_tool`` for MCP, and ``request`` for HTTP. ``host`` is the destination host when the
    Runtime knows it. ``local`` is True for a provider registered as local (``ollama``,
    ``local_transformers``, or ``providers.<name>.local: true``), an MCP HTTP server on a
    loopback address or marked ``local: true``, and an HTTP request to a loopback host.

    ``tenant_id``, ``user_id`` and ``run_id`` are the run's when the call is made for one;
    ``purpose`` is the model call's purpose (``step``, ``compaction``, ``other``) or ``tool``;
    ``tool`` is the tool being called, for MCP and HTTP calls.
    """

    kind: EgressKind
    registration_id: str
    operation: str
    host: str | None = None
    local: bool = False
    model: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    run_id: str | None = None
    purpose: str | None = None
    tool: str | None = None


@runtime_checkable
class EgressGate(Protocol):
    """Decides whether one outbound call may be made.

    ``check`` returns to allow the call and raises ``EgressDenied`` to refuse it. Any other
    exception also refuses it (the Runtime fails closed) and is audited as a denial with code
    ``egress.gate_error``. It is called for local destinations too, with ``local=True``.
    """

    async def check(self, request: EgressRequest) -> None: ...


def is_loopback_host(host: str | None) -> bool:
    """Whether ``host`` is ``localhost`` or a loopback address (``127.0.0.0/8``, ``::1``).

    Only the literal is looked at; no name is resolved.
    """
    if not host:
        return False
    name = host.strip("[]").rstrip(".").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def http_egress_request(
    tool: str,
    url: str,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
    run_id: str | None = None,
) -> EgressRequest:
    """The egress request for one HTTP tool request to ``url`` (its host only, never its path,
    query or body)."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return EgressRequest(
        kind="http",
        registration_id=tool,
        operation="request",
        host=host,
        local=is_loopback_host(host),
        tenant_id=tenant_id,
        user_id=user_id,
        run_id=run_id,
        purpose="tool",
        tool=tool,
    )


class EgressGuard:
    """Asks the deployment's ``EgressGate`` about an outbound call, fails closed and audits.

    The container builds one from ``build_container(egress_gate=...)`` and ``network.mode`` and
    hands it to the model router, the MCP client and the HTTP tools. A host that builds those
    itself passes ``EgressGuard(gate, audit=...)`` to each. Without a gate and without
    ``offline``, ``check`` allows every call.
    """

    def __init__(
        self,
        gate: EgressGate | None = None,
        *,
        offline: bool = False,
        audit: AuditLog | None = None,
    ) -> None:
        self._gate = gate
        self._offline = offline
        self._audit_log = audit

    @property
    def gate(self) -> EgressGate | None:
        return self._gate

    @property
    def offline(self) -> bool:
        return self._offline

    def attach_audit(self, audit: AuditLog) -> None:
        """Record denials in ``audit`` (the container attaches its audit log once built)."""
        self._audit_log = audit

    async def check(self, request: EgressRequest) -> None:
        """Return when ``request`` may be sent; raise ``EgressDenied`` otherwise."""
        if self._offline and not request.local:
            denial = EgressDenied(
                f"network.mode is offline: {request.kind} call to {request.registration_id!r} "
                "is not local",
                code="egress.offline",
            )
            await self._audit(EGRESS_AUDIT_ACTION, request, denial.code)
            raise denial
        if self._gate is None:
            return
        try:
            await self._gate.check(request)
        except EgressDenied as exc:
            await self._audit(EGRESS_AUDIT_ACTION, request, exc.code)
            raise
        except Exception as exc:
            error_type = type(exc).__name__
            denial = EgressDenied(
                f"the egress gate failed ({error_type}); the {request.kind} call to "
                f"{request.registration_id!r} was refused",
                code="egress.gate_error",
            )
            await self._audit(EGRESS_AUDIT_ACTION, request, denial.code, error_type=error_type)
            # Not chained: the gate's own error text stays out of the run's records.
            raise denial from None

    async def _audit(
        self,
        action: str,
        request: EgressRequest,
        reason: str,
        *,
        error_type: str | None = None,
    ) -> None:
        metadata = {key: value for key, value in asdict(request).items() if value is not None}
        metadata["reason"] = reason
        if error_type is not None:
            metadata["error_type"] = error_type
        # Imported here: safe_logging imports this package (its redaction rules).
        from algen_agent_runtime.observability.safe_logging import runtime_logger

        logger = runtime_logger("algen_agent_runtime.egress")
        logger.warning(
            "egress_denied",
            kind=request.kind,
            registration_id=request.registration_id,
            operation=request.operation,
            reason=reason,
        )
        if self._audit_log is None:
            return
        from algen_agent_runtime.events.contracts import AuditEvent

        try:
            await self._audit_log.append(
                AuditEvent(
                    action=action,
                    outcome="denied",
                    tenant_id=request.tenant_id or EGRESS_AUDIT_TENANT,
                    actor_id=request.user_id or "",
                    resource_id=f"{request.kind}:{request.registration_id}",
                    metadata=metadata,
                )
            )
        except Exception:
            # The call is refused either way; a failing audit log must not turn it into another
            # error.
            logger.warning("egress_denial_audit_failed", exc_info=True)
