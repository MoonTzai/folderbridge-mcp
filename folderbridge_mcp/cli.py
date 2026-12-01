from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .capabilities import CAPABILITY_NAMES
from .config import (
    CONFIG_NAME,
    ConfigError,
    MAX_WORKSPACES,
    MAX_TASK_TIMEOUT_SECONDS,
    approve_config,
    canonical_workspace,
    canonical_workspaces,
    config_is_trusted,
    load_config,
    trust_path,
    write_default_config,
)
from .mcp import McpServer
from .launcher_backend import render_client_config
from .tools import ToolRuntime
from .user_paths import clear_internal_config_root_environment, require_internal_child_config_root


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="folderbridge-mcp",
        description="Small local-only MCP file tools with exact-edit and opt-in named tasks.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init", help=f"Create {CONFIG_NAME} with detected task suggestions.")
    _workspace_argument(init)
    init.add_argument("--trust", action="store_true", help="Approve the generated task list on this machine.")
    init.add_argument("--force", action="store_true", help="Replace an existing config.")

    approve = subparsers.add_parser("approve", help="Approve the exact current task config on this machine.")
    _workspace_argument(approve)

    node_task = subparsers.add_parser("node-task-add", help="Locally register one fixed Node.js script task; never executes it.")
    _workspace_argument(node_task)
    node_task.add_argument("--name", required=True, help="A new unique task name.")
    node_task.add_argument("--script", required=True, help="Existing .js/.cjs/.mjs script in this workspace.")
    node_task.add_argument("--timeout", type=int, default=MAX_TASK_TIMEOUT_SECONDS, help="Bounded task timeout, 1..7200 seconds (up to two hours).")
    node_task.add_argument("--update-timeout", action="store_true", help="Update only the timeout of an existing task with identical Node argv; never creates a replacement task.")
    node_task.add_argument("--approve", action="store_true", help="Explicitly approve the resulting exact config SHA locally.")

    doctor = subparsers.add_parser("doctor", help="Show local safety and setup status.")
    _workspace_argument(doctor)

    config = subparsers.add_parser("client-config", help="Print a ready-to-use local client or tunnel command.")
    _workspace_arguments(config)
    config.add_argument("--format", choices=("tunnel", "json", "toml"), default="tunnel")
    config.add_argument("--read-only", action="store_true")
    config.add_argument("--allow-tasks", action="store_true")
    config.add_argument(
        "--capability",
        dest="capabilities",
        action="append",
        choices=CAPABILITY_NAMES,
        help="Globally pre-authorized capability. Repeat to enable multiple capabilities.",
    )

    serve = subparsers.add_parser("serve", help="Run the MCP server over stdio.")
    _workspace_arguments(serve)
    serve.add_argument("--read-only", action="store_true", help="Do not advertise the edit tool.")
    serve.add_argument(
        "--capability",
        dest="capabilities",
        action="append",
        choices=CAPABILITY_NAMES,
        help="Globally pre-authorized capability. Repeat to enable multiple capabilities.",
    )
    serve.add_argument(
        "--allow-tasks",
        action="store_true",
        help="Advertise named task execution; the task config must also be locally approved.",
    )

    host = subparsers.add_parser("host", help="Run one persistent runtime with separate private OpenAI and gateway ingresses (opt-in).")
    _workspace_arguments(host)
    host.add_argument("--from-launcher", action="store_true", help="Reuse the launcher's selected workspaces, access mode, tasks and capabilities without modifying its profile.")
    host.add_argument("--read-only", action="store_true")
    host.add_argument("--allow-tasks", action="store_true")
    host.add_argument("--capability", dest="capabilities", action="append", choices=CAPABILITY_NAMES)
    host.add_argument("--openai-port", type=int, default=0, help="Private loopback port; 0 selects an available port.")
    host.add_argument("--gateway-port", type=int, default=0, help="Separate private loopback port; never expose it through Funnel.")
    subparsers.add_parser("attach", help="Relay stdio to the already-running shared host; owns no jobs or workspace locks.")

    extensions = subparsers.add_parser("extensions", help="List installed FolderBridge extensions.")
    extensions.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    extensions.add_argument("--self-test", action="store_true", help="Run the bundled extension worker smoke test.")

    skills = subparsers.add_parser("skills", help="List FolderBridge Skill Packs and routing metadata.")
    skills.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    subparsers.add_parser("gui", help="Open the local graphical launcher.")
    worker = subparsers.add_parser("extension-worker", help=argparse.SUPPRESS)
    worker.add_argument("--extension-path", required=True, help=argparse.SUPPRESS)
    worker.add_argument("--bundled", action="store_true", help=argparse.SUPPRESS)
    testonline = subparsers.add_parser("testonline-service", help=argparse.SUPPRESS)
    testonline.add_argument("--extension-path", required=True, help=argparse.SUPPRESS)
    testonline.add_argument("--expected-sha256", required=True, help=argparse.SUPPRESS)
    testonline.add_argument("--root", required=True, help=argparse.SUPPRESS)
    testonline.add_argument("--bind-ip", required=True, help=argparse.SUPPRESS)
    testonline.add_argument("--state-dir", required=True, help=argparse.SUPPRESS)
    testonline.add_argument("--check-import", action="store_true", help=argparse.SUPPRESS)
    return parser


