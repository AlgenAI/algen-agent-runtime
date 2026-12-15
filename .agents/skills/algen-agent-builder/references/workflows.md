# Runtime multi-agent workflows

Use a `WorkflowManifest` under the top-level `workflows` mapping. Choose nodes deliberately:

- `agent`: one bounded agent run;
- `map_agent`: bounded dynamic fan-out over a runtime list;
- `handler`: deterministic domain operation registered by a hook provider;
- `predicate`: declarative branch condition;
- `join`: merge dependency outputs using `concat`, `json_array`, or `first`;
- `approval`: durable approve/modify/reject checkpoint owned by Runtime;
- `workflow`: dispatch one exact, registered child workflow version with typed input and canonical
  output.

Declare `input_schema` when a workflow accepts more than one value or anything more structured than
legacy free text. Use JSON Schema Draft 2020-12, keep the payload secret-free, and read it from
`WorkflowHookContext.state.values["inputs"]`. Declare `output_schema` together with `output_key` when
callers depend on a canonical typed result. Runtime validates both contracts; Studio renders the same
input schema and must not replace it with Studio-specific form metadata.

Represent file, image, or audio inputs as artifact IDs, not base64 or local paths. Use a string schema
with `format: artifact` and, when known, `contentMediaType`. The host stages the file through the
Runtime artifact lifecycle; hooks must resolve it in the current tenant and reject expired,
quarantined, mismatched-media-type, or oversized content.

For images and PDFs a model should read itself, use workflow attachments instead: declare
`attachments: {enabled: true}` on the workflow and `pass_attachments: true` on each agent node that
needs the files (its agent must accept attachments too). Callers pass them on
`POST /v1/workflows/{name}/runs`; from 0.2.0b4 a file the caller may not use (another user's
upload, without `artifacts:admin`) is refused as if it were missing. See docs/attachments.md,
"Workflows".

Do not mark uploads available from a workflow hook. A deployment-owned `ArtifactScanner` must run
through `ArtifactLifecycleService` first; workflows consume only `available` descriptors and should
record artifact IDs—not object keys or presigned URLs—in their typed state.

For typed execution, pass `{"inputs": payload}` as the executor's initial values. Do not add
clarification history, credentials, or host bookkeeping to the typed payload; those belong in
separate workflow state keys.

Express edges only with `depends_on`. Use `run_if` for conditional execution, `pause` for bounded
clarification or human input, `max_repairs` plus a validator for structured-output repair,
`max_iterations` plus `loop_until` for bounded loops, and `failure_policy` for explicit failure
semantics. Choose `recovery_policy` explicitly: keep the fail-closed default for side effects and use
`retry` only when replay is idempotent or externally reconcilable. Cap workflow concurrency, timeout,
and map fan-out.

Use a first-class `approval` node—not a clarification predicate—before consequential work. A
`tool:` step that calls a tool with `requires_approval` must depend on an approval node, or the
executor refuses the call otherwise. The approval is bound to the exact call it shows: template the
step's arguments only from what the approval shows (`<output_key>.parameters`, its `review_from`
values, literals), and put the approval after the nodes that produce them. A step whose arguments
differ, or that ignores a modification, is refused (`workflow.tool.refused`); `check` reports
`APPROVAL_ARGUMENTS_UNBOUND`. Do not use `binding: step` to silence it. Declare a
clear prompt, only deliberately reviewable `review_from` paths, optional secret-free parameters and
their JSON Schema, a bounded expiry, and whether modification is permitted. Keep the defaults
`allow_modification: false` and `rejection_policy: skip_dependents`; use `continue` only for a branch
designed to consume a rejection.
Resume it with `executor.decide_approval`, passing the authenticated reviewer identity. Treat
approval parameters and review context as persisted operator-visible data: never include credentials,
presigned URLs, unrestricted model context, or raw private artifacts.

Use `storage.workflow_store: postgres` outside local development. Resume a clarification with
`executor.resume`; never invoke `run` again because that creates a new workflow and replays completed
predecessors. At host startup, list recoverable Runtime checkpoints, reconstruct only trusted hook
providers, and call `executor.recover` with the exact versioned manifest.

