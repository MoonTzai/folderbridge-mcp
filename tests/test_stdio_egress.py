from __future__ import annotations

import io
import json
import threading
import time
import unittest
from unittest.mock import patch

import folderbridge_mcp.mcp as mcp
from folderbridge_mcp.stdio_egress import StdioEgressUnavailable, StdioResponseWriter
from folderbridge_mcp.shared_protocol import MAX_SHARED_RESPONSE_BYTES


def _line(number: int, name: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {"name": name, "arguments": {"number": number}}}).encode() + b"\n"


class _Sink(io.BytesIO):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def write(self, data):
        self.entered.set()
        if not self.release.wait(10):
            raise TimeoutError("fixture writer was not released")
        return super().write(data)


class _Runtime:
    identity = {"name": "test", "version": "test"}
    instructions = ""

    def __init__(self):
        self.seen = {n: threading.Event() for n in range(1, 100)}
        self.release_data = threading.Event()

    def call(self, name, arguments):
        self.seen[arguments["number"]].set()
        if name == "slow":
            if not self.release_data.wait(10):
                raise TimeoutError("fixture worker was not released")
        return {"content": [], "structuredContent": {"ok": True}}

    def begin_shutdown(self):
        self.release_data.set()

    def close(self):
        pass


class StdioEgressTests(unittest.TestCase):
    def test_blocked_completion_diagnostic_does_not_block_later_frames(self):
        diagnostic_started = threading.Event()
        release_diagnostic = threading.Event()
        second_written = threading.Event()

        class Sink(io.BytesIO):
            def write(self, value):
                written = super().write(value)
                if value == b"two\n":
                    second_written.set()
                return written

        def on_written(fields):
            diagnostic_started.set()
            release_diagnostic.wait(2)

        sink = Sink()
        writer = StdioResponseWriter(sink)
        try:
            writer.submit(b"one\n", on_written=on_written)
            self.assertTrue(diagnostic_started.wait(1))
            writer.submit(b"two\n")
            self.assertTrue(second_written.wait(0.3), "completion telemetry must not own the next stdout write")
        finally:
            release_diagnostic.set()
            self.assertTrue(writer.close(timeout_seconds=1))
        self.assertEqual(sink.getvalue(), b"one\ntwo\n")

    def test_completion_diagnostics_are_bounded_and_do_not_fault_written_frames(self):
        diagnostic_started = threading.Event()
        release_diagnostic = threading.Event()
        written = threading.Event()
        delivered = []
        diagnostics = []
        faults = []

        class Sink:
            def write(self, value):
                delivered.append(value)
                written.set()
                return len(value)

            def flush(self):
                pass

        def on_written(fields):
            diagnostic_started.set()
            release_diagnostic.wait(2)
            diagnostics.append(fields)

        writer = StdioResponseWriter(Sink(), on_fault=faults.append)
        try:
            writer.submit(b"0\n", on_written=on_written)
            self.assertTrue(diagnostic_started.wait(1))
            # There are 64 diagnostic slots including the blocked callback.
            # Wait for each actual write so the egress queue is never saturated.
            for index in range(1, 65):
                written.clear()
                writer.submit(f"{index}\n".encode(), on_written=on_written)
                self.assertTrue(written.wait(1))
            started = time.monotonic()
            self.assertTrue(writer.close(timeout_seconds=0.05), "written responses remain delivered when only telemetry is blocked")
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(delivered, [f"{index}\n".encode() for index in range(65)])
            self.assertEqual(writer.completion_diagnostics, {
                "completion_diagnostics_pending": 64,
                "completion_diagnostics_dropped": 1,
            })
            self.assertFalse(writer.failed)
            self.assertEqual(faults, [])
        finally:
            release_diagnostic.set()
            self.assertTrue(writer.close(timeout_seconds=1))
        self.assertEqual(len(diagnostics), 64)

    def test_maximum_shared_json_response_has_room_for_stdio_newline(self):
        response = {"jsonrpc": "2.0", "id": 1, "result": ""}
        overhead = len(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode())
        response["result"] = "x" * (MAX_SHARED_RESPONSE_BYTES - overhead)

        class CountingSink:
            size = 0

            def write(self, value):
                self.size += len(value)
                return len(value)

            def flush(self):
                pass

        sink = CountingSink()
        writer = StdioResponseWriter(sink)
        size = mcp.McpServer(_Runtime())._write(writer, response)
        self.assertTrue(writer.close(timeout_seconds=1))
        self.assertEqual(size, MAX_SHARED_RESPONSE_BYTES + 1)
        self.assertEqual(sink.size, size)

    def test_diagnostic_callback_failure_does_not_poison_written_transport(self):
        sink = io.BytesIO()
        faults = []
        writer = StdioResponseWriter(sink, on_fault=faults.append)

        def broken_callback(fields):
            raise RuntimeError("fixture telemetry failed")

        writer.submit(b"one\n", on_written=broken_callback)
        writer.submit(b"two\n")
        self.assertTrue(writer.close(timeout_seconds=1))
        self.assertFalse(writer.failed)
        self.assertEqual(faults, [])
        self.assertEqual(sink.getvalue(), b"one\ntwo\n")

    def test_blocked_writer_does_not_consume_control_workers(self):
        sink = _Sink()
        runtime = _Runtime()
        first_line = _line(1, "workspace")
        remaining = io.BytesIO(b"".join(_line(n, "server_info") for n in range(2, 7)))

        class Source:
            first = True

            def readline(self, limit):
                if self.first:
                    self.first = False
                    return first_line
                if not sink.entered.wait(2):
                    raise TimeoutError("fixture writer did not start")
                return remaining.readline(limit)

        server = mcp.McpServer(runtime)
        thread = threading.Thread(target=server.serve, args=(Source(), sink), daemon=True)
        thread.start()
        try:
            self.assertTrue(sink.entered.wait(1))
            self.assertTrue(runtime.seen[6].wait(1), "all control calls must dispatch while the bounded writer is stalled")
        finally:
            sink.release.set()
            runtime.release_data.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual({json.loads(line)["id"] for line in sink.getvalue().splitlines()}, set(range(1, 7)))

    def test_busy_response_does_not_block_later_control_ingress(self):
        sink = _Sink()
        runtime = _Runtime()
        lines = [_line(n, "slow") for n in range(1, 14)] + [_line(99, "server_info")]
        source = io.BytesIO(b"".join(lines))
        thread = threading.Thread(target=mcp.McpServer(runtime).serve, args=(source, sink), daemon=True)
        thread.start()
        try:
            self.assertTrue(sink.entered.wait(1))
            self.assertTrue(runtime.seen[99].wait(1), "a queued busy reply must not block the reader")
        finally:
            sink.release.set()
            runtime.release_data.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        responses = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertTrue(any(item.get("error", {}).get("code") == -32001 for item in responses))

    def test_response_bounds_include_active_frame_and_fault_is_terminal(self):
        for limits in ({"max_pending_responses": 2, "max_pending_bytes": 100}, {"max_pending_responses": 20, "max_pending_bytes": 8}):
            with self.subTest(limits=limits):
                sink = _Sink()
                faults = []
                writer = StdioResponseWriter(sink, on_fault=faults.append, **limits)
                try:
                    writer.submit(b"1234")
                    self.assertTrue(sink.entered.wait(1))
                    writer.submit(b"5678")
                    with self.assertRaises(StdioEgressUnavailable):
                        writer.submit(b"x")
                    self.assertTrue(writer.failed)
                    self.assertEqual(faults[0]["reason"], "response_buffer_full")
                    self.assertEqual(faults[0]["pending_responses"], 2)
                    self.assertEqual(faults[0]["pending_bytes"], 8)
                    self.assertEqual(faults[0]["queued_responses_abandoned"], 1)
                    self.assertTrue(faults[0]["active_response_delivery_unknown"])
                    with self.assertRaises(StdioEgressUnavailable):
                        writer.submit(b"x")
                    self.assertEqual(len(faults), 1)
                finally:
                    sink.release.set()
                    self.assertFalse(writer.close(timeout_seconds=0.2))

    def test_blocked_writer_drain_is_bounded_and_reports_unknown_delivery(self):
        sink = _Sink()
        faults = []
        fault_recorded = threading.Event()

        def record_fault(fields):
            faults.append(fields)
            fault_recorded.set()

        writer = StdioResponseWriter(sink, on_fault=record_fault)
        try:
            writer.submit(b"hello\n")
            self.assertTrue(sink.entered.wait(1))
            started = time.monotonic()
            self.assertFalse(writer.close(timeout_seconds=0.05))
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertTrue(fault_recorded.wait(1))
            self.assertEqual(faults[0]["reason"], "response_drain_timeout")
            self.assertTrue(faults[0]["active_response_delivery_unknown"])
        finally:
            sink.release.set()

    def test_close_observes_write_error_diagnostics_before_releasing_active_frame(self):
        diagnostic_started = threading.Event()
        release_diagnostic = threading.Event()
        close_done = threading.Event()
        diagnostics = []
        closed = []

        class BrokenSink:
            def write(self, value):
                raise BrokenPipeError("fixture write failure")

        def on_error(exc):
            diagnostic_started.set()
            release_diagnostic.wait(2)
            diagnostics.append(type(exc).__name__)

        writer = StdioResponseWriter(BrokenSink())
        writer.submit(b"one\n", on_write_error=on_error)
        self.assertTrue(diagnostic_started.wait(1))

        def close_writer():
            closed.append(writer.close(timeout_seconds=1))
            close_done.set()

        closer = threading.Thread(target=close_writer, daemon=True)
        closer.start()
        try:
            self.assertFalse(close_done.wait(0.05), "fault flag alone must not release the active diagnostic stage")
            release_diagnostic.set()
            self.assertTrue(close_done.wait(1))
            self.assertEqual(diagnostics, ["BrokenPipeError"])
            self.assertEqual(closed, [False])
        finally:
            release_diagnostic.set()
            closer.join(2)

    def test_blocked_write_error_diagnostics_do_not_extend_close_deadline(self):
        diagnostic_started = threading.Event()
        release_diagnostic = threading.Event()

        class BrokenSink:
            def write(self, value):
                raise BrokenPipeError("fixture write failure")

        def on_error(exc):
            diagnostic_started.set()
            release_diagnostic.wait(2)

        writer = StdioResponseWriter(BrokenSink())
        writer.submit(b"one\n", on_write_error=on_error)
        try:
            self.assertTrue(diagnostic_started.wait(1))
            started = time.monotonic()
            self.assertFalse(writer.close(timeout_seconds=0.05))
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            release_diagnostic.set()

    def test_drain_timeout_diagnostic_cannot_block_the_closing_thread(self):
        sink = _Sink()
        diagnostic_started = threading.Event()
        release_diagnostic = threading.Event()

        def on_fault(fields):
            diagnostic_started.set()
            release_diagnostic.wait(2)

        writer = StdioResponseWriter(sink, on_fault=on_fault)
        writer.submit(b"one\n")
        try:
            self.assertTrue(sink.entered.wait(1))
            started = time.monotonic()
            self.assertFalse(writer.close(timeout_seconds=0.05))
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertTrue(diagnostic_started.wait(1))
        finally:
            sink.release.set()
            release_diagnostic.set()

    def test_write_failure_does_not_retry_or_dispatch_waiting_effects(self):
        runtime = _Runtime()
        fault_seen = threading.Event()
        events = []

        class Recorder:
            def record(self, event, **fields):
                events.append((event, fields))
                if event == "mcp.egress_failed":
                    fault_seen.set()

        class BrokenSink:
            calls = 0

            def write(self, data):
                self.calls += 1
                raise OSError("fixture broken pipe")

            def flush(self):
                raise AssertionError("must not flush after failed write")

        lines = [_line(n, "slow") for n in range(1, 14)]

        class Source:
            index = 0

            def readline(self, limit):
                if self.index == 12:
                    for number in range(1, 7):
                        if not runtime.seen[number].wait(1):
                            raise TimeoutError("fixture data pool not saturated")
                if self.index >= len(lines):
                    if not fault_seen.wait(2):
                        raise TimeoutError("fixture writer did not fail")
                    return b""
                line = lines[self.index]
                self.index += 1
                return line

        sink = BrokenSink()
        server = mcp.McpServer(runtime, flight_recorder=Recorder())
        server.serve(Source(), sink)
        self.assertEqual(sink.calls, 1)
        for number in range(7, 13):
            self.assertFalse(runtime.seen[number].is_set(), f"queued effect {number} ran after observed egress failure")
        skipped = [fields for event, fields in events if event == "mcp.dispatch_skipped"]
        self.assertEqual(len(skipped), 6)

    def test_completion_is_recorded_after_write_with_separate_timings(self):
        sink = _Sink()
        events = []

        class Recorder:
            def record(self, event, **fields):
                events.append((event, fields))

        server = mcp.McpServer(_Runtime(), flight_recorder=Recorder())
        thread = threading.Thread(target=server.serve, args=(io.BytesIO(_line(1, "workspace")), sink), daemon=True)
        thread.start()
        try:
            self.assertTrue(sink.entered.wait(1))
            self.assertFalse(any(event == "mcp.complete" for event, fields in events))
        finally:
            sink.release.set()
            thread.join(3)
        complete = [fields for event, fields in events if event == "mcp.complete"]
        self.assertEqual(len(complete), 1)
        for key in ("queue_ms", "dispatch_ms", "serialize_ms", "write_queue_ms", "write_ms", "duration_ms"):
            self.assertGreaterEqual(complete[0][key], 0)
        self.assertEqual(complete[0]["response_bytes"], len(sink.getvalue()))

    def test_serve_does_not_join_a_blocked_writer_forever(self):
        sink = _Sink()
        events = []

        class Recorder:
            def record(self, event, **fields):
                events.append((event, fields))

        server = mcp.McpServer(_Runtime(), flight_recorder=Recorder())
        with patch.object(mcp, "STDIO_DRAIN_TIMEOUT_SECONDS", 0.05):
            thread = threading.Thread(target=server.serve, args=(io.BytesIO(_line(1, "workspace")), sink), daemon=True)
            thread.start()
            try:
                self.assertTrue(sink.entered.wait(1))
                thread.join(0.5)
                self.assertFalse(thread.is_alive())
                self.assertTrue(any(event == "mcp.egress_closed" and fields["drained"] is False for event, fields in events))
            finally:
                sink.release.set()
                thread.join(2)


if __name__ == "__main__":
    unittest.main()
