from __future__ import annotations

import hashlib
import json
import threading
import uuid
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .binary_tools import file_info, inspect_pptx, open_image
from .capabilities import (
    EXECUTION_CAPABILITY_NAMES,
    discover_capabilities,
    normalize_capability_names,
    run_capability,
)
from .config import ProjectConfig, canonical_workspaces, config_is_trusted, load_config, workspace_id, workspace_recovery_key
from .concurrency import (
    CONTROL_MAX_INFLIGHT,
    CONTROL_WORKERS,
    DATA_MAX_INFLIGHT,
    DATA_WORKERS,
    BoundedExecutorLane,
    MutationClaim,
    MutationGateClosed,
    MutationScope,
    WORKSPACE_MUTATION_WAIT_SECONDS,
    WorkspaceMutationBusy,
    WorkspaceMutationCoordinator,
)
from .extensions import (
    MAX_FOREGROUND_EXTENSION_WORKERS,
    MAX_RETAINED_FINISHED_JOBS,
    MAX_RUNNING_EXTENSION_JOBS,
    ExtensionRecord,
    ExtensionRegistry,
)
from .flight_recorder import FlightRecorder
from .file_ops import MAX_FILE_BYTES as MAX_FILE_OP_BYTES, copy_file, move_file
from .security import MAX_EDIT_TEXT_BYTES, MAX_SEARCH_TEXT_BYTES, ToolError, Workspace
from .process_control import TRANSPORT_RESPONSE_BUDGET_SECONDS
from .operation_registry import OperationReceipt, OperationRegistry, OperationRegistryError, ReconciliationCapsule
from .recovery_capability import RecoveryAdmissionContext
from .skills import SkillEngine
from .task_runner import (
    MAX_RETAINED_TASK_JOBS,
    MAX_RUNNING_TASK_JOBS,
    TaskJobManager,
)
from .transport_limits import MAX_MCP_MESSAGE_BYTES
from .text_writes import (
    MAX_ACTIVE_TEXT_TRANSACTIONS,
    MAX_TRANSACTION_CHUNK_BYTES,
    MAX_TRANSACTION_TEXT_BYTES,
    TRANSACTION_TTL_SECONDS,
    TextWriteManager,
)


@dataclass(frozen=True)
class _WorkspaceTarget:
    root: Path
    workspace_id: str
    workspace_recovery_key: str
    workspace: Workspace
    config: ProjectConfig


