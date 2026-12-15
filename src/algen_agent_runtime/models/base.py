from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from algen_agent_runtime.cache import CacheContext, CacheService
from algen_agent_runtime.context.budget import estimate_request_tokens, prepare_model_request
from algen_agent_runtime.exceptions.errors import (
    BudgetExceededError,
    CapabilityError,
    ConfigurationError,
    EgressDenied,
    GovernanceDeniedError,
    InvalidToolCallError,
    MeterRefusedError,
    ProviderError,
    rejects_credentials,
)
from algen_agent_runtime.models.metering import (
    DEFAULT_RESERVED_OUTPUT_TOKENS,
    MeterCall,
    UsageMeter,
    accepts_estimated,
    require_call_parameter,
)
from algen_agent_runtime.observability.metrics import instrument as metric_instrument
from algen_agent_runtime.observability.safe_logging import runtime_logger
from algen_agent_runtime.security.egress import EgressGuard, EgressRequest
from algen_agent_runtime.types.contracts import (
    ErrorKind,
    ModelCapabilities,
    ModelProfile,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    TokenUsage,
)
from algen_agent_runtime.types.interfaces import ModelProvider

if TYPE_CHECKING:
    from algen_agent_runtime.governance.external import CallGovernor, ModelCallGrant

logger = runtime_logger("algen_agent_runtime.models")


def _narrow_capabilities(
    adapter_caps: ModelCapabilities,
    override: ModelCapabilities | None,
    registration_id: str,
    model: str,
) -> ModelCapabilities:
    """Apply capability narrowing: C_effective = C_adapter ∩ C_configured.

    Configuration may narrow True→False; it must never widen False→True.
    Attempts to widen an unsupported capability are logged and kept False.
    """
    if override is None:
        return adapter_caps
    effective: dict[str, bool] = {}
    for field_name in ModelCapabilities.model_fields:
        adapter_val = bool(getattr(adapter_caps, field_name, False))
        if field_name not in override.model_fields_set:
            effective[field_name] = adapter_val
            continue
        configured_val = bool(getattr(override, field_name, False))
        if configured_val and not adapter_val:
            logger.warning(
                "cannot_widen_unsupported_capability",
                provider=registration_id,
                model=model,
                capability=field_name,
                message=(
                    f"Configured capability {field_name}=True for provider {registration_id!r} "
                    f"ignored because the adapter reports it as unsupported"
                ),
            )
        effective[field_name] = adapter_val and configured_val
    return ModelCapabilities.model_validate(effective)


@dataclass
class ProviderHealth:
    consecutive_failures: int = 0
    opened_at: float | None = None
    latency_ms: float = 0
    # The kind of the last credential rejection (401/403), until a call succeeds again.
    credentials_rejected: ErrorKind | None = None


class SlidingWindowRateLimiter:
    def __init__(self, limit: int, window_seconds: float = 60) -> None:
        self._limit = limit
        self._window = window_seconds
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                while self._timestamps and self._timestamps[0] <= now - self._window:
                    self._timestamps.popleft()
                if len(self._timestamps) < self._limit:
                    self._timestamps.append(now)
                    return
                delay = self._timestamps[0] + self._window - now
            await asyncio.sleep(max(0.001, delay))


_REQUEST_REJECTED_STATUSES = frozenset({400, 422})


async def _close_stream(events: AsyncIterator[ModelStreamEvent] | None) -> None:
    """Close a provider's stream; one without ``aclose`` (a plain iterator) has nothing to end."""
    close = getattr(events, "aclose", None)
    if close is not None:
        await close()


def _provider_host(provider: ModelProvider) -> str | None:
    """The host a provider calls, when it says (``base_url``); None for one that does not."""
    base_url = getattr(provider, "base_url", None)
    if not isinstance(base_url, str) or not base_url:
        return None
    try:
        return urlparse(base_url).hostname
    except ValueError:
        return None


class _GatedEmbeddings:
    """A provider's ``embed``, asked of the router's egress gate first (``embedding_provider``)."""

    def __init__(self, router: ModelRouter, registration_id: str, provider: ModelProvider) -> None:
        self._router = router
        self._registration_id = registration_id
        self._provider = provider

    @property
    def provider_id(self) -> str:
        return self._provider.provider_id

    async def embed(self, texts: Sequence[str], model: str | None = None) -> list[list[float]]:
        await self._router.check_egress(self._registration_id, model, "embed")
        return await self._provider.embed(texts, model)


