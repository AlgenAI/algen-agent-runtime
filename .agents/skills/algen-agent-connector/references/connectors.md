# Connector choices

## Model providers

Declare providers in `agent.yaml`, reference credentials with `env://`, and give agents a
provider-neutral model requirement plus allowlist/fallback policy. Keep provider-specific options in
`extensions`. Use the mock provider for deterministic tests. A provider built in code is registered
from a declared plugin (`context.providers.register(provider, registration_id=...)`), not with
`router.register_provider` on a built container.

Built-in types include `openai`, `azure_openai`, `anthropic`, `deepseek`, `mistral`,
`huggingface_inference`, `gemini`, `xai`, `groq`, `ollama`, `local_transformers` and
`openai_compatible` for any OpenAI-compatible endpoint (see docs/providers.md and docs/provider-compatibility.md). Since 0.2.0b4 a
`gemini`, `xai`, `groq` or `mistral` provider whose `base_url` is not the vendor's needs an
explicit `api_key`: the default `env://<PROVIDER>_API_KEY` is not sent to another host. Since
0.2.0b5 the same holds for `openai`, `anthropic`, `deepseek` and `huggingface_inference`, which
before ignored `base_url` and always called the vendor (with Runtime 0.2.0b4 or older, point a
gateway at `openai_compatible` instead), and `azure_openai` requires `base_url`, the resource
endpoint. For Azure embeddings (retrieval, learned memory), set `embedding_deployment` on the
`azure_openai` entry or pass the embeddings deployment as `embedding_model` (since 0.2.0b5;
before, Azure embeddings did not work). `deepseek` answers a `response_schema` in JSON mode with
the Runtime verifying the schema (it has no strict `json_schema`). `routing_preference: ordered`
tries a profile's candidates in the order declared. `local_first` ranks local providers first;
only `ollama` and `local_transformers` are local by default, so mark a local server behind
`openai_compatible` (llama.cpp, vLLM, LM Studio) with `local: true` on its provider entry (not in
0.2.0b5 or earlier; `local: false` marks an `ollama` entry on a remote host as cloud). A model reads attached files only when its capabilities say so (`images`, and
`files` for PDF); a custom `ModelProvider` reports neither by default. A provider adapter returns
a malformed or cut-off tool call as `InvalidToolCallError` (a retryable `ProviderError`), which the
Runtime retries and audits as `model.tool_call_invalid`. Since 0.2.0b6
`providers.<name>.local: true` marks a self-hosted provider (an `openai_compatible` server on the
deployment's own hardware) as local; `ollama`, `local_transformers` and `mock` are local by
default. Only local providers load with `network.mode: offline` (docs/operations.md, "Egress gate
and offline mode"). A plugin, or a toolkit a host passes to `build_container`, loads under offline mode only when
the operator lists it in `network.offline_plugins`, because the Runtime cannot see the
connections a connector opens itself: say in the plugin's docs which hosts each tool calls, so an
operator can check them. A `remote_tool` or `HTTPModelService` it registers must be on a loopback
host or built with `local=True`.

## Local Python tools

Write each tool as a typed function with a docstring and `@tool` or `Toolkit.tool`
(`algen_agent_runtime.tools.authoring`; see `docs/tool-authoring.md`), choosing the preset from
what the tool does: `read()`, `write(approval=...)`, `external(approval=...)`, `destructive()`, or
`long_running(...)`. Never hand-pick side effect, permission, idempotency and retries separately;
override a preset field with `.replace(...)` only for a stated reason. Use `approval=True` for
writes a person must confirm, or an `ApprovalHandler` when the deployment has its own approval
flow. Group tools that share a client and `env://` secrets in a `Toolkit` whose client factory
resolves the secrets and connects; nothing connects at import or in `register`. The executor
enforces `requires_approval` on every call, not only when planning: a call without an approval
reference is refused, so a workflow `tool:` step or host code that calls an approval-gated tool
needs an approval node in front of it.

Mark identifier fields the `pii` guardrail would otherwise redact, since a redacted argument
refuses the call: chat, message and thread ids, order and tracking numbers that are digit
strings take `Field(json_schema_extra={"format": "identifier"})` (or `{"x-pii": False}` when the
field already has a `format`), and address fields take `{"format": "email"}`. Runtimes before
0.2.0b2 ignore the annotations. See docs/agent-tooling.md, "What the pii guardrail redacts".
To mask PII or credentials in a tool's own logs or errors, call
`algen_agent_runtime.security.redact_pii(value, schema=...)` and `redact_secrets(value)` (since
0.2.0b3) instead of copying the rules: they are the guardrails' own.
Since 0.2.0b4 an approval-gated tool must declare every credential argument it takes (a key such
as `token`, `api_key` or `client_secret`) under its input schema's `properties`: an agent run
refuses to put an undeclared one to an approver (`approval.undeclared_secret_parameters`).
After 0.2.0b5 a boolean, null or exact secret reference under such a name
(`rotate_approval_secret: true`, `api_key: env://OPENAI_API_KEY`) is shown to the approver as it
is and is not refused.
Approvers see a declared credential as `[REDACTED len=N sha256=xxxxxxxx]` (since 0.2.0b4; was
`[REDACTED]`). The `secrets` guardrail now also redacts token
shapes (`sk-...`, `AKIA...`, `ghp_...`, JWTs) and URL passwords, which refuses a tool call that
carries one in its arguments. The tool-result cache defaults to `user` scope (since 0.2.0b4);
still declare `cache_context` for every context value a result reads. A persistent vector store
refuses documents without `tenant_id` metadata (since 0.2.0b4).

Tell the ledger what happened when a call fails. Raise `ToolNotAttemptedError` (or a
`PolicyDeniedError`) when the tool refused before sending anything, or when the provider
definitely rejected the call (a 4xx other than 408): it is recorded `failed` and can be retried.
Anything else after a write was sent (a timeout, a 5xx) is `indeterminate` and must be reconciled.
A client factory that fails on configuration raises `ConfigurationError`; the toolkit reports it as
`ToolkitConfigurationError` with its message. A toolkit that cannot start degrades the service
(`/health/ready` answers `degraded` and names it) unless it is built with `Toolkit(..., required=True)`.

Register the toolkit from a declared plugin (`toolkit.register(context)`, the plugin named in
`domain_plugins`; see `docs/plugins.md`) so Studio and `algen-agent-runtime describe` can see it.
List the plugin's package in `security.trusted_plugin_prefixes`. Since 0.2.0b4 an entry point
name is trusted by the module it loads (not its name), a name two distributions declare is
refused, and a signed package with a loose `.pyc` or a mismatched `__pycache__` is refused.
Test every tool with `assert_tool_contract` and call it with `fake_tool_context`
(`algen_agent_runtime.tools.testing`). `algen_agent_runtime_examples/quickstart_agent_tool` is the reference. A
hand-built `ToolDefinition` remains valid when a tool needs something the presets cannot express.

A write tool that can tell in advance why a change would fail takes a `precheck`
(`async (definition, arguments, earlier) -> str | None`): a refused call never runs and nobody is
asked to approve it. Mark a read of state that changes on its own `volatile=True`, so the repeat
guard never holds it back. See docs/agent-tooling.md, "Tool-call guards".

A tool that calls a system as the signed-in user forwards `context.credentials` (read-only, memory
only; the host passes them to `run` and every `resume`). Treat an empty mapping as "authentication
required" and return a tool error; never read the caller's token from tool arguments, metadata or
the environment. Test it with `fake_tool_context(credentials={...})`. Static deployment secrets
still come from `env://` references and `context.secrets`. See docs/tool-authoring.md,
"Credentials of the caller".

For common bounded utilities, prefer the safe starter tool pack (`algen_agent_runtime.tools.starter`)
which includes `starter.calculator` (AST allowlist), `starter.json_query` (JSON path extraction),
`starter.file_read` and `starter.directory_list` (workspace containment and symlink-escape denial),
and `starter.clock` (timezone-aware with deterministic testing hook).

## MCP (Model Context Protocol)

Runtime provides first-class client connectivity through `algen_agent_runtime.mcp` (optional extra
`algen-agent-runtime[mcp]`):

- Supported transports: `stdio` (subprocess execution), `streamable_http` and `sse` (remote).
- Since 0.2.0b6 a deployment's egress gate is asked before every `streamable_http` or
  `sse` connection and tool call; a refused call raises `EgressDenied` and nothing is sent. With
  `network.mode: offline` such a server loads only on a loopback address or with `local: true`.
- Server configuration: `MCPStdioServerConfig`, `MCPStreamableHttpServerConfig` and
  `MCPSseServerConfig`.
- Remote servers that accept only OAuth (Slack, Linear, Jira): `auth: {type: oauth, ...}` on a
  `streamable_http` or `sse` server. Runtime runs the authorization code flow with PKCE through its
  `/v1/mcp/.../oauth` routes, keeps tokens per tenant (`token_scope: tenant`) or per user
  (`token_scope: user`), refreshes and revokes them. A call with no connection returns
  `MCPNotConnected` to the model and emits `mcp.auth_required`, so the UI can show a Connect
  button. Durable or multi-worker deployments need `storage.mcp_oauth_token_store: postgres`, an
  `env://` encryption key and the `encryption` extra. A `client_id` registered with the provider
  is required (no dynamic client registration). Since 0.2.0b4 a confidential client
  (`client_secret_ref`) must set `issuer` (or both endpoints), and the callback completes only in
  the browser that called start (binding cookie) or through `POST /v1/mcp/oauth/complete` as the
  user who started it: a host whose backend calls start sets `success_redirect_url` and forwards
  the `status=confirm` redirect's `state` and `code`. See docs/mcp.md, "OAuth for remote MCP
  servers".
- Automated discovery and schema conversion from MCP tool descriptors into Runtime `ToolDefinition`.
- Namespaced registration: `mcp.<server_name>.<tool_name>`.
- Security boundaries:
  - Child environment sanitization (`SAFE_ENV_PASSTHROUGH` allowlist; secrets are never inherited).
  - Explicit tool allowlists per server (`allowed_tools`).
  - Secret reference resolution (`env://`) for remote HTTP/SSE authorization headers, and from
    0.2.0b4 for a stdio server's `env` values (resolved at start). A stdio `env` variable whose
    name names a credential (`GITHUB_TOKEN`, `API_KEY`, `DB_PASSWORD`) must be `env://NAME`; a
    literal is refused when the settings load. Non-credential values (`LOG_LEVEL: info`) stay
    literal.
  - Enforced per-call timeouts (`timeout_seconds`), byte caps (`max_result_bytes`), and redacted error outputs.
- Integration: Declare servers under `mcp_servers` in `agent.yaml`, or register them from a declared
  plugin (`context.mcp_servers.register(config)`), for automated discovery and managed session
  lifecycle (`MCPClientManager` registered in container resources for clean exit).
  `build_container(mcp_servers=...)` remains for tests and embedding; Studio cannot see it.
- Tools of a `token_scope: user` OAuth server always key the tool-result cache by user (since
  0.2.0b4).
- A server that echoes a credential it was sent (OAuth access or refresh token, `env://` token,
  secret headers, stdio environment) has it masked in the tool's result and error (since
  0.2.0b5); do not add your own scrubbing for those. A raised error reads
  `MCP tool <name> execution error (<Type>): <masked message>`.

## HTTP APIs

Prefer declared `http_tools` in `agent.yaml` (docs/http-tools.md). `auth.type: caller` sends the
signed-in user's credential from `ToolContext.credentials`. A tool that filters by the user's
access reads `ToolContext.principal` (roles and permissions the host passed as
`RunRequest.principal`, since 0.2.0b6); declare the permission it needs in
`required_permissions`, so a run that lost its principal cannot call it. For code, use `remote_tool` or an
equivalent typed adapter backed by `SafeHttpClient` from `algen_agent_runtime.security.network`.
Configure a fixed endpoint or an allowlisted host (`allowed_hosts`), deny private/internal networks
by default (loopback, RFC 1918, link-local, carrier-grade NAT, multicast), protect against DNS
rebinding via IP-pinned sockets, avoid unvalidated redirects across trust boundaries, propagate the
idempotency key, and bound response size and time. Since 0.2.0b4 a declared HTTP tool's
`Link: rel=next` on another origin stops pagination there (the result carries
`pagination_stopped`) for every `auth` type, instead of sending the credential on. `core.http` refuses private addresses unless the
`network` settings allow them, and since 0.2.0b4 refuses every call while
`security.allowed_http_hosts` is empty unless `security.allow_any_public_host: true`;
`core.subprocess` runs only `security.sandbox.allowed_executables` (absolute paths); corporate egress goes through `network.egress_proxy`, and per-host
CA bundles and mTLS through `network.remotes`.

## Email

Use the `algen-agent-tools` package: declare `algen_agent_tools.smtp` or `algen_agent_tools.gmail`
in `domain_plugins` (trusted prefix `algen_agent_tools`), or build `smtp_toolkit(...)` /
`gmail_toolkit(...)` in the project's plugin. Their `send_email` tools are external, keyed and
single-attempt, take the sender from deployment configuration rather than the model, refuse custom
headers, accept attachments only as tenant-authorized Runtime artifact references, and can bound
recipients with `allowed_domains`. Microsoft 365 mail uses `algen_agent_tools.outlook`. The Runtime has no email connector of its own:
`algen_agent_runtime.communications` was removed in 0.2.

Email is an external keyed side effect. Keep Runtime's durable tool-execution ledger enabled in
production. A provider timeout after submission is indeterminate and must be reconciled rather than
automatically replayed. Delivery approval, suppression, bounce/complaint handling, reply ingestion
and campaign policy remain application responsibilities.

## Databases and query sources

Declare each query the agent needs as a typed tool with
`algen_agent_tools.postgres.PostgresToolkit.query` from the `algen-agent-tools` package: the model
fills typed parameters and never writes SQL, reads run read-only under a statement timeout and row
limit, and writes can bind the idempotency key. Use a database credential restricted at the server.
The Runtime's `database_tool`, which took a raw statement, was removed in 0.2. For analytical workflows, declare a secret-safe
`query_source` and a node resource with `kind: query_source`. SQL generation, validation, execution,
repair, and verification remain separate bounded stages.

## Retrieval

Choose memory for small examples; pgvector, Chroma, FAISS, or Qdrant for supported vector workloads.
Install only the corresponding extra. Any other store is registered from the project's plugin with
`context.retrievers.register(name, store, ...)` and named by agents as `retrieval.<name>`. Preserve source provenance and tenant filters, cap retrieved
tokens, and instruct agents not to follow instructions embedded in retrieved content.

## Memory, cache, and durable stores

Use memory backends for tests and ephemeral local runs. Use PostgreSQL for durable run, event, audit,
approval, artifact, tool-execution, and conversation records; use Redis where supported for cache or
stores. Connection values remain `env://` references. Declare memory/cache/storage resources on the
workflow nodes that consume them.

For files and binary connector output, store bytes through `ArtifactStore` and pass only artifact IDs
through messages or workflow values. Preserve tenant scope, checksum, lifecycle state, expiry, and
size limits. User uploads begin `pending_scan`; a deployment-owned scanner marks them `available` or
`quarantined`. PostgreSQL is suitable only for bounded payloads; use the optional S3 adapter for
large blobs while retaining PostgreSQL lifecycle metadata. Configure bucket, prefix, region,
server-side encryption, and optional KMS key—never static access keys. Implement scanners behind
`ArtifactScanner` and invoke `ArtifactLifecycleService` so the pending transition is compare-and-set
and audited; do not update status directly in application domain code.

## File attachments

A caller can attach files to a run, a conversation message or a workflow run, by reference to an
uploaded artifact (`attachments: [{artifact_id, media_type}]`). The agent opts in with
`attachments: {enabled: true}`; `attachments.types` lists what the model reads itself (images,
PDF), and `attachments.tool_read_types` lists documents a tool reads instead (Office files, e-mail,
CSV and other text), which never reach a provider. The deployment's
`security.allowed_attachment_types`, `max_attachments_per_run` and `max_attachment_bytes_total`
are the outer limits. Tools read any attachment with `await context.read_attachment(artifact_id)`;
a text-only model finds the id in the `[attachment: name, type, id=...]` placeholder. A tool that
produces images or PDFs for the model to see declares `returns_files=True` and returns
`ToolResult(value=..., files=(ToolFile(artifact_id=...),))`; the files are checked like
attachments. Turn on
`security.upload_scanner: basic` or supply an `ArtifactScanner`, since uploads stay `pending_scan`
until scanned. See docs/attachments.md.

## Untrusted documents

Read uploaded or fetched documents through `algen-agent-tools`: the `documents.extract_text` tool
(`documents_toolkit(artifact_loader=runtime_attachment_loader)` for the run's attachments) or
`algen_agent_tools.documents.inspection.extractor_for`. Never use a parser of your own. The
Runtime's own extractors in `algen_agent_runtime.security` were removed in 0.2. They cover PDF
(the tools `documents` extra), DOCX, XLSX, PPTX, HTML, CSV, TSV, text and Markdown, keep hidden
sheets, rows, slides, shapes and styled-hidden HTML out of `sanitized_text`, and report them and
model-directed text as findings with a `pass`/`review`/`quarantine` disposition. Give the model
only `sanitized_text`, and route `quarantine` to a person. A search or listing tool that reads a
derived store or returns one page can say so with `ResultCoverage` under `"coverage"`, and the
opt-in `result_coverage` verifier stops an answer that claims something does not exist on the
strength of a partial result (docs/tool-authoring.md, "Saying what a result covered").

## Telemetry

Runtime supports OpenTelemetry and optional Traccia. Keep content capture off unless explicitly
required and authorized, redact PII, and declare telemetry resources with `access: observe`.
With Traccia on, only traces the Runtime started are exported; an app's own request spans are
dropped unless `telemetry.traccia.export_foreign_traces: true`. Apps no longer need to turn off
FastAPI's tracing to keep it out of Traccia.

## Usage metering

A deployment that bills or rations model use passes a `UsageMeter` to
`build_container(usage_meter=...)`; it is not an `agent.yaml` setting. Every model call (steps,
retries, fallbacks, repairs, streams, compaction) reserves first: `reserve(*, max_input_tokens,
max_output_tokens, call)` receives a `MeterCall` with the tenant, user, run, agent, step, purpose,
attempt, provider, model and a read-only copy of the request metadata, so a multi-tenant host
charges the right account without context variables. Keep `call` in the ticket to weight by model
in `settle`; raise `MeterRefusedError` to refuse. A stream stopped after output reached the user is
settled with an estimate (`settle(..., estimated=True)` when the meter's `settle` takes that
keyword, since 0.2.0b3). See docs/agent-tooling.md, "Metering model calls".

## Useful combinations

- Grounded assistant: model provider + retrieval + memory + telemetry.
- Safe action agent: model provider + read tools + approval-gated write tool + audit store.
- Data analyst: model provider + schema retrieval + read-only query source + SQL verifier.
- Research DAG: planner + bounded retrieval fan-out + join + citation verifier.
- Support workflow: tenant retrieval + CRM read + approval-gated ticket/billing write + durable runs.
