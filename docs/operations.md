# Operations guide

Owner: AlgenAI Maintainers  
Status: Active (`0.2` beta line; single-node scope)  
Last reviewed: 2026-11-15  

Run `algen-agent-runtime` with `ALGEN_AGENT_RUNTIME_CONFIG` set to one or more OS-path-separated YAML files. Put secrets in referenced environment variables. PostgreSQL can persist run and multi-agent workflow checkpoints, conversation memory, events, audits, approvals, bounded artifact payloads, analytical graphs, worker leases, and the tool-execution ledger. Redis can alternatively store run checkpoints, expiring conversation memory, and scoped cache entries. See the [artifact lifecycle](artifacts.md), [production-readiness roadmap](production-readiness.md), and [Analytical Runtime](analytical-runtime.md) for their respective contracts and limits.

For large or production artifact payloads, keep lifecycle metadata in PostgreSQL and configure the
S3-compatible adapter documented in [Artifact lifecycle](artifacts.md). Use workload identity rather
than static access keys, require bucket encryption, restrict the role to the configured bucket/prefix,
and grant `artifacts:scan` only to scanner workers or audited operators.

## Durable single-node configuration

Install `algen-agent-runtime[postgres,auth]`, set the referenced secrets, and configure all execution
records on the same PostgreSQL database:

```yaml
storage:
  run_store: postgres
  memory_store: postgres
  learned_memory_store: postgres
  event_store: postgres
  audit_store: postgres
  approval_store: postgres
  artifact_store: postgres
  tool_execution_store: postgres
  conversation_store: postgres
  workflow_store: postgres
  postgres_dsn: env://ALGEN_AGENT_RUNTIME_POSTGRES_DSN
  # postgres_schema: agent_runtime  # optional; see "Sharing a database" below
  initialize_schema: true
  postgres_min_pool_size: 1
  postgres_max_pool_size: 10
  postgres_connect_timeout_seconds: 10   # see "Database outages" below
  postgres_command_timeout_seconds: 60
  memory_retention_seconds: 86400
  # quotas:                     # optional per-tenant storage limits; see "Storage quotas"
  #   default: {artifact_bytes: 10737418240, memory_items: 100000}
runtime:
  component_check: error  # or warn; see docs/plugins.md
  recover_incomplete_runs: true   # on one process per database only; see "Restart recovery"
  recovery_limit: 1000
  shutdown_grace_seconds: 10
  recover_service_workflows: true
  tool_threads:                 # the process's pool for synchronous tools; see docs/tool-authoring.md
    max_workers: null           # null: min(32, CPUs + 4)
    max_queued: 128             # waiting calls; past it a call is refused unstarted
  readiness:
    model_providers: any        # any | all | none
    require_durable_stores: true
    required: []                # e.g. [mcp.crm, retriever.docs]
    optional: []                # e.g. [cache.redis]
    probe_timeout_seconds: 2
maintenance:
  enabled: true
  interval_seconds: 300
  clarification_timeout_seconds: 604800
  terminal_run_retention_days: 30
  # audit_retention_days: 365  # opt-in; keep unset when audit must be retained indefinitely
  # conversation_retention_days: 180
  # workflow_checkpoint_retention_days: 90
  # analytical_graph_retention_days: 30
  # work_item_retention_days: 30
conversation_presentation:
  progress_audience: business
  error_audience: business
  show_technical_details: false
  technical_details_expanded: false
conversation_streaming:
  enabled: true          # stream turns whose models can all stream
  delta_interval_ms: 50  # at most one assistant.message.delta per interval per turn
  delta_max_chars: 2048  # largest delta event
analytical_execution:
  graph_store: postgres
query_governance:
  allowed_purposes: [executive_analytics]
  require_certified_sources: true
  maximum_rows: 10000
  maximum_bytes_scanned: 1000000000
  maximum_compute_seconds: 30
distributed_execution:     # experimental; see "Distributed Worker Operations" below
  enabled: true
  queue_backend: postgres
  lease_seconds: 30
  worker_concurrency: 4
api:
  host: 0.0.0.0
  auth_mode: jwt
  jwt_key: env://ALGEN_AGENT_RUNTIME_JWT_PUBLIC_KEY
  jwt_algorithms: [RS256]
  jwt_issuer: https://identity.example.com/
  jwt_audience: algen-agent-runtime
  tenant_claim: tenant_id
  scopes_claim: scope
  cors_allowed_origins: [https://dashboard.example.com]
  cors_allow_credentials: true
  # Defaults also allow Authorization, Content-Type, Last-Event-ID,
  # X-Tenant-ID, X-User-ID, and X-Scopes.
```

`cors_allowed_origins: ["*"]` with `cors_allow_credentials: true` is refused when the settings
load (from 0.2.0b4): list the origins that may send credentials.

A download (`GET /v1/artifacts/{id}`) is sent with `X-Content-Type-Options: nosniff` and, from
0.2.0b4, a `Content-Disposition` that names the file twice (RFC 6266): `filename` with an ASCII
fallback (quotes, backslashes, semicolons and other characters replaced by `_`) and `filename*`
with the exact name, percent-encoded as UTF-8.

