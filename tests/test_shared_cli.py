from __future__ import annotations

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from folderbridge_mcp import cli
from folderbridge_mcp.launcher_backend import LauncherSettings, LauncherSettingsStore


class SharedCliTests(unittest.TestCase):
    def test_host_can_reuse_all_launcher_selections_without_changing_them(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory) / "one", Path(directory) / "two"
            first.mkdir()
            second.mkdir()
            settings = LauncherSettings(workspaces=[str(first), str(second)], access_mode="read_write", allow_tasks=True, capabilities=["test", "build"])
            captured = []
            with mock.patch.object(LauncherSettingsStore, "load", return_value=settings), mock.patch.object(LauncherSettingsStore, "save") as save, mock.patch.object(cli, "_shared_host", side_effect=lambda roots, args: captured.append((roots, args)) or 0):
                self.assertEqual(cli.main(["host", "--from-launcher"]), 0)
            roots, args = captured[0]
            self.assertEqual(roots, (first.resolve(), second.resolve()))
            self.assertFalse(args.read_only)
            self.assertTrue(args.allow_tasks)
            self.assertEqual(args.capabilities, ["test", "build"])
            self.assertEqual(settings.capabilities, ["test", "build"])
            save.assert_not_called()

    def test_empty_launcher_selection_does_not_default_to_current_directory(self):
        with mock.patch.object(LauncherSettingsStore, "load", return_value=LauncherSettings()), mock.patch.object(cli, "_shared_host") as start, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["host", "--from-launcher"]), 2)
            start.assert_not_called()

    def test_explicit_host_and_legacy_serve_remain_distinct_opt_in_commands(self):
        self.assertFalse(cli.build_parser().parse_args(["host"]).from_launcher)
        self.assertEqual(cli.build_parser().parse_args(["serve"]).command, "serve")
        with mock.patch.object(cli, "_shared_host") as start, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["host", "--from-launcher", "--read-only"]), 2)
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
