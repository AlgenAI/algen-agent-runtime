# Provider extension guide

Implement the `ModelProvider` protocol without returning SDK objects:

- `provider_id`
- `capabilities(model)`
- `generate(ModelRequest) -> ModelResponse`
- `stream(ModelRequest) -> AsyncIterator[ModelStreamEvent]`
- `embed(texts, model)`
- `health()`

Translate provider errors to `ProviderError` with an `ErrorKind` and a correct `retryable` flag. Put provider-only inputs in `ModelRequest.extensions`; never add them to orchestration contracts. Raw metadata is returned only when `raw_response_enabled` is true. Register the adapter with `ModelRouter.register_provider`; orchestration requires no edit.

OpenAI-compatible providers can reuse `OpenAICompatibleProvider`. Native protocols should implement the interface directly or override payload/response/stream conversion. Capability declarations must be conservative and should be covered by contract tests. A
built-in adapter is also listed in the live provider contract suite (`tests/live`), which checks
every capability it claims against the vendor's API before each release (see
[provider compatibility](provider-compatibility.md#live-provider-contracts)).

OpenAI and Azure OpenAI strict structured outputs are normalized at the provider boundary. Runtime
requires every object property on the wire, forbids additional properties, removes defaults and
constraints unsupported by the provider subset, and converts `const` to a single-value enum. The
original application schema is retained for Runtime's full post-response validation; provider wire
compatibility never weakens the application contract.

`MistralProvider` is an example of a dedicated compatible adapter: it reuses normalized chat, tool, streaming, structured-output, and embedding handling while translating Mistral-specific multimodal image blocks. Configure it with `type: mistral` and an `env://MISTRAL_API_KEY` secret reference. Capability declarations can be narrowed in YAML for the selected Mistral model.

Secrets are references (`env://NAME`) resolved immediately before a request. Never accept or log literal secret configuration.

## Provider types

`type:` on a `providers:` entry takes one of these (`SUPPORTED_PROVIDER_TYPES` in
`orchestration/container.py`):

| `type` | Default secret (`api_key` unset) | Endpoint | `base_url` |
| --- | --- | --- | --- |
| `openai` | `env://OPENAI_API_KEY` | `https://api.openai.com/v1` | optional; another host needs `api_key` (0.2.0b5; ignored before) |
| `azure_openai` | `env://AZURE_OPENAI_API_KEY` | your resource endpoint; `default_model` is the deployment name, `api_version` defaults to `2024-10-21`; `embedding_deployment` names the embeddings deployment (0.2.0b5, see [Azure OpenAI notes](provider-compatibility.md#azure-openai-notes)) | required (the container refuses to build without it since 0.2.0b5) |
| `anthropic` | `env://ANTHROPIC_API_KEY` | `https://api.anthropic.com/v1` (Messages API) | optional; another host needs `api_key` (0.2.0b5; ignored before) |
| `deepseek` | `env://DEEPSEEK_API_KEY` | `https://api.deepseek.com/v1` | optional; another host needs `api_key` (0.2.0b5; ignored before) |
| `mistral` | `env://MISTRAL_API_KEY` | `https://api.mistral.ai/v1` | optional; another host needs `api_key` (0.2.0b4) |
| `gemini`, `xai`, `groq` | `env://GEMINI_API_KEY`, `env://XAI_API_KEY`, `env://GROQ_API_KEY` | the vendor's OpenAI-compatible endpoint | optional; another host needs `api_key` (0.2.0b4) |
| `huggingface_inference` | `env://HF_TOKEN` | `https://router.huggingface.co/v1` | optional; another host needs `api_key` (0.2.0b5; ignored before) |
| `ollama` | none | `http://127.0.0.1:11434/v1` | optional |
| `openai_compatible` | none (set `api_key` if the server needs one) | `base_url`, default `http://127.0.0.1:8001/v1` | the endpoint |
| `local_transformers` | none | in process (`transformers` extra) | not used |
| `mock` | none | deterministic, in process | not used |

Before 0.2.0b5, `openai`, `anthropic`, `deepseek` and `huggingface_inference` ignored
`base_url` and called the vendor's endpoint, so a configuration that named a gateway still sent
its requests (and the default key) to the vendor. They now call the configured `base_url`, under
the same key rule as the hosted vendors below. "Not used" means the setting has no effect. Capabilities per type are in
[provider compatibility](provider-compatibility.md).

## Hosted OpenAI-compatible vendors

`gemini`, `xai` and `groq` are first-class types: the vendor base URL and default secret are built in,
and `base_url`, `capabilities` and `stream_usage` can still be set.

```yaml
providers:
  gemini: {type: gemini, default_model: gemini-flash-latest}        # env://GEMINI_API_KEY
  groq: {type: groq, default_model: openai/gpt-oss-120b}            # env://GROQ_API_KEY
  xai: {type: xai, default_model: grok-4}                           # env://XAI_API_KEY
```

The default secret is sent only to the vendor's own endpoint. Since 0.2.0b4, a `gemini`, `xai`,
`groq` or `mistral` provider (since 0.2.0b5 also `openai`, `anthropic`, `deepseek` and
`huggingface_inference`) whose `base_url` points anywhere else (a gateway, a proxy, a
compatible server) needs an explicit `api_key`; without one the container refuses to build
(`ConfigurationError`, "set api_key explicitly") instead of sending, say, `env://GEMINI_API_KEY`
to a host the configuration names. **Upgrade:** add `api_key: env://<THAT_HOST_KEY>` (it may be
the same variable as before, written out) to each such provider.

## When the router falls back

A model call that fails moves on to the next candidate (by rank, or by declaration order with
`ordered`) when the failure is specific to that provider: authentication or authorization errors,
rate limits, timeouts (including HTTP 408), 5xx and transport failures, an invalid response, or an
HTTP error such as 404 for a model the provider does not serve. A request the provider rejects as
invalid (HTTP 400 or 422, `invalid_request`) is raised without trying other models, since they
would reject it too, and it does not count against the provider's circuit breaker. A streamed call
falls back only before it starts, and only when the request does not fit a candidate's context
budget.

The kind follows the HTTP status the same way for plain and streamed calls (401 `authentication`,
403 `authorization`, 400/404/422 `invalid_request`, 429 `rate_limit`, 5xx `unavailable`), and
the error text keeps the provider's message with the key it was sent masked. Before 0.2.0b5 a
streamed Anthropic call reported every status other than 429 as `unavailable` without the text,
so a wrong key or an unknown model fell back to the next candidate. Gemini answers a wrong key
with HTTP 400 `API_KEY_INVALID`; it is an `authentication` error (with `status_code` 400) since
0.2.0b5, not an `invalid_request`.

An error a provider reports inside a stream after HTTP 200 (an Anthropic `error` event such as
`overloaded_error`, an OpenAI-style `{"error": ...}` chunk) fails the stream with a
`ProviderError` since 0.2.0b5; before, the stream ended as `completed` with the text so far. An
overloaded or server error is a retryable `unavailable`, a rate limit a retryable `rate_limit`,
an invalid request a non-retryable `invalid_request`; its `status_code` is None. Once text has
reached the caller the router raises it as is and never falls back, so another model's answer is
not appended to the partial one; a run then withdraws the streamed text
(`model.delta.retracted`, reason `model_error`) and, when the error is retryable, retries the
step within its `retry_policy`.

`embed` fails the same way as a chat call since 0.2.0b5: an HTTP error by its status, a call
slower than the provider's `embed_timeout_seconds` (60 by default) as a retryable `timeout`, a
refused or dropped connection as a retryable `unavailable`, a body without vectors as
`invalid_response`. Before, it had no timeout and let httpx errors escape.

## Ordered fallback

By default (`routing_preference: balanced`) candidates are ranked by `quality_tier`, observed
latency and cost, so a consistently faster fallback can be chosen ahead of the default model. Set
`routing_preference: ordered` on the default model and every fallback to try them strictly in
declaration order; providers with an open circuit breaker, missing capabilities or exceeded
latency/cost limits are still skipped. `ordered` describes the whole list, so configuration that sets
it on only some of an agent's profiles is rejected at load time. When profiles are built in code, the
first (default) profile decides the mode.

```yaml
default_model: {name: primary, provider: gemini, model: gemini-flash-latest, routing_preference: ordered}
fallback_models:
  - {name: fast, provider: groq, model: openai/gpt-oss-120b, routing_preference: ordered}
```

## Local and cloud providers

`routing_preference: local_first` adds 10,000 to a local provider's score and `cloud_first` to
every other provider's (`ModelRouter.candidates` in `models/base.py`). That is more than
`quality_tier` can add (at most 5,000), so the preferred group ranks first unless its observed
latency is seconds worse; quality tier, latency and cost order providers within a group. A provider is local when its entry sets `local: true`. Without `local`, only the `ollama`
and `local_transformers` types are local (`_LOCAL_PROVIDER_TYPES` in
`orchestration/container.py`), so a local server behind `openai_compatible` (llama.cpp, vLLM,
LM Studio) counts as cloud until you mark it. `local: false` makes an `ollama` entry that points
at a remote host count as cloud. The flag only changes ranking: it does not change where requests
go or which credentials are sent. Not available in 0.2.0b5 and earlier.

```yaml
providers:
  vllm: {type: openai_compatible, base_url: http://127.0.0.1:8000/v1, default_model: qwen3-8b, local: true}
  anthropic: {type: anthropic, default_model: claude-sonnet-5-5}
agents:
  - name: support-assistant
    default_model: {name: local, provider: vllm, model: qwen3-8b, routing_preference: local_first}
    fallback_models:
      - {name: cloud, provider: anthropic, model: claude-sonnet-5-5, routing_preference: local_first}
```

## One-off model calls

A host that needs a model outside an agent run (a conversation title, a summary for a list, a
classification) calls the router the Runtime already built, not a provider:

```python
from algen_agent_runtime.models.metering import MeterCall
from algen_agent_runtime.types.contracts import Message, ModelRequest, Role

agent = container.agents.get("support-assistant")  # reuse an agent's models, or build profiles
response = await container.runtime.router.generate(
    ModelRequest(messages=(Message.text(Role.USER, prompt),), max_output_tokens=200),
    (agent.default_model, *agent.fallback_models),
    meter_call=MeterCall(tenant_id=tenant_id, user_id=user_id),  # since 0.1.0a15
)
title = response.message.text_content
```

`ModelRouter.generate` (and `stream`) gives the call what a run's model calls get: the next
candidate on a provider failure (above), circuit breakers and per-provider rate limits, the
profiles' context budgets, `usage.estimated_cost_usd`, and the deployment's `UsageMeter`, which
reserves and settles the call with `purpose="other"` and the tenant and user from `meter_call`
([metering](agent-tooling.md#metering-model-calls)). Calling `provider.generate(...)` directly skips
all of that, so the meter never sees the tokens. Pass the real user in `meter_call`, or the call is
charged to no one.

It is a model call, not a run: no policies, verification, events, audit records or retries (a
run's `retry_policy` retries its own steps). Retry in the host if the call matters, and run an
agent instead when the text comes from a user and needs the guardrails.

## Provider instances vs. adapter types

Configuration keys under `providers:` in `agent.yaml` represent **provider instance IDs** (deployment identities), while the `type:` field specifies the underlying adapter implementation.

Multiple instances of the same adapter type can be configured and routed independently:

```yaml
providers:
  local-fast:
    type: ollama
    base_url: http://127.0.0.1:11434/v1
    default_model: llama3.2:1b
    cost_per_1k_input: 0.0
    cost_per_1k_output: 0.0
  local-heavy:
    type: ollama
    base_url: http://127.0.0.1:11434/v1
    default_model: llama3.3:70b
    cost_per_1k_input: 0.0
    cost_per_1k_output: 0.0
```

`ModelRouter.register_provider()` accepts an optional `registration_id`. When omitted (e.g. direct programmatic usage), it defaults to `provider.provider_id` for backward compatibility. Registering the same `registration_id` twice raises `ValueError`.

Each registration maintains independent health tracking, circuit breaking, sliding-window rate limits, token cost accounting, and capability cache partitions.

## Capability narrowing

Provider capabilities can be restricted in configuration via the `capabilities:` block. Runtime enforces consistent capability narrowing:

$$C_{effective}(m) = C_{adapter}(m) \cap C_{configured}$$

Configuration can turn `true` into `false` (e.g., disabling streaming or tools on a specific endpoint). It **cannot** turn an adapter-reported `false` into `true`. Attempts to widen an unsupported capability are logged and kept `false`.

```yaml
providers:
  internal-openai:
    type: openai_compatible
    base_url: http://vllm.internal:8000/v1
    default_model: mistral-7b-instruct
    capabilities:
      streaming: false  # narrow streaming off even if endpoint supports it
      tools: false      # disable tool calling for this deployment
```

Partial capability narrowing is supported: specifying a subset of capability fields narrows only those explicitly declared fields. Omitted fields inherit adapter discovery:

```yaml
providers:
  internal-openai:
    type: openai_compatible
    base_url: http://vllm.internal:8000/v1
    default_model: mistral-7b-instruct
    capabilities:
      tools: false  # disables only tools; chat, streaming, and other supported capabilities remain enabled
```

> [!WARNING]
> An omitted `capabilities` block preserves adapter discovery and model-specific defaults. Only specify `capabilities` when intentionally constraining features for governance, compliance, or backend compatibility.

## Provider reference validation

At settings load time, `AppSettings` validates that all provider references resolve to configured provider instance keys:

- `agents[*].default_model.provider`
- `agents[*].fallback_models[*].provider`
- `retrieval[*].embedding_provider` (when non-empty)

If any reference points to an unregistered provider, `load_settings()` fails immediately with a `ConfigurationError` identifying the exact configuration path and candidate providers. Typographical errors never survive configuration loading to become runtime routing failures. Since 0.2.0b4 a `ConfigurationError` from validation names each field and the rule it broke, never the rejected value, so a literal key in the wrong place is not echoed into logs.

## Model context budgets

Each model profile may declare `context_window_tokens` and `context_safety_margin_tokens` (default
256). Set the window to an operational limit supported by your deployed model. Runtime does not
infer capacities from model names. For example, within an agent definition:

```yaml
default_model:
  name: primary
  provider: cloud
  model: deployed-model
  context_window_tokens: 32000
  context_safety_margin_tokens: 512
fallback_models:
  - name: local
    provider: local
    model: deployed-local-model
    context_window_tokens: 12000
    context_safety_margin_tokens: 512
budget:
  max_output_tokens: 4096
```

These example limits are deployment choices, not advertised model capacities. Configure every
fallback that should have a limit. Omitting `context_window_tokens` preserves existing behavior;
it does not imply that a model has an unlimited window.

Immediately before dispatch the router computes:

```text
message allowance = context window - requested output tokens - safety margin
                    - estimated tool definitions, response schema, and extensions
```

Packing protects system messages, the latest user message, and the newest message group. Tool calls
and results stay together. Older groups can be dropped; the output reservation is never silently
reduced. Each candidate is packed independently from the original request, so a small primary cannot
remove history from a larger fallback. Run state is unchanged by router packing.

Candidates whose required context cannot fit are skipped before rate limiting or provider calls,
without affecting provider health. If all eligible candidates exceed their budgets, the router raises
`BudgetExceededError`. If a fitting provider was called and failed, provider error handling remains
in effect. Streaming can select a fitting fallback during preflight, but does not switch providers
after streaming dispatch. Output-limit recovery retries and response repairs pass through the same
budget check.

The built-in estimator uses normalized serialized content sizes, not a provider tokenizer. The safety
margin accommodates some wire overhead but cannot guarantee exact model token counts. Builder limits
still apply earlier; increasing a profile's window cannot recover messages already evicted there.
Configured budgets support text and attached files (since 0.2.0b1 a `FileBlock` counts at a rough
fixed cost); an inline image block raises `ConfigurationError`, because its token cost needs a
provider-specific estimate. Direct router callers must supply a positive
`ModelRequest.max_output_tokens`; Runtime supplies it from the agent budget or request override.

When budgeting is enabled, profile extensions cannot override normalized input, model, tools,
response format, or output-limit fields. Such overrides raise `ConfigurationError` rather than
bypassing the estimate. Other extensions are included in the estimated overhead. No optional tokenizer
or provider SDK dependency is required.