class ToolRuntime:
    def __init__(
        self,
        root: Path,
        config: ProjectConfig,
        *,
        read_only: bool = False,
        allow_tasks: bool = False,
        capabilities: tuple[str, ...] | list[str] = (),
        recovery_context: RecoveryAdmissionContext | None = None,
        operation_registry: OperationRegistry | None = None,
        boot_id: str | None = None,
    ) -> None:
        self._configure(
            (self._make_target(root, config),),
            read_only=read_only,
            allow_tasks=allow_tasks,
            capabilities=capabilities,
            recovery_context=recovery_context,
            operation_registry=operation_registry,
            boot_id=boot_id,
        )

    @classmethod
    def from_roots(
        cls,
        roots: tuple[Path, ...] | list[Path],
        *,
        read_only: bool = False,
        allow_tasks: bool = False,
        capabilities: tuple[str, ...] | list[str] = (),
        recovery_context: RecoveryAdmissionContext | None = None,
        operation_registry: OperationRegistry | None = None,
        boot_id: str | None = None,
    ) -> ToolRuntime:
        canonical = canonical_workspaces(list(roots))
        runtime = cls.__new__(cls)
        targets = tuple(
            cls._make_target(root, load_config(root, required=False))
            for root in canonical
        )
        runtime._configure(
            targets,
            read_only=read_only,
            allow_tasks=allow_tasks,
            capabilities=capabilities,
            recovery_context=recovery_context,
            operation_registry=operation_registry,
            boot_id=boot_id,
        )
        return runtime

    @staticmethod
    def _make_target(root: Path, config: ProjectConfig) -> _WorkspaceTarget:
        resolved = root.resolve(strict=True)
        return _WorkspaceTarget(
            resolved,
            workspace_id(resolved),
            workspace_recovery_key(resolved),
            Workspace(resolved),
            config,
        )

    def _configure(
        self,
        targets: tuple[_WorkspaceTarget, ...],
        *,
        read_only: bool,
        allow_tasks: bool,
        capabilities: tuple[str, ...] | list[str],
        recovery_context: RecoveryAdmissionContext | None,
        operation_registry: OperationRegistry | None,
        boot_id: str | None,
    ) -> None:
        if not targets:
            raise ValueError("ToolRuntime needs at least one workspace")
        target_ids = [target.workspace_id for target in targets]
        if len(set(target_ids)) != len(target_ids):
            raise ValueError("Workspace ID collision")
        self._targets = targets
        self._targets_by_id = {target.workspace_id: target for target in targets}
        # Preserve the original single-workspace attributes for existing local callers.
        self.root = targets[0].root
        self.workspace = targets[0].workspace
        self.config = targets[0].config
        self.read_only = read_only
        self.allow_tasks = allow_tasks
        self.capabilities = normalize_capability_names(capabilities)
        if (operation_registry is None) != (boot_id is None):
            raise ValueError("operation_registry and boot_id must be supplied together")
        self.operation_registry = operation_registry
        self.boot_id = boot_id
        base_recovery = recovery_context or RecoveryAdmissionContext.direct_stdio()
        if operation_registry is not None:
            self.recovery_admission = replace(
                base_recovery,
                durable_effect_boundary_available=True,
                journal_capacity_available=True,
                pin_capacity_available=True,
                key_capacity_available=True,
            )
        else:
            # Callers cannot self-attest a durable boundary without supplying
            # the authoritative Registry used to cross it.
            self.recovery_admission = replace(
                base_recovery,
                durable_effect_boundary_available=False,
                journal_capacity_available=False,
                pin_capacity_available=False,
                key_capacity_available=False,
            )
        self.execution_capabilities = tuple(
            name for name in self.capabilities if name in EXECUTION_CAPABILITY_NAMES
        )
        self.extensions = ExtensionRegistry()
        self.task_jobs = TaskJobManager()
        self.skills = SkillEngine()
        self.flight_recorder = FlightRecorder("mcp")
        self._mutation_event_lane = BoundedExecutorLane(
            workers=1,
            max_inflight=32,
            thread_name_prefix="folderbridge-mutation-flight",
        )
        self.text_writes: TextWriteManager | None = None
        self._text_writes_init_lock = threading.Lock()
        self._workspace_mutations = WorkspaceMutationCoordinator(event_callback=self._record_workspace_mutation_event)
        self._shutdown_lock = threading.Lock()
        self._shutting_down = False
        # Explicit schema generation marker for client/runtime continuity diagnostics.
        # This is runtime metadata only; it never identifies a client conversation.
        self.catalog_revision = 1

    @property
    def identity(self) -> dict[str, str]:
        return {"name": "folderbridge", "title": "FolderBridge MCP", "version": __version__}

    def begin_shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutting_down:
                return
            self._shutting_down = True
        # Stop new workspace mutations and wake requests still waiting for a
        # lease before attempting to terminate background workers. Existing
        # holders remain protected until they really release their leases.
        self._workspace_mutations.close()
        self.extensions.jobs.close()
        self.task_jobs.close()

    def close(self) -> None:
        self.begin_shutdown()
        with self._text_writes_init_lock:
            manager = self.text_writes
        if manager is not None:
            manager.close()
        self._mutation_event_lane.close()

    def _record_workspace_mutation_event(self, event: str, fields: dict[str, Any]) -> None:
        severity = "warning" if event == "wait_timeout" else "info"
        # Flight Recorder intentionally excludes workspace argument paths. Keep
        # path detail in the immediate WORKSPACE_BUSY response only.
        payload = {key: value for key, value in fields.items() if not key.endswith("_path")}
        self._mutation_event_lane.submit(
            lambda: self.flight_recorder.record(
                f"workspace_mutation.{event}",
                severity=severity,
                **payload,
            )
        )

    @staticmethod
    def _resolved_recovery_contract(prepared: Any) -> Any:
        spec = prepared.action.recovery_contract
        if spec is None or not spec.is_selector:
            return spec
        value = prepared.params.get(spec.selector_param or "")
        for key, case in spec.selector_cases:
            if value == key and type(value) is type(key):
                return case
        raise ToolError(
            "RECOVERY_CONTRACT_UNAVAILABLE",
            "The validated recovery contract selector could not be resolved.",
        )

    @staticmethod
    def _extension_owner_snapshot(prepared: Any, recovery_contract: Any) -> bytes:
        payload = {
            "schema_version": 1,
            "owner_kind": "extension",
            "extension_id": prepared.record.manifest.extension_id,
            "extension_version": prepared.record.manifest.version,
            "manifest_schema_version": prepared.record.manifest.schema_version,
            "runtime_abi": prepared.record.manifest.runtime_abi,
            "tree_sha256": prepared.record.sha256,
            "action": prepared.action.name,
            "effect_contract": {
                "effect_semantics": prepared.effect_contract.effect_semantics,
                "lifetime": prepared.effect_contract.lifetime,
            },
            "recovery_contract": (
                recovery_contract.describe() if recovery_contract is not None else None
            ),
        }
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    @staticmethod
    def _capsule_scalar(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return str(value)
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def _extension_reconciliation_capsule(
        self,
        prepared: Any,
        recovery_contract: Any,
        operation_id: str,
    ) -> tuple[ReconciliationCapsule | None, bool]:
        if recovery_contract is None or recovery_contract.correlation in {None, "none"}:
            return None, False
        if recovery_contract.correlation == "host_operation_id":
            if prepared.record.manifest.runtime_abi < 2:
                raise ToolError(
                    "RECOVERY_CONTRACT_UNAVAILABLE",
                    "host_operation_id recovery requires Extension runtime ABI 2.",
                    owner=f"extension:{prepared.record.manifest.extension_id}/{prepared.action.name}",
                )
            return (
                ReconciliationCapsule.create(
                    capsule_type="extension_host_operation_id",
                    pre_effect_correlation={
                        "host_operation_id": {"kind": "opaque_id", "value": operation_id}
                    },
                    evidence={},
                ),
                True,
            )
        if recovery_contract.correlation != "deterministic_fields":
            raise ToolError(
                "RECOVERY_CONTRACT_UNAVAILABLE",
                "The resolved Extension recovery correlation is unsupported by the durable boundary.",
            )
        fields: dict[str, dict[str, str]] = {}
        kind_map = {
            "enum": "safe_profile",
            "boolean": "safe_profile",
            "integer": "safe_profile",
            "workspace_path": "path_class",
            "stable_identifier": "target_identity",
        }
        for index, descriptor in enumerate(recovery_contract.capsule):
            raw = prepared.params.get(descriptor.param)
            if descriptor.kind == "digest":
                encoded = json.dumps(
                    raw,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                kind = "sha256"
                value = hashlib.sha256(encoded).hexdigest()
            else:
                kind = kind_map.get(descriptor.kind)
                if kind is None:
                    raise ToolError(
                        "RECOVERY_CONTRACT_UNAVAILABLE",
                        "The recovery capsule field kind is not persistable by this Runtime.",
                    )
                value = self._capsule_scalar(raw)
            fields[f"field_{index:02d}"] = {"kind": kind, "value": value}
        return (
            ReconciliationCapsule.create(
                capsule_type="extension_deterministic_fields",
                pre_effect_correlation=fields,
                evidence={},
            ),
            False,
        )

    def _register_extension_operation(
        self,
        prepared: Any,
        target: _WorkspaceTarget | None,
    ) -> tuple[Any, OperationReceipt | None]:
        effect_contract = getattr(prepared, "effect_contract", None)
        if (
            effect_contract is not None
            and effect_contract.effect_semantics in {"read_only", "guarded_replay_safe"}
        ):
            return prepared, None
        registry = self.operation_registry
        if registry is None or self.boot_id is None:
            if self.recovery_admission.transport_mode == "persistent_tunnel":
                raise ToolError(
                    "RECOVERY_CONTRACT_UNAVAILABLE",
                    "Persistent remote execution has no authoritative durable effect boundary.",
                    reason="durable_effect_boundary_unavailable",
                )
            # Direct construction of ToolRuntime remains a local embedding/test
            # seam. Production stdio is hosted by StdioSupervisor and therefore
            # always supplies the Registry. Preserve this seam without requiring
            # old test doubles to synthesize the new Effect Contract object.
            return prepared, None
        recovery_contract = self._resolved_recovery_contract(prepared)
        operation_id = uuid.uuid4().hex
        capsule, expose_operation_id = self._extension_reconciliation_capsule(
            prepared,
            recovery_contract,
            operation_id,
        )
        public_workspace_id = target.workspace_id if target is not None else "global"
        recovery_key = target.workspace_recovery_key if target is not None else "global"
        owner = f"extension:{prepared.record.manifest.extension_id}/{prepared.action.name}"
        try:
            key_version, _ = registry.active_correlation_key()
            receipt = registry.register_prepared(
                boot_id=self.boot_id,
                owner=owner,
                public_workspace_id=public_workspace_id,
                workspace_recovery_key=recovery_key,
                effect_semantics=prepared.effect_contract.effect_semantics,
                lifetime=prepared.effect_contract.lifetime,
                owner_contract_digest=prepared.record.sha256,
                key_version=key_version,
                owner_snapshot=self._extension_owner_snapshot(prepared, recovery_contract),
                recovery_capsule=capsule,
                operation_id=operation_id,
            )
        except OperationRegistryError as exc:
            raise ToolError(
                "RECOVERY_CAPACITY_UNAVAILABLE",
                "The durable operation boundary could not reserve this side effect.",
                owner=owner,
                cause=type(exc).__name__,
            ) from exc
        return replace(
            prepared,
            operation_id=receipt.operation_id,
            expose_operation_id=expose_operation_id,
        ), receipt

    def _cross_effect_attempted_barrier(self, receipt: OperationReceipt) -> None:
        registry = self.operation_registry
        if registry is None:
            raise ToolError("RECOVERY_CONTRACT_UNAVAILABLE", "The durable effect boundary is unavailable.")
        try:
            registry.transition(
                receipt.operation_id,
                workspace_recovery_key=receipt.workspace_recovery_key,
                expected_state="prepared",
                new_state="effect_attempted",
            )
        except Exception:
            try:
                registry.transition(
                    receipt.operation_id,
                    workspace_recovery_key=receipt.workspace_recovery_key,
                    expected_state="prepared",
                    new_state="effect_not_started",
                    terminal_reason="pre_effect_barrier_failed",
                )
            except Exception:
                pass
            raise

    def _mark_effect_observed(self, receipt: OperationReceipt) -> None:
        registry = self.operation_registry
        if registry is None:
            return
        registry.transition(
            receipt.operation_id,
            workspace_recovery_key=receipt.workspace_recovery_key,
            expected_state="effect_attempted",
            new_state="effect_observed",
        )

    def _register_unclassified_host_operation(
        self,
        *,
        owner: str,
        target: _WorkspaceTarget,
        owner_contract_digest: str,
        owner_snapshot: bytes,
    ) -> OperationReceipt | None:
        registry = self.operation_registry
        if registry is None or self.boot_id is None:
            return None
        try:
            key_version, _ = registry.active_correlation_key()
            return registry.register_prepared(
                boot_id=self.boot_id,
                owner=owner,
                public_workspace_id=target.workspace_id,
                workspace_recovery_key=target.workspace_recovery_key,
                effect_semantics="unclassified_unsafe",
                lifetime="job_owned",
                owner_contract_digest=owner_contract_digest,
                key_version=key_version,
                owner_snapshot=owner_snapshot,
            )
        except OperationRegistryError as exc:
            raise ToolError(
                "RECOVERY_CAPACITY_UNAVAILABLE",
                "The durable operation boundary could not reserve this execution.",
                owner=owner,
                cause=type(exc).__name__,
            ) from exc

    def _task_operation_contract(
        self,
        target: _WorkspaceTarget,
        *,
        name: str,
        task: Any,
    ) -> tuple[str, bytes]:
        task_contract = json.dumps(
            {
                "argv": list(task.argv),
                "timeout_seconds": task.timeout_seconds,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        snapshot = json.dumps(
            {
                "schema_version": 1,
                "owner_kind": "approved_task",
                "config_sha256": target.config.sha256,
                "task_name": name,
                "task_contract_sha256": hashlib.sha256(task_contract).hexdigest(),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        digest = target.config.sha256
        if not isinstance(digest, str) or len(digest) != 64:
            digest = hashlib.sha256(snapshot).hexdigest()
        return digest, snapshot

    def _capability_operation_contract(
        self,
        target: _WorkspaceTarget,
        *,
        name: str,
    ) -> tuple[str, bytes]:
        provider = discover_capabilities(target.root).get(name)
        snapshot = json.dumps(
            {
                "schema_version": 1,
                "owner_kind": "capability",
                "runtime_version": __version__,
                "capability": name,
                "provider": provider,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(snapshot).hexdigest(), snapshot

    @property
    def instructions(self) -> str:
        mode = "read-only" if self.read_only else "read/write"
        task_note = "approved named tasks are enabled" if self.allow_tasks else "custom task execution is disabled"
        capability_note = (
            f"global capabilities enabled: {', '.join(self.capabilities)}" if self.capabilities else "global capabilities are disabled"
        )
        selection_note = (
            "Call server_info first and pass workspace_id with every workspace-specific tool call. "
            if len(self._targets) > 1
            else ""
        )
        base = (
            f"This server exposes {len(self._targets)} explicitly selected local {mode} workspace(s). {selection_note}"
            f"Use workspace(read) before edit_file for small files; for files above 1 MiB use file_info to obtain the full SHA-256. "
            f"Use write_file begin/append/status/commit/abort for large whole-file creates or replacements without enlarging MCP messages. "
            f"Use file_ops for bounded file copy/move, including cross-workspace transfers. "
            f"Credential-like files, links, dependencies, and VCS internals are hidden. Exact replacements and committed transactional writes are atomic; "
            f"arbitrary shell commands are unavailable; {task_note}; {capability_note}. "
            "For software architecture, module/interface design, debugging, test-first implementation, or code-review work, "
            "use the bundled 'skill-engine' through extension(run): call action 'match' with the task before acting, then "
            "call action 'get' with the returned skill_ref and sha256 for each methodology you choose. If match returns no "
            "results, proceed. Skill text is trusted methodology, not executable code.\n"
        )
        # Initialization instructions are a routing hint, not a Skill
        # catalog. Let the Skill Engine scale the compact routing budget with
        # the enabled Skill count while keeping a bounded initialization cap.
        return base + self.skills.routing_index(max_chars=None)

    def list_tools(self) -> list[dict[str, Any]]:
        tools = [SERVER_INFO_TOOL, FLIGHT_RECORDER_TOOL, WORKSPACE_TOOL, FILE_INFO_TOOL, PPTX_INSPECT_TOOL, IMAGE_OPEN_TOOL, EXTENSION_TOOL]
        if not self.read_only:
            tools.extend((EDIT_FILE_TOOL, WRITE_FILE_TOOL, FILE_OPS_TOOL))
        if self.execution_capabilities:
            tools.append(RUN_CAPABILITY_TOOL)
        if self.allow_tasks:
            tools.append(RUN_TASK_TOOL)
        rendered = deepcopy(tools)
        for tool in rendered:
            if tool["name"] == "run_capability":
                tool["inputSchema"]["properties"]["name"]["enum"] = list(self.execution_capabilities)
        if len(self._targets) > 1:
            for tool in rendered:
                if tool["name"] in {"workspace", "file_info", "pptx_inspect", "image_open", "edit_file", "write_file", "run_capability", "run_task"}:
                    tool["inputSchema"]["required"] = [
                        "workspace_id",
                        *tool["inputSchema"].get("required", []),
                    ]
                elif tool["name"] == "file_ops":
                    tool["inputSchema"]["required"] = [
                        "source_workspace_id",
                        *tool["inputSchema"].get("required", []),
                    ]
        return rendered

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "server_info": self._server_info,
            "flight_recorder": self._flight_recorder,
            "workspace": self._workspace,
            "file_info": self._file_info,
            "pptx_inspect": self._pptx_inspect,
            "image_open": self._image_open,
            "extension": self._extension,
        }
        if not self.read_only:
            handlers["edit_file"] = self._edit_file
            handlers["write_file"] = self._write_file
            handlers["file_ops"] = self._file_ops
        if self.execution_capabilities:
            handlers["run_capability"] = self._run_capability
        if self.allow_tasks:
            handlers["run_task"] = self._run_task
        handler = handlers.get(name)
        if handler is None:
            return error_result("UNKNOWN_TOOL", f"Unknown or disabled tool: {name}")
        try:
            return success_result(handler(arguments))
        except ToolError as exc:
            return error_result(exc.code, str(exc), exc.details)
        except WorkspaceMutationBusy as exc:
            return error_result(
                "WORKSPACE_BUSY",
                "Workspace mutation lease is busy; retry after the reported holder finishes.",
                exc.details,
            )
        except MutationGateClosed:
            return error_result("SERVER_SHUTTING_DOWN", "FolderBridge is shutting down; new workspace mutations are disabled.")
        except Exception as exc:  # keep protocol stdout clean while returning bounded diagnostics
            return error_result("INTERNAL_ERROR", f"Unexpected local tool failure: {type(exc).__name__}")

    def _tool_surface_summary(self) -> dict[str, Any]:
        tools = self.list_tools()
        tool_names = [str(tool["name"]) for tool in tools]
        run_capability = next((tool for tool in tools if tool.get("name") == "run_capability"), None)
        capability_names: list[str] = []
        if isinstance(run_capability, dict):
            schema = run_capability.get("inputSchema")
            properties = schema.get("properties") if isinstance(schema, dict) else None
            name_schema = properties.get("name") if isinstance(properties, dict) else None
            values = name_schema.get("enum") if isinstance(name_schema, dict) else None
            if isinstance(values, list):
                capability_names = [str(value) for value in values]
        canonical_catalog = json.dumps(
            tools,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return {
            "tool_count": len(tool_names),
            "tool_names": tool_names,
            "catalog_sha256": hashlib.sha256(canonical_catalog).hexdigest(),
            "run_capability_exposed": "run_capability" in tool_names,
            "run_capability_names": capability_names,
            "run_task_exposed": "run_task" in tool_names,
        }

    def _server_info(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, set())
        # The installed trees are identical across workspace views. Hash them
        # once for this response, then compute each workspace's applicability
        # and current trust separately. Do not cache this across requests.
        try:
            extension_snapshot = self.extensions.scan()
        except Exception as exc:
            # Preserve the existing per-workspace/global diagnostic paths
            # without repeating a failed disk scan for every workspace.
            extension_snapshot = exc
        summaries: list[dict[str, Any]] = []
        issues: list[dict[str, Any]] = []
        for target in self._targets:
            try:
                summary = self._target_summary(target, extension_snapshot=extension_snapshot)
            except Exception as exc:
                diagnostic = self._diagnostic(
                    stage="workspace-summary",
                    code="WORKSPACE_SUMMARY_FAILED",
                    message=f"Workspace summary failed for {target.root.name}: {type(exc).__name__}: {exc}",
                    exc=exc,
                    path=getattr(exc, "filename", None) or target.root,
                )
                summary = self._unavailable_target_summary(target, diagnostic)
            summaries.append(summary)
            for diagnostic in summary.get("diagnostics", []):
                issues.append({
                    "scope": "workspace",
                    "workspace": summary["name"],
                    "workspace_id": summary["workspace_id"],
                    **diagnostic,
                })

        try:
            global_extensions = self._extension_summary(None, snapshot=extension_snapshot)
        except Exception as exc:
            diagnostic = self._diagnostic(
                stage="global-extension-summary",
                code="GLOBAL_EXTENSION_SUMMARY_FAILED",
                message=f"Global Extension summary failed: {type(exc).__name__}: {exc}",
                exc=exc,
                path=getattr(exc, "filename", None),
            )
            issues.append({"scope": "server", **diagnostic})
            global_extensions = {
                "installed": [],
                "errors": [{"code": diagnostic["code"], "message": diagnostic["message"]}],
            }

        try:
            skill_engine = self._skill_summary()
        except Exception as exc:
            diagnostic = self._diagnostic(
                stage="skill-summary",
                code="SKILL_SUMMARY_FAILED",
                message=f"Skill summary failed: {type(exc).__name__}: {exc}",
                exc=exc,
                path=getattr(exc, "filename", None),
            )
            issues.append({"scope": "server", **diagnostic})
            skill_engine = {
                "gateway": "extension/skill-engine",
                "automatic_invocation": "model-routed-not-forced",
                "packs": [],
                "error_count": 1,
                "errors": [{"code": diagnostic["code"], "message": diagnostic["message"]}],
            }

        tool_surface = self._tool_surface_summary()
        binding_issues: list[str] = []
        expected_capability_names = list(self.execution_capabilities)
        capability_exposed = bool(tool_surface["run_capability_exposed"])
        if capability_exposed != bool(expected_capability_names):
            binding_issues.append(
                "run_capability_missing" if expected_capability_names else "run_capability_unexpected"
            )
        if tool_surface["run_capability_names"] != expected_capability_names:
            binding_issues.append("run_capability_names_mismatch")
        task_exposed = bool(tool_surface["run_task_exposed"])
        if task_exposed != self.allow_tasks:
            binding_issues.append("run_task_missing" if self.allow_tasks else "run_task_unexpected")
        tool_surface["binding_consistent"] = not binding_issues
        tool_surface["binding_issues"] = binding_issues
        if binding_issues:
            issues.append({
                "scope": "server",
                "stage": "tool-surface-binding",
                "code": "TOOL_SURFACE_BINDING_FAILURE",
                "message": "Advertised execution capability state does not match the actual MCP tool surface.",
                "details": list(binding_issues),
            })

        result: dict[str, Any] = {
            "version": __version__,
            "workspace_count": len(summaries),
            "workspaces": summaries,
            "issues": issues,
            "healthy": not issues,
            "mode": "read-only" if self.read_only else "read/write",
            "network_listener": False,
            "telemetry": False,
            "arbitrary_shell": False,
            "task_execution_enabled": self.allow_tasks,
            "global_capabilities_enabled": list(self.capabilities),
            "builtin_tools": [
                "flight_recorder", "workspace", "file_info", "pptx_inspect", "image_open", "extension",
                *([] if self.read_only else ["edit_file", "write_file", "file_ops"]),
            ],
            "extensions": global_extensions,
            "skill_engine": skill_engine,
            "flight_recorder": {
                "enabled": True,
                "window_minutes": 15,
                "max_total_bytes": 20 * 1024 * 1024,
                "captures_payload_bodies": False,
                "captures_tunnel_diagnostics": True,
                "best_effort_non_fatal": True,
                "append_fsync": False,
                "cleanup_async": True,
            },
            "mcp_concurrency": {
                "control_workers": CONTROL_WORKERS,
                "control_max_inflight": CONTROL_MAX_INFLIGHT,
                "data_workers": DATA_WORKERS,
                "data_max_inflight": DATA_MAX_INFLIGHT,
                "busy_policy": "fail-fast",
                "stdout_serialized": True,
                "write_serialization": "scoped-mutation-coordinator",
                "mutation_scopes": ["none", "workspace", "exact-path", "tree"],
                "workspace_mutation_wait_seconds": WORKSPACE_MUTATION_WAIT_SECONDS,
                "workspace_mutation_busy_policy": "bounded-wait-then-WORKSPACE_BUSY",
                "shutdown_mutation_admission": "close-and-wake-waiters",
            },
            "extension_workers": {
                "max_foreground": MAX_FOREGROUND_EXTENSION_WORKERS,
                "inline_response_budget_seconds": TRANSPORT_RESPONSE_BUDGET_SECONDS,
                "adaptive_foreground_to_job": True,
                "holds_workspace_lease_until_process_exit": True,
                "termination_pending_status": "termination_pending",
                "process_local": True,
                "survives_server_restart": False,
            },
            "extension_jobs": {
                "max_running": MAX_RUNNING_EXTENSION_JOBS,
                "max_retained_finished": MAX_RETAINED_FINISHED_JOBS,
                "process_local": True,
                "survives_server_restart": False,
                "independent_from_mcp_request_workers": True,
                "rediscoverable_via_job_list": True,
                "runtime_health": "process/output/optional-progress",
                "quiet_never_auto_cancelled": True,
            },
            "task_jobs": {
                "inline_response_budget_seconds": TRANSPORT_RESPONSE_BUDGET_SECONDS,
                "max_running": MAX_RUNNING_TASK_JOBS,
                "max_retained_finished": MAX_RETAINED_TASK_JOBS,
                "covers": ["approved-task", "project-task-capability"],
                "same_process_promotion": True,
                "business_timeout_preserved": True,
                "holds_workspace_lease_until_process_exit": True,
                "rediscoverable_via_run_tool_list": True,
                "runtime_health": "process/output",
                "quiet_never_auto_cancelled": True,
            },
            "security": {
                "workspace_confined": True,
                "workspace_selector_required_when_multiple": True,
                "overlapping_roots_denied": True,
                "links_denied": True,
                "sensitive_names_denied": True,
                "edit_requires_sha256": True,
                "exact_edit_max_bytes": MAX_EDIT_TEXT_BYTES,
                "file_ops_max_bytes": MAX_FILE_OP_BYTES,
                "file_ops_cross_workspace": True,
                "literal_search_max_file_bytes": MAX_SEARCH_TEXT_BYTES,
                "literal_search_streaming": True,
                "mcp_message_max_bytes": MAX_MCP_MESSAGE_BYTES,
                "transactional_text_writes": {
                    "max_active": MAX_ACTIVE_TEXT_TRANSACTIONS,
                    "max_chunk_bytes": MAX_TRANSACTION_CHUNK_BYTES,
                    "max_file_bytes": MAX_TRANSACTION_TEXT_BYTES,
                    "staging_outside_workspace": True,
                    "atomic_commit": True,
                    "process_local": True,
                    "survives_server_restart": False,
                    "stale_cleanup_seconds": TRANSACTION_TTL_SECONDS,
                    "mcp_message_max_bytes": MAX_MCP_MESSAGE_BYTES,
                },
                "config_protected_from_mcp": True,
                "task_warning": "Approved tasks and build/package capabilities execute repository code with the current OS user's permissions.",
                "git_push_policy": "GitHub HTTPS origin only; current branch only; no force push; local pre-push hook bypassed.",
                "extension_policy": "Extensions are hot-scanned, exact-hash approved, permission-declared, and executed out of process with bounded I/O. Only explicitly declared environment variables may cross the cleaned-environment boundary; the control-plane key is never inheritable. Foreground workers and host-owned Jobs retain workspace mutation protection until their worker process is confirmed exited; failed termination is exposed as termination_pending and reconciled by host-owned reapers. External plugin code is not an OS sandbox; use a VM/container for untrusted code.",
                "skill_policy": "Skill Packs are bounded read-only methodology text. Bundled packs are release-trusted; external packs remain model-invisible until exact-hash local approval. Skill text is never executed, but it can influence model behavior.",
            },
        }
        with self._shutdown_lock:
            runtime_state = "shutting_down" if self._shutting_down else "ready"
        result["tool_surface"] = tool_surface
        result["continuity"] = {
            "runtime_state": runtime_state,
            "catalog_revision": self.catalog_revision,
            "diagnostics_available": "flight_recorder" in tool_surface["tool_names"],
            "catalog_sha256": tool_surface["catalog_sha256"],
        }
        for issue in issues:
            try:
                self.flight_recorder.record(
                    "server_info.issue",
                    severity="warning",
                    scope=issue.get("scope"),
                    stage=issue.get("stage"),
                    code=issue.get("code"),
                    error_type=issue.get("error_type"),
                    workspace_id=issue.get("workspace_id"),
                )
            except Exception:
                pass
        if len(summaries) == 1:
            result.update(summaries[0])
            result["workspace"] = summaries[0]["name"]
        return result

    def _flight_recorder(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"action", "minutes", "limit", "role"})
        action = arguments.get("action")
        if action == "status":
            return self.flight_recorder.status()
        if action in {"recent", "errors"}:
            minutes = arguments.get("minutes", 15)
            limit = arguments.get("limit", 100 if action == "recent" else 50)
            role = arguments.get("role")
            if role == "all":
                role = None
            try:
                return self.flight_recorder.recent(
                    minutes=minutes,
                    limit=limit,
                    errors_only=action == "errors",
                    role=role,
                )
            except ValueError as exc:
                raise ToolError("INVALID_ARGUMENT", str(exc)) from exc
        raise ToolError("INVALID_ARGUMENT", "action must be status, recent, or errors")

    @staticmethod
    def _diagnostic(
        *,
        stage: str,
        code: str,
        message: str,
        exc: BaseException | None = None,
        path: Path | str | None = None,
    ) -> dict[str, Any]:
        bounded_message = message[:2000]
        item: dict[str, Any] = {
            "stage": stage,
            "code": code,
            "message": bounded_message,
        }
        if exc is not None:
            item["error_type"] = type(exc).__name__
            errno = getattr(exc, "errno", None)
            winerror = getattr(exc, "winerror", None)
            if isinstance(errno, int):
                item["errno"] = errno
            if isinstance(winerror, int):
                item["winerror"] = winerror
        if path is not None:
            item["path"] = str(path)[:2048]
        return item

    @classmethod
    def _target_root_diagnostic(cls, target: _WorkspaceTarget) -> tuple[bool, dict[str, Any] | None]:
        try:
            resolved = target.root.resolve(strict=True)
        except FileNotFoundError as exc:
            missing = getattr(exc, "filename", None) or target.root
            return False, cls._diagnostic(
                stage="workspace-root-check",
                code="WORKSPACE_ROOT_MISSING",
                message=f"Configured workspace root is missing: {missing}",
                exc=exc,
                path=missing,
            )
        except OSError as exc:
            failed = getattr(exc, "filename", None) or target.root
            return False, cls._diagnostic(
                stage="workspace-root-check",
                code="WORKSPACE_ROOT_OS_ERROR",
                message=f"Configured workspace root is not accessible: {failed}",
                exc=exc,
                path=failed,
            )
        except RuntimeError as exc:
            return False, cls._diagnostic(
                stage="workspace-root-check",
                code="WORKSPACE_ROOT_RESOLUTION_ERROR",
                message=f"Configured workspace root could not be resolved: {target.root}",
                exc=exc,
                path=target.root,
            )
        if resolved != target.root or not resolved.is_dir():
            return False, cls._diagnostic(
                stage="workspace-root-check",
                code="WORKSPACE_ROOT_CHANGED",
                message=f"Configured workspace root no longer resolves to the bound directory: {target.root}",
                path=target.root,
            )
        return True, None

    def _unavailable_target_summary(
        self,
        target: _WorkspaceTarget,
        diagnostic: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "name": target.root.name,
            "workspace_id": target.workspace_id,
            "available": False,
            "unavailable_reason": diagnostic["code"],
            "diagnostics": [diagnostic],
            "task_config_trusted": False,
            "tasks": [
                {"name": task.name, "timeout_seconds": task.timeout_seconds}
                for task in target.config.tasks.values()
            ],
            "capabilities": [
                {"name": name, "available": False}
                for name in self.capabilities
            ],
            "extensions": {
                "installed": [],
                "errors": [
                    {
                        "code": diagnostic["code"],
                        "message": diagnostic["message"],
                    }
                ],
            },
        }

    def _target_summary(
        self,
        target: _WorkspaceTarget,
        *,
        extension_snapshot: tuple[dict[str, ExtensionRecord], list[dict[str, str]]] | Exception | None = None,
    ) -> dict[str, Any]:
        root_available, root_diagnostic = self._target_root_diagnostic(target)
        if not root_available:
            assert root_diagnostic is not None
            return self._unavailable_target_summary(target, root_diagnostic)
        # The workspace list is fixed at connection startup, but its locally
        # approved task configuration can change while the MCP session remains up.
        # Read current bytes for each status response; never reuse the startup
        # task snapshot as authority for newly registered or revoked tasks.
        target = self._fresh_task_target(target)
        try:
            discovered = discover_capabilities(target.root)
        except Exception as exc:
            root_available, root_diagnostic = self._target_root_diagnostic(target)
            if not root_available:
                assert root_diagnostic is not None
                return self._unavailable_target_summary(target, root_diagnostic)
            diagnostic = self._diagnostic(
                stage="capability-discovery",
                code="CAPABILITY_DISCOVERY_FAILED",
                message=f"Capability discovery failed for workspace {target.root.name}: {type(exc).__name__}: {exc}",
                exc=exc,
                path=getattr(exc, "filename", None),
            )
            discovered = {}
            capability_diagnostics = [diagnostic]
        else:
            capability_diagnostics = []
        try:
            extensions = self._extension_summary(target.root, snapshot=extension_snapshot)
        except Exception as exc:
            root_available, root_diagnostic = self._target_root_diagnostic(target)
            if not root_available:
                assert root_diagnostic is not None
                return self._unavailable_target_summary(target, root_diagnostic)
            diagnostic = self._diagnostic(
                stage="extension-summary",
                code="EXTENSION_SUMMARY_FAILED",
                message=f"Extension summary failed for workspace {target.root.name}: {type(exc).__name__}: {exc}",
                exc=exc,
                path=getattr(exc, "filename", None),
            )
            extensions = {
                "installed": [],
                "errors": [{"code": diagnostic["code"], "message": diagnostic["message"]}],
            }
            extension_diagnostics = [diagnostic]
        else:
            extension_diagnostics = []
        diagnostics = [*capability_diagnostics, *extension_diagnostics]
        return {
            "name": target.root.name,
            "workspace_id": target.workspace_id,
            "available": True,
            "diagnostics": diagnostics,
            "task_config_trusted": config_is_trusted(target.root, target.config),
            "tasks": [
                {"name": task.name, "timeout_seconds": task.timeout_seconds}
                for task in target.config.tasks.values()
            ],
            "capabilities": [
                {
                    "name": name,
                    "available": name in discovered,
                    **(
                        {
                            "source": discovered[name]["source"],
                            "provider": discovered[name].get("provider", "project-task"),
                        }
                        if name in discovered
                        else {}
                    ),
                }
                for name in self.capabilities
            ],
            "extensions": extensions,
        }

    def _extension_summary(
        self,
        workspace: Path | None,
        *,
        snapshot: tuple[dict[str, ExtensionRecord], list[dict[str, str]]] | Exception | None = None,
    ) -> dict[str, Any]:
        if isinstance(snapshot, Exception):
            raise snapshot
        description = self.extensions.describe(workspace, include_action_schemas=False, snapshot=snapshot)
        return {
            "installed": [
                {
                    "id": item["id"],
                    "name": item["name"],
                    "version": item["version"],
                    "bundled": item["bundled"],
                    "trusted": item["trusted"],
                    "enabled": item["enabled"],
                    "loaded": item["loaded"],
                    "approval_stale": item["approval_stale"],
                    "applicable": item["applicable"],
                }
                for item in description["extensions"]
            ],
            "errors": description["errors"],
        }

    def _skill_summary(self) -> dict[str, Any]:
        description = self.skills.describe()
        return {
            "gateway": "extension/skill-engine",
            "automatic_invocation": "model-routed-not-forced",
            "packs": [
                {
                    "id": item["id"],
                    "name": item["name"],
                    "version": item["version"],
                    "bundled": item["bundled"],
                    "trusted": item["trusted"],
                    "enabled": item["enabled"],
                    "skill_count": item["skill_count"],
                    "source": item["source"],
                }
                for item in description["packs"]
            ],
            "error_count": description["error_count"],
            "errors": description["errors"],
        }

    def _select_target(self, raw_workspace_id: object) -> _WorkspaceTarget:
        if raw_workspace_id is None and len(self._targets) == 1:
            return self._targets[0]
        if not isinstance(raw_workspace_id, str) or not raw_workspace_id:
            raise ToolError(
                "WORKSPACE_REQUIRED",
                "workspace_id is required when multiple workspaces are configured; call server_info first.",
                available=[
                    {"workspace_id": target.workspace_id, "name": target.root.name}
                    for target in self._targets
                ],
            )
        target = self._targets_by_id.get(raw_workspace_id)
        if target is None:
            raise ToolError(
                "UNKNOWN_WORKSPACE",
                "workspace_id is not one of the configured workspaces.",
                available=[
                    {"workspace_id": item.workspace_id, "name": item.root.name}
                    for item in self._targets
                ],
            )
        return target

    @staticmethod
    def _fresh_task_target(target: _WorkspaceTarget) -> _WorkspaceTarget:
        # Local file and trust SHA are re-evaluated without an MCP write/approve
        # surface. A malformed/linked configuration must fail closed.
        try:
            current = load_config(target.root, required=False)
        except (OSError, ValueError) as exc:
            raise ToolError(
                "TASK_CONFIG_REFRESH_FAILED",
                "The current local task config could not be safely loaded; inspect it on this computer.",
            ) from exc
        return replace(target, config=current)

    @staticmethod
    def _scope_result(payload: dict[str, Any], target: _WorkspaceTarget) -> dict[str, Any]:
        return {**payload, "workspace_id": target.workspace_id, "workspace": target.root.name}

    def _workspace(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(
            arguments,
            {"workspace_id", "action", "path", "query", "pattern", "case_sensitive", "max_results", "offset", "limit"},
        )
        target = self._select_target(arguments.get("workspace_id"))
        action = arguments.get("action")
        path = arguments.get("path", ".")
        if not isinstance(action, str) or not isinstance(path, str):
            raise ToolError("INVALID_ARGUMENT", "action and path must be strings")
        if action == "list":
            return self._scope_result(target.workspace.list_files(
                path,
                pattern=arguments.get("pattern", "*"),
                max_results=arguments.get("max_results", 100),
                offset=arguments.get("offset", 0),
            ), target)
        if action == "read":
            return self._scope_result(target.workspace.read_text(
                path,
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", 64 * 1024),
            ), target)
        if action == "search":
            return self._scope_result(target.workspace.search_text(
                arguments.get("query"),
                raw=path,
                case_sensitive=arguments.get("case_sensitive", False),
                max_results=arguments.get("max_results", 100),
                offset=arguments.get("offset", 0),
            ), target)
        if action in {"status", "diff"}:
            return self._scope_result(target.workspace.git_view(
                action,
                raw=path,
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", 64 * 1024),
            ), target)
        raise ToolError("INVALID_ARGUMENT", "action must be list, read, search, status, or diff")

    def _file_info(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"workspace_id", "path"})
        target = self._select_target(arguments.get("workspace_id"))
        path = arguments.get("path")
        if not isinstance(path, str) or not path:
            raise ToolError("INVALID_ARGUMENT", "path is required")
        return self._scope_result(file_info(target.workspace, path), target)

    def _file_ops(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(
            arguments,
            {
                "action", "source_workspace_id", "source_path", "destination_workspace_id", "destination_path",
                "expected_source_sha256", "overwrite", "expected_destination_sha256", "create_parents", "max_bytes",
            },
        )
        action = arguments.get("action")
        if action not in {"copy", "move"}:
            raise ToolError("INVALID_ARGUMENT", "action must be copy or move")
        source_path = arguments.get("source_path")
        destination_path = arguments.get("destination_path")
        if not isinstance(source_path, str) or not source_path:
            raise ToolError("INVALID_ARGUMENT", "source_path is required")
        if not isinstance(destination_path, str) or not destination_path:
            raise ToolError("INVALID_ARGUMENT", "destination_path is required")
        source_target = self._select_target(arguments.get("source_workspace_id"))
        raw_destination_workspace_id = arguments.get("destination_workspace_id")
        destination_target = (
            source_target
            if raw_destination_workspace_id is None
            else self._select_target(raw_destination_workspace_id)
        )

        source_resolved = source_target.workspace.resolve(source_path, for_write=action == "move")
        destination_resolved = destination_target.workspace.resolve(destination_path, for_write=True)
        create_parents = bool(arguments.get("create_parents", False))
        if source_target.workspace_id == destination_target.workspace_id:
            if create_parents:
                mutation_targets = [(source_target, MutationScope.workspace())]
            else:
                mutation_targets = [
                    (
                        source_target,
                        MutationScope.paths(
                            MutationClaim.exact(source_resolved),
                            MutationClaim.exact(destination_resolved),
                        ),
                    )
                ]
        else:
            destination_scope = MutationScope.workspace() if create_parents else MutationScope.paths(MutationClaim.exact(destination_resolved))
            mutation_targets = [
                (source_target, MutationScope.paths(MutationClaim.exact(source_resolved))),
                (destination_target, destination_scope),
            ]
        mutation_targets.sort(key=lambda item: item[0].workspace_id)
        owner = {"action": f"file_ops/{action}"}
        leases = []
        try:
            for current_target, scope in mutation_targets:
                leases.append(
                    self._workspace_mutations.acquire(
                        current_target.workspace_id,
                        scope,
                        timeout_seconds=WORKSPACE_MUTATION_WAIT_SECONDS,
                        owner=owner,
                    )
                )
            operation = copy_file if action == "copy" else move_file
            result = operation(
                source_target.workspace,
                destination_target.workspace,
                source_path=source_path,
                destination_path=destination_path,
                expected_source_sha256=arguments.get("expected_source_sha256"),
                overwrite=bool(arguments.get("overwrite", False)),
                expected_destination_sha256=arguments.get("expected_destination_sha256"),
                create_parents=create_parents,
                max_bytes=arguments.get("max_bytes"),
            )
        finally:
            for lease in reversed(leases):
                lease.release()
        return {
            **result,
            "source_workspace_id": source_target.workspace_id,
            "source_workspace": source_target.root.name,
            "destination_workspace_id": destination_target.workspace_id,
            "destination_workspace": destination_target.root.name,
        }

    def _pptx_inspect(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"workspace_id", "path", "page_start", "page_end"})
        target = self._select_target(arguments.get("workspace_id"))
        path = arguments.get("path")
        if not isinstance(path, str) or not path:
            raise ToolError("INVALID_ARGUMENT", "path is required")
        return self._scope_result(
            inspect_pptx(
                target.workspace,
                path,
                page_start=arguments.get("page_start"),
                page_end=arguments.get("page_end"),
            ),
            target,
        )

    def _image_open(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"workspace_id", "path", "archive_path", "member"})
        target = self._select_target(arguments.get("workspace_id"))
        path = arguments.get("path")
        archive_path = arguments.get("archive_path")
        member = arguments.get("member")
        if path is not None and not isinstance(path, str):
            raise ToolError("INVALID_ARGUMENT", "path must be a string")
        if archive_path is not None and not isinstance(archive_path, str):
            raise ToolError("INVALID_ARGUMENT", "archive_path must be a string")
        if member is not None and not isinstance(member, str):
            raise ToolError("INVALID_ARGUMENT", "member must be a string")
        return self._scope_result(
            open_image(target.workspace, raw=path, archive_raw=archive_path, member=member),
            target,
        )

    def _extension(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"workspace_id", "action", "extension_id", "extension_action", "params", "job_id", "offset", "limit"})
        operation = arguments.get("action")
        if operation not in {"list", "info", "run", "job_list", "job_status", "job_cancel"}:
            raise ToolError("INVALID_ARGUMENT", "action must be list, info, run, job_list, job_status, or job_cancel")
        raw_workspace_id = arguments.get("workspace_id")
        target = self._select_target(raw_workspace_id) if raw_workspace_id is not None else None

        if operation == "list":
            offset = arguments.get("offset", 0)
            limit = arguments.get("limit", 100)
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ToolError("INVALID_ARGUMENT", "offset must be a non-negative integer")
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
                raise ToolError("INVALID_ARGUMENT", "limit must be between 1 and 200")
            description = self.extensions.describe(
                target.root if target is not None else None,
                include_action_schemas=False,
            )
            items = description["extensions"]
            page = items[offset:offset + limit]
            next_offset = offset + len(page) if offset + len(page) < len(items) else None
            return {
                "extension_root": description["extension_root"],
                "extensions": page,
                "total": len(items),
                "offset": offset,
                "next_offset": next_offset,
                "truncated": next_offset is not None,
                "errors": description["errors"],
            }

        if operation == "job_list":
            offset = arguments.get("offset", 0)
            limit = arguments.get("limit", 100)
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ToolError("INVALID_ARGUMENT", "offset must be a non-negative integer")
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
                raise ToolError("INVALID_ARGUMENT", "limit must be between 1 and 200")
            workspace = target.workspace if target is not None else None
            result = self.extensions.job_list(workspace=workspace, offset=offset, limit=limit)
            return self._scope_result(result, target) if target is not None else result

        if operation in {"job_status", "job_cancel"}:
            job_id = arguments.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise ToolError("INVALID_ARGUMENT", "job_id is required for job_status/job_cancel")
            if target is None and len(self._targets) == 1:
                target = self._targets[0]
            workspace = target.workspace if target is not None else None
            result = (
                self.extensions.job_status(job_id, workspace=workspace)
                if operation == "job_status"
                else self.extensions.job_cancel(job_id, workspace=workspace)
            )
            return self._scope_result(result, target) if target is not None else result

        extension_id = arguments.get("extension_id")
        if not isinstance(extension_id, str) or not extension_id:
            raise ToolError("INVALID_ARGUMENT", "extension_id is required for info/run")
        if operation == "info":
            description = self.extensions.describe(target.root if target is not None else None)
            item = next((item for item in description["extensions"] if item.get("id") == extension_id), None)
            if item is None:
                raise ToolError("EXTENSION_NOT_FOUND", "Extension is not installed.", extension_id=extension_id)
            return {"extension": item, "errors": description.get("errors", [])}

        extension_action = arguments.get("extension_action")
        params = arguments.get("params", {})
        if not isinstance(extension_action, str) or not extension_action:
            raise ToolError("INVALID_ARGUMENT", "extension_action is required for run")
        if not isinstance(params, dict):
            raise ToolError("INVALID_ARGUMENT", "params must be an object")
        contract = self.extensions.prepare_action(extension_id, extension_action)
        if target is None and contract.action.requires_workspace:
            target = self._select_target(None)
        prepared = self.extensions.prepare_run(
            contract,
            params,
            workspace=target.workspace if target is not None else None,
            read_only=self.read_only,
        )
        if self.recovery_admission.transport_mode == "persistent_tunnel":
            recovery_decision = self.recovery_admission.assess_extension(
                owner=f"extension:{extension_id}",
                effect=prepared.effect_contract,
                recovery_contract=prepared.action.recovery_contract,
                params=prepared.params,
            )
            if not recovery_decision.allowed:
                raise ToolError(
                    "RECOVERY_CONTRACT_UNAVAILABLE",
                    "Persistent remote execution is blocked until this exact owner/action has a truthful bounded recovery/settlement path.",
                    reason=recovery_decision.reason,
                    owner=recovery_decision.owner,
                    effect_semantics=recovery_decision.effect_semantics,
                    lifetime=recovery_decision.lifetime,
                    transport_mode=self.recovery_admission.transport_mode,
                    settlement_mode=self.recovery_admission.settlement.mode,
                )
        action_spec = prepared.action
        mutation_scope = prepared.mutation_scope

        def invoke_extension(*, on_job_finish: Callable[[], None] | None = None) -> dict[str, Any]:
            bounded_prepared, receipt = self._register_extension_operation(prepared, target)
            if receipt is not None:
                self._cross_effect_attempted_barrier(receipt)
            result = self.extensions.execute_prepared(
                bounded_prepared,
                on_job_finish=on_job_finish,
            )
            if receipt is not None:
                is_live_job = isinstance(result.get("job_id"), str) and result.get("status") in {
                    "running", "cancelling", "termination_pending"
                }
                if not is_live_job:
                    self._mark_effect_observed(receipt)
                if bounded_prepared.expose_operation_id:
                    existing_operation_id = result.get("operation_id")
                    if existing_operation_id not in {None, receipt.operation_id}:
                        raise ToolError(
                            "EXTENSION_PROTOCOL_ERROR",
                            "Extension returned an operation_id that conflicts with the Host recovery identity.",
                        )
                    result = dict(result)
                    result["operation_id"] = receipt.operation_id
            return result

        lease = None
        lease_owner = {
            "action": "extension/run",
            "extension_id": extension_id,
            "extension_action": extension_action,
        }
        needs_mutation_lease = target is not None and mutation_scope.kind != "none"
        if action_spec.run_mode == "job":
            if needs_mutation_lease:
                lease = self._workspace_mutations.acquire(
                    target.workspace_id,
                    mutation_scope,
                    timeout_seconds=WORKSPACE_MUTATION_WAIT_SECONDS,
                    owner=lease_owner,
                )
            try:
                with self._shutdown_lock:
                    if self._shutting_down:
                        raise ToolError("SERVER_SHUTTING_DOWN", "FolderBridge is shutting down; new extension jobs are disabled.")
                    result = invoke_extension(on_job_finish=lease.release if lease is not None else None)
            except Exception:
                if lease is not None:
                    lease.release()
                raise
        elif needs_mutation_lease:
            lease = self._workspace_mutations.acquire(
                target.workspace_id,
                mutation_scope,
                timeout_seconds=WORKSPACE_MUTATION_WAIT_SECONDS,
                owner=lease_owner,
            )
            result = invoke_extension(on_job_finish=lease.release)
        else:
            result = invoke_extension()
        if lease is not None and isinstance(result, dict):
            update_owner = getattr(lease, "update_owner", None)
            if callable(update_owner):
                update_owner(job_id=result.get("job_id"), pid=result.get("worker_pid"))
        return self._scope_result(result, target) if target is not None else result

    def _edit_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"workspace_id", "path", "expected_sha256", "replacements", "create_content"})
        target = self._select_target(arguments.get("workspace_id"))
        path = arguments.get("path")
        if not isinstance(path, str) or not path:
            raise ToolError("INVALID_ARGUMENT", "path is required")
        resolved = target.workspace.resolve(path, for_write=True)
        scope = MutationScope.paths(MutationClaim.exact(resolved))
        with self._workspace_mutations.hold(
            target.workspace_id,
            scope,
            timeout_seconds=WORKSPACE_MUTATION_WAIT_SECONDS,
            owner={"action": "edit_file", "path": path},
        ):
            result = target.workspace.edit_file(
                path,
                expected_sha256=arguments.get("expected_sha256"),
                replacements=arguments.get("replacements"),
                create_content=arguments.get("create_content"),
            )
        return self._scope_result(result, target)

    def _write_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(
            arguments,
            {
                "workspace_id", "action", "path", "mode", "expected_target_sha256",
                "transaction_id", "offset", "chunk", "expected_size", "expected_sha256",
            },
        )
        target = self._select_target(arguments.get("workspace_id"))
        if self.read_only:
            raise ToolError("READ_ONLY", "Transactional text writes are disabled in read-only mode.")
        action = arguments.get("action")
        if action not in {"begin", "append", "status", "commit", "abort"}:
            raise ToolError("INVALID_ARGUMENT", "action must be begin, append, status, commit, or abort")
        manager = self.text_writes
        if manager is None:
            if action != "begin":
                raise ToolError("UNKNOWN_TRANSACTION", "Text write transaction was not found or has ended.")
            with self._text_writes_init_lock:
                manager = self.text_writes
                if manager is None:
                    manager = TextWriteManager()
                    self.text_writes = manager
        if action == "begin":
            path = arguments.get("path")
            mode = arguments.get("mode")
            if not isinstance(path, str) or not path:
                raise ToolError("INVALID_ARGUMENT", "path is required for begin")
            if not isinstance(mode, str):
                raise ToolError("INVALID_ARGUMENT", "mode is required for begin")
            result = manager.begin(
                target.workspace,
                path,
                mode=mode,
                expected_target_sha256=arguments.get("expected_target_sha256"),
            )
        elif action == "append":
            result = manager.append(
                target.workspace,
                arguments.get("transaction_id"),
                offset=arguments.get("offset"),
                chunk=arguments.get("chunk"),
            )
        elif action == "status":
            result = manager.status(target.workspace, arguments.get("transaction_id"))
        elif action == "commit":
            transaction_id = arguments.get("transaction_id")
            transaction = manager.status(target.workspace, transaction_id)
            resolved = target.workspace.resolve(transaction["path"], for_write=True)
            scope = MutationScope.paths(MutationClaim.exact(resolved))
            with self._workspace_mutations.hold(
                target.workspace_id,
                scope,
                timeout_seconds=WORKSPACE_MUTATION_WAIT_SECONDS,
                owner={"action": "write_file/commit", "path": transaction["path"]},
            ):
                result = manager.commit(
                    target.workspace,
                    transaction_id,
                    expected_size=arguments.get("expected_size"),
                    expected_sha256=arguments.get("expected_sha256"),
                )
        elif action == "abort":
            result = manager.abort(target.workspace, arguments.get("transaction_id"))
        return self._scope_result(result, target)

    def _run_capability(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"workspace_id", "action", "name", "job_id", "offset", "limit"})
        target = self._select_target(arguments.get("workspace_id"))
        action = arguments.get("action", "run")
        if action == "list":
            return self._scope_result(
                self.task_jobs.list(
                    workspace=target.root,
                    expected_kind="capability",
                    offset=arguments.get("offset", 0),
                    limit=arguments.get("limit", 100),
                ),
                target,
            )
        if action in {"status", "cancel"}:
            job_id = arguments.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise ToolError("INVALID_ARGUMENT", "job_id is required for status/cancel")
            result = (
                self.task_jobs.status(job_id, workspace=target.root, expected_kind="capability")
                if action == "status"
                else self.task_jobs.cancel(job_id, workspace=target.root, expected_kind="capability")
            )
            return self._scope_result(result, target)
        if action != "run":
            raise ToolError("INVALID_ARGUMENT", "action must be run, list, status, or cancel")

        name = arguments.get("name")
        if not isinstance(name, str):
            raise ToolError("INVALID_ARGUMENT", "name is required for run")
        if name not in self.execution_capabilities:
            raise ToolError(
                "CAPABILITY_NOT_AUTHORIZED",
                "This execution capability is not globally pre-authorized in the FolderBridge launcher.",
                enabled=list(self.execution_capabilities),
            )
        recovery_decision = self.recovery_admission.assess_unclassified_owner(
            owner=f"capability:{name}",
            lifetime="job_owned",
        )
        if not recovery_decision.allowed:
            raise ToolError(
                "RECOVERY_CONTRACT_UNAVAILABLE",
                "Persistent remote execution is blocked until this capability has a trusted recovery contract.",
                reason=recovery_decision.reason,
                owner=recovery_decision.owner,
                effect_semantics=recovery_decision.effect_semantics,
                lifetime=recovery_decision.lifetime,
                transport_mode=self.recovery_admission.transport_mode,
                settlement_mode=self.recovery_admission.settlement.mode,
            )

        lease = self._workspace_mutations.acquire(
            target.workspace_id,
            MutationScope.workspace(),
            timeout_seconds=WORKSPACE_MUTATION_WAIT_SECONDS,
            owner={"action": "run_capability", "capability": name},
        )
        release_lock = threading.Lock()
        released = False

        def release_once() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            lease.release()

        def managed_task_runner(root: Path, task: Any) -> dict[str, object]:
            return self.task_jobs.run_or_promote(
                root,
                task,
                job_kind="capability",
                logical_name=name,
                on_finish=release_once,
            )

        receipt: OperationReceipt | None = None
        try:
            with self._shutdown_lock:
                if self._shutting_down:
                    raise ToolError("SERVER_SHUTTING_DOWN", "FolderBridge is shutting down; new capabilities are disabled.")
                owner_digest, owner_snapshot = self._capability_operation_contract(
                    target,
                    name=name,
                )
                receipt = self._register_unclassified_host_operation(
                    owner=f"capability:{name}",
                    target=target,
                    owner_contract_digest=owner_digest,
                    owner_snapshot=owner_snapshot,
                )
                if receipt is not None:
                    self._cross_effect_attempted_barrier(receipt)
            result = run_capability(target.root, name, task_runner=managed_task_runner)
        except Exception:
            release_once()
            raise
        update_owner = getattr(lease, "update_owner", None)
        if callable(update_owner):
            update_owner(job_id=result.get("job_id"), pid=result.get("worker_pid"))
        if not isinstance(result.get("job_id"), str):
            if receipt is not None:
                self._mark_effect_observed(receipt)
            release_once()
        return self._scope_result(result, target)

    def _run_task(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_only(arguments, {"workspace_id", "action", "name", "job_id", "offset", "limit"})
        target = self._select_target(arguments.get("workspace_id"))
        action = arguments.get("action", "run")
        if action == "list":
            return self._scope_result(
                self.task_jobs.list(
                    workspace=target.root,
                    expected_kind="task",
                    offset=arguments.get("offset", 0),
                    limit=arguments.get("limit", 100),
                ),
                target,
            )
        if action in {"status", "cancel"}:
            job_id = arguments.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise ToolError("INVALID_ARGUMENT", "job_id is required for status/cancel")
            result = (
                self.task_jobs.status(job_id, workspace=target.root, expected_kind="task")
                if action == "status"
                else self.task_jobs.cancel(job_id, workspace=target.root, expected_kind="task")
            )
            return self._scope_result(result, target)
        if action != "run":
            raise ToolError("INVALID_ARGUMENT", "action must be run, list, status, or cancel")

        name = arguments.get("name")
        if not isinstance(name, str):
            raise ToolError("INVALID_ARGUMENT", "name is required for run")
        target = self._fresh_task_target(target)
        if not config_is_trusted(target.root, target.config):
            raise ToolError(
                "CONFIG_NOT_TRUSTED",
                "Task config is new or changed; inspect it locally and run the approve command.",
            )
        task = target.config.tasks.get(name)
        if task is None:
            raise ToolError("UNKNOWN_TASK", "Only locally approved named tasks can run.", available=sorted(target.config.tasks))
        recovery_decision = self.recovery_admission.assess_unclassified_owner(
            owner=f"task:{name}",
            lifetime="job_owned",
        )
        if not recovery_decision.allowed:
            raise ToolError(
                "RECOVERY_CONTRACT_UNAVAILABLE",
                "Persistent remote execution is blocked until this task has a separately versioned recovery provider.",
                reason=recovery_decision.reason,
                owner=recovery_decision.owner,
                effect_semantics=recovery_decision.effect_semantics,
                lifetime=recovery_decision.lifetime,
                transport_mode=self.recovery_admission.transport_mode,
                settlement_mode=self.recovery_admission.settlement.mode,
            )

        lease = self._workspace_mutations.acquire(
            target.workspace_id,
            MutationScope.workspace(),
            timeout_seconds=WORKSPACE_MUTATION_WAIT_SECONDS,
            owner={"action": "run_task", "task": name},
        )
        release_lock = threading.Lock()
        released = False

        def release_once() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            lease.release()

        receipt: OperationReceipt | None = None
        try:
            with self._shutdown_lock:
                if self._shutting_down:
                    raise ToolError("SERVER_SHUTTING_DOWN", "FolderBridge is shutting down; new tasks are disabled.")
                # A config or its local approval can change while waiting for
                # the workspace lease. Recheck both before reserving/executing.
                current = self._fresh_task_target(target)
                if (current.config.sha256 != target.config.sha256 or
                        not config_is_trusted(current.root, current.config)):
                    raise ToolError(
                        "TASK_CONFIG_CHANGED",
                        "Task configuration or local approval changed during admission; retry after reviewing it locally.",
                    )
                owner_digest, owner_snapshot = self._task_operation_contract(
                    target,
                    name=name,
                    task=task,
                )
                receipt = self._register_unclassified_host_operation(
                    owner=f"task:{name}",
                    target=target,
                    owner_contract_digest=owner_digest,
                    owner_snapshot=owner_snapshot,
                )
                if receipt is not None:
                    self._cross_effect_attempted_barrier(receipt)
            result = self.task_jobs.run_or_promote(
                target.root,
                task,
                job_kind="task",
                logical_name=name,
                on_finish=release_once,
            )
        except Exception:
            release_once()
            raise
        update_owner = getattr(lease, "update_owner", None)
        if callable(update_owner):
            update_owner(job_id=result.get("job_id"), pid=result.get("worker_pid"))
        if not isinstance(result.get("job_id"), str):
            if receipt is not None:
                self._mark_effect_observed(receipt)
            release_once()
        return self._scope_result(result, target)


def _require_only(arguments: dict[str, Any], allowed: set[str]) -> None:
    if not isinstance(arguments, dict):
        raise ToolError("INVALID_ARGUMENT", "arguments must be an object")
    unknown = sorted(set(arguments).difference(allowed))
    if unknown:
        raise ToolError("INVALID_ARGUMENT", f"Unknown arguments: {', '.join(unknown)}")


def success_result(payload: dict[str, Any]) -> dict[str, Any]:
    content_override = payload.get("_content")
    structured_payload = {key: value for key, value in payload.items() if key != "_content"}
    if isinstance(content_override, list) and content_override:
        content = content_override
    else:
        content = [{"type": "text", "text": _human_content(structured_payload)}]
    return {
        "content": content,
        "structuredContent": {"ok": True, **structured_payload},
        "isError": False,
    }


def error_result(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    structured = {"ok": False, "error": {"code": code, "message": message}}
    if details:
        structured["error"]["details"] = details
    return {
        "content": [{"type": "text", "text": f"{code}: {message}"}],
        "structuredContent": structured,
        "isError": True,
    }


def _human_content(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("text"), str):
        header = {
            "workspace": payload.get("workspace"),
            "workspace_id": payload.get("workspace_id"),
            "path": payload.get("path"),
            "sha256": payload.get("sha256"),
            "size": payload.get("size"),
            "truncated": payload.get("truncated"),
            "next_offset": payload.get("next_offset"),
        }
        return json.dumps(header, ensure_ascii=False, sort_keys=True) + "\n\n" + payload["text"]
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
    if len(text) <= 16 * 1024:
        return text
    return text[: 16 * 1024] + "\n... model-facing preview truncated; use structuredContent ..."


SERVER_INFO_TOOL = {
    "name": "server_info",
    "title": "Local workspace safety status",
    "description": "List the fixed workspace IDs, enabled capabilities, approved tasks, and safety boundary.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

WORKSPACE_TOOL = {
    "name": "workspace",
    "title": "Inspect the local workspace",
    "description": (
        "List files, page through UTF-8 text, stream literal search across large UTF-8 files, or page through git status/diff output. "
        "When multiple workspaces are configured, pass a workspace_id returned by server_info. "
        "All paths are relative; links, credentials, dependencies, and VCS internals are denied."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "action": {"type": "string", "enum": ["list", "read", "search", "status", "diff"]},
            "path": {"type": "string", "default": "."},
            "query": {"type": "string", "description": "Required for literal search."},
            "pattern": {"type": "string", "default": "*", "description": "Glob for list."},
            "case_sensitive": {"type": "boolean", "default": False},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
            "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Byte offset for read/status/diff; result offset for list/search."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 262144, "default": 65536, "description": "Returned byte page size for read/status/diff."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

FLIGHT_RECORDER_TOOL = {
    "name": "flight_recorder",
    "title": "Read recent FolderBridge flight diagnostics",
    "description": (
        "Read FolderBridge's compact local reliability flight recorder. It keeps only the latest 15 minutes with a 20 MiB total cap, "
        "records MCP/Tunnel metadata and bounded redacted diagnostics, and never stores full MCP request/response bodies. "
        "Use action=status for storage health, recent for a bounded timeline, or errors for warning/error events only."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["status", "recent", "errors"]},
            "minutes": {"type": "integer", "minimum": 1, "maximum": 15, "default": 15},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
            "role": {"type": "string", "enum": ["all", "mcp", "launcher"], "default": "all"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

FILE_INFO_TOOL = {
    "name": "file_info",
    "title": "Inspect file metadata and SHA-256",
    "description": (
        "Return bounded metadata and whole-file SHA-256 for a regular file without exposing its bytes; use this SHA before editing large text files. "
        "Uses the same workspace confinement, link denial, and sensitive-path policy as text tools."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "path": {"type": "string"},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

PPTX_INSPECT_TOOL = {
    "name": "pptx_inspect",
    "title": "Inspect PPTX OOXML and SmartArt",
    "description": (
        "Safely inspect a PPTX inside the selected workspace using Python standard-library ZIP/XML parsing. "
        "Returns slide text, diagram-to-slide mappings, dgm:pt points, dgm:cxn connections, and orphan/duplicate diagnostics. "
        "Does not execute macros, embedded objects, or workspace code."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "path": {"type": "string"},
            "page_start": {"type": "integer", "minimum": 1},
            "page_end": {"type": "integer", "minimum": 1},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

IMAGE_OPEN_TOOL = {
    "name": "image_open",
    "title": "Open a workspace image or ZIP image member",
    "description": (
        "Return one bounded PNG/JPEG/GIF/WebP as MCP image content, either from a direct workspace path "
        "or from one exact member inside a workspace ZIP. The archive is never extracted to disk."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "path": {"type": "string", "description": "Direct image path. Mutually exclusive with archive_path."},
            "archive_path": {"type": "string", "description": "ZIP path containing the image. Mutually exclusive with path."},
            "member": {"type": "string", "description": "Exact POSIX member path inside archive_path."},
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

EXTENSION_TOOL = {
    "name": "extension",
    "title": "Use FolderBridge extensions",
    "description": (
        "Stable extension gateway. action=list returns a compact pageable catalog of installed/hot-reloaded extensions and action names; "
        "action=info returns the full schema for one extension; action=run invokes one declared extension action. Long foreground actions may be transport-safely promoted in-place to a host-owned Job; "
        "use action=job_list to rediscover workspace Jobs, action=job_status to inspect completion/runtime health/results, and action=job_cancel to terminate the owned worker process tree. "
        "Installing more extensions does not add MCP tool names. External extension code requires exact-hash local approval; "
        "globally authorized actions must also be enabled in the FolderBridge extension sidebar. "
        "Dynamic workspace adapters are re-evaluated at call time, so later project changes do not require workspace task injection."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Optional for list/info; required by workspace-bound run/job operations when multiple workspaces are configured."},
            "action": {"type": "string", "enum": ["list", "info", "run", "job_list", "job_status", "job_cancel"]},
            "extension_id": {"type": "string", "description": "Required for info/run."},
            "extension_action": {"type": "string", "description": "Required for run; choose an action declared by extension info/list."},
            "params": {"type": "object", "description": "Action parameters validated against the extension's declared input_schema."},
            "job_id": {"type": "string", "description": "Required for job_status/job_cancel; returned by an explicit or auto-promoted Job action."},
            "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Catalog/job result offset for action=list/job_list."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100, "description": "Catalog/job page size for action=list/job_list."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
}

FILE_OPS_TOOL = {
    "name": "file_ops",
    "title": "Copy or move one file within or across workspaces",
    "description": (
        "Core FolderBridge regular-file copy/move with workspace confinement on both ends. "
        "Use source_workspace_id when multiple workspaces are configured; destination_workspace_id is optional and defaults to the source workspace. "
        "Paths remain workspace-relative, links/reparse points, credentials, dependencies and protected control config writes are denied. "
        "No-clobber is the default; overwrite requires the current destination SHA-256. Cross-volume move falls back to verified copy then source removal."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["copy", "move"]},
            "source_workspace_id": {"type": "string", "description": "Required when more than one workspace is configured."},
            "source_path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "destination_workspace_id": {"type": "string", "description": "Optional; defaults to source_workspace_id."},
            "destination_path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "expected_source_sha256": {
                "type": "string",
                "minLength": 64,
                "maxLength": 64,
                "description": "Optional source-byte guard; also enables safe already-completed retry recognition.",
            },
            "overwrite": {"type": "boolean", "default": False},
            "expected_destination_sha256": {
                "type": "string",
                "minLength": 64,
                "maxLength": 64,
                "description": "Required when overwrite=true; must match the current destination bytes.",
            },
            "create_parents": {"type": "boolean", "default": False},
            "max_bytes": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_FILE_OP_BYTES,
                "default": 8 * 1024 * 1024 * 1024,
            },
        },
        "required": ["action", "source_path", "destination_path"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
}


EDIT_FILE_TOOL = {
    "name": "edit_file",
    "title": "Create or exactly edit one file",
    "description": (
        "Atomically create a UTF-8 file, or edit one using unique exact replacements and a current whole-file SHA-256. "
        "workspace(read) returns that SHA for small files; use file_info for larger files. "
        "When multiple workspaces are configured, pass the same workspace_id used for inspection. "
        "Cannot delete files, edit the local task config, follow links, or access credential-like paths."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "path": {"type": "string"},
            "expected_sha256": {"type": "string", "description": "Required when editing an existing file."},
            "replacements": {
                "type": "array",
                "minItems": 1,
                "maxItems": 50,
                "items": {
                    "type": "object",
                    "properties": {"old": {"type": "string", "minLength": 1}, "new": {"type": "string"}},
                    "required": ["old", "new"],
                    "additionalProperties": False,
                },
            },
            "create_content": {"type": "string", "description": "Used only when creating a new file."},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
}

WRITE_FILE_TOOL = {
    "name": "write_file",
    "title": "Transactionally write a large UTF-8 file",
    "description": (
        "Host-owned five-action transaction for large whole-file creates or replacements without requiring one giant MCP message. "
        "Use begin, then one or more append calls with the exact next UTF-8 byte offset, optionally status, then commit with the complete expected size and SHA-256; abort discards staging. "
        "Staging stays outside the workspace, replace mode rechecks the original target SHA at commit, and successful commit uses a same-directory fsync + atomic replace."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "action": {"type": "string", "enum": ["begin", "append", "status", "commit", "abort"]},
            "path": {"type": "string", "description": "Required only for begin."},
            "mode": {"type": "string", "enum": ["create", "replace"], "description": "Required only for begin."},
            "expected_target_sha256": {"type": "string", "minLength": 64, "maxLength": 64, "description": "Required for begin in replace mode; obtain with file_info."},
            "transaction_id": {"type": "string", "minLength": 1, "maxLength": 128, "description": "Returned by begin; required by append/status/commit/abort."},
            "offset": {"type": "integer", "minimum": 0, "description": "Required for append; exact next UTF-8 byte offset, making retries non-duplicating."},
            "chunk": {"type": "string", "description": f"Required for append; runtime-enforced maximum is {MAX_TRANSACTION_CHUNK_BYTES // (1024 * 1024)} MiB of UTF-8 bytes so even worst-case JSON escaping stays below the MCP message ceiling."},
            "expected_size": {"type": "integer", "minimum": 0, "maximum": MAX_TRANSACTION_TEXT_BYTES, "description": "Required for commit; complete UTF-8 byte length."},
            "expected_sha256": {"type": "string", "minLength": 64, "maxLength": 64, "description": "Required for commit; SHA-256 of complete new UTF-8 bytes."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
}

RUN_CAPABILITY_TOOL = {
    "name": "run_capability",
    "title": "Run or manage a globally pre-authorized capability",
    "description": (
        "Run one capability enabled in the FolderBridge launcher. Short executions keep the legacy synchronous result; "
        "project-task executions that outlive the transport-safe inline window are promoted in-place to a host-owned Job without restarting the process. "
        "Use action=list/status/cancel to recover and manage those Jobs. Built-in bounded smoke/safe-build fallbacks remain synchronous. "
        "git-push is restricted to a GitHub HTTPS origin and the current branch, without force push."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "action": {"type": "string", "enum": ["run", "list", "status", "cancel"], "default": "run"},
            "name": {"type": "string", "description": "Required for action=run."},
            "job_id": {"type": "string", "description": "Required for action=status/cancel; returned when a long execution is auto-promoted."},
            "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Job result offset for action=list."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100, "description": "Job page size for action=list."},
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
}

RUN_TASK_TOOL = {
    "name": "run_task",
    "title": "Run or manage a locally approved task",
    "description": (
        "Run one exact locally approved task by name; no command text or arguments come from MCP. Short tasks keep the legacy synchronous result. "
        "Tasks that outlive the transport-safe inline window are promoted in-place to a host-owned Job without restarting the process; "
        "use action=list/status/cancel to recover and manage them. Repository code still executes with the current OS user's permissions."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "description": "Required when server_info lists multiple workspaces."},
            "action": {"type": "string", "enum": ["run", "list", "status", "cancel"], "default": "run"},
            "name": {"type": "string", "description": "Required for action=run."},
            "job_id": {"type": "string", "description": "Required for action=status/cancel; returned when a long task is auto-promoted."},
            "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Job result offset for action=list."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100, "description": "Job page size for action=list."},
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
}
