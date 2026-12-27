"""Interactive PTY terminal session backend (`pywinpty` ConPTY on Windows, stdlib `pty` on Unix)."""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

from forge.web.fs_utils import strip_ansi

_MAX_SCROLLBACK = 128_000


def is_pty_available() -> bool:
    """Return True when a real interactive PTY backend is available on this host."""
    if sys.platform == "win32":
        import importlib.util

        return importlib.util.find_spec("winpty") is not None
    return True


def _strip_control(text: str) -> str:
    return strip_ansi(text).replace("\r\n", "\n").replace("\r", "\n")


class InteractivePTYSession:
    """Thread-safe interactive PTY wrapper with bounded scrollback buffer."""

    def __init__(self, cwd: Path, *, cols: int = 120, rows: int = 30) -> None:
        self.cwd = cwd.resolve()
        self.cols = max(20, min(cols, 400))
        self.rows = max(5, min(rows, 200))
        self._lock = threading.Lock()
        self._buffer = ""
        self._closed = True
        self._proc: Any = None
        self._master_fd: int | None = None
        self._reader: threading.Thread | None = None

    @property
    def is_alive(self) -> bool:
        with self._lock:
            return not self._closed

    def start(self) -> tuple[bool, str]:
        with self._lock:
            if not self._closed:
                return True, "PTY already running."
            if not is_pty_available():
                return False, "Interactive PTY requires optional `pywinpty` on Windows."
            self._buffer = ""
            try:
                if sys.platform == "win32":
                    from winpty import PtyProcess

                    shell = shutil.which("powershell.exe") or shutil.which("cmd.exe") or "cmd.exe"
                    spawn_argv = (
                        [shell, "-NoLogo", "-NoProfile"]
                        if shell.lower().endswith("powershell.exe")
                        else [shell]
                    )
                    self._proc = PtyProcess.spawn(
                        spawn_argv,
                        cwd=str(self.cwd),
                        dimensions=(self.rows, self.cols),
                    )
                else:
                    import fcntl
                    import pty
                    import struct
                    import subprocess
                    import termios

                    master_fd, slave_fd = pty.openpty()
                    fcntl.ioctl(
                        slave_fd,
                        termios.TIOCSWINSZ,
                        struct.pack("HHHH", self.rows, self.cols, 0, 0),
                    )
                    shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
                    self._proc = subprocess.Popen(
                        [shell],
                        cwd=str(self.cwd),
                        stdin=slave_fd,
                        stdout=slave_fd,
                        stderr=slave_fd,
                        close_fds=True,
                        start_new_session=True,
                    )
                    os.close(slave_fd)
                    self._master_fd = master_fd
                self._closed = False
            except Exception as exc:
                self._closed = True
                return False, f"Failed to start PTY: {exc}"

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        return True, "Interactive PTY started."

    def _append(self, chunk: str) -> None:
        if not chunk:
            return
        with self._lock:
            self._buffer += chunk
            if len(self._buffer) > _MAX_SCROLLBACK:
                tail = self._buffer[-_MAX_SCROLLBACK:]
                # Avoid slicing inside an ANSI CSI/OSC escape sequence at the buffer head.
                esc_pos = tail.find("\x1b")
                nl_pos = tail.find("\n")
                if nl_pos != -1 and (esc_pos == -1 or nl_pos < esc_pos) and nl_pos < 256:
                    tail = tail[nl_pos + 1 :]
                self._buffer = tail

    def _read_loop(self) -> None:
        try:
            if sys.platform == "win32":
                while True:
                    with self._lock:
                        alive = not self._closed
                        proc = self._proc
                    if not alive or proc is None:
                        break
                    try:
                        data = proc.read(4096)
                    except EOFError:
                        break
                    except Exception:
                        break
                    if not data:
                        break
                    self._append(str(data))
            else:
                import select

                fd = self._master_fd
                while self.is_alive and fd is not None:
                    try:
                        ready, _, _ = select.select([fd], [], [], 0.1)
                    except (OSError, ValueError):
                        break
                    if not ready:
                        continue
                    try:
                        raw = os.read(fd, 4096)
                    except OSError:
                        break
                    if not raw:
                        break
                    self._append(raw.decode("utf-8", errors="replace"))
        finally:
            with self._lock:
                self._closed = True

    def write(self, data: str) -> bool:
        with self._lock:
            if self._closed or self._proc is None:
                return False
            try:
                if sys.platform == "win32":
                    self._proc.write(data)
                elif self._master_fd is not None:
                    os.write(self._master_fd, data.encode("utf-8"))
                return True
            except Exception:
                return False

    def read_output(self, *, raw: bool = False) -> str:
        with self._lock:
            out = self._buffer
            self._buffer = ""
        return out if raw else _strip_control(out)

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(20, min(cols, 400))
        self.rows = max(5, min(rows, 200))
        with self._lock:
            if self._closed or self._proc is None:
                return
            with contextlib.suppress(Exception):
                if sys.platform == "win32":
                    self._proc.setwinsize(self.rows, self.cols)
                elif self._master_fd is not None:
                    import fcntl
                    import struct
                    import termios

                    fcntl.ioctl(
                        self._master_fd,
                        termios.TIOCSWINSZ,
                        struct.pack("HHHH", self.rows, self.cols, 0, 0),
                    )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            proc = self._proc
            fd = self._master_fd
            reader = self._reader
            self._proc = None
            self._master_fd = None
            self._reader = None
        if proc is not None:
            with contextlib.suppress(Exception):
                if hasattr(proc, "terminate"):
                    proc.terminate()
                elif hasattr(proc, "close"):
                    proc.close()
            if sys.platform != "win32":
                with contextlib.suppress(Exception):
                    proc.wait(timeout=0.3)
                with contextlib.suppress(Exception):
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=0.5)
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
