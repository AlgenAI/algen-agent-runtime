from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from algen_agent_runtime.model_services.contracts import (
    ModelServiceHealth,
    ModelServiceManifest,
    ModelServiceRequest,
    ModelServiceResponse,
)
from algen_agent_runtime.security.egress import is_loopback_host
from algen_agent_runtime.security.network import (
    OutboundNetwork,
    create_safe_http_client,
    validate_outbound_url,
)


class HTTPModelService:
    """Experimental: remote model services; not covered by the compatibility promise.

    Remote model adapter with SSRF validation and no provider-specific SDK leakage.

    Its requests do not pass the egress gate. With ``network.mode: offline`` the container's
    ``ModelServiceRegistry`` refuses it unless its endpoints are on a loopback host or ``local``
    is True (a service on infrastructure you control).
    """

    def __init__(
        self,
        manifest: ModelServiceManifest,
        endpoint: str,
        *,
        headers: dict[str, str] | None = None,
        allowed_hosts: tuple[str, ...] = (),
        health_endpoint: str | None = None,
        client: httpx.AsyncClient | None = None,
        outbound: OutboundNetwork | None = None,
        local: bool = False,
    ) -> None:
        self.manifest = manifest
        self.local = local
        self._endpoint = endpoint
        self._headers = dict(headers or {})
        self._allowed_hosts = allowed_hosts
        self._health_endpoint = health_endpoint
        self._client = client
        self._outbound = outbound

    @property
    def is_local(self) -> bool:
        """Whether it is marked ``local`` or its endpoint and health endpoint are on loopback."""
        if self.local:
            return True
        endpoints = (self._endpoint, self._health_endpoint)
        return all(is_loopback_host(urlsplit(url).hostname) for url in endpoints if url)

    async def predict(self, request: ModelServiceRequest) -> ModelServiceResponse:
        await validate_outbound_url(self._endpoint, allowed_hosts=self._allowed_hosts)
        timeout = request.timeout_seconds or self.manifest.timeout_seconds
        if self._client is not None:
            response = await self._client.post(
                self._endpoint,
                headers=self._headers,
                json=request.model_dump(mode="json"),
            )
        else:
            async with create_safe_http_client(
                allowed_hosts=self._allowed_hosts,
                timeout=timeout,
                outbound=self._outbound,
            ) as client:
                response = await client.post(
                    self._endpoint,
                    headers=self._headers,
                    json=request.model_dump(mode="json"),
                )
        response.raise_for_status()
        return ModelServiceResponse.model_validate(response.json())

    async def health(self) -> ModelServiceHealth:
        if self._health_endpoint is None:
            return ModelServiceHealth(
                healthy=True,
                drift_state=self.manifest.drift_state,
                message="No remote health endpoint configured; invocation health is unknown",
            )
        try:
            await validate_outbound_url(self._health_endpoint, allowed_hosts=self._allowed_hosts)
            if self._client is not None:
                response = await self._client.get(self._health_endpoint, headers=self._headers)
            else:
                async with create_safe_http_client(
                    allowed_hosts=self._allowed_hosts,
                    timeout=5.0,
                    outbound=self._outbound,
                ) as client:
                    response = await client.get(self._health_endpoint, headers=self._headers)
            return ModelServiceHealth(
                healthy=response.is_success,
                drift_state=self.manifest.drift_state,
                message=None
                if response.is_success
                else f"health returned HTTP {response.status_code}",
            )
        except Exception as exc:
            return ModelServiceHealth(
                healthy=False,
                drift_state=self.manifest.drift_state,
                message=f"health check failed: {type(exc).__name__}",
            )
