from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from folderbridge_mcp.shared_host_lease import SharedHostAlreadyRunningError, SharedHostLease


class SharedHostLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "shared-host" / "host.lock"

    def test_second_host_is_rejected_and_close_does_not_unlink_lock_file(self) -> None:
        first = SharedHostLease(self.path)
        second = SharedHostLease(self.path)
        with first:
            self.assertIs(first.acquire(), first)
            with self.assertRaises(SharedHostAlreadyRunningError):
                second.acquire()
            identity = self.path.stat().st_ino
        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.read_bytes(), b"\0")
        with second:
            self.assertEqual(self.path.stat().st_ino, identity)
        first.close()
        second.close()

    def test_context_exception_releases_the_os_lease(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "test failure"):
            with SharedHostLease(self.path):
                raise RuntimeError("test failure")
        with SharedHostLease(self.path):
            pass

    def test_default_lock_is_in_per_user_host_state(self) -> None:
        config_root = Path(self.temporary.name)
        with mock.patch("folderbridge_mcp.shared_host_lease.user_config_root", return_value=config_root):
            with SharedHostLease() as lease:
                self.assertEqual(lease.path, config_root / "shared-host" / "host.lock")

    def _child(self, mode: str) -> subprocess.CompletedProcess:
        code = (
            "import os,sys\n"
            "from pathlib import Path\n"
            "from folderbridge_mcp.shared_host_lease import SharedHostLease,SharedHostAlreadyRunningError\n"
            "lease=SharedHostLease(Path(sys.argv[1]))\n"
            "try:\n"
            "    lease.acquire()\n"
            "except SharedHostAlreadyRunningError:\n"
            "    sys.exit(23)\n"
            "if sys.argv[2]=='crash':\n"
            "    os._exit(0)\n"
            "lease.close()\n"
        )
        return subprocess.run(
            [sys.executable, "-c", code, str(self.path), mode],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )

    def test_independent_process_observes_the_same_os_lock(self) -> None:
        with SharedHostLease(self.path):
            child = self._child("probe")
            self.assertEqual(child.returncode, 23, child.stderr)
        child = self._child("probe")
        self.assertEqual(child.returncode, 0, child.stderr)

    def test_abrupt_process_exit_releases_lease_without_pid_cleanup(self) -> None:
        child = self._child("crash")
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertTrue(self.path.exists())
        with SharedHostLease(self.path):
            pass


if __name__ == "__main__":
    unittest.main()
