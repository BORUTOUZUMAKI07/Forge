"""Cross-platform process locking and durable atomic file writes."""

from __future__ import annotations

import contextlib
import os
import tempfile
import time
from pathlib import Path
from types import TracebackType

from forge.errors import ForgeError


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Replace `dst` with `src`, retrying briefly on transient Windows PermissionError."""
    for attempt in range(4):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.03 * (attempt + 1))


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Write text atomically via temp file + flush + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            fh = os.fdopen(fd, "w", encoding=encoding, newline="\n")
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Write bytes atomically via temp file + flush + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


class LockError(ForgeError):
    """Raised when a repo or session lock cannot be acquired."""

    exit_code = 5


class FileLock:
    """Cross-platform exclusive lock file using atomic O_CREAT|O_EXCL creation.

    Stores the owner PID and timestamp inside the lock file. If `stale_seconds`
    is exceeded and the owning PID appears dead, does NOT blindly break an active
    process lock; raises LockError with actionable guidance.
    """

    def __init__(
        self,
        lock_path: Path,
        *,
        timeout_seconds: float = 0.0,
        poll_interval: float = 0.05,
    ) -> None:
        self.lock_path = lock_path
        self.timeout_seconds = max(0.0, timeout_seconds)
        self.poll_interval = poll_interval
        self._fd: int | None = None
        self._token: str = ""

    def acquire(self) -> None:
        import secrets

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                token = secrets.token_hex(8)
                try:
                    payload = f"pid={os.getpid()} ts={time.time():.3f} tok={token}\n".encode(
                        "ascii"
                    )
                    os.write(fd, payload)
                    os.fsync(fd)
                except OSError:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    with contextlib.suppress(OSError):
                        self.lock_path.unlink(missing_ok=True)
                    raise
                self._fd = fd
                self._token = token
                return
            except FileExistsError:
                if time.monotonic() >= deadline:
                    owner = ""
                    with contextlib.suppress(OSError):
                        owner = self.lock_path.read_text(encoding="ascii", errors="replace").strip()
                    detail = f" ({owner})" if owner else ""
                    raise LockError(
                        f"Another Forge process holds lock {self.lock_path}{detail}.",
                        hint="Wait for the other run to finish, or remove the stale lock if the process exited.",
                    ) from None
                time.sleep(self.poll_interval)

    def release(self) -> None:
        if self._fd is None:
            return
        with contextlib.suppress(OSError):
            os.close(self._fd)
        self._fd = None
        token = self._token
        self._token = ""
        # Only unlink if we still own the lock file (prevents deleting a newer owner's lock).
        if token:
            with contextlib.suppress(OSError):
                raw = self.lock_path.read_text(encoding="ascii", errors="replace")
                if f"tok={token}" in raw:
                    self.lock_path.unlink(missing_ok=True)
        else:
            with contextlib.suppress(OSError):
                self.lock_path.unlink(missing_ok=True)

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.release()
