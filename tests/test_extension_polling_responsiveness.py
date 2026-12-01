from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from folderbridge_mcp import extensions as extensions_module
from folderbridge_mcp.extensions import ExtensionRegistry, ExtensionTrustStore
from folderbridge_mcp.security import ToolError, Workspace
from folderbridge_mcp.tools import ToolRuntime


class ExtensionDiscoverySnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.roots = tuple(self.base / name for name in ("one", "two", "three"))
        for root in self.roots:
            root.mkdir()
        user_root = self.base / "extensions"
        bundled_root = self.base / "bundled"
        bundled_root.mkdir()
        self.plugin = user_root / "example"
        self.plugin.mkdir(parents=True)
        manifest = {
            "schema_version": 1,
            "id": "example",
            "name": "Example",
            "version": "1.0.0",
            "description": "test extension",
            "entrypoint": "plugin.py",
            "permissions": ["workspace.read", "workspace.adapter"],
            "execution": {"mode": "isolated-process", "timeout_seconds": 30},
            "workspace_adapter": {
                "mode": "dynamic",
                "state": "none",
                "detect": {"any_of": ["example.marker"], "all_of": []},
            },
            "actions": {
                "read": {
                    "read_only": True,
                    "requires_workspace": True,
                    "authorization": "global",
                    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                }
            },
        }
        (self.plugin / "folderbridge-extension.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.plugin / "plugin.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.roots[0] / "example.marker").touch()
        self.trust = ExtensionTrustStore(self.base / "trust.json")
        self.registry = ExtensionRegistry(user_root=user_root, bundled_root=bundled_root, trust_store=self.trust)
        self.trust.approve(self.registry.get("example"), enabled=True)
        with mock.patch("folderbridge_mcp.tools.FlightRecorder"):
            self.runtime = ToolRuntime.from_roots(self.roots)
        self.runtime.extensions = self.registry
        self.addCleanup(self.runtime.close)
        patcher = mock.patch.object(self.runtime, "_skill_summary", return_value={"packs": [], "error_count": 0, "errors": []})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_server_info_hashes_installed_trees_once_for_all_workspace_views(self) -> None:
        with mock.patch.object(self.registry, "scan", wraps=self.registry.scan) as scan:
            result = self.runtime.call("server_info", {})["structuredContent"]
        self.assertEqual(scan.call_count, 1)
        self.assertTrue(result["healthy"])
        views = {item["name"]: item["extensions"]["installed"][0] for item in result["workspaces"]}
        self.assertTrue(views["one"]["loaded"])
        self.assertFalse(views["two"]["applicable"])
        self.assertFalse(views["three"]["applicable"])
        self.assertTrue(all(view["trusted"] for view in views.values()))

    def test_next_request_observes_changed_hash_and_workspace_applicability(self) -> None:
        self.runtime.call("server_info", {})
        (self.plugin / "plugin.py").write_text("VALUE = 2\n", encoding="utf-8")
        (self.roots[1] / "example.marker").touch()
        with mock.patch.object(self.registry, "scan", wraps=self.registry.scan) as scan:
            result = self.runtime.call("server_info", {})["structuredContent"]
        self.assertEqual(scan.call_count, 1)
        views = {item["name"]: item["extensions"]["installed"][0] for item in result["workspaces"]}
        self.assertTrue(views["two"]["applicable"])
        self.assertTrue(all(view["approval_stale"] for view in views.values()))
        self.assertTrue(all(not view["loaded"] for view in views.values()))

    def test_execution_does_not_reuse_a_discovery_snapshot_as_authority(self) -> None:
        self.runtime.call("server_info", {})
        (self.plugin / "plugin.py").write_text("VALUE = 2\n", encoding="utf-8")
        prepared = self.registry.prepare_action("example", "read")
        with self.assertRaises(ToolError) as raised:
            self.registry.prepare_run(prepared, {}, workspace=Workspace(self.roots[0]), read_only=True)
        self.assertEqual(raised.exception.code, "EXTENSION_NOT_TRUSTED")

    def test_failed_snapshot_is_reported_once_without_repeating_io(self) -> None:
        with mock.patch.object(self.registry, "scan", side_effect=OSError("registry unavailable")) as scan:
            result = self.runtime.call("server_info", {})
        self.assertFalse(result["isError"])
        self.assertEqual(scan.call_count, 1)
        info = result["structuredContent"]
        self.assertFalse(info["healthy"])
        codes = [item["code"] for item in info["issues"]]
        self.assertEqual(codes.count("EXTENSION_SUMMARY_FAILED"), len(self.roots))
        self.assertEqual(codes.count("GLOBAL_EXTENSION_SUMMARY_FAILED"), 1)


class ExtensionJobPollingTests(unittest.TestCase):
    def test_status_and_cancel_do_not_finalize_streams_on_request_threads(self) -> None:
        for operation in ("status", "cancel"):
            with self.subTest(operation=operation):
                manager = extensions_module.ExtensionJobManager()
                cleanup_entered = threading.Event()
                release_cleanup = threading.Event()
                request_returned = threading.Event()
                finish_called = threading.Event()
                cleanup_done = threading.Event()
                cleanup_threads: list[int] = []
                results: list[dict] = []

                class ExitedProcess:
                    stdin = stdout = stderr = None

                    def poll(self):
                        return 137

                    def wait(self, timeout=None):
                        return 137

                job = extensions_module._ExtensionJob(
                    job_id="e" * 32,
                    extension_id="example",
                    action_name="work",
                    workspace_root=None,
                    timeout_seconds=1,
                    process=ExitedProcess(),
                    stdout=mock.Mock(),
                    stderr=mock.Mock(),
                    started_at=time.time(),
                    secrets=(),
                    status="termination_pending",
                    pending_terminal_status="timed_out",
                    on_finish=finish_called.set,
                )
                manager._jobs[job.job_id] = job
                original_reconcile = manager._reconcile_pending

                def finalize_streams(*args):
                    cleanup_threads.append(threading.get_ident())
                    cleanup_entered.set()
                    if not release_cleanup.wait(timeout=3):
                        raise AssertionError("test cleanup was not released")
                    return ""

                def reconcile(*args):
                    try:
                        return original_reconcile(*args)
                    finally:
                        cleanup_done.set()

                def request():
                    results.append(getattr(manager, operation)(job.job_id, workspace=None))
                    request_returned.set()

                caller = threading.Thread(target=request, daemon=True)
                with mock.patch.object(extensions_module, "_close_worker_streams", side_effect=finalize_streams), mock.patch.object(
                    manager, "_reconcile_pending", side_effect=reconcile
                ):
                    try:
                        caller.start()
                        self.assertTrue(cleanup_entered.wait(timeout=1))
                        self.assertTrue(request_returned.wait(timeout=0.5), "poll/cancel waited for stream cleanup")
                        self.assertFalse(finish_called.is_set(), "lease released before cleanup finished")
                        self.assertNotIn(caller.ident, cleanup_threads)
                        self.assertEqual(results[0]["status"], "termination_pending")
                    finally:
                        release_cleanup.set()
                        caller.join(timeout=1)
                        cleanup_done.wait(timeout=1)
                        manager._jobs.pop(job.job_id, None)
                self.assertTrue(finish_called.is_set())


if __name__ == "__main__":
    unittest.main()