For composition, register every trusted child manifest and its hooks in a `WorkflowRegistry`, then
give that registry to the parent executor. A `workflow` node must pin `workflow_name` and
`workflow_version`; never resolve a floating latest version. Runtime owns correlation and lineage,
child checkpoint identity, depth and cycle limits, clarification/approval propagation, recovery, and
canonical output validation. Parent concurrency bounds whole child executions. Runtime checkpoints
the child ID and input before dispatch so recovery either reconciles that child or creates the same
recorded identity after a pre-creation crash. Resume or decide through the parent checkpoint. Do not
invoke the child directly or copy its nodes into the parent. Child inputs and outputs must be
JSON-compatible and secret-free. See `algen_agent_runtime_examples/pattern_child_workflow`.

Declare tools, query sources, retrieval, memory, storage, cache, telemetry, and services in each
node's `resources`. These references are secret-free operational topology and allow Studio to draw
the real dependency graph.

The hook factory returns `WorkflowHookRegistry`. Register only names referenced by the manifest:
builders, validators, schemas, and deterministic handlers. Runtime owns scheduling, run state,
events, repair, clarification, resume, failure propagation, and cancellation.

**Offline or deterministic agent steps.** To answer agent steps without a model (a demo or test
mode), pass an agent runner, `async (request, hook_context) -> result` with `run_id`, `status`,
`output` and `error`. Which call takes it depends on how the project runs workflows:
- `MultiAgentWorkflowExecutor(..., agent_runner=...)` when the project drives the executor itself
  (every version);
- `create_app(settings, workflow_agent_runner=...)` or `WorkflowService(settings, container,
  agent_runner=...)` to keep the `/v1/workflows` routes, approvals, input and recovery (from
  0.2.0b6; before, the service always used the Runtime, so such projects drove the executor).

## Hook provider loading and security

A workflow declares `hook_provider: module:factory` to resolve its deterministic handlers,
validators, and builders. Hosts loading hook providers dynamically must use `WorkflowHookLoader`
from `algen_agent_runtime.workflows`:

- Explicit allowlists: Hosts configure `WorkflowHookLoader(allowed_modules=("my_app", "trusted_pkg"))`.
  Empty allowlists reject all dynamic imports with `PolicyDeniedError`.
- Prefix protection: Allowlist checking validates exact module names and dot-separated subpackages,
  preventing prefix confusion (`my_app.hooks` allows `my_app.hooks.child`, rejects `my_app.hooks_bypass`).
- Contract validation: The resolved factory must be callable, declare a supported `__api_version__`
  (e.g., `"1.0"`, `"v1"`), and return a `WorkflowHookRegistry`.
- Audit metadata: `loader.load(reference)` or `await loader.aload(reference)` returns a
  `LoadedHookProvider` containing verified hooks and sanitized audit metadata without serializing
  code or secrets.

Use `algen_agent_runtime_examples/pattern_multi_agent_fanout`, `pattern_approval_workflow`,
`pattern_child_workflow`, `pattern_governed_research`, and the reference applications as current
examples.

## Running workflows from other systems

A deployed project's service runs its `settings.workflows` over HTTP (docs/multi-agent-workflows.md,
"Running workflows over HTTP"): `POST /v1/workflows/{name}/runs` starts one, `GET
/v1/workflows/runs/{id}` follows it, and `.../approval` or `.../input` answers a waiting step.
From 0.2.0b3 only the run's user (or, for approvals, a principal with `approvals:decide`) may
answer, so a trigger that starts runs with a service token cannot also answer their questions.
Give the trigger (a mail worker, a scheduler) a `workflow_id` per item it handles, so a retry
finds the run it started. For approvals that people give in another system's inbox, configure
`workflow_notifications` (an https webhook, signed with an `env://` secret) and have that system
answer through `.../approval`; do not build a separate approval service. Hook modules must be
under `security.trusted_plugin_prefixes`, as plugins are.
