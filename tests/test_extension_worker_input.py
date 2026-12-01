from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from folderbridge_mcp import extensions as extensions_module
from folderbridge_mcp.security import ToolError


class ExtensionWorkerInputTests(unittest.TestCase):
    def test_worker_that_never_reads_stdin_cannot_block_parent_startup(self) -> None:
        write_entered = threading.Event()
        release_write = threading.Event()
        startup_returned = threading.Event()
        observed = {}
        result = []
        errors = []

        class HeldPipe:
            def write(self, data):
                write_entered.set()
                if not release_write.wait(3):
                    raise OSError("controlled pipe did not release")
                return len(data)

            def close(self):
                pass

        class NonreadingWorker:
            def __init__(self, *args, **kwargs):
                staged = kwargs["stdin"]
                self.stdin = HeldPipe() if staged == subprocess.PIPE else None
                self.stdout = io.BytesIO()
                self.stderr = io.BytesIO()
                observed["stdin"] = staged
                if staged != subprocess.PIPE:
                    observed["regular"] = stat.S_ISREG(os.fstat(staged.fileno()).st_mode)
                    observed["position"] = staged.tell()
                    observed["mode"] = stat.S_IMODE(os.fstat(staged.fileno()).st_mode)

        def start():
            try:
                result.append(extensions_module._start_worker_process(
                    mock.Mock(path=Path("example-extension"), bundled=False), b"x" * 262144, {}
                ))
            except Exception as exc:
                errors.append(exc)
            finally:
                startup_returned.set()

        caller = threading.Thread(target=start, daemon=True)
        with mock.patch.object(extensions_module.subprocess, "Popen", NonreadingWorker):
            try:
                caller.start()
                self.assertTrue(startup_returned.wait(0.5), "parent waited for worker stdin consumption")
                self.assertEqual(errors, [])
                self.assertFalse(write_entered.is_set())
                self.assertTrue(observed["regular"])
                self.assertEqual(observed["position"], 0)
                if sys.platform != "win32":
                    self.assertEqual(observed["mode"] & 0o077, 0)
                self.assertTrue(observed["stdin"].closed)
            finally:
                release_write.set()
                caller.join(1)
                for process, stdout, stderr in result:
                    stdout.join(1)
                    stderr.join(1)
                    process.stdout.close()
                    process.stderr.close()

    def test_spawned_worker_receives_exact_bytes_after_parent_closes_staged_handle(self) -> None:
        request = json.dumps({"text": "中文\n" * 100000, "value": "private-test-value"}, ensure_ascii=False).encode("utf-8")
        code = (
            "import hashlib,json,sys; data=sys.stdin.buffer.read(); "
            "print(json.dumps({'sha256':hashlib.sha256(data).hexdigest(),'size':len(data)}))"
        )
        with mock.patch.object(extensions_module, "_worker_argv", return_value=[sys.executable, "-c", code]):
            process, stdout, stderr = extensions_module._start_worker_process(mock.Mock(), request, os.environ.copy())
        try:
            self.assertEqual(process.wait(timeout=10), 0)
            stdout.join(timeout=1)
            stderr.join(timeout=1)
            self.assertFalse(stdout.is_alive())
            self.assertFalse(stderr.is_alive())
            self.assertEqual(json.loads(stdout.data), {"sha256": hashlib.sha256(request).hexdigest(), "size": len(request)})
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def test_input_staging_failure_cannot_spawn_a_worker(self) -> None:
        with mock.patch.object(extensions_module.tempfile, "TemporaryFile", side_effect=OSError("staging unavailable")), mock.patch.object(
            extensions_module.subprocess, "Popen", side_effect=AssertionError("staging failure must not spawn")
        ) as spawn:
            with self.assertRaises(ToolError) as raised:
                extensions_module._start_worker_process(mock.Mock(), b"{}", {})
        self.assertEqual(raised.exception.code, "EXTENSION_START_FAILED")
        spawn.assert_not_called()

    def test_spawn_failure_closes_private_staged_input(self) -> None:
        staged = tempfile.TemporaryFile(mode="w+b")
        self.addCleanup(staged.close)
        with mock.patch.object(extensions_module.tempfile, "TemporaryFile", return_value=staged), mock.patch.object(
            extensions_module.subprocess, "Popen", side_effect=OSError("spawn unavailable")
        ):
            with self.assertRaises(ToolError) as raised:
                extensions_module._start_worker_process(mock.Mock(), b"{}", {})
        self.assertEqual(raised.exception.code, "EXTENSION_START_FAILED")
        self.assertTrue(staged.closed)


if __name__ == "__main__":
    unittest.main()
