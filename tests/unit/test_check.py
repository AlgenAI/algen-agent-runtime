from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from algen_agent_runtime.cli import main
from algen_agent_runtime.orchestration.check import check_project, scan_project_code

REPOSITORY = Path(__file__).resolve().parents[2]
EXAMPLE_CONFIGS = sorted(
    path
    for path in (REPOSITORY / "algen_agent_runtime_examples").rglob("agent.yaml")
    if "__pycache__" not in path.parts
)


def _project_root(config: Path) -> Path:
    return config.parent.parent if config.parent.name == "config" else config.parent


@pytest.mark.parametrize(
    "config", EXAMPLE_CONFIGS, ids=[str(p.relative_to(REPOSITORY)) for p in EXAMPLE_CONFIGS]
)
def test_every_example_project_passes_check(config: Path) -> None:
    report = check_project((config,), project_root=_project_root(config))

    assert report.ok, [issue.message for issue in report.errors]
    assert report.inventory is not None


def test_examples_are_found() -> None:
    assert len(EXAMPLE_CONFIGS) >= 15


AGENT_YAML = """
providers:
  local: {type: mock, default_model: m}
agents:
  - name: operator
    version: 1.0.0
    description: d
    system_instructions: x
    default_model: {name: m, provider: local}
    enabled_tools: [core.htp]
"""


def _write(tmp_path: Path, text: str, name: str = "agent.yaml") -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


def test_unknown_names_are_errors_with_a_suggestion(tmp_path: Path) -> None:
    report = check_project((_write(tmp_path, AGENT_YAML),))

    assert not report.ok
    [issue] = report.errors
    assert (issue.code, issue.agent, issue.field, issue.name, issue.suggestion) == (
        "UNKNOWN_COMPONENT",
        "operator",
        "enabled_tools",
        "core.htp",
        "core.http",
    )


def test_unsupported_provider_type_is_an_error(tmp_path: Path) -> None:
    config = _write(
        tmp_path, AGENT_YAML.replace("type: mock", "type: mocc").replace("core.htp", "core.http")
    )

    report = check_project((config,))

    assert [(i.code, i.suggestion) for i in report.errors] == [
        ("UNSUPPORTED_PROVIDER_TYPE", "mock")
    ]


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ("unknown_key: 1\n", "CONFIGURATION_ERROR"),
        ("security: {trusted_plugin_prefixes: [nowhere]}\n", "PLUGIN_ERROR"),
    ],
)
def test_settings_and_plugin_failures_are_errors(tmp_path: Path, extra: str, code: str) -> None:
    text = AGENT_YAML.replace("core.htp", "core.http") + extra
    if code == "PLUGIN_ERROR":
        text = text.replace(
            "enabled_tools: [core.http]",
            'enabled_tools: [core.http]\n    domain_plugins: ["nowhere.missing:Plugin"]',
        )

    report = check_project((_write(tmp_path, text),))

    assert [issue.code for issue in report.errors] == [code]


def test_studio_extensions_are_ignored(tmp_path: Path) -> None:
    text = AGENT_YAML.replace("core.htp", "core.http") + "extensions: {studio: {a: 1}}\n"

    assert check_project((_write(tmp_path, text),)).ok


CODE = """
import os
from os import getenv

from algen_agent_runtime.orchestration.container import build_container
from algen_agent_runtime.tools.starter import register_starter_tools
from algen_agent_runtime.types.contracts import AgentDefinition

token = os.environ["TOKEN"]
container = build_container(settings, additional_tools=tools, mcp_servers=servers)
container.tools.register(tool)
container.runtime.router.register_provider(provider)
register_starter_tools(container.tools)
agent = AgentDefinition(name="coded")
container.runtime.policies.register(policy)
container.analytical_graphs.register_handler(kind, handler)
container.retrievers.register("kb", store)


class Plugin:
    def register(self, context):
        context.tools.register(tool)
        context.providers.register(provider)
"""


def test_code_scan_warns_about_what_studio_cannot_run(tmp_path: Path) -> None:
    _write(tmp_path, CODE, "src/app.py")
    _write(tmp_path, "container = build_container(settings)\n", "tests/test_app.py")
    _write(tmp_path, "container = build_container(settings)\n", ".venv/lib/x.py")
    _write(tmp_path, "def broken(:\n", "src/broken.py")

    issues = list(scan_project_code(tmp_path))

    found = sorted((issue.code, issue.location) for issue in issues)
    assert found == [
        ("CODE_DEFINED_AGENT", "src/app.py:14"),
        ("CONSTRUCTOR_COMPONENTS", "src/app.py:10"),
        ("DIRECT_ENV_READ", "src/app.py:3"),
        ("OWN_CONTAINER", "src/app.py:10"),
        ("POST_BUILD_REGISTRATION", "src/app.py:11"),
        ("POST_BUILD_REGISTRATION", "src/app.py:12"),
        ("POST_BUILD_REGISTRATION", "src/app.py:13"),
        ("POST_BUILD_REGISTRATION", "src/app.py:15"),
        ("POST_BUILD_REGISTRATION", "src/app.py:16"),
        ("POST_BUILD_REGISTRATION", "src/app.py:17"),
        ("UNREADABLE_SOURCE", "src/broken.py"),
    ]
    env = next(issue for issue in issues if issue.code == "DIRECT_ENV_READ")
    assert "2 time(s) (lines 3, 9)" in env.message
    assert all(issue.severity == "warning" for issue in issues)


