"""Check a project: its settings, components and, for Studio, code Studio cannot run.

The ``studio`` profile (the default) checks a project the way Studio will deploy it. The
``standalone`` profile is for a project that runs its own host (an app built in an IDE): it leaves out
the warnings about code Studio cannot run, which such a host runs as written.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from algen_agent_runtime.config.settings import load_settings
from algen_agent_runtime.exceptions.errors import ConfigurationError, ConflictError
from algen_agent_runtime.mcp.contracts import MCPServerConfigBase, MCPStdioServerConfig
from algen_agent_runtime.orchestration.container import SUPPORTED_PROVIDER_TYPES
from algen_agent_runtime.orchestration.describe import (
    ComponentInventory,
    ToolDescription,
    describe_components,
)
from algen_agent_runtime.orchestration.validation import (
    AvailableComponents,
    closest,
    unknown_agent_components,
)
from algen_agent_runtime.security.sandbox import MCP_DEFAULT_ENV, SandboxSettings
from algen_agent_runtime.workflows.contracts import (
    TOOL_HANDLER_PREFIX,
    WorkflowManifest,
    WorkflowNode,
    covering_approval_nodes,
    path_within,
    template_paths,
    upstream_nodes,
)
from algen_agent_runtime.workflows.loader import WorkflowHookLoader

Severity = Literal["error", "warning"]
Profile = Literal["studio", "standalone"]

# Warnings about project code that only matter when Studio deploys the project.
STUDIO_ONLY_CODES = frozenset(
    {
        "OWN_CONTAINER",
        "DIRECT_ENV_READ",
        "CONSTRUCTOR_COMPONENTS",
        "CODE_DEFINED_AGENT",
        "POST_BUILD_REGISTRATION",
    }
)
# Of those, the ones that mean the project registers components in code, where ``check``
# cannot see them.
CODE_REGISTRATION_CODES = frozenset({"CONSTRUCTOR_COMPONENTS", "POST_BUILD_REGISTRATION"})

CONSTRUCTOR_COMPONENTS = ("additional_tools", "mcp_servers", "framework_adapters")
SKIPPED_DIRECTORIES = frozenset(
    {"node_modules", "__pycache__", "build", "dist", "venv", "site-packages", "tests", "test"}
)


class CheckIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    severity: Severity
    code: str
    message: str
    location: str | None = None
    agent: str | None = None
    field: str | None = None
    name: str | None = None
    suggestion: str | None = None


class CheckReport(BaseModel):
    """What ``algen-agent-runtime check`` found. ``ok`` is false when any issue is an error."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    ok: bool
    config: tuple[str, ...]
    profile: Profile = "studio"
    issues: tuple[CheckIssue, ...] = ()
    inventory: ComponentInventory | None = None

    @property
    def errors(self) -> tuple[CheckIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def warnings(self) -> tuple[CheckIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "warning")


def check_project(
    config_paths: Sequence[Path],
    *,
    project_root: Path | None = None,
    profile: Profile = "studio",
) -> CheckReport:
    """Validate settings, describe components, check every name agents use, and scan the
    project's own Python for behaviour Studio will not run.

    With ``profile="standalone"`` the Studio-only code warnings are left out. A name no declared
    source registers stays an error, unless the project's code registers components itself
    (``build_container(additional_tools=...)``, registration on a built container): ``check``
    cannot see those, so the name is reported as an ``UNVERIFIED_COMPONENT`` warning and
    ``build_container``'s startup check verifies it when the host starts.

    Nothing is executed beyond importing declared plugins and running their ``register``.
    """
    config = tuple(str(path) for path in config_paths)
    scanned = list(scan_project_code(project_root)) if project_root is not None else []
    registers_in_code = any(issue.code in CODE_REGISTRATION_CODES for issue in scanned)
    issues = (
        [issue for issue in scanned if issue.code not in STUDIO_ONLY_CODES]
        if profile == "standalone"
        else scanned
    )

    def report(found: list[CheckIssue], inventory: ComponentInventory | None = None) -> CheckReport:
        return _report(config, found, inventory, profile)

    try:
        settings = load_settings(tuple(config_paths), ignore_extensions=True)
    except ConfigurationError as exc:
        return report([_error("CONFIGURATION_ERROR", str(exc)), *issues])
    try:
        inventory = describe_components(settings)
    except ConflictError as exc:
        return report([_error("COMPONENT_CONFLICT", str(exc)), *issues])
    except ConfigurationError as exc:
        return report([_error("PLUGIN_ERROR", str(exc)), *issues])

    unverified = profile == "standalone" and registers_in_code
    found: list[CheckIssue] = [
        CheckIssue(
            severity="warning" if unverified else "error",
            code="UNVERIFIED_COMPONENT" if unverified else "UNKNOWN_COMPONENT",
            message=problem.message
            + (
                "; the project registers components in code, so this is checked when "
                "build_container starts"
                if unverified
                else ""
            ),
            agent=problem.agent,
            field=problem.field,
            name=problem.name,
            suggestion=problem.suggestion,
        )
        for problem in unknown_agent_components(
            settings.agents, AvailableComponents.from_inventory(inventory)
        )
    ]
    for name, provider in settings.providers.items():
        if provider.type not in SUPPORTED_PROVIDER_TYPES:
            suggestion = closest(provider.type, SUPPORTED_PROVIDER_TYPES)
            found.append(
                CheckIssue(
                    severity="error",
                    code="UNSUPPORTED_PROVIDER_TYPE",
                    message=f"provider {name!r} has unsupported type {provider.type!r}"
                    + (f"; did you mean {suggestion!r}?" if suggestion else ""),
                    field=f"providers.{name}.type",
                    name=provider.type,
                    suggestion=suggestion,
                )
            )
    if (audience := settings.api.jwt_audience_warning) is not None:
        found.append(
            CheckIssue(
                severity="warning",
                code="JWT_AUDIENCE_MISSING",
                message=audience,
                field="api.jwt_audience",
            )
        )
    found.extend(workflow_approval_issues(settings.workflows, inventory.tools))
    found.extend(
        hook_provider_issues(
            settings.workflows, settings.security.trusted_plugin_prefixes, profile=profile
        )
    )
    found.extend(mcp_server_issues(settings.mcp_servers, settings.security.sandbox))
    return report([*found, *issues], inventory)


def mcp_server_issues(
    mcp_servers: Sequence[MCPServerConfigBase], sandbox: SandboxSettings
) -> Iterator[CheckIssue]:
    """Warnings for MCP servers relying on broad default tool, env or sandbox settings.

    The defaults stay unchanged in ``0.2`` for compatibility (explicit ``allowed_tools``,
    ``env_allowlist`` and ``wrapper`` are opt-in), so ``check`` reports them as warnings.
    """
    default_env = ", ".join(MCP_DEFAULT_ENV)
    for server in mcp_servers:
        if (warning := server.allowed_tools_warning) is not None:
            yield CheckIssue(
                severity="warning",
                code="MCP_WILDCARD_ALLOWED_TOOLS",
                message=warning,
                field=f"mcp_servers.{server.name}.allowed_tools",
                name=server.name,
                suggestion="list the specific tool names the agent needs",
            )
        if not isinstance(server, MCPStdioServerConfig):
            continue
        effective = server.sandbox or sandbox
        if effective.env_allowlist is None:
            suggestion = (
                "set sandbox.env_allowlist on this server"
                if server.sandbox is not None
                else (
                    "set security.sandbox.env_allowlist (if you add a per-server sandbox instead, "
                    "copy security.sandbox.wrapper, limits and working_directory into it, because "
                    "a per-server sandbox replaces security.sandbox)"
                )
            )
            yield CheckIssue(
                severity="warning",
                code="MCP_STDIO_DEFAULT_ENV",
                message=(
                    f"stdio MCP server {server.name!r} inherits the default environment "
                    f"({default_env}); set env_allowlist explicitly (for example ['PATH'] or []) "
                    "to avoid passing variables such as HOME and SHELL on POSIX (on Windows there "
                    "is no launcher, so the MCP SDK adds its own default variables back)"
                ),
                field=f"mcp_servers.{server.name}.sandbox.env_allowlist",
                name=server.name,
                suggestion=suggestion,
            )
        if not effective.wrapper:
            if sandbox.required:
                message = (
                    f"stdio MCP server {server.name!r} has no sandbox wrapper and will be "
                    "refused at start (PolicyDeniedError) because security.sandbox.required is "
                    "true"
                )
                suggestion = (
                    "configure sandbox.wrapper on this server"
                    if server.sandbox is not None
                    else "configure security.sandbox.wrapper or sandbox.wrapper"
                )
            else:
                message = (
                    f"stdio MCP server {server.name!r} has no sandbox wrapper, so it runs with "
                    "the Runtime user's file and network access; on Windows, POSIX resource "
                    "limits, the sandbox launcher, process groups and wrappers such as bwrap, "
                    "nsjail, firejail and sandbox-exec are unavailable"
                )
                suggestion = "configure sandbox.wrapper (and security.sandbox.required: true)"
            yield CheckIssue(
                severity="warning",
                code="MCP_STDIO_NO_SANDBOX_WRAPPER",
                message=message,
                field=f"mcp_servers.{server.name}.sandbox.wrapper",
                name=server.name,
                suggestion=suggestion,
            )


def hook_provider_issues(
    workflows: Mapping[str, WorkflowManifest],
    trusted_prefixes: Sequence[str],
    *,
    profile: Profile = "studio",
) -> Iterator[CheckIssue]:
    """Workflows whose hook provider the workflow service would refuse to load.

    The service (``algen-agent-runtime serve``) imports a hook provider only from a module
    ``security.trusted_plugin_prefixes`` allows, and lists any other workflow as unavailable. A
    host that loads the hooks itself, as a generated ``app.py`` does, still runs, so the problem
    shows only once the project is served. Studio authorizes hook modules by its own operator
    review, so for the studio profile this is a warning.
    """
    loader = WorkflowHookLoader(allowed_modules=tuple(trusted_prefixes))
    for name, manifest in sorted(workflows.items()):
        if manifest.hook_provider is None:
            continue
        module = manifest.hook_provider.split(":", 1)[0]
        if loader.is_module_allowed(module):
            continue
        yield CheckIssue(
            severity="error" if profile == "standalone" else "warning",
            code="HOOK_PROVIDER_UNTRUSTED",
            message=(
                f"workflow {name!r} loads hooks from {module!r}, which "
                "security.trusted_plugin_prefixes does not allow; the workflow service lists it "
                "as unavailable and refuses to start it"
            ),
            field=f"workflows.{name}.hook_provider",
            name=module,
            suggestion=module,
        )


def workflow_approval_issues(
    workflows: Mapping[str, WorkflowManifest], tools: Iterable[ToolDescription]
) -> Iterator[CheckIssue]:
    """Issues with approval-required tool steps whose call the approver did not see.

    A step is covered by the approvals that gate it (:func:`covering_approval_nodes`), the same
    ones the engine requires. Its arguments should read what those approvals showed
    (``review_from``, ``parameters_from``) or decided (their ``output_key``); anything else may
    differ from what the approver saw. A modifiable approval's decision is read only through its
    ``parameters``, where a modified decision's values are. Literal arguments are part of the
    workflow's definition, and the approver is shown them with the resolved call.

    With strict binding (an approval's ``binding: call``, the default), a step that reads a
    value produced by a node after its approval can never run: the error
    ``APPROVAL_ARGUMENTS_UNBOUND``. ``binding: step`` is reported as a warning. Tools the
    inventory cannot describe, such as MCP tools, are skipped.
    """
    approval_tools = {tool.name for tool in tools if tool.requires_approval}
    for workflow in workflows.values():
        nodes = {node.id: node for node in workflow.nodes}
        for node in workflow.nodes:
            handler = node.handler or ""
            tool = handler.removeprefix(TOOL_HANDLER_PREFIX)
            if not handler.startswith(TOOL_HANDLER_PREFIX) or tool not in approval_tools:
                continue
            approvals = [nodes[gate] for gate in covering_approval_nodes(nodes, node.id)]
            if not approvals:
                continue  # the workflow cannot start, and says so
            shown = [
                path
                for approval in approvals
                if approval.approval is not None
                for path in (
                    approval.output_key,
                    *approval.approval.review_from,
                    *filter(None, [approval.approval.parameters_from]),
                )
            ]
            read = sorted(set(template_paths(node.arguments)))
            location = f"workflows.{workflow.name}.nodes.{node.id}"
            names = ", ".join(repr(approval.id) for approval in approvals)
            unreviewed = [path for path in read if not any(path_within(path, s) for s in shown)]
            if unreviewed:
                yield CheckIssue(
                    severity="warning",
                    code="APPROVAL_ARGUMENTS_NOT_REVIEWED",
                    message=f"step {node.id!r} calls approval-required tool {tool!r} with "
                    f"{unreviewed}, which approval {names} did not show the approver",
                    location=location,
                    name=tool,
                    suggestion=f"read the approved values, e.g. "
                    f"{{{{{approvals[0].output_key}.parameters.<field>}}}}, or show them with "
                    "review_from or parameters_from",
                )
            producers = {item.output_key: item.id for item in workflow.nodes}
            for approval in approvals:
                if approval.approval is None:
                    continue
                if approval.approval.binding == "step":
                    yield CheckIssue(
                        severity="warning",
                        code="APPROVAL_BINDING_STEP",
                        message=f"approval {approval.id!r} declares binding: step, so it "
                        f"approves any call step {node.id!r} makes to {tool!r}, whatever its "
                        "arguments",
                        location=location,
                        name=tool,
                        suggestion="remove binding: step to bind the decision to the call the "
                        "approver is shown",
                    )
                else:
                    later = _read_after(read, approval, producers, nodes)
                    if later:
                        yield CheckIssue(
                            severity="error",
                            code="APPROVAL_ARGUMENTS_UNBOUND",
                            message=f"step {node.id!r} calls approval-required tool {tool!r} "
                            f"with {later}, which nodes after approval {approval.id!r} "
                            "produce, so no approver sees them and the call is always refused",
                            location=location,
                            name=tool,
                            suggestion=f"move approval {approval.id!r} after the nodes that "
                            "produce the call's values",
                        )
                if not approval.approval.allow_modification:
                    continue
                parameters = f"{approval.output_key}.parameters"
                if not any(path_within(path, parameters) for path in read):
                    yield CheckIssue(
                        severity="warning",
                        code="APPROVAL_MODIFICATION_IGNORED",
                        message=f"approval {approval.id!r} allows modification, but step "
                        f"{node.id!r} does not read its parameters, so a modified decision "
                        f"would not change the call to {tool!r} and the call is refused",
                        location=location,
                        name=tool,
                        suggestion=f"read {{{{{parameters}.<field>}}}}",
                    )


def _read_after(
    read: Iterable[str],
    approval: WorkflowNode,
    producers: Mapping[str, str],
    nodes: Mapping[str, WorkflowNode],
) -> list[str]:
    """The paths a step reads from nodes that do not run before ``approval``."""
    before = upstream_nodes(nodes, approval.id) | {approval.id}
    return [
        path
        for path in read
        if (producer := producers.get(path.split(".", 1)[0])) is not None and producer not in before
    ]


def _error(code: str, message: str) -> CheckIssue:
    return CheckIssue(severity="error", code=code, message=message)


def _report(
    config: tuple[str, ...],
    issues: list[CheckIssue],
    inventory: ComponentInventory | None = None,
    profile: Profile = "studio",
) -> CheckReport:
    return CheckReport(
        profile=profile,
        ok=not any(issue.severity == "error" for issue in issues),
        config=config,
        issues=tuple(issues),
        inventory=inventory,
    )


def _python_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*.py")):
        parts = path.relative_to(root).parts
        if any(part.startswith(".") or part in SKIPPED_DIRECTORIES for part in parts[:-1]):
            continue
        name = path.name
        if name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py"):
            continue
        yield path


def scan_project_code(root: Path) -> Iterator[CheckIssue]:
    """Warnings for project code Studio's runner will not execute or cannot see.

    Test files and directories, virtual environments and hidden directories are skipped.
    """
    for path in _python_files(root):
        # The same on every platform: src/app.py, not src\app.py on Windows.
        location = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError, OSError) as exc:
            yield CheckIssue(
                severity="warning",
                code="UNREADABLE_SOURCE",
                message=f"could not parse {location}: {exc}",
                location=location,
            )
            continue
        yield from _CodeScanner(location).scan(tree)


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


