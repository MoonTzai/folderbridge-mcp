from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class SidebarCatalogResult:
    generation: int
    snapshot: dict[str, object] | None = None
    error: str = ""


class SidebarCatalog:
    """One background display scan, with a latest-result mailbox for the UI.

    This snapshot is only for presentation. Execution and approval must still
    validate the current on-disk content through their normal authorization path.
    """

    def __init__(self, scan: Callable[[], dict[str, object]]) -> None:
        self._scan = scan
        self._lock = threading.Lock()
        self._generation = 0
        self._running = False
        self._closed = False
        self._ready: SidebarCatalogResult | None = None
        self._worker: threading.Thread | None = None

    def request(self, *, invalidate: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            if not invalidate and (self._running or self._ready is not None):
                return
            self._generation += 1
            self._ready = None
            if self._running:
                return
            self._running = True
            worker = threading.Thread(target=self._work, name="folderbridge-sidebar-catalog", daemon=True)
            self._worker = worker
        try:
            worker.start()
        except Exception:
            with self._lock:
                self._running = False
            raise

    def _work(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    self._running = False
                    return
                generation = self._generation
            try:
                result = SidebarCatalogResult(generation, snapshot=self._scan())
            except Exception as exc:
                result = SidebarCatalogResult(generation, error=f"{type(exc).__name__}: {exc}")
            with self._lock:
                if self._closed:
                    self._running = False
                    return
                if generation != self._generation:
                    continue
                self._ready = result
                self._running = False
                return

    def take_ready(self) -> SidebarCatalogResult | None:
        with self._lock:
            result = self._ready
            self._ready = None
            if self._closed or result is None or result.generation != self._generation:
                return None
            return result

    def close(self) -> None:
        # The scan only reads files. Do not block Tk waiting for filesystem I/O.
        # A worker already in a read may finish, but cannot publish or touch Tk.
        with self._lock:
            self._closed = True
            self._ready = None
