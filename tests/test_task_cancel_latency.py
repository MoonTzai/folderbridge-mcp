from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from folderbridge_mcp.config import Task
from folderbridge_mcp.task_runner import TaskJobManager, _TaskJob


class TaskCancelLatencyTests(unittest.TestCase):
    def test_cancel_acknowledges_without_waiting_for_process_tree_and_is_idempotent(self):
        """A stuck terminator must not occupy either MCP control worker."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            manager = TaskJobManager()
            entered, release, finished, replied, lease_released = (
                threading.Event() for _ in range(5)
            )
            process = mock.Mock()
            process.poll.return_value = None
            reader = mock.Mock(last_activity_at=None)
            job = _TaskJob(
                job_id="a" * 32, job_kind="task", logical_name="test",
                task=Task("test", ("python", "-V"), 60),
                workspace_root=str(root), process=process,
                stdout_reader=reader, stderr_reader=reader,
                started_at=time.time(), started_monotonic=time.monotonic(),
                on_finish=lease_released.set,
            )
            manager._jobs[job.job_id] = job
            responses = []

            def terminate(_process):
                entered.set()
                release.wait(3)
                finished.set()
                return False

            def cancel():
                responses.append(manager.cancel(job.job_id, workspace=root))
                replied.set()

            with mock.patch.object(manager, "_terminate", side_effect=terminate) as terminate_call:
                caller = threading.Thread(target=cancel, daemon=True)
                caller.start()
                try:
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(replied.wait(0.5), "cancel blocked on process termination")
                    self.assertEqual(responses[0]["status"], "cancelling")
                    self.assertTrue(responses[0]["cancel_requested"])
                    repeated = manager.cancel(job.job_id, workspace=root)
                    self.assertTrue(repeated["cancel_requested"])
                    self.assertEqual(terminate_call.call_count, 1)
                    self.assertEqual(manager.status(job.job_id, workspace=root)["status"], "cancelling")
                    self.assertFalse(lease_released.is_set())
                finally:
                    release.set()
                    caller.join(2)
                    self.assertTrue(finished.wait(1))
                    # There is deliberately no child or monitor in this fixture.
                    manager._closed = True

    def test_failed_cancel_worker_start_remains_retryable_and_does_not_release_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            manager = TaskJobManager()
            released = threading.Event()
            reader = mock.Mock(last_activity_at=None)
            job = _TaskJob(
                job_id="b" * 32, job_kind="task", logical_name="test",
                task=Task("test", ("python", "-V"), 60), workspace_root=str(root),
                process=mock.Mock(), stdout_reader=reader, stderr_reader=reader,
                started_at=time.time(), started_monotonic=time.monotonic(),
                on_finish=released.set,
            )
            manager._jobs[job.job_id] = job
            try:
                with mock.patch("folderbridge_mcp.task_runner.threading.Thread.start", side_effect=RuntimeError("no thread")):
                    with self.assertRaisesRegex(Exception, "cancellation worker"):
                        manager.cancel(job.job_id, workspace=root)
                self.assertFalse(job.cancel_worker_started)
                self.assertFalse(released.is_set())
            finally:
                manager._closed = True


if __name__ == "__main__":
    unittest.main()