def _workspace_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", default=".", help="The one directory this process can access.")


def _workspace_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--workspace",
        dest="workspaces",
        action="append",
        help=f"An allowed directory. Repeat for up to {MAX_WORKSPACES} separate workspaces.",
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in {"extension-worker", "testonline-service"}:
        try:
            require_internal_child_config_root()
        except ValueError as exc:
            print(f"folderbridge-mcp: internal child state-root validation failed: {exc}", file=sys.stderr)
            return 2
    else:
        # FOLDERBRIDGE_CONFIG_ROOT is reserved parent-to-child propagation, not
        # a supported top-level production override. Remove even a syntactically
        # valid inherited marker before any top-level state owner is constructed.
        clear_internal_config_root_environment()
    if args.command == "gui":
        from .gui import main as gui_main

        return gui_main()
    if args.command == "extension-worker":
        from .extension_worker import worker_main

        return worker_main(args.extension_path, bundled=args.bundled)
    if args.command == "testonline-service":
        from .testonline_service import run_testonline_service

        return run_testonline_service(args.extension_path, args.expected_sha256,
                                      args.root, args.bind_ip, args.state_dir,
                                      check_import=args.check_import)
    if args.command == "skills":
        from .skills import SkillEngine

        description = SkillEngine().describe(include_untrusted=True)
        if args.json:
            _write_json_utf8(description)
        else:
            for item in description["packs"]:
                state = "enabled" if item["enabled"] else "trusted" if item["trusted"] else "not-approved"
                print(f"{item['id']} {item['version']} [{state}] {item['name']} ({item['skill_count']} skills)")
            for error in description["errors"]:
                print(f"error: {error['path']}: {error['error']}", file=sys.stderr)
        return 0
    if args.command == "extensions":
        from .extensions import ExtensionRegistry

        registry = ExtensionRegistry()
        if args.self_test:
            result = {
                "skill_engine": registry.run("skill-engine", "list", {}, workspace=None, read_only=True),
            }
            _write_json_utf8(result)
            return 0
        description = registry.describe()
        if args.json:
            _write_json_utf8(description)
        else:
            for item in description["extensions"]:
                state = "loaded" if item["loaded"] else "enabled" if item["enabled"] else "approved" if item["trusted"] else "not-approved"
                print(f"{item['id']} {item['version']} [{state}] {item['name']}")
            for error in description["errors"]:
                print(f"error: {error['path']}: {error['error']}", file=sys.stderr)
        return 0
    try:
        if args.command == "attach":
            from .shared_stdio import SharedStdioRelay

            os.environ.pop("CONTROL_PLANE_API_KEY", None)
            SharedStdioRelay().serve()
            return 0
        if args.command in {"client-config", "serve", "host"}:
            if args.command == "host" and args.from_launcher:
                if args.workspaces or args.read_only or args.allow_tasks or args.capabilities:
                    raise ConfigError("--from-launcher cannot be combined with workspace or permission overrides")
                from .launcher_backend import LauncherError, LauncherSettingsStore

                settings = LauncherSettingsStore().load()
                try:
                    workspaces = settings.validate()
                except LauncherError as exc:
                    raise ConfigError(str(exc)) from exc
                args.read_only = settings.access_mode == "read_only"
                args.allow_tasks = settings.allow_tasks
                args.capabilities = list(settings.capabilities)
            else:
                workspaces = canonical_workspaces(args.workspaces or ["."])
            if args.command == "client-config":
                return _client_config(
                    workspaces,
                    output_format=args.format,
                    read_only=args.read_only,
                    allow_tasks=args.allow_tasks,
                    capabilities=args.capabilities or [],
                )
            # tunnel-client needs this secret, but the local MCP subprocess does not.
            # Drop it before any tool or approved repository task can run.
            os.environ.pop("CONTROL_PLANE_API_KEY", None)
            if args.command == "host":
                return _shared_host(workspaces, args)
            names = ",".join(workspace.name for workspace in workspaces)
            print(
                f"folderbridge-mcp {__version__}: stdio workspaces={len(workspaces)} ({names}) "
                f"mode={'read-only' if args.read_only else 'read/write'} tasks={args.allow_tasks} "
                f"capabilities={','.join(args.capabilities or []) or 'none'}",
                file=sys.stderr,
                flush=True,
            )
            # Phase-0 RuntimeHost/StdioSupervisor remains a candidate-only
            # acceptance seam until Gate 3 authorizes persistent side-effecting
            # Tunnel cutover. Production stdio must preserve the legacy runtime
            # contract; otherwise a candidate Operation Receipt can place the
            # whole live data plane into recovery-control-only mode after an
            # ordinary schema-v1 Extension call.
            runtime = ToolRuntime.from_roots(
                workspaces,
                read_only=args.read_only,
                allow_tasks=args.allow_tasks,
                capabilities=args.capabilities or [],
            )
            McpServer(runtime).serve()
            return 0
        workspace = canonical_workspace(args.workspace)
        if args.command == "init":
            return _init(workspace, force=args.force, trust=args.trust)
        if args.command == "approve":
            return _approve(workspace)
        if args.command == "node-task-add":
            return _node_task_add(workspace, args.name, args.script, args.timeout, approve=args.approve, update_timeout=args.update_timeout)
        if args.command == "doctor":
            return _doctor(workspace)
    except ConfigError as exc:
        print(f"folderbridge-mcp: {exc}", file=sys.stderr)
        return 2
    return 2


