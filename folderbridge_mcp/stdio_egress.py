"""Bounded stdio output independent of MCP execution workers.

A stdio frame cannot be preempted once an OS pipe write starts. The writer is a
daemon so a blocked consumer cannot impose an unbounded writer join. A terminal
fault stops further admission; the transport owner must retire the adapter
process if the OS write/reader does not return. This class never closes another
thread's buffered stream, retries a frame, or claims that a response was read.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Any, BinaryIO, Callable


STDIO_MAX_PENDING_RESPONSES = 64
STDIO_MAX_PENDING_COMPLETION_DIAGNOSTICS = 64
# A maximum-size shared-host JSON response also needs the stdio newline.
STDIO_MAX_PENDING_BYTES = 64 * 1024 * 1024 + 1
STDIO_DRAIN_TIMEOUT_SECONDS = 2.0


class StdioEgressUnavailable(RuntimeError):
    pass


@dataclass
class _PendingResponse:
    data: bytes
    queued_at: float
    on_written: Callable[[dict[str, float]], None] | None
    on_write_error: Callable[[Exception], None] | None


class StdioResponseWriter:
    """One writer with nonblocking, count- and byte-bounded admission.

Limits include the active frame. On overflow or write failure queued frames
are abandoned, the current frame has unknown delivery, and all future submits
fail. A false close() result means the adapter needs retirement, not a clean
flush. Success diagnostics have a separate bounded daemon worker, so recording
one completed frame cannot delay the next stdout write. Diagnostic overflow
drops only telemetry, is counted, and never drops or retries a response.
"""

    def __init__(
        self,
        destination: BinaryIO,
        *,
        max_pending_responses: int = STDIO_MAX_PENDING_RESPONSES,
        max_pending_bytes: int = STDIO_MAX_PENDING_BYTES,
        max_pending_completion_diagnostics: int = STDIO_MAX_PENDING_COMPLETION_DIAGNOSTICS,
        on_fault: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if max_pending_responses < 1 or max_pending_bytes < 1 or max_pending_completion_diagnostics < 1:
            raise ValueError("stdio response bounds must be positive")
        self._destination = destination
        self._max_responses = max_pending_responses
        self._max_bytes = max_pending_bytes
        self._on_fault = on_fault
        self._condition = threading.Condition()
        self._queue: deque[_PendingResponse] = deque()
        self._active: _PendingResponse | None = None
        self._pending_responses = 0
        self._pending_bytes = 0
        self._closed = False
        self._fault: str | None = None
        self._max_completion_diagnostics = max_pending_completion_diagnostics
        self._completion_queue: deque[tuple[Callable[[dict[str, float]], None], dict[str, float]]] = deque()
        self._pending_completion_diagnostics = 0
        self._completion_diagnostics_dropped = 0
        self._completion_producer_done = False
        self._completion_thread = threading.Thread(
            target=self._run_completion_diagnostics,
            name="folderbridge-stdio-diagnostics",
            daemon=True,
        )
        self._completion_thread.start()
        self._thread = threading.Thread(target=self._run, name="folderbridge-stdio-writer", daemon=True)
        self._thread.start()

    @property
    def failed(self) -> bool:
        with self._condition:
            return self._fault is not None

    @property
    def completion_diagnostics(self) -> dict[str, int]:
        with self._condition:
            return {
                "completion_diagnostics_pending": self._pending_completion_diagnostics,
                "completion_diagnostics_dropped": self._completion_diagnostics_dropped,
            }

    def _fail_locked(self, reason: str) -> dict[str, Any] | None:
        if self._fault is not None:
            return None
        self._fault = reason
        self._closed = True
        self._completion_producer_done = True
        event = {
            "reason": reason,
            "pending_responses": self._pending_responses,
            "pending_bytes": self._pending_bytes,
            "queued_responses_abandoned": len(self._queue),
            "active_response_delivery_unknown": self._active is not None,
        }
        self._queue.clear()
        self._pending_responses = int(self._active is not None)
        self._pending_bytes = len(self._active.data) if self._active is not None else 0
        self._condition.notify_all()
        return event

    def _notify_fault(self, event: dict[str, Any] | None) -> None:
        if event is not None and self._on_fault is not None:
            try:
                self._on_fault(event)
            except Exception:
                pass

    def submit(
        self,
        data: bytes,
        *,
        on_written: Callable[[dict[str, float]], None] | None = None,
        on_write_error: Callable[[Exception], None] | None = None,
    ) -> None:
        if not isinstance(data, bytes):
            raise TypeError("stdio response must be encoded bytes")
        fault_event = None
        reason = None
        with self._condition:
            if self._closed:
                raise StdioEgressUnavailable(self._fault or "stdio writer is closed")
            if self._pending_responses >= self._max_responses or self._pending_bytes + len(data) > self._max_bytes:
                reason = "response_buffer_full"
                fault_event = self._fail_locked(reason)
            else:
                self._queue.append(_PendingResponse(data, time.monotonic(), on_written, on_write_error))
                self._pending_responses += 1
                self._pending_bytes += len(data)
                self._condition.notify_all()
        self._notify_fault(fault_event)
        if reason is not None:
            raise StdioEgressUnavailable(reason)

    def close(self, *, timeout_seconds: float = STDIO_DRAIN_TIMEOUT_SECONDS) -> bool:
        if timeout_seconds < 0:
            raise ValueError("stdio drain timeout must be non-negative")
        deadline = time.monotonic() + timeout_seconds
        fault_event = None
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            # A failed active write includes its terminal diagnostics. Observe
            # those within the same budget even after its fault flag is set.
            while self._pending_responses:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    fault_event = self._fail_locked("response_drain_timeout")
                    break
                self._condition.wait(remaining)
            drained = self._fault is None and self._pending_responses == 0
            # Success telemetry gets only the remainder of the same deadline.
            # Its backlog cannot retroactively fault bytes already written.
            while self._pending_completion_diagnostics:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(remaining)
        if fault_event is not None:
            # A drain timeout has exhausted the caller's wait budget. A slow
            # diagnostic sink must not turn it into an unbounded close().
            notifier = threading.Thread(
                target=self._notify_fault, args=(fault_event,),
                name="folderbridge-stdio-fault", daemon=True,
            )
            try:
                notifier.start()
            except Exception:
                pass
        return drained

    def _queue_completion_diagnostic(
        self,
        callback: Callable[[dict[str, float]], None],
        timings: dict[str, float],
    ) -> None:
        with self._condition:
            if self._completion_producer_done or self._pending_completion_diagnostics >= self._max_completion_diagnostics:
                self._completion_diagnostics_dropped += 1
                return
            self._completion_queue.append((callback, timings))
            self._pending_completion_diagnostics += 1
            self._condition.notify_all()

    def _run_completion_diagnostics(self) -> None:
        while True:
            with self._condition:
                while not self._completion_queue and not self._completion_producer_done:
                    self._condition.wait()
                if not self._completion_queue:
                    return
                callback, timings = self._completion_queue.popleft()
            try:
                callback(timings)
            except Exception:
                pass
            finally:
                with self._condition:
                    self._pending_completion_diagnostics -= 1
                    self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue and not self._closed:
                    self._condition.wait()
                if not self._queue:
                    self._completion_producer_done = True
                    self._condition.notify_all()
                    return
                response = self._queue.popleft()
                self._active = response
            write_started = time.monotonic()
            fault_event = None
            try:
                written = self._destination.write(response.data)
                if written is not None and written != len(response.data):
                    raise OSError("stdio destination returned a short write")
                self._destination.flush()
                write_finished = time.monotonic()
            except Exception as exc:
                with self._condition:
                    fault_event = self._fail_locked("response_write_failed")
                if fault_event is not None:
                    fault_event["exception_type"] = type(exc).__name__
                if response.on_write_error is not None:
                    try:
                        response.on_write_error(exc)
                    except Exception:
                        pass
                # Publish the fault before releasing the active response's
                # accounting, so a normal bounded close observes diagnostics.
                self._notify_fault(fault_event)
            else:
                # Delivery succeeded. A diagnostic callback must not turn its
                # own failure into a terminal transport fault or trigger retry.
                if response.on_written is not None:
                    self._queue_completion_diagnostic(response.on_written, {
                        "write_queue_ms": round((write_started - response.queued_at) * 1000, 3),
                        "write_ms": round((write_finished - write_started) * 1000, 3),
                        "write_completed_monotonic": write_finished,
                    })
            finally:
                with self._condition:
                    self._active = None
                    self._pending_responses -= 1
                    self._pending_bytes -= len(response.data)
                    self._condition.notify_all()
