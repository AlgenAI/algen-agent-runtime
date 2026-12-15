"""CLI entry point for Algen Agent Runtime."""

from __future__ import annotations

import argparse
import math
import os
import sys
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from algen_agent_runtime.extras import MissingExtraError
from algen_agent_runtime.scaffold import AVAILABLE_TEMPLATES, scaffold_project

if TYPE_CHECKING:
    from algen_agent_runtime.config.settings import AppSettings


def _settings_from_config(config: list[str] | None) -> AppSettings:
    from algen_agent_runtime.config.settings import AppSettings, load_settings

    config_files: list[str] = []
    if config:
        config_files.extend(config)
    else:
        env_config = os.getenv("ALGEN_AGENT_RUNTIME_CONFIG", "")
        if env_config:
            config_files.extend(filter(None, env_config.split(os.pathsep)))
    return (
        load_settings(tuple(Path(item) for item in config_files)) if config_files else AppSettings()
    )


def _run_maintenance(config: list[str] | None = None) -> int:
    import asyncio

    from algen_agent_runtime.orchestration.container import build_container

    container = build_container(_settings_from_config(config))
    maintenance = container.maintenance
    if maintenance is None:
        raise RuntimeError("runtime container has no maintenance service")

    async def sweep() -> int:
        # Run recovery is deliberately not started: this process only performs housekeeping.
        try:
            report = await maintenance.run_once()
        finally:
            await container.aclose()
        print(report.model_dump_json(indent=2))
        return 1 if report.errors else 0

    return asyncio.run(sweep())


def _run_serve(
    host: str | None = None,
    port: int | None = None,
    config: list[str] | None = None,
    agent_ui: bool | None = None,
    banner: bool | None = None,
) -> None:
    settings = _settings_from_config(config)

    try:
        import uvicorn

        from algen_agent_runtime.api.app import create_app
    except ModuleNotFoundError as exc:
        missing = exc.name if not isinstance(exc, MissingExtraError) else None
        raise SystemExit(
            f"error: {MissingExtraError('algen-agent-runtime serve', 'server', missing=missing)}"
        ) from exc

    settings = _with_api_overrides(settings, host=host, port=port, agent_ui=agent_ui)
    bind_host = settings.api.host
    bind_port = settings.api.port

    # By default only a terminal gets the banner; container and service logs stay plain.
    if banner if banner is not None else sys.stdout.isatty():
        from algen_agent_runtime.banner import print_startup_banner

        print_startup_banner(settings, url=f"http://{bind_host}:{bind_port}")
    elif settings.api.agent_ui_enabled:
        print(f"Agent UI enabled at: http://{bind_host}:{bind_port}{settings.api.agent_ui_path}")

    uvicorn.run(
        create_app(settings),
        host=bind_host,
        port=bind_port,
        # The trusted-proxy identity hook checks the direct peer; never let X-Forwarded-For
        # rewrite it.
        proxy_headers=not settings.api.trusted_proxy_identity.enabled,
        # On SIGTERM uvicorn waits for open connections before the app's shutdown (the drain)
        # runs, and an event stream that follows a conversation or a paused run stays open: the
        # drain never started and the orchestrator killed the process. Close what is still open
        # after the grace period; clients reconnect with Last-Event-ID.
        timeout_graceful_shutdown=math.ceil(settings.runtime.shutdown_grace_seconds),
    )


def _with_api_overrides(
    settings: AppSettings,
    *,
    host: str | None,
    port: int | None,
    agent_ui: bool | None,
) -> AppSettings:
    """The settings with ``serve``'s ``--host``, ``--port`` and ``--agent-ui`` applied.

    The API settings are validated again with the overrides, so a flag cannot bypass a check
    the configuration file would fail: ``--host 0.0.0.0`` with development-header
    authentication exits here, as the same host in the file would.
    """
    from pydantic import ValidationError

    from algen_agent_runtime.config.settings import ApiSettings

    update: dict[str, object] = {}
    if host:
        update["host"] = host
    if port is not None:
        update["port"] = port
    if agent_ui is not None:
        update["agent_ui_enabled"] = agent_ui
    if not update:
        return settings
    try:
        api = ApiSettings.model_validate({**settings.api.model_dump(), **update})
    except ValidationError as exc:
        reasons = "; ".join(
            str(error["msg"]).removeprefix("Value error, ") for error in exc.errors()
        )
        raise SystemExit(f"error: invalid API settings for serve: {reasons}") from None
    return settings.model_copy(update={"api": api})


