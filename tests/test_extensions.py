from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from folderbridge_mcp.config import load_config, workspace_id
import folderbridge_mcp.process_control as process_control
import folderbridge_mcp.extension_worker as extension_worker_module
import folderbridge_mcp.extensions as extensions_module
from folderbridge_mcp.extensions import (
    MAX_RUNNING_EXTENSION_JOBS,
    ExtensionRegistry,
    ExtensionTrustStore,
    install_external_extension_zip,
    load_extension,
)
from folderbridge_mcp.security import ToolError, Workspace
from folderbridge_mcp.tools import ToolRuntime


class ExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.user_root = self.base / "extensions"
        self.bundled_root = self.base / "bundled"
        self.user_root.mkdir()
        self.bundled_root.mkdir()
        self.trust = ExtensionTrustStore(self.base / "trust.json")
        self.registry = ExtensionRegistry(
            user_root=self.user_root,
            bundled_root=self.bundled_root,
            trust_store=self.trust,
        )
        self.workspace_root = self.base / "workspace"
        self.workspace_root.mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def make_extension(
        self,
        extension_id: str = "example",
        *,
        bundled: bool = False,
        authorization: str = "global",
        adapter: dict[str, object] | None = None,
        permissions: list[str] | None = None,
        plugin_source: str | None = None,
        read_only: bool = True,
        mutation_scope: dict[str, object] | None = None,
        input_schema: dict[str, object] | None = None,
    ) -> Path:
        root = (self.bundled_root if bundled else self.user_root) / extension_id
        root.mkdir(parents=True)
        manifest = {
            "schema_version": 1,
            "id": extension_id,
            "name": f"Extension {extension_id}",
            "version": "1.0.0",
            "description": "test extension",
            "entrypoint": "plugin.py",
            "permissions": permissions or ["workspace.read", "extension.state"],
            "execution": {"mode": "isolated-process", "timeout_seconds": 30},
            "workspace_adapter": adapter or {"mode": "none", "state": "profile"},
            "actions": {
                "echo": {
                    "read_only": read_only,
                    "requires_workspace": True,
                    "authorization": authorization,
                    "input_schema": input_schema or {
                        "type": "object",
                        "properties": {"value": {"type": "string", "maxLength": 100}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                }
            },
        }
        if mutation_scope is not None:
            manifest["actions"]["echo"]["mutation_scope"] = mutation_scope
        (root / "folderbridge-extension.json").write_text(json.dumps(manifest), encoding="utf-8")
        (root / "plugin.py").write_text(
            plugin_source
            or "def handle(action, params, context):\n"
               "    return {'action': action, 'value': params['value'], 'workspace_root': context['workspace_root'], 'state_dir': context['state_dir']}\n",
            encoding="utf-8",
        )
        return root

    def _write_extension_zip(self, path: Path, *, version: str, extension_id: str = "zip-example") -> None:
        manifest = {
            "schema_version": 1,
            "id": extension_id,
            "name": "ZIP Example",
            "version": version,
            "description": "zip install test",
            "entrypoint": "plugin.py",
            "permissions": [],
            "execution": {"mode": "isolated-process", "timeout_seconds": 30},
            "workspace_adapter": {"mode": "none", "state": "none"},
            "actions": {
                "status": {
                    "read_only": True,
                    "requires_workspace": False,
                    "authorization": "global",
                    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                }
            },
        }
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("folderbridge-extension.json", json.dumps(manifest))
            archive.writestr("plugin.py", f"VERSION = {version!r}\ndef handle(action, params, context):\n    return {{'ok': True}}\n")

    def test_external_zip_install_is_staged_and_changed_hash_requires_reapproval(self) -> None:
        first_zip = self.base / "zip-example-1.0.0.zip"
        self._write_extension_zip(first_zip, version="1.0.0")
        first = install_external_extension_zip(first_zip, destination_root=self.user_root)
        self.assertEqual(first.manifest.extension_id, "zip-example")
        self.assertEqual(first.manifest.version, "1.0.0")
        self.assertEqual(first.path, self.user_root / "zip-example")
        self.trust.approve(first, enabled=True)
        self.assertTrue(self.trust.status(first)["trusted"])

        second_zip = self.base / "zip-example-1.1.0.zip"
        self._write_extension_zip(second_zip, version="1.1.0")
        second = install_external_extension_zip(second_zip, destination_root=self.user_root)
        self.assertEqual(second.manifest.version, "1.1.0")
        self.assertNotEqual(second.sha256, first.sha256)
        status = self.trust.status(second)
        self.assertFalse(status["trusted"])
        self.assertTrue(status["approval_stale"])
        self.assertTrue((self.user_root / "zip-example" / "plugin.py").is_file())
        self.assertEqual(list(self.user_root.glob(".zip-example.backup-*")), [])

    def test_external_zip_install_rejects_traversal_before_publishing(self) -> None:
        archive_path = self.base / "unsafe.zip"
        self._write_extension_zip(archive_path, version="1.0.0", extension_id="unsafe-zip")
        with zipfile.ZipFile(archive_path, "a", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("../escape.txt", "no")
        with self.assertRaisesRegex(ValueError, "unsafe member path"):
            install_external_extension_zip(archive_path, destination_root=self.user_root)
        self.assertFalse((self.user_root / "unsafe-zip").exists())
        self.assertFalse((self.base / "escape.txt").exists())

    def test_external_zip_install_requires_manifest_at_archive_root(self) -> None:
        wrapped = self.base / "wrapped.zip"
        manifest = {
            "schema_version": 1,
            "id": "wrapped",
            "name": "Wrapped",
            "version": "1.0.0",
            "entrypoint": "plugin.py",
            "permissions": [],
            "actions": {"status": {"read_only": True, "requires_workspace": False, "authorization": "global", "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}}},
        }
        with zipfile.ZipFile(wrapped, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("wrapped/folderbridge-extension.json", json.dumps(manifest))
            archive.writestr("wrapped/plugin.py", "def handle(action, params, context): return {'ok': True}\n")
        with self.assertRaisesRegex(ValueError, "must contain folderbridge-extension.json at its root"):
            install_external_extension_zip(wrapped, destination_root=self.user_root)

    def test_external_zip_install_pre_replace_callback_can_abort_without_touching_current_install(self) -> None:
        first_zip = self.base / "callback-1.0.0.zip"
        self._write_extension_zip(first_zip, version="1.0.0", extension_id="callback-example")
        first = install_external_extension_zip(first_zip, destination_root=self.user_root)
        second_zip = self.base / "callback-2.0.0.zip"
        self._write_extension_zip(second_zip, version="2.0.0", extension_id="callback-example")
        calls: list[str] = []

        def reject(record) -> None:
            calls.append(record.manifest.version)
            raise RuntimeError("owned service stop failed")

        with self.assertRaisesRegex(RuntimeError, "owned service stop failed"):
            install_external_extension_zip(
                second_zip,
                destination_root=self.user_root,
                before_replace=reject,
            )
        self.assertEqual(calls, ["2.0.0"])
        current = load_extension(self.user_root / "callback-example", bundled=False)
        self.assertEqual(current.manifest.version, "1.0.0")
        self.assertEqual(current.sha256, first.sha256)

    def test_external_zip_install_cannot_shadow_release_bundled_extension_id(self) -> None:
        archive_path = self.base / "bundled-id.zip"
        self._write_extension_zip(archive_path, version="99.0.0", extension_id="office")
        with self.assertRaisesRegex(ValueError, "release-bundled Extension id"):
            install_external_extension_zip(archive_path, destination_root=self.user_root)
        self.assertFalse((self.user_root / "office").exists())

    def test_explicit_param_mutation_scope_is_resolved_before_worker_start(self) -> None:
        self.make_extension(
            permissions=["workspace.read", "workspace.write", "extension.state"],
            mutation_scope={
                "mode": "paths",
                "claims": [{"param": "save_directory", "kind": "tree"}],
            },
            input_schema={
                "type": "object",
                "properties": {"save_directory": {"type": "string", "minLength": 1}},
                "required": ["save_directory"],
                "additionalProperties": False,
            },
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        contract = self.registry.prepare_action("example", "echo")
        prepared = self.registry.prepare_run(
            contract,
            {"save_directory": "Output/render"},
            workspace=Workspace(self.workspace_root),
            read_only=False,
        )
        self.assertEqual(prepared.mutation_scope.kind, "paths")
        self.assertEqual(len(prepared.mutation_scope.claims), 1)
        self.assertEqual(prepared.mutation_scope.claims[0].kind, "tree")
        self.assertEqual(
            prepared.mutation_scope.claims[0].path,
            os.path.normcase(str((self.workspace_root / "Output" / "render").resolve())),
        )

    def test_legacy_non_read_only_action_without_scope_keeps_workspace_fallback(self) -> None:
        self.make_extension(read_only=False)
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        contract = self.registry.prepare_action("example", "echo")
        prepared = self.registry.prepare_run(
            contract,
            {"value": "legacy"},
            workspace=Workspace(self.workspace_root),
            read_only=False,
        )
        self.assertFalse(contract.action.mutation_scope.explicit)
        self.assertEqual(prepared.mutation_scope.kind, "workspace")
        self.assertNotIn("workspace.write", record.manifest.permissions)

    def test_read_only_runtime_rejects_effective_mutation_scope_before_worker_start(self) -> None:
        self.make_extension(
            read_only=True,
            permissions=["workspace.read", "workspace.write", "extension.state"],
            mutation_scope={
                "mode": "paths",
                "claims": [{"param": "save_directory", "kind": "tree"}],
            },
            input_schema={
                "type": "object",
                "properties": {"save_directory": {"type": "string", "minLength": 1}},
                "required": ["save_directory"],
                "additionalProperties": False,
            },
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        contract = self.registry.prepare_action("example", "echo")
        with self.assertRaises(ToolError) as raised:
            self.registry.prepare_run(
                contract,
                {"save_directory": "Output/render"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )
        self.assertEqual(raised.exception.code, "READ_ONLY")

    def test_public_extension_error_preserves_code_message_and_details(self) -> None:
        self.make_extension(
            plugin_source=(
                "from folderbridge_mcp.extension_api import ExtensionError\n"
                "def handle(action, params, context):\n"
                "    raise ExtensionError('EXAMPLE_FAILED', 'structured failure', item='alpha', retryable=False)\n"
            )
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        with self.assertRaises(ToolError) as raised:
            self.registry.run(
                "example",
                "echo",
                {"value": "ignored"},
                workspace=Workspace(self.workspace_root),
                read_only=False,
            )
        self.assertEqual(raised.exception.code, "EXAMPLE_FAILED")
        self.assertEqual(str(raised.exception), "structured failure")
        self.assertEqual(raised.exception.details, {"item": "alpha", "retryable": False})

    def test_unknown_extension_exception_remains_worker_exception(self) -> None:
        self.make_extension(
            plugin_source=(
                "def handle(action, params, context):\n"
                "    raise RuntimeError('boom')\n"
            )
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        with self.assertRaises(ToolError) as raised:
            self.registry.run(
                "example",
                "echo",
                {"value": "ignored"},
                workspace=Workspace(self.workspace_root),
                read_only=False,
            )
        self.assertEqual(raised.exception.code, "EXTENSION_WORKER_EXCEPTION")
        self.assertIn("RuntimeError: boom", str(raised.exception))

    def test_unknown_or_overbroad_permission_is_rejected(self) -> None:
        path = self.make_extension(permissions=["network.*"])
        with self.assertRaisesRegex(ValueError, "unknown or overbroad"):
            load_extension(path, bundled=False)

    def test_secret_redaction_prefers_longest_overlapping_value(self) -> None:
        redacted = extensions_module._redact_secrets(
            "tokens=abcdef and abc",
            ("abc", "abcdef"),
        )
        self.assertNotIn("def", redacted)
        self.assertNotIn("abcdef", redacted)
        self.assertEqual(redacted, "tokens=<redacted> and <redacted>")

    def test_enum_does_not_treat_json_boolean_as_number(self) -> None:
        with self.assertRaises(ToolError) as raised:
            extensions_module.validate_json_schema(True, {"enum": [1]}, path="value")
        self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")
        extensions_module.validate_json_schema(1, {"enum": [1]}, path="value")

    def test_manifest_cannot_change_between_parse_and_tree_hash(self) -> None:
        root = self.make_extension()
        target = root / "folderbridge-extension.json"
        original_read_bytes = Path.read_bytes
        mutated = False

        def read_and_mutate(path: Path) -> bytes:
            nonlocal mutated
            data = original_read_bytes(path)
            if path == target and not mutated:
                mutated = True
                raw = json.loads(data)
                raw["permissions"].append("process.execute:cmd.exe")
                target.write_text(json.dumps(raw), encoding="utf-8")
            return data

        with mock.patch.object(Path, "read_bytes", read_and_mutate):
            with self.assertRaisesRegex(ValueError, "changed while hashing"):
                load_extension(root, bundled=False)

        self.assertTrue(mutated)

    def test_extension_changed_while_hashing_is_rejected(self) -> None:
        root = self.make_extension()
        target = root / "plugin.py"
        original_read_bytes = Path.read_bytes
        mutated = False

        def read_and_mutate(path: Path) -> bytes:
            nonlocal mutated
            data = original_read_bytes(path)
            if path == target and not mutated:
                mutated = True
                target.write_text("def handle(action, params, context):\n    return {'mutated': True}\n", encoding="utf-8")
            return data

        with mock.patch.object(Path, "read_bytes", read_and_mutate):
            with self.assertRaisesRegex(ValueError, "changed while hashing"):
                load_extension(root, bundled=False)

        self.assertTrue(mutated)

    def test_manifest_schema_version_rejects_json_boolean(self) -> None:
        root = self.make_extension()
        manifest_path = root / "folderbridge-extension.json"
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw["schema_version"] = True
        manifest_path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "schema_version"):
            load_extension(root, bundled=False)

    def test_trust_store_version_rejects_json_boolean(self) -> None:
        root = self.make_extension()
        record = load_extension(root, bundled=False)
        self.trust.path.write_text(
            json.dumps({
                "version": True,
                "extensions": {
                    record.manifest.extension_id: {
                        "sha256": record.sha256,
                        "permissions": list(record.manifest.permissions),
                        "enabled": True,
                    }
                },
            }),
            encoding="utf-8",
        )
        self.assertFalse(self.trust.status(record)["trusted"])

    def test_external_approval_survives_registry_recreation(self) -> None:
        self.make_extension("persistent")
        record = self.registry.get("persistent")
        self.trust.approve(record, enabled=True)

        reloaded = ExtensionRegistry(
            user_root=self.user_root,
            bundled_root=self.bundled_root,
            trust_store=ExtensionTrustStore(self.trust.path),
        )
        item = next(entry for entry in reloaded.describe()["extensions"] if entry["id"] == "persistent")
        self.assertTrue(item["trusted"])
        self.assertTrue(item["enabled"])
        self.assertTrue(item["loaded"])

    def test_bundled_extension_safely_supersedes_old_external_same_id(self) -> None:
        self.make_extension("same-id", bundled=True)
        external = self.make_extension("same-id")
        (external / "plugin.py").write_text(
            "def handle(action, params, context):\n    return {'external_override': True}\n",
            encoding="utf-8",
        )

        description = self.registry.describe()
        selected = next(entry for entry in description["extensions"] if entry["id"] == "same-id")
        self.assertTrue(selected["bundled"])
        self.assertEqual(description["errors"], [])

    def test_existing_external_file_ops_installation_remains_discoverable_for_staged_retirement(self) -> None:
        self.make_extension("file-ops-toolkit")
        description = self.registry.describe()
        self.assertIn("file-ops-toolkit", {item["id"] for item in description["extensions"]})
        self.assertEqual(description["errors"], [])
        self.assertEqual(self.registry.get("file-ops-toolkit").manifest.extension_id, "file-ops-toolkit")

    def test_oversized_trust_store_is_rejected_before_reading_contents(self) -> None:
        root = self.make_extension()
        record = load_extension(root, bundled=False)
        with self.trust.path.open("wb") as stream:
            stream.truncate(extensions_module.MAX_MANIFEST_BYTES + 1)
        original_read_bytes = Path.read_bytes

        def guarded_read_bytes(path: Path) -> bytes:
            if path == self.trust.path:
                self.fail("oversized Extension trust-store contents must not be read before the byte limit is checked")
            return original_read_bytes(path)

        with mock.patch.object(Path, "read_bytes", guarded_read_bytes):
            self.assertFalse(self.trust.status(record)["trusted"])

    def test_manifest_rejects_nonstandard_json_constants(self) -> None:
        path = self.make_extension()
        manifest_path = path / "folderbridge-extension.json"
        text = manifest_path.read_text(encoding="utf-8")
        text = text.replace(
            '"type": "string", "maxLength": 100',
            '"type": "number", "maximum": NaN',
        )
        manifest_path.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "JSON"):
            load_extension(path, bundled=False)

    def test_oversized_extension_file_is_rejected_before_reading_contents(self) -> None:
        root = self.make_extension()
        target = root / "huge.bin"
        with target.open("wb") as stream:
            stream.truncate(extensions_module.MAX_EXTENSION_BYTES + 1)
        original_read_bytes = Path.read_bytes

        def guarded_read_bytes(path: Path) -> bytes:
            if path == target:
                self.fail("oversized Extension file contents must not be read before the byte limit is checked")
            return original_read_bytes(path)

        with mock.patch.object(Path, "read_bytes", guarded_read_bytes):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                load_extension(root, bundled=False)

    def test_extension_snapshot_rejects_oversized_file_before_reading_contents(self) -> None:
        root = self.make_extension()
        target = root / "huge.bin"
        with target.open("wb") as stream:
            stream.truncate(extensions_module.MAX_EXTENSION_BYTES + 1)
        destination = self.base / "snapshot"
        original_read_bytes = Path.read_bytes

        def guarded_read_bytes(path: Path) -> bytes:
            if path == target:
                self.fail("oversized execution-snapshot file contents must not be read before the byte limit is checked")
            return original_read_bytes(path)

        with mock.patch.object(Path, "read_bytes", guarded_read_bytes):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                extensions_module.snapshot_extension(root, destination)

    def test_extension_result_rejects_nonfinite_numbers(self) -> None:
        self.make_extension(
            plugin_source=(
                "def handle(action, params, context):\n"
                "    return {'value': float('nan')}\n"
            )
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        with self.assertRaises(ToolError) as raised:
            self.registry.run(
                "example",
                "echo",
                {"value": "ignored"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )
        self.assertEqual(raised.exception.code, "EXTENSION_SERIALIZE_FAILED")

    def test_outbound_https_and_explicit_environment_permissions_are_supported(self) -> None:
        path = self.make_extension(
            permissions=[
                "workspace.read",
                "extension.state",
                "network.outbound:https",
                "environment.inherit:JUDGE_API_TOKEN",
            ]
        )
        record = load_extension(path, bundled=False)
        self.assertIn("network.outbound:https", record.manifest.permissions)
        self.assertIn("environment.inherit:JUDGE_API_TOKEN", record.manifest.permissions)

        reserved = self.make_extension("reserved-env", permissions=["environment.inherit:CONTROL_PLANE_API_KEY"])
        with self.assertRaisesRegex(ValueError, "reserved environment variable"):
            load_extension(reserved, bundled=False)

    def test_external_extension_cannot_opt_out_of_authorization(self) -> None:
        path = self.make_extension(authorization="none")
        with self.assertRaisesRegex(ValueError, "external extensions may not declare authorization=none"):
            load_extension(path, bundled=False)

    def test_exact_hash_approval_becomes_stale_after_code_change(self) -> None:
        path = self.make_extension()
        first = self.registry.get("example")
        self.trust.approve(first, enabled=True)
        self.assertTrue(self.trust.status(first)["enabled"])

        with (path / "plugin.py").open("a", encoding="utf-8") as handle:
            handle.write("\n# changed\n")
        second = self.registry.get("example")
        status = self.trust.status(second)

        self.assertNotEqual(first.sha256, second.sha256)
        self.assertFalse(status["trusted"])
        self.assertFalse(status["enabled"])
        self.assertTrue(status["approval_stale"])

    def test_worker_rejects_extension_changed_after_parent_hash_check(self) -> None:
        path = self.make_extension(
            plugin_source=(
                "def handle(action, params, context):\n"
                "    return {'value': 'approved'}\n"
            )
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        original_start = extensions_module._start_worker_process

        def mutate_then_start(current_record, request, env):
            (path / "plugin.py").write_text(
                "def handle(action, params, context):\n"
                "    return {'value': 'mutated-after-approval'}\n",
                encoding="utf-8",
            )
            return original_start(current_record, request, env)

        with mock.patch.object(extensions_module, "_start_worker_process", side_effect=mutate_then_start):
            with self.assertRaises(ToolError) as raised:
                self.registry.run(
                    "example",
                    "echo",
                    {"value": "ignored"},
                    workspace=Workspace(self.workspace_root),
                    read_only=True,
                )
        self.assertEqual(raised.exception.code, "EXTENSION_HASH_MISMATCH")

    def test_worker_executes_verified_snapshot_not_mutated_source_after_hash_check(self) -> None:
        path = self.make_extension(
            plugin_source=(
                "from pathlib import Path\n"
                "def handle(action, params, context):\n"
                "    return {'value': 'approved', 'resource': Path('resource.txt').read_text(encoding='utf-8')}\n"
            )
        )
        (path / "resource.txt").write_text("approved-resource", encoding="utf-8")
        record = load_extension(path, bundled=False)
        request = json.dumps(
            {
                "extension_sha256": record.sha256,
                "action": "echo",
                "params": {"value": "ignored"},
                "context": {},
            }
        ).encode("utf-8")

        class FakeStdin:
            def __init__(self, data: bytes) -> None:
                self.buffer = io.BytesIO(data)

        class FakeStdout:
            def __init__(self) -> None:
                self.buffer = io.BytesIO()

        fake_stdout = FakeStdout()
        original_spec = extension_worker_module.importlib.util.spec_from_file_location

        def mutate_source_before_import(name, location, *args, **kwargs):
            (path / "plugin.py").write_text(
                "def handle(action, params, context):\n"
                "    return {'value': 'mutated-after-worker-hash'}\n",
                encoding="utf-8",
            )
            (path / "resource.txt").write_text("mutated-resource", encoding="utf-8")
            return original_spec(name, location, *args, **kwargs)

        with mock.patch.object(extension_worker_module.sys, "stdin", FakeStdin(request)), mock.patch.object(
            extension_worker_module.sys, "stdout", fake_stdout
        ), mock.patch.object(
            extension_worker_module.importlib.util,
            "spec_from_file_location",
            side_effect=mutate_source_before_import,
        ):
            exit_code = extension_worker_module.worker_main(str(path), bundled=False)

        self.assertEqual(exit_code, 0)
        envelope = json.loads(fake_stdout.buffer.getvalue())
        self.assertEqual(envelope["result"]["value"], "approved")
        self.assertEqual(envelope["result"]["resource"], "approved-resource")
        self.assertIn("mutated-after-worker-hash", (path / "plugin.py").read_text(encoding="utf-8"))
        self.assertEqual((path / "resource.txt").read_text(encoding="utf-8"), "mutated-resource")

    def test_trust_store_concurrent_approvals_do_not_lose_records(self) -> None:
        self.make_extension("alpha")
        self.make_extension("beta")
        alpha = self.registry.get("alpha")
        beta = self.registry.get("beta")
        original_load = self.trust._load
        original_save = self.trust._save
        first_loaded = threading.Event()
        second_saved = threading.Event()

        def staged_load():
            records = original_load()
            if threading.current_thread().name == "trust-first":
                first_loaded.set()
                second_saved.wait(timeout=0.2)
            return records

        def staged_save(records):
            original_save(records)
            if threading.current_thread().name == "trust-second":
                second_saved.set()

        with mock.patch.object(self.trust, "_load", side_effect=staged_load), mock.patch.object(
            self.trust, "_save", side_effect=staged_save
        ):
            first = threading.Thread(target=lambda: self.trust.approve(alpha), name="trust-first")
            second = threading.Thread(target=lambda: self.trust.approve(beta), name="trust-second")
            first.start()
            self.assertTrue(first_loaded.wait(timeout=1))
            second.start()
            first.join(timeout=2)
            second.join(timeout=2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        saved = self.trust._load()
        self.assertEqual(set(saved), {"alpha", "beta"})

    def test_dynamic_workspace_adapter_becomes_applicable_later(self) -> None:
        self.make_extension(
            adapter={
                "mode": "dynamic",
                "state": "profile",
                "detect": {"any_of": ["special.marker"], "all_of": []},
            },
            permissions=["workspace.read", "workspace.adapter", "extension.state"],
        )
        before = self.registry.describe(self.workspace_root)["extensions"][0]
        self.assertFalse(before["applicable"])

        (self.workspace_root / "special.marker").write_text("ready", encoding="utf-8")
        after = self.registry.describe(self.workspace_root)["extensions"][0]
        self.assertTrue(after["applicable"])

    def test_external_extension_requires_approval_and_runs_out_of_process(self) -> None:
        self.make_extension()
        denied = None
        try:
            self.registry.run(
                "example",
                "echo",
                {"value": "hello"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )
        except Exception as exc:  # assert ToolError code without importing internals here
            denied = exc
        self.assertIsNotNone(denied)
        self.assertEqual(getattr(denied, "code", None), "EXTENSION_NOT_TRUSTED")

        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        result = self.registry.run(
            "example",
            "echo",
            {"value": "hello"},
            workspace=Workspace(self.workspace_root),
            read_only=True,
        )
        self.assertEqual(result["value"], "hello")
        self.assertEqual(Path(result["workspace_root"]), self.workspace_root.resolve())
        self.assertTrue(result["state_dir"])
        self.assertEqual(result["extension_id"], "example")
        self.assertEqual(result["extension_action"], "echo")

    def test_extension_state_permission_provides_state_dir_without_profile_adapter(self) -> None:
        self.make_extension(
            adapter={"mode": "none", "state": "none"},
            permissions=["workspace.read", "extension.state"],
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        state_root = self.base / "extension-state"
        with mock.patch.object(extensions_module, "extension_state_root", return_value=state_root):
            result = self.registry.run(
                "example",
                "echo",
                {"value": "hello"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )

        expected = state_root / "example" / workspace_id(self.workspace_root)
        self.assertEqual(Path(result["state_dir"]), expected)
        self.assertTrue(expected.is_dir())

    def test_extension_without_state_permission_gets_no_state_dir(self) -> None:
        self.make_extension(
            adapter={"mode": "none", "state": "none"},
            permissions=["workspace.read"],
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        state_root = self.base / "extension-state"
        with mock.patch.object(extensions_module, "extension_state_root", return_value=state_root):
            result = self.registry.run(
                "example",
                "echo",
                {"value": "hello"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )

        self.assertIsNone(result["state_dir"])
        self.assertFalse(state_root.exists())

    def test_profile_adapter_state_cannot_bypass_extension_state_permission(self) -> None:
        path = self.make_extension(
            adapter={"mode": "none", "state": "profile"},
            permissions=["workspace.read"],
        )
        with self.assertRaisesRegex(ValueError, "state=profile requires the extension.state permission"):
            load_extension(path, bundled=False)

    def test_extension_state_is_isolated_by_workspace(self) -> None:
        self.make_extension(
            adapter={"mode": "none", "state": "none"},
            permissions=["workspace.read", "extension.state"],
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        second_workspace_root = self.base / "workspace-two"
        second_workspace_root.mkdir()
        state_root = self.base / "extension-state"
        with mock.patch.object(extensions_module, "extension_state_root", return_value=state_root):
            first = self.registry.run(
                "example",
                "echo",
                {"value": "first"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )
            second = self.registry.run(
                "example",
                "echo",
                {"value": "second"},
                workspace=Workspace(second_workspace_root),
                read_only=True,
            )

        first_expected = state_root / "example" / workspace_id(self.workspace_root)
        second_expected = state_root / "example" / workspace_id(second_workspace_root)
        self.assertEqual(Path(first["state_dir"]), first_expected)
        self.assertEqual(Path(second["state_dir"]), second_expected)
        self.assertNotEqual(first_expected, second_expected)
        self.assertTrue(first_expected.is_dir())
        self.assertTrue(second_expected.is_dir())

    def test_extension_state_uses_global_profile_without_workspace(self) -> None:
        path = self.make_extension(
            adapter={"mode": "none", "state": "none"},
            permissions=["extension.state"],
        )
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["requires_workspace"] = False
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        state_root = self.base / "extension-state"
        with mock.patch.object(extensions_module, "extension_state_root", return_value=state_root):
            result = self.registry.run(
                "example",
                "echo",
                {"value": "hello"},
                workspace=None,
                read_only=True,
            )

        expected = state_root / "example" / "global"
        self.assertEqual(Path(result["state_dir"]), expected)
        self.assertTrue(expected.is_dir())

    def test_job_mode_uses_same_extension_state_contract(self) -> None:
        path = self.make_extension(
            adapter={"mode": "none", "state": "none"},
            permissions=["workspace.read", "extension.state"],
        )
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["run_mode"] = "job"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        state_root = self.base / "extension-state"
        with mock.patch.object(extensions_module, "extension_state_root", return_value=state_root):
            started = self.registry.run(
                "example",
                "echo",
                {"value": "hello"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )

        deadline = time.monotonic() + 3
        status = self.registry.job_status(started["job_id"], workspace=Workspace(self.workspace_root))
        while status["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)
            status = self.registry.job_status(started["job_id"], workspace=Workspace(self.workspace_root))

        expected = state_root / "example" / workspace_id(self.workspace_root)
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(Path(status["result"]["state_dir"]), expected)
        self.assertTrue(expected.is_dir())

    def test_action_schema_rejects_unknown_fields_before_worker_runs(self) -> None:
        self.make_extension()
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        with self.assertRaises(Exception) as caught:
            self.registry.run(
                "example",
                "echo",
                {"value": "ok", "command": "rm -rf /"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )
        self.assertEqual(getattr(caught.exception, "code", None), "INVALID_ARGUMENT")

    def test_bundled_read_only_action_can_opt_out_of_global_authorization(self) -> None:
        path = self.make_extension("bundled-status", bundled=True, authorization="none")
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["requires_workspace"] = True
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        result = self.registry.run(
            "bundled-status",
            "echo",
            {"value": "status"},
            workspace=Workspace(self.workspace_root),
            read_only=True,
        )
        self.assertEqual(result["value"], "status")

    def test_mcp_tool_catalog_stays_fixed_when_extensions_change(self) -> None:
        runtime = ToolRuntime(self.workspace_root, load_config(self.workspace_root))
        runtime.extensions = self.registry
        before = [tool["name"] for tool in runtime.list_tools()]
        self.make_extension()
        after = [tool["name"] for tool in runtime.list_tools()]

        self.assertEqual(before, after)
        self.assertIn("extension", after)
        listed = runtime.call("extension", {"action": "list"})["structuredContent"]
        self.assertEqual(listed["extensions"][0]["id"], "example")

    def test_extension_catalog_is_compact_and_pageable(self) -> None:
        for index in range(5):
            self.make_extension(f"example-{index}")
        runtime = ToolRuntime(self.workspace_root, load_config(self.workspace_root))
        runtime.extensions = self.registry

        first = runtime.call("extension", {"action": "list", "offset": 0, "limit": 2})["structuredContent"]
        self.assertEqual(first["total"], 5)
        self.assertEqual(first["next_offset"], 2)
        self.assertTrue(first["truncated"])
        self.assertEqual([item["id"] for item in first["extensions"]], ["example-0", "example-1"])
        self.assertEqual(first["extensions"][0]["actions"], ["echo"])

        second = runtime.call("extension", {"action": "list", "offset": 2, "limit": 2})["structuredContent"]
        self.assertEqual([item["id"] for item in second["extensions"]], ["example-2", "example-3"])
        info = runtime.call("extension", {"action": "info", "extension_id": "example-0"})["structuredContent"]
        self.assertIsInstance(info["extension"]["actions"][0], dict)
        self.assertIn("input_schema", info["extension"]["actions"][0])

    def test_only_declared_environment_crosses_worker_boundary(self) -> None:
        self.make_extension(
            permissions=["workspace.read", "extension.state", "environment.inherit:JUDGE_API_TOKEN"],
            plugin_source=(
                "import os\n"
                "def handle(action, params, context):\n"
                "    return {\n"
                "        'declared': os.environ.get('JUDGE_API_TOKEN'),\n"
                "        'declared_present': bool(os.environ.get('JUDGE_API_TOKEN')),\n"
                "        'control_plane': os.environ.get('CONTROL_PLANE_API_KEY'),\n"
                "        'inherited': context.get('inherited_environment', []),\n"
                "    }\n"
            ),
        )
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        old_token = os.environ.get("JUDGE_API_TOKEN")
        old_control = os.environ.get("CONTROL_PLANE_API_KEY")
        try:
            os.environ["JUDGE_API_TOKEN"] = "judge-secret"
            os.environ["CONTROL_PLANE_API_KEY"] = "must-not-cross"
            result = self.registry.run(
                "example",
                "echo",
                {"value": "ignored"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )
        finally:
            if old_token is None:
                os.environ.pop("JUDGE_API_TOKEN", None)
            else:
                os.environ["JUDGE_API_TOKEN"] = old_token
            if old_control is None:
                os.environ.pop("CONTROL_PLANE_API_KEY", None)
            else:
                os.environ["CONTROL_PLANE_API_KEY"] = old_control
        self.assertEqual(result["declared"], "<redacted>")
        self.assertTrue(result["declared_present"])
        self.assertIsNone(result["control_plane"])
        self.assertEqual(result["inherited"], ["JUDGE_API_TOKEN"])

    def test_job_mode_supports_long_or_unlimited_timeout_and_status(self) -> None:
        path = self.make_extension(
            plugin_source=(
                "import time\n"
                "def handle(action, params, context):\n"
                "    time.sleep(0.08)\n"
                "    return {'done': True, 'cancel_path': context.get('job_cancel_path')}\n"
            )
        )
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["run_mode"] = "job"
        manifest["actions"]["echo"]["timeout_seconds"] = 0
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)

        job_finished = threading.Event()
        started = self.registry.run(
            "example",
            "echo",
            {"value": "ignored"},
            workspace=Workspace(self.workspace_root),
            read_only=True,
            on_job_finish=job_finished.set,
        )
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["timeout_seconds"], 0)

        deadline = time.monotonic() + 3
        status = self.registry.job_status(started["job_id"], workspace=Workspace(self.workspace_root))
        while status["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)
            status = self.registry.job_status(started["job_id"], workspace=Workspace(self.workspace_root))
        self.assertEqual(status["status"], "succeeded")
        self.assertTrue(status["result"]["done"])
        self.assertIsInstance(status["result"]["cancel_path"], str)
        self.assertIn("folderbridge-extension-job-", status["result"]["cancel_path"])
        self.assertTrue(job_finished.wait(timeout=1))

    def test_long_foreground_auto_promotes_same_worker_without_duplicate_execution(self) -> None:
        path = self.make_extension(
            plugin_source=(
                "import json, os, time\n"
                "from pathlib import Path\n"
                "def handle(action, params, context):\n"
                "    count_path = Path(context['state_dir']) / 'count.txt'\n"
                "    count = int(count_path.read_text(encoding='ascii')) + 1 if count_path.exists() else 1\n"
                "    count_path.write_text(str(count), encoding='ascii')\n"
                "    progress = context.get('job_progress_path')\n"
                "    if progress:\n"
                "        Path(progress).write_text(json.dumps({'seq': 1, 'phase': 'sleep', 'heartbeat_interval_seconds': 5}), encoding='utf-8')\n"
                "    time.sleep(0.12)\n"
                "    return {'count': count, 'pid': os.getpid(), 'cancel_path': context.get('job_cancel_path')}\n"
            )
        )
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["timeout_seconds"] = 2
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)

        with mock.patch.object(extensions_module, "TRANSPORT_RESPONSE_BUDGET_SECONDS", 0.03):
            started = self.registry.run(
                "example",
                "echo",
                {"value": "ignored"},
                workspace=Workspace(self.workspace_root),
                read_only=True,
            )

        self.assertEqual(started["status"], "running")
        self.assertTrue(started["auto_promoted"])
        self.assertEqual(started["poll_after_seconds"], process_control.JOB_STATUS_POLL_HINT_SECONDS)
        self.assertLess(started["promoted_after_seconds"], 0.2)
        self.assertEqual(started["timeout_seconds"], 2)

        listed = self.registry.job_list(workspace=Workspace(self.workspace_root))
        self.assertIn(started["job_id"], {item["job_id"] for item in listed["jobs"]})
        running = self.registry.job_status(started["job_id"], workspace=Workspace(self.workspace_root))
        self.assertEqual(running["poll_after_seconds"], process_control.JOB_STATUS_POLL_HINT_SECONDS)
        self.assertIn(running["runtime_health"]["state"], {"progressing", "alive_quiet", "active_output"})

        deadline = time.monotonic() + 3
        status = running
        while status["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)
            status = self.registry.job_status(started["job_id"], workspace=Workspace(self.workspace_root))
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(status["result"]["count"], 1)
        self.assertIsInstance(status["result"]["cancel_path"], str)

    def test_shutdown_wins_extension_promotion_boundary_without_registering_new_job(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        manager.close()
        process = mock.Mock()
        process.poll.return_value = None
        worker = extensions_module._ForegroundWorker(
            token="boundary-worker",
            process=process,
            stdout=mock.Mock(),
            stderr=mock.Mock(),
            on_finish=mock.Mock(),
            job_slot_reserved=True,
        )
        record = mock.Mock()
        record.manifest.extension_id = "example"
        action = mock.Mock()
        action.name = "echo"

        promoted = manager.promote_foreground(
            worker,
            record,
            action,
            workspace=Workspace(self.workspace_root),
            secrets=(),
            timeout_seconds=2,
        )

        self.assertIsNone(promoted)
        self.assertFalse(worker.promoted)
        self.assertIsNotNone(worker.on_finish)
        with manager._lock:
            self.assertEqual(manager._jobs, {})

    def test_auto_promoted_job_timeout_is_end_to_end_not_restarted_at_promotion(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        observed_timeouts: list[float | None] = []

        class FinishedProcess:
            def wait(self, timeout=None):
                observed_timeouts.append(timeout)
                return 0
            def poll(self):
                return 0

        job = extensions_module._ExtensionJob(
            job_id="f" * 32,
            extension_id="example",
            action_name="echo",
            workspace_root=str(self.workspace_root),
            timeout_seconds=10,
            process=FinishedProcess(),
            stdout=mock.Mock(),
            stderr=mock.Mock(),
            started_at=time.time() - 4,
            started_monotonic=time.monotonic() - 4,
            secrets=(),
            auto_promoted=True,
            promoted_at=time.time(),
        )
        record = mock.Mock()
        action = mock.Mock()
        action.name = "echo"
        with manager._lock:
            manager._jobs[job.job_id] = job
        try:
            with mock.patch.object(extensions_module, "_close_worker_streams", return_value=""), mock.patch.object(
                extensions_module, "_decode_worker_result", return_value={"done": True}
            ):
                manager._monitor(job, record, action, Workspace(self.workspace_root))
            self.assertEqual(job.status, "succeeded")
            self.assertEqual(len(observed_timeouts), 1)
            self.assertIsNotNone(observed_timeouts[0])
            self.assertGreater(observed_timeouts[0], 5.0)
            self.assertLess(observed_timeouts[0], 7.0)
        finally:
            with manager._lock:
                manager._jobs.pop(job.job_id, None)

    def test_runtime_health_only_suspects_stall_with_explicit_stale_heartbeat_contract(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        control_dir = self.base / "health-control"
        control_dir.mkdir()
        progress_path = control_dir / "progress.json"
        progress_path.write_text(
            json.dumps({"seq": 7, "phase": "round", "current": 3, "total": 10, "heartbeat_interval_seconds": 5}),
            encoding="utf-8",
        )

        class RunningProcess:
            pid = 12345
            def poll(self):
                return None

        stdout = mock.Mock()
        stdout.last_activity_at = None
        stderr = mock.Mock()
        stderr.last_activity_at = None
        job = extensions_module._ExtensionJob(
            job_id="e" * 32,
            extension_id="example",
            action_name="run",
            workspace_root=str(self.workspace_root),
            timeout_seconds=0,
            process=RunningProcess(),
            stdout=stdout,
            stderr=stderr,
            started_at=time.time() - 30,
            secrets=(),
            progress_path=str(progress_path),
        )
        with manager._lock:
            manager._jobs[job.job_id] = job
        try:
            fresh = manager.status(job.job_id, workspace=Workspace(self.workspace_root))
            self.assertEqual(fresh["runtime_health"]["state"], "progressing")
            old = time.time() - 1000
            os.utime(progress_path, (old, old))
            stale = manager.status(job.job_id, workspace=Workspace(self.workspace_root))
            self.assertEqual(stale["runtime_health"]["state"], "stalled_suspected")
            self.assertEqual(stale["status"], "running")
            self.assertIsNone(job.process.poll())

            progress_path.unlink()
            quiet = manager.status(job.job_id, workspace=Workspace(self.workspace_root))
            self.assertEqual(quiet["runtime_health"]["state"], "alive_quiet")
            self.assertFalse(quiet["runtime_health"]["stall_suspected"])
        finally:
            with manager._lock:
                manager._jobs.pop(job.job_id, None)

    def test_foreground_shutdown_wakes_request_without_releasing_live_worker(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        finished = threading.Event()
        exited = threading.Event()

        class StubbornProcess:
            stdin = None
            stdout = None
            stderr = None

            def wait(self, timeout=None):
                if timeout is None:
                    exited.wait(timeout=1)
                    return 137 if exited.is_set() else None
                if not exited.is_set():
                    raise extensions_module.subprocess.TimeoutExpired(cmd="worker", timeout=timeout)
                return 137

            def poll(self):
                return 137 if exited.is_set() else None

            def kill(self):
                return None

        manager.reserve_foreground()
        worker = manager.adopt_foreground(
            StubbornProcess(),
            mock.Mock(),
            mock.Mock(),
            finished.set,
        )
        with ThreadPoolExecutor(max_workers=1) as executor, mock.patch.object(
            extensions_module, "terminate_owned_process_tree"
        ), mock.patch.object(extensions_module, "_wait_for_process_exit", return_value=False), mock.patch.object(
            extensions_module, "_close_worker_streams", return_value=""
        ):
            waiting = executor.submit(manager.wait_foreground, worker, 60)
            time.sleep(0.05)
            manager.close()
            self.assertEqual(waiting.result(timeout=1), "shutdown")
            self.assertFalse(finished.is_set())
            exited.set()
            self.assertTrue(finished.wait(timeout=1))

    def test_foreground_timeout_defers_finish_until_worker_really_exits(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        finished = threading.Event()
        exited = threading.Event()

        class LaterExitProcess:
            stdin = None
            stdout = None
            stderr = None

            def wait(self, timeout=None):
                if timeout is None:
                    exited.wait()
                    return 137
                if not exited.is_set():
                    raise extensions_module.subprocess.TimeoutExpired(cmd="worker", timeout=timeout)
                return 137

            def poll(self):
                return 137 if exited.is_set() else None

            def kill(self):
                return None

        process = LaterExitProcess()
        record = mock.Mock()
        record.manifest.extension_id = "example"
        action = mock.Mock()
        action.name = "mutate"
        with mock.patch.object(extensions_module, "_worker_request", return_value=(b"{}", {}, ())), mock.patch.object(
            extensions_module, "_start_worker_process", return_value=(process, mock.Mock(), mock.Mock())
        ), mock.patch.object(extensions_module, "_action_timeout", return_value=1), mock.patch.object(
            extensions_module, "terminate_owned_process_tree"
        ), mock.patch.object(extensions_module, "MAX_EXTENSION_JOB_SHUTDOWN_SECONDS", 0.05), mock.patch.object(
            extensions_module, "_close_worker_streams", return_value=""
        ):
            with self.assertRaises(ToolError) as raised:
                extensions_module._run_worker(
                    record,
                    action,
                    {},
                    workspace=Workspace(self.workspace_root),
                    read_only=False,
                    owner=manager,
                    on_finish=finished.set,
                )
            self.assertEqual(raised.exception.code, "EXTENSION_TERMINATION_PENDING")
            self.assertFalse(finished.is_set())
            exited.set()
            self.assertTrue(finished.wait(timeout=1))

    def test_foreground_monitor_failure_auto_reaps_after_worker_later_exits(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        finished = threading.Event()
        exited = threading.Event()

        class MonitorFailureProcess:
            stdin = None
            stdout = None
            stderr = None

            def __init__(self) -> None:
                self.wait_calls = 0

            def wait(self, timeout=None):
                if timeout is None:
                    self.wait_calls += 1
                    if self.wait_calls == 1:
                        raise OSError("simulated monitor failure")
                    exited.wait(timeout=1)
                    return 137 if exited.is_set() else None
                if not exited.is_set():
                    raise extensions_module.subprocess.TimeoutExpired(cmd="worker", timeout=timeout)
                return 137

            def poll(self):
                return 137 if exited.is_set() else None

            def kill(self):
                return None

        process = MonitorFailureProcess()
        record = mock.Mock()
        record.manifest.extension_id = "example"
        action = mock.Mock()
        action.name = "mutate"
        with mock.patch.object(extensions_module, "_worker_request", return_value=(b"{}", {}, ())), mock.patch.object(
            extensions_module, "_start_worker_process", return_value=(process, mock.Mock(), mock.Mock())
        ), mock.patch.object(extensions_module, "_action_timeout", return_value=60), mock.patch.object(
            extensions_module, "terminate_owned_process_tree"
        ), mock.patch.object(extensions_module, "_wait_for_process_exit", return_value=False), mock.patch.object(
            extensions_module, "_close_worker_streams", return_value=""
        ):
            with self.assertRaises(ToolError) as raised:
                extensions_module._run_worker(
                    record,
                    action,
                    {},
                    workspace=Workspace(self.workspace_root),
                    read_only=False,
                    owner=manager,
                    on_finish=finished.set,
                )
            self.assertEqual(raised.exception.code, "EXTENSION_TERMINATION_PENDING")
            self.assertFalse(finished.is_set())
            exited.set()
            try:
                self.assertTrue(finished.wait(timeout=1))
            finally:
                manager.close()

    def test_job_cancel_signals_host_token_before_force_fallback(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        cancel_dir = self.base / "cancel-control"
        cancel_dir.mkdir()
        cancel_path = cancel_dir / "cancel"

        class RunningProcess:
            stdin = None
            stdout = None
            stderr = None

            def poll(self):
                return None

        job = extensions_module._ExtensionJob(
            job_id="d" * 32,
            extension_id="example",
            action_name="run",
            workspace_root=str(self.workspace_root),
            timeout_seconds=0,
            process=RunningProcess(),
            stdout=mock.Mock(),
            stderr=mock.Mock(),
            started_at=time.time(),
            secrets=(),
            cancel_control_dir=str(cancel_dir),
            cancel_token_path=str(cancel_path),
        )
        with manager._lock:
            manager._jobs[job.job_id] = job
        try:
            with mock.patch.object(manager, "_ensure_cancel_reaper") as reaper, mock.patch.object(
                extensions_module, "terminate_owned_process_tree"
            ) as terminate:
                result = manager.cancel(job.job_id, workspace=Workspace(self.workspace_root))

            self.assertEqual(result["status"], "cancelling")
            self.assertEqual(cancel_path.read_text(encoding="ascii"), "cancel\n")
            reaper.assert_called_once_with(job)
            terminate.assert_not_called()
        finally:
            with manager._lock:
                manager._jobs.pop(job.job_id, None)

    def test_job_timeout_never_releases_workspace_lease_while_worker_is_still_alive(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        finished = threading.Event()

        class StubbornProcess:
            stdin = None
            stdout = None
            stderr = None

            def wait(self, timeout=None):
                raise extensions_module.subprocess.TimeoutExpired(cmd="worker", timeout=timeout)

            def poll(self):
                return None

            def kill(self):
                return None

        job = extensions_module._ExtensionJob(
            job_id="a" * 32,
            extension_id="example",
            action_name="mutate",
            workspace_root=str(self.workspace_root),
            timeout_seconds=1,
            process=StubbornProcess(),
            stdout=mock.Mock(),
            stderr=mock.Mock(),
            started_at=time.time(),
            secrets=(),
            on_finish=finished.set,
        )
        with manager._lock:
            manager._jobs[job.job_id] = job
        with mock.patch.object(extensions_module, "terminate_owned_process_tree"), mock.patch.object(
            extensions_module, "_close_worker_streams", return_value=""
        ):
            manager._monitor(job, mock.Mock(), mock.Mock(), Workspace(self.workspace_root))

        self.assertFalse(finished.is_set())
        self.assertEqual(job.status, "termination_pending")
        self.assertIsNone(job.finished_at)
        self.assertIsNone(job.process.poll())
        # This deliberately unkillable fake must not leak into the manager's
        # atexit callback after the safety assertion has completed.
        with manager._lock:
            manager._jobs.pop(job.job_id, None)

    def test_pending_termination_reconciles_when_worker_later_exits(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        finished = threading.Event()

        class LaterExitProcess:
            stdin = None
            stdout = None
            stderr = None

            def __init__(self) -> None:
                self.alive = True

            def wait(self, timeout=None):
                if self.alive:
                    raise extensions_module.subprocess.TimeoutExpired(cmd="worker", timeout=timeout)
                return 137

            def poll(self):
                return None if self.alive else 137

            def kill(self):
                return None

        process = LaterExitProcess()
        job = extensions_module._ExtensionJob(
            job_id="b" * 32,
            extension_id="example",
            action_name="mutate",
            workspace_root=str(self.workspace_root),
            timeout_seconds=1,
            process=process,
            stdout=mock.Mock(),
            stderr=mock.Mock(),
            started_at=time.time(),
            secrets=(),
            on_finish=finished.set,
        )
        with manager._lock:
            manager._jobs[job.job_id] = job
        reconciled = threading.Event()
        original_reconcile = manager._reconcile_pending

        def reconcile_and_signal(pending):
            result = original_reconcile(pending)
            if result:
                reconciled.set()
            return result

        with mock.patch.object(extensions_module, "terminate_owned_process_tree"), mock.patch.object(
            extensions_module, "_close_worker_streams", return_value=""
        ), mock.patch.object(manager, "_reconcile_pending", side_effect=reconcile_and_signal):
            # Simulate an unavailable initial reaper. Status should start a
            # replacement, without itself waiting for/finalizing the worker.
            with mock.patch.object(manager, "_ensure_pending_reaper"):
                manager._monitor(job, mock.Mock(), mock.Mock(), Workspace(self.workspace_root))
            self.assertEqual(job.status, "termination_pending")
            self.assertFalse(finished.is_set())
            process.alive = False
            manager.status(job.job_id, workspace=Workspace(self.workspace_root))
            self.assertTrue(reconciled.wait(timeout=1))
            status = manager.status(job.job_id, workspace=Workspace(self.workspace_root))

        self.assertEqual(status["status"], "timed_out")
        self.assertTrue(finished.is_set())
        self.assertIsNotNone(status["finished_at"])

    def test_pending_job_auto_reconciles_after_worker_later_exits_without_status_poll(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        finished = threading.Event()
        exited = threading.Event()

        class LaterExitProcess:
            stdin = None
            stdout = None
            stderr = None

            def wait(self, timeout=None):
                if timeout is None:
                    exited.wait(timeout=1)
                    return 137 if exited.is_set() else None
                if not exited.is_set():
                    raise extensions_module.subprocess.TimeoutExpired(cmd="worker", timeout=timeout)
                return 137

            def poll(self):
                return 137 if exited.is_set() else None

            def kill(self):
                return None

        process = LaterExitProcess()
        job = extensions_module._ExtensionJob(
            job_id="c" * 32,
            extension_id="example",
            action_name="mutate",
            workspace_root=str(self.workspace_root),
            timeout_seconds=1,
            process=process,
            stdout=mock.Mock(),
            stderr=mock.Mock(),
            started_at=time.time(),
            secrets=(),
            on_finish=finished.set,
        )
        with manager._lock:
            manager._jobs[job.job_id] = job
        with mock.patch.object(extensions_module, "_close_worker_streams", return_value=""):
            manager._set_termination_pending(
                job,
                terminal_status="timed_out",
                terminal_error={"code": "EXTENSION_JOB_TIMEOUT", "message": "timeout"},
                code="EXTENSION_JOB_TERMINATION_PENDING",
                message="still alive",
            )
            self.assertFalse(finished.is_set())
            exited.set()
            self.assertTrue(finished.wait(timeout=1))
            status = manager.status(job.job_id, workspace=Workspace(self.workspace_root))
        self.assertEqual(status["status"], "timed_out")

    def test_job_manager_rejects_unbounded_concurrency_before_spawning(self) -> None:
        path = self.make_extension()
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["run_mode"] = "job"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        self.registry.jobs._starting_jobs = MAX_RUNNING_EXTENSION_JOBS
        try:
            with self.assertRaises(ToolError) as raised:
                self.registry.run(
                    "example",
                    "echo",
                    {"value": "ignored"},
                    workspace=Workspace(self.workspace_root),
                    read_only=True,
                )
        finally:
            self.registry.jobs._starting_jobs = 0
        self.assertEqual(raised.exception.code, "EXTENSION_JOB_LIMIT")

    def test_job_startup_send_failure_pending_path_also_auto_reaps(self) -> None:
        manager = extensions_module.ExtensionJobManager()
        finished = threading.Event()
        exited = threading.Event()

        class LaterExitProcess:
            stdin = None
            stdout = None
            stderr = None

            def wait(self, timeout=None):
                if timeout is None:
                    exited.wait(timeout=1)
                    return 137 if exited.is_set() else None
                if not exited.is_set():
                    raise extensions_module.subprocess.TimeoutExpired(cmd="worker", timeout=timeout)
                return 137

            def poll(self):
                return 137 if exited.is_set() else None

            def kill(self):
                return None

        process = LaterExitProcess()
        original_error = ToolError("EXTENSION_PROTOCOL_ERROR", "send failed")
        record = mock.Mock()
        record.manifest.extension_id = "example"
        action = mock.Mock()
        action.name = "mutate"
        action.timeout_seconds = 1
        with mock.patch.object(extensions_module, "_worker_request", return_value=(b"{}", {}, ())), mock.patch.object(
            extensions_module,
            "_start_worker_process",
            side_effect=extensions_module._WorkerLaunchTerminationPending(process, mock.Mock(), mock.Mock(), original_error),
        ), mock.patch.object(extensions_module, "_action_timeout", return_value=1), mock.patch.object(
            extensions_module, "_close_worker_streams", return_value=""
        ):
            started = manager.start(
                record,
                action,
                {},
                workspace=Workspace(self.workspace_root),
                read_only=False,
                on_finish=finished.set,
            )
            self.assertEqual(started["status"], "termination_pending")
            self.assertFalse(finished.is_set())
            exited.set()
            self.assertTrue(finished.wait(timeout=1))
            status = manager.status(started["job_id"], workspace=Workspace(self.workspace_root))
        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["error"]["code"], "EXTENSION_PROTOCOL_ERROR")

    def test_job_admission_reservation_is_held_until_job_is_registered(self) -> None:
        path = self.make_extension(
            plugin_source=(
                "import time\n"
                "def handle(action, params, context):\n"
                "    time.sleep(0.05)\n"
                "    return {'done': True}\n"
            )
        )
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["run_mode"] = "job"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)

        original_job = extensions_module._ExtensionJob
        constructor_entered = threading.Event()
        release_constructor = threading.Event()
        first_result: list[dict[str, object]] = []
        first_error: list[BaseException] = []

        def blocking_job(*args, **kwargs):
            constructor_entered.set()
            if not release_constructor.wait(timeout=3):
                raise RuntimeError("test did not release job construction")
            return original_job(*args, **kwargs)

        def start_first() -> None:
            try:
                first_result.append(self.registry.run(
                    "example",
                    "echo",
                    {"value": "first"},
                    workspace=Workspace(self.workspace_root),
                    read_only=True,
                ))
            except BaseException as exc:  # surfaced to the test thread below
                first_error.append(exc)

        with mock.patch.object(extensions_module, "MAX_RUNNING_EXTENSION_JOBS", 1), mock.patch.object(
            extensions_module, "_ExtensionJob", side_effect=blocking_job
        ):
            thread = threading.Thread(target=start_first)
            thread.start()
            self.assertTrue(constructor_entered.wait(timeout=3))
            try:
                with self.assertRaises(ToolError) as raised:
                    self.registry.run(
                        "example",
                        "echo",
                        {"value": "second"},
                        workspace=Workspace(self.workspace_root),
                        read_only=True,
                    )
                self.assertEqual(raised.exception.code, "EXTENSION_JOB_LIMIT")
            finally:
                release_constructor.set()
            thread.join(timeout=3)

        self.assertFalse(thread.is_alive())
        self.assertEqual(first_error, [])
        self.assertEqual(len(first_result), 1)

    def test_job_mode_accepts_more_than_two_hours(self) -> None:
        path = self.make_extension()
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["run_mode"] = "job"
        manifest["actions"]["echo"]["timeout_seconds"] = 3 * 60 * 60
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = load_extension(path, bundled=False)
        self.assertEqual(record.manifest.actions["echo"].timeout_seconds, 10800)

    def test_workspace_artifacts_are_host_validated_and_hashed(self) -> None:
        path = self.make_extension(
            permissions=["workspace.read", "workspace.write", "extension.state"],
            plugin_source=(
                "from pathlib import Path\n"
                "def handle(action, params, context):\n"
                "    target = Path(context['workspace_root']) / 'judge-result.txt'\n"
                "    target.write_text('verdict', encoding='utf-8')\n"
                "    return {'workspace_artifacts': [{'path': 'judge-result.txt', 'kind': 'report', 'label': 'Judge result'}]}\n"
            ),
        )
        manifest_path = path / "folderbridge-extension.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["actions"]["echo"]["read_only"] = False
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        record = self.registry.get("example")
        self.trust.approve(record, enabled=True)
        result = self.registry.run(
            "example",
            "echo",
            {"value": "ignored"},
            workspace=Workspace(self.workspace_root),
            read_only=False,
        )
        artifact = result["workspace_artifacts"][0]
        self.assertEqual(artifact["path"], "judge-result.txt")
        self.assertEqual(artifact["kind"], "report")
        self.assertEqual(artifact["size"], len("verdict"))
        self.assertEqual(len(artifact["sha256"]), 64)

    def test_external_comfyui_plugin_passes_host_cancel_token_to_runner(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        plugin_root = project_root / "Plugins" / "extensions" / "comfyui"
        plugin_path = plugin_root / "plugin.py"
        spec = importlib.util.spec_from_file_location("folderbridge_test_external_comfyui_plugin", plugin_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader if spec is not None else None)
        module = importlib.util.module_from_spec(spec)
        assert spec is not None and spec.loader is not None
        old_path = list(sys.path)
        try:
            sys.path.insert(0, str(plugin_root))
            spec.loader.exec_module(module)
        finally:
            sys.path[:] = old_path
        cancel_path = str(self.base / "cancel-token")

        with mock.patch.object(module, "run_workflow", return_value={"ok": True}) as runner:
            result = module.handle(
                "run",
                {"workflow_path": "workflow.json"},
                {
                    "workspace_root": str(self.workspace_root),
                    "workspace_read_only": False,
                    "job_cancel_path": cancel_path,
                },
            )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(runner.call_args.kwargs["cancel_token_path"], cancel_path)

    def test_default_registry_excludes_legacy_bundled_comfyui_source(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        with mock.patch.object(extensions_module, "bundled_extension_root", return_value=project_root / "extensions"), mock.patch.object(
            extensions_module, "extension_root_path", return_value=self.user_root
        ):
            registry = ExtensionRegistry(trust_store=self.trust)
            records, errors = registry.scan()

        self.assertEqual(errors, [])
        self.assertNotIn("comfyui", records)
        self.assertEqual(
            {extension_id for extension_id, record in records.items() if record.bundled},
            {"office", "skill-engine"},
        )


if __name__ == "__main__":
    unittest.main()
