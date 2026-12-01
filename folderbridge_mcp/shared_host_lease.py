"""One OS-owned lease for the per-user shared FolderBridge host.

This is a daemon ownership lock, not a workspace/file mutation lock. Keep the
handle open for the host lifetime; the OS releases it on close or process exit.
The lock file must never be unlinked while another process may be using it.
"""
from __future__ import annotations

import errno
import os
import stat
import sys
import threading
from pathlib import Path

from .user_paths import user_config_root


class SharedHostLeaseError(RuntimeError):
    """The host could not establish exclusive ownership."""


class SharedHostAlreadyRunningError(SharedHostLeaseError):
    """Another process already owns this shared host."""


class SharedHostLease:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else user_config_root() / "shared-host" / "host.lock"
        self._descriptor: int | None = None
        self._guard = threading.Lock()

    def acquire(self) -> SharedHostLease:
        with self._guard:
            if self._descriptor is not None:
                return self
            descriptor: int | None = None
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(self.path, flags, 0o600)
                os.set_inheritable(descriptor, False)
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode):
                    raise SharedHostLeaseError("Shared host lock must be a regular file.")
                # Windows byte-range locking requires a byte to lock. Never
                # truncate or replace the existing file: all hosts must lock
                # the same underlying file object, including after a crash.
                if metadata.st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise SharedHostAlreadyRunningError(
                            f"Another FolderBridge shared host already owns {self.path}."
                        ) from exc
                    raise
                self._descriptor = descriptor
                descriptor = None
                return self
            except OSError as exc:
                raise SharedHostLeaseError(f"Could not acquire shared host lease at {self.path}: {exc}") from exc
            finally:
                if descriptor is not None:
                    os.close(descriptor)

    def close(self) -> None:
        with self._guard:
            descriptor = self._descriptor
            self._descriptor = None
            if descriptor is not None:
                # Closing the only non-inheritable handle releases either OS
                # lock. Keep the path in place to avoid lock-file inode races.
                os.close(descriptor)

    def __enter__(self) -> SharedHostLease:
        return self.acquire()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()