class _CodeScanner(ast.NodeVisitor):
    def __init__(self, location: str) -> None:
        self._location = location
        self._functions: list[str] = []
        self._env_reads: list[int] = []
        self._issues: list[CheckIssue] = []
        # Names bound to a WorkflowHookRegistry: what a declared hook provider returns. Their
        # register_handler calls are the workflow's own hooks, not container registration.
        self._hook_registries: set[str] = set()

    def scan(self, tree: ast.AST) -> list[CheckIssue]:
        for node in ast.walk(tree):
            value = getattr(node, "value", None)
            if (
                isinstance(node, (ast.Assign, ast.AnnAssign))
                and isinstance(value, ast.Call)
                and _call_name(value) == "WorkflowHookRegistry"
            ):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                self._hook_registries.update(
                    target.id for target in targets if isinstance(target, ast.Name)
                )
        self.visit(tree)
        if self._env_reads:
            lines = ", ".join(str(line) for line in self._env_reads[:10])
            more = "" if len(self._env_reads) <= 10 else ", ..."
            self._issues.append(
                CheckIssue(
                    severity="warning",
                    code="DIRECT_ENV_READ",
                    message=(
                        f"{self._location} reads environment variables directly "
                        f"{len(self._env_reads)} time(s) (lines {lines}{more}); Studio deploys "
                        "ask only for env:// references and PluginManifest.env"
                    ),
                    location=f"{self._location}:{self._env_reads[0]}",
                )
            )
        return self._issues

    def _warn(self, code: str, message: str, node: ast.AST) -> None:
        line = getattr(node, "lineno", None)
        self._issues.append(
            CheckIssue(
                severity="warning",
                code=code,
                message=message,
                location=f"{self._location}:{line}" if line else self._location,
            )
        )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr in {"environ", "getenv", "environb"}
        ):
            self._env_reads.append(node.lineno)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "os" and any(
            alias.name in {"environ", "getenv", "environb"} for alias in node.names
        ):
            self._env_reads.append(node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node)
        in_plugin = "register" in self._functions
        if name == "build_container":
            self._warn(
                "OWN_CONTAINER",
                "builds its own container; Studio builds the container from the settings and "
                "does not run this entry point, its server or its workers",
                node,
            )
            passed = [
                keyword.arg for keyword in node.keywords if keyword.arg in CONSTRUCTOR_COMPONENTS
            ]
            if passed:
                self._warn(
                    "CONSTRUCTOR_COMPONENTS",
                    f"passes {', '.join(passed)} to build_container; Studio cannot see "
                    "constructor arguments, so register them from a declared plugin",
                    node,
                )
        elif name == "AgentDefinition":
            self._warn(
                "CODE_DEFINED_AGENT",
                "defines an agent in code; Studio sees only agents in the settings",
                node,
            )
        elif not in_plugin and any(
            isinstance(argument, ast.Attribute) and argument.attr == "tools"
            for argument in node.args
        ):
            self._warn(
                "POST_BUILD_REGISTRATION",
                "passes a built container's tool registry to be filled in code; Studio cannot "
                "see those tools, so register them from a declared plugin",
                node,
            )
        elif not in_plugin and name in {"register", "register_provider", "register_handler"}:
            target = node.func.value if isinstance(node.func, ast.Attribute) else None
            registry = target.attr if isinstance(target, ast.Attribute) else None
            hook_registry = isinstance(target, ast.Name) and target.id in self._hook_registries
            if not hook_registry and (
                name in {"register_provider", "register_handler"}
                or registry
                in {
                    "tools",
                    "planners",
                    "contexts",
                    "verifiers",
                    "composers",
                    "policies",
                    "retrievers",
                    "semantics",
                }
            ):
                self._warn(
                    "POST_BUILD_REGISTRATION",
                    "registers a component on a built container or router; Studio cannot see "
                    "it, so register it from a declared plugin",
                    node,
                )
        self.generic_visit(node)