def _discover_config_paths(config: list[str] | None) -> tuple[Path, ...] | None:
    """Explicit paths, else ALGEN_AGENT_RUNTIME_CONFIG, else the first conventional file found."""
    if config:
        return tuple(Path(item) for item in config)
    env_config = os.getenv("ALGEN_AGENT_RUNTIME_CONFIG", "")
    if env_config:
        return tuple(Path(item) for item in filter(None, env_config.split(os.pathsep)))
    candidates = [
        Path("agent.yaml"),
        Path("config/agent.yaml"),
        Path("algen-agent-runtime.yaml"),
    ]
    found = next((c for c in candidates if c.exists()), None)
    return (found,) if found else None


def _run_describe(
    config: list[str] | None = None,
    paths: list[str] | None = None,
    as_json: bool = False,
) -> int:
    from algen_agent_runtime.config.settings import AppSettings, load_settings
    from algen_agent_runtime.exceptions.errors import ConfigurationError, ConflictError
    from algen_agent_runtime.orchestration.describe import describe_components

    for path in reversed(paths or []):
        sys.path.insert(0, str(Path(path).resolve()))
    config_paths = _discover_config_paths(config)
    try:
        settings = load_settings(config_paths) if config_paths else AppSettings()
        inventory = describe_components(settings)
    except (ConfigurationError, ConflictError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(inventory.model_dump_json(indent=2))
        return 0
    for plugin in inventory.plugins:
        print(f"plugin {plugin.reference} ({plugin.name} {plugin.version})")
    for tool in inventory.tools:
        print(f"tool {tool.name} [{tool.side_effect}] from {tool.source}")
    for kind in ("planners", "response_composers", "verifiers", "context_builders"):
        for component in getattr(inventory, kind):
            print(f"{kind.removesuffix('s')} {component.name} from {component.source}")
    for provider in inventory.providers:
        print(f"provider {provider.name} from {provider.source}")
    for server in inventory.mcp_servers:
        auth = f" auth=oauth({server.auth.token_scope})" if server.auth else ""
        print(f"mcp_server {server.name} from {server.source}{auth}")
    for kind in ("semantic_layers", "analytical_methods", "model_services"):
        for component in getattr(inventory, kind):
            print(f"{kind.removesuffix('s')} {component.name} from {component.source}")
    if inventory.environment:
        print("environment " + ", ".join(inventory.environment))
    return 0


def _run_agent(
    agent: str,
    text: str,
    attach: list[str] | None = None,
    config: list[str] | None = None,
) -> int:
    """Run an agent once, in process, with files attached, and print its answer."""
    import asyncio
    import mimetypes

    from algen_agent_runtime.artifacts import ArtifactLifecycleService, BasicArtifactScanner
    from algen_agent_runtime.config.settings import AppSettings, load_settings
    from algen_agent_runtime.exceptions.errors import AlgenAgentRuntimeError
    from algen_agent_runtime.orchestration.container import build_container
    from algen_agent_runtime.types.contracts import (
        Artifact,
        ArtifactStatus,
        RunAttachment,
        RunRequest,
        RunStatus,
    )

    tenant, user = "local", "cli"

    async def run(files: list[tuple[str, bytes]]) -> int:
        config_paths = _discover_config_paths(config)
        settings = load_settings(config_paths) if config_paths else AppSettings()
        container = build_container(settings)
        await container.astart()
        try:
            attachments: list[RunAttachment] = []
            for name, data in files:
                artifact = Artifact(
                    tenant_id=tenant,
                    user_id=user,
                    name=name,
                    media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
                    data=data,
                    status=ArtifactStatus.PENDING_SCAN,
                )
                await container.artifacts.put(artifact)
                scanned = await ArtifactLifecycleService(
                    container.artifacts, container.runtime.audits
                ).scan(artifact.id, tenant, user, BasicArtifactScanner())
                if scanned.status is not ArtifactStatus.AVAILABLE:
                    print(f"Error: {name} was quarantined by the upload scan", file=sys.stderr)
                    return 1
                attachments.append(RunAttachment(artifact_id=artifact.id))
            result = await container.runtime.run(
                RunRequest(
                    agent=agent,
                    input=text,
                    attachments=tuple(attachments),
                    tenant_id=tenant,
                    user_id=user,
                )
            )
        finally:
            await container.aclose()
        if result.status is not RunStatus.COMPLETED:
            print(f"Error: run {result.status.value}: {result.error}", file=sys.stderr)
            return 1
        print(result.output or "")
        return 0

    try:
        files = [(Path(item).name, Path(item).read_bytes()) for item in attach or ()]
        return asyncio.run(run(files))
    except (AlgenAgentRuntimeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def _run_check(
    config: list[str] | None = None,
    paths: list[str] | None = None,
    project_root: str = ".",
    as_json: bool = False,
    strict: bool = False,
    profile: Literal["studio", "standalone"] = "studio",
) -> int:
    from algen_agent_runtime.orchestration.check import check_project

    for path in reversed(paths or []):
        sys.path.insert(0, str(Path(path).resolve()))
    config_paths = _discover_config_paths(config)
    if not config_paths:
        print("Error: no configuration found; pass agent.yaml", file=sys.stderr)
        return 1
    report = check_project(config_paths, project_root=Path(project_root), profile=profile)
    if as_json:
        print(report.model_dump_json(indent=2))
    else:
        for issue in report.issues:
            where = f" {issue.location}" if issue.location else ""
            print(f"{issue.severity} {issue.code}{where}: {issue.message}")
        print(f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    return 0 if report.ok and not (strict and report.warnings) else 1


def _run_plugin(args: argparse.Namespace) -> int:
    """``plugin keygen``, ``plugin sign`` and ``plugin verify``."""
    from algen_agent_runtime.config.settings import AppSettings, load_settings
    from algen_agent_runtime.exceptions.errors import ConfigurationError
    from algen_agent_runtime.plugins import signing

    try:
        if args.plugin_command == "keygen":
            target = Path(args.output)
            pem, public_key = signing.generate_private_key_pem()
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(pem)
            print(f"wrote the private key to {target} (keep it secret)")
            print(f"public key: {public_key}")
            return 0
        if args.plugin_command == "sign":
            if args.key.startswith("env://"):
                key_text = os.environ.get(args.key.removeprefix("env://"), "")
                if not key_text:
                    raise ConfigurationError(f"{args.key} is not set")
            else:
                key_text = Path(args.key).read_text(encoding="utf-8")
            document = signing.sign_package(
                Path(args.package_dir),
                signing.load_private_key(key_text),
                publisher=args.publisher,
                package=args.package,
                name=args.name,
                version=args.version,
            )
            print(
                f"signed {document['package']} ({len(document['files'])} files) as "
                f"{args.publisher}; wrote {signing.SIGNATURE_FILE}"
            )
            return 0
        for path in reversed(args.path or []):
            sys.path.insert(0, str(Path(path).resolve()))
        config_paths = _discover_config_paths(args.config)
        settings = load_settings(config_paths) if config_paths else AppSettings()
        plugin_settings = settings.plugins.model_copy(update={"require_signed": True})
        signed = signing.verify_module(signing.plugin_module(args.module), plugin_settings)
        assert signed is not None
        print(
            f"{signed.package}: signed by {signed.publisher} "
            f"({signed.name or '-'} {signed.version or '-'}, {signed.files} files)"
        )
        return 0
    except (ConfigurationError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def _run_skills(args: argparse.Namespace) -> int:
    """``skills list`` and ``skills install``: the Agent Skills shipped with this version."""
    from algen_agent_runtime._coding_skills import available_skills, install_skills

    try:
        if args.skills_command == "list":
            for skill in available_skills():
                print(f"{skill.name}: {skill.description}")
            return 0
        target = Path(args.path) / args.skills_dir
        written = install_skills(
            Path(args.path), args.skill or (), skills_dir=Path(args.skills_dir), force=args.force
        )
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    for path in written:
        print(f"wrote {path}")
    installed = sorted({path.relative_to(target).parts[0] for path in written})
    print(f"installed {len(installed)} skill(s) into {target}: {', '.join(installed)}")
    return 0


def _run_generate_ui(
    config: list[str] | None = None,
    output: str = "agent-ui.html",
    title: str | None = None,
    open_browser: bool = False,
) -> None:
    from algen_agent_runtime.config.settings import AppSettings, load_settings
    from algen_agent_runtime.ui.generator import generate_agent_ui_html

    config_paths = _discover_config_paths(config)
    raw_yaml: str | None = None

    if config_paths and config_paths[0].exists():
        try:
            raw_yaml = config_paths[0].read_text(encoding="utf-8")
        except OSError:
            pass

    settings = load_settings(config_paths) if config_paths else AppSettings()

    html = generate_agent_ui_html(
        settings=settings,
        raw_yaml=raw_yaml,
        live_server=False,
        title=title,
    )

    if output == "-":
        sys.stdout.write(html)
        return

    dest = Path(output)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(html, encoding="utf-8")
    print(f"Generated static Agent UI at: {dest.resolve()}")

    if open_browser:
        webbrowser.open(dest.resolve().as_uri())


def _run_policy(args: argparse.Namespace) -> int:
    """Generate a signing key, or sign or verify a policy bundle. Keys come from references."""
    import json

    from algen_agent_runtime.exceptions.errors import ConfigurationError
    from algen_agent_runtime.policies import bundles

    try:
        if args.policy_command == "keygen":
            private_path, public_path = Path(args.private_key), Path(args.public_key)
            for path in (private_path, public_path):
                if path.exists():
                    raise ConfigurationError(f"{path} already exists; not overwriting a key")
            private_pem, public_pem = bundles.generate_signing_key()
            # The private key is created readable by its owner only.
            descriptor = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(private_pem)
            public_path.write_text(public_pem, encoding="utf-8")
            print(f"Wrote private key {private_path} (keep it secret) and public key {public_path}")
            return 0
        if args.policy_command == "sign":
            data = Path(args.bundle).read_bytes()
            key = bundles.resolve_key_reference(args.key, name="signing key")
            signature = bundles.sign_policy_bundle(data, key)
            output = Path(args.output or args.bundle + bundles.SIGNATURE_SUFFIX)
            output.write_text(signature + "\n", encoding="ascii")
            print(f"Wrote signature {output}")
            return 0
        loaded = bundles.load_policy_bundle(
            args.bundle,
            signature=args.signature,
            trusted_keys=tuple(args.trusted_key or ()),
            require_signed=True,
            min_version=args.min_version,
        )
    except (ConfigurationError, OSError, ImportError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "name": loaded.bundle.name,
                "version": loaded.bundle.version,
                "issued_at": loaded.bundle.issued_at.isoformat(),
                "expires_at": (
                    loaded.bundle.expires_at.isoformat() if loaded.bundle.expires_at else None
                ),
                "sha256": loaded.sha256,
                "key_id": loaded.key_id,
            },
            indent=2,
        )
    )
    return 0


def _run_migrations(args: argparse.Namespace) -> int:
    """Print the Runtime's migrations, or their SQL, for a host that owns the schema."""
    import json

    from algen_agent_runtime.exceptions.errors import ConfigurationError
    from algen_agent_runtime.persistence.schema import (
        describe_migrations,
        migration_sql,
        migrations,
    )

    if args.migrations_command == "list":
        described = describe_migrations(migrations())
        if args.json:
            print(json.dumps(described, indent=2))
        else:
            for item in described:
                print(f"{item['name']}  {item['summary']}".rstrip())
        return 0
    known = {item.number for item in migrations()}
    if args.since is not None and args.since not in known and args.since != 0:
        print(
            f"Error: no migration {args.since:03d}; the latest is {max(known):03d}",
            file=sys.stderr,
        )
        return 1
    try:
        sql = migration_sql(since=args.since, schema=args.schema, record=args.record)
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(sql)
    return 0


def _run_users(args: argparse.Namespace) -> int:
    """Export or erase one user's data with the stores the configuration selects."""
    import asyncio
    import json

    from algen_agent_runtime.exceptions.errors import ConflictError, UserDataUnsupportedError
    from algen_agent_runtime.orchestration.container import build_container

    container = build_container(_settings_from_config(args.config))
    service = container.user_data
    if service is None:
        raise RuntimeError("runtime container has no user data service")

    async def act() -> int:
        try:
            if args.users_command == "export":
                data = await service.export_user(
                    args.tenant,
                    args.user,
                    include_artifact_data=args.include_artifact_data,
                    actor_id="cli",
                )
                text = json.dumps(data, indent=2)
                if args.output and args.output != "-":
                    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                        handle.write(text + "\n")
                    print(f"Wrote {args.output}", file=sys.stderr)
                else:
                    print(text)
                return 0
            report = await service.erase_user(
                args.tenant, args.user, dry_run=args.dry_run, actor_id="cli"
            )
            print(report.model_dump_json(indent=2))
            return 1 if report.blocked else 0
        except (ConflictError, UserDataUnsupportedError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        finally:
            await container.aclose()

    return asyncio.run(act())


def _run_artifacts(args: argparse.Namespace) -> int:
    """Give artifacts stored before 0.2.0b4 their owner, read from a metadata key."""
    import asyncio
    import json

    from algen_agent_runtime.artifacts.ownership import backfill_artifact_owners
    from algen_agent_runtime.exceptions.errors import CapabilityError
    from algen_agent_runtime.orchestration.container import build_container

    container = build_container(_settings_from_config(args.config))

    async def act() -> int:
        assigned: list[dict[str, str]] = []
        try:
            while True:
                batch = await backfill_artifact_owners(
                    container.artifacts,
                    args.tenant,
                    args.from_metadata,
                    dry_run=args.dry_run,
                    limit=args.batch_size,
                    audits=container.runtime.audits,
                    actor_id="cli",
                )
                assigned.extend(
                    {"artifact_id": item.artifact_id, "user_id": item.user_id} for item in batch
                )
                # A dry run changes nothing, so the next batch would repeat this one. A short
                # batch is not the end: on PostgreSQL rows another backfill claimed first drop
                # out of it, so only an empty batch says nothing is left.
                if args.dry_run or not batch:
                    break
        except (CapabilityError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        finally:
            await container.aclose()
        print(
            json.dumps(
                {
                    "tenant_id": args.tenant,
                    "metadata_key": args.from_metadata,
                    "dry_run": args.dry_run,
                    "count": len(assigned),
                    "artifacts": assigned,
                },
                indent=2,
            )
        )
        return 0

    return asyncio.run(act())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="algen-agent-runtime",
        description="Algen Agent Runtime command-line interface",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # serve command
    serve_parser = subparsers.add_parser("serve", help="Start the runtime HTTP/REST API server")
    serve_parser.add_argument("--host", default=None, help="Bind host address")
    serve_parser.add_argument("--port", type=int, default=None, help="Bind port number")
    serve_parser.add_argument(
        "--config",
        nargs="*",
        default=None,
        help="Path(s) to configuration YAML file(s)",
    )
    serve_parser.add_argument(
        "--ui",
        "--agent-ui",
        dest="agent_ui",
        action="store_true",
        default=None,
        help="Enable the built-in Agent YAML UI endpoint at /agent-ui",
    )
    serve_parser.add_argument(
        "--banner",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Print the startup banner (default: only when output is a terminal)",
    )

    # maintenance command
    maintenance_parser = subparsers.add_parser(
        "maintenance",
        help="Run one housekeeping sweep (paused-run expiry and retention) and exit",
    )
    maintenance_parser.add_argument(
        "--config",
        nargs="*",
        default=None,
        help="Path(s) to configuration YAML file(s)",
    )

    # migrations command
    migrations_parser = subparsers.add_parser(
        "migrations",
        help="List the Runtime's PostgreSQL migrations or print their SQL (no database needed)",
    )
    migrations_commands = migrations_parser.add_subparsers(dest="migrations_command", required=True)
    migrations_list = migrations_commands.add_parser(
        "list", help="List the migrations in the order the Runtime applies them"
    )
    migrations_list.add_argument("--json", action="store_true", help="Print them as JSON")
    migrations_sql = migrations_commands.add_parser(
        "sql", help="Print the migrations' SQL in order, for a host's own migration tool"
    )
    migrations_sql.add_argument(
        "--since",
        type=int,
        default=None,
        metavar="NNN",
        help="Only the migrations after number NNN (e.g. 20 prints 021 onwards)",
    )
    migrations_sql.add_argument(
        "--schema",
        default=None,
        metavar="NAME",
        help="Create and use this schema first (storage.postgres_schema)",
    )
    migrations_sql.add_argument(
        "--no-record",
        dest="record",
        action="store_false",
        help="Leave out the rows the Runtime writes to algen_agent_runtime_schema_migrations",
    )

    # users command
    users_parser = subparsers.add_parser(
        "users", help="Export or erase everything the Runtime stores about one user"
    )
    users_commands = users_parser.add_subparsers(dest="users_command", required=True)
    for name, text in (
        ("export", "Print the user's data as JSON"),
        ("erase", "Delete the user's data and print the counts per kind"),
    ):
        command = users_commands.add_parser(name, help=text)
        command.add_argument("--tenant", required=True, help="Tenant id")
        command.add_argument("--user", required=True, help="User id")
        command.add_argument(
            "--config", nargs="*", default=None, help="Path(s) to configuration YAML file(s)"
        )
        if name == "export":
            command.add_argument(
                "--output", "-o", default=None, help="Write to this file (mode 600) instead"
            )
            command.add_argument(
                "--include-artifact-data",
                action="store_true",
                help="Include each artifact's bytes, base64",
            )
        else:
            command.add_argument(
                "--dry-run",
                action="store_true",
                help="Only count what would go and list what blocks the erasure",
            )

    # artifacts command
    artifacts_parser = subparsers.add_parser("artifacts", help="Maintain stored artifacts")
    artifacts_commands = artifacts_parser.add_subparsers(dest="artifacts_command", required=True)
    backfill = artifacts_commands.add_parser(
        "backfill-owners",
        help="Give artifacts stored before 0.2.0b4 (no owner, no run) the owner a metadata key names",
    )
    backfill.add_argument("--tenant", required=True, help="Tenant id")
    backfill.add_argument(
        "--from-metadata",
        required=True,
        metavar="KEY",
        help="Metadata key your host wrote with the uploader's user id, e.g. uploaded_by",
    )
    backfill.add_argument(
        "--dry-run", action="store_true", help="Only list the first batch that would change"
    )
    backfill.add_argument(
        "--batch-size", type=int, default=500, help="Artifacts changed per batch (default 500)"
    )
    backfill.add_argument(
        "--config", nargs="*", default=None, help="Path(s) to configuration YAML file(s)"
    )

    # new command
    new_parser = subparsers.add_parser("new", help="Scaffold a new agent or workflow project")
    new_parser.add_argument("name", help="Name of the new agent or project")
    new_parser.add_argument(
        "--template",
        choices=AVAILABLE_TEMPLATES,
        default="agent",
        help="Template to scaffold: agent (default), approval, or workflow",
    )
    new_parser.add_argument(
        "--dir",
        default=None,
        help="Target directory (defaults to ./<name>)",
    )
    new_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite files in target directory if it already exists and is not empty",
    )

    # describe command
    describe_parser = subparsers.add_parser(
        "describe",
        help="List every component the settings would register, without running any of them",
    )
    describe_parser.add_argument(
        "--config",
        "-c",
        nargs="*",
        default=None,
        help="Path(s) to configuration YAML file(s) (defaults to agent.yaml or config/agent.yaml)",
    )
    describe_parser.add_argument(
        "--path",
        action="append",
        default=None,
        help="Directory to import plugin modules from, such as src (repeatable)",
    )
    describe_parser.add_argument(
        "--json",
        action="store_true",
        help="Print the inventory as JSON",
    )
    # run command
    run_parser = subparsers.add_parser(
        "run", help="Run an agent once, in process, and print its answer"
    )
    run_parser.add_argument("agent", help="Agent name")
    run_parser.add_argument("input", help="The question or task")
    run_parser.add_argument(
        "--attach",
        action="append",
        default=None,
        metavar="FILE",
        help="A file for the agent to read, such as an image or PDF (repeatable); the agent "
        "must accept attachments",
    )
    run_parser.add_argument(
        "--config", action="append", default=None, help="Configuration YAML file(s)"
    )
    # check command
    check_parser = subparsers.add_parser(
        "check",
        help="Validate a project (as Studio will, or for a self-hosted app with --profile standalone)",
    )
    check_parser.add_argument(
        "config",
        nargs="*",
        default=None,
        help="Configuration YAML file(s) (defaults to agent.yaml or config/agent.yaml)",
    )
    check_parser.add_argument(
        "--path",
        action="append",
        default=None,
        help="Directory to import plugin modules from, such as src (repeatable)",
    )
    check_parser.add_argument(
        "--project-root",
        default=".",
        help="Directory whose Python code is scanned (default: current directory)",
    )
    check_parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    check_parser.add_argument(
        "--strict", action="store_true", help="Exit with status 1 on warnings too"
    )
    check_parser.add_argument(
        "--profile",
        choices=("studio", "standalone"),
        default="studio",
        help="studio (default): warn about code Studio cannot run; standalone: a project that "
        "runs its own host, without those warnings",
    )
    # policy command
    policy_parser = subparsers.add_parser(
        "policy", help="Create signing keys, and sign or verify policy bundles"
    )
    policy_commands = policy_parser.add_subparsers(dest="policy_command", required=True)
    keygen_parser = policy_commands.add_parser("keygen", help="Generate an Ed25519 key pair")
    keygen_parser.add_argument("--private-key", required=True, help="Private key PEM to create")
    keygen_parser.add_argument("--public-key", required=True, help="Public key PEM to create")
    sign_parser = policy_commands.add_parser("sign", help="Write a bundle's detached signature")
    sign_parser.add_argument("bundle", help="Policy bundle YAML or JSON file")
    sign_parser.add_argument(
        "--key", required=True, help="Private key reference: env://VARIABLE or file://path"
    )
    sign_parser.add_argument("--output", default=None, help="Signature file (default <bundle>.sig)")
    verify_parser = policy_commands.add_parser(
        "verify", help="Verify a bundle as the Runtime does at start-up (signature required)"
    )
    verify_parser.add_argument("bundle", help="Policy bundle YAML or JSON file")
    verify_parser.add_argument("--signature", default=None, help="Signature file")
    verify_parser.add_argument(
        "--trusted-key",
        action="append",
        required=True,
        help="Public key reference: env://VARIABLE or file://path (repeatable)",
    )
    verify_parser.add_argument("--min-version", type=int, default=None)
    # plugin command
    plugin_parser = subparsers.add_parser(
        "plugin", help="Create signing keys, sign plugin packages and verify signatures"
    )
    plugin_commands = plugin_parser.add_subparsers(dest="plugin_command", required=True)
    keygen_parser = plugin_commands.add_parser(
        "keygen", help="Create an Ed25519 signing key and print its public key"
    )
    keygen_parser.add_argument("output", help="File for the private key (PKCS#8 PEM, mode 600)")
    sign_parser = plugin_commands.add_parser(
        "sign", help="Write algen-plugin-signature.json into a plugin package directory"
    )
    sign_parser.add_argument("package_dir", help="The package directory (it has __init__.py)")
    sign_parser.add_argument("--publisher", required=True, help="Publisher name")
    sign_parser.add_argument(
        "--key", required=True, help="Private key file, or env://VAR holding the PEM"
    )
    sign_parser.add_argument(
        "--package", default=None, help="Dotted package name (default: the directory name)"
    )
    sign_parser.add_argument("--name", default=None, help="Plugin manifest name to bind")
    sign_parser.add_argument("--version", default=None, help="Plugin manifest version to bind")
    verify_parser = plugin_commands.add_parser(
        "verify",
        help="Verify a plugin's signature against plugins.trusted_publishers, without importing it",
    )
    verify_parser.add_argument("module", help="module:attribute or entry point name")
    verify_parser.add_argument("--config", "-c", nargs="*", default=None)
    verify_parser.add_argument(
        "--path", action="append", default=None, help="Directory to find plugin modules in"
    )
    # skills command
    skills_parser = subparsers.add_parser(
        "skills",
        help="List or install the Agent Skills for coding agents shipped with this version",
    )
    skills_commands = skills_parser.add_subparsers(dest="skills_command", required=True)
    skills_commands.add_parser("list", help="List the packaged skills")
    install_parser = skills_commands.add_parser(
        "install", help="Copy the packaged skills into a project for its coding agents"
    )
    install_parser.add_argument(
        "--path", default=".", help="Project directory (default: the current directory)"
    )
    install_parser.add_argument(
        "--skill",
        action="append",
        default=None,
        metavar="NAME",
        help="Install only this skill (repeatable; default: all)",
    )
    install_parser.add_argument(
        "--skills-dir",
        default=".agents/skills",
        help="Skills folder inside the project (default: .agents/skills; Claude Code reads "
        ".claude/skills)",
    )
    install_parser.add_argument(
        "--force", action="store_true", help="Replace skills that are already installed"
    )
    # ui / export-ui command
    for cmd_name, cmd_help in [
        ("ui", "Generate standalone static HTML for the Agent YAML UI"),
        ("export-ui", "Alias for 'ui': generate standalone static HTML for the Agent YAML UI"),
    ]:
        ui_parser = subparsers.add_parser(cmd_name, help=cmd_help)
        ui_parser.add_argument(
            "--config",
            "-c",
            nargs="*",
            default=None,
            help="Path(s) to configuration YAML file(s) (defaults to agent.yaml or config/agent.yaml)",
        )
        ui_parser.add_argument(
            "--output",
            "-o",
            default="agent-ui.html",
            help="Target HTML output path (default: agent-ui.html, use '-' for stdout)",
        )
        ui_parser.add_argument(
            "--title",
            default=None,
            help="Custom title for the Agent UI",
        )
        ui_parser.add_argument(
            "--open",
            action="store_true",
            help="Open the generated HTML in the default web browser",
        )

    return parser


def main(argv: list[str] | None = None) -> None:
    args_list = sys.argv[1:] if argv is None else argv

    # Backward compatibility with 0.1.x: running without arguments starts the server
    if not args_list:
        _run_serve()
        return

    parser = build_parser()
    args = parser.parse_args(args_list)

    if args.command == "serve":
        _run_serve(
            host=args.host,
            port=args.port,
            config=args.config,
            agent_ui=args.agent_ui,
            banner=args.banner,
        )
    elif args.command == "maintenance":
        sys.exit(_run_maintenance(config=args.config))
    elif args.command == "check":
        sys.exit(
            _run_check(
                config=args.config or None,
                paths=args.path,
                project_root=args.project_root,
                as_json=args.json,
                strict=args.strict,
                profile=args.profile,
            )
        )
    elif args.command == "describe":
        sys.exit(_run_describe(config=args.config, paths=args.path, as_json=args.json))
    elif args.command == "run":
        sys.exit(_run_agent(args.agent, args.input, attach=args.attach, config=args.config))
    elif args.command == "policy":
        sys.exit(_run_policy(args))
    elif args.command == "migrations":
        sys.exit(_run_migrations(args))
    elif args.command == "users":
        sys.exit(_run_users(args))
    elif args.command == "artifacts":
        sys.exit(_run_artifacts(args))
    elif args.command == "plugin":
        sys.exit(_run_plugin(args))
    elif args.command == "skills":
        sys.exit(_run_skills(args))
    elif args.command in {"ui", "export-ui"}:
        _run_generate_ui(
            config=args.config,
            output=args.output,
            title=args.title,
            open_browser=args.open,
        )
    elif args.command == "new":
        target = Path(args.dir) if args.dir else Path.cwd() / args.name
        try:
            dest = scaffold_project(
                name=args.name,
                target_dir=target,
                template=args.template,
                force=args.force,
            )
            print(f"Scaffolded new {args.template} project '{args.name}' into {dest}")
            print(f"To run offline: cd {dest} && python app.py")
            print(f"To run tests:   cd {dest} && pytest")
        except (FileExistsError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
