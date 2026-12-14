"""``providers.<name>.local`` marks a provider as local for ``local_first`` routing.

Only the ``ollama`` and ``local_transformers`` types counted as local, so a local server behind
``openai_compatible`` (llama.cpp, vLLM, LM Studio) was ranked as a cloud provider. ``local: true``
or ``false`` overrides the type's default; unset keeps it.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from algen_agent_runtime.config.settings import AppSettings, ProviderSettings
from algen_agent_runtime.orchestration.container import build_container
from algen_agent_runtime.types.contracts import ModelProfile


def _locality(**providers: dict[str, Any]) -> dict[str, bool]:
    settings = AppSettings.model_validate({"providers": providers})
    container = build_container(settings)
    try:
        return dict(container.runtime.router._local)
    finally:
        container.close()


def _compatible(**extra: Any) -> dict[str, Any]:
    return {
        "type": "openai_compatible",
        "base_url": "http://127.0.0.1:8080/v1",
        "default_model": "m",
        **extra,
    }


def test_type_defaults_without_the_field() -> None:
    # mock makes no network call, so it is local (network.mode: offline allows it); hosted
    # types stay cloud.
    assert _locality(
        compatible=_compatible(),
        ollama={"type": "ollama", "default_model": "llama3"},
        mock={"type": "mock", "default_model": "m"},
    ) == {"compatible": False, "ollama": True, "mock": True}


def test_an_explicit_value_overrides_the_type_default() -> None:
    assert _locality(
        llamacpp=_compatible(local=True),
        ollama={"type": "ollama", "default_model": "llama3", "local": False},
    ) == {"llamacpp": True, "ollama": False}


async def test_local_first_ranks_a_compatible_server_marked_local_first() -> None:
    settings = AppSettings.model_validate(
        {
            "providers": {
                # Declared first and cheaper, so only locality can put the local one ahead.
                "cloud": _compatible(base_url="https://gateway.example/v1"),
                "vllm": _compatible(local=True, cost_per_1k_input=1, cost_per_1k_output=1),
            }
        }
    )
    container = build_container(settings)
    try:
        router = container.runtime.router

        async def ranked(preference: Any) -> list[str | None]:
            profiles = tuple(
                ModelProfile(name=name, provider=name, model="m", routing_preference=preference)
                for name in ("cloud", "vllm")
            )
            return [profile.provider for _, profile in await router.candidates(profiles)]

        assert await ranked("local_first") == ["vllm", "cloud"]
        assert await ranked("cloud_first") == ["cloud", "vllm"]
        # Without a locality preference the cheaper cloud provider still ranks first.
        assert await ranked("balanced") == ["cloud", "vllm"]
    finally:
        container.close()


def test_the_field_is_optional_and_typed() -> None:
    assert ProviderSettings(type="openai_compatible", default_model="m").local is None
    assert ProviderSettings(type="openai_compatible", default_model="m", local=True).local is True
    with pytest.raises(ValidationError):
        ProviderSettings.model_validate(
            {"type": "openai_compatible", "default_model": "m", "local": "sometimes"}
        )