def _shared_host(workspaces: tuple[Path, ...], args: argparse.Namespace) -> int:
    from .shared_host import SharedRuntimeHost
    from .shared_host_lease import SharedHostLease, SharedHostLeaseError

    try:
        # Hold the OS lease before opening listeners or replacing credentials.
        # Existing legacy stdio runtimes must be stopped during opt-in cutover.
        with SharedHostLease():
            runtime = ToolRuntime.from_roots(
                workspaces, read_only=args.read_only,
                allow_tasks=args.allow_tasks, capabilities=args.capabilities or [],
            )
            try:
                host = SharedRuntimeHost(runtime, openai_port=args.openai_port, gateway_port=args.gateway_port)
            except BaseException:
                runtime.close()
                raise
            try:
                host.start()
                host.write_credentials()
                print(
                    f"folderbridge-mcp {__version__}: shared host ready; "
                    f"workspaces={len(workspaces)}; loopback-only; "
                    "OpenAI attach and the authenticated gateway may connect. "
                    "Stop with Ctrl+C.",
                    file=sys.stderr, flush=True,
                )
                import threading
                stop = threading.Event()
                try:
                    while not stop.wait(1):
                        pass
                except KeyboardInterrupt:
                    pass
            finally:
                host.close()
    except (SharedHostLeaseError, OSError, ValueError) as exc:
        print(f"folderbridge-mcp: shared host could not start: {exc}", file=sys.stderr)
        return 2
    return 0


def _init(workspace: Path, *, force: bool, trust: bool) -> int:
    config = write_default_config(workspace, force=force)
    print(f"Created {config.path}")
    _print_tasks(config)
    if trust:
        path = approve_config(workspace, config)
        print(f"Approved this exact config on this machine: {path}")
    elif config.tasks:
        print(f"Tasks remain disabled until you inspect {CONFIG_NAME} and run: {_local_command('approve', workspace)}")
    print(f"MCP command: {_server_command(workspace, read_only=False, allow_tasks=False)}")
    return 0