def test_cli_check_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, AGENT_YAML.replace("core.htp", "core.http"))
    _write(tmp_path, "container = build_container(settings)\n", "app.py")

    with pytest.raises(SystemExit) as clean:
        main(["check"])
    assert clean.value.code == 0
    assert "0 error(s), 1 warning(s)" in capsys.readouterr().out

    with pytest.raises(SystemExit) as strict:
        main(["check", "agent.yaml", "--strict", "--json"])
    assert strict.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["issues"][0]["code"] == "OWN_CONTAINER"
    assert {"name": "react", "source": "runtime"} in report["inventory"]["planners"]

    _write(tmp_path, AGENT_YAML)
    with pytest.raises(SystemExit) as failing:
        main(["check", "agent.yaml"])
    assert failing.value.code == 1
    assert "did you mean 'core.http'?" in capsys.readouterr().out


SELF_HOSTED_APP = """
    import os

    from algen_agent_runtime.orchestration.container import build_container

    container = build_container(settings, additional_tools=[my_tool])
    token = os.environ["APP_TOKEN"]
"""


def test_the_standalone_profile_leaves_out_studio_only_warnings(tmp_path: Path) -> None:
    config = _write(tmp_path, AGENT_YAML.replace("core.htp", "core.http"))
    _write(tmp_path, SELF_HOSTED_APP, "app.py")

    studio = check_project((config,), project_root=tmp_path)
    standalone = check_project((config,), project_root=tmp_path, profile="standalone")

    assert {issue.code for issue in studio.warnings} >= {
        "OWN_CONTAINER",
        "CONSTRUCTOR_COMPONENTS",
        "DIRECT_ENV_READ",
    }
    assert standalone.ok and standalone.warnings == () and standalone.profile == "standalone"


def test_the_standalone_profile_cannot_verify_names_registered_in_code(tmp_path: Path) -> None:
    config = _write(tmp_path, AGENT_YAML.replace("core.htp", "app.lookup"))

    # Without code registration, an unknown name is still an error in either profile.
    assert not check_project((config,), project_root=tmp_path, profile="standalone").ok

    _write(tmp_path, SELF_HOSTED_APP, "app.py")
    standalone = check_project((config,), project_root=tmp_path, profile="standalone")
    assert standalone.ok
    assert [(issue.code, issue.name) for issue in standalone.warnings] == [
        ("UNVERIFIED_COMPONENT", "app.lookup")
    ]
    assert not check_project((config,), project_root=tmp_path).ok  # studio: still an error


def test_check_profile_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _write(tmp_path, AGENT_YAML.replace("core.htp", "core.http"))
    _write(tmp_path, SELF_HOSTED_APP, "app.py")

    with pytest.raises(SystemExit) as exited:
        main(
            [
                "check",
                str(config),
                "--project-root",
                str(tmp_path),
                "--profile",
                "standalone",
                "--strict",
                "--json",
            ]
        )
    assert exited.value.code == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "standalone"


def test_registering_on_a_workflow_hook_registry_is_not_container_registration(
    tmp_path: Path,
) -> None:
    (tmp_path / "hooks.py").write_text(
        textwrap.dedent(
            """
            from algen_agent_runtime.workflows import WorkflowHookRegistry

            def create_hooks(**_):
                hooks = WorkflowHookRegistry()
                hooks.register_handler("step.apply", lambda context: {})
                return hooks

            def build(container):
                container.router.register_provider(object())
            """
        )
    )

    codes = [(issue.code, issue.location) for issue in scan_project_code(tmp_path)]

    # The hook provider's registry is the workflow's; the router is the built container's.
    assert codes == [("POST_BUILD_REGISTRATION", "hooks.py:10")]


@pytest.mark.parametrize(("profile", "severity"), [("standalone", "error"), ("studio", "warning")])
def test_an_untrusted_hook_provider_is_reported(
    tmp_path: Path, profile: str, severity: str
) -> None:
    config = tmp_path / "agent.yaml"
    workflow = textwrap.dedent(
        """
        workflows:
          flow:
            name: flow
            version: 1.0.0
            hook_provider: project_hooks:create_hooks
            nodes:
              - {id: step, kind: handler, handler: step.run, output_key: result}
        """
    )
    config.write_text(workflow)

    untrusted = check_project((config,), profile=profile)  # type: ignore[arg-type]
    [issue] = [item for item in untrusted.issues if item.code == "HOOK_PROVIDER_UNTRUSTED"]
    assert issue.severity == severity and issue.name == "project_hooks"

    config.write_text("security:\n  trusted_plugin_prefixes: [project_hooks]\n" + workflow)
    trusted = check_project((config,), profile=profile)  # type: ignore[arg-type]
    assert not [item for item in trusted.issues if item.code == "HOOK_PROVIDER_UNTRUSTED"]


