# Multi-agent workflows

Algen Agent Runtime owns the portable workflow contract and executor used by applications that need
more than one agent. A `WorkflowManifest` declares a validated DAG; application code registers named
hooks for domain-specific payload construction, validation, schemas, and deterministic work.

Runtime—not the application or Studio—owns dependency scheduling, concurrency, conditional nodes,
bounded agent repairs, dynamic map-agent fan-out, clarification limits, run lineage, timeouts, failure
propagation, first-class human approval checkpoints, and workflow lifecycle events.

For an agent that hands a task to another agent during its own run, without a workflow, see
`core.subagent` in [Delegating to another agent](agent-tooling.md#delegating-to-another-agent).

## Typed workflow inputs and outputs

A manifest may declare JSON Schema Draft 2020-12 contracts with `input_schema`, `output_schema`, and
`output_key`. Runtime validates each schema when the manifest is loaded, validates caller input before
any node starts, and validates the canonical output before completing the workflow.

Typed input is stored at the reserved `WorkflowExecutionState.values["inputs"]` key. Domain hooks and
templates can read nested values such as `inputs.application_id`. Other state keys remain available
for clarification history and node outputs without weakening the caller contract.

```yaml
workflows:
  candidate-review:
    name: candidate-review
    version: 1.0.0
    input_schema:
      type: object
      required: [application_id, job_id]
      additionalProperties: false
      properties:
        application_id: {type: string, minLength: 1}
        job_id: {type: string, minLength: 1}
    output_schema:
      type: object
      required: [recommendation]
      properties:
        recommendation: {enum: [advance, manual_review, decline]}
    output_key: decision
    nodes: [...]
```

```python
state = await executor.run(
    manifest,
    {"inputs": {"application_id": "app-123", "job_id": "job-456"}},
    tenant_id=tenant_id,
    user_id=user_id,
)
```

Manifests without `input_schema` retain the legacy free-text convention and remain compatible.
`output_schema` requires an `output_key` produced by a declared node. A missing or invalid typed input
or output fails the workflow closed with a path-specific configuration error. JSON Schema describes
data semantics; hosts such as Studio may render it, but do not own or translate it.

## Manifest nodes

- `agent` invokes one configured Runtime agent.
- `map_agent` invokes one configured Runtime agent for each item at `map_from`, bounded by
  `max_fan_out` and the workflow concurrency limit.
- `handler` invokes a registered deterministic application hook. Use handlers for governed database
  access, analytical methods, or other domain services; do not put executable code in YAML.
- `predicate` evaluates one allowlisted condition and writes a Boolean result.
- `join` combines available dependency outputs using `concat`, `json_array`, or `first`. A join can
  converge mutually exclusive branches; skipped branch outputs are omitted.
- `approval` pauses the durable workflow for an authenticated human decision. It can approve,
  approve schema-valid modified parameters, or reject a proposed action without invoking an agent.
- `workflow` dispatches an exact child workflow name and version through a `WorkflowRegistry`, stores
  it as an independent checkpoint, and returns its canonical output to the parent node.

Every node declares an `output_key`, and no two nodes may share one. Downstream hooks read prior results from
`WorkflowHookContext.state.values`. `run_if` uses the Runtime's allowlisted predicates. Agent nodes can
reference an inline JSON schema or a registered `output_schema_hook`, plus a validator and
`max_repairs`. A repair receives `invalid_output` and `validation_error` in its hook context and is
linked to the preceding attempt through `parent_run_id`.
Agent nodes can use a registered `input_builder` or a declarative `input_template`, and may declare a
bounded `max_iterations` plus `loop_until`. Hosts such as Studio can supply `agent_runner` to retain
their own live-event and history integration without replacing Runtime scheduling semantics.

**An agent runner for the service and its routes** (since 0.2.0b6). `MultiAgentWorkflowExecutor`
has taken `agent_runner=` since 0.1; `WorkflowService(settings, container, agent_runner=...)` and
`create_app(settings, container, workflow_agent_runner=...)` now take one too, and give it to every
executor they build: for runs the `/v1/workflows` routes start, for resumed and answered runs, and
for runs the container recovers after a restart. Use it for a deterministic or offline mode (the
hiring agent's), so the service's routes, approvals, recovery and draining apply instead of driving
the executor yourself. Up to 0.2.0b5 the service always used the container's Runtime. The runner is
`async (request, hook_context) -> result`, where `result` has `run_id`, `status`, `output` and
`error`, like a `RunResult`:

```python
from types import SimpleNamespace

from algen_agent_runtime.api.app import create_app
from algen_agent_runtime.types.contracts import RunStatus


async def offline_agent(request, context):
    answer = canned_answers[(context.node.id, request.input)]
    return SimpleNamespace(run_id=f"offline-{context.node.id}", status=RunStatus.COMPLETED,
                           output=answer, error=None)


app = create_app(settings, workflow_agent_runner=offline_agent if offline else None)
```

Nodes may also declare `resources`: secret-free references to Runtime tools, query sources,
retrieval indexes, memory, caches, stores, telemetry, or application services. A reference records
the resource kind, configured name, access mode, and optional description. It documents the
architecture for hosts such as Studio without embedding credentials or changing execution
semantics; application hooks remain responsible for domain-specific resource use.

Clarification is a pause rule on a node. It declares the predicate, question path, safe state paths,
the collection that records prior clarification answers, and `maximum_occurrences`. Applications
resume the same checkpoint with `executor.resume(...)` and the accumulated answers. Runtime reruns
only the paused node, preserves completed predecessors, prevents an unbounded clarification loop,
and excludes time spent waiting for human input from the workflow execution deadline.

Approval is a dedicated node rather than a clarification convention. It declares a human-readable
`prompt`, optional safe `review_from` paths, an optional object at `parameters_from`, an optional
Draft 2020-12 `parameters_schema`, whether modification is allowed, an expiry of 1 second to 7 days,
and a rejection policy. Runtime checkpoints the pause before emitting
`workflow.approval.required`. An accepted decision produces a durable result containing
`decision`, validated `parameters`, `decided_by`, optional `comment`, and `decided_at` at the node's
`output_key`.

Modification defaults off and rejection defaults to `skip_dependents`; both require an explicit
manifest choice to relax.

```yaml
- id: approve-change
  kind: approval
  depends_on: [propose-change]
  output_key: approval
  approval:
    prompt: Review this change before it is applied.
    review_from: [proposal.summary]
    parameters_from: proposal.parameters
    parameters_schema:
      type: object
      required: [record_id, enabled]
      additionalProperties: false
      properties:
        record_id: {type: string, minLength: 1}
        enabled: {type: boolean}
    allow_modification: true
    rejection_policy: skip_dependents
    expires_seconds: 1800
```

`skip_dependents` is the safe rejection default: descendants do not execute. Choose `continue`
only when the downstream branch explicitly consumes a rejection as a valid business outcome. Joins
may converge rejected and skipped branches. Expired approvals fail closed when a decision or
recovery is attempted. For runs started through the HTTP workflow service, the maintenance sweep
expires them without user traffic (see [Operations](operations.md#readiness-and-lifecycle)); an
application that drives its own executor calls `executor.expire_pause(...)` on its own schedule.

Approval review values and parameters are persisted in the workflow checkpoint and exposed to an
authorized host. Declare only deliberately reviewable, secret-free state paths. Never put
credentials, presigned URLs, raw private artifacts, or unrestricted model context in them. Runtime
lifecycle events include the prompt, expiry, decision, and reviewer identity, but not review values,
parameters, or comments.

Each node also has an explicit `recovery_policy`. The default, `fail`, refuses to replay a node that
was running when a process stopped. Set `retry` only for an idempotent or externally reconcilable
node. Read-only model calls and deterministic calculations are common candidates; email, payment,
write, and other externally visible handlers must remain fail-closed unless their adapter provides a
stable idempotency key and reconciliation contract.

## Tool steps

A `handler` node whose handler is `tool:<name>` calls that registered tool (a built-in, an MCP
tool or an [HTTP API tool](http-tools.md)) and stores its result under `output_key`, with no
hook code. `arguments` holds the call's arguments: a string that is exactly `{{key}}` passes the
workflow value through unchanged (a dotted key such as `{{inputs.tag}}` reads into it); other
strings have their placeholders filled in as text.

```yaml
- id: evidence
  kind: handler
  handler: tool:github.issue
  arguments: {owner: "{{inputs.owner}}", repo: "{{inputs.repo}}", number: "{{inputs.number}}"}
  output_key: evidence
```

The tool's own permissions are granted, because the workflow author declared the call. Agent
approvals do not apply to tool steps: put an `approval` node before a step whose tool changes
things. A tool that requires approval (`requires_approval`, an MCP overlay's `approval: true`)
runs only after every approval that gates it, the nearest `approval` node on each path to the step,
was approved or modified in the same run. An earlier approval behind a rejected one does not stand
in for it, even with `rejection_policy: continue`. A workflow with such a step and no approval node
before it cannot start. Tool steps work the same in process
and under `algen-agent-runtime serve`.

The approval node's own recorded status decides: no workflow value, another node's output or an
answer to a later question can approve a call.

### Approvals bind the exact call

From 0.2 an approval covers the exact call it approved, not just the step. When an approval node
pauses, it shows the approver the call of each approval-required tool step it gates, in the pause's
`calls`: `node_id`, `tool`, `tool_version`, `tool_fingerprint`, the resolved `arguments` (literals
included, redacted like approval parameters) and their `arguments_sha256`. `arguments` is `null`
when the call reads a value the workflow does not have yet, such as `{{approval.decided_by}}`.

When the approver decides, the decision is bound to that call (`approved_calls` on the approval
node's execution): an `approved` decision to the call shown, a `modified` one to the call resolved
with the approver's parameters. The tool step then runs only with exactly those arguments. It is
refused with an `ApprovalMismatchError`, and a `workflow.tool.refused` event carrying
`reason_code`, the call's `arguments_sha256` and the bound `approved_arguments_sha256`, when:

| `reason_code` | Refused because |
| --- | --- |
| `approval.arguments_mismatch` | The arguments differ from the bound call: a step between the approval and the tool changed a value the call reads. |
| `approval.arguments_unbound` | The call reads values that did not exist when the approver decided, such as the output of a step after the approval, so no approver saw them. |
| `approval.modification_ignored` | The approver modified the parameters and the step does not read `<output_key>.parameters`. |

Build the call from what the approver saw, and from the decision when it can be modified, and put
the approval after every node that produces the call's values:

```yaml
- id: approve
  kind: approval
  depends_on: [draft]
  output_key: approval
  approval:
    prompt: Send this payment?
    parameters_from: draft.payment
    allow_modification: true
- id: pay
  kind: handler
  handler: tool:payments.send
  depends_on: [approve]
  arguments: {to: "{{approval.parameters.to}}", amount: "{{approval.parameters.amount}}"}
  output_key: paid
```

`algen-agent-runtime check` reports `APPROVAL_ARGUMENTS_UNBOUND` (an error: the call would
always be refused) when a step reads a value produced after its approval, and warns
(`APPROVAL_ARGUMENTS_NOT_REVIEWED`, `APPROVAL_MODIFICATION_IGNORED`) when it reads anything else
the approver was not shown, or ignores a modification. Each covered call emits
`workflow.tool.authorized` with `binding` (`call`, `step`, `legacy` for an approval decided
before 0.2, or `not_required` for a tool that does not require approval) and SHA-256 digests of its
arguments and of the approved parameters (`arguments_sha256`, `parameters_sha256`).

`binding: step` on an approval (`approval: {prompt: ..., binding: step}`) is the explicit opt-out:
the decision approves any call the gated steps make, whatever their arguments, as before 0.2. It is
discouraged; `check` warns `APPROVAL_BINDING_STEP` wherever it is used. Approvals decided before the
upgrade run their step as before.

If a gated tool changes (another version, schema, side effect or handler code) between the
approval request and the call, the step does not run: each approval that recorded the old
fingerprint expires (`workflow.approval.expired` with `reason: tool_changed`), emits
`workflow.approval.tool_changed` with `previous_fingerprint` and `current_fingerprint`, and pauses
again showing the current definition. See
[Approvals and tool changes](tool-authoring.md#approvals-and-tool-changes).

An agent node's invalid JSON output (with `output_schema`) is repaired like a validation failure,
up to `max_repairs`. Once repairs run out, invalid JSON fails the node with `VerificationError` and
output its `validator` rejects fails it with `ConfigurationError`. A child agent run that does not
complete fails the node with the error that ended it, carrying the run's error message: a
`VerificationError` when it failed the agent's own output verification, a `BudgetExceededError`
(with `limit`) at a limit, `PolicyDeniedError`, `ToolExecutionError` and so on
(`RunResult.error_type`), `TimeoutError` when it timed out, and `RuntimeError` otherwise. Before
0.2.0b3 it was always a plain `RuntimeError`. Nodes with `pass_attachments: true` hand the run's files to their agent; see
[attachments](attachments.md#8-workflows).

## Input Template Grammar

When configuring an `input_template` on an `agent`, `map_agent`, or `workflow` node, Algen Agent Runtime enforces a strict, deterministic placeholder grammar:

- `{{item}}`: Supported only for `map_agent` nodes, representing the current item in the mapped sequence.
- `{{<key>}}`: Substitutes the value of `<key>` from workflow state, where `<key>` must be an initial workflow input key (such as `input`, `inputs`, `question`, or a property declared in `input_schema`) or an `output_key` produced by an upstream dependency node.
- `{{<key>.output}}`: Equivalent to `{{<key>}}`, explicitly denoting the node's output.

Arbitrary expressions, nested dotted paths into object properties (such as `{{node.property}}`), and undefined keys are not supported. If an unsupported placeholder syntax or unresolvable key is present in `input_template`:
- **Static Validation**: `WorkflowManifest` validation rejects invalid keys and unsupported nested syntax at load time with an actionable error naming the node and placeholder.
- **Runtime Guard**: `MultiAgentWorkflowExecutor` rejects any remaining `{{...}}` tokens prior to model prompt dispatch, raising a typed `ConfigurationError`.

To transform structured outputs or access nested fields from upstream nodes, use an `input_builder` hook instead of `input_template`.

## Parent/child workflow composition

Use a `workflow` node when one durable business process needs a bounded, independently inspectable
subprocess. The node requires `workflow_name`, `workflow_version`, and an `input_builder` or legacy
`input_template`. For a typed child, the builder returns the object validated by the child's
`input_schema`; Runtime stores it under the child's `inputs` key. The child should declare
`output_key` so its canonical result becomes the parent node's output.

```yaml
- id: screen-application
  kind: workflow
  workflow_name: candidate-screening
  workflow_version: 2.0.0
  input_builder: campaign.application_input
  output_key: screening
  recovery_policy: fail
```

Register every trusted reachable manifest with its own hooks:

```python
from algen_agent_runtime.workflows import WorkflowRegistry

registry = WorkflowRegistry()
registry.register(parent_manifest, parent_hooks)
registry.register(child_manifest, child_hooks)
executor = MultiAgentWorkflowExecutor(
    runtime_client,
    parent_hooks,
    store=container.workflow_checkpoints,
    workflow_registry=registry,
)
```

Every child receives a distinct workflow ID plus `parent_workflow_id`,
`parent_workflow_node_id`, `root_workflow_id`, shared `correlation_id`, depth, and versioned ancestry.
Runtime rejects unregistered versions, dispatch cycles, and nesting beyond the configured maximum.
Child clarification and approval pauses propagate to the parent checkpoint and resume the recorded
child—not a new dispatch. During recovery, a parent reconciles its last recorded child checkpoint;
it does not create another child identity. Runtime checkpoints the generated child ID and validated
input before dispatch, so a crash before child-checkpoint creation starts that same recorded child on
recovery. The parent manifest's `maximum_concurrency` bounds whole child executions; each child then
applies its own concurrency and fan-out limits internally.

## Registering domain hooks

```python
from algen_agent_runtime.workflows import MultiAgentWorkflowExecutor, WorkflowHookRegistry

hooks = WorkflowHookRegistry()
hooks.register_schema("orders.route_schema", RouteDecision.model_json_schema())
hooks.register_builder("orders.route_input", build_route_input)
hooks.register_validator("orders.route_validator", validate_route)
hooks.register_handler("orders.reserve_inventory", reserve_inventory)

executor = MultiAgentWorkflowExecutor(runtime_client, hooks, store=container.workflow_checkpoints)
state = await executor.run(
    settings.workflows["order-routing"],
    {"request": request},
    tenant_id=tenant_id,
    user_id=user_id,
    conversation_id=conversation_id,
    emit=publish_workflow_event,
)

if state.status == "awaiting_input":
    state = await executor.resume(
        settings.workflows["order-routing"],
        state.id,
        tenant_id=tenant_id,
        values={"clarifications": [(state.pause["question"], answer)]},
        emit=publish_workflow_event,
    )

if state.status == "awaiting_approval":
    state = await executor.decide_approval(
        settings.workflows["order-routing"],
        state.id,
        tenant_id=tenant_id,
        user_id=authenticated_user_id,
        decision="approved",  # or "modified" / "rejected"
        modified_parameters=None,
        comment="Reviewed against change request CR-123.",
        emit=publish_workflow_event,
    )
```

Individual hook names are registry keys, not imports. Registration fails on duplicate names and execution fails
closed when a referenced hook is missing. Keep hooks focused on domain facts and service calls; do
not recreate scheduling, retry loops, fan-out, or run-correlation logic inside them.

A portable manifest may declare `hook_provider: package.module:create_hooks` so an embedding host can
locate the application package that registers those names. Runtime validates and preserves this
reference and provides `WorkflowHookLoader` to safely load and audit it:

- Explicit module allowlists: Dynamic imports require an explicit host allowlist (`allowed_modules`).
  Empty allowlists reject all imports with `PolicyDeniedError`.
- Prefix confusion defense: Allowlist matching enforces exact module or dot-separated subpackage names,
  preventing prefix bypass attacks.
- Import boundary: Allowlist checks execute strictly before `importlib.import_module()` is invoked.
- Contract enforcement: The factory must be callable and return a `WorkflowHookRegistry` or container
  with a `.hooks` attribute. An `__api_version__` on the factory or its module is optional; when set,
  it must be `"1"`, `"1.0"` or `"v1"`.
- Audit evidence: `WorkflowHookLoader.load()` returns `LoadedHookProvider` containing verified hooks,
  package version information, and sanitized metadata without serializing code or secrets.

The host controls trust, module allowlisting, dependency injection, and cleanup. This keeps the
workflow language in Runtime while domain code remains securely governed in application packages.

### Hook provider reference

**The factory.** `WorkflowHookLoader.load(reference, **kwargs)` (or `aload`) passes the keyword
arguments it is given to the factory, but only those the factory's signature accepts by name or
through `**kwargs`. A factory that takes none is called with none. Under
`algen-agent-runtime serve`, the HTTP service loads each workflow's hooks once, on the first
workflow request, and passes:

| Argument | What it is |
|---|---|
| `container` | The service's `Container` (from `build_container`): `container.runtime`, `container.tools`, `container.artifacts`, `container.workflow_checkpoints` and the other stores. |
| `manifest` | The `WorkflowManifest` being loaded. |
| `environment` | A copy of `os.environ`. Prefer `env://` references in settings; read credentials from this mapping only when a hook needs one directly. |

```python
from algen_agent_runtime.workflows import WorkflowHookContext, WorkflowHookRegistry

__api_version__ = "1.0"


def create_hooks(*, container=None, manifest=None, environment=None) -> WorkflowHookRegistry:
    hooks = WorkflowHookRegistry()
    hooks.register_builder("orders.route_input", build_route_input)
    hooks.register_validator("orders.route_validator", validate_route)
    hooks.register_handler("orders.reserve_inventory", reserve_inventory)
    return hooks
```

The factory may be `async`. A host that embeds the executor itself passes whatever keyword
arguments its hooks need.

**Hook signatures.** Each hook may be a plain or `async` function:

| Kind | Registered with | Named by | Called as | Returns |
|---|---|---|---|---|
| builder | `register_builder` | `input_builder`, `metadata_builder` | `builder(context)` | The agent's input (a string, or JSON-compatible data sent as JSON); a mapping for `metadata_builder`. |
| validator | `register_validator` | `validator` | `validator(output, context)` | `None` when the output is acceptable, otherwise an error message; the node repairs up to `max_repairs`. |
| handler | `register_handler` | `handler` | `handler(context)` | The node's output (JSON-compatible). |
| schema | `register_schema` | `output_schema_hook` | (not called) | A JSON Schema dict, registered as a value. |

**`WorkflowHookContext`** fields:

| Field | Set for | Content |
|---|---|---|
| `state` | every hook | The `WorkflowExecutionState`: `values` (the workflow's inputs under `"inputs"`, and each node's output under its `output_key`), `nodes` (per-node status and attempts), `id`, `tenant_id`, `user_id`, `correlation_id`, `attachments`. Treat it as read-only. |
| `node` | every hook | The `WorkflowNode` being run (`id`, `kind`, `agent`, `metadata`, …). |
| `item`, `item_index` | `map_agent` nodes | The list item this branch handles and its position; `None` elsewhere. |
| `invalid_output`, `validation_error` | builders of an agent node on a repair attempt | The previous attempt's output and the validator's message; `None` on the first attempt. |
| `request_payload` | `metadata_builder` | The payload the input builder produced for this attempt. |

### How the HTTP service runs workflows

`algen-agent-runtime serve` builds one container from the settings and runs every workflow in
`settings.workflows` with a `MultiAgentWorkflowExecutor`. Agent nodes call `container.runtime` in
process (through `AlgenAgentRuntimeClient`), so agent runs use the same policies, tools, budgets
and stores as `POST /v1/runs`. Checkpoints go to `storage.workflow_store`. A started workflow runs
as a background task in the API process. On startup the service recovers workflows that were
interrupted. An interrupted node runs again only when its `recovery_policy` is `retry`. Hook modules must be under
`security.trusted_plugin_prefixes`; a workflow whose `hook_provider` is elsewhere is listed as not
runnable. See "Running workflows over HTTP" below for the routes.

## Events and state

The executor emits `workflow.started`, node started/repairing/completed/skipped/failed/rejected
events, `workflow.input.required`, `workflow.approval.required`,
`workflow.approval.decided` (with `parameters_sha256`, a digest of the approved parameters),
`workflow.tool.authorized`, `workflow.tool.refused`, `workflow.approval.tool_changed`,
`workflow.approval.expired`, `workflow.input.expired`, and one
terminal workflow event. Payloads contain workflow and node
identity rather than prompts, model reasoning, credentials, or unrestricted outputs. The returned
`WorkflowExecutionState` contains node attempts, child Runtime run IDs, timestamps, outputs, pause
state, and terminal error information.

Runtime checkpoints the workflow before every emitted lifecycle event. Configure
`storage.workflow_store: postgres` for cross-process durability; the in-memory default is intended
for local development and tests. Checkpoints are tenant-scoped, optimistically versioned, and bound
to a canonical manifest fingerprint so a host cannot silently resume changed topology under the same
name and version.

On startup, an embedding service can call `container.workflow_checkpoints.list_recoverable()`, load
the matching trusted manifest and hook provider, and call `executor.recover(...)`. Awaiting-input
and unexpired awaiting-approval workflows remain paused; expired approvals fail closed during
recovery. Interrupted nodes retry only when their manifest explicitly declares
`recovery_policy: retry`; all others fail closed. Runtime owns these recovery semantics, while the
host owns trusted hook construction and deciding which application workflows to activate.

`executor.expire_pause(manifest, workflow_id, tenant_id=..., input_timeout_seconds=...)` ends a
wait that is past its expiry through the same path a late decision takes: an expired approval
fails its node (`workflow.approval.expired`), an input wait older than `input_timeout_seconds`
fails its node with `workflow input expired` (`workflow.input.expired`), and a wait inside a child
workflow is expired in the child and consumed by the parent. The run then continues under its
failure and rejection policies. A run that is not waiting, or not yet expired, is returned
unchanged.

Runs started through the HTTP workflow service record `owner: workflow_service` in their
checkpoint. The service recovers those runs on start, expires their waits in the maintenance
sweep, and on shutdown leaves unfinished runs recoverable rather than cancelled; runs an
application starts with its own executor have no owner and are never touched by the service.

## Running workflows over HTTP

The service (`algen-agent-runtime serve`) runs `settings.workflows` for other systems: a mail
worker that starts a screening per application, a scheduler, an HR system that shows approvals in
its own inbox.

| Route | Scope | What it does |
|---|---|---|
| `GET /v1/workflows` | `runs:read` | The configured workflows, their input schema, and whether each can run |
| `POST /v1/workflows/{name}/runs` | `runs:write` | Starts a run with `input` (text) or `inputs` (an object); a `workflow_id` you choose makes a retried start find the run it started. From 0.2.0b4 an `attachments` entry the caller may not use (another user's upload) is refused like a missing one |
| `GET /v1/workflows/runs/{workflow_id}` | `runs:read` | Where the run stands: status, each step, what a waiting step asks (`pause`), and the result (`output`, from the manifest's `output_key`) |
| `POST /v1/workflows/runs/{workflow_id}/approval` | `runs:write`; from 0.2.0b3 only the run's user or a principal with `approvals:decide` (others get 403) | Answers the approval step it waits on: `approved`, `rejected`, or `modified` with `modified_parameters`. The decision's `decided_by` is the authenticated user |
| `POST /v1/workflows/runs/{workflow_id}/input` | `runs:write`; from 0.2.0b3 only the run's user (others get 403) | Answers the question a paused step asked, with `values`. They cannot set an approval node's `output_key`, or replace a value an approval already showed (400) |

Runs execute in the background with the container's checkpoint store, so with
`storage.workflow_store: postgres` a waiting run survives a restart. Every call sees only the
caller's tenant. A workflow's hook code is imported only from modules under
`security.trusted_plugin_prefixes`; a workflow whose `hook_provider` is elsewhere is listed as not
available and cannot be started.

`workflow_notifications` sends a JSON event when a run waits for an approval or input, or
completes or fails:

```yaml
workflow_notifications:
  webhook_url: https://hr.example.com/hooks/algen   # its host must be in security.allowed_http_hosts
  signing_secret: env://HR_WEBHOOK_KEY              # X-Algen-Signature: sha256=<HMAC of the body>
```

The event carries the run's id, workflow, tenant, and what the waiting step asks (its prompt,
review fields and redacted parameters), never the run's values. A failed delivery is logged and
does not affect the run.

## Runnable examples and Studio import

Runtime ships the example package in both its source and wheel distributions. Studio can import any
example folder, `agent.yaml`, or `config/agent.yaml`; it reads the same `WorkflowManifest` and loads
the declared `hook_provider` from the installed package or the local source path.

- `quickstart_tool` — handler resource followed by an agent.
- `quickstart_approval` and `pattern_approval_workflow` — bounded human checkpoints.
- `pattern_multi_agent_fanout` — validated plan, dynamic map-agent fan-out, join, and synthesis.
- `pattern_child_workflow` — version-pinned child dispatch, lineage, canonical output, and recovery.
- `pattern_governed_research` — bounded retrieval, cited synthesis, and verification.
- `pattern_langgraph_governance` — graph execution through the Runtime framework adapter.
- `pattern_evaluation_gate` — deterministic evaluation and promotion evidence.
- `reference_customer_support` — parallel retrieval/entitlement branches and safe action recording.
- `reference_incident_response` — parallel telemetry, remediation checkpoint, and synthetic execution.
- `reference_invoice_exceptions` — document gate, bounded extraction repair, parallel reconciliation,
  policy routing, and a non-paying recommendation.
- `case_study_responsible_hiring` — security gate, parallel specialist review, bias review, and a
  reviewer-owned outcome.

The deterministic workflow examples require no paid credentials and are exercised by
`tests/unit/test_example_workflows.py`. Application hooks contain domain facts and synthetic service
behavior only; the Runtime remains responsible for topology validation and execution semantics.