def _node_task_add(workspace: Path, name: str, script: str, timeout: int, *, approve: bool, update_timeout: bool = False) -> int:
    from .node_task_registration import install_node_task, plan_node_task

    plan = plan_node_task(workspace, name, script, timeout, update_timeout=update_timeout)
    print(f"Local Node task: {plan.task.name}")
    print(f"Fixed argv: {' '.join(plan.task.argv)}")
    print(f"Timeout: {plan.task.timeout_seconds}s")
    print(f"Next config SHA-256: {plan.new_config_sha256}")
    print("Warning: approved tasks execute mutable repository code with your OS user permissions.")
    config = install_node_task(plan)
    if approve:
        trust = approve_config(workspace, config)
        print(f"EXPLICIT LOCAL APPROVAL: SHA-256 {config.sha256}; trust record: {trust}")
    else:
        print("NOT APPROVED: inspect config and invoke local 'approve --workspace ...' before execution.")
    print("For new task discovery, enable allow_tasks if necessary and reconnect the MCP session.")
    return 0


def _approve(workspace: Path) -> int:
    config = load_config(workspace, required=True)
    _print_tasks(config)
    path = approve_config(workspace, config)
    print(f"Approved SHA-256 {config.sha256}")
    print(f"Trust record: {path}")
    print("Warning: named tasks run repository code with your current OS user permissions.")
    return 0


def _doctor(workspace: Path) -> int:
    config = load_config(workspace)
    trusted = config_is_trusted(workspace, config)
    git = shutil.which("git")
    print(f"FolderBridge MCP {__version__}")
    print(f"Workspace: {workspace}")
    print(f"Python: {sys.executable} ({sys.version.split()[0]})")
    print(f"Git read-only views: {'ready' if git else 'unavailable'}")
    print(f"Config: {config.path if config.sha256 else 'not created (file tools still work)'}")
    print(f"Task config trusted: {'yes' if trusted else 'no'}")
    _print_tasks(config)
    print("Network listener: none")
    print("Telemetry: none")
    print("Arbitrary shell: none")
    print(f"Local MCP command: {_server_command(workspace, read_only=False, allow_tasks=False)}")
    print("For ChatGPT web, pass that command to OpenAI tunnel-client as --mcp-command.")
    if config.tasks and trusted:
        print(f"Task-enabled command: {_server_command(workspace, read_only=False, allow_tasks=True)}")
    return 0


def _client_config(
    workspaces: tuple[Path, ...],
    *,
    output_format: str,
    read_only: bool,
    allow_tasks: bool,
    capabilities: list[str],
) -> int:
    if allow_tasks:
        for workspace in workspaces:
            load_config(workspace, required=False)
    access_mode = "read_only" if read_only else "read_write"
    print(render_client_config(workspaces, access_mode, allow_tasks, output_format, capabilities))
    return 0


def _write_json_utf8(payload: object) -> None:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _print_tasks(config: object) -> None:
    tasks = getattr(config, "tasks", {})
    if not tasks:
        print("Approved task candidates: none (file-only workflow)")
        return
    print("Task candidates:")
    for task in tasks.values():
        print(f"  {task.name}: {_join_command(list(task.argv))}  [timeout {task.timeout_seconds}s]")


def _launcher() -> Path:
    return Path(__file__).resolve().parents[1] / "folderbridge_launcher.py"


def _server_argv(workspace: Path, *, read_only: bool, allow_tasks: bool) -> tuple[str, list[str]]:
    if getattr(sys, "frozen", False):
        command = str(Path(sys.executable).resolve())
        args = ["serve", "--workspace", str(workspace)]
    else:
        command = sys.executable
        args = [str(_launcher()), "serve", "--workspace", str(workspace)]
    if read_only:
        args.append("--read-only")
    if allow_tasks:
        args.append("--allow-tasks")
    return command, args


def _server_command(workspace: Path, *, read_only: bool, allow_tasks: bool) -> str:
    command, args = _server_argv(workspace, read_only=read_only, allow_tasks=allow_tasks)
    return _join_command([command, *args])


def _local_command(command: str, workspace: Path) -> str:
    if getattr(sys, "frozen", False):
        argv = [str(Path(sys.executable).resolve()), command, "--workspace", str(workspace)]
    else:
        argv = [sys.executable, str(_launcher()), command, "--workspace", str(workspace)]
    return _join_command(argv)


def _join_command(argv: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


if __name__ == "__main__":
    raise SystemExit(main())