def test_mcp_default_warnings_are_reported_and_cleared(tmp_path: Path) -> None:
    config = tmp_path / "agent.yaml"
    config.write_text(
        textwrap.dedent(
            """
            mcp_servers:
              - name: local_srv
                transport: stdio
                command: server
              - name: remote_srv
                transport: streamable_http
                url: https://mcp.example.com/mcp
            """
        )
    )
    report = check_project((config,), profile="standalone")
    assert report.ok
    by_server: dict[str | None, set[str]] = {}
    for issue in report.issues:
        if issue.code.startswith("MCP_"):
            assert issue.severity == "warning"
            by_server.setdefault(issue.name, set()).add(issue.code)
    assert by_server["local_srv"] == {
        "MCP_WILDCARD_ALLOWED_TOOLS",
        "MCP_STDIO_DEFAULT_ENV",
        "MCP_STDIO_NO_SANDBOX_WRAPPER",
    }
    assert by_server["remote_srv"] == {"MCP_WILDCARD_ALLOWED_TOOLS"}

    hardened = tmp_path / "hardened.yaml"
    hardened.write_text(
        textwrap.dedent(
            """
            security:
              sandbox:
                env_allowlist: [PATH]
                wrapper: [bwrap, --unshare-all, --]
            mcp_servers:
              - name: local_srv
                transport: stdio
                command: server
                allowed_tools: [echo]
              - name: remote_srv
                transport: streamable_http
                url: https://mcp.example.com/mcp
                allowed_tools: [lookup]
            """
        )
    )
    clean_report = check_project((hardened,), profile="standalone")
    assert clean_report.ok
    assert not [issue for issue in clean_report.issues if issue.code.startswith("MCP_")]

    per_server = tmp_path / "per_server.yaml"
    per_server.write_text(
        textwrap.dedent(
            """
            mcp_servers:
              - name: local_srv
                transport: stdio
                command: server
                allowed_tools: [echo]
                sandbox:
                  env_allowlist: []
                  wrapper: [sandbox-exec, -f, /etc/algen/mcp.sb]
            """
        )
    )
    per_server_report = check_project((per_server,), profile="standalone")
    assert per_server_report.ok
    assert not [issue for issue in per_server_report.issues if issue.code.startswith("MCP_")]


def test_mcp_default_env_suggestion_warns_about_sandbox_replacement(tmp_path: Path) -> None:
    global_wrapped = tmp_path / "global_wrapped.yaml"
    global_wrapped.write_text(
        textwrap.dedent(
            """
            security:
              sandbox:
                wrapper: [bwrap, --unshare-all, --]
                limits:
                  cpu_seconds: 30
            mcp_servers:
              - name: local_srv
                transport: stdio
                command: server
                allowed_tools: [echo]
            """
        )
    )
    report = check_project((global_wrapped,), profile="standalone")
    [env_issue] = [issue for issue in report.issues if issue.code == "MCP_STDIO_DEFAULT_ENV"]
    assert env_issue.suggestion is not None
    assert "security.sandbox.env_allowlist" in env_issue.suggestion
    assert "replaces security.sandbox" in env_issue.suggestion
    assert "wrapper" in env_issue.suggestion and "limits" in env_issue.suggestion
    assert "MCP SDK" in env_issue.message

    partial_override = tmp_path / "partial_override.yaml"
    partial_override.write_text(
        textwrap.dedent(
            """
            security:
              sandbox:
                wrapper: [bwrap, --unshare-all, --]
                limits:
                  cpu_seconds: 30
            mcp_servers:
              - name: local_srv
                transport: stdio
                command: server
                allowed_tools: [echo]
                sandbox:
                  env_allowlist: [PATH]
            """
        )
    )
    override_report = check_project((partial_override,), profile="standalone")
    codes = {issue.code for issue in override_report.issues if issue.code.startswith("MCP_")}
    assert codes == {"MCP_STDIO_NO_SANDBOX_WRAPPER"}


def test_mcp_required_sandbox_without_wrapper_reports_refusal(tmp_path: Path) -> None:
    config = tmp_path / "required_no_wrapper.yaml"
    config.write_text(
        textwrap.dedent(
            """
            security:
              sandbox:
                required: true
                env_allowlist: [PATH]
            mcp_servers:
              - name: local_srv
                transport: stdio
                command: server
                allowed_tools: [echo]
            """
        )
    )
    report = check_project((config,), profile="standalone")
    assert report.ok
    [wrapper_issue] = [
        issue for issue in report.issues if issue.code == "MCP_STDIO_NO_SANDBOX_WRAPPER"
    ]
    assert wrapper_issue.severity == "warning"
    assert "refused at start" in wrapper_issue.message
    assert "PolicyDeniedError" in wrapper_issue.message
    assert "Runtime user's file and network access" not in wrapper_issue.message
    assert wrapper_issue.suggestion is not None
    assert "required: true" not in wrapper_issue.suggestion