def _rejects_request(exc: ProviderError) -> bool:
    """Whether ``exc`` rejects the request itself, so another provider would fail the same way."""
    return exc.error_kind == ErrorKind.INVALID_REQUEST and (
        exc.status_code is None or exc.status_code in _REQUEST_REJECTED_STATUSES
    )


class ModelRouter:
    def __init__(
        self,
        circuit_failure_threshold: int = 5,
        circuit_reset_seconds: float = 30,
        cache: CacheService | None = None,
        usage_meter: UsageMeter | None = None,
        reserve_input_margin: float = 1.0,
        *,
        governor: CallGovernor | None = None,
        egress: EgressGuard | None = None,
    ) -> None:
        """``reserve_input_margin`` scales the estimated input tokens the ``usage_meter``
        reserves (``estimate_request_tokens`` assumes four characters a token, and code, JSON
        and non-English text often run under that). It applies only to metered reservations,
        never to context packing or the run's token budget; it must be at least 1.0.

        ``governor`` (a ``CallGovernor``, such as Traccia's) is asked before every provider
        call (``check_model_call``) and told when it ends (``settle_model_call``). A candidate it
        refuses is skipped and the next one asked; when it refuses every candidate, its
        ``GovernanceDeniedError`` is raised.

        ``egress`` asks the deployment's egress gate before every provider call (``generate``,
        ``stream`` and ``embedding_provider``'s ``embed``); a refused candidate is skipped like
        one that does not fit, and when every candidate is refused its ``EgressDenied`` is
        raised. With ``egress.offline`` a provider that is not local cannot be registered.
        """
        if not math.isfinite(reserve_input_margin) or reserve_input_margin < 1.0:
            raise ValueError(
                f"reserve_input_margin must be a finite number >= 1.0, not {reserve_input_margin}"
            )
        self._providers: dict[str, ModelProvider] = {}
        self._profiles: dict[str, ModelProfile] = {}
        self._health: dict[str, ProviderHealth] = {}
        self._limits: dict[str, SlidingWindowRateLimiter] = {}
        # Concurrent calls per registration, when the provider's max_concurrency is set.
        self._slots: dict[str, asyncio.Semaphore] = {}
        self._costs: dict[str, tuple[float, float]] = {}
        self._local: dict[str, bool] = {}
        # WP-02: per-registration capability overrides applied before cache / adapter call.
        self._capability_overrides: dict[str, ModelCapabilities] = {}
        # WP-01: maps registration_id → provider so the adapter's own provider_id is preserved
        # for telemetry / protocol behavior while the router key is the deployment-chosen name.
        self._registration_ids: dict[str, str] = {}  # registration_id → provider.provider_id
        self._threshold = circuit_failure_threshold
        self._reset_seconds = circuit_reset_seconds
        self._cache = cache
        # Reserves before and settles after every provider dispatch; see models/metering.py.
        self._usage_meter = usage_meter
        self._reserve_input_margin = reserve_input_margin
        self._governor = governor
        self._egress = egress
        # The host each registration calls, for the egress gate (None when it does not say).
        self._hosts: dict[str, str | None] = {}
        if usage_meter is not None:
            require_call_parameter(usage_meter)
        # Whether the meter's settle takes ``estimated``, asked once (see _settle_estimate).
        self._meter_takes_estimated = usage_meter is not None and accepts_estimated(usage_meter)
        self._call_counter = metric_instrument("algen_agent_runtime.model.calls")
        self._call_duration = metric_instrument("algen_agent_runtime.model.call.duration")
        self._token_counter = metric_instrument("algen_agent_runtime.model.tokens")
        self._rejection_counter = metric_instrument(
            "algen_agent_runtime.model.provider.credentials_rejected"
        )

    def _observe_call(
        self,
        registration_id: str,
        profile: ModelProfile,
        meter_call: MeterCall | None,
        started: float,
        *,
        usage: TokenUsage | None = None,
        error: BaseException | None = None,
    ) -> None:
        """Record one provider call in the model metrics: never content, never ids."""
        try:
            attributes = {
                "provider": registration_id,
                "model": profile.model or "",
                "purpose": meter_call.purpose if meter_call is not None else "other",
            }
            if error is None:
                outcome, error_kind = "ok", "none"
            elif isinstance(error, ProviderError):
                outcome, error_kind = "error", error.error_kind.value
            elif isinstance(error, (asyncio.CancelledError, GeneratorExit)):
                outcome, error_kind = "cancelled", "cancelled"
            else:
                outcome, error_kind = "error", "unknown"
            self._call_counter.add(1, {**attributes, "outcome": outcome, "error_kind": error_kind})
            self._call_duration.record(
                time.monotonic() - started, {**attributes, "outcome": outcome}
            )
            if usage is not None:
                if usage.input_tokens:
                    self._token_counter.add(
                        usage.input_tokens, {**attributes, "token_type": "input"}
                    )
                if usage.output_tokens:
                    self._token_counter.add(
                        usage.output_tokens, {**attributes, "token_type": "output"}
                    )
        except Exception:
            logger.debug("model_metrics_failed", exc_info=True)
        self._track_credentials(registration_id, error)

    def _track_credentials(self, registration_id: str, error: BaseException | None) -> None:
        """Note when a provider starts rejecting its credentials, and when it accepts them again.

        Each change is logged once (``model_provider_credentials_rejected`` as a warning,
        ``model_provider_credentials_accepted`` as info) and a rejection is counted in
        ``algen_agent_runtime.model.provider.credentials_rejected``, so a host can alert once
        rather than on every failed call. Other errors leave the state as it is.
        """
        health = self._health.get(registration_id)
        if health is None:
            return
        if isinstance(error, ProviderError) and rejects_credentials(error):
            if health.credentials_rejected is None:
                logger.warning(
                    "model_provider_credentials_rejected",
                    provider=registration_id,
                    error_kind=error.error_kind.value,
                    status_code=error.status_code,
                )
                try:
                    self._rejection_counter.add(
                        1, {"provider": registration_id, "error_kind": error.error_kind.value}
                    )
                except Exception:
                    logger.debug("model_metrics_failed", exc_info=True)
            health.credentials_rejected = error.error_kind
        elif error is None and health.credentials_rejected is not None:
            logger.info("model_provider_credentials_accepted", provider=registration_id)
            health.credentials_rejected = None

    def _rejected_everywhere(
        self, profiles: Sequence[ModelProfile], allowlist: frozenset[str]
    ) -> ProviderError | None:
        """A non-retryable error when every allowed candidate's credentials were rejected.

        The router stops trying a provider whose circuit has opened, so without this a revoked
        key would surface as "no healthy model" between probes instead of as what it is.
        """
        kinds: set[ErrorKind] = set()
        names: list[str] = []
        for profile in profiles:
            if profile.provider is None or profile.model is None:
                continue
            if allowlist and f"{profile.provider}/{profile.model}" not in allowlist:
                continue
            health = self._health.get(profile.provider)
            if health is None or health.credentials_rejected is None:
                return None
            kinds.add(health.credentials_rejected)
            if profile.provider not in names:
                names.append(profile.provider)
        if not names:
            return None
        kind = kinds.pop() if len(kinds) == 1 else ErrorKind.AUTHENTICATION
        return ProviderError(
            "model provider credentials were rejected: " + ", ".join(names), kind, False
        )

    async def _capabilities(
        self,
        registration_id: str,
        provider: ModelProvider,
        model: str,
    ) -> ModelCapabilities:
        override = self._capability_overrides.get(registration_id)
        override_payload = (
            override.model_dump(mode="json", exclude_unset=True) if override is not None else None
        )

        if self._cache is None:
            raw_caps = await provider.capabilities(model)
            return _narrow_capabilities(raw_caps, override, registration_id, model)

        # WP-01 & WP-02: key capability cache by registration_id and capability override policy
        async def discover() -> dict[str, object]:
            value = await provider.capabilities(model)
            return value.model_dump(mode="json")

        value, _ = await self._cache.get_or_set_json(
            "model_capabilities",
            "model.capabilities",
            {
                "provider": registration_id,
                "model": model,
                "override": override_payload,
            },
            CacheContext(),
            discover,
            tags=(f"provider:{registration_id}",),
        )
        raw_caps = ModelCapabilities.model_validate(value)
        return _narrow_capabilities(raw_caps, override, registration_id, model)

    def register_provider(
        self,
        provider: ModelProvider,
        requests_per_minute: int = 600,
        cost_per_1k_input: float = 0,
        cost_per_1k_output: float = 0,
        is_local: bool = False,
        *,
        registration_id: str | None = None,
        capability_override: ModelCapabilities | None = None,
        max_concurrency: int | None = None,
    ) -> None:
        """Register a provider instance.

        ``registration_id`` sets the key used for routing, health tracking, rate
        limiting, and cost accounting. It defaults to ``provider.provider_id`` for
        backward compatibility.  Pass an explicit value (typically the YAML
        configuration key) when registering multiple instances of the same
        provider type so they remain independently addressable.

        Registering the same ``registration_id`` twice raises ``ValueError``.

        ``capability_override`` pins the effective capabilities returned for every
        model served by this registration, applying the configured narrowing policy
        (WP-02). When *None*, the adapter's ``capabilities()`` method is called
        normally.

        ``max_concurrency`` caps the calls in flight on this registration (plain calls and open
        streams); further calls wait for a slot. ``None`` sets no cap.
        """
        rid = registration_id if registration_id is not None else provider.provider_id
        if rid in self._providers:
            raise ValueError(
                f"provider {rid!r} is already registered; use a unique registration_id "
                "for multiple instances of the same adapter type"
            )
        if self._egress is not None and self._egress.offline and not is_local:
            raise ConfigurationError(
                f"network.mode is offline: model provider {rid!r} is not local; use a local "
                "provider (ollama, local_transformers, or one marked local: true) or set "
                "network.mode: online"
            )
        self._providers[rid] = provider
        self._health[rid] = ProviderHealth()
        self._limits[rid] = SlidingWindowRateLimiter(requests_per_minute)
        if max_concurrency is not None:
            if max_concurrency < 1:
                raise ValueError("max_concurrency must be at least 1")
            self._slots[rid] = asyncio.Semaphore(max_concurrency)
        self._costs[rid] = (cost_per_1k_input, cost_per_1k_output)
        self._local[rid] = is_local
        self._hosts[rid] = _provider_host(provider)
        self._registration_ids[rid] = provider.provider_id
        if capability_override is not None:
            self._capability_overrides[rid] = capability_override

    def register_profile(self, profile: ModelProfile) -> None:
        self._profiles[profile.name] = profile

    def provider(self, provider_id: str) -> ModelProvider:
        try:
            return self._providers[provider_id]
        except KeyError as exc:
            raise CapabilityError(f"provider {provider_id!r} is not registered") from exc

    def embedding_provider(self, provider_id: str) -> _GatedEmbeddings:
        """The registered provider ``provider_id`` for embeddings: its ``embed`` asks the
        egress gate first. Learned memory and retrieval embed through it; ``provider`` returns
        the adapter itself, whose calls the gate does not see."""
        return _GatedEmbeddings(self, provider_id, self.provider(provider_id))

    async def check_egress(
        self,
        registration_id: str,
        model: str | None,
        operation: str,
        meter_call: MeterCall | None = None,
    ) -> None:
        """Ask the egress gate whether ``registration_id`` may be called; raise ``EgressDenied``
        when it may not. Without a gate every call is allowed."""
        if self._egress is None:
            return
        await self._egress.check(
            EgressRequest(
                kind="model",
                registration_id=registration_id,
                operation=operation,
                host=self._hosts.get(registration_id),
                local=self._local.get(registration_id, False),
                model=model or None,
                tenant_id=meter_call.tenant_id if meter_call is not None else None,
                user_id=meter_call.user_id if meter_call is not None else None,
                run_id=meter_call.run_id if meter_call is not None else None,
                purpose=meter_call.purpose if meter_call is not None else None,
            )
        )

    def _registration_id_for(self, provider: ModelProvider) -> str:
        """Return the registration key for a provider that has already been registered."""
        # _providers is keyed by registration_id, so a reverse lookup is needed.
        # Build it lazily from the existing dict: this is O(n) but n is tiny.
        for rid, p in self._providers.items():
            if p is provider:
                return rid
        # Fallback (should never occur for a registered provider).
        return provider.provider_id

    async def candidates(
        self, profiles: Sequence[ModelProfile], allowlist: frozenset[str] = frozenset()
    ) -> tuple[tuple[ModelProvider, ModelProfile], ...]:
        ranked: list[tuple[float, ModelProvider, ModelProfile]] = []
        now = time.monotonic()
        # "ordered" describes the whole list, so the first (default) profile decides it. Settings
        # reject mixed lists; an "ordered" fallback behind a scored default is scored as balanced.
        ordered = bool(profiles) and profiles[0].routing_preference == "ordered"
        for position, profile in enumerate(profiles):
            if profile.provider is None or profile.model is None:
                continue
            identity = f"{profile.provider}/{profile.model}"
            if allowlist and identity not in allowlist:
                continue
            # profile.provider is the registration_id (YAML key).
            rid = profile.provider
            provider = self._providers.get(rid)
            if provider is None:
                continue
            health = self._health[rid]
            if health.opened_at and now - health.opened_at < self._reset_seconds:
                continue
            if profile.max_latency_ms is not None and health.latency_ms > profile.max_latency_ms:
                continue
            capabilities = await self._capabilities(rid, provider, profile.model)
            if not all(
                bool(getattr(capabilities, item, False)) for item in profile.required_capabilities
            ):
                continue
            input_cost, output_cost = self._costs[rid]
            average_cost = (input_cost + output_cost) / 2
            if (
                profile.max_cost_per_1k_tokens is not None
                and average_cost > profile.max_cost_per_1k_tokens
            ):
                continue
            locality = self._local[rid]
            preference_score = 0
            if profile.routing_preference == "local_first":
                preference_score = 10_000 if locality else 0
            elif profile.routing_preference == "cloud_first":
                preference_score = 10_000 if not locality else 0
            if ordered:
                # Declaration order wins (primary, then fallbacks); health, capability, latency
                # and cost filters above still remove candidates.
                score = -float(position)
            else:
                score = (
                    profile.quality_tier * 1000
                    + preference_score
                    - health.latency_ms
                    - average_cost
                )
            ranked.append((score, provider, profile))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return tuple((provider, profile) for _, provider, profile in ranked)

    async def generate(
        self,
        request: ModelRequest,
        profiles: Sequence[ModelProfile],
        allowlist: frozenset[str] = frozenset(),
        *,
        meter_call: MeterCall | None = None,
    ) -> ModelResponse:
        """Dispatch to the best candidate, falling back to the next on a provider error.

        Authentication and authorization failures, rate limits, timeouts, unavailability and
        errors only one provider raises (such as a 404 for a model it does not serve) fall back.
        A request rejected as invalid (HTTP 400/422 ``invalid_request``) is raised as is, since
        every candidate would reject it.

        ``meter_call`` is the run context the usage meter receives; the router fills in
        ``provider``, ``model`` and ``streaming`` for each candidate it tries.
        """
        candidates = await self.candidates(profiles, allowlist)
        if not candidates:
            rejected = self._rejected_everywhere(profiles, allowlist)
            if rejected is not None:
                raise rejected
            raise CapabilityError("no healthy allowed model satisfies required capabilities")
        errors: list[str] = []
        failures: list[ProviderError] = []
        denials: list[GovernanceDeniedError | EgressDenied] = []
        for provider, profile in candidates:
            # profile.provider is the registration_id.
            rid = profile.provider or self._registration_id_for(provider)
            try:
                candidate_request = prepare_model_request(request, profile)
            except BudgetExceededError:
                errors.append(f"{rid}/{profile.model}: configured context budget exceeded")
                continue
            try:
                candidate_request, grant = await self._govern(
                    candidate_request, meter_call, rid, profile, allowlist, streaming=False
                )
            except GovernanceDeniedError as exc:
                # Nothing was sent; the next candidate is asked about on its own.
                errors.append(f"{rid}: refused by governance ({exc.code})")
                denials.append(exc)
                continue
            granted_model = candidate_request.model or profile.model or ""
            try:
                # Asked about the model governance granted, which is the one dispatched.
                await self.check_egress(rid, granted_model or None, "generate", meter_call)
            except EgressDenied as exc:
                # Nothing was sent: release governance's grant, then try the next candidate.
                await self._settle_governed(grant, granted_model, None)
                errors.append(f"{rid}: egress refused ({exc.code})")
                denials.append(exc)
                continue
            await self._limits[rid].acquire()
            # A refusal is not a ProviderError: it skips the fallbacks below and leaves health
            # untouched.
            try:
                ticket = await self._reserve(
                    candidate_request, meter_call, rid, profile, streaming=False
                )
            except BaseException:
                await self._settle_governed(grant, granted_model, None)
                raise
            started = time.monotonic()
            try:
                try:
                    slot = self._slots.get(rid)
                    if slot is None:
                        response = await self._dispatch(provider, candidate_request, ticket)
                    else:
                        async with slot:
                            response = await self._dispatch(provider, candidate_request, ticket)
                except BaseException as exc:
                    self._observe_call(rid, profile, meter_call, started, error=exc)
                    await self._settle_governed(grant, granted_model, None)
                    raise
                self._observe_call(rid, profile, meter_call, started, usage=response.usage)
                health = self._health[rid]
                health.consecutive_failures = 0
                health.opened_at = None
                health.latency_ms = (time.monotonic() - started) * 1000
                input_cost, output_cost = self._costs[rid]
                estimated_cost = (
                    response.usage.input_tokens * input_cost
                    + response.usage.output_tokens * output_cost
                ) / 1000
                priced = response.model_copy(
                    update={
                        "usage": response.usage.model_copy(
                            update={"estimated_cost_usd": estimated_cost}
                        )
                    }
                )
                await self._settle_governed(grant, priced.model or granted_model, priced.usage)
                if self._usage_meter is not None:
                    await self._usage_meter.settle(ticket, priced.usage)
                return priced
            except ProviderError as exc:
                if _rejects_request(exc):
                    # Every provider would reject this request the same way, so falling back
                    # would only hide the error behind another model's answer. The request is at
                    # fault, not the provider, so its health is untouched. The reservation was
                    # released by _dispatch.
                    raise
                errors.append(f"{rid}: {exc}")
                failures.append(exc)
                if isinstance(exc, InvalidToolCallError):
                    # The provider answered; its model wrote a bad tool call. Health is untouched.
                    continue
                health = self._health[rid]
                health.consecutive_failures += 1
                if health.consecutive_failures >= self._threshold:
                    health.opened_at = time.monotonic()
        if not failures and denials:
            raise denials[-1]
        if not failures:
            raise BudgetExceededError("no model candidate fits the configured context budget")
        kinds = {failure.error_kind for failure in failures}
        kind = failures[-1].error_kind if len(kinds) == 1 else ErrorKind.UNKNOWN
        retryable = bool(failures) and all(failure.retryable for failure in failures)
        if all(isinstance(failure, InvalidToolCallError) for failure in failures):
            # Kept as is, so the runtime can record the invalid call and retry the model.
            raise failures[-1]
        raise ProviderError("all model candidates failed: " + "; ".join(errors), kind, retryable)

    def providers(self) -> tuple[ModelProvider, ...]:
        return tuple(self._providers[key] for key in sorted(self._providers))

    def registration_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    async def supports_streaming(
        self, profiles: Sequence[ModelProfile], allowlist: frozenset[str] = frozenset()
    ) -> bool:
        """Whether every candidate ``stream`` could pick for these profiles can stream.

        ``stream`` never falls back to ``generate``, so a caller that streams only when it can
        (such as a conversation turn) asks this first and otherwise generates.
        """
        candidates = await self.candidates(profiles, allowlist)
        if not candidates:
            return False
        for provider, profile in candidates:
            rid = profile.provider or self._registration_id_for(provider)
            capabilities = await self._capabilities(rid, provider, profile.model or "")
            if not capabilities.streaming:
                return False
        return True

    async def stream(
        self,
        request: ModelRequest,
        profiles: Sequence[ModelProfile],
        allowlist: frozenset[str] = frozenset(),
        *,
        meter_call: MeterCall | None = None,
    ) -> AsyncGenerator[ModelStreamEvent, None]:
        """Stream from the first candidate that fits; see ``generate`` for ``meter_call``.

        A candidate that fails before it delivers its first event (rate limited, overloaded,
        unreachable) counts against its health like a failed ``generate`` and the next candidate
        is tried. Once an event has reached the caller the stream is never replayed: a later
        failure is raised as is.
        """
        candidates = await self.candidates(profiles, allowlist)
        if not candidates:
            rejected = self._rejected_everywhere(profiles, allowlist)
            if rejected is not None:
                raise rejected
            raise CapabilityError("no healthy allowed streaming model is available")
        errors: list[str] = []
        failures: list[ProviderError] = []
        denials: list[GovernanceDeniedError | EgressDenied] = []
        fitted = False
        for provider, profile in candidates:
            try:
                candidate_request = prepare_model_request(request, profile)
            except BudgetExceededError:
                continue
            fitted = True
            rid = profile.provider or self._registration_id_for(provider)
            capabilities = await self._capabilities(rid, provider, profile.model or "")
            if not capabilities.streaming:
                if failures or denials:
                    continue
                raise CapabilityError(f"{rid}/{profile.model} does not support streaming")
            try:
                candidate_request, grant = await self._govern(
                    candidate_request, meter_call, rid, profile, allowlist, streaming=True
                )
            except GovernanceDeniedError as exc:
                # Nothing was sent; the next candidate is asked about on its own.
                errors.append(f"{rid}: refused by governance ({exc.code})")
                denials.append(exc)
                continue
            granted_model = candidate_request.model or profile.model or ""
            try:
                # Asked about the model governance granted, which is the one dispatched.
                await self.check_egress(rid, granted_model or None, "stream", meter_call)
            except EgressDenied as exc:
                # Nothing was sent: release governance's grant, then try the next candidate.
                await self._settle_governed(grant, granted_model, None)
                errors.append(f"{rid}: egress refused ({exc.code})")
                denials.append(exc)
                continue
            await self._limits[rid].acquire()
            try:
                ticket = await self._reserve(
                    candidate_request, meter_call, rid, profile, streaming=True
                )
            except BaseException:
                await self._settle_governed(grant, granted_model, None)
                raise
            settled = False
            delivered = False
            streamed_chars = 0
            started = time.monotonic()
            usage: TokenUsage | None = None
            observed = False
            provider_events: AsyncIterator[ModelStreamEvent] | None = None
            slot = self._slots.get(rid)
            if slot is not None:
                await slot.acquire()
            try:
                provider_events = provider.stream(
                    candidate_request.model_copy(update={"stream": True})
                )
                async for event in provider_events:
                    if event.response:
                        input_cost, output_cost = self._costs[rid]
                        usage = event.response.usage
                        estimated_cost = (
                            usage.input_tokens * input_cost + usage.output_tokens * output_cost
                        ) / 1000
                        event = event.model_copy(
                            update={
                                "response": event.response.model_copy(
                                    update={
                                        "usage": usage.model_copy(
                                            update={"estimated_cost_usd": estimated_cost}
                                        )
                                    }
                                )
                            }
                        )
                        assert event.response is not None
                        usage = event.response.usage
                        if self._usage_meter is not None and not settled:
                            await self._usage_meter.settle(ticket, event.response.usage)
                            settled = True
                    elif event.delta:
                        streamed_chars += len(event.delta)
                    elif event.tool_call is not None:
                        streamed_chars += len(event.tool_call.model_dump_json())
                    delivered = True
                    yield event
                observed = True
                self._observe_call(rid, profile, meter_call, started, usage=usage)
                health = self._health[rid]
                health.consecutive_failures = 0
                health.opened_at = None
                health.latency_ms = (time.monotonic() - started) * 1000
                return
            except BaseException as exc:
                if not observed:
                    observed = True
                    self._observe_call(rid, profile, meter_call, started, error=exc)
                if not isinstance(exc, ProviderError):
                    raise
                if _rejects_request(exc):
                    # Every provider would reject this request the same way (see ``generate``).
                    raise
                if not isinstance(exc, InvalidToolCallError):
                    # A bad tool call is the model's, not the provider's: health is untouched.
                    health = self._health[rid]
                    health.consecutive_failures += 1
                    if health.consecutive_failures >= self._threshold:
                        health.opened_at = time.monotonic()
                if delivered:
                    raise
                errors.append(f"{rid}: {exc}")
                failures.append(exc)
            finally:
                # Close the provider's stream on every exit (cancellation, an error, a consumer
                # that stops early), so its HTTP request ends here and now, not whenever the
                # garbage collector finalizes the generator.
                await _close_stream(provider_events)
                if slot is not None:
                    slot.release()
                # An error, cancellation or a consumer that stops early ends the stream unsettled.
                # Once output reached the caller the provider bills it, so the call is charged
                # an estimate; only a call that delivered nothing is released.
                if self._usage_meter is not None and not settled:
                    if delivered:
                        await self._settle_estimate(ticket, rid, candidate_request, streamed_chars)
                    else:
                        await self._usage_meter.release(ticket)
                # The governor likewise: the reported usage, an estimate of what was delivered,
                # or a release when nothing was.
                if grant is not None:
                    if usage is not None:
                        governed_usage: TokenUsage | None = usage
                    elif delivered:
                        governed_usage = TokenUsage(
                            input_tokens=estimate_request_tokens(candidate_request),
                            output_tokens=(streamed_chars + 3) // 4,
                        )
                    else:
                        governed_usage = None
                    await self._settle_governed(grant, granted_model, governed_usage)
        if not fitted:
            raise BudgetExceededError(
                "no streaming model candidate fits the configured context budget"
            )
        if not failures and denials:
            raise denials[-1]
        if len(failures) == 1 or all(isinstance(f, InvalidToolCallError) for f in failures):
            # Kept as is, so the runtime classifies (and, for a bad tool call, retries) it as before.
            raise failures[-1]
        kinds = {failure.error_kind for failure in failures}
        kind = failures[-1].error_kind if len(kinds) == 1 else ErrorKind.UNKNOWN
        retryable = bool(failures) and all(failure.retryable for failure in failures)
        raise ProviderError("all model candidates failed: " + "; ".join(errors), kind, retryable)

    async def _settle_estimate(
        self, ticket: object, registration_id: str, request: ModelRequest, streamed_chars: int
    ) -> None:
        """Charge a stream that ended before the provider reported usage: the request's input
        estimate and about four characters per output token of what streamed. A meter whose
        ``settle`` takes ``estimated`` is told so."""
        assert self._usage_meter is not None
        input_tokens = estimate_request_tokens(request)
        output_tokens = (streamed_chars + 3) // 4
        input_cost, output_cost = self._costs.get(registration_id, (0.0, 0.0))
        usage = TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=(input_tokens * input_cost + output_tokens * output_cost) / 1000,
        )
        logger.info(
            "model_stream_settled_with_estimate",
            provider=registration_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        if self._meter_takes_estimated:
            await self._usage_meter.settle(ticket, usage, estimated=True)  # type: ignore[call-arg]
        else:
            await self._usage_meter.settle(ticket, usage)

    async def _govern(
        self,
        request: ModelRequest,
        meter_call: MeterCall | None,
        registration_id: str,
        profile: ModelProfile,
        allowlist: frozenset[str],
        *,
        streaming: bool,
    ) -> tuple[ModelRequest, ModelCallGrant | None]:
        """Ask the governor about one candidate call; the request it may be sent as, reshaped
        to another model or a lower output cap, and the grant to settle afterwards."""
        if self._governor is None:
            return request, None
        from algen_agent_runtime.governance.external import GovernedModelCall

        model = request.model or profile.model or ""
        call = meter_call or MeterCall(purpose="other")
        grant = await self._governor.check_model_call(
            GovernedModelCall(
                registration_id=registration_id,
                vendor=self._registration_ids.get(registration_id, registration_id),
                model=model,
                input_tokens=estimate_request_tokens(request),
                max_output_tokens=request.max_output_tokens,
                streaming=streaming,
                purpose=call.purpose,
                tenant_id=call.tenant_id,
                user_id=call.user_id,
                run_id=call.run_id,
            )
        )
        if grant is None:
            return request, None
        update: dict[str, object] = {}
        if grant.model and grant.model != model:
            if allowlist and f"{registration_id}/{grant.model}" not in allowlist:
                # Never sent to a model the agent may not use: refused instead.
                await self._settle_governed(grant, model, None)
                raise GovernanceDeniedError(
                    "governance.reshape_refused",
                    f"the governor asked to call {registration_id}/{grant.model} instead of "
                    f"{model}, which the agent's model_allowlist does not allow",
                )
            update["model"] = grant.model
        cap = grant.max_output_tokens
        if (
            cap is not None
            and cap > 0
            and (request.max_output_tokens is None or cap < request.max_output_tokens)
        ):
            update["max_output_tokens"] = cap
        if update:
            logger.info(
                "model_call_reshaped_by_governor",
                provider=registration_id,
                model=model,
                to_model=update.get("model", model),
                max_output_tokens=update.get("max_output_tokens"),
            )
            request = request.model_copy(update=update)
        return request, grant

    async def _settle_governed(
        self, grant: ModelCallGrant | None, model: str, usage: TokenUsage | None
    ) -> None:
        """Tell the governor a granted call has ended: with its usage, or released (None)."""
        if self._governor is None or grant is None:
            return
        try:
            if usage is None:
                await self._governor.settle_model_call(grant, model=model)
            else:
                await self._governor.settle_model_call(
                    grant,
                    model=model,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cost_usd=usage.estimated_cost_usd or None,
                )
        except Exception:
            logger.warning("model_call_settle_failed", model=model, exc_info=True)

    async def _reserve(
        self,
        request: ModelRequest,
        meter_call: MeterCall | None,
        registration_id: str,
        profile: ModelProfile,
        *,
        streaming: bool,
    ) -> object:
        """Reserve a call's most cost with the meter, or nothing without one."""
        if self._usage_meter is None:
            return None
        model = request.model or profile.model or ""
        max_input_tokens = math.ceil(estimate_request_tokens(request) * self._reserve_input_margin)
        max_output_tokens = request.max_output_tokens or DEFAULT_RESERVED_OUTPUT_TOKENS
        try:
            call = replace(
                meter_call if meter_call is not None else MeterCall(purpose="other"),
                provider=registration_id,
                model=model,
                streaming=streaming,
            )
            return await self._usage_meter.reserve(
                max_input_tokens=max_input_tokens,
                max_output_tokens=max_output_tokens,
                call=call,
            )
        except MeterRefusedError as exc:
            # Name the refused candidate for the run's budget.refused event and audit.
            exc.provider = registration_id
            exc.model = model
            raise

    async def _dispatch(
        self, provider: ModelProvider, request: ModelRequest, ticket: object
    ) -> ModelResponse:
        if self._usage_meter is None:
            return await provider.generate(request)
        try:
            return await provider.generate(request)
        except BaseException:
            await self._usage_meter.release(ticket)
            raise