The default API bind is `127.0.0.1`. Development-header authentication has no
implicit scopes and is rejected on a non-loopback host unless
`allow_insecure_development_auth: true` is explicitly configured. That override
is intended only for isolated local/container development networks; public or
shared deployments must use verified JWT or OIDC authentication or an equivalent
deployment-owned identity boundary (see [API authentication](#api-authentication)).

The schema runner records applied files transactionally. FastAPI startup initializes storage and
recovers non-paused incomplete runs and the workflow runs the HTTP workflow service started (see
[Readiness and lifecycle](#readiness-and-lifecycle)). Completed tool calls return their persisted
result; an interrupted side-effecting call becomes `indeterminate` and requires reconciliation
rather than automatic replay. Approval and clarification waits remain paused across restarts until a
maintenance sweep expires them (see [Maintenance and data retention](#maintenance-and-data-retention)).

recovers non-paused incomplete runs. Completed tool calls return their persisted result; an
interrupted side-effecting call becomes `indeterminate` and requires reconciliation rather than
automatic replay (see [Resolving indeterminate tool calls](#resolving-indeterminate-tool-calls)).
Approval and clarification waits remain paused across restarts until a maintenance sweep expires
them (see [Maintenance and data retention](#maintenance-and-data-retention)); reconciliation waits
remain paused until an operator settles the call.

### Sharing a database: `postgres_schema`

By default the Runtime creates its tables (`algen_agent_runtime_*`) wherever the server's
`search_path` puts them, normally `public`. To keep them apart from an application's own tables in
the same database, set `storage.postgres_schema`:

```yaml
storage:
  postgres_dsn: env://ALGEN_AGENT_RUNTIME_POSTGRES_DSN
  postgres_schema: agent_runtime
```

- Every connection of the Runtime's pool starts with `search_path` set to that schema alone (an
  asyncpg startup parameter), so the migrations, the migration history table and every PostgreSQL
  store (runs, events, audits, approvals, memory, learned memory, artifacts and S3 artifact
  metadata, tool executions, conversations and conversation feedback, workflow checkpoints,
  analytical graphs, the work queue, MCP OAuth tokens and token revocations) use it. A table missing from the schema is never looked up in `public`. Two Runtimes, or a Runtime and
  its tests, can share one database with different schemas.
- With `initialize_schema: true` the schema is created when missing (`CREATE SCHEMA`, which needs
  the `CREATE` privilege on the database). With `false` it must exist, and start-up fails if it does
  not. The database role needs `USAGE` and `CREATE` on the schema to migrate.
- The name must be 1 to 63 lowercase letters, digits or underscores, start with a letter or
  underscore, and not start with `pg_` or be `information_schema`; it is always quoted as an
  identifier. Settings validation refuses anything else. `postgres_schema: public` is allowed, but
  it is stricter than leaving the setting unset: only `public` is on the `search_path`.
- At start-up the Runtime checks `current_schema()` and refuses to start if the schema is not in
  effect. A connection pooler in transaction mode may drop the `search_path` startup parameter:
  with PgBouncer 1.20 or later add `search_path` to `track_extra_parameters`, or use session pooling.
  The same check fails when the schema exists but the role lacks `USAGE` on it.
- Schema creation and migrations run under a PostgreSQL advisory lock, so several replicas
  starting at once against a fresh schema apply them one at a time.
- Unset (the default), nothing changes: no `search_path` is sent and existing deployments keep their
  tables. Moving an existing deployment into a schema is a database operation
  (`ALTER TABLE ... SET SCHEMA` for each `algen_agent_runtime_*` table, including
  `algen_agent_runtime_schema_migrations`) done while the Runtime is stopped; the Runtime does not
  move tables itself. If the setting is turned on while the tables are still in `public`, the
  Runtime starts with an empty schema, and existing runs, pending approvals and tool-execution
  records are not visible to it; start-up logs the warning
  `postgres_schema_is_empty_but_public_has_runtime_tables` naming both schemas.
- The pgvector retriever opens its own connection and keeps its table in `retrieval.<name>.table_name`;
  this setting does not apply to it.

### Hosts that own the schema: `migrations` and `check_schema`

A host whose database role may not run DDL at start-up sets `storage.initialize_schema: false` and
creates the Runtime's tables with its own migration tool (Alembic, Flyway, Django). It takes the
SQL from the Runtime instead of copying it, and checks the result (since 0.2.0b3):

```bash
algen-agent-runtime migrations list                 # 001_initial.sql ... in order, with a summary
algen-agent-runtime migrations sql > runtime.sql    # every migration, in order
algen-agent-runtime migrations sql --since 20       # only 021 onwards, after upgrading from 0.2.0b2
algen-agent-runtime migrations sql --since 20 --schema agent_runtime
```

- The SQL is read from the installed package, so no database is needed. Each migration is preceded
  by a `-- algen-agent-runtime migration NNN_name.sql` comment and followed by the row the Runtime
  writes to `algen_agent_runtime_schema_migrations`, so a Runtime later started with
  `initialize_schema: true` does not run it again (`--no-record` leaves those rows out). Run each
  migration in a transaction, as the Runtime does.
- `--schema NAME` starts with `CREATE SCHEMA IF NOT EXISTS` and `SET search_path TO` that schema, as
  the Runtime does for `postgres_schema`; the functions migration 016 creates pin it with
  `SET search_path FROM CURRENT`.
- Every release adds migrations only forward. After upgrading the Runtime, apply
  `migrations sql --since <the last number you applied>` before starting the new version.

`check_schema` compares a live schema with what the migrations create and reports what the Runtime
would miss: tables, columns, column defaults, indexes and triggers, and a type or NOT NULL that
differs. Tables, columns and indexes the host added are not reported. It only reads the catalog, so
the Runtime's own role can run it, and it fits a host's test suite or a deploy check:

```python
from algen_agent_runtime.persistence import check_schema

async def test_runtime_schema_is_current(database_url):
    report = await check_schema(database_url, schema="agent_runtime")
    report.raise_for_issues()   # AssertionError listing every issue
```

`check_schema(target, *, schema=None)` takes a DSN (`env://VAR` is resolved first), a
`PostgresDatabase` (its `postgres_schema` by default), or an asyncpg connection or pool; without
`schema` it uses the connection's `current_schema()`. The `SchemaReport` has `ok`, `issues`
(`SchemaIssue` with `kind`, `table`, `column`, `name`, `expected`, `actual`) and
`unrecorded_migrations`, the migrations missing from the history table (informational: a host that
owns the schema need not keep it). `migrations()` and `migration_sql(since=, schema=, record=)`
give the same as the command in Python.

## Readiness and lifecycle

### Readiness contract

`/health/live` answers `{"status": "ok"}` while the process runs. `/health/ready` reports every
dependency the service has and answers:

- **200, `status: ready`** when every dependency is up;
- **200, `status: degraded`** when an optional dependency is down (an optional MCP server or a
  toolkit that failed at startup, a cache, a retriever) but every required one is up;
- **503, `status: degraded`** when a required dependency is down or the model-provider rule is not
  met (`failing` names them);
- **503, `status: draining`** from the moment the service starts to shut down; dependencies are
  not probed then.

```json
{
  "status": "degraded",
  "ready": true,
  "lifecycle": "ready",
  "providers": {"openai": true},
  "stores": {"PostgresDatabase": true},
  "dependencies": {
    "store.run": {"kind": "store", "required": true, "backend": "postgres", "status": "up"},
    "provider.openai": {"kind": "provider", "required": false, "status": "up"},
    "mcp.crm": {"kind": "mcp", "required": false, "status": "down", "reason": "ConnectError"},
    "telemetry.otlp": {"kind": "telemetry", "required": false, "status": "unknown", "reason": "not probeable"}
  },
  "degraded_dependencies": {"mcp.crm": "ConnectError"},
  "failing": []
}
```

`providers` and `stores` keep their earlier meaning (provider health by id, and each
health-capable resource by type name). A dependency's `status` is `up`, `down` or `unknown` (it
cannot be probed; it is reported and never fails readiness). Reasons are content-minimal: an
exception type, `probe failed`, `probe timed out`, `not registered`, a provider's own reason, or
a message of at most 160 characters with URLs, DSNs and credential-like values removed.

Since 0.2.0b6 an OpenAI-compatible provider (OpenAI, Anthropic, Azure OpenAI and the other
adapters) probes `GET /models` with its credentials through `health_check()`, which returns a
`ProviderHealthCheck(healthy, reason)`. A 401 is `down` with the reason `authentication` and a 403
`down` with `authorization`: the key was rejected, and every call will fail until it is replaced
(0.2.0b5 and earlier reported it `up`). A 5xx is `down` with `unavailable` and a connection
failure `down` with `unreachable`. Every other answer is `up` as before: a gateway without
`/models` answers 404 while it serves the model, and a 429 means the key works. For example:

```json
"provider.anthropic": {"kind": "provider", "required": false, "status": "down", "reason": "authentication"}
```

A custom provider can add its own `health_check()` returning a `ProviderHealthCheck`; readiness
prefers it to `health()` and reports its `reason`. Every probe is bounded by
`probe_timeout_seconds` and all run concurrently.

| Dependency | Name | Probe | Required by default |
| --- | --- | --- | --- |
| Run, event, approval, audit, artifact, workflow, tool-execution, conversation, memory, learned-memory and analytical-graph stores; the work queue when distributed execution is on; the MCP token store when MCP servers are configured | `store.<kind>` | The backing PostgreSQL pool, Redis client or S3 bucket (one probe per backend); in-memory stores are always up | Yes (`require_durable_stores`) |
| Cache on Redis | `cache.redis` | Redis `PING` | No |
| Model providers | `provider.<id>` | `provider.health_check()` when it has one (0.2.0b6), else `provider.health()` | See `model_providers` |
| Plugin resources with `health()` or `ping()` | `resource.<TypeName>` | Its `health()`/`ping()` | Yes (`require_durable_stores`) |
| Retrievers | `retriever.<name>` | `health()`/`ping()` when the retriever has one, else `unknown` | No |
| MCP servers | `mcp.<server>` | Discovered at startup, or `down` with the startup error | When `required: true` and not OAuth (OAuth servers connect per tenant or user) |
| OTLP exporter | `telemetry.otlp` | None (`unknown`) | No |
| Traccia | `telemetry.traccia` | The adapter's `health()` if it has one, else `unknown` | No |
| Other startup failures | the `degraded_dependencies` key, for example `workflow.recovery` | — | No |

`runtime.readiness` settings:

| Setting | Default | Meaning |
| --- | --- | --- |
| `model_providers` | `any` | `any`: at least one registered provider must be healthy (`failing: ["provider.*"]` otherwise); `all`: every provider is required (the behavior before 0.1.0a16); `none`: providers are only reported. With no providers registered, the rule is met. |
| `require_durable_stores` | `true` | Require every `store.*` and `resource.*` dependency. |
| `required` | `[]` | Further dependencies that must be up. A name that nothing registers is reported `down` with `not registered`. |
| `optional` | `[]` | Dependencies to report without requiring them. A name cannot be both required and optional. |
| `probe_timeout_seconds` | `2` | Upper bound for each probe (0 < value ≤ 30). |

Names are `<kind>.<name>` with kind one of `store`, `cache`, `provider`, `retriever`, `mcp`,
`telemetry` or `resource`; `algen-agent-runtime check` rejects other forms.

### Start and drain

Startup (`Container.astart`, run by the FastAPI lifespan) moves `lifecycle` from `created` to
`starting` to `ready`. It starts resources, discovers MCP tools, recovers incomplete agent runs and
conversations, recovers the workflow service's interrupted runs (below), and starts the background
maintenance loop when `maintenance.enabled`.

Shutdown (`Container.aclose`) moves `lifecycle` to `draining`, which makes `/health/ready` return
503 at once, then in order: stops the maintenance loop; drains the workflow service (running
workflows get `shutdown_grace_seconds` to finish or pause, then are interrupted); drains
conversations and agent runs with the same grace period; closes retrievers and resources; and
moves `lifecycle` to `stopped`. Interrupted agent runs keep a recoverable status, and interrupted
workflow runs keep their last checkpoint (they are not marked `cancelled`); the agent run a
workflow step was waiting on is drained by the runtime, not cancelled by the workflow. Starting or
answering a workflow run while draining is refused with 409.

Configure the orchestrator's termination grace period above `shutdown_grace_seconds` × 3 plus a
margin, so the drain completes before the process is killed.

### Workflow recovery

Runs started through the HTTP workflow API (`POST /v1/workflows/{name}/runs`) record
`owner: workflow_service` in their checkpoint. With `runtime.recover_incomplete_runs` and
`runtime.recover_service_workflows` (both default `true`), startup recovers each such top-level run
that was `pending` or `running` through the engine's `executor.recover`, using:

- the exact configured manifest: same name, version and content fingerprint; a run whose manifest
  is no longer configured or changed is left untouched and logged for an operator;
- hooks loaded only from modules under `security.trusted_plugin_prefixes`
  (`WorkflowHookLoader`); a run whose hooks are not trusted is left untouched;
- the node's `recovery_policy`: interrupted nodes retry only when it is `retry`, and the run fails
  closed otherwise.

Child workflows are recovered through their parent. Waiting runs are not resumed by recovery; the
maintenance sweep expires their waits. Runs that an application drives with its own executor have
no owner and are never touched; such applications keep calling `executor.recover(...)` (and
`executor.expire_pause(...)`) themselves. If recovery fails (for example a hook provider cannot be
imported), the service still starts and readiness reports `workflow.recovery` as degraded.

Runs started before this release have no owner and are not recovered automatically; recover them
once with the executor, or let a decision or answer through the API continue them.

### Workflow events

| Event | When |
| --- | --- |
| `workflow.approval.expired` | An approval wait passed its `expires_at` (by a late decision, recovery or the maintenance sweep); the approval node fails. With `reason: tool_changed`, the gated tool changed after the approval was asked for, and the approval node pauses again instead. |
| `workflow.approval.tool_changed` | A gated tool's fingerprint changed between the approval request and the call; carries `previous_fingerprint` and `current_fingerprint`. |
| `workflow.tool.refused` | An approval-required tool step was refused because its arguments are not the call its approval bound (`reason_code` `approval.arguments_mismatch`, `approval.arguments_unbound` or `approval.modification_ignored`). |
| `workflow.input.expired` | An input (clarification) wait was older than `maintenance.clarification_timeout_seconds` when the sweep ran; the asking node fails with `workflow input expired`. |
| `workflow.recovered` | A recovered run continues after a restart. |

## Persistence: restarts, outages, backup and rollback

This section is the single-node contract: one Runtime process per database, with PostgreSQL (and
optionally Redis). The drills in `tests/drills` check every statement here against live
PostgreSQL 17 and Redis 7 containers on each change (see [Running the drills](#running-the-drills)).

### Restart recovery

A process that is killed (SIGKILL, OOM, node loss) leaves only what it had committed. The next
start recovers every unfinished run that is not waiting:

- A run interrupted in a model call calls the model again from its last checkpoint. The step it
  was in is counted once, so repeated crashes do not use up `max_steps`.
- A tool call that completed is replayed from the ledger, never run again. A call interrupted
  while running (ledger `started`) is put to the tool's `reconcile` hook on replay; without one, a
  side-effecting call waits for an operator ([Resolving indeterminate tool
  calls](#resolving-indeterminate-tool-calls)). Keyed tools therefore take effect once, however
  often the process dies: the drills kill five processes in a row in the middle of runs and check
  one ledger record and one external effect per run.
- A run paused for approval or clarification stays paused and is resumed by whichever process
  receives the decision; its approval request, ledger and events are in the database.
- A conversation turn paused for approval resumes on the new process. Since 0.2.0b3 a turn that
  was streaming when the process died follows its recovered run: `ConversationService.recover()`
  settles it from the run's outcome (completed, paused, failed or cancelled), and only a turn whose
  run is gone ends as `failed` with `error_type: InterruptedResponse` (retryable); see
  [conversation turns](#conversation-turns-streaming-approvals-and-input). The run does not repeat
  its tool effects.
- A workflow run started through the HTTP API is recovered as in [Workflow
  recovery](#workflow-recovery). An agent node with `recovery_policy: retry` starts a new agent
  run; the interrupted agent run is recovered too and completes from its own ledger, but the
  retried attempt makes its own tool calls. A retried node is at-least-once: declare `retry` only
  for nodes whose tools are idempotent or reconcilable.

**Recovery is single-node.** `Runtime.recover()` (run at start when
`runtime.recover_incomplete_runs` is `true`) has no lease or owner on a run: enable
`recover_incomplete_runs` on exactly one process per database (or schema), and set it to `false`
on every other replica. Recovery leases for several replicas are planned for 0.3.

A second process that recovers the same database by mistake, or that starts while another still
serves it, does not fail its start or the runs, but it can repeat work:

- When both processes rewind the same interrupted checkpoint, one rewind loses the version check
  (`RunConflictError`); that process logs `agent_run_recovery_skipped` and leaves the run to the
  other.
- When both drive a run, the drive whose checkpoint write loses its version check, or whose event
  loses its sequence number to the other's (a unique violation on the events table, raised as
  `RunConflictError`), logs `agent_run_superseded` and stands down without touching the run.
- Ledger reservations keep a tool call to one execution, but the model call may be made twice
  before the losing drive stands down.

Do not overlap old and new processes during a deploy for longer than the drain.

### Database outages

Store calls are bounded, so an unreachable or unresponsive store fails fast instead of hanging a
request, a run or a readiness probe:

| Setting | Default | Bound |
| --- | --- | --- |
| `storage.postgres_connect_timeout_seconds` | `10` | Opening a PostgreSQL connection. |
| `storage.postgres_command_timeout_seconds` | `60` | One PostgreSQL store command; `null` waits indefinitely. Migrations are not held to it. |
| `storage.redis_socket_timeout_seconds` | `10` | Connecting to Redis and one Redis command; `null` waits indefinitely. |

While PostgreSQL (or a Redis run store) is down:

- `/health/ready` returns 503 with the store's dependency `down` (`store.run`, `store.event`, ...)
  and listed in `failing`, within `runtime.readiness.probe_timeout_seconds`. A Redis cache
  (`cache.redis`) is reported down but is optional: cached calls fall through to the tool after
  the socket timeout.
- A store call fails with `StoreUnavailableError` (`kind: unavailable`, `retryable`), and the API
  answers **503** with `Retry-After`, never a driver exception. Starting a run, deciding an
  approval or answering a turn during the outage is refused this way; retry it once the store is
  back.
- A run in flight keeps its last checkpoint. It is not failed: the process drives it again from
  that checkpoint once the store answers (retrying with backoff from 0.5 to 30 seconds), with the
  same caller credentials, and `runtime.wait` follows it. Completed tool calls are replayed from
  the ledger. If the process stops first, the next start recovers it.
- When the store returns, the connection pool reconnects without a restart. A lost PostgreSQL
  server leaves every pooled connection dead; the first call that meets one fails with
  `StoreUnavailableError` and the pool replaces the rest, so one request fails rather than one per
  pooled connection.
- A process that starts while PostgreSQL is down fails its start with `StoreUnavailableError`
  after the connect timeout; the orchestrator restarts it.

A write interrupted by the outage may or may not have been applied: a run's checkpoint that was
written is found by its version check, and a tool call that may have run is `started` in the ledger
and is reconciled. Event and audit writes interrupted by an outage can be lost with the request
that made them.

Run stores and the stores that reference runs belong together: `event_store`, `approval_store` and
`tool_execution_store` `postgres` require `run_store: postgres`, since their rows reference the run
in PostgreSQL. Configuration validation rejects other combinations.

### Failover

A single node sees a primary failover as a restart of its database: every connection drops, and the
server comes back (at the same address) with what it had committed. The drills restart the
PostgreSQL container under load and check that nothing committed is lost, the pool reconnects, the
run in flight completes once and a paused run keeps its pending approval.

Replica promotion and its guarantees are the database operator's concern. What the Runtime needs:

- A stable endpoint in `postgres_dsn` (a DNS name, virtual IP or proxy that follows the primary);
  the pool reconnects through it on the next call.
- Synchronous replication (or a managed service with zero data loss on failover) if no committed
  checkpoint may be lost. With asynchronous replication, the last transactions before a failover
  can be lost: a run's checkpoint can fall behind its ledger (the call replays from the ledger), a
  tool call can be missing from the ledger although it took effect (reconcile with the external
  system), and an approval decided just before can be pending again.
- A pooler in front of PostgreSQL in session mode, or one that keeps startup parameters when
  `postgres_schema` is set (see [Sharing a database](#sharing-a-database-postgres_schema)).

### Backup and restore

Back up the Runtime's database (or its `postgres_schema`) as a whole: runs, events, audits,
approvals, artifacts metadata, the tool-execution ledger, conversations, workflow checkpoints,
memory, analytical graphs, work items, MCP OAuth tokens, token revocations and the
`algen_agent_runtime_schema_migrations` table. They reference each other (a ledger record or an
approval refers to its run), so back them up in one snapshot, never table by table. S3 artifact
blobs and a Redis run store need their own backups; a Redis run store has no ledger or approvals of
its own, so prefer PostgreSQL for anything that must be restored.

A logical backup with `pg_dump` reads one consistent snapshot and can run while the Runtime serves:

```bash
pg_dump --format=custom --file=runtime.dump "$DATABASE_URL"
```

For point-in-time recovery use the database's base backups and WAL archiving (or the managed
service's equivalent) instead; the same restore steps apply.

To restore:

1. Stop the Runtime (or point it elsewhere): two processes must not drive the same runs.
2. Restore into an empty database:
   `createdb runtime_restored && pg_restore --no-owner --exit-on-error -d runtime_restored runtime.dump`.
3. Start the Runtime with `postgres_dsn` pointing at the restored database. Startup applies any
   newer migrations, recovers unfinished runs and serves; paused runs keep their approvals, ledger
   and events and resume on a decision.
4. Reconcile what happened after the backup was taken. The external effects of tool calls made
   after the snapshot are not in the restored ledger, so a recovered run may make them again unless
   the tool's own idempotency key or `reconcile` hook prevents it; approvals decided after the
   snapshot are pending again; runs started after it do not exist. List the restored
   `indeterminate` and `started` calls with `GET /v1/tool-executions` and settle them first.

The drill `tests/drills/test_backup_restore.py` takes a dump of a live database with a paused run,
restores it into a new database and resumes the run there.

### Upgrades and rollback

Migrations are forward-only and additive: each adds tables, nullable columns, indexes or widened
constraints, never drops or rewrites what an earlier release reads. Stored JSON (run state, tool
results, approval requests) is written so the previous release can read it, so:

- **Upgrade:** start the new release. It applies the missing migrations under an advisory lock
  (concurrent starts wait for one another) and carries on what the previous release left. The
  drills do this for two previous releases: the last `0.1` release (`0.1.0a23`, migrated through
  `016`) and the release before this one (`0.2.0b3`, through `022`). Each starts on an empty
  database and pauses a run; the current code then applies the newer migrations and resumes the
  run.
- **Rollback:** stop the new release and start the previous one on the same database. Leave the
  newer migrations in place: the previous release ignores migration rows it does not know and does
  not read the new columns or tables. The drills roll back to `0.1.0a23` and to `0.2.0b3` after
  the current code has migrated and written, and read, list and resume the current code's runs
  there.

The upgrade guide for each release line is [Upgrading](upgrading.md).

| Migration | Since | Change | Safe to leave on rollback |
| --- | --- | --- | --- |
| `015_approval_agent.sql` | `0.1.0a18` | Nullable `agent` column and an index on approvals. | Yes; `0.1.0a17` does not read it. Approvals created by the previous release have no `agent`. |
| `016_resource_bounds.sql` | `0.1.0a18` | Per-tenant storage usage table, triggers that keep it current on artifact, memory and learned-memory writes, and retention indexes. | Yes; `0.1.0a17` does not read the usage table, and its writes still fire the triggers, so usage stays current. |
| `017_approval_tool_fingerprint.sql` | `0.2.0b1` | Nullable approval columns `tool`, `tool_version`, `tool_fingerprint`, `arguments_sha256`, `rationale` and `status_reason`. | Yes; the previous release does not read them, and the approval JSON keeps its earlier shape. Approvals created by the previous release have none and run without a fingerprint check. |
| `018_learned_memory_vectors.sql` | `0.2.0b1` | Learned-memory vector table for semantic and hybrid recall (`real[]`, no extension needed). | Yes; the previous release does not read it. Vectors of records it corrects or deletes are not ranked, and the next maintenance sweep of the new release removes them. |
| `019_session_owners.sql` | `0.2.0b2` | Session owner table (`tenant_id`, `session_id`, `user_id`, `expires_at`); gives each existing session that has memory to the user of its earliest run. | Yes; the previous release does not read it, but it does not check owners either. Sessions first used while rolled back have no owner until the new release's next run claims them. |
| `020_approval_decided_by.sql` | `0.2.0b2` | Nullable approval columns `decided_by`, `decided_at` and `comment`: who decided a run's approval, when, and their note. | Yes; the previous release does not read them, and the approval JSON keeps its earlier shape. Approvals it decides while rolled back record no approver. |
| `021_user_data_indexes.sql` | `0.2.0b3` | Indexes on runs by `(tenant_id, user_id)` and on session owners by `(tenant_id, user_id)`, for erasing or exporting one user's data. | Yes; the previous release does not use them. On a large runs table, create `algen_agent_runtime_runs_user_idx` with `CREATE INDEX CONCURRENTLY` (same definition) before upgrading: the migration then finds it and takes no long write lock. |
| `022_run_turn_index.sql` | `0.2.0b3` | Partial expression index on runs by `(tenant_id, conversation_id, turn_id)`, for conversation recovery (`find_by_turn`). | Yes; the previous release does not use it. On a large runs table, create `algen_agent_runtime_runs_turn_idx` with `CREATE INDEX CONCURRENTLY` (same definition) before upgrading, for the same reason. |

Restore from backup instead of rolling back only when a release's notes say a migration is not
backward compatible; none is so far. Take a backup before every upgrade.

### Running the drills

`scripts/integration-tests.sh` starts throwaway PostgreSQL and Redis containers and exports their
names (`ALGEN_TEST_CONTAINER_ENGINE`, `ALGEN_TEST_POSTGRES_CONTAINER`,
`ALGEN_TEST_REDIS_CONTAINER`) so the outage, failover and backup drills can pause, restart and exec
into them:

```bash
scripts/integration-tests.sh tests/drills -m drill                     # every drill but the soak
ALGEN_DRILL_SOAK_RUNS=200 scripts/integration-tests.sh tests/drills -m soak -s
```

Drills that need a container or the previous release's git tag skip without them. The soak drill
mixes tool-calling runs, approvals and conversation turns at `ALGEN_DRILL_SOAK_CONCURRENCY`
(default 20) and checks that every run ends once, the pool stays within its maximum and is
released, no task is left behind and traced memory growth stays under
`ALGEN_DRILL_SOAK_MAX_GROWTH_MB` (default 64). It lifts the mock provider's request rate limit
(600 a minute by default), which would otherwise pace it. Local runs (Apple Silicon laptop,
PostgreSQL 17 and Redis 7 in podman, pool of 10, concurrency 20; a tool-calling run, an approval
round trip or a conversation turn per item):

| Items | Seconds | Items/s | p50 | p95 | Max | Pool peak | Traced growth |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 200 | 10.2 | 19.6 | 0.99 s | 1.30 s | 1.42 s | 10 of 10 | 0.34 MB |
| 1000 | 53.7 | 18.6 | 1.05 s | 1.39 s | 1.63 s | 10 of 10 | 1.17 MB |

Every item ended completed with its effect once, the pool waited at its maximum without errors and
was released, and no task was left. The item latency is mostly the drill's own polling. A longer
run is under [Soak](#soak).

## Performance and capacity evidence

The performance suite (`tests/perf`, marker `perf`) measures the Runtime itself: a deterministic
model that answers at once (or after a fixed simulated latency) and a no-op tool, so what is left
is the Runtime's own work (planning, policy, the tool executor and ledger, events, checkpoints,
audit and the stores). It is skipped unless selected:

```bash
scripts/integration-tests.sh tests/perf -m perf -s        # overhead, load, noisy neighbour
ALGEN_DRILL_SOAK_RUNS=5000 scripts/integration-tests.sh tests/drills -m soak -s
```

Each test prints one `PERF {json}` line (and appends it to `ALGEN_PERF_RESULTS` when set). Knobs:
`ALGEN_PERF_ITERATIONS` (overhead runs per shape, default 300), `ALGEN_PERF_MODEL_DELAY_MS`
(simulated model latency in the load and noisy-neighbour tests, default 50),
`ALGEN_PERF_LOAD_RUNS_PER_CLIENT` (default 10), `ALGEN_PERF_POOL_MAX` (default 20),
`ALGEN_PERF_B_RATE`, `ALGEN_PERF_A_CLIENTS` and `ALGEN_PERF_NOISY_SECONDS`.

**Measured on 2026-11-15** at `0.2.0b3` (`3576a0a`) plus the suite, on one laptop: Mac17,3 (Apple
M5, 10 cores, 16 GB), macOS 27.0.1, Python 3.12.0, one Runtime process on the host; PostgreSQL
17.11 and Redis 7.4.12 (`postgres:17-alpine`, `redis:7-alpine`) in podman 6.0.2, whose VM has 2
CPUs and 3.8 GB shared by both stores (and, at times, other test containers). PostgreSQL is
reached over the VM's port forwarding, so its round trips are slower than on a dedicated server.
These are baselines to compare releases against and a starting point for sizing, not a benchmark
of production hardware: run the suite on yours.

### Overhead per step and per tool call

Runs one at a time through `runtime.run` (in process, no HTTP), 300 per shape after 30 warm-up
runs. Run time in milliseconds, p50 / p95:

| Stores | Direct answer (1 model call) | 1 tool step | 5 tool steps | 1 step, 8 parallel tool calls | Per step | Per extra parallel tool call |
| --- | --- | --- | --- | --- | --- | --- |
| In memory | 1.85 / 3.03 | 3.60 / 4.01 | 11.23 / 13.34 | 17.09 / 37.09 | **1.88 / 2.06** | **1.93 / 4.73** |
| PostgreSQL (every store) | 50.44 / 72.81 | 83.85 / 111.95 | 194.07 / 247.38 | 224.96 / 375.57 | **28.73 / 34.91** | **20.16 / 37.66** |

A step is a model call that asks for a tool, the tool call, and their checkpoints, events, ledger
and audit records: per step = (5 tool steps - direct answer) / 5. Per extra parallel tool call =
(8 calls - 1 call) / 7. Calling the same model and tool directly, without the Runtime, takes
0.006 ms and 0.0001 ms. The Runtime's overhead is therefore about 2 ms per step in memory and
about 30 ms per step on PostgreSQL, almost all of it durable writes; a real model call (typically
0.5 to 5 s) dominates either.

### Throughput and memory under load

`concurrency` clients each create a run with `POST /v1/runs` and wait for it, back to back, on
PostgreSQL (every store) with session memory on Redis, a pool of 20 and a simulated model latency
of 50 ms. Each run is a tool step and an answer: two model calls and one tool call.

| Concurrency | Runs | Seconds | Runs/s | p50 | p95 | p99 | Errors | Pool peak | Peak RSS |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 50 | 500 | 11.1 | 45.0 | 1.06 s | 1.54 s | 1.61 s | 0 | 20 of 20 | 95 → 113 MB |
| 200 | 2000 | 50.6 | 39.5 | 4.70 s | 7.22 s | 7.67 s | 0 | 20 of 20 | 113 → 119 MB |

Throughput levels off at about 40 to 45 such runs a second (about 90 model calls and 45 tool calls
a second) with the pool at its maximum: PostgreSQL writes are the limit on this setup. More
concurrency then adds queueing, not throughput (200 in flight / 40 a second is about 5 s per run).
Every run completed, and the process's peak memory grew by under 25 MB from 50 to 200 runs in
flight.

### Noisy neighbour

Tenant B creates five runs a second for 20 seconds and waits for each; tenant A runs 150 clients
that create runs back to back and, when refused, retry after 100 ms whatever `Retry-After` says.
Same stores and run shape as the load test; no provider `max_concurrency` was set (before
0.2.0b5 the setting was not enforced at all). Each phase starts a fresh process.

| Phase | B p50 | B p95 | B p99 | B errors | A accepted | A refused (429) |
| --- | --- | --- | --- | --- | --- | --- |
| Baseline: B alone | 207 ms | 276 ms | 278 ms | 0 | – | – |
| A floods, no admission limits | 3,686 ms | 5,618 ms | 5,751 ms | 0 | 1,051 | 0 |
| A floods, per-tenant admission limits | 230 ms | 316 ms | 336 ms | 0 | 241 | 31,725 |

The limits in the third phase are the [API admission limits](#api-admission-rate-limiting-and-concurrency-quotas):

```yaml
api:
  rate_limiting:
    enabled: true
    default_rate_per_minute: 6000
    default_burst: 200
    max_concurrent_run_requests_per_tenant: 10
    route_overrides:
      run_create: {rate_per_minute: 600, burst: 20}
```

Without them, A's runs take the provider's 20 call slots, the pool and the event loop, and B's
latency grows about twentyfold (no errors: B's runs wait). With them, A gets 10 runs a second and a
429 for the rest, and B's p95 stays within 15 % of its baseline (the test's bound is twice the
baseline p95 or the baseline plus 200 ms, whichever is larger). Admission limits are the Runtime's
per-tenant control: there is no per-tenant cap on runs already executing, and provider
`max_concurrency` (when set) and the PostgreSQL pool are shared. In a multi-tenant deployment, enable
`api.rate_limiting` with a `run_create` rate per tenant below the process's sustained capacity.

### Soak

The soak drill ([Running the drills](#running-the-drills)) with `ALGEN_DRILL_SOAK_RUNS=5000`, on
PostgreSQL (every store), a pool of 10 and concurrency 20; 4,000 runs (3,000 with a tool call,
1,000 approval round trips) and 1,000 conversation turns:

| Items | Seconds | Items/s | p50 | p95 | Max | Pool peak | Traced growth |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 5000 | 292.9 | 17.1 | 1.11 s | 1.69 s | 5.34 s | 10 of 10 | 4.07 MB |

Every item completed with its effect exactly once, no run was left active, the pool stayed within
its maximum and was released, and no task was left behind. Traced Python memory grew by 4 MB over
about 4,500 items after the warm-up. This is minutes; the [long soak](#long-soak-hours) below runs
the service image for hours, and the production window in the
[stability evidence](ga-criteria.md#stability-evidence) is the longer test.

### Long soak (hours)

`scripts/long-soak.sh` runs the service image from the `Dockerfile`, unchanged, for hours under
mixed HTTP load on PostgreSQL 17 and Redis 7 containers, restarting it along the way, and checks
at the end that nothing was lost, duplicated or left behind. What it runs, records and checks is in
[`tests/perf/long_soak/README.md`](../tests/perf/long_soak/README.md):

```bash
SOAK_SECONDS=21600 PYTHON="$(command -v python)" scripts/long-soak.sh /tmp/soak-6h --workers 4 --chat-workers 2
python tests/perf/long_soak/report.py /tmp/soak-6h
```

**Measured on 2026-11-17** at `0.2.0b5` (`da83204`), six hours of load, on the laptop above
(Mac17,3, Apple M5, 10 cores, 16 GB, macOS 27.0.1); the Runtime, PostgreSQL 17.11 and Redis 7.4.12
in podman 6.0.2, whose VM has 2 CPUs and 3.8 GB for all three. Three tenants, each with 4 clients
doing the mixed work and 2 users chatting, and a noisy fourth tenant of 60 clients flooding for 10
minutes in every 40. Every invariant held:

- **Work**: 274,696 operations succeeded, 12.7 a second: 71,582 runs (30,294 followed over SSE,
  17,416 paused for an approval, 6,930 cancelled mid-way, 6,084 slow runs), 8,693 workflows,
  76,094 conversation turns (15,094 with an approval, 3,611 cancelled) and 17,241 artifact
  uploads read back. The noisy tenant was refused 3,043,890 times by admission control while 10,862
  of its runs were accepted; the other tenants' p95 moved by at most 22 ms (cancels, 15 to 37 ms).
- **Restarts**: 10 stops with SIGTERM (graceful drain in 8 to 15 s, exit 0, ready again after 9
  to 17 s), 4 kills with SIGKILL (ready after 1.5 to 1.8 s) and one PostgreSQL restart (back in
  0.5 s, the Runtime ready 1.5 s later). Clients retried and followed their streams again with
  `Last-Event-ID`. All 236 failed attempts fell within a restart, and one stream was cut by a
  restart's drain and noticed 0.7 s after the Runtime was ready again; no operation was lost.
- **Exactly once**: 32,406 write-tool effects, each with its completed ledger record and none
  twice; 14,760 approval decisions, each recorded; 2,654 approvals left alone, each ending its run
  `timed_out`; no tool call left `started`, no run, turn or workflow stuck.
- **Retention**: 72 cycles retired 156,356 runs, 8,690 workflow runs, 4,332 conversations and
  3,287,866 audit events; the sweep deleted each cycle's rows, with their events, approvals and
  ledger records, before the next. The database stayed between 355 and 415 MB, Redis at 13 MB.
- **Resources**: the Runtime's RSS stayed between 106 and 112 MB in every one of its 15 process
  lifetimes, with 23 to 46 open files and 16 to 86 asyncio tasks, and no growth across the six
  hours; Runtime CPU about 19 %.

Latency over the whole soak, including the restarts (the scripted models answer in about 150 ms
and 3 s, so this is the Runtime's own work plus model time):

| Operation | Count | p50 | p95 | p99 |
| --- | --- | --- | --- | --- |
| Run followed over SSE to its end | 30,294 | 594 ms | 791 ms | 903 ms |
| Conversation turn, first streamed text | 71,073 | 410 ms | 669 ms | 798 ms |
| Conversation turn, to its end | 61,000 | 399 ms | 567 ms | 659 ms |
| Turn with an approval, to its end | 15,094 | 591 ms | 803 ms | 912 ms |
| Run paused for an approval | 17,416 | 385 ms | 550 ms | 649 ms |
| Approval decided, run resumed to its end | 14,762 | 195 ms | 320 ms | 404 ms |
| Cancel a running run | 6,930 | 7 ms | 17 ms | 53 ms |
| Workflow with an approval and a tool step | 7,391 | 2.57 s | 3.91 s | 4.23 s |
| Artifact upload and read back | 17,241 | 10 ms | 22 ms | 57 ms |

The longest single operations (13 to 21 s) are the ones caught by a restart, retried until the
Runtime was ready again.

An earlier six-hour run of the same commit line found that a tool call cancelled at the wrong
moment could stay `started` and keep its run from retention (eight in about 7,000 cancellations);
it is fixed in `0.2.0b5` ([Cancellation](#cancellation)), and this run is the one after the fix.

### Capacity guidance (single node)

- **Runs in flight** = arrival rate x run duration, and run duration is mostly model time: 5 runs
  a second of 20 s each is 100 runs in flight. The measured memory cost of a run in flight is
  small (above); what limits concurrency is the shared provider slots
  (`providers.<name>.max_concurrency` when set), the PostgreSQL pool
  (`storage.postgres_max_pool_size`, default 10) and the model provider's own rate limits.
- **Durable write budget.** On PostgreSQL, budget about 30 ms of Runtime time per step and expect
  a ceiling of roughly 40 two-step runs a second per process with a pool of 20 on hardware like the
  above. Plan to run at no more than half of the ceiling you measure on your own hardware.
- **Pool size.** Raise `postgres_max_pool_size` to 20 or 30 for more than about 50 runs in flight,
  and keep PostgreSQL `max_connections` above the pool size plus maintenance and admin
  connections. A pool that sits at its maximum for minutes means writes are queueing.
- **Provider concurrency.** Set `max_concurrency` per provider to what the provider account
  allows; calls beyond it (plain calls and open streams) wait for a slot, whichever tenant they
  belong to. It is enforced since 0.2.0b5 and only when set: without it a provider takes any
  number of concurrent calls, as before.
- **Tenants.** Enable `api.rate_limiting` (above) and storage quotas
  ([Storage quotas](#storage-quotas)) whenever tenants do not trust each other.
- **Scaling.** Scale the one process vertically and move PostgreSQL to a dedicated server before
  anything else; more than one Runtime process per database is experimental
  ([deployment scope](production-readiness.md#deployment-scope)).

## SLOs, alerts and runbooks (single node)

Since `0.2.0b5` the Runtime records run-level OpenTelemetry metrics and ships Grafana dashboards
and Prometheus alert rules built on them (`deploy/observability`, also in the sdist). The service
objectives below are the ones those rules and dashboards measure.

### Service level objectives

Objectives for a single-node deployment, measured monthly. They cover what the Runtime controls;
model provider latency and errors are reported separately (the models dashboard). Each target sits
well inside what the [performance suite](#performance-and-capacity-evidence) measured on the
laptop setup above, so a deployment that misses one has a problem to find rather than a target
that was never reachable. Re-run the suite on your own hardware and keep the targets only if they
hold there too.

| Objective | Target | Measured basis | Signal |
| --- | --- | --- | --- |
| Readiness | `/health/ready` answers 200 for 99.9 % of one-minute probes, outside announced maintenance | Readiness goes down only while a required store is down ([Database outages](#database-outages)) | Readiness probe (blackbox exporter or the orchestrator's probe) |
| Run admission | 99.9 % of `POST /v1/runs` answered without a 5xx (429 and 413 are excluded: they are the limits working); p95 under 250 ms | Admission is a run row and a `run.started` event; a whole direct-answer run, model call included, takes 73 ms at p95 on PostgreSQL, and no request failed in the load and noisy-neighbour tests | `algen_agent_runtime_api_requests_total` and `algen_agent_runtime_api_request_duration_seconds` with `method="POST", route="/v1/runs"` |
| Runtime overhead | p95 of Runtime time per step (run time minus model and tool time) under 100 ms on PostgreSQL | 34.9 ms per step at p95 on PostgreSQL, 2.1 ms in memory | `agent.run` and model/tool spans (OTLP), or the overhead benchmark per release |
| Runs not lost | Every run that was started ends, pauses or is recovered after a restart; no paused run or approval lost | 5,000 soak items each completed exactly once with no run left active; the restart drills | `runs_started_total` against `runs_finished_total` and `runs_paused`; persistence drills per release |
| Recovery | Incomplete runs driven again within 60 s of a restart | Recovery runs once at start-up, before the API accepts work; the restart drills | `algen_agent_runtime_run_recoveries_total{trigger="restart"}`; the restart drills per release |

Burn-rate alerts for run admission page when the error budget (0.1 % a month) is being spent 14.4
times too fast over both 5 minutes and an hour, and open a ticket at 6 times over 30 minutes and
6 hours. The latency objective opens a ticket after 10 minutes over 250 ms.

### Metrics, dashboards and alerts

**Exporting.** Set `telemetry.otlp_metrics_endpoint` to an OTLP/HTTP metrics endpoint
([Traccia](#traccia) has the details), or install your own meter provider before the Runtime
starts. Every metric below is recorded only when a meter provider is installed. To get them into
Prometheus, send them through the OpenTelemetry Collector:

```yaml
receivers:
  otlp:
    protocols:
      http: {}
exporters:
  prometheus:            # scraped by Prometheus at :8889/metrics
    endpoint: 0.0.0.0:8889
    resource_to_telemetry_conversion: {enabled: false}
service:
  pipelines:
    metrics:
      receivers: [otlp]
      exporters: [prometheus]
```

or to Prometheus's own OTLP receiver (`--web.enable-otlp-receiver`, Prometheus 3). Either keeps
the default name translation the dashboards and rules expect: dots become underscores, the unit
is appended (`_seconds`), counters end in `_total`, and `service.name` becomes the `job` label.
`prometheus_name()` in `algen_agent_runtime.observability.metrics` gives the translated name of
any metric.

**Dashboards.** `deploy/observability/grafana/` holds two dashboards (Grafana 10 or later, a
Prometheus data source):

- `algen-runtime-overview.json`: runs started and finished by status and reason, run duration,
  runs executing and paused, recoveries and resumes, approvals and approval wait, HTTP requests by
  status, run admission latency and errors against the SLO, 429 rejections, authentication
  failures, the PostgreSQL pool, store outages, event backpressure, conversation turns and
  workflow runs.
- `algen-runtime-models-tools.json`: model calls, errors, latency and tokens by provider and
  model; tool calls, failures, latency and guard refusals by tool; policy denials and errors.

Import each in Grafana (Dashboards, New, Import, upload the file, pick the Prometheus data
source), or provision them from the folder with a dashboard provider. Both have a `datasource`
and a `job` variable (the Runtime's `service.name`).

**Alert rules.** `deploy/observability/prometheus/alerts.yml` is a Prometheus rule file: add it
to `rule_files:` (check it with `promtool check rules`), or load it into a Grafana, Mimir or
Thanos ruler. Route `severity="page"` to whoever is on call, `ticket` to a queue and `security`
to whoever owns authentication. Rules marked `tune` have traffic-dependent thresholds.

| Alert | Severity | Fires when | Runbook |
| --- | --- | --- | --- |
| `AlgenRuntimeStoreUnavailable` | page | Store calls fail because PostgreSQL or Redis is unavailable, for a minute | [Database outages](#database-outages) |
| `AlgenRuntimeServiceUnavailableAnswers` | page | The API answers 503 for a minute | [Database outages](#database-outages) |
| `AlgenRuntimeRunAdmissionErrorBudgetFastBurn` | page | `POST /v1/runs` 5xx ratio over 1.44 % in 5 minutes and in an hour | [Runbooks](#runbooks) |
| `AlgenRuntimeRunAdmissionErrorBudgetSlowBurn` | ticket | `POST /v1/runs` 5xx ratio over 0.6 % in 30 minutes and 6 hours | [Runbooks](#runbooks) |
| `AlgenRuntimeRunAdmissionSlow` | ticket | p95 of `POST /v1/runs` over 250 ms for 10 minutes | [Capacity guidance](#capacity-guidance-single-node) |
| `AlgenRuntimePostgresPoolSaturated` | ticket | The pool at its maximum for 5 minutes | [Capacity guidance](#capacity-guidance-single-node) |
| `AlgenRuntimeAdmissionRejections` | ticket | Sustained 429s on a route class | [Noisy neighbour](#noisy-neighbour) |
| `AlgenRuntimeEventBackpressure` | ticket | A run reached `budget.max_events`, or a subscriber overflowed the history | [Subscribers that fall behind](#subscribers-that-fall-behind) |
| `AlgenRuntimeRunsFailing` | ticket | More than 20 % of runs failing or timing out (declined and expired pauses left out) | [Runbooks](#runbooks) |
| `AlgenRuntimeRunLimitsExceeded` | ticket | An agent's runs keep ending at a limit | [Run limits](#run-limits) |
| `AlgenRuntimeRunsNotFinishing` | ticket | Runs executing but none ending for 30 minutes | [Runbooks](#runbooks) |
| `AlgenRuntimeToolReconciliationRequired` | ticket | A run paused for a tool call an operator must reconcile | [Resolving indeterminate tool calls](#runbook) |
| `AlgenRuntimeApprovalsExpiring` | ticket | Approval requests expiring undecided | [Approval inbox](#approval-inbox) |
| `AlgenRuntimeModelErrors` | ticket | A tenth of one model's calls failing, by error kind | [Runbooks](#runbooks) |
| `AlgenRuntimeModelCredentialsRejected` | page | A provider rejecting the service's credentials (401/403) for 5 minutes | [Runbooks](#runbooks) |
| `AlgenRuntimeToolErrors` | ticket | A quarter of one tool's calls failing | [Runbooks](#runbooks) |
| `AlgenRuntimePolicyErrors` | ticket | A policy raised or timed out | [Boundaries and fail modes](#boundaries-and-fail-modes) |
| `AlgenRuntimeAuthenticationFailures` | security | Failed API authentications over one a second | [Authentication audit events](#authentication-audit-events) |

Readiness is not a metric: alert on the readiness probe failing for more than 2 minutes (page)
with your blackbox exporter or orchestrator. The maintenance sweep and database growth are
watched on PostgreSQL itself ([Maintenance and data retention](#maintenance-and-data-retention)).

**Try it locally.** `algen_agent_runtime_examples/pattern_observability` drives traffic through
the HTTP API and prints the series it recorded, offline; with `--otlp-endpoint`, its
`deploy/compose.yaml` runs an OpenTelemetry Collector, Prometheus with these alert rules and
Grafana with these dashboards (docker or podman). The `job` label is the meter provider's resource
`service.name`: with `telemetry.otlp_metrics_endpoint`, set it through `OTEL_SERVICE_NAME` (or
`OTEL_RESOURCE_ATTRIBUTES`): the provider does not take `telemetry.service_name`, so without it
every Runtime reports as `unknown_service:python`.

**Hosts that embed the Runtime** (no HTTP API) get the same run, model, tool, approval, store,
event, conversation and workflow metrics; only the `api.*` metrics need the API app. Install a
meter provider (or set `telemetry.otlp_metrics_endpoint`) before building the Runtime, since each
component takes its instruments from the global provider when it is built.

#### Metrics reference

Every metric the Runtime records, with its OpenTelemetry name and the name it has in Prometheus.
`RUNTIME_METRICS` in `algen_agent_runtime.observability.metrics` lists the same catalogue in code,
and `tests/unit/test_runtime_metrics.py` checks that the code, this table, the dashboards and the
alert rules agree.

| Metric | Prometheus | Type | Unit | Attributes | What it counts | Since |
| --- | --- | --- | --- | --- | --- | --- |
| `algen_agent_runtime.runs.started` | `algen_agent_runtime_runs_started_total` | counter | `{run}` | `agent`, `run_kind` | Runs started | 0.2.0b5 |
| `algen_agent_runtime.runs.finished` | `algen_agent_runtime_runs_finished_total` | counter | `{run}` | `agent`, `run_kind`, `status`, `reason` | Runs that ended, by final status and reason | 0.2.0b5 |
| `algen_agent_runtime.run.duration` | `algen_agent_runtime_run_duration_seconds` | histogram | `s` | `agent`, `run_kind`, `status` | Time from a run's start to its end, pauses included | 0.2.0b5 |
| `algen_agent_runtime.runs.active` | `algen_agent_runtime_runs_active` | gauge | `{run}` | – | Runs executing in this process now | 0.2.0b5 |
| `algen_agent_runtime.runs.paused` | `algen_agent_runtime_runs_paused` | gauge | `{run}` | `pause_kind` | Runs paused now, by what they wait for (runs this process paused or recovered) | 0.2.0b5 |
| `algen_agent_runtime.run.pauses` | `algen_agent_runtime_run_pauses_total` | counter | `{pause}` | `pause_kind` | Times a run paused, by what it waits for | 0.2.0b5 |
| `algen_agent_runtime.run.resumes` | `algen_agent_runtime_run_resumes_total` | counter | `{resume}` | `pause_kind` | Paused runs that continued, by what they waited for | 0.2.0b5 |
| `algen_agent_runtime.run.recoveries` | `algen_agent_runtime_run_recoveries_total` | counter | `{run}` | `trigger`, `outcome` | Incomplete runs found after a restart or a store outage, by what happened to them | 0.2.0b5 |
| `algen_agent_runtime.approvals.requested` | `algen_agent_runtime_approvals_requested_total` | counter | `{approval}` | `approval_kind` | Approval requests a run or a workflow approval node paused for | 0.2.0b5 |
| `algen_agent_runtime.approvals.resolved` | `algen_agent_runtime_approvals_resolved_total` | counter | `{approval}` | `approval_kind`, `outcome` | Approval requests decided or expired | 0.2.0b5 |
| `algen_agent_runtime.approval.wait.duration` | `algen_agent_runtime_approval_wait_duration_seconds` | histogram | `s` | `approval_kind`, `outcome` | Time from an approval request to its decision or expiry | 0.2.0b5 |
| `algen_agent_runtime.model.calls` | `algen_agent_runtime_model_calls_total` | counter | `{call}` | `provider`, `model`, `purpose`, `outcome`, `error_kind` | Calls to a model provider (each candidate and each retry is a call) | 0.2.0b5 |
| `algen_agent_runtime.model.call.duration` | `algen_agent_runtime_model_call_duration_seconds` | histogram | `s` | `provider`, `model`, `purpose`, `outcome` | Model provider call latency, to the last streamed event | 0.2.0b5 |
| `algen_agent_runtime.model.tokens` | `algen_agent_runtime_model_tokens_total` | counter | `{token}` | `provider`, `model`, `purpose`, `token_type` | Tokens the provider reported, input and output | 0.2.0b5 |
| `algen_agent_runtime.model.tool_calls_invalid` | `algen_agent_runtime_model_tool_calls_invalid_total` | counter | `1` | `provider`, `model`, `cut_off` | Model tool calls whose arguments were not a JSON object, by model | 0.1.0a21 |
| `algen_agent_runtime.model.provider.credentials_rejected` | `algen_agent_runtime_model_provider_credentials_rejected_total` | counter | `{change}` | `provider`, `error_kind` | Times a model provider started rejecting its credentials (once until it accepts them) | 0.2.0b6 |
| `algen_agent_runtime.tool.calls` | `algen_agent_runtime_tool_calls_total` | counter | `{call}` | `tool`, `outcome` | Tool calls through the tool executor, by outcome | 0.2.0b5 |
| `algen_agent_runtime.tool.call.duration` | `algen_agent_runtime_tool_call_duration_seconds` | histogram | `s` | `tool`, `outcome` | Tool call latency through the tool executor (policies, ledger, retries included) | 0.2.0b5 |
| `algen_agent_runtime.tool.refusals` | `algen_agent_runtime_tool_refusals_total` | counter | `{call}` | `tool`, `status` | Tool calls a guard held back (refused, repeated or over_limit) before they ran | 0.2.0b5 |
| `algen_agent_runtime.policy.denials` | `algen_agent_runtime_policy_denials_total` | counter | `{decision}` | `boundary`, `policy` | Policy decisions that denied, by boundary and the policy that denied | 0.2.0b5 |
| `algen_agent_runtime.policy.errors` | `algen_agent_runtime_policy_errors_total` | counter | `1` | `boundary`, `policy`, `fail_mode`, `error_type` | Policy evaluations that raised or timed out, by boundary and fail mode | 0.1.0a18 |
| `algen_agent_runtime.api.requests` | `algen_agent_runtime_api_requests_total` | counter | `{request}` | `method`, `route`, `status_code` | HTTP API requests answered, by route template and status code | 0.2.0b5 |
| `algen_agent_runtime.api.request.duration` | `algen_agent_runtime_api_request_duration_seconds` | histogram | `s` | `method`, `route`, `status_code` | HTTP API time to the response's first byte (an event stream's start) | 0.2.0b5 |
| `algen_agent_runtime.api.admission.rejections` | `algen_agent_runtime_api_admission_rejections_total` | counter | `{request}` | `route_class`, `reason` | Requests refused with 429 by admission limits or the event-stream limit | 0.2.0b5 |
| `algen_agent_runtime.auth.attempts` | `algen_agent_runtime_auth_attempts_total` | counter | `1` | `method`, `outcome`, `reason` | API authentication attempts by method, outcome and failure reason | 0.1.0a17 |
| `algen_agent_runtime.store.unavailable` | `algen_agent_runtime_store_unavailable_total` | counter | `{error}` | `store` | Store calls that failed because PostgreSQL or Redis was unavailable | 0.2.0b5 |
| `algen_agent_runtime.postgres.pool.connections` | `algen_agent_runtime_postgres_pool_connections` | gauge | `{connection}` | `state` | PostgreSQL pool connections in use and idle | 0.2.0b5 |
| `algen_agent_runtime.postgres.pool.max_size` | `algen_agent_runtime_postgres_pool_max_size` | gauge | `{connection}` | – | PostgreSQL pool maximum size | 0.2.0b5 |
| `algen_agent_runtime.events.backpressure` | `algen_agent_runtime_events_backpressure_total` | counter | `{event}` | `kind` | Run events dropped at a run's event limit, and subscribers that fell behind | 0.2.0b5 |
| `algen_agent_runtime.conversation.turns` | `algen_agent_runtime_conversation_turns_total` | counter | `{turn}` | `handler`, `outcome` | Conversation turns answered, by outcome | 0.2.0b5 |
| `algen_agent_runtime.conversation.turn.duration` | `algen_agent_runtime_conversation_turn_duration_seconds` | histogram | `s` | `handler`, `outcome` | Time a conversation turn took to answer or pause | 0.2.0b5 |
| `algen_agent_runtime.workflow.runs.started` | `algen_agent_runtime_workflow_runs_started_total` | counter | `{workflow}` | `workflow` | Workflow runs started | 0.2.0b5 |
| `algen_agent_runtime.workflow.runs.finished` | `algen_agent_runtime_workflow_runs_finished_total` | counter | `{workflow}` | `workflow`, `status` | Workflow runs that ended, by status | 0.2.0b5 |
| `algen_agent_runtime.workflow.run.duration` | `algen_agent_runtime_workflow_run_duration_seconds` | histogram | `s` | `workflow`, `status` | Time from a workflow run's creation to its end, pauses included | 0.2.0b5 |
| `algen_agent_runtime.cache.operations` | `algen_agent_runtime_cache_operations_total` | counter | – | `cache.backend`, `cache.policy`, `cache.namespace`, `cache.scope`, `cache.outcome` | Cache gets and sets by outcome (hit, miss, stored, bypass, oversize, error) | 0.1.0a1 |
| `algen_agent_runtime.cache.operation.duration` | `algen_agent_runtime_cache_operation_duration_milliseconds` | histogram | `ms` | `cache.backend`, `cache.policy`, `cache.namespace`, `cache.scope` | Cache operation latency | 0.1.0a1 |
| `algen_agent_runtime.governance.decisions` | `algen_agent_runtime_governance_decisions_total` | counter | – | `governance.decision`, `governance.reason_code`, `governance.purpose` | Analytical query governance decisions | 0.1.0a1 |
| `algen_agent_runtime.analytics.node.executions` | `algen_agent_runtime_analytics_node_executions_total` | counter | – | `analytics.node.id`, `analytics.node.kind`, `outcome` | Analytical graph node executions | 0.1.0a1 |
| `algen_agent_runtime.analytics.node.duration` | `algen_agent_runtime_analytics_node_duration_milliseconds` | histogram | `ms` | `analytics.node.id`, `analytics.node.kind` | Analytical graph node latency | 0.1.0a1 |
| `algen_agent_runtime.method.executions` | `algen_agent_runtime_method_executions_total` | counter | – | `analytics.method.name`, `analytics.method.version`, `analytics.method.kind`, `outcome` | Analytical method executions | 0.1.0a1 |
| `algen_agent_runtime.model_service.calls` | `algen_agent_runtime_model_service_calls_total` | counter | – | `model_service.name`, `model_service.version`, `model_service.kind`, `outcome` | Model-service calls | 0.1.0a1 |
| `algen_agent_runtime.work.executions` | `algen_agent_runtime_work_executions_total` | counter | – | `work.kind`, `outcome` | Distributed work items a worker executed | 0.1.0a1 |
| `algen_agent_runtime.evaluation.cases` | `algen_agent_runtime_evaluation_cases_total` | counter | – | `outcome` | Evaluation cases run | 0.1.0a1 |

Attribute values:

- `agent`: the agent's name; `run_kind`: `run`, `conversation_turn`, `workflow_step` or
  `delegated` (a `core.subagent` child).
- `status` (runs): `completed`, `failed`, `timed_out` or `cancelled`. `reason`: the `reason` of
  the `run.failed` event (`timeout`, `limit_exceeded`, `approval_rejected`, `approval_expired`,
  `budget_refused`, `continuation_rejected`, `clarification_expired`, `credentials_expired`,
  `timeout_during_recovery`, and since 0.2.0b6 `provider_credentials_rejected`), else the run's `error_type` (`ProviderError`, `VerificationError`,
  ...), else `error`; `none` for a completed run and `cancelled` for a cancelled one (0.2.0b5;
  0.2.0b4 counted a cancellation as `error`). A timed-out run carries its event's reason
  (`timeout`, `approval_expired`, ...).
- `pause_kind`: `approval`, `continuation` (an execution-continuation approval), `clarification`,
  `input` (`core.ask_user`), `reconciliation` or `credentials`. `approval_kind`: `tool`,
  `continuation` or `workflow` (a workflow approval node). `outcome` (approvals): `approved`, `rejected`, `modified` or `expired`.
- `trigger` (recoveries): `restart` (`recover()`) or `store_outage`; `outcome`: `driven`,
  `awaiting_credentials`, `timed_out` or `superseded` (another process took the run).
- Models: `provider` is the registration id, `model` the model name, `purpose` the
  [usage meter](#usage-metering)'s purpose (`step`, `compaction`, or `other` for calls outside
  a run step); `outcome` is `ok`, `error` or `cancelled`, and `error_kind` the provider
  error's kind (`rate_limit`, `timeout`, `unavailable`, `invalid_response`, ...) or `none`. Every
  candidate the router tries and every retry is one call; responses served from the model cache
  are not calls. `token_type` is `input` or `output`. On `model.tool_calls_invalid`, `model` is
  `provider/model`. `model.provider.credentials_rejected` (0.2.0b6) counts a provider once when
  it starts answering 401 (`error_kind: authentication`) or 403 (`authorization`), and again only
  after a call succeeded in between, so `increase(...[5m]) > 0` alerts once per incident rather
  than on every call. The same changes are logged: `model_provider_credentials_rejected`
  (warning, with `provider`, `error_kind` and `status_code`) and
  `model_provider_credentials_accepted` (info) when calls succeed again.
- Tools: `outcome` is `completed`, `failed` (a failure the tool returned or a
  `ToolExecutionError`), `denied` (a policy, missing permission or approval refused it),
  `cancelled` or `error`. `status` (refusals) is the guard's: `refused`, `repeated` or
  `over_limit`. A held call never reaches the executor, so it is in `tool.refusals`, not
  `tool.calls`.
- `boundary` is the policy point (`input`, `before_tool`, `after_model`, ...); `policy` the
  policy that denied (the last one triggered).
- API: `route` is the route template (`/v1/runs/{run_id}`), `unmatched` when none matched;
  `status_code` the status as text. `route_class` (rejections) is `run_create`, `write`, `read`
  or `event_stream`; `reason` is `rate_limit_exceeded`, `concurrency_limit_exceeded`,
  `limiter_error` or `stream_limit_exceeded`.
- `store`: `postgres` or `redis`. `state` (pool): `in_use` or `idle`, summed over the
  process's pools. `kind` (events): `event_limit` (an event dropped at `budget.max_events`),
  `subscriber_lagged` (a live subscriber's queue was full and it read on from history) or
  `stream_overflow` (it fell behind further than the in-memory history keeps).
- `handler` is the conversation handler's name; `outcome` (turns) the turn's: `completed`,
  `failed`, `awaiting_approval`, `awaiting_input`, ... or `cancelled`. `workflow` is the
  manifest name; `status` (workflows) `completed`, `failed` or `cancelled`.

No metric carries a tenant, user, run, session, conversation or approval id, or any content.
Agent, tool, provider, model, policy, workflow and handler names are bounded by what the
deployment registers; a deployment with very many MCP tools can drop the `tool` attribute with a
view in its meter provider. Since `0.2.0b5`, `analytics.node.*` no longer carry
`analytics.graph.id` (one value per execution); the span still does.

The two gauges of runs report this process: `runs.active` counts the drives executing now, and
`runs.paused` the runs this process paused, plus those `recover()` found paused at start-up,
until they continue or end. A host that does not call `recover()` counts only the runs paused
since it started. Durations (`run.duration`, `approval.wait.duration`,
`workflow.run.duration`) include pauses, so a run that waited a day for its approval records a
day.

### Runbooks

Runbooks for the single-node scope:

| Situation | Runbook |
| --- | --- |
| Process crash or restart | Start it again (one process per database): it recovers incomplete runs, keeps paused ones paused and turns interrupted side-effecting calls into indeterminate calls. `run_recoveries_total{trigger="restart"}` shows what it found. [Restart recovery](#restart-recovery) |
| PostgreSQL or Redis down (`AlgenRuntimeStoreUnavailable`, 503s) | Readiness goes down and new work gets 503; work in flight is kept. Restore the store; the process carries on without a restart (`run_recoveries_total{trigger="store_outage"}`). [Database outages](#database-outages) and [Failover](#failover) |
| Indeterminate tool calls (`AlgenRuntimeToolReconciliationRequired`) | Reconcile, resolve or compensate each call. [Runbook](#runbook) |
| Run admission errors or latency (burn-rate and `AlgenRuntimeRunAdmissionSlow` alerts) | Break 5xx down by `status_code`: 503 is a store outage (above); 500 is a bug, so find the `agent_run_failed` or the ASGI error in the logs. For latency, check the pool and the process CPU, then the capacity guidance. [Capacity guidance](#capacity-guidance-single-node) |
| Latency rising with load (`AlgenRuntimePostgresPoolSaturated`) | Check the pool (at its maximum?), provider `max_concurrency` (all slots busy, `model_calls_total{error_kind="rate_limit"}`?) and the process CPU; then add pool, database or provider capacity, or lower admission limits. [Capacity guidance](#capacity-guidance-single-node) |
| Runs failing (`AlgenRuntimeRunsFailing`) | Break `runs_finished_total` down by `reason` and `agent`: `ProviderError` points at the provider (models dashboard), `limit_exceeded` at an agent's limits, `VerificationError` at its verifiers, `PolicyDeniedError` at policies (`policy_denials_total`). The run's narrative (`GET /v1/runs/{id}/narrative`) shows one run in order. |
| Runs not finishing (`AlgenRuntimeRunsNotFinishing`) | Look at model latency and tool latency by tool on the models dashboard: a provider or tool that hangs holds runs until their deadline. Cancel runs that must not wait; lower the tool's `timeout_seconds` or the agent's `budget.max_latency_seconds`. |
| A model failing (`AlgenRuntimeModelErrors`) | By `error_kind`: `rate_limit` (raise the account's limits or lower `max_concurrency`), `authentication` (rotate the key), `unavailable` or `timeout` (the provider; add a fallback model). |
| A provider rejecting its key (`AlgenRuntimeModelCredentialsRejected`, `/health/ready` reason `authentication` or `authorization`) | Replace the key (or grant the model's access) in the secret store and restart or redeploy so the service reads it; runs fail with `reason: provider_credentials_rejected` until then, and retrying does not help. `model_provider_credentials_accepted` in the logs confirms the fix. |
| A tool failing (`AlgenRuntimeToolErrors`) | Check the tool's backend; for side-effecting tools also look for indeterminate calls in `GET /v1/tool-executions`. |
| One tenant crowding out others (`AlgenRuntimeAdmissionRejections`) | Enable or lower that tenant's `api.rate_limiting` and storage quotas. [Noisy neighbour](#noisy-neighbour) |
| Approvals expiring (`AlgenRuntimeApprovalsExpiring`) | Nobody is deciding: check the approval inbox and who gets its notifications, or lengthen `approval_policy.expires_seconds`. [Approval inbox](#approval-inbox) |
| Policy errors (`AlgenRuntimePolicyErrors`) | A policy raised or timed out: fix it, or set its boundary's fail mode deliberately. [Boundaries and fail modes](#boundaries-and-fail-modes) |
| Upgrade, or rollback after a bad upgrade | Back up, start the new release; to roll back, start the previous release on the same database. [Upgrades and rollback](#upgrades-and-rollback) and [Upgrading](upgrading.md) |
| Restore from backup | [Backup and restore](#backup-and-restore) |
| Erase or export one user's data | [Erasing or exporting one user's data](#erasing-or-exporting-one-users-data) |
| Database growing | Enable the maintenance sweep and retention windows. [Maintenance and data retention](#maintenance-and-data-retention) |

## Scopes by route

Every `/v1` route checks the caller's scopes. With `development_headers`, they come from the
`X-Scopes` header (space-separated), along with the tenant from `X-Tenant-ID` and the user from
`X-User-ID`. With `jwt` or `oidc`, they come from the token (see below). No scope is implied. `*`
grants every scope; reserve it for development.

| Scope | Routes |
|---|---|
| `runs:read` | `GET /v1/runs/{id}`, `/narrative`, `/events`; `GET /v1/workflows`, `GET /v1/workflows/runs/{id}`; `GET /v1/artifacts...` (or `artifacts:read`) |
| `runs:write` | `POST /v1/runs`, `DELETE /v1/runs/{id}`, `POST /v1/runs/{id}/approval`, `/clarification`, `/steer`; `POST /v1/workflows/{name}/runs`, `POST /v1/workflows/runs/{id}/approval`, `/input`; artifact upload and delete (or `artifacts:write`) |
| `artifacts:read`, `artifacts:write` | `GET /v1/artifacts...`; `POST /v1/artifacts`, `DELETE /v1/artifacts/{id}` (each accepts the matching `runs:` scope instead) |
| `artifacts:scan` | `PATCH /v1/artifacts/{id}/status` (a scanner's verdict) |
| `artifacts:admin` | from 0.2.0b4, with the read or write scope above: list, read, download and delete another user's artifacts of the tenant, and file uploads under another user's run. Without it a user sees only their own artifacts and those of their runs (see [who may use an artifact](artifacts.md#who-may-use-an-artifact-020b4)) |
| `conversations:read` | `GET /v1/conversations...` (list, one, messages, events, suggestions) |
| `conversations:write` | `POST /v1/conversations`, `PATCH`/`DELETE /v1/conversations/{id}`, `POST .../messages`, `DELETE .../active-response`, `POST .../turns/{turn}/approval`, `/input`, `/credentials`, `/steer` |
| `feedback:read`, `feedback:write` | `GET`, `PUT /v1/conversations/{id}/messages/{message}/feedback` |
| `approvals:read` | `GET /v1/approvals`, `GET /v1/approvals/{id}` (the approval inbox) |
| `approvals:decide` | `POST /v1/runs/{id}/approval` on another user's run, and from 0.2.0b3 `POST /v1/workflows/runs/{id}/approval` on another user's workflow run (with `runs:write`) |
| `runs:admin` | `DELETE /v1/runs/{id}` on another user's run (with `runs:write`) |
| `agents:read` | `GET /v1/agents`, `GET /v1/semantic-layers...`; from 0.2.0b4 the agent UI (`GET /agent-ui`, `/agent-ui/spec`, `/ui`) with `jwt` or `oidc` |
| `agents:admin` | `POST /v1/agents` (from 0.2.0b4; `agents:write` before). A platform scope: the agent catalog is shared by every tenant |
| `tools:reconcile` | every `/v1/tool-executions` route (list, read, reconcile, resolve, resume, compensate) |
| `mcp:read` or `mcp:connect` | `GET /v1/mcp/oauth/servers`, `GET /v1/mcp/servers/{server}/oauth/status` |
| `mcp:connect` (plus `mcp:admin` for a tenant-wide server) | `POST /v1/mcp/servers/{server}/oauth/start`, `DELETE /v1/mcp/servers/{server}/oauth` |
| `mcp:connect`, as the user who started the flow | `POST /v1/mcp/oauth/complete` (since 0.2.0b4) |
| `usage:read` | `GET /v1/storage/usage` |
| `auth:revoke` | `POST /v1/auth/revocations/tokens`, `/subjects` |
| `users:admin` | `GET`, `DELETE /v1/admin/users/{user_id}/data` (export or erase one user's data; see [Erasing or exporting one user's data](#erasing-or-exporting-one-users-data)) |

`/health/live` and `/health/ready` need no scope, and neither does the agent UI with
`development_headers` (a browser sends no identity headers, and on loopback any caller can already
name any identity). A missing scope answers 403 and names it. Development headers are accepted
only when the API binds to a loopback address, unless
`allow_insecure_development_auth: true`. The check covers the host the server really binds:
`algen-agent-runtime serve --host` (and `--port`) re-validates the API settings and exits naming the
setting, and `create_app` refuses API settings that skipped validation (`model_copy(update=...)`).

**Registering agents (`POST /v1/agents`).** The agent registry is one catalog for every tenant:
`GET /v1/agents` lists every agent, and a run resolves an agent by name, taking the highest
version when the request names none. From 0.2.0b4 registering needs `agents:admin` (grant it to
platform operators only), and a registration may add a new name or a version of a name the same
tenant registered over HTTP; a version of an agent the host defined (configuration or
`build_container`) or another tenant registered answers 409. Each registration is audited
(`agent.registered`, the agent's key as `resource_id`). Before 0.2.0b4 any principal with
`agents:write` could register `support@99.0.0` and take over every tenant's `support` runs. In code,
`InMemoryAgentRegistry.register(definition, owner=...)` applies the same rule: the owner of a
name's first registration (None for the host) owns every version of it.

**Runs keep their agent version.** A run records the definition it started with
(`RunState.agent_key`, `name@version`), and from 0.2.0b4 resuming, recovering, composing and
delegating from it use that definition, never a higher version registered since. A run stored
without `agent_key`, or whose version is no longer registered (a deploy replaced it), resolves its
request's `agent` and `agent_version` as before and logs `run_agent_version_not_registered` once.

**Who may act on a run.** `runs:write` lets a user start runs, but acting on a run is its user's:

- `POST /v1/runs/{id}/approval`: the run's user, or a principal with `approvals:decide` (an
  approver working from the `/v1/approvals` inbox). The body's `decision` is `approved`,
  `rejected` or `modified`; `modified_parameters` is required with `modified` and refused
  otherwise (422). From 0.2.0b4 `Runtime.resume` and both approval services refuse any other
  decision with `ValueError` (`check_decision`): before, `pending` or `expired` approved the call.
- `POST /v1/workflows/runs/{id}/approval` (from 0.2.0b3): the user who started the workflow run,
  or a principal with `approvals:decide`; another user, including a service token that only holds
  `runs:write`, gets 403. The workflow decision's `decided_by` is the authenticated principal's
  user id (the body cannot name one). Before 0.2.0b3 any principal with `runs:write` could decide.
  The in-process `WorkflowService.decide` does not check identity.
- `POST /v1/workflows/runs/{id}/input` (from 0.2.0b3): the user who started the workflow run
  only, as for `/clarification`; no scope lets another user answer. Before 0.2.0b3 any principal
  with `runs:write` could answer. The in-process `WorkflowService.provide_input` does not check
  identity.
- `DELETE /v1/runs/{id}` (cancel): the run's user, or a principal with `runs:admin`.
- `POST /v1/runs/{id}/steer` and `/clarification`: the run's user only. Both put text in front of
  the model as the user, so no scope delegates them.

The run's user is the conversation's owner for a conversation turn (another user gets 404, as for
an unknown run) and otherwise the user who started it (another user gets 403 naming the scope
that would allow it). The in-process `Runtime.resume`, `cancel` and `steer` do not check identity:
a host calling them decides who may.

**Who decided.** A decided approval request records `decided_by`, `decided_at` and `comment`, and
`GET /v1/approvals` returns them. Over HTTP `decided_by` is the authenticated principal's user id
(the body cannot name it) and `comment` is the body's optional `comment` (at most 4,000
characters); for a conversation turn it is the conversation's owner, with the rejection `reason` as
the comment. A host that calls `Runtime.resume(run_id, tenant_id, payload, decided_by=user_id)`
itself passes the approver; the payload's `comment` (or `reason`) is recorded with it. Since
0.2.0b5 a credential pasted into the comment is masked (`[REDACTED]`, as `redact_text` masks
one) before the built-in in-memory and PostgreSQL approval services store it; the rest of the note
is kept as written. Expiring an
approved request (`status_reason: tool_changed`) keeps who approved it. PostgreSQL keeps the three
in columns (migration `020_approval_decided_by.sql`); requests decided before it have none. A
custom `ApprovalService` whose `decide` has no `decided_by` and `comment` keywords keeps working:
the Runtime calls it without them, records no approver and logs
`approval_service_records_no_approver` once per service class. Add the two keywords to record it.

**Sessions belong to their user.** A run's `session_id` keys its session memory (and anything
else keyed by the session, such as a `session`-scoped tool-result cache). The built-in memory
stores bind each session to the user who first used it (`SessionOwnership.claim_session`), and the
Runtime refuses a run that names another user's session of the tenant with `NotFoundError` (404
over HTTP), the same answer as for a session that does not exist. A session the Runtime generated
is claimed when its memory is first written. A claim lasts as long as the store keeps the
session's memory (PostgreSQL: `algen_agent_runtime_session_owners`, migration
`019_session_owners.sql`, which gives existing sessions with memory to the user of their earliest
run; Redis: a `...:session:{id}:owner` key with the memory's TTL). A custom `MemoryStore` without
`claim_session` is trusted to isolate users itself.

## API authentication

`api.auth_mode` selects how callers are identified:

| Mode | Use | Verification |
| --- | --- | --- |
| `development_headers` (default) | local development only | Trusts `X-Tenant-ID`, `X-User-ID`, `X-Scopes`. Refused on a non-loopback host unless `allow_insecure_development_auth: true`. |
| `jwt` | one signing key you manage | Bearer JWT verified with the static `env://` `jwt_key`, `jwt_algorithms`, `jwt_issuer` and `jwt_audience`; tenant from `tenant_claim`, scopes from `scopes_claim`. `none` is refused in `jwt_algorithms`. From 0.2.0b4 a token's `*` scope is ignored, as with OIDC, and an asymmetric algorithm (`RS*`, `PS*`, `ES*`, `EdDSA`, the default `RS256` included) without `jwt_audience` logs a warning at startup and is a `JWT_AUDIENCE_MISSING` warning from `check`: the key's issuer may sign tokens for other services, and all of them are accepted. Set `jwt_audience` (and `jwt_issuer`). |
| `oidc` | an OpenID Connect identity provider | Bearer JWT verified against the issuer's published JWKS, with key rotation, claim mapping and the options below. |

`jwt` and `oidc` need the `auth` extra (`PyJWT[crypto]`).

[`algen_agent_runtime_examples/pattern_secured_api`](../algen_agent_runtime_examples/pattern_secured_api/README.md) runs the API in-process
behind `oidc` with a local JWKS stub: scopes from claims, the approval inbox, conversation
ownership, token revocation and an HTTP tool that forwards the signed-in user's credential.

### OIDC issuers and JWKS

```yaml
api:
  host: 0.0.0.0
  auth_mode: oidc
  oidc:
    jwks_cache_ttl_seconds: 300            # how long fetched keys are used
    jwks_min_refresh_interval_seconds: 30  # at most one JWKS fetch per issuer per interval
    http_timeout_seconds: 5
    allow_private_networks: false          # true only for an in-cluster identity provider
    issuers:
      - issuer: https://login.example.com/realms/acme   # exact 'iss'
        # jwks_url: https://login.example.com/realms/acme/protocol/openid-connect/certs
        audiences: [algen-agent-runtime]
        algorithms: [RS256]                # RS*, PS*, ES*, EdDSA only
        leeway_seconds: 30                 # clock skew for exp/nbf/iat, at most 300
        max_token_lifetime_seconds: 900    # optional: refuse long-lived tokens
        required_claims: [azp]             # beyond exp, iss, aud and the subject
        claims:
          subject_claim: sub
          tenant_claim: tenant_id          # or fixed_tenant: acme
          allowed_tenants: []              # optional allowlist
          scope_claims: [scope, scp]
          role_claims: [realm_access.roles, groups]
          role_scopes:
            runtime-operators: [runs:read, runs:write, conversations:read]
            runtime-admins: [auth:revoke]
            runtime-approvers: [approvals:read, approvals:decide, runs:write]
```

- **Discovery.** Without `jwks_url` the Runtime reads `{issuer}/.well-known/openid-configuration`,
  requires its `issuer` to equal the configured issuer, and fetches its `jwks_uri`.
- **Egress.** Discovery and JWKS fetches use the SSRF-safe client: only the issuer host, the
  `jwks_url` host and the issuer's `additional_allowed_hosts` are reachable; private, loopback,
  link-local and metadata addresses are refused unless `allow_private_networks: true`; redirects
  are not followed; responses are capped at `max_jwks_bytes`; `https` is required unless
  `allow_insecure_http: true` (local test providers only).
- **Caching and rotation.** Keys are cached for `jwks_cache_ttl_seconds`. A token whose `kid` is
  unknown triggers a refresh, rate-limited to one per `jwks_min_refresh_interval_seconds` per
  issuer, so random key ids cannot turn requests into identity-provider traffic. If a refresh
  fails the last good keys stay in use; if keys were never fetched the API answers 503.
  Publish a new key in the JWKS before signing with it, and keep the old key published until the
  tokens it signed have expired.
- **Algorithms.** Only the issuer's `algorithms` are accepted. `none` and `HS*` are refused by
  configuration validation; the token's algorithm must also match the key type (RSA: `RS*`/`PS*`,
  EC: `ES*`, OKP: `EdDSA`) and the key's `alg` when the JWKS states one. Symmetric (`oct`) JWKS
  keys are ignored. Tokens must carry a `kid`.
- **Claims.** `exp`, `iss`, `aud` and the subject are required; `nbf` and `iat` are checked when
  present, all with `leeway_seconds` of skew.
- **Claim mapping.** The subject claim becomes the user id. The tenant comes from `fixed_tenant`
  (one-tenant issuers; takes precedence) or `tenant_claim`; a missing, empty or non-string tenant
  is refused (fail closed). Scopes are the union of the `scope_claims` values (a space-separated
  string or a list) and the scopes `role_scopes` grants for each value in `role_claims`. A `*` in
  a token scope claim is dropped; grant the wildcard through `role_scopes` if you really need it.
  Claim names are looked up literally first (namespaced claims such as
  `https://example.com/tenant`), then as dotted paths (`realm_access.roles`).

### Token revocation

Short-lived access tokens (5 to 15 minutes, enforced with `max_token_lifetime_seconds`) are the
primary revocation control. For a token that must stop working sooner, enable the optional check:

```yaml
api:
  token_revocation:
    enabled: true
    store: postgres     # 'memory' is per-process and lost on restart
    require_jti: false  # true refuses tokens without a jti
```

Each verified `jwt` or `oidc` token is then checked, in one store lookup, against a tenant-scoped
`jti` denylist and a per-subject "revoked before" cutoff (tokens whose `iat` is at or before the
cutoff, or that have no `iat`, are refused). A store outage fails closed with 503. Revoke with
the `auth:revoke` scope, within the caller's own tenant:

- `POST /v1/auth/revocations/tokens` `{"jti", "expires_at", "reason"?}` denies the token until
  its `exp` (the entry is purged afterwards; `expires_at` at most a year ahead).
- `POST /v1/auth/revocations/subjects` `{"subject", "revoked_before"?, "reason"?}` refuses every
  token for the subject issued at or before the cutoff (default now, never more than five
  minutes in the future). A cutoff only moves forward.

Both return 404 while revocation is disabled. From Python, use `container.token_revocations`
(`revoke_token`, `revoke_subject`, `state`, `purge_expired`). The PostgreSQL store uses migration
`013_token_revocation.sql`.

Trade-offs: the check costs one indexed lookup per request and makes the store a dependency of
authentication. OAuth token introspection (RFC 7662) is not implemented: it adds an
identity-provider round trip per request (or a cache that brings back the same staleness), and
short lifetimes plus this denylist cover the common cases. A deployment that needs introspection
can run it in a gateway in front of the Runtime.

### Service identity from a trusted proxy (mTLS)

When a TLS-terminating proxy verifies client certificates, it can pass the client's identity to
the Runtime in a header. Off by default:

```yaml
api:
  trusted_proxy_identity:
    enabled: true
    header: x-client-cert-identity
    trusted_proxies: [10.0.0.0/24]       # CIDRs of the proxies, never 0.0.0.0/0
    identities:
      spiffe://acme/ns/jobs/sa/scheduler:
        tenant_id: acme
        user_id: svc-scheduler           # default: the identity string
        scopes: [runs:write, runs:read]
```

The header is honoured only when the request's direct TCP peer is in `trusted_proxies`, and only
for an exact identity listed in `identities`; any other value is refused. The same header from
any other address is refused (and audited as `untrusted_proxy`) even when the request also carries
a valid bearer token. Requests without the header fall through to bearer authentication. The
hook needs `auth_mode: jwt` or `oidc`.

The proxy must overwrite the header on every request and never pass a client-supplied value
through: for example Envoy `request_headers_to_add` with `%DOWNSTREAM_PEER_URI_SAN%` and
`append_action: OVERWRITE_IF_EXISTS_OR_ADD`, or nginx `ssl_verify_client on` with
`proxy_set_header X-Client-Cert-Identity $ssl_client_s_dn;`. The peer address must be the real
TCP peer: `algen-agent-runtime serve` disables uvicorn's `X-Forwarded-For` rewriting when the
hook is enabled; if you run the app under another server, disable proxy-header rewriting there
too. Terminating mTLS in the Runtime itself (uvicorn `--ssl-cert-reqs`) is not mapped to
principals.

### Authentication audit events

| Kind | Name | Data |
| --- | --- | --- |
| Audit | `auth.authenticate`, outcome `failure` | `method` (`jwt`, `oidc`, `trusted_proxy`), `reason`, and when known `issuer`, `kid`, `subject`. Recorded under the verified tenant when the token was verified (`revoked`, `missing_jti`, `revocation_unavailable`), otherwise under tenant `_authentication`. |
| Audit | `auth.authenticate`, outcome `success` | `method`, `issuer`, `kid`, `subject`; only with `authentication_audit.record_success: true`. |
| Audit | `auth.audit.suppressed`, outcome `suppressed` | `count` of failure records dropped by the per-minute cap. |
| Audit | `auth.token.revoked`, `auth.subject.revoked` (outcome `completed`) | `expires_at` or `revoked_before`, `reason`; the actor is the revoking principal. |
| Metric | `algen_agent_runtime.auth.attempts` (counter) | Attributes `method`, `outcome`, `reason`. |
| Log | `authentication failed` (warning) | `auth_method`, `auth_reason`, `auth_issuer`, `auth_kid`. |

Failure reasons: `missing_credentials`, `malformed_token`, `algorithm_not_allowed`,
`unknown_issuer`, `missing_key_id`, `unknown_key`, `keys_unavailable`, `invalid_signature`,
`expired`, `not_yet_valid`, `invalid_issued_at`, `invalid_audience`, `invalid_issuer`,
`missing_claim`, `token_lifetime_exceeded`, `missing_subject`, `missing_tenant`,
`tenant_not_allowed`, `missing_jti`, `revoked`, `revocation_unavailable`, `untrusted_proxy`,
`invalid_service_identity`, `unknown_service_identity`, `invalid_token`.

No record contains the token, its signature or any claim beyond the subject. A `subject` is
recorded only after the signature is verified (or for a trusted proxy's identity); the `issuer`
and `kid` of an unverified token are attacker-controlled and truncated to 256 characters. Failure
records are capped at `authentication_audit.max_failure_records_per_minute` (default 600) per
process; the excess is counted in one `auth.audit.suppressed` record, and the metric and log
still see every attempt. `authentication_audit.record_failures: false` turns the records off (the
metric and log remain). Each request is authenticated and audited once, even when the rate
limiter authenticates it before the route does. Clients get a generic answer (a rejected token is
`invalid bearer token`, 401 with `WWW-Authenticate: Bearer error="invalid_token"`; unavailable
keys or revocation store are 503); the specific reason is only in the audit.

### Model call audit records

Every attempt at a model call in a run step is audited as `model.call`, under the run's tenant and
user, with `resource_id` `<provider>/<model>`. Before, only a completed call was, so a call that
failed, or failed and was retried, left no audit record. Not in 0.2.0b5 or earlier.

| Outcome | When | Metadata |
| --- | --- | --- |
| `completed` | the call answered (once per step, after the output policies, as before) | `step_id`, `usage` (as before); `attempt` (from 1; None when the response came from the model-response cache), `provider`, `model` (the ones that answered), `cache_hit` |
| `retried` | the attempt failed with a retryable error and the run retries it (the `model.retrying` run event follows) | `step_id`, `attempt`, `max_attempts`, `provider`, `model`, `error_kind`, `error_type`, `usage` |
| `failed` | the attempt failed and the call ends: an error that is not retryable, the last attempt, an exhausted budget, a response over the size limit, no healthy candidate | the same as `retried` |

On `retried` and `failed`, `provider` and `model` are the step's first candidate: the first
profile that names both, since the router skips a profile that leaves the choice to capabilities
(the router may also have tried its fallbacks within the attempt). `profile` is that profile's
name; when no profile names a provider and model, no model was called, `provider` and `model` are
None and `resource_id` is `profile:<name>`. `error_kind` is the `ErrorKind` value
(`unknown` for an error that is not a Runtime error), `error_type` the exception's class name,
and `usage` the token usage of a response the Runtime received and then rejected (cut off at the
output-token limit, blocked by a content filter, empty where a schema was required), otherwise
None. The error text is never recorded: a provider's message can quote the prompt or its own
response. A cancelled call is not audited as an attempt. If the audit store fails while a failed
attempt is recorded, the run fails with the store's error, as it does for a completed call.

## Resumable execution budgets

`max_steps`, token, cost, and latency budgets remain important loop and spend controls. For
long-running user goals, enable progressive continuation so a budget boundary becomes a durable
checkpoint instead of a terminal failure:

```yaml
agents:
  - name: operations-agent
    # ...
    max_steps: 24
    budget: {max_tokens: 24000, max_output_tokens: 3000, max_cost_usd: 0.40, max_latency_seconds: 90}
    continuation_policy:
      enabled: true
      automatic_extensions: 1
      step_increment: 24
      token_increment: 8000
      cost_increment_usd: 0.10
      approval_expires_seconds: 1800
```

Runtime grants only the configured automatic extensions. Later boundaries emit the normal
`approval.required` event with `kind: execution_continuation`; approval adds one increment and
resumes the same run, messages, tool receipts, and verification state. This can repeat without an
arbitrary total extension count, but every additional increment remains human-attributed. Rejection
closes the run. Approval and clarification wait time is excluded from the run deadline.

Keep automatic increments small and evaluated. They do not bypass tool policies: external, write,
destructive, and other consequential tools still pause at their own approval boundaries.
Clients should describe saved progress and the next action, not expose internal step counters as the
user-facing answer. Monitor `run.continued`, approval age, total usage, repeated tools, and final
verification outcomes.

Multi-agent workflows use a separate Runtime checkpoint store because their state spans several
child agent runs. Runtime provides `list_recoverable()` and `executor.recover(...)`; the embedding
host must reconstruct the trusted manifest and hook registry during startup. Recovery never guesses
whether an interrupted node is safe: nodes default to `recovery_policy: fail` and must opt into
`retry`. Do not enable retry for an external side effect without stable idempotency and a provider
reconciliation path.

Parent/child composition requires the host to rebuild a `WorkflowRegistry` containing the exact
trusted manifest versions and hook registries before recovery. Each child has its own checkpoint and
inherits tenant, user, conversation, turn, root, and correlation lineage. Runtime rejects recursive
ancestry and excessive nesting. Alerts and support tooling should display both parent and child IDs.

First-class workflow approval nodes persist the proposed secret-free review context and parameters,
expiry, and final attributed decision in that checkpoint store. Configure `workflow_store: postgres`
when approvals must survive process replacement. Runtime fails an expired approval closed when it is
decided or recovered; schedule deployment-owned recovery/maintenance if expiry must take effect while
there is no operator or startup traffic. Alert on approval age and never place secrets or expiring
download URLs in approval state.

For outbound email, use the SMTP or Gmail toolkit from algen-agent-tools ([Email](email.md)). Resolve SMTP credentials
from the deployment secret manager, require TLS outside explicitly permitted loopback development,
and persist the tool-execution ledger. A transport failure after submission is indeterminate; do not
retry automatically. Reconcile with the provider using the stable Message-ID/idempotency key before
an operator resolves or repeats the send.

Conversation presentation is independent of telemetry. Use `business` for end-user deployments and
`developer` for controlled diagnostic environments. `show_technical_details` governs typed SQL/raw
table disclosures; supporting dashboards should render the Runtime `details` block collapsed when
`technical_details_expanded` is false. These controls do not remove traces, audit events, or internal
logs. Do not let untrusted end users override them without an authorization policy.

Agent identity is stable across definition versions. Runtime spans and Traccia run identity use the
unversioned agent name in `agent.id` and `gen_ai.agent.id`; `agent.version` and
`gen_ai.agent.version` carry the selected version. `agent.definition.id` contains the versioned
`name@version` key for reproducibility. Policies and long-lived dashboards should scope by
`agent.id`, never by `agent.definition.id`.

## Usage metering

A deployment that bills or rations model use passes a `UsageMeter` to
`build_container(settings, usage_meter=...)`. The model router reserves before every provider
dispatch and settles afterwards, so agent steps, retries, fallbacks, schema repairs, streamed calls
and history compaction are all charged; a cached model response makes no call and is not charged.
See [Agent tool behaviour](agent-tooling.md#metering-model-calls) for the protocol and an example.

| Signal | Where | Meaning |
| --- | --- | --- |
| `budget.refused` event | run events | The meter raised `MeterRefusedError`; `data.reason` is its message, `data.provider` the provider registration id and `data.model` the model whose reservation it refused. Never `RunRequest.metadata` values. |
| `run.failed` event with `reason: budget_refused` | run events | The run that the refusal ended; `data.error` repeats the reason, which is also `RunState.error`. |
| `budget.refused` audit record | audit log | Outcome `refused`, the agent as resource, and `reason`, `provider` and `model` as in the event. |
| `budget.refused = true` | `agent.run` span | Set on the run root whose drive the refusal ended. |

A streamed call that stops after output reached the caller (Stop, a closed client, a provider
error mid-stream) is billed by the provider, so it is settled with an estimate rather than released,
and the router logs `model_stream_settled_with_estimate` (see
[Metering model calls](agent-tooling.md#metering-model-calls)). Only a call that delivered nothing
is released.

A refusal is not a provider error: it is not retried, the router does not try a fallback model, and
it does not count towards the provider's circuit breaker or latency. The run ends `failed`. Alert on
`budget.refused` separately from provider failures. A meter must not raise any other exception from
`reserve` to mean "no": that is treated as an internal error.

## Tool-call guards

The guards in [Agent tool behaviour](agent-tooling.md#tool-call-guards) answer a tool call
without running it, or add a notice to its result. Each leaves a record:

| Guard | Run event | `tool.completed` status | Audit (`action`, `outcome`) | Span |
| --- | --- | --- | --- | --- |
| Schema check | `tool.refused` (`reason_code: tool.schema_invalid`) | `refused` | `tool.call`, `refused` | `agent.tool.call` with `tool.status=refused` |
| Precheck | `tool.refused` (`reason_code: tool.precheck_refused`) | `refused` | `tool.call`, `refused` | `agent.tool.call` with `tool.status=refused` |
| Repeat guard | `tool.repeated` (`reason_code: tool.repeated`) | `repeated` | `tool.call`, `repeated` | `agent.tool.call` with `tool.status=repeated` |
| Call limit | `tool.repeated` (`reason_code: tool.call_limit`) | `over_limit` | `tool.call`, `over_limit` | `agent.tool.call` with `tool.status=over_limit` |
| Wrap-up notice | `tool.wrap_up` (`tool_calls_left`, `reason: steps\|tokens\|model_calls`) | unchanged | `run.wrap_up`, `notified` | `agent.wrap_up.tool_calls_left` on the `agent.step` span (`agent.run` for a parallel reply) |

`tool.refused` also carries `refusal_count` (refusals of that tool so far in the run) and
`refusal_limit_reached` (the note told the model to stop); `tool.repeated` for a call limit
carries `call_limit`. The same values are on the span as `tool.guard.reason_code`,
`tool.guard.refusal_count`, `tool.guard.refusal_limit_reached` and `tool.guard.call_limit`, and in
the audit metadata beside `step_id`. None of them carries argument values. The run narrative lists
the three events. Alert on runs whose `refusal_limit_reached` is true or with many
`tool.repeated` events: the model is stuck on a tool's contract or its instructions.

A held call has the same step events as one that runs: `step.started`, then `tool.started` with
the guard's status (`refused`, `repeated` or `over_limit`) instead of `running`, then the guard's
event and `tool.completed` with that status and its `reason_code`. A consumer that tracks calls
from `tool.started` sees every call. A reply's calls are announced in the order the model sent
them: in a parallel reply every call's `step.started`, then every call's `tool.started`, before
any of them runs, and their results and `tool.completed` events follow in the same order.

## Policy boundaries, fail modes and signed bundles

### Boundaries and fail modes

The Runtime evaluates its policy engine at eleven boundaries. When a policy raises, returns
something other than a `PolicyDecision`, or runs past `policies.evaluation_timeout_seconds`, the
boundary's fail mode decides what happens:

- `closed` refuses the value, exactly as a `deny` decision would (`reason_code: policy.error`).
- `open` skips that policy and lets the boundary's other policies decide; it never skips them.
  A redaction policy that still runs still redacts.

A policy that raises `PolicyDeniedError` has decided; that is a denial, not a policy error, in
either mode.

| Boundary | Evaluated on | A refusal (deny or `closed` error) | Default |
| --- | --- | --- | --- |
| `input` | the run's input; each steering message before it is delivered; (0.2.0b4) each clarification or `core.ask_user` answer, in `resume` | the run fails; a refused answer raises `PolicyDeniedError` from `resume` and the run keeps waiting | `closed` |
| `before_retrieval` | the request text before context is built | the run fails | `closed` |
| `after_retrieval` | loaded conversation history; the built context messages | the run fails | `closed` |
| `before_model` | every model request, compaction included | the run fails | `closed` |
| `after_model` | every model reply's text (with a `response_schema`, a JSON answer parsed: see [verification](verification.md#structured-output-and-guardrails)), a compaction summary | the run fails | `closed` |
| `plan_tool` | each requested tool call, before guards and approval | the call is refused (`tool_policy.on_error`) | `closed` |
| `before_tool` | the call's arguments in the tool executor (agent runs and workflow tool steps); a redaction here also refuses the call | the call is refused | `closed` |
| `after_tool` | the tool's output, before it is recorded, cached or shown to the model | the call fails | `closed` |
| `final_response` | the verified answer (parsed, with a `response_schema`) | the run fails | `closed` |
| `before_memory_write` | conversation memory, learned-memory proposals, working state, loaded skills, compaction archives | the run (or the memory tool call) fails | `closed` |
| `after_memory_write` | the count of messages just written | the run fails (the memory is already written) | `closed` |

A mandatory policy (`authorization`, `side_effects` and any registered with `mandatory=True`)
fails closed whatever `on_error` or `boundary_on_error` says, since 0.2.0b4: an `open` boundary
skips only the other policies that fail.

Every default is `closed`, which is what each boundary already did before fail modes were
configurable: an exception from a policy failed the run or the call. What changed is the shape of
that failure (a `policy.error` denial instead of the policy's own exception) and that it is now
recorded. No boundary is `open` unless you configure it.

```yaml
policies:
  on_error: closed                 # closed | open, for every boundary
  boundary_on_error:               # per-boundary overrides
    after_memory_write: open
  evaluation_timeout_seconds: 5    # per policy; unset (no limit) by default
```

Each handled policy error leaves:

- an audit record `action: policy.error`, `outcome: fail_closed | fail_open`, with the boundary,
  policy, error type, fail mode, `timed_out` and, at tool boundaries, the tool name, in the run's
  tenant;
- the counter `algen_agent_runtime.policy.errors` with `boundary`, `policy`, `fail_mode` and
  `error_type`;
- a `policy_error` warning log line with the same fields. The error's message is never recorded:
  it may quote the payload.

At the run's own boundaries the `policy.evaluated` event also carries `fail_mode` and
`error_count`. Alert on any `fail_open` record: a boundary let a value through without one of its
policies.

### Actions per boundary

A policy answers `allow`, `deny`, `redact`, `transform`, `require_approval` or
`require_clarification`. What the Runtime does with each answer depends on the boundary. The table
is the contract; `tests/unit/test_policy_boundary_contract.py` pins every cell.

| Boundary | `allow` | `deny` | `redact` | `transform` | `require_approval` | `require_clarification` |
| --- | --- | --- | --- | --- | --- | --- |
| `input` | continues | run fails | the run uses the policy's text (a non-text value is ignored) | as `redact` | run fails (unsupported) | run fails (unsupported) |
| `before_retrieval` | continues | run fails | the request text becomes the policy's text (a non-text value is ignored) | as `redact` | run fails | run fails |
| `after_retrieval` | continues | run fails | the history, and the context messages, become the policy's messages (history must stay a list of messages) | as `redact` | run fails | run fails |
| `before_model` | continues | run fails | the model gets the policy's `ModelRequest` (another value is ignored; compaction requires a request without tools) | as `redact` | run fails | run fails |
| `after_model` | continues | run fails | the reply text becomes the policy's text | as `redact` | run fails | run fails |
| `plan_tool` | continues | the call is refused | **the call is refused** before guards or approval | the call's arguments become the policy's value, checked against the input schema; the guards, the approval request and the executor see the rewritten call | the run pauses for approval | the call is refused (unsupported) |
| `before_tool` | the call runs | the call is refused | **the call is refused**: it is never run with masked arguments | the call runs with the policy's value, checked against the input schema; refused for an approved call when it changes the arguments | the call is refused | the call is refused |
| `after_tool` | the result stands | the call fails | the result becomes the policy's value, checked against the output schema | as `redact` | the call fails | the call fails |
| `final_response` | continues | run fails | the answer becomes the policy's text; with a `response_schema`, the policy's JSON value, verified again (the run fails if it no longer passes) | as `redact` | run fails | run fails |
| `before_memory_write` | continues | run fails (or the memory tool call) | what is written becomes the policy's value (conversation memory keeps the original unless it is a list of messages; other writes must keep their structure) | as `redact` | run fails | run fails |
| `after_memory_write` | continues | run fails (the memory is already written) | no effect: the payload is only the count written | no effect | run fails | run fails |
| `attachments` | continues | run fails before any model call | the run keeps the files the policy's list names (it can drop files, never add one) | as `redact` | run fails | run fails |

A refused tool call follows the agent's `tool_policy.on_error`: it fails the run (`fail`) or goes
back to the model as an error (`return_to_model`). `require_approval` is honoured only at
`plan_tool`; elsewhere it, and `require_clarification` everywhere, refuse rather than let the
value through.

Several policies at one boundary: the first `deny` ends the evaluation; a `require_approval` or
`require_clarification` stands only when no later policy denies; `redact` and `transform` chain,
each policy seeing the previous one's value. The combined answer is `redact` when any policy
redacted, otherwise `transform` (`reason_code: policy.redacted` or `policy.transformed`). When an
approval requirement and a change meet at `plan_tool`, the decision carries the changed value
and `audit_metadata.payload_change` (`redact` or `transform`): a redaction refuses the call
before anyone is asked, and a rewrite is what the approval request shows.

**Rewriting tool arguments.** `transform` is a policy's deliberate rewrite (pin a tenant id, clamp
a limit, drop a field the tool must not receive), so the call runs with it. `redact` removes
content the model meant to send, so a tool call would act on masked data (an email whose body says
`[REDACTED_EMAIL]`); at the two tool-argument boundaries it refuses the call and the model hears
why. The built-in `secrets` and `pii` policies, and a bundle's `redact_patterns`, answer `redact`.
Put an argument rewrite at `plan_tool` (a policy can apply to both `plan_tool` and
`before_tool`): approval binds the arguments the approval request showed, so a `before_tool`
rewrite that changes an approved call's arguments refuses it. Workflow tool steps have no
`plan_tool`; their `before_tool` rewrite runs unless the step carries an approval.

`guardrail_policy.tool_policies`, when set, selects the policies at `plan_tool`, `before_tool`
and `after_tool`; `guardrail_policy.policies` selects them at the other boundaries. Mandatory
policies (authorization, side effects, bundles) run everywhere they apply.

Fail modes apply to the built-in `CompositePolicyEngine`, which the container builds. An engine
you pass to `AgentRuntime` yourself keeps its own error behaviour. Other checks are deterministic
and always refuse: tool-call guards, approvals, tool-result injection screening, query governance,
learned-memory and context-artifact scope checks. Two settings outside the engine have their own
fail modes: `telemetry.traccia.governance_fail_open` (default `false`) and
`api.rate_limiting.fail_closed` (default `true`).

### Signed policy bundles

A bundle distributes policy rules as one YAML or JSON file. Its metadata is part of the signed
bytes:

```yaml
format: 1
name: acme-baseline          # lowercase letters, digits, ., _ and -
version: 7                   # an integer; raise it for every release
issued_at: 2026-10-29T00:00:00Z
expires_at: 2027-01-31T00:00:00Z   # optional
description: Company-wide agent rules
rules:
  deny_tools: ["payments.*", "admin.*"]        # refused at plan_tool and before_tool
  require_approval_tools: ["crm.export"]       # a person approves first, whatever the side effect
  deny_patterns:
    - name: project-codename
      pattern: "(?i)project\\s+nightingale"
      boundaries: [input, after_model, final_response]
  redact_patterns:
    - name: employee-id
      pattern: "EMP-\\d{6}"
      replacement: "[EMPLOYEE_ID]"
      boundaries: [after_tool, after_retrieval, final_response]
```

Tool names are `fnmatch` globs. A pattern rule applies to every boundary except
`after_memory_write` unless it lists its own. Each bundle becomes the policy `bundle:<name>`, which
runs for every agent whatever its `guardrail_policy` (like authorization), so an agent definition
cannot opt out of it. A deny from any policy wins over another policy's approval requirement at the
same boundary.

Sign and verify with the CLI. Signing needs the `encryption` extra (`cryptography`); an unsigned
bundle loads without it.

```bash
algen-agent-runtime policy keygen --private-key signing.pem --public-key signing.pub
algen-agent-runtime policy sign acme-baseline.yaml --key env://POLICY_SIGNING_KEY   # or file://signing.pem
algen-agent-runtime policy verify acme-baseline.yaml --trusted-key file://signing.pub --min-version 7
```

`keygen` writes the private key readable by its owner only and refuses to overwrite a file. Keep it
in your secret manager and sign in your release pipeline, not on Runtime hosts. `sign` writes
`<bundle>.sig` (base64 Ed25519 over the file's exact bytes). `verify` checks a bundle exactly as
start-up does and prints its name, version, times, SHA-256 and the signer's key id.

```yaml
policies:
  require_signed: true
  trusted_keys:                      # Ed25519 public keys: PEM or base64 raw 32 bytes
    - env://POLICY_PUBLIC_KEY
    - file:///etc/algen/policy-signing-2026.pub
  bundles:
    - path: /etc/algen/policies/acme-baseline.yaml
      # signature: /etc/algen/policies/acme-baseline.yaml.sig   (the default)
      min_version: 7                 # refuse an older signed bundle put back in place
      # trusted_keys: [...]          # this bundle only; policies.trusted_keys otherwise
```

Start-up refuses (and the container does not build) when:

- `require_signed` is true and a bundle has no signature file;
- a signature file exists but does not verify against any trusted key, whatever `require_signed`
  says, or a bundle is signed and no trusted keys are configured;
- the bundle has expired, is issued more than five minutes in the future, or its version is below
  `min_version`;
- the file is not a valid bundle, or two bundles have the same name.

Key references must be `env://` or `file://`; a literal key in configuration is refused. They are
resolved before `cryptography` is imported, so a missing variable is reported as such. Each loaded
bundle logs `policy_bundle_loaded` with its name, version, SHA-256, whether it was signed and the
key id. With `require_signed: false` (the default) an unsigned bundle loads with a warning, for
development.

To rotate a key, add the new public key to `trusted_keys`, sign new bundles with it, deploy, then
remove the old key. To roll a bundle forward, raise its `version`, sign it, and raise
`min_version` with the deployment that ships it.
## Run limits

Beside steps, tokens, cost and latency, every agent's `budget` bounds what one run can make the
model produce and how many events it can record. The defaults are far above what a normal run
uses, so existing agents are unaffected; lower them for agents that face untrusted input.

| Setting | Default | Bounds | When reached |
| --- | --- | --- | --- |
| `budget.max_model_calls` | 1,000 | Model calls in the run: steps, rejected completions that were retried, history compaction and verification repairs. | Like the step limit: a continuation (`continuation_policy`) adds `step_increment` calls, otherwise the run fails. The wrap-up notice counts the calls left (`reason: model_calls`). |
| `budget.max_response_chars` | 1,000,000 (at least 1,000) | One model response: its text plus its tool calls' arguments as compact JSON. | The run fails at once. A streamed response is cut off as soon as it passes the limit; a complete one is charged to the run's usage first. |
| `budget.max_events` | 100,000 (at least 100) | Run events recorded for the run. | Further events are dropped, except those that end or pause the run (`run.completed`, `run.failed`, `run.cancelled`, `approval.required`, `clarification.required`, `tool.reconciliation_required`, `mcp.auth_required`, `budget.refused`, `steer.undelivered`), and the run fails at its next step. |
| `budget.on_limit` | `fail` | What a run does at its step, model-call, token, cost or time limit when `continuation_policy` does not extend it. | `fail` ends it failed. `summarize` (0.2.0b3) makes one last model call with no tools, from a transcript of what the run gathered, and completes the run with `RunResult.partial: true` and `limit_reached`; see [Partial answers at a limit](#partial-answers-at-a-limit). |
| `budget.limit_answer_max_output_tokens` · `limit_answer_timeout_seconds` | 1,024 · 30 | The output-token cap (16 to 32,768) and time (up to 600 s) of that last call. | The call is not retried and its answer gets no repair turn. Past the time, the run fails with `BudgetExceededError`. |
| `runtime.stream_delta_interval_ms` | 50 (0 to 5,000) | How often streamed text is recorded. | Chunks that arrive within the interval are joined into one `model.delta` event (the first is sent at once, the rest at the end of the stream at the latest), so a long stream does not use up `max_events`. `0` records every chunk, as `AgentRuntime` does when constructed directly. From 0.2.0b4 a chunk is recorded only after the agent's `after_model` and `final_response` policies have seen it, and the last 128 characters are held back until more text arrives or the stream ends, so a secret split across chunks is still masked; text later refused, repaired or retried is withdrawn with `model.delta.retracted` (`{reason}`). `guardrail_policy.stream_text: off` records none. |

A run that ends at a limit fails with `RunState.error` naming it and a `run.failed` event with
`reason: limit_exceeded` and `limit` (`model_calls`, `response_chars`, `events`, or the existing
`execution_steps`, `model_tokens` and `estimated_cost`), and the audit log gets a
`run.limit_exceeded` record (outcome `failed`) with the limit, steps, model calls and tokens used;
the `agent.run` span carries `agent.run.limit_exceeded`. The event count is the run's event
sequence, so it holds across pauses and restarts. Alert on `run.limit_exceeded`: a run that keeps
reaching a limit is looping or being fed hostile input.

From 0.2.0b3 the run's result says so too: `RunResult.error_type` is `BudgetExceededError` and
`RunResult.limit_reached` names the limit. `error_type` names the runtime error behind any failed
run (`VerificationError`, `PolicyDeniedError`, `ToolExecutionError`, `ProviderError`, ...), and
`algen_agent_runtime.exceptions.run_failure_error(result)` turns the result back into that error.

### Partial answers at a limit

With `budget.on_limit: summarize`, a run that reaches its step (`execution_steps`), model-call,
token or cost limit, or its time (`max_latency_seconds`, reported as `time`), answers instead of
failing. It makes exactly one more model call: no tools, the run's context with each tool exchange
written out as text (a call that never got its result is left out) and a closing request to answer
from what is there and say what is missing. That call is capped at
`limit_answer_max_output_tokens` and `limit_answer_timeout_seconds`, is not retried, and is the
only spend past the limit. The answer goes through the `after_model` and `final_response`
guardrails and the agent's verifiers, with no repair turn: an answer that fails them fails the
run, with `limit_reached` still set.

The run completes with `RunResult.partial: true` and `limit_reached`, the `run.completed` event
carries `outcome: partial` and `limit`, and the audit log records `run.limit_exceeded` with
outcome `summarize`. Show partial answers as such. `continuation_policy`, when enabled, still
extends or pauses the run first; `response_chars` and `events` limits always fail the run.

## Storage quotas

`storage.quotas` limits what each tenant can keep in the artifact store, session memory and learned
memory. Every limit is unlimited by default; `default` applies to every tenant and a `tenants` entry
overrides only the fields it sets (`null` lifts a limit for that tenant):

```yaml
storage:
  quotas:
    default:
      artifact_count: 10000
      artifact_bytes: 10737418240    # 10 GiB
      memory_items: 100000           # session memory messages
      memory_bytes: 1073741824
      learned_memory_items: 5000     # learned-memory records that hold content
      learned_memory_bytes: 52428800
    tenants:
      enterprise-tenant: {artifact_bytes: 107374182400}
      internal-tools: {memory_items: null}
```

Bytes are what is stored: artifact payload bytes (S3 artifacts included) and the JSON size of each
memory message or learned-memory record. Expired records count until the maintenance sweep purges
them. A write that would take a tenant past a limit writes nothing and raises `QuotaExceededError`;
the API answers **413** with `code: QUOTA_EXCEEDED`, `resource`, `dimension` (`items` or `bytes`),
`limit` and `used` (the usage the write would have reached). 413 rather than 429 because retrying
cannot succeed until the tenant deletes data or its quota is raised. Deletes, and writes that do not
grow usage, are always allowed, so a tenant over a lowered quota can clean up. Inside a run, a full
artifact quota fails the tool-result offload as a tool error (`could not store context artifact:
storage quota exceeded ...`), a full learned-memory quota fails the memory tool call, and a full
session-memory quota keeps the run's answer but not the turn's memory: `memory.written` reports
`operation: skipped, reason: quota_exceeded` and a `storage.quota_exceeded` audit record (outcome
`refused`) names the resource.

`GET /v1/storage/usage` (scope `usage:read`) returns the caller's tenant usage and limits per
resource; `container.storage_usage.usage(tenant_id)` does the same in Python.

| Backend | How usage is kept |
| --- | --- |
| PostgreSQL (and S3 metadata) | Migration `016_resource_bounds.sql` adds `algen_agent_runtime_tenant_usage` (tenant, resource, items, bytes) and triggers on the artifact, memory and learned-memory tables that update it in the same transaction as every insert, update and delete, from any code path, the maintenance sweep and manual SQL included. The migration backfills it from existing rows. A quota-checked write locks the tenant's usage row (`SELECT ... FOR UPDATE`), writes, re-reads the row and rolls back when the limit is passed, so concurrent writes for one tenant are serialized and cannot overshoot. Tenants without a limit write as before; the triggers still keep their usage. S3 checks once before uploading and again under the lock when it records the artifact, deleting the uploaded object if the second check fails. |
| In memory | Computed from the stored records under the store's lock. |
| Redis (session memory) | Lua scripts keep each tenant's usage beside its sessions and forget sessions whose list has expired. Enabled only when some quota is configured; sessions written before that are not counted until they expire. The scripts touch several keys, so this needs a Redis that is not clustered. |

On PostgreSQL the triggers update one usage row per tenant and resource, so concurrent writes of
one tenant wait briefly for each other on that row (each holds it until its own statement or
transaction commits); a quota-checked write holds it for the whole write. Writes of different
tenants never wait for each other. Run the migration in a quiet period: creating the triggers locks
the artifact, memory and learned-memory tables against writes until the backfill commits.

## Resolving indeterminate tool calls

Every side-effecting tool call is reserved in the tool-execution ledger under its idempotency key
(`<run_id>:<tool_call_id>`) before it runs. When a call fails without a clear outcome (a timeout or
a dropped connection after the request left), the ledger records it `indeterminate`. When the
process stops mid-call, the reservation stays `started`. Neither is ever retried automatically:
someone has to find out whether the effect happened.

[`algen_agent_runtime_examples/pattern_side_effect_reconciliation`](../algen_agent_runtime_examples/pattern_side_effect_reconciliation/README.md)
walks through this section offline: a paused run, the `reconcile` hook, resolution over
`/v1/tool-executions`, compensation, and a `ToolNotAttemptedError` refusal recorded `failed`.

### What happens to the run

By default (`tool_policy.on_indeterminate: on_error`) an indeterminate call is handled like any
failed call: the run fails, or with `on_error: return_to_model` the model hears that it failed.
Settling the call later is record-keeping only; an ended run is never reopened, because its
caller, conversation or parent workflow has already acted on the ending.

With `on_indeterminate: pause`, the run pauses in `awaiting_reconciliation` instead, with a
`tool.reconciliation_required` event and a `pause_payload` of `kind: tool_reconciliation`
naming the tool, call and idempotency key (never the arguments). Settling the call continues the
run: `completed` gives the model the recorded result (screened like any tool result), or a note
that the call took effect when no result was recorded; `failed` gives it a `ToolCallNotApplied`
tool error; a successful compensation gives it `ToolCallCompensated`. A paused run keeps its
remaining deadline and is not expired by the maintenance sweep; cancel it to give up. In a
parallel batch, the other calls are recorded first and the run pauses on the first unknown one.
Read-only tools never pause a run. A resumed run has no caller credentials, as after recovery.

```yaml
agents:
  - name: crm-assistant
    tool_policy:
      on_indeterminate: pause
```

### Runbook

1. **Find the calls.** `GET /v1/tool-executions` lists the caller's tenant's `indeterminate` and
   `started` calls, least recently changed first. Filter with `status` (repeatable; also
   `completed`, `failed`, `compensating`, `compensated`, `compensation_failed`), `run_id`, `tool`,
   `min_age_seconds` and `limit`. A `started` call younger than its tool's timeout may still be
   running: use `min_age_seconds`. `GET /v1/tool-executions/{key}` reads one. Responses never carry
   the result value, only `has_result` and `result_reference`, plus the error type and every
   earlier decision (`resolutions`).
2. **Ask the tool, if it can tell.** `POST /v1/tool-executions/{key}/reconcile` with
   `{"reason": "..."}` calls the tool's `reconcile` hook, which looks the idempotency key up in the
   external system. `completed` and `failed` are recorded; `unknown` changes nothing (outcome
   `unknown`). A hook that raises or times out returns 400 and changes nothing. Tools without a hook
   return 409.
3. **Or state the outcome.** `POST /v1/tool-executions/{key}/resolve` with
   `{"status": "completed" | "failed", "reason": "...", "result": {...}, "result_reference": "...",
   "expected_status": "indeterminate"}`. `reason` is required. `result` is optional, only for
   `completed`, and must fit the tool's output schema and size limit. `expected_status` makes the
   request fail with 409 if someone changed the call since you looked.
4. **Undo it, if it should not stand.** `POST /v1/tool-executions/{key}/compensate` with
   `{"reason": "..."}` runs the tool's `compensation` for a `completed`, `indeterminate` or
   `compensation_failed` call (see [Compensation](#compensation)).
5. **Continue a stuck run.** If the Runtime stopped between settling a call and continuing its
   run, `POST /v1/tool-executions/{key}/resume` continues a run still `awaiting_reconciliation`
   on an already-settled call.

`resolve`, `reconcile` and `compensate` take `"resume": false` to settle the call without
continuing a waiting run. All responses are `{"outcome", "run_resumed", "execution"}`.

Python: `runtime.reconciliation` (`ToolReconciliation`) has `list`, `get`, `resolve`,
`auto_reconcile`, `compensate` and `resume` with the same rules; it returns full records,
including results. `ToolReconciliation.stale_started_after` (default 10 minutes) is how long a
`started` call must be unchanged before it may be resolved or auto-reconciled.

### Rules

- **Scope.** Every route needs `tools:reconcile` and acts only within the caller's tenant; another
  tenant's key is 404. The caller's user id is recorded as the actor. Grant the scope only to
  operators.
- **Compare-and-set.** Each decision changes the ledger only if the status is still the one read,
  so of two concurrent decisions exactly one wins and the other gets 409. A call that finishes
  after an operator settled it cannot overwrite that decision: `complete` and `fail` only change a
  `started` record, and the late outcome is logged as `tool_execution_late_outcome_ignored`.
- **Record.** Each decision appends `{action, previous_status, status, actor_id, reason,
  result_reference, at}` to the record's `resolutions`.
- **Re-execution.** A call settled `failed` counts as not having happened: if a still-running run
  replays it, it runs again, as any failed call does.

### Compensation

Compensation runs only when an operator asks for it; the Runtime never compensates by itself,
not on run failure, cancellation or recovery. Automatic compensation is not offered: the Runtime
cannot tell whether a run's failure makes its earlier effects wrong, a failure seen during
recovery may be transient, and undoing an indeterminate call can itself cause a side effect when
the original never happened. An operator, who can check the external system, decides.

The ledger moves to `compensating` (compare-and-set) before the handler runs, so one request runs
it at most once and concurrent requests get 409. Success records `compensated`; an exception
records `compensation_failed` with the error type, and only that status may be compensated again.
If the process stops while the handler runs, the call stays `compensating` and is never
compensated again by itself: check the external system and settle it with `resolve` and
`"status": "compensated"` or `"compensation_failed"`. The handler gets the recorded result, or
for an indeterminate call an empty result whose metadata is
`{"execution_status": "indeterminate"}`, and the call's context without caller credentials.

### Replay-time reconciliation

When a recovered run replays a call that is still `started` or `indeterminate`, and its tool has a
`reconcile` hook (and did not set `reconcile_on_replay=False`), the executor asks the hook first.
`completed` records the result (checked against the output schema and the `after_tool` policies)
and the run continues with it without running the tool again; `failed` records `failed` and the
call fails without running again; `unknown`, an error or a timeout leaves the record as it was,
and the run fails or pauses as configured. The decision is recorded with actor `runtime`.

### Events and audit records

| Kind | Name | Data / metadata |
| --- | --- | --- |
| Run event | `tool.reconciliation_required` | `tool`, `idempotency_key`, `status` (`indeterminate` or `started`) |
| Run event | `tool.reconciled` | `tool`, `idempotency_key`, `status`, `previous_status`, `method` (`operator`, `tool` or `replay`) |
| Run event | `tool.compensation.started`, `tool.compensation.completed`, `tool.compensation.failed` | `tool`, `idempotency_key`, `status`; `error_type` on failure |
| Run event | `tool.completed` | `status` `completed` or `failed`, with `reconciled: true`, when a waiting run continues |
| Audit | `tool.call`, outcome `awaiting_reconciliation` | `step_id`, `idempotency_key` |
| Audit | `tool.reconcile`, outcome `completed` / `failed` / `compensated` / `compensation_failed` / `unknown` / `error` / `resumed` | `run_id`, `step_id`, `idempotency_key`, `method`, `previous_status`, `reason`, `result_reference`, `error_type` |
| Audit | `tool.compensation`, outcome `started` / `completed` / `failed` | `run_id`, `step_id`, `idempotency_key`, `previous_status`, `reason`, `error_type` |

Events carry no arguments, results or reasons; reasons appear only in audit records and the
ledger. Audit records name the operator as `actor_id` (`runtime` for replay-time reconciliation).

### Ledger writes and run checkpoints

The ledger and the run checkpoint are separate writes, even on one PostgreSQL database: the
ledger completion happens inside the tool executor, and the checkpoint that records the answered
call is saved later, after the result is screened, offloaded and announced. The order (ledger
first, then checkpoint) is safe without a shared transaction:

- a crash before the ledger completion leaves the reservation `started`; replay never runs the
  call again, and it is reconciled as above;
- a crash between the ledger completion and the checkpoint leaves the checkpoint with the call
  still pending; recovery replays it, the ledger returns the recorded result (after the tool's
  `replay_validator`), and the tool does not run again. The run state gets exactly one tool
  message for the call. Run events and audit records written before the crash (`tool.completed`,
  `tool.call`) may appear twice: treat them as at-least-once and deduplicate by `step_id`.

`tests/unit/test_tool_reconciliation.py` and `tests/integration/test_tool_reconciliation_postgres.py`
stop the process between the two writes and check this. Migration
`014_tool_execution_reconciliation.sql` adds the new statuses as a `NOT VALID` check constraint
and an index on `(tenant_id, status, updated_at)`.

## Approval inbox

A run that needs a human decision pauses with `status: awaiting_approval` and the approval's id in
`pause_payload.approval_id`. To show everything waiting for a decision, list the tenant's approval
requests instead of polling runs (shown end to end in
[`algen_agent_runtime_examples/pattern_secured_api`](../algen_agent_runtime_examples/pattern_secured_api/README.md)):

| Route | Scope | Returns |
| --- | --- | --- |
| `GET /v1/approvals` | `approvals:read` | The tenant's approval requests, newest first. Query: `status` (`pending`, `approved`, `rejected`, `modified`, `expired`), `run_id`, `agent`, `limit` (1 to 500, default 50), `offset` (default 0). |
| `GET /v1/approvals/{approval_id}` | `approvals:read` | One request; `404` for another tenant's. |

**Scope.** The inbox lists every user's pending actions in the tenant, conversation turns
included, so it needs its own scope, `approvals:read`, rather than `runs:read`, which most agent
clients hold. Grant it to approvers and operators on purpose (for example through `role_scopes`
above). `limit` is 1 to 500 and `offset` 0 to 1,000,000; anything else is a `422`.

Decide as before with `POST /v1/runs/{run_id}/approval` (scope `runs:write`), or for a
conversation turn with `POST /v1/conversations/{id}/turns/{turn_id}/approval`. A run started for a
conversation turn belongs to the conversation's owner, as on the conversation routes: every
`/v1/runs/{run_id}` route (read, narrative, events, cancel, clarification, approval and steer)
answers another user of the tenant `404` (an approver with `approvals:decide` may still decide
its approval, and an operator with `runs:admin` cancel it). A run started directly with
`POST /v1/runs` can be read by any user of the tenant with `runs:read`, but only its user decides
its approval (or a principal with `approvals:decide`), cancels it (or `runs:admin`), answers its
clarification or steers it; anyone else gets `403` (see "Who may act on a run").

Each item is the stored `ApprovalRequest`: `id`, `run_id`, `step_id`, `tenant_id`, `agent`,
`proposed_action`, `side_effect_summary`, `redacted_parameters` (redacted before they were stored,
the same values as the run's `pause_payload`), `risk`, `created_at`, `expires_at`, `status` and, after
a `modified` decision, `modified_parameters`. The approver's `modified_parameters` are stored as
sent; the inbox routes return them with the same redaction as `redacted_parameters`. Since
0.2.0b4 a key that names a credential, at any depth (`token`, `access_token`, `client_secret`,
`x-api-key`, `headers.Authorization`; see `is_sensitive_key` in
[agent-tooling.md](agent-tooling.md#reusing-the-runtimes-redaction)), becomes
`[REDACTED len=<n> sha256=<first 8 hex of its SHA-256>]`, so an approver can tell a 40-character
key from a 4 KB payload, or compare it with a value they know, without seeing it; credentials
inside other strings are masked as `[REDACTED]`. Before 0.2.0b4, top-level `password`, `secret`,
`token`, `api_key` and `authorization` keys (any case) became `[REDACTED]`. An agent run also
refuses (`PolicyDeniedError` with `approval.undeclared_secret_parameters`, handled by
`tool_policy.on_error`) a call needing approval whose credential-named arguments its tool's input
schema does not declare under `properties`: a model could otherwise hide a payload from the
approver under a key such as `Token`. Declare every credential argument a tool takes. A value that holds no credential, a boolean or null (a flag such as `rotate_approval_secret: true`) or exactly a secret reference (`api_key: env://OPENAI_API_KEY`, `secret://prod/openai`), is shown as it is and never refused after 0.2.0b5; before, it was hidden and, when undeclared, refused. Workflow
tool steps show the same markers but are not refused, since their arguments come from the
manifest.
A pending request past `expires_at` is reported as `expired`: `status=pending` leaves it out and
`status=expired` includes it. Reading never changes the stored request; it moves to `expired` when
someone tries to decide it, as before.

**Storage.** Migration `015_approval_agent.sql` adds an `agent` column to
`algen_agent_runtime_approvals` and an index on `(tenant_id, agent, created_at DESC)`. The
PostgreSQL store keeps `agent` and `created_at` in columns, not in the approval JSON, so the JSON
keeps the 0.1.0a17 shape and an a17 process can still read and resume these requests during a
rolling deploy or after a rollback. `created_at` is the row's creation time (the database clock),
used both to order and to display. Requests stored before this release have no `agent` (an `agent`
filter leaves them out); in the in-memory store they also have no `created_at`.

In Python, `runtime.approvals.list(tenant_id, status=..., run_id=..., agent=..., limit=...,
offset=...)` returns the same list. Results are tenant-scoped by the authenticated principal, like
every run route. Paging is by offset over a list ordered by creation time, so a request created
between two page reads shifts later pages by one; page with a small `limit` and de-duplicate by `id`.
Requests created at the same instant are ordered by insertion in the in-memory store and by `id` in
PostgreSQL; both are stable between calls.

## Run event streams

`GET /v1/runs/{run_id}/events` (SSE) and `AlgenAgentRuntimeClient.stream(request)` end after the
event that ends the run or pauses it, so a caller waiting on a paused run gets control back
instead of waiting forever:

| Last event | The run |
| --- | --- |
| `run.completed`, `run.failed`, `run.cancelled` | ended |
| `approval.required`, `clarification.required`, `tool.reconciliation_required`, `credentials.required` (0.2.0b3) | paused until someone answers |

The set is `STREAM_END_EVENT_TYPES` in `algen_agent_runtime.events.contracts`. After answering a
pause (`POST /v1/runs/{run_id}/approval` or `/clarification`, or `runtime.resume(...)`), follow the
resumed run from the last event received: reconnect to SSE with `Last-Event-ID` set to that
event's `id` line (its `sequence`), or in Python call
`client.stream_events(run_id, after=last_event.sequence)`. A stream opened on a run that already
ended or paused replays its events up to the first such event; reconnect from there to read past
an earlier pause.

### Following a run from a host

Three ways to read a run's events, for different jobs:

| Use | Ends | For |
| --- | --- | --- |
| `runtime.events.subscribe(run_id, after=n)` (since 0.1.0a1) | never by itself: the caller stops reading | a process that follows a run across its pauses, such as a worker that updates a record on every event |
| `AlgenAgentRuntimeClient(runtime).stream(request, credentials=...)` | after the first event in `STREAM_END_EVENT_TYPES` (from 0.2.0b2) | starting a run and showing it until it ends or needs someone |
| `client.stream_events(run_id, after=n)` (from 0.2.0b2) | the same | following an existing run, such as after answering its pause |
| `GET /v1/runs/{run_id}/events` (SSE, `Last-Event-ID`) | the same, from 0.2.0b2 | a browser or another service |

Events carry a per-run `sequence`, starting at 1. Keep the last one shown and pass it as `after`
(or `Last-Event-ID`) when reconnecting or following a resumed run: nothing is repeated or lost.
Decide whether a run ended or paused with the Runtime's sets, not a list of your own, which falls
behind when a pausing event is added (`tool.reconciliation_required` was):

```python
from algen_agent_runtime.events.contracts import (
    RUN_END_EVENT_TYPES,    # run.completed, run.failed, run.cancelled
    RUN_PAUSE_EVENT_TYPES,  # approval.required, clarification.required,
                            # tool.reconciliation_required, credentials.required (0.2.0b3)
    STREAM_END_EVENT_TYPES, # both
)

async for event in client.stream_events(run_id, after=last_sequence):
    last_sequence = event.sequence
    show(event)
if event.type in RUN_PAUSE_EVENT_TYPES:
    ask_the_user(event)  # then runtime.resume(...) and follow again from last_sequence
```

A chat UI follows the conversation instead (`container.conversations.events.subscribe`, or
`GET /v1/conversations/{id}/events`): its events name the messages and coalesce the model's
deltas. See [conversations from a host](conversations.md#following-a-turn).
### Following a run through its pauses (0.2.0b3)

To keep one subscription for a whole turn (an approval, the decision, then the answer), follow the
run through its pauses: `client.follow(run_id, after=0)` (or `through_pauses=True` on `stream()`
and `stream_events()`), or `GET /v1/runs/{run_id}/events?through_pauses=true`. It ends only on
`run.completed`, `run.failed` or `run.cancelled` (`RUN_END_EVENT_TYPES`). A pause that expires
ends the run with `run.failed` (reason `approval_expired`, `clarification_expired` or
`credentials_expired`) once the maintenance sweep expires it, which ends the stream too. A pause
can last as long as its approval's `expires_seconds` (an hour by default): the SSE stream sends a
`: keepalive` comment every 15 seconds while nothing happens, so proxies keep it open; set the
proxy's read timeout above that. In Python nothing times out: wrap the iteration in
`asyncio.timeout(...)` to bound it.

### Subscribers that fall behind

Each subscriber has a bounded live queue. A subscriber that falls more than its queue behind reads
on from the bus's history after the last event it received, so it misses nothing on PostgreSQL. An
in-memory bus keeps the last `history_limit` events of a run (1000); a subscriber further behind
than that gets `EventStreamOverflowError` (`last_sequence`: the last event it received) instead of
a silent gap, and the SSE stream ends with a frame
`id: <last_sequence>`, `event: stream.overflow`, `data: {"last_sequence": ..., "reconnect": true}`.
Reconnect with `Last-Event-ID` (or `after=last_sequence`) to read on.

### Recovered runs and caller credentials (0.2.0b3)

Credentials passed to `start`, `run` or `resume` are kept in memory only. A run that was acting
with them (`RunState.caller_credentials`, a flag; the values are never stored) and is recovered
after a restart does not continue without them: `recover()` pauses it in `awaiting_credentials`
with a `credentials.required` event (`pause_payload`: `kind: credentials`, `reason: recovered`).
`runtime.resume(run_id, tenant_id, {}, credentials={...})` continues it where its checkpoint left
off; resuming without credentials raises `ConflictError` (409 over HTTP, whose routes never
forward credentials). To continue such runs at once, give the Runtime a provider, an async function from the `RunState` to a credentials mapping or `None`:
`build_container(settings, recovery_credentials=provider)`, `runtime.recovery_credentials =
provider`, or `runtime.recover(credentials_provider=provider)`. A provider that returns `None` or
raises leaves the run paused. The maintenance sweep expires a run waiting for credentials after
`clarification_timeout_seconds`, like a clarification. Runs started over HTTP never carry
credentials, so they always continue as before.

## Cancellation

A run is cancelled with `runtime.cancel(run_id, tenant_id)` or `DELETE /v1/runs/{id}` (the run's
user, or `runs:admin`), a conversation turn with `ConversationService.cancel` or
`DELETE /v1/conversations/{id}/active-response`. Cancelling the task that awaits `Runtime.run`
cancels the run too: that is how a cancelled workflow (the `MultiAgentWorkflowExecutor.run` task)
stops its agent step, and how a cancelled parent stops a `core.subagent` child it is waiting for.
The run ends `cancelled`, with one `run.cancelled` event, last (`assistant.message.cancelled` for
the turn). A run's deadline stops it the same way and ends it `timed_out`; a shutdown stops it the
same way but keeps it recoverable (below).

What stops, single node (one process drives the run and is asked to cancel it):

| In flight | On cancel |
| --- | --- |
| A model call to a built-in HTTP provider (OpenAI-compatible, OpenAI, Azure OpenAI, Anthropic, Gemini, xAI, Groq, Mistral, DeepSeek, Hugging Face, Ollama), streamed or not | The HTTP request is aborted and its response closed before the cancellation finishes; no retry, fallback or further model call follows. The call is not audited as `model.call`. |
| The usage meter's reservation for that call | Released when nothing came back (a plain call, or a stream before its first text). A stream that had delivered text is settled with an estimate (`estimated=True`), since the provider bills it. A provider may still bill an abandoned plain call; the Runtime has no usage to charge for it. |
| An async tool, an HTTP tool (`http_api_tool`) or an MCP tool | Cancelled where it waits: the handler gets `CancelledError`, the HTTP request is aborted, the MCP session's `call_tool` is cancelled (whether the MCP server stops its own work is up to the server). |
| A tool with `execution: process` | Its subprocess is killed. |
| A synchronous tool in a worker thread (`execution: thread`, the default) | **Cannot be stopped.** The run ends `cancelled` at once, but the thread runs to its end and its side effect may still happen. Its result is not recorded. Use an async handler or `execution: process` for work that must stop. |
| A `core.subagent` child run | Cancelled with its parent (running or paused). |

A cancelled tool call that reads is recorded `failed`; one that changes things is recorded
`indeterminate` and listed for [reconciliation](#resolving-indeterminate-tool-calls), since it may
have taken effect. A call cancelled before its handler started (while its ledger record was being
written, while it waited for one of the tool's `max_concurrency` slots, or while the result cache
was read) is recorded `failed` whatever its side effect: nothing ran. Since 0.2.0b5 the record is
written to the end even if the call is cancelled again meanwhile (a turn and its run both
cancelled); before, such a call could stay `started`, waiting for an operator, and retention kept
its run until one resolved it.

Variations:

- **Shutdown is not a cancel.** `Runtime.shutdown` (and `Container.aclose`) aborts the provider
  request after `shutdown_grace_seconds` but keeps the run recoverable, with no `run.cancelled`;
  the next start's `recover()` drives it again, calling the provider again.
  `WorkflowService.drain` likewise interrupts workflows without cancelling them.
- **Cancelled from another process.** With several processes on one database, the process that
  receives the cancel marks the run `cancelled` at once, but the model call in flight in the
  process driving it is not aborted: cancellation is not delivered across processes (see
  [Remaining for hardened multi-worker use](production-readiness.md#remaining-for-hardened-multi-worker-or-horizontally-scaled-use)).
  That call completes and is recorded (`model.completed`, with its usage); the drive then stands
  down at its next checkpoint, so no further model or tool call starts and the run stays
  `cancelled`.
- **Restarts.** A cancelled run is terminal: recovery never drives it again.

Fixed in 0.2.0b5: closing a run's stream (on cancellation, an error or a response-size limit)
closes the provider's HTTP stream at once rather than when the garbage collector finalized it; a
cancel that raced the drive it cancelled no longer fails with a conflict (on PostgreSQL, a run
could end `cancelled` while `cancel` or `wait` raised `RunConflictError`); and a task awaiting
`Runtime.run` or `Runtime.wait` that is cancelled now raises `CancelledError` instead of returning
the cancelled run's result (so a cancelled parent no longer recorded its `core.subagent` call as
completed after `run.cancelled`).

`algen_agent_runtime_examples/pattern_run_follower` shows the host side: following a streamed
run, discarding text a `model.delta.retracted` withdraws, cancelling a run while its async tool
waits, and an `asyncio.timeout` around `Runtime.wait` that ends the run `cancelled`.

### Runbook: checking a cancellation

1. `GET /v1/runs/{id}` shows `status: cancelled`; its events end in `run.cancelled`, once. A
   `agent_run_superseded` warning in the logs means the cancel and the drive raced to record it:
   expected and harmless.
2. The provider's logs or dashboard show the request ended by the client. The Runtime does not
   retry or fall back after a cancel.
3. If a tool call was running, list the run's `indeterminate` calls and resolve them
   ([Resolving indeterminate tool calls](#resolving-indeterminate-tool-calls)). For a thread
   tool, check the external system once the thread has had time to finish.
4. With a usage meter, a cancelled call shows either a release or a settle with `estimated=True`.

The evidence runs in CI: the provider, run and tool cancellation tests
(`tests/unit/test_provider_cancellation.py`, `tests/unit/test_run_cancellation.py`,
`tests/unit/test_tool_cancellation.py`, against a local fake model API in
`tests/fake_model_server.py`) run in the base job, and `tests/drills/test_cancellation.py` runs
with the persistence drills on PostgreSQL:

```bash
pytest -q tests/unit/test_provider_cancellation.py tests/unit/test_run_cancellation.py \
  tests/unit/test_tool_cancellation.py
scripts/integration-tests.sh tests/drills/test_cancellation.py
```

## Steering a running run

A user can add to a run while it works: `runtime.steer(run_id, tenant_id, text)` queues a message
and returns it as a `SteeringMessage` (`id`, `text`, `queued_at`). Over HTTP it is
`POST /v1/runs/{run_id}/steer` with `{"text": "..."}` (scope `runs:write`, tenant-scoped like every
run route), which answers `202` with `{"run_id", "steer_id", "status": "queued"}`. Only the run's
user may steer it: for a conversation turn, the conversation's owner (any other user of the tenant
gets `404`, as on the approval and clarification routes); otherwise the user who started it (any
other user gets `403`, whatever their scopes).

- **When the model sees it.** At the run's next step boundary: after the results of every call in
  the model's last reply and before the next model call, as one user message with a text block
  per queued message, in the order they were sent. It is checked at the `input` policy boundary
  like the run's input (context `operation: steering`). A `steer.delivered` event and a
  `run.steer` audit (`delivered`, with `steer_ids`) follow.
- **When the run ends first.** Messages still waiting when the run completes, fails, is cancelled
  or times out (for example, sent during the model's final answer) are never delivered. They are
  `RunResult.undelivered_steering` from `runtime.wait`/`run`, stay in `RunState.pending_steering`,
  and a `steer.undelivered` event announces them, so a host can hand them back to the user or
  start the next turn with them.
- **Paused runs.** A run awaiting approval, clarification or reconciliation keeps its messages in
  its checkpoint (`RunState.pending_steering`) and delivers them after it is resumed, at the next
  boundary. Messages sent to a running run are checkpointed at its next state transition, so a
  restart loses at most those sent since the last one.
- **Events.** `steer.delivered` and `steer.undelivered` carry `count` and `messages`, a list of
  `{id, chars}`; the text is added (`text`) only when `telemetry_include_content` is on. The run
  narrative tells them as `steering` entries without the text. `GET /v1/runs/{run_id}` leaves
  `pending_steering` out, like `messages`. An empty `pending_steering` is also left out of the
  stored checkpoint, so 0.1.0a17 replicas can load it during a rolling deploy.
- **Limits and errors.** At most `MAX_PENDING_STEERING` (16) messages wait per run and each is at
  most `MAX_STEERING_CHARS` (8,000) characters after trimming. Empty or longer text raises
  `ValueError` (HTTP `422`); a full queue, an ended run, or a run executing in another process
  raises `ConflictError` (HTTP `409`). Another tenant's run is `NotFoundError` (HTTP `404`).
- **Not yet:** conversation turns do not expose steering; a host steers the turn's run by its id
  (`pending.run_id`).

`algen_agent_runtime_examples/quickstart_conversation` steers a conversation turn's run while its tool runs, and prints
the `steer.delivered` event and the tool's `tool.note` beside the turn's streamed deltas.

## Maintenance and data retention

Runtime tables grow with every run. A maintenance sweep keeps them bounded and moves stale paused
runs to a terminal state. Run it inside the API process by setting `maintenance.enabled: true`, or
on a schedule (for example a Kubernetes CronJob) with:

```bash
algen-agent-runtime maintenance --config agent.yaml
```

The command prints a JSON report and exits non-zero if any task failed. Each sweep:

| Task | Default | Behavior |
| --- | --- | --- |
| Paused approvals | on (`expire_paused_runs`) | A run awaiting approval becomes `timed_out` with a `run.failed` event (`reason: approval_expired`) once its approval request has expired or is missing. |
| Paused clarifications | off | With `clarification_timeout_seconds` set, a run awaiting clarification longer than that becomes `timed_out` (`reason: clarification_expired`). |
| Paused workflow waits | on (`expire_paused_workflows`) | For runs the HTTP workflow service started: an approval wait past its `expires_at` fails its approval node (`workflow.approval.expired`), and, with `clarification_timeout_seconds` set, an input wait older than that fails its node (`workflow.input.expired`). The engine's own expiry path does this, so rejection policies, dependents and checkpoints behave as for a late decision, and the webhook is notified of the outcome. Each run is handled in its own tenant; runs already being driven are skipped and saves are version-checked, so repeated or concurrent sweeps expire a wait once. At most `batch_size × max_batches_per_sweep` unfinished runs, oldest first, are looked at per sweep. Reports `expired_workflow_pauses`. Runs only in the serving process (`maintenance.enabled`); the `maintenance` command does not drive workflows. |
| Pending conversation turns | with the paused-run task | A conversation turn whose run the sweep just expired (or that ended otherwise while it waited) ends as `expired`, `cancelled` or `failed`. Reports `reconciled_pending_turns`. |
| Expired memory | on | Deletes PostgreSQL memory rows past `memory_retention_seconds`; readers already ignore them. |
| Expired session owners | on | Deletes PostgreSQL session claims (`algen_agent_runtime_session_owners`) past their expiry, reported as `session_owners`; an owner's claim is renewed before each memory write, so it outlives the session's memory. |
| Expired learned memory | on | Clears content and evidence; retains revisions and replay receipts. Reports `purged_learned_memory`. |
| Expired artifacts | on | Calls `purge_expired()` on the configured artifact store, including S3 blobs. |
| Terminal runs | off | With `terminal_run_retention_days` set, deletes completed, failed, cancelled, and timed-out runs not updated within that window, together with their events, approvals, and tool-execution records. |
| Audit events | off | With `audit_retention_days` set, deletes audit events older than that window. |
| Conversations | off | With `conversation_retention_days` set, deletes conversations not updated within that window, together with their messages, conversation events and feedback. A conversation is kept while any of its messages is newer than the window or a turn is in progress or waiting (`accepted`, `streaming`, `awaiting_approval`, `awaiting_input`, `awaiting_credentials`). Reports `conversations`, `conversation_messages`, `conversation_events` and `conversation_feedback`. |
| Workflow checkpoints | off | With `workflow_checkpoint_retention_days` set, deletes `completed`, `failed` and `cancelled` workflow runs not updated within that window, except a child run whose parent run is unfinished (the parent's recovery reads it) or a run with a tool step call still `started`, `indeterminate`, `compensating` or `compensation_failed`. From 0.2.0b5 the run's tool-step ledger records go with it. Reports `workflow_checkpoints`. |
| Analytical graphs | off | With `analytical_graph_retention_days` set, deletes `completed`, `failed` and `cancelled` graphs not updated within that window. Reports `analytical_graphs`. |
| Work items | off | With `work_item_retention_days` set, deletes `completed` and `failed` (dead) distributed work items not updated within that window. Their deduplication keys are released: enqueueing the same key later creates a new item. Reports `work_items`. |

Terminal-run deletion is conservative. It keeps runs that still have a `started`, `indeterminate`,
`compensating` or `compensation_failed` tool execution, so operators can reconcile side effects
first, and runs that belong to a workflow
that has not finished. Artifacts follow their own expiry; deleting a run clears their `run_id`. The runs of a deleted
conversation or workflow follow the terminal-run window, and a run whose workflow is unfinished is
kept; deleting a finished workflow checkpoint lets its runs be deleted. The conversation, workflow,
graph and work-item windows apply to PostgreSQL stores and to stores kept in memory.

Work is done in batches (`batch_size`, `max_batches_per_sweep`) with `FOR UPDATE SKIP LOCKED`, so
several replicas or a CronJob can sweep concurrently without blocking request traffic or deleting
the same rows twice. Migrations `010_retention_indexes.sql` and `016_resource_bounds.sql` add the
supporting indexes; on large existing tables, create them `CONCURRENTLY` before upgrading to avoid a
long write lock. Choose
retention windows that cover your incident-investigation and compliance needs before enabling
deletion, and back up the database first.

**Deleting a conversation deletes its memory** (since 0.2.0b3). `DELETE /v1/conversations/{id}`
(and `ConversationService.delete`) also deletes the session memory the conversation's turns wrote
(the session is the conversation's id), expired rows included, and the session's owner, so the
tool results in it go with the conversation instead of waiting for `memory_retention_seconds`. The
built-in memory stores implement `SessionDeletion.delete_session(tenant_id, session_id)`; a custom
`MemoryStore` without it gets `delete(tenant_id, session_id)`.

### Erasing or exporting one user's data

A data-subject request (erasure or access) covers everything the Runtime keeps about one user of a
tenant. `container.user_data` (a `UserDataService`) does it across the stores the settings select,
in memory, Redis or PostgreSQL (since 0.2.0b3):

```python
report = await container.user_data.erase_user("acme", "alice", dry_run=True)
report.counts   # {"runs": 12, "run_events": 340, "session_memory": 58, ...}
report.blocked  # what stops the erasure, if anything
report = await container.user_data.erase_user("acme", "alice", actor_id="dpo@acme")
data = await container.user_data.export_user("acme", "alice", include_artifact_data=True)
```

```bash
algen-agent-runtime users erase --tenant acme --user alice --dry-run --config agent.yaml
algen-agent-runtime users erase --tenant acme --user alice --config agent.yaml
algen-agent-runtime users export --tenant acme --user alice -o alice.json --config agent.yaml
```

Over HTTP, `GET /v1/admin/users/{user_id}/data` exports (`?include_artifact_data=true` adds each
file's bytes, base64) and `DELETE /v1/admin/users/{user_id}/data` erases (`?dry_run=true` only
counts). Both need the `users:admin` scope and act only in the caller's tenant.

| Kind (`counts` key) | What |
| --- | --- |
| `runs`, `run_events`, `approvals`, `tool_executions` | The user's runs (state, checkpointed messages and working state) and what references them. |
| `artifacts` | From 0.2.0b4, every artifact the user owns (`user_id`), uploads never attached included (through the store's `list_for_user`); and, as before, files the user's runs wrote, files attached to them or to their workflow runs and conversation messages, and context artifacts, except a file another user owns. Expired artifacts are left to the artifact purge. |
| `session_memory`, `session_owners` | The sessions the user owns, the sessions of their runs and conversations (unless another user owns one), expired messages included. |
| `learned_memory` | Every learned-memory record of the user, for every agent, with its vectors and operation receipts. |
| `conversations`, `conversation_messages`, `conversation_events`, `conversation_feedback` | The user's conversations and everything in them. |
| `workflow_runs` | The user's workflow checkpoints. |
| `mcp_connections` | The user's own MCP OAuth connections (tenant-wide ones are kept). The export lists server names, never tokens. |

- **Work in progress blocks erasure.** While the user has a run or workflow run that has not
  finished, a conversation turn in progress or waiting, or a tool call whose outcome is unresolved
  (`started`, `indeterminate`, `compensating`, `compensation_failed`, the records the retention
  sweep keeps), `erase_user` raises `ConflictError` (409 over HTTP, exit status 1 from the CLI) and
  deletes nothing. A dry run lists these under `blocked`. Cancel the runs, answer or cancel the
  turns, [resolve the tool calls](#resolving-indeterminate-tool-calls), then erase.
- **Order and retries.** Children are deleted before their parents (artifacts, tool executions,
  approvals and events before the runs they reference; the PostgreSQL run delete removes any child
  written in between in the same statement), so a failure part-way leaves no dangling reference.
  Erasure is idempotent: run it again to finish, and a second run reports zero counts.
- **What is kept.** Audit events (`retained: ["audit_events"]`): they record who did what, and the
  erasure itself is audited as `user_data.erased` (export as `user_data.exported`) with the actor
  and the counts; `audit_retention_days` removes them. Storage quotas follow the deletions.
- **Export** returns one JSON-serialisable dict built in memory, with a key per kind above plus
  `tenant_id`, `user_id`, `exported_at` and `runtime_version`. For a user with very large
  histories, run it from the CLI with `-o` (the file is created mode 600).
- **Custom stores.** Every store given to `UserDataService` must list and delete one user's
  records; a store that cannot raises `UserDataUnsupportedError` naming the store and the missing
  method, before anything is read or deleted. Migration `021_user_data_indexes.sql` indexes runs
  and session owners by user so the lookups do not scan the tenant.

## Scoped caching

Caching defaults off. Use the in-memory backend for development and Redis for multiple processes or
replicas. Each integration point has an explicit policy and isolation scope:

```yaml
cache:
  backend: redis
  redis_url: env://ALGEN_AGENT_RUNTIME_REDIS_URL
  key_secret: env://ALGEN_AGENT_RUNTIME_CACHE_KEY_SECRET
  key_prefix: algen-agent-runtime:cache
  policies:
    model_capabilities: {enabled: true, scope: global, ttl_seconds: 86400}
    retrieval: {enabled: true, scope: tenant, ttl_seconds: 300, maximum_value_bytes: 2000000}
    query_results: {enabled: true, scope: user, ttl_seconds: 60, maximum_value_bytes: 2000000}
    model_responses: {enabled: false, scope: user, ttl_seconds: 120}
    tool_results: {enabled: true, scope: user, ttl_seconds: 120}
```

Set both referenced values through a secret manager. `key_secret` is optional but recommended; it
HMACs already opaque key material. Tenant, user, session, request content, prompts, SQL, and arguments
never appear in Redis keys or telemetry.

`tool_results` without a `scope` is scoped to the `user` since 0.2.0b4 (the other policies, and
`tool_results` before 0.2.0b4, default to `tenant`): a tool that reads `context.user_id` without
declaring `cache_context` no longer serves one user's result to another. Set `scope: tenant`
explicitly to share results across a tenant's users again. Tools of an MCP server whose OAuth
connection is per user (`token_scope: user`) declare `cache_context: {user_id}`, so their results
are keyed on the user whatever the scope.

Use tenant scope only when authorization and results are identical for every user in that tenant.
Use user scope for RLS- or role-dependent data, session scope for conversation-dependent outputs, run
scope for repeated work inside one execution, and global scope only for public technical metadata such
as provider capabilities. The authorization fingerprint is included when callers supply one.

Exact model-response caching is intentionally disabled by default because it changes freshness and
sampling behavior. Enable it only for evaluated workloads; streaming and raw-provider responses bypass
it. Tool caching is restricted to idempotent tools classified `none` or `read` that are not
`volatile`. Destructive, write, externally visible and volatile tools always execute normally
(`core.subagent` is volatile and non-idempotent, so a delegation is never served from the
cache). A tool whose result depends on the caller's user, run or step beyond the policy's scope
declares it in `cache_context`, which joins its key (see
[Caching results](tool-authoring.md#caching-results)); a call that carries caller credentials is
never cached. Cached provider usage is reported as cached tokens with zero incremental
configured-provider cost.

Invalidate related entries with `await container.cache.invalidate_tags("dataset:v2")` after a governed
data or configuration release. Prefer a version token in cache material when a deterministic dataset
version is available. Cache errors do not fail agent runs. A call whose context cannot fill the
policy's scope (a `session`-scoped tool-result cache for a run started without `session_id`) skips
the cache (outcome `bypass`) and runs the tool. Tools receive the run's `session_id` in
`ToolContext.session_id`. Alert on cache error rate, hit rate by policy, oversize rejections, and
Redis latency.

Every cache get, set, and invalidation creates OpenTelemetry spans and metrics with backend, policy,
namespace, scope, outcome, duration, and value size only. When Traccia is enabled these signals follow
the same provider/export path as agent and conversation traces; cache content and keys are never sent.

Conversation responses that were in progress during a process restart are marked failed and
retryable; Algen Agent Runtime does not blindly replay a generic conversation handler because the
handler may own non-idempotent external effects. Dashboard clients reload persisted messages and
reconnect to SSE with `Last-Event-ID`. Use fetch-based SSE when bearer authentication is enabled.

### Conversation turns: streaming, approvals and input

A conversation turn is one user message and the assistant message that answers it. The built-in
`runtime` handler runs one agent run per turn and:

- **streams** the run when `conversation_streaming.enabled` is true (the default) and every model
  the agent may use reports streaming. Text deltas reach `GET /v1/conversations/{id}/events` as
  `assistant.message.delta`. A turn sends at most one delta event per `delta_interval_ms` (smaller
  deltas are coalesced), except that a buffer reaching `delta_max_chars` is sent at once; each event
  carries at most `delta_max_chars` characters. Deltas are provisional and may include text the
  model wrote before a tool call: the `assistant.message.completed` message is the record. A turn
  whose models cannot stream produces only the final message. Streamed model calls bypass the
  model-response cache, as streaming runs always have; set `enabled: false` to keep caching turns.
  Delta events carry only model text, never tool arguments or results, and are not audited.
  With `conversation_streaming.tool_steps: true` (off by default) each tool call also arrives, as
  `agent.tool.started` (`{call_id, tool, status, side_effect, argument_keys}`) and
  `agent.tool.completed` (`{call_id, tool, status, side_effect, result_redacted, result_chars,
  artifact_count}`): names and sizes, never arguments or results. A UI that needs more reads the
  run's own events, by the run id the turn announces.
- **announces its run** with `agent.run.started` (`{run_id, agent}`) as soon as the run exists, and
  stores the id on the assistant message's `run_ids` at once, while the turn still streams.
- **pauses** when its run awaits an approval or a clarification (its own, or, from 0.2.0b3, a
  delegated child run's, with `child_run_id`), or its recovered run awaits the caller's
  credentials. The assistant message moves to `awaiting_approval`, `awaiting_input` or
  `awaiting_credentials` and its `pending` field (also in the event) carries what a UI needs:
  `kind`, `turn_id`, `run_id`, `approval_id`, `tool`, `proposed_action`, `side_effect_summary`,
  `risk`, `expires_at`, `options`, `redacted_parameters` (as in the run's `approval.required`
  event; never raw arguments) and the tool's `parameters_schema`, or the `question` to answer with
  its suggested `choices` (a `core.ask_user` call's).
- **resumes** into the same assistant message when the user answers:

  | Route | Body | Scope |
  | --- | --- | --- |
  | `POST /v1/conversations/{id}/turns/{turn_id}/approval` | `{"decision": "approved" \| "rejected" \| "modified", "modified_parameters": {...}, "reason": "..."}` | `conversations:write` |
  | `POST /v1/conversations/{id}/turns/{turn_id}/input` | `{"text": "..."}` | `conversations:write` |
  | `POST /v1/conversations/{id}/turns/{turn_id}/credentials` (0.2.0b3) | none: the credentials are the headers `api.credential_headers` lists | `conversations:write` |

  `turn_id` is the user message id (`pending.turn_id`). The authenticated user is recorded as
  `decided_by`. All return `202` with the assistant message id and `streaming`; another tenant or
  user gets `404`; an answer of the wrong kind, a second answer, or an answer to a turn that no
  longer waits gets `409`; an answer after the approval expired ends the turn as `expired` and
  gets `409`; continuing a turn that awaits credentials without any gets `409` and the turn keeps
  waiting. In Python, call `ConversationService.respond(conversation_id, turn_id, tenant_id,
  user_id, ConversationApprovalDecision(...) | ConversationInputAnswer(...) |
  ConversationCredentialsRenewal(), credentials=...)`.

Only one turn per conversation can wait. A new message while one waits is refused with `409`
naming the waiting turn id; answer it or cancel it with `DELETE .../active-response`, which also
cancels the paused run. Deleting the conversation cancels it too.

Each pending turn is stored on its assistant message, so it survives a restart: `recover()` leaves
it waiting and the turn resumes after the restart. If the run was resumed but the process stopped
before the message was updated, recovery follows the run to its end instead of running it again; if
the run ended while the turn waited, the turn ends with that outcome. The maintenance sweep does the
same for turns whose paused run it expires.

A turn that was **streaming** when its process stopped is not lost either. `Container.astart` runs
`Runtime.recover()` and then `ConversationService.recover()`; keep that order when you call them
yourself, so the runs are driven again by this process before their turns are followed. For each
streaming turn, recovery finds its run (the id on the message, or the run store's
`find_by_turn(tenant, conversation, turn)` when the process stopped between starting the run and
storing its id) and never starts the work again:

| The run | The turn |
| --- | --- |
| still works | followed to its end, into the same message |
| completed meanwhile | `completed` with its answer |
| paused (approval, clarification, reconciliation) | `awaiting_approval` or `awaiting_input` with its `pending`; `expired` if the approval expired meanwhile |
| paused for the caller's credentials (`Runtime.recover` paused it: it acted with credentials, which are never stored) | `awaiting_credentials` with `pending.kind: credentials`; continue it with the user's credentials (above) |
| failed, timed out or cancelled | `failed` with the run's reason (below), or `cancelled` |
| none, or gone | `failed`, "interrupted during a service restart", `metadata.error_type: InterruptedResponse`, retryable |

A run that another process drives is polled until it ends; one that nothing drives any more is given
up 30 seconds after its deadline, as interrupted. Settling is a conditional update of the message, so
running `recover()` again, or in two processes at once, settles each turn once. Recovery is still
single-node (one process runs it); the one-active-turn-per-conversation check is per process too, and
leases for several replicas are planned for 0.3. `ConversationService.follow(conversation_id,
turn_id, tenant_id, user_id)` re-attaches to one streaming turn the same way (owner only;
idempotent; a turn with no run yet is returned as it is).

On shutdown, `ConversationService.shutdown()` lets turns finish for its grace period and then
**detaches** the rest from their runs instead of cancelling them: the message stays `streaming` with
its run id, `Runtime.shutdown()` finishes or saves the run, and the next start's `recover()` completes
the turn. A user's cancel (`DELETE .../active-response`) still cancels the turn and its run.

A turn whose run fails keeps why: `metadata` has `error_type: RunFailed`, the run's `reason` (the
`run.failed` event's, such as `budget_refused`, `limit_exceeded` or `timeout`), `run_status`,
`retryable` and the run's token `usage`, plus, when the run reports them (0.2.0b3), `run_error_type`
(`RunResult.error_type`, such as `BudgetExceededError`) and `limit_reached`. `error_type` stays
`RunFailed` for every failed turn, so a host keeps one check. The user is shown a fixed text for known reasons
(`ConversationPresentation.failure_messages`, defaulting to `RUN_FAILURE_MESSAGES`; for
`budget_refused`, that the organization reached its usage limit) and otherwise a generic one, never
the run's error text (the developer error audience shows the redacted error).

Steer a working turn with `POST /v1/conversations/{id}/turns/{turn_id}/steer` (`{"text": "..."}`,
`conversations:write`, owner only) or `ConversationService.steer(conversation_id, turn_id,
tenant_id, user_id, text)`: the text reaches the turn's run (`Runtime.steer`) at its next step. The
conversation gets `assistant.message.steered` (`{turn_id, steer_id, chars}`) and then
`agent.steer.delivered` or `agent.steer.undelivered` (`{count, messages: [{id, chars}]}`), never the
text. A turn with no run, or that has ended, gets `409`.

A conversation created with `allowed_agents` lets each turn choose its agent: `submit(...,
agent="...")` or the message body's `agent`. Any other agent is refused (`ValueError`, `422` over
HTTP); the assistant message records the chosen agent as `agent` (unset for the conversation's own).

`submit(..., run_input="...")` gives the turn's run that text instead of the message's (a date
prefix, attachment references); the stored message and its events keep what the user wrote.
`messages(..., user_id=...)` applies the owner check (`NotFoundError` for another user).

`submit(..., credentials=...)` and `respond(..., credentials=...)` pass the caller's credentials to
the turn's run for its tools (see [tool authoring](tool-authoring.md#credentials-of-the-caller)).
They are held in memory only, never stored, emitted, audited or logged; a turn that pauses drops
them, so pass them again when answering. Over HTTP, `api.credential_headers` (empty by default)
names request headers whose values the run routes (`POST /v1/runs`, `.../clarification`,
`.../approval`) and the conversation routes (messages, turn approval, input and credentials) forward as
credentials, keyed by the lower-case header name, for example `credential_headers:
[authorization]`. Nothing else is forwarded, and a request without those headers forwards none.
List only headers your tools need: they reach every tool of the run. A custom handler takes them by accepting a `credentials` keyword argument in `handle`;
passing credentials to a handler that does not is a `ConfigurationError`.

| Message status | Meaning | Event |
| --- | --- | --- |
| `accepted`, `streaming` | queued, running (also after an answer) | `assistant.message.started`, `agent.run.started`, `assistant.message.delta`, `assistant.message.resumed` |
| `awaiting_approval` | the run waits for an approval decision | `assistant.message.awaiting_approval` |
| `awaiting_input` | the run asked the user a question | `assistant.message.awaiting_input` |
| `awaiting_credentials` | the run was recovered after a restart and needs the caller's credentials again (0.2.0b3) | `assistant.message.awaiting_credentials` |
| `completed` | answered | `assistant.message.completed` |
| `failed` | failed (`metadata.reason`), interrupted (`metadata.error_type: InterruptedResponse`), or the action was rejected (`metadata.reason: approval_rejected`) | `assistant.message.failed` |
| `cancelled` | cancelled by the user or with its run | `assistant.message.cancelled` |
| `expired` | the approval or answer did not come in time | `assistant.message.expired` |

`assistant.message.delta` data is `{message_id, delta}`: text the agent's output policies have
already seen (0.2.0b4). `assistant.message.delta.retracted` (`{message_id, reason}`, 0.2.0b4)
tells the client to discard the deltas shown so far (docs/conversations.md, "What streamed text
shows"). `assistant.message.resumed` data is
`{turn_id, kind, decided_by}` plus `approval_id` and `decision` for approvals or the answer `text`
for input. The awaiting, completed, failed and expired events carry the assistant message, with
`turn_id` on awaiting events. A resumed turn opens a new `conversation.turn` span with
`conversation.turn.resumed=true`; its agent run continues the run's original trace.

`algen_agent_runtime_examples/quickstart_conversation` prints these events for a streamed turn and for one that pauses
for approval and resumes, driven from Python with `ConversationService.submit` and `respond`.
A host that drives conversations from Python (ownership checks, restarts, credentials, custom
handlers) reads [conversations from a host](conversations.md).

Health endpoints are `/health/live` and `/health/ready` (see [Readiness and lifecycle](#readiness-and-lifecycle)). Export OpenTelemetry through a deployment-specific SDK exporter; content capture defaults off. Logs are JSON and redacted (see [Redacted telemetry](#redacted-telemetry)). Alert on run failure ratio, provider circuit openings, approval age, p95 model/tool latency, budget exhaustion, and event-store lag.

## Redacted telemetry

What the Runtime records about a run never carries a credential, and carries personal identifiers
(emails, phone, Aadhaar and card numbers) only where a person wrote them into their own record.
This holds with the default guardrails (`secrets` and `pii` among `guardrail_policy.policies`) and
is proven by the golden telemetry suite (`tests/telemetry`, 0.2.0b5), which plants canary
credentials (`sk-...`, `AKIA...`, `ghp_...`, JWTs, DSN passwords, bearer tokens, credential-named
arguments), personal identifiers, a caller's credential, an `env://` secret, a provider API key and
an MCP OAuth token in every path a run takes, and reads back every sink. The paths: model calls
(streamed and not), tools and their errors, retrieval, approvals, verification, policies, provider
errors, timeouts, conversation turns, workflows, delegation, the HTTP API, steering,
`core.ask_user` and clarification answers, learned memory, uploaded files and run attachments, the
tool-result cache, an MCP server on OAuth, and JSON Schema errors that quote the value they
reject; the stores: in memory, PostgreSQL (every row) and Redis (every key).

| Sink | What it never carries |
| --- | --- |
| Run events (`/v1/runs/{id}/events` over SSE included), the run narrative | credentials and personal identifiers from the input, model output (streamed or not), tool arguments and results, retrieved documents, tool and provider error text, verifier messages, approval notes |
| Audit records | the same; an invalid tool call's error is masked like a run error (0.2.0b5) |
| OpenTelemetry spans, span events and status descriptions | the same, with content capture off and with `telemetry.include_content` / `include_conversation_content` on (captured content is masked); an exception leaving a span is recorded masked (0.2.0b5, below) |
| OpenTelemetry metrics | content of any kind: metric attributes are names, ids, counts and outcomes |
| Logs of the Runtime's loggers, under `configure_logging` (as `algen-agent-runtime serve` logs) or the host's own structlog or `logging` configuration (0.2.0b5, [below](#logs-under-a-hosts-own-logging)) | credentials in any field; personal identifiers in an exception's traceback (0.2.0b5) |
| Traccia (enrichment and export processors) | the same as the spans: Runtime spans and their exceptions go through the same masking |
| A run's error (`RunState.error`, `run.failed`, API responses) | credentials and, since 0.2.0b5, personal identifiers |
| Every API error body (`detail` of a 400, 404, 409, 413, 422, 502 or 503, the tool-execution and MCP OAuth routes included), `/health/ready` reasons, `container.degraded_dependencies`, a failed work item's `error` (distributed workers), a developer-audience conversation error | credentials and personal identifiers (0.2.0b5); the error keeps its actionable text |
| Steering text, `core.ask_user` and clarification answers | credentials and personal identifiers, as the agent's `secrets` and `pii` policies mask its input: steering held for a paused run (its state, `RunResult.undelivered_steering`, `steer.*` events with content capture on) is stored masked (0.2.0b5) |
| Usage meter calls (`MeterCall`) | content of any kind: ids, provider, model and token counts |
| Credentials the Runtime holds (caller credentials, `env://` secrets, provider keys, MCP OAuth tokens and an MCP server's `env://` token, headers and environment) | every sink and store, the run's own records included: they stay in the process's memory, and a tool (declared HTTP or MCP) whose server echoes one back has it masked in its result and error (MCP since 0.2.0b5); an MCP OAuth token is stored only encrypted (`v1.` AES-GCM ciphertext bound to its tenant) |
| Redis keys (runs, session memory, the tool-result cache) | the same as the in-memory and PostgreSQL stores (0.2.0b5 suite) |

**What a run's working data keeps.** The run's own records are what it needs to continue, and the
suite pins these exceptions rather than hiding them:

- the run's messages (`RunState.messages`) and the tool-execution ledger keep what the guardrails
  let through: a value under a credential-named key in a tool's structured result
  (`{"password": ...}`) reaches the model, the run's messages and the ledger, since the `secrets`
  guardrail masks credentials by their shape in text and leaves structured fields to the tool (a
  `next_page_token` must reach the model); every telemetry sink still masks it by its key. The
  model's own tool call is kept as it wrote it, also when a redaction refused it;
- an agent whose `guardrail_policy.tool_policies` leaves `secrets` or `pii` out gets its tools'
  payloads unmasked in its messages and ledger, never in telemetry;
- a tool call's arguments as approved (or as an approver modified them) are kept to run and replay
  the call, and shown to approvers through `redact_parameters`;
- the user's own conversation messages, their events and the conversation's history keep what the
  user wrote; an approver's note keeps the personal data they wrote (credentials are masked);
- a workflow's values (its input and what its handlers return) are kept in its checkpoint;
- the tool-result cache (`cache.policies.tool_results`, memory or Redis) keeps a result as the
  ledger does;
- an uploaded file, its name and its metadata are the user's own record, returned to whoever may
  read it; credentials in its metadata are masked when it is uploaded (0.2.0b5). The name is a
  query parameter of `POST /v1/artifacts`, so an access log that records query strings (the ASGI
  server's, a proxy's) carries it: see [what a host still owns](#what-a-host-still-owns).

**Changes in 0.2.0b5.** The suite found these leaks in `0.2.0b4`; each is fixed without changing
a span's, event's or record's shape:

- An exception leaving a Runtime span (a tool, provider, policy or verifier error) was recorded by
  OpenTelemetry (and Traccia) with its raw message and traceback, in the `exception` event and the
  span's status description. Runtime tracers now record it themselves, masked: the same
  `exception` event (`exception.type`, `exception.message`, `exception.stacktrace`,
  `exception.escaped`) and the same `ERROR` status `"<Type>: <message>"`, with credentials and
  personal identifiers masked. This works with any tracer an `ObservabilityAdapter.tracer()`
  returns (a custom adapter's own `span_scope` records as it chooses): the
  exception is recorded inside the span and re-raised after it closes.
- A run's error and a tool error shown to the model masked credentials but not personal
  identifiers; they mask both now (the model-facing text follows the agent's `pii` tool policy and
  its `exempt_entities`).
- An input the `input` boundary refused (prompt injection, a failing policy) was stored unmasked in
  the run's state; it is stored as the agent's `secrets` and `pii` policies would have masked it.
- A verifier whose findings or repair hint quoted the output put it in the repair request the
  model reads; the request is masked.
- A workflow node's error (`workflow.node.failed`, `workflow.failed`, the checkpoint) and an
  analytical node's error carried the exception's raw text; they are masked.
- An invalid tool call's audit record quoted the malformed arguments with personal data.
- An OpenAI-compatible provider that quotes the API key it was sent ("Incorrect API key provided:
  ...") put the key in the run's error; the key is masked whatever its shape.
- A declared HTTP tool whose API echoes the credential it was sent (an `env://` secret or the
  caller's) handed it to the model, the run's messages and the ledger; the tool masks the
  credentials it sent (bearer, header, caller and Basic, decoded) in what it returns.
- An approver's note was stored with any credential in it; it is masked.
- A conversation's title, taken from its first message, and the `conversation.title` span attribute
  carried a credential from that message; the title masks credentials and the span attribute masks
  personal identifiers too. Conversation content captured on the turn span
  (`include_conversation_content`) masks personal identifiers as well as credentials.
- The service log's redaction left personal identifiers in an exception's traceback; it masks them
  in the `exception` and `stack` fields (fields the Runtime chooses, such as `user_id`, are kept).
- Steering text sent to a paused run was kept unmasked until it was delivered: in the run's state
  (memory, PostgreSQL, Redis), in `RunResult.undelivered_steering` and, with content capture on,
  in `steer.delivered` / `steer.undelivered` events. It is masked when it is queued, as the agent's
  `secrets` and `pii` policies mask an input; delivery still runs every `input` policy.
- An MCP server that echoes the credential it was sent (the caller's OAuth access token, or the
  server's `env://` token, secret headers or stdio environment) handed it to the model, the run's
  messages, the ledger and spans with content capture on; the tool masks every credential it sent
  in its result, structured result and error. A raised error is no longer chained to the server's
  exception (whose traceback would quote it) and names its type instead:
  `MCP tool <name> execution error (<Type>): <masked message>`.
- The API's error handlers returned the exception's text as `detail` (`str(exc)`), as did the
  tool-execution compensate, resolve and reconcile routes and the MCP OAuth routes; the readiness
  reasons and `container.degraded_dependencies` masked URLs and `token=`-style pairs but not token
  shapes or personal data; a distributed worker stored the exception's text in the work item's
  row; a developer-audience conversation error was cut at 500 characters before masking. Each is
  masked by `redact_error_text` now; a framework adapter's FAILED message and a governed tool's
  error to a framework's model mask personal data too.
- A credential in an uploaded file's `x-artifact-metadata` was stored and listed as written; it is
  masked as a conversation's metadata is.
- A conversation's title cut its first message at 80 characters, so it could end in part of an
  email, phone or card number that masking no longer recognises (in the `conversation.title`
  span attribute); the title is now cut before an identifier that does not fit whole.
- The Runtime's loggers handed a host's structlog configuration the raw exception (`exc_info`)
  and unmasked fields when the host did not use `configure_logging`, and its stdlib loggers
  (authentication audit, workflow service, startup recovery) logged raw tracebacks; see below.

**The golden files.** `tests/telemetry/golden/*.json` pin the shape of each scenario's run events,
spans (name, parent, status, attribute keys and value types, events), audit records, metric
attributes and log events, with ids and timestamps normalised away. An unannounced change in what
the Runtime records fails CI. After an intended change, regenerate them and review the diff:

```bash
ALGEN_UPDATE_GOLDEN=1 python -m pytest -q -p no:cacheprovider tests/telemetry
```

The PostgreSQL variant (`tests/telemetry/test_golden_telemetry_postgres.py`) reads every row of
every table in a fresh schema after the same scenarios, a restart that recovers a run and an MCP
OAuth token write, and checks that the model and tool path records the same shape as on the
in-memory stores. The Redis variant (`tests/telemetry/test_golden_telemetry_redis.py`, 0.2.0b5)
runs the model and tool path, a paused run with steering waiting, a failing tool and a
conversation turn with a caller credential on Redis runs, session memory and the tool-result
cache, and reads every key and value of its own Redis database (while the run is paused and at
the end). Run both with `scripts/integration-tests.sh tests/telemetry`; they skip without
`POSTGRES_DSN` / `REDIS_URL`.

### Logs under a host's own logging

`configure_logging` installs `redact_log_event` (`algen_agent_runtime.security`, a structlog
processor), which masks every line. A host that embeds the Runtime usually keeps its own
structlog configuration: structlog's default (`ConsoleRenderer`, which prints an exception's
traceback, and its local variables when `rich` is installed) or a chain that sends exceptions to an
error tracker. Since 0.2.0b5 the Runtime's own loggers protect themselves there without touching
that configuration:

- when the host's structlog processors do not include `redact_log_event`, every event a Runtime
  logger writes is masked before the host's processors see it (credentials in every field and
  bound value), and an exception is passed as its masked traceback in the `exception` field
  (what `format_exc_info` writes) instead of the exception object;
- when they do include it (`configure_logging`, or a host that adds it after `format_exc_info`),
  events pass through as before, exception objects included, and the processor masks the output;
- the Runtime's few stdlib `logging` calls that reported an exception (authentication audit
  failures, a workflow that stopped with an error, startup workflow recovery) log its masked
  traceback as text, with no `exc_info`, so the host's handlers never format the raw exception.

`tests/telemetry/test_golden_telemetry_host_logging.py` runs failing runs under structlog's
default configuration with an error-tracker processor in front and finds no canary in the
console output, the tracker or stdlib records. A host that wants its own error tracker to get
the exception objects adds `redact_log_event` to its chain:

```python
import structlog
from algen_agent_runtime.security import redact_log_event

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        sentry_processor,  # or any processor that wants exc_info
        structlog.processors.format_exc_info,
        redact_log_event,
        structlog.processors.JSONRenderer(),
    ]
)
```

`redact_error_text(error)` (an exception's text with credentials and personal identifiers masked,
as the Runtime shows errors) and `redact_held(value, held)` (mask credentials you hold wherever a
reply echoes them) are in `algen_agent_runtime.security` too.

### What a host still owns

The Runtime cannot see these, so the suite cannot prove them; a host checks its own:

- **Access logs.** The ASGI server's or a proxy's access log records request paths and query
  strings: an uploaded file's name (`POST /v1/artifacts?name=...`) and ids. Turn query strings
  off in access logs, or accept that file names reach them.
- **Unhandled exceptions.** An exception that escapes a route (a bug, or a host scanner or hook
  that raises) is logged by the ASGI server (`uvicorn.error`) with its raw traceback; the
  Runtime's own errors are handled and masked before that.
- **The host's own code.** Spans, logs and error reports the host writes itself, around
  `Runtime.run` or a conversation, are outside the Runtime's tracers and loggers: wrap them with
  `redact_error_text` / `redact_secrets` / `redact_pii`, or add `redact_log_event` to the host's
  structlog chain.
- **The CLI.** `algen-agent-runtime` commands print a configuration error's text to the
  operator's terminal unmasked (it names settings and environment variables, not run data).

## Traccia

Traccia is an optional OpenTelemetry-native observability backend. Install it separately so standard OTLP deployments do not carry the dependency:

```bash
pip install -e '.[traccia]'
```

Enable it in YAML:

```yaml
telemetry:
  enabled: true
  service_name: algen-agent-runtime
  trace_level: detailed
  include_content: false
  include_conversation_content: false
  max_content_chars: 16384
  # Optional second exporter for dual delivery to another OTLP backend:
  # otlp_endpoint: https://otel-collector.example.com/v1/traces
  # Runtime metrics (runs, models, tools, approvals, API, stores...) to an OTLP collector:
  # otlp_metrics_endpoint: https://otel-collector.example.com/v1/metrics
  # otlp_metrics_export_interval_seconds: 60
  traccia:
    enabled: true
    api_key: env://TRACCIA_API_KEY
    endpoint: https://api.traccia.ai/v2/traces
    metrics_endpoint: https://api.traccia.ai/v2/metrics
    environment: production
    project_id: customer-assistant
    sample_rate: 1.0
    enable_patching: false
    enable_token_counting: true
    enable_costs: true
    enable_metrics: true
    redact_pii: true
    governance_enabled: false
    governance_fail_open: false
    governance_agent_id: my-platform-agent-id
    max_spans_per_second: 100
    flush_timeout_seconds: 5
    export_whole_runs: true        # send each run's spans together (default)
    run_export_max_spans: 2000     # flush a run early past this many spans
    run_export_max_seconds: 300    # or once it has been open this long
    export_foreign_traces: false   # send only traces the Runtime started (default)
```

Set `TRACCIA_API_KEY` through the deployment secret manager. Alternatively, omit `api_key` here and let the Traccia SDK load `TRACCIA_API_KEY` or `traccia.toml`. Never put a literal key in YAML.

Algen Agent Runtime initializes Traccia once with `service_role: orchestrator` and `auto_start_trace: false`, scopes each run with its stable logical agent identity, and stops and flushes the SDK during FastAPI shutdown. One `agent.run` root span groups the context, model, tool, verification, and memory spans for an execution. Algen Agent Runtime stamps Traccia-compatible `agent.id`, `agent.name`, `session.id`, tenant, environment, and `llm.usage.*` attributes directly, so identity and provider-reported token usage do not depend on provider SDK auto-instrumentation. With Traccia enabled, every Runtime span (run, step, planning, context, policy, model, tool,
verification, memory and conversation spans) is created through Traccia's tracer via the
observability adapter's `tracer()`, so the SDK's enrichment processors (agent identity, token
counting, cost annotation, guardrail detection, governance) see all of them; orchestration code still
depends only on the adapter, not on Traccia types. Without Traccia the same spans use the
OpenTelemetry API.

Every Runtime span carries a `span.type`: `agent`, `step`, `planning`, `context`, `policy_pipeline`,
`guardrail`, `LLM`, `tool`, `verification`, `memory` or `cache`.

**A failed run reads as failed** (since 0.2.0b6). A run handles its own errors, so none leaves its
`agent.run` span; the span's status is set from the run instead: `ERROR` when the run ends `failed`
or `timed_out`, with the run's masked error (`<error_type>: <error>`) as the description, and left
unset otherwise (a completed, paused or cancelled run). Up to 0.2.0b5 it stayed unset, which
exporters such as Traccia report as OK. `agent.run.model_call_failures` counts the model call
attempts of that drive that ended in a provider error or a rejected response (`agent.run.model_calls`
counts only answers), and is left out when there were none. An `agent.model.call` span is
`span.type=LLM` with the requested `llm.vendor`, `llm.model` and `gen_ai.request.model` before the
call is made, so a call the provider refused can still be found by model; the response's values
replace them when it answers. Each exception is recorded once on a span (on a Traccia span it was
recorded twice up to 0.2.0b5).

**Streamed text checks are counted, not traced one by one** (since 0.2.0b6). A streamed answer is
checked by the `after_model` and `final_response` policies piece by piece, several times per piece,
so a secret split across chunks is still masked. Up to 0.2.0b5 each of those checks opened a
`guardrail.<name>` span under `agent.model.call`: hundreds per answer. Now the checks still run but
get no span each; the model call records `guardrail.stream.checks`, `guardrail.stream.releases` and
`guardrail.stream.withheld` (true when a policy refused the streamed text). The complete answer is
still checked, and traced with a `guardrail.<name>` span per policy, by the run's own `after_model`
and `final_response`. A failed tool (`tool.status: failed`, whether it raised or returned
`failed=True`) sets its `agent.tool.call` span status to `ERROR`; and every Runtime span carries
`agent.type`, so an exporter that fills a missing one with its own default (Traccia's is
`workflow`) no longer makes it differ between spans of one run.

#### Traccia policy enforcement (`governance_enabled`)

Traccia's platform policies (Spend Cap, Model Boundary, Loop Cap, tool approvals) are opt-in and
separate from Runtime guardrails. Since 0.2.0b6, with `governance_enabled: true` (and traccia
0.1.36 or later, which the `traccia` extra requires), the Runtime enforces them itself, per call,
through Traccia's policy enforcement point:

| When | What the Runtime asks Traccia | What a refusal does |
| --- | --- | --- |
| Every drive of a run: new, resumed after a pause, recovered at start, delegated child | the agent's status (`GET /api/v1/agents/{id}/status`, cached 60 s by the SDK) | the run fails before its next step |
| Every model call, for each candidate the router tries, streamed or not | `POST /api/v1/policy/check` with the model, vendor, token estimate and output cap | the router tries its next candidate; when every candidate is refused the run fails |
| After each allowed model call | the settle of any spend reservation, with the tokens used (and the configured price when set), or a release when the call failed or was cancelled | — |
| Every tool call, inside `ToolExecutor.execute`, after the Runtime's own approval, permission, schema and `before_tool` checks | `POST /api/v1/policy/check` with the tool name and its arguments, credential-named values masked | the call is not recorded or run; the model sees the refusal like any other refused tool call |

- **What leaves the Runtime.** A model check carries no prompt text: Traccia receives the router's
  token estimate, not the messages. A tool check carries the tool's arguments with credentials
  masked (`redact`), as Traccia's tool policies (freshness, customer limits) need them.
- **Refusals.** A refusal is a `GovernanceDeniedError` (a `PolicyDeniedError`). `run.failed` carries
  `reason: governance_denied` and a `code`: `governance.blocked` (the agent is blocked or a policy
  denied the call), `governance.approval_pending` (Traccia queued the call for an approval in its
  console; the Runtime does not wait for it), `governance.reshape_refused` (Traccia asked for a model
  the agent's `model_allowlist` does not allow) or `governance.unavailable` (Traccia could not be
  asked, or rejected the API key, and the fail mode is closed).
- **Reshape.** When Traccia asks for a cheaper model or a lower output cap, the router sends the call
  that way, but only to a model of the same provider that the agent's `model_allowlist` allows, and
  never with a higher output cap than the request's.
- **Fail mode.** `governance_fail_open: false` (the default) sends Traccia `policy_fail_mode: closed`:
  when Traccia gives no answer, the call is refused. `true` sends `open`. A rejected API key, a block
  or a deny always refuses.
- **Agent id.** Checks are made for the run's agent (`agent.logical_id`). `governance_agent_id`, when
  set, replaces it for the checks and for the Traccia run identity on spans.
- **Not covered.** Calls made outside a run (`router.generate` called directly, workflow nodes that
  are not agent steps) are not checked. A host's own code is not either: wrap it with Traccia's
  `govern()` (`container.observability.govern(...)`) if it calls models itself.

Up to 0.2.0b5 this setting was accepted but nothing applied it, and a host had to wrap each run with
`govern()`, which checked only the agent status. That wrapper is no longer needed for Runtime runs.

Another policy service can be plugged in the same way with `build_container(call_governor=...)`
(`algen_agent_runtime.governance.CallGovernor`); see the extension skill. The Runtime's agent token,
cost, step and timeout budgets stay local, deterministic termination ceilings.

Each policy boundary emits a clearly named pipeline span such as `agent.policy.input`,
`agent.policy.before_model`, or `agent.policy.after_tool`. The bounded span names share
`policy.operation=agent.policy.evaluate` for aggregation and carry `policy.boundary`,
`policy.subject_type`, and invoked, triggered, and skipped policy counts. Only
policies whose `applies_to` contract includes that boundary are evaluated. Applicable Runtime
guardrails emit child spans with `span.type=guardrail`, `guardrail.name`, `guardrail.category`,
`guardrail.triggered`, `guardrail.enforcement_mode`, `guardrail.boundary`, and reason code. Custom
policies should declare `applies_to: frozenset[PolicyPoint]`; legacy policies without the field remain
applicable to every boundary for compatibility.
With Traccia enabled, the observability adapter creates these spans through the SDK's
`guardrail_span()` helper. The SDK therefore classifies them as high-confidence Tier-A findings and
aggregates `guardrail.summary`, detected categories, missing coverage, and findings onto the root
conversation trace for Guardrail Posture. Conversation and standalone run roots are created through
the Traccia span lifecycle when this adapter is active; a raw OpenTelemetry root bypasses Traccia's
pre-export enrichment processors and cannot receive that summary. Without Traccia, the adapter emits the same portable
OpenTelemetry contract. Detection observes whether a Runtime guardrail ran or fired; it does not
execute or enforce that guardrail.

Conversation handlers follow Traccia's session model: one user message creates one
`conversation.turn` trace, while every turn in that conversation shares the stable conversation ID as
`session.id`. Agent runs started by the handler are child spans in that interaction trace, including
parallel agents, while their own `agent.id` attributes preserve specialist attribution. The turn root
also records `interaction.id`, user/tenant IDs, outcome, child-run count, and content-block count.
This gives the platform both per-turn timelines and session-level duration/token/cost rollups.

`include_conversation_content` controls only the redacted user message and narrative assistant text (credentials
masked, and personal identifiers since 0.2.0b5) on
the turn span. It is separate from `include_content`, which controls substantially more sensitive LLM
messages, retrieved context, and tool inputs/outputs. Keep both disabled unless the tenant's data policy
explicitly permits export.

The Traccia adapter registers the SDK's underlying OpenTelemetry provider as the process-global provider before execution. Initialize Traccia before any other component installs a global OTEL provider; conflicting providers are rejected with an actionable configuration error rather than silently dropping spans.

**Whole-run export.** OpenTelemetry's batch processor exports whatever spans have ended each time its
timer fires, so a run used to leave in several batches with its `agent.run` root, which ends last, in
the final one; a backend that lost or rejected one batch showed a run with a hole, or child spans whose
parent never arrived. With `export_whole_runs` (the default), the adapter puts a
`RunScopedExportProcessor` in front of the export processors present when Traccia starts: it holds a
trace's spans until the span that opened it in this process ends, then hands them over together. A
run past `run_export_max_spans` spans or open longer than `run_export_max_seconds` is flushed early, and
the rest follows its root. The root records `agent.run.span_count`, the number of spans the run
emitted, so a backend can tell a whole trace from a partial one. Other OpenTelemetry deployments can
use `install_run_scoped_export(provider)` from `algen_agent_runtime.observability.run_export`.

**Foreign traces.** Traccia's provider is the process-global one, so a library that traces through
the global provider (FastAPI's request tracing, an httpx or SQLAlchemy instrumentor) reaches the same
exporters, with no agent identity; Traccia files those spans under `unknown-agent-name`. With
`export_foreign_traces: false` (the default), the adapter puts a `RuntimeTraceFilterProcessor` in front
of the export processors present when Traccia starts (in front of the whole-run processor when that is
on): a trace is exported only when the span that opened it in this process is a Runtime root, and
every other trace is dropped whole, including spans that end after its root. A Runtime root is either:

- a span carrying `algen.runtime.root=true`: `conversation.turn`, an `agent.run` that opens its trace
  (a standalone run, or a resumed run under its stored parent; a run inside a turn is the turn's
  child and is not marked), or
- a span created by a Runtime tracer (instrumentation scope `algen_agent_runtime.*`), so Runtime spans
  that start without a run, such as `model_service.invoke`, `conversation.feedback` or
  `distributed_work.execute`, keep reaching Traccia.

A run started while an HTTP request span is current, as when a FastAPI handler starts it, opens its
own trace instead of becoming the request's child, so it is exported whole and not dropped with the
request. A Runtime component span created inside an application's request span, outside any run,
belongs to the request's trace and is dropped with it. Set `export_foreign_traces: true`
(`ALGEN_AGENT_RUNTIME__TELEMETRY__TRACCIA__EXPORT_FOREIGN_TRACES=true`) to send everything as before,
with runs as children of the request that started them, when an application wants its own spans in
Traccia. An exporter added after Traccia starts, such as `telemetry.otlp_endpoint`, is not filtered.
Other OpenTelemetry deployments can use `install_runtime_trace_filter(provider)` from
`algen_agent_runtime.observability.runtime_traces`.

**Resumed runs.** A run stores its first `agent.run` span in `RunState.trace_parent`; when it resumes
after an approval or a pause, the new `agent.run` is a child of that span, so the whole run is one
trace even across processes.

**Metrics.** The Runtime records OpenTelemetry metrics: since `0.2.0b5` runs, pauses,
approvals, model and tool calls, policy denials, HTTP requests, store outages, event backpressure,
conversation turns and workflow runs, besides cache operations, governance decisions,
authentication attempts, analytical nodes, distributed work items, method and model-service calls
(the [metrics reference](#metrics-reference), with dashboards and alert rules). Set `telemetry.otlp_metrics_endpoint` to an OTLP/HTTP metrics endpoint
to export them: the Runtime installs a meter provider with a periodic reader
(`otlp_metrics_export_interval_seconds`, default 60). `otlp_endpoint` alone exports traces only,
and no meter provider is installed, so an application can install its own. Traccia's metrics
(`traccia.enable_metrics`, `traccia.metrics_endpoint`) are configured by the Traccia SDK. A meter
provider installed before the Runtime applies its telemetry settings, by Traccia or by the
application, is kept, and `otlp_metrics_endpoint` is then ignored with a warning, because a
provider's readers are fixed when it is built. The endpoint is used as given, so include the
path (`https://collector:4318/v1/metrics`, not `https://collector:4318`). The interval setting
always applies, so `OTEL_METRIC_EXPORT_INTERVAL` has no effect. The Runtime flushes its meter
provider when the API shuts down. The meter provider (and the tracer provider `otlp_endpoint`
installs) report `service.name` from `telemetry.service_name` since 0.2.0b5, so Prometheus's
`job` label is the service's name rather than `unknown_service:python`; `OTEL_SERVICE_NAME`, when
set, still wins, and `OTEL_RESOURCE_ATTRIBUTES` adds attributes. A provider installed by Traccia or
the application keeps its own resource.

To export the same spans to Traccia and another OTLP backend, also set `telemetry.otlp_endpoint`. Algen Agent Runtime attaches the standard OTLP processor to Traccia's OpenTelemetry provider. Leave it unset when Traccia is the only destination to prevent duplicate delivery.

Automatic library patching defaults off because Algen Agent Runtime already traces normalized model and tool boundaries. Enable it only when deployment plugins make otherwise invisible SDK calls, and review content capture first. `telemetry.include_content` remains false by default. When explicitly enabled, Algen Agent Runtime emits redacted `llm.prompt`, `llm.completion`, normalized model messages, and tool input/output attributes, each bounded by `telemetry.max_content_chars`. `redact_pii` enables Traccia's additional best-effort processor; neither mechanism replaces upstream data-minimization policy.

`telemetry.trace_level` controls runtime span volume. `minimal` keeps the decision chain: the
conversation turn and agent run, each step, model and tool calls, one `agent.policy.<checkpoint>`
summary per checkpoint (policies invoked, triggered and skipped), verification, analytical spans and
guardrails that fired. `standard` adds context building and memory writes; `detailed` adds planning,
cache operations and every guardrail evaluation, fired or not. The tool executor's policy spans
follow the same level. The default is `detailed` for backward compatibility. This setting
changes trace detail, while `sample_rate` independently controls how many complete traces are kept.

Agent, planning, step, context, policy, model, tool, verification, and memory spans carry provider-neutral operational metadata. Agent identity is on every span; descriptive attributes (description, tags, capabilities, planning strategy, run mode) are on the run root only, and empty values are left out.

What each span records without any content (`include_content` adds prompts, answers and tool payloads):

| Span | Analysis signals |
| --- | --- |
| `agent.run` | status, outcome, step, model, tool and retry counts, input and output tokens, `agent.run.input_chars`, `agent.run.output_chars`, `agent.run.span_count`, and a cost only when provider rates priced the run |
| `agent.model.call` | model, finish reason, latency, `llm.time_to_first_token_ms` on streamed calls, `agent.model.prepare_ms` (policy checks and event delivery before the call), message and tool counts sent, `llm.response.tool_names` requested, `llm.response.output_chars` |
| `agent.tool.call` | tool, side effect, idempotency, `tool.argument_keys`, status, `error.type` on failure, `tool.result_chars` |
| `agent.context.build` | builder, message count, retrieved source IDs and `retrieval.scores` |

Tokens follow both conventions without duplicates: `llm.usage.prompt_tokens` is the uncached input,
beside `llm.usage.cache_read_tokens` and `llm.usage.cache_write_tokens`, as Traccia prices them;
`gen_ai.usage.input_tokens` is the whole prompt, as OpenTelemetry's GenAI conventions define it, with
`gen_ai.usage.cache_read.input_tokens` and `gen_ai.usage.cache_creation.input_tokens`. A model span
carries `llm.cost.usd` only when configured provider rates priced the call; an unpriced call has no
cost rather than 0.0, so Traccia's cost processor prices it from its own table. Pricing and billing
fields owned by the Traccia ingestion service are not forged by Algen Agent Runtime.

**Run narrative.** `GET /v1/runs/{run_id}/narrative` (scope `runs:read`) and
`AgentRuntime.narrative(run_id, tenant_id)` return the run in order from its stored state and events:
context built, model calls with the tools they requested, tool calls with argument keys and result
sizes, approvals, policies that acted, verification, memory and the outcome, with totals for tokens,
cost and duration and the run's `trace_id`. It carries no prompt, answer or tool content and does not
depend on what a tracing backend received, so it is the first thing to hand an analyst or an agent.

Environment-only activation is also supported:

```bash
export ALGEN_AGENT_RUNTIME__TELEMETRY__TRACCIA__ENABLED=true
export ALGEN_AGENT_RUNTIME__TELEMETRY__TRACCIA__ENVIRONMENT=production
export TRACCIA_API_KEY='resolved-by-your-secret-manager'
```

Library users should call `await container.astart()` before accepting traffic and
`await container.aclose()` during shutdown. These initialize durable stores, recover ordinary agent
runs, drain active work, close database clients, and flush pending telemetry. Application hosts must
add multi-agent workflow recovery after startup because only the application can safely construct
its trusted workflow hooks.

If runs succeed but do not appear at the ingestion endpoint, first confirm the process executes `container.close()` or FastAPI lifespan shutdown. Set `TRACCIA_DEBUG=true` temporarily to surface exporter diagnostics, verify that the workspace key matches the configured endpoint, and check outbound access to the endpoint. Keep the flush timeout above the deployment's expected exporter latency.

The ordinary agent/conversation background scheduler remains process-local. For analytical graphs,
enqueue a stable deduplication key in `container.work_queue` and run `DistributedWorker` processes
with a registered graph handler. PostgreSQL claims use leases and `SKIP LOCKED`; renew leases for work
that may exceed the configured interval. Graph nodes checkpoint independently, so retry handlers must
resume the graph rather than replay completed side effects. PostgreSQL-backed SSE subscriptions poll
durable history to receive cross-process events. Schema initialization is automatic by default and
can be disabled when an external schema-management process owns it.

Cancellation is cooperative for provider/tool adapters. Keep adapter timeouts lower than run deadlines. Graceful shutdown should stop accepting runs, cancel active tasks, flush telemetry, and leave resumable checkpoints.

## Sealing a host's own secrets (`AesGcmCipher`)

A host that stores secrets of its own (a user's mail refresh token, a legacy DSN) can seal them with
the cipher the Runtime uses for MCP OAuth tokens, instead of a helper of its own. Public since
0.2.0b6 in `algen_agent_runtime.security`; it needs the `encryption` extra
(`pip install 'algen-agent-runtime[encryption]'`).

- **Sealing.** `AesGcmCipher` is AES-256-GCM with a random nonce per value. `encrypt(plaintext,
  associated_data)` returns text you can store; `decrypt(sealed, associated_data)` returns the bytes.
  `associated_data` binds the value to its row: a value copied to another tenant's or user's row
  fails with `DecryptionError` (as do a wrong key and tampering), which says nothing about the
  contents.
- **Keys.** Keys are `env://` references to a base64 32-byte key; `generate_key()` makes one.
  Never put a key in configuration or code.
- **Rotation.** Put the new key first and the old ones under `previous`: the first key seals, every
  key opens. `needs_rotation(sealed)` says whether a value was sealed with an older key, so you
  re-seal it when you read it; once no value needs the old key, drop it.
- **Another cipher.** `SecretCipher` is the protocol (`encrypt` / `decrypt`) a KMS-backed cipher
  implements.

```python
from algen_agent_runtime.security import AesGcmCipher

cipher = AesGcmCipher.from_references("env://HRMS_SECRET_KEY", previous=["env://HRMS_SECRET_KEY_2026"])
row = f"tenant={tenant_id};user={user_id};secret=outlook_refresh".encode()

stored = cipher.encrypt(refresh_token.encode(), row)       # save `stored`
token = cipher.decrypt(stored, row).decode()                # read it back
if cipher.needs_rotation(stored):                           # sealed with the 2026 key
    stored = cipher.encrypt(token.encode(), row)            # save the re-sealed value
```

## Outbound HTTP and Egress Network Controls

Outbound HTTP requests from tools (`core.http`, `remote_tool`) and remote model services (`HTTPModelService`) are guarded against Server-Side Request Forgery (SSRF) and DNS rebinding:

1. **DNS Rebinding TOCTOU Elimination:**
   - Outbound connections use `create_safe_http_client`, backed by `SafeNetworkBackend`.
   - The runtime resolves destination hostnames once in worker threads, validates every resolved address against SSRF policies, and connects the TCP socket directly to the validated IP. No secondary DNS resolution occurs at the transport layer, eliminating time-of-check-to-time-of-use rebinding windows.
   - For HTTPS destinations, TLS Server Name Indication (SNI) and certificate verification continue to validate against the original requested hostname.

2. **Default Deny Policies:**
   - Private networks (RFC 1918 `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), loopback (`127.0.0.0/8`, `::1`), link-local (`169.254.0.0/16`, `fe80::/10`), carrier-grade NAT (`100.64.0.0/10`), and cloud metadata IP addresses (`169.254.169.254`, `169.254.170.2`, `[fd00:ec2::254]`, `100.100.100.200`) are blocked by default.
   - If a host resolves to multiple IP records (e.g. dual-homed or round-robin), resolution **fails closed** if any record is private or forbidden.
   - Schemes are restricted strictly to `http` and `https`, and URLs with embedded user credentials (`user:pass@`) are denied.
   - IPv6 transition addresses are refused (since 0.2.0b4): 6to4 (`2002::/16`), Teredo (`2001::/32`) and NAT64 (`64:ff9b::/96`), whatever IPv4 address they carry; use the IPv4 address. Before, a 6to4 address such as `2002:7f00:1::` (loopback) passed on Python releases that call `2002::/16` global.

3. **Allowlist Configuration & Overrides:**
   - Configure explicit `allowed_hosts` tuples on tools and model services to restrict outbound destinations to known, approved domains or domain suffixes (e.g. `allowed_hosts=("api.partner.com", ".internal.example.com")`).
   - `allow_private_networks=True` can be passed to tools or `create_safe_http_client` when operating in internal VPCs or running local test harnesses. Never enable this flag on tools exposed to untrusted tenant prompts.
   - `core.http` (since 0.2.0b4) refuses every call while `security.allowed_http_hosts` is empty, unless `security.allow_any_public_host: true` says the model may reach any public host. Before, an empty list let it call any public host. **Upgrade:** list the hosts the agent needs in `allowed_http_hosts` (preferred), or set `allow_any_public_host: true` to keep the old behaviour. Declared `http_tools`, MCP and the other clients are unchanged. Its response body is read up to 200,000 bytes as it streams; a longer body is cut and the result has `truncated: true`.

4. **The same checks in a host's own code** (public since 0.2.0b6). When the host fetches a URL a
   user, a record or a model gave it (a résumé link, a webhook target), use the Runtime's client
   instead of a plain `httpx.AsyncClient`, so the same refusals apply:

   ```python
   from algen_agent_runtime.security import create_safe_http_client, validate_outbound_url

   await validate_outbound_url(url)  # PolicyDeniedError for a private, loopback or metadata address
   async with create_safe_http_client(timeout=10, outbound=container.outbound) as client:
       response = await client.get(url)  # the check is repeated on the address it connects to
   ```

   `allowed_hosts=(...)` limits the hosts; `outbound=` applies the deployment's egress proxy and TLS
   identities. Up to 0.2.0b5 both lived only in the private `algen_agent_runtime.security.network`.

5. **Production Defense in Depth:**
   - Application-layer IP pinning protects runtime execution, but a deployment-level egress firewall (e.g., Kubernetes `NetworkPolicy`, AWS Security Groups) or dedicated forward egress proxy (e.g., Envoy, Squid) remains the recommended defense-in-depth boundary for production deployments.
   - The Runtime can send all of its egress through such a proxy; see below.

### Egress proxy

`network.egress_proxy` sends every outbound client the Runtime builds through one HTTP(S)
proxy: `core.http`, declared `http_tools`, `remote_tool`, MCP streamable HTTP and SSE
transports, MCP OAuth discovery and token requests, OIDC discovery and JWKS fetches, workflow
notifications, `HTTPModelService` (when built with the container's `outbound`), and the HTTP
model providers (OpenAI, Azure OpenAI, Anthropic, Mistral, Gemini, xAI, Groq, DeepSeek,
Hugging Face, Ollama and `openai_compatible`).

```yaml
network:
  egress_proxy:
    url: http://egress-proxy.internal:3128   # or env://EGRESS_PROXY_URL; no credentials here
    username: env://EGRESS_PROXY_USER        # optional, sent as Proxy-Authorization (Basic)
    password: env://EGRESS_PROXY_PASSWORD
    no_proxy: [localhost, 127.0.0.0/8, .svc.cluster.local]   # reached directly
    resolve_targets: true
```

- `https://` targets go through a CONNECT tunnel, so TLS stays end to end between the Runtime
  and the target (and `network.remotes` identities and pins still apply); `http://` targets are
  forwarded to the proxy.
- The target is checked before the proxy is contacted, exactly as for a direct connection:
  scheme, `security.allowed_http_hosts`, resolution, and private, link-local and metadata
  addresses. A refused target never reaches the proxy. The proxy host itself may be private
  because it is configured explicitly, and the proxied connection pool can reach nothing else.
- **Limit.** The proxy makes the final connection and resolves the name again, so the
  Runtime's DNS-rebinding pinning protects only up to the proxy. Give the proxy its own egress
  policy: deny private, link-local and metadata ranges and allow only the destinations you
  expect. If the Runtime cannot resolve external names at all, set `resolve_targets: false`;
  it then checks only the allowlist and IP literals and the proxy must enforce the rest.
- Credentials never appear in the proxy URL, logs, `repr` or errors. A `proxy=` passed to
  `create_safe_http_client` must be the configured proxy (otherwise `PolicyDeniedError`), and
  `mounts=` is refused.
- Model provider clients use the proxy only when `network` is configured; otherwise they keep
  `httpx`'s defaults, including `HTTPS_PROXY`. The S3 client, OTLP and Traccia exporters and
  vector-store SDKs are not covered and keep their own proxy settings (normally the
  `HTTPS_PROXY` environment variable).

Hosts that embed the Runtime can build the same clients: `build_outbound_network(settings.network,
environment)` from `algen_agent_runtime.security.outbound`, then
`create_safe_http_client(..., outbound=...)` (checked) or `create_outbound_http_client(outbound)`
(operator-configured endpoints). A built container exposes it as `container.outbound`.

### Egress gate and offline mode

Since 0.2.0b6 a host can decide, call by call, whether the Runtime may reach a model
provider, an MCP HTTP server or an HTTP endpoint. Pass an `EgressGate` to
`build_container(egress_gate=...)`; the Runtime awaits its `check(request)` before:

- every model provider call the router dispatches (`generate`, `stream`, and the `embed` calls of
  retrieval and learned memory, which go through `ModelRouter.embedding_provider`);
- every connection to an MCP `streamable_http` or `sse` server and every tool call on one (stdio
  servers run locally and are not asked about);
- every `core.http` request and every request (each page) of a declared `http_tools` tool, before
  its host is resolved.

```python
from algen_agent_runtime.security import EgressDenied, EgressRequest


class TenantEgressGate:
    async def check(self, request: EgressRequest) -> None:
        if not request.local and request.tenant_id in tenants_without_cloud:
            raise EgressDenied("cloud calls are off for this tenant")


container = build_container(settings, egress_gate=TenantEgressGate())
```

- **What the gate sees.** `EgressRequest` has `kind` (`model`, `mcp`, `http`), `registration_id`
  (the provider's `providers` key, the MCP server's name or the HTTP tool's name), `operation`
  (`generate`, `stream`, `embed`, `connect`, `call_tool`, `request`), `host`, `local`, `model`,
  `tenant_id`, `user_id`, `run_id`, `purpose` and `tool`. Never the prompt, the arguments, the
  URL's path or query, or any other content.
- **Fails closed.** `EgressDenied` refuses the call. Any other exception refuses it too, as
  `EgressDenied` with code `egress.gate_error` (the gate's own error text is not passed on).
  Nothing is sent for a refused call.
- **Fallback.** A refused model candidate is skipped like one that does not fit, so a profile with
  a local fallback answers from it; when every candidate is refused, the router raises the
  `EgressDenied` and the run fails.
- **Audit.** Each refusal is audited as `egress.denied` (outcome `denied`), under the run's tenant
  (or `_egress` for calls made outside one, such as MCP discovery at start), with the request's
  fields and `reason` (the code: `egress.denied`, `egress.gate_error`, `egress.offline`) as
  metadata.
- **Local destinations are asked about too**, with `local=True`: a provider of type `ollama`,
  `local_transformers` or `mock`, or one with `providers.<name>.local: true` (a self-hosted
  `openai_compatible` server, say; a hosted type needs its own `base_url` to be marked local); an
  MCP HTTP server on a loopback address or with `local: true`; an HTTP request to a loopback host.
- **Not covered.** `router.provider(name)` returns the adapter itself, whose calls the gate does
  not see. MCP OAuth token requests, OIDC discovery and JWKS, workflow notifications,
  `HTTPModelService` and `remote_tool` are not asked about; route them through
  `network.egress_proxy` with its own policy. Offline mode refuses the last three at start when
  they are not local (below).
- A host that builds the parts itself passes one `EgressGuard(gate, offline=..., audit=...)` to
  `ModelRouter(egress=...)`, `MCPClientManager(egress=...)`, `http_tool(egress=...)` and
  `http_api_tool(egress=...)`. A built container exposes it as `container.egress`.

`network.mode: offline` (default `online`) refuses every model, MCP and HTTP tool call whose
destination is not local, and refuses at start what the Runtime cannot check call by call:

```yaml
network:
  mode: offline
  offline_plugins: [files]   # plugins and toolkits you checked call only local destinations
providers:
  local:
    type: ollama
    default_model: llama3.1
  on_prem:
    type: openai_compatible
    base_url: http://gpu-01.internal:8000/v1
    default_model: qwen2.5
    local: true
mcp_servers:
  - name: tickets
    transport: streamable_http
    url: https://tickets.internal/mcp
    local: true
```

Loading the settings fails, naming each one, while any of these is configured:

- a model provider that is not local (`ollama`, `local_transformers`, `mock`, or `local: true`);
- an MCP `streamable_http` or `sse` server that is neither on a loopback address nor `local: true`;
- an agent's domain plugin not listed in `network.offline_plugins`. The Runtime cannot see a
  plugin's own connections (the algen-agent-tools connectors open their own HTTP, IMAP, SMTP and
  database clients), so you list only the plugins you have checked call local destinations;
- a `workflow_notifications` webhook that is neither on a loopback host nor `local: true`.

`build_container` also refuses, with `ConfigurationError`, what a host or plugin adds that the
gate cannot see:

- a `Toolkit` passed in `additional_tools` that is not listed in `network.offline_plugins` (its
  client is its own);
- a `remote_tool` whose endpoint is not on a loopback host, unless built with `local=True`;
- an `HTTPModelService` whose endpoint or health endpoint is not on a loopback host, unless built
  with `local=True`.

A plugin or host that registers a provider, MCP HTTP server, `remote_tool` or `HTTPModelService`
that is not local later gets `ConfigurationError` too.
At call time any model, MCP or HTTP tool request whose destination is not local is refused with
code `egress.offline` and audited, with or without a gate; this also refuses `core.http` and
`http_tools` requests to hosts other than loopback.

**What offline mode does not check.** It is not a network firewall: keep a network-level egress
policy (no default route, or `network.egress_proxy` with its own allowlist) as well. These paths
are not asked about, so offline mode trusts the configuration:

- what a listed plugin or toolkit, or a plain `Tool` the host adds, does inside its handler
  (offline mode trusts that you checked it), and a `remote_tool` or `HTTPModelService` marked
  `local=True`;
- an MCP server's OAuth requests: marking a server `local: true` says its authorization server is
  local too;
- API authentication's OIDC discovery and JWKS requests, which go to the issuer you configure
  (point it at an identity provider inside the deployment);
- `router.provider(name)` used directly instead of through the router.

### Remote service identity: mTLS, private CAs and pinning

`network.remotes` sets TLS per remote host (or `*.domain` for its subdomains) for every client
above, direct or through the proxy:

```yaml
network:
  remotes:
    api.partner.example:
      ca_bundle: /etc/algen/partner-ca.pem          # replaces the default trust store
      client_certificate: env://PARTNER_CLIENT_CERT   # PEM text, or a file path
      client_key: env://PARTNER_CLIENT_KEY            # PEM text, or a file path
      client_key_password: env://PARTNER_KEY_PASSWORD # only for an encrypted key
      pinned_sha256:
        - "5F:3A:...:9C"                              # leaf certificate SHA-256, colons optional
    "*.mcp.internal.example":
      ca_bundle: env://INTERNAL_CA_PEM
```

- A `ca_bundle` replaces the default CAs for that host; certificate and host name verification
  stay on. Pins are checked in addition and close the connection with `PolicyDeniedError` on
  mismatch. Compute a pin with
  `openssl x509 -in server.pem -outform der | openssl dgst -sha256`.
- Keys and certificates are file paths or `env://` references; literal PEM in YAML is refused.
  A key from `env://` is written to a private (mode 600) temporary file only while `ssl` loads
  it and removed straight away. Load errors name the remote, never the key material.
- Use the host of a model provider's `base_url`, an MCP server's `url`, an HTTP tool's URL or
  an OIDC issuer as the key.

## Subprocess and MCP stdio sandboxing

MCP stdio servers and `core.subprocess` run as child processes of the Runtime.
`security.sandbox` (or a stdio server's own `sandbox`, which replaces it for that server)
controls them:

| Setting | Default | Effect |
|---|---|---|
| `env_allowlist` | unset | Names of the Runtime's environment variables a child inherits. Unset: stdio servers keep `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TERM`, `TEMP`, `TMP`, `SYSTEMROOT` (what they always had) and `core.subprocess` inherits nothing. A server's explicit `env` is always passed. |
| `working_directory` | unset | Working directory for children that set none (`cwd`). |
| `limits` | none | POSIX `setrlimit` values: `cpu_seconds`, `memory_bytes` (address space; Linux only, macOS refuses it), `open_files`, `processes` (counts all of the user's processes) and `file_size_bytes`. A value above the Runtime's hard limit is capped at it. |
| `wrapper` | none | A command prefix that isolates the child's filesystem and network: `bwrap`, `nsjail`, `firejail`, `sandbox-exec`. The command and its arguments follow it. |
| `required` | `false` | Refuse to start any stdio server or `core.subprocess` call without a `wrapper` (checked before the MCP package is imported). |
| `subprocess_timeout_seconds` | 60 | `core.subprocess` wall-clock limit. |
| `allowed_executables` | `[]` | Since 0.2.0b4: normalized absolute paths of the executables `core.subprocess` may run. The model's `executable` must equal one of them exactly; anything else, and every call while the list is empty, is refused before a process starts. |

**Upgrade (0.2.0b4).** Before, `core.subprocess` (with `security.allow_subprocess_tools: true`)
ran any executable the model named, although its description said "explicitly configured". It
now runs only `security.sandbox.allowed_executables`; a deployment that enables the tool lists
the absolute paths it relies on, for example `allowed_executables: [/usr/bin/git, /usr/bin/jq]`.
Arguments are still the model's: allow only executables whose arguments cannot run other
programs (not shells, interpreters, `find -exec` or `env`), and keep a `wrapper`.
A child that writes more than 1,000,000 bytes to stdout or stderr is killed and the call fails;
output is read as it arrives rather than buffered whole first.

Children always start in a new session. On timeout or cancellation `core.subprocess` kills
the whole process group (with any background processes the command started); on shutdown the
MCP SDK terminates the stdio server's process group (SIGTERM, then SIGKILL after two seconds).
With limits, an `env_allowlist` or a wrapper set, the child is started through a small
standard-library launcher (`python -I -S .../_sandbox_exec.py`) that applies the limits,
removes every variable not on the list and then `exec`s the wrapper or command, so the limits
hold for everything the child starts. The defaults change nothing for existing configurations.

**POSIX only.** Resource limits, the launcher and process groups need a POSIX system (Linux,
macOS); on Windows (`POSIX` false in `security/sandbox.py`):

- `limits` is refused: the call fails with `ConfigurationError` ("resource limits are supported
  on POSIX only") before anything starts;
- there is no launcher: `env_allowlist` filters what the Runtime passes to the MCP SDK, but the
  SDK adds its own default environment variables back on Windows; a `wrapper` is still put in front
  of the command, though the wrappers named above (`bwrap`, `nsjail`, `firejail`, `sandbox-exec`)
  are Linux and macOS programs;
- children do not start in a new session, and a timeout or cancellation kills only the child,
  not processes it started.

`algen-agent-runtime check` reports `MCP_STDIO_DEFAULT_ENV` for a stdio server with no explicit
`env_allowlist` (it still inherits the `0.2` default list, including `HOME` and `SHELL`; set
`security.sandbox.env_allowlist` rather than a partial per-server `sandbox`, which replaces
`security.sandbox`, and note that on Windows the MCP SDK adds its own default variables back),
`MCP_STDIO_NO_SANDBOX_WRAPPER` for a stdio server with no `wrapper` (with
`security.sandbox.required: true` it is refused at start with `PolicyDeniedError` instead of running
unsandboxed; otherwise it is also logged when connecting on non-POSIX platforms such as Windows),
and `MCP_WILDCARD_ALLOWED_TOOLS` for any MCP server whose `allowed_tools` contains `"*"` (also
logged once per server at discovery). All three are warnings so existing `0.2` configurations
continue to pass.

Run untrusted stdio servers and `core.subprocess` on Linux with a wrapper.

**A stdio server's `env`.** A value may be an `env://NAME` reference, resolved from the Runtime's
environment when the server starts (before the MCP package is imported); a missing variable is a
`ConfigurationError`. From 0.2.0b4 a variable whose name names a credential (`GITHUB_TOKEN`,
`API_KEY`, `DB_PASSWORD`, as `redact_secrets` names one; not `MAX_TOKENS`) must be an `env://`
reference: a literal value is refused when the settings load, so it never sits in configuration,
`describe` output or a settings dump. Before 0.2.0b4 `env` values were passed literally, including
an `env://` text.

```yaml
mcp_servers:
  - name: github
    transport: stdio
    command: github-mcp-server
    env:
      GITHUB_PERSONAL_ACCESS_TOKEN: env://GITHUB_TOKEN   # resolved at start
      LOG_LEVEL: info                                    # not a credential: literal is fine
```

Limits and a scrubbed environment are not isolation: without a wrapper a child reads every
file and reaches every host the Runtime's user can. A Linux example with bubblewrap, which
gives an MCP server a read-only system, a private `/tmp`, no network and no view of the
Runtime's files:

```yaml
security:
  sandbox:
    required: true
    env_allowlist: [PATH, LANG]
    limits:
      cpu_seconds: 600
      memory_bytes: 2147483648     # 2 GiB
      open_files: 1024
      file_size_bytes: 104857600   # 100 MiB
    wrapper: [/usr/bin/bwrap,
              --ro-bind, /usr, /usr,
              --symlink, usr/lib, /lib,
              --symlink, usr/lib64, /lib64,
              --symlink, usr/bin, /bin,
              --ro-bind, /opt/mcp-servers, /opt/mcp-servers,
              --proc, /proc, --dev, /dev, --tmpfs, /tmp,
              --unshare-all, --die-with-parent, --new-session,
              --]
mcp_servers:
  - name: files
    transport: stdio
    command: /opt/mcp-servers/files/bin/server
    cwd: /tmp
  - name: web_search            # needs the network: its own policy replaces the default
    transport: stdio
    command: /opt/mcp-servers/search/bin/server
    sandbox:
      env_allowlist: [PATH]
      limits: {cpu_seconds: 600, open_files: 1024}
      wrapper: [/usr/bin/bwrap, --ro-bind, /usr, /usr, --symlink, usr/lib, /lib,
                --symlink, usr/lib64, /lib64, --symlink, usr/bin, /bin,
                --ro-bind, /opt/mcp-servers, /opt/mcp-servers,
                --ro-bind, /etc/resolv.conf, /etc/resolv.conf,
                --ro-bind, /etc/ssl, /etc/ssl,
                --proc, /proc, --dev, /dev, --tmpfs, /tmp,
                --unshare-all, --share-net, --die-with-parent, --]
```

bubblewrap needs unprivileged user namespaces (in a container, allow them in its seccomp or
security profile). Equivalent prefixes: `[nsjail, --config, /etc/algen/mcp.cfg, --]`,
`[firejail, --quiet, --net=none, --private, --]` and, on macOS,
`[sandbox-exec, -f, /etc/algen/mcp.sb]`. Avoid `limits.processes` with a wrapper that
creates namespaces unless you have measured what it needs.

## Plugin signing

Plugins and workflow hook packages can be signed with Ed25519, and the Runtime verifies them
before importing any of their code. Install the `encryption` extra (it provides
`cryptography`).

```bash
algen-agent-runtime plugin keygen signing-key.pem          # prints the public key
algen-agent-runtime plugin sign src/acme_plugins --publisher acme \
    --key env://ACME_PLUGIN_SIGNING_KEY --name crm --version 1.2.0
algen-agent-runtime plugin verify acme_plugins.crm:CrmPlugin --config agent.yaml
```

```yaml
security:
  trusted_plugin_prefixes: [acme_plugins]
plugins:
  trusted_publishers:
    acme: ["MCowBQYDK2VwAyEA..."]   # base64 raw public keys; several allow rotation
  require_signed: true
```

`plugin sign` writes `algen-plugin-signature.json` into the package directory. It signs the
publisher, the bound name and version, the package name and the SHA-256 of every file in the
package (not `__pycache__`), so any changed, added or removed module, data file or extension
module fails verification. Since 0.2.0b4 a loose `.pyc`/`.pyo` outside `__pycache__` refuses the
package (Python imports one when its source is missing), and a `__pycache__` file that Python
would load in place of a signed source file (matching size and mtime, matching source hash, or an
unchecked hash-based `.pyc`) must compile to the same code as that source; stale caches Python
ignores are ignored. Sign as the last build step, after anything that writes
into the package, and keep the private key in CI secrets.

At load time the package is located with the import finders, without executing it, and
verified. With `require_signed: true` an unsigned package or one from a publisher not in
`trusted_publishers` is refused even when its prefix is trusted, for `domain_plugins` and for
workflow `hook_provider` modules alike; after import the plugin's manifest must match the
signed publisher, name and version. Without `require_signed`, signatures from trusted
publishers are still verified and a bad one refuses the plugin; unsigned plugins load as
before. The signature does not cover the plugin's dependencies, and does not stop a file being
replaced after verification, so install plugin packages
read-only (for example in the container image). `PluginManifest.signature` is not used.


## MCP OAuth connections

OAuth MCP servers (docs/mcp.md, "OAuth for remote MCP servers") add this telemetry. None of it
carries a token, a refresh token, a PKCE verifier, an authorization code or a state.

| Kind | Name | Data |
| --- | --- | --- |
| Run event | `mcp.auth_required` | `code: mcp_not_connected`, `server`, `token_scope`, `start_path`. Emitted when a tool call finds no connection; the call's `tool.completed` has status `failed`. |
| Audit | `tool.call`, outcome `not_connected` | `step_id`, `mcp_server`. |
| Audit | `mcp.oauth.connect`, outcome `completed` | `mcp_server`, `token_scope`; actor is the user who completed the flow. |
| Audit | `mcp.oauth.revoke`, outcome `completed` | `mcp_server`, `removed`, `provider_revoked`. |

Run more than one API worker only with `storage.mcp_oauth_token_store: postgres`: the in-memory
store cannot see a flow started on another worker. Back up `mcp_oauth_encryption_key` with the
database; without it stored connections cannot be read and users must connect again. Refreshes
are serialized within a process. Across workers, a refresh the provider rejects first re-reads
the store and keeps another worker's newer token; only when none has been stored yet can a race
on a rotating refresh token disconnect the user, who then connects again.

## API Admission Rate Limiting and Concurrency Quotas

**Event streams per principal (from 0.2.0b4).** Whatever `rate_limiting` says, one principal
(tenant and user) may hold at most `api.max_streams_per_principal` (default 32) event streams open
at once in a process: `GET /v1/runs/{id}/events` and `GET /v1/conversations/{id}/events`. Another
answers 429 with `Retry-After: 5` until one closes; a stream frees its slot when it ends, when the
client goes away or when it is cancelled. The limit is per process, so with several workers a
principal may hold that many in each. A `Last-Event-ID` that is not an event sequence (a
non-negative integer) answers 400.

Rate limiting itself is off by default (`api.rate_limiting.enabled: false`): turn it on for any
deployment reachable by untrusted callers.

To prevent run, approval, artifact, and conversation floods, the runtime supports tenant-aware admission rate limiting and in-flight concurrency quotas:

```yaml
api:
  rate_limiting:
    enabled: true
    default_rate_per_minute: 120
    default_burst: 30
    max_concurrent_run_requests_per_tenant: 10
    fail_closed: true
    route_overrides:
      write:
        rate_per_minute: 60
        burst: 10
      run_create:
        rate_per_minute: 30
        burst: 5
        max_concurrent: 5
```

1. **Admission Architecture:**
   - Evaluated by FastAPI admission middleware after client authentication so quotas are strictly keyed by authenticated `tenant_id` rather than spoofable client IPs or forward headers.
   - Uses a token bucket algorithm to support smooth refill while permitting burst capacity up to the configured burst size.
   - Separately bounds in-flight request concurrency for run creation (`POST /v1/runs`), tracking in-flight HTTP requests and releasing capacity upon request completion (HTTP 202 response), failure, or client disconnection. This limits concurrent run-creation requests, not the lifetime of background executing runs.

2. **Route Classification:**
   - `run_create`: Run creation endpoint (`POST /v1/runs`). Subject to rate limits and `max_concurrent_run_requests_per_tenant`.
   - `write`: Mutation endpoints (`POST`, `PUT`, `PATCH`, `DELETE`) such as approvals, clarifications, conversation updates, and artifact creation.
   - `read`: Query and inspection endpoints (`GET`).
   - **Exemptions:** Health and readiness endpoints (`/health/live`, `/health/ready`, `/healthz`, `/ready`) and CORS preflight (`OPTIONS`) are strictly exempt and never rate-limited.

3. **HTTP 429 Response Contract:**
   - Rejections return HTTP status code `429 Too Many Requests`.
   - Includes a standard `Retry-After: <seconds>` HTTP response header.
   - Returns a structured JSON payload:
     ```json
     {
       "detail": "Rate limit exceeded for route class 'write'. Please retry after 3 seconds.",
       "code": "RATE_LIMIT_EXCEEDED",
       "retry_after": 3,
       "tenant_id": "tenant-corp",
       "route_class": "write"
     }
     ```
     When in-flight concurrency is exceeded, `code` is `"CONCURRENCY_LIMIT_EXCEEDED"`.

4. **Single-Node vs Multi-Worker Scope:**
   - `InMemoryApiRateLimiter` enforces tenant admission quotas in-process for a single runtime instance.
   - For horizontally scaled multi-worker clusters, configure an edge API gateway or reverse proxy (e.g., Envoy, Kong, Cloudflare, NGINX, AWS API Gateway) to provide cross-replica distributed rate limiting.

## Request Payload Wire-Size Limits

To prevent memory exhaustion and denial-of-service via oversized request bodies, the runtime enforces wire-size limits via pure ASGI middleware (`RequestBodyLimitMiddleware`):

- **General endpoints:** Bounded by `security.max_request_bytes` (default 1 MiB / 1,048,576 bytes).
- **Artifact uploads (`POST /v1/artifacts`):** Bounded by `security.max_artifact_bytes` (default 10 MiB / 10,485,760 bytes).

Semantics:
1. **Header validation:** If `Content-Length` is present, it must be a valid non-negative integer; invalid values return HTTP 400 with code `INVALID_CONTENT_LENGTH`.
2. **Pre-read rejection:** If `Content-Length` exceeds the route limit, the request is immediately rejected with HTTP 413 before reading or buffering any body chunks.
3. **Stream counting:** Regardless of headers (including chunked requests with omitted or inaccurate `Content-Length`), incoming wire bytes are counted as chunks arrive. If accumulated bytes exceed the limit, execution aborts immediately with HTTP 413.
4. **Stable error response:**
   ```json
   {
     "detail": "request payload too large",
     "code": "REQUEST_PAYLOAD_TOO_LARGE",
     "limit_bytes": 1048576
   }
   ```
5. **Decompression:** Wire limits apply to raw incoming bytes. If decompression middleware is introduced in the future, it must enforce separate post-decompression size limits.

## Distributed Worker Operations and Storage Validation

> **Experimental.** Distributed execution (`distributed_execution`, `DistributedWorker`, the work
> queues and leases) and any deployment with more than one Runtime process per database are
> outside the supported single-node scope and the compatibility promise
> ([deployment scope](production-readiness.md#deployment-scope),
> [experimental interfaces](api-stability.md#experimental-interfaces)).

Distributed execution allows scaling background analytical graphs and long-running agent tasks across worker pools:

1. **Worker Fencing & Lease Management:**
   - Background tasks are claimed using exclusive time-bounded leases (`lease_seconds`, default 30s).
   - `DistributedWorker` periodically renews leases during task processing.
   - If a lease expires due to process freeze or network partition, worker fencing ensures subsequent actions fail closed with `ConflictError`, preventing split-brain state mutations.

2. **Retry Policies & Dead-Letter Handling:**
   - Failed tasks undergo bounded retries up to `maximum_attempts` (default 3).
   - If maximum attempts are exhausted, tasks transition to a terminal failed/dead-letter state without further automated execution.
   - Unhandled cancellations immediately release or revoke task claims to ensure prompt rebalancing.

3. **Storage Integration Test Verification:**
   - Local and CI test suites validate PostgreSQL 16 and Redis 7 persistence:
     ```bash
     # Run storage integration tests locally with Docker service containers
     docker run -d --name test-postgres -e POSTGRES_PASSWORD=secret -e POSTGRES_DB=algen_test -p 5432:5432 postgres:16
     docker run -d --name test-redis -p 6379:6379 redis:7

     POSTGRES_DSN="postgresql://postgres:secret@localhost:5432/algen_test" \
     REDIS_URL="redis://localhost:6379/0" \
     pytest -q -p no:cacheprovider -m "integration or postgres or redis"
     ```
   - Automated CI runs verify schema initialization (`001_initial.sql`), optimistic locking on run checkpoints, artifact lifecycle, tool ledger idempotency, and workflow checkpoint persistence.

The persistence drills (restart, outage, failover, backup/restore, upgrade/rollback, soak) are
described in [Persistence: restarts, outages, backup and rollback](#persistence-restarts-outages-backup-and-rollback).

Back up each durable store enabled by the application according to its retention policy (see
[Backup and restore](#backup-and-restore)). User deletion must remove tenant/session memory and authorized artifacts while preserving legally required, redacted audit records.
