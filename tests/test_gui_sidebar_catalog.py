from __future__ import annotations

import queue
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from folderbridge_mcp.gui import FolderBridgeLauncher
from folderbridge_mcp.sidebar_catalog import SidebarCatalog


class SidebarCatalogTests(unittest.TestCase):
    def test_blocked_scan_is_off_caller_and_refreshes_coalesce(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []
        caller = threading.get_ident()

        def scan() -> dict[str, object]:
            self.assertNotEqual(threading.get_ident(), caller)
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(2))
            return {"version": len(calls)}

        catalog = SidebarCatalog(scan)
        self.addCleanup(catalog.close)
        catalog.request()
        try:
            self.assertTrue(entered.wait(2))
            worker = catalog._worker
            for _ in range(10):
                catalog.request()
                catalog.request(invalidate=True)
            self.assertIs(catalog._worker, worker)
            self.assertIsNone(catalog.take_ready())
        finally:
            release.set()
            catalog._worker.join(2)
        self.assertFalse(catalog._worker.is_alive())
        self.assertEqual(calls, [1, 2])
        self.assertEqual(catalog.take_ready().snapshot, {"version": 2})

    def test_invalidated_completed_result_is_not_published(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        count = 0

        def scan() -> dict[str, object]:
            nonlocal count
            count += 1
            if count == 2:
                entered.set()
                self.assertTrue(release.wait(2))
            return {"version": count}

        catalog = SidebarCatalog(scan)
        self.addCleanup(catalog.close)
        catalog.request()
        catalog._worker.join(2)
        catalog.request(invalidate=True)
        try:
            self.assertTrue(entered.wait(2))
            self.assertIsNone(catalog.take_ready())
        finally:
            release.set()
            catalog._worker.join(2)
        self.assertEqual(catalog.take_ready().snapshot, {"version": 2})
        catalog.close()
        catalog.request()
        self.assertEqual(count, 2)


class GuiCatalogTests(unittest.TestCase):
    def launcher(self) -> FolderBridgeLauncher:
        app = FolderBridgeLauncher.__new__(FolderBridgeLauncher)
        app.root = SimpleNamespace(after=mock.Mock(), after_idle=mock.Mock())
        app._closing = False
        app._shutdown_in_progress = False
        app._sidebar_visible = True
        app._sidebar_needs_render = False
        app._sidebar_snapshot = {
            "extensions": {"extensions": [{"id": "sample", "loaded": True}]},
            "skills": {"packs": []},
            "services": {"sample": {"config": SimpleNamespace(auto_start=True), "ui_spec": {}}},
        }
        app.extension_registry = SimpleNamespace(describe=mock.Mock(return_value=app._sidebar_snapshot["extensions"]))
        app.skill_engine = SimpleNamespace(describe=mock.Mock(return_value={"packs": []}))
        app.controller = SimpleNamespace(config=mock.Mock(return_value=SimpleNamespace(auto_start=True)), ui_spec=mock.Mock(return_value={}))
        app.managed_services = SimpleNamespace(controller=lambda _extension_id: app.controller)
        app._managed_service_startup_logged = set()
        app._managed_service_startup_attempted = set()
        app._managed_service_busy = set()
        app._managed_service_status_pending = set()
        app._managed_service_states = {}
        app._log = mock.Mock()
        return app

    def test_status_poll_does_not_scan_catalog_on_ui_thread(self) -> None:
        app = self.launcher()
        app.extension_registry.describe.side_effect = AssertionError("catalog scan on UI thread")
        app._run_managed_service_action = mock.Mock()
        app._poll_managed_service_statuses()
        app._run_managed_service_action.assert_called_once_with("sample", "status")
        app.extension_registry.describe.assert_not_called()

    def test_hidden_sidebar_does_not_construct_cards(self) -> None:
        app = self.launcher()
        app._sidebar_visible = False
        app.extension_list_frame = SimpleNamespace(winfo_children=mock.Mock(side_effect=AssertionError("hidden rebuild")))
        app._refresh_extension_sidebar()
        app.extension_list_frame.winfo_children.assert_not_called()
        app.extension_registry.describe.assert_not_called()

    def test_status_refresh_updates_existing_widgets_without_rebuilding(self) -> None:
        app = self.launcher()
        app.extension_list_frame = SimpleNamespace(winfo_children=mock.Mock(side_effect=AssertionError("status rebuild")))
        app.managed_service_status_labels = {"sample": object()}
        app._update_managed_service_status_label = mock.Mock()
        app._refresh_extension_sidebar()
        app._update_managed_service_status_label.assert_called_once_with("sample")
        app.extension_list_frame.winfo_children.assert_not_called()
        app.extension_registry.describe.assert_not_called()

    def test_two_startup_passes_reuse_display_snapshot(self) -> None:
        app = self.launcher()
        app._ensure_managed_service_async = mock.Mock()
        app._initialize_managed_services(final_pass=False)
        app._initialize_managed_services(final_pass=True)
        app.extension_registry.describe.assert_not_called()
        app.controller.config.assert_not_called()
        self.assertEqual(app._ensure_managed_service_async.call_args_list, [mock.call("sample"), mock.call("sample")])

    def test_snapshot_build_runs_both_descriptions_and_config_in_worker(self) -> None:
        app = self.launcher()
        caller = threading.get_ident()
        checked = []

        def checked_value(name: str, value: object):
            def run(*_args, **_kwargs):
                self.assertNotEqual(threading.get_ident(), caller)
                checked.append(name)
                return value
            return run

        app.extension_registry.describe.side_effect = checked_value("extensions", app._sidebar_snapshot["extensions"])
        app.skill_engine.describe.side_effect = checked_value("skills", {"packs": []})
        app.controller.config.side_effect = checked_value("config", SimpleNamespace(auto_start=True))
        app.controller.ui_spec.side_effect = checked_value("ui_spec", {})
        catalog = SidebarCatalog(app._scan_sidebar_catalog)
        self.addCleanup(catalog.close)
        catalog.request()
        catalog._worker.join(2)
        result = catalog.take_ready()
        self.assertIsNotNone(result)
        self.assertEqual(result.error, "")
        self.assertEqual(checked, ["extensions", "skills", "config", "ui_spec"])

    def test_loaded_display_snapshot_cannot_authorize_service_start(self) -> None:
        app = self.launcher()
        app._refresh_extension_sidebar = mock.Mock()
        app.controller.start = mock.Mock(return_value={"started": True})
        app.extension_registry.get = mock.Mock(return_value=object())
        app.extension_registry.trust_store = SimpleNamespace(status=mock.Mock(return_value={"trusted": False, "enabled": True}))
        events = queue.Queue()
        app._queue_event = lambda kind, payload: events.put((kind, payload))
        real_thread = threading.Thread
        workers = []

        def thread(*args, **kwargs):
            worker = real_thread(*args, **kwargs)
            workers.append(worker)
            return worker

        with mock.patch("folderbridge_mcp.gui.threading.Thread", side_effect=thread):
            app._run_managed_service_action("sample", "start")
        for worker in workers:
            worker.join(2)
            self.assertFalse(worker.is_alive())
        app.extension_registry.get.assert_called_once_with("sample")
        app.controller.start.assert_not_called()
        self.assertEqual(events.get_nowait()[0], "managed-service-error")
        self.assertEqual(events.get_nowait()[0], "managed-service-idle")


if __name__ == "__main__":
    unittest.main()
