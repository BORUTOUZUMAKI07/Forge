"""Windows Job Object resource/process-tree containment via stdlib ctypes.

HONEST BOUNDARY: A Windows Job Object provides process-tree kill-on-close and
optional per-process/job memory caps. It is NOT a full filesystem or network
kernel sandbox equivalent to Linux bubblewrap (`bwrap`) or macOS `sandbox-exec`.
For stronger isolation on Windows, use `--sandbox docker` or `--sandbox worktree`.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
from typing import Any

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


def is_windows_job_supported() -> bool:
    """Return True when running on Windows where Win32 Job Objects exist."""
    return os.name == "nt"


if os.name == "nt":

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JobObjectBasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _JobObjectExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobObjectBasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class WindowsJobObject:
    """Best-effort Windows Job Object attaching child PIDs for kill-on-close & memory cap.

    No-op on non-Windows platforms. Safe to use as a context manager.
    """

    def __init__(self, *, max_process_memory_bytes: int | None = None) -> None:
        self.max_process_memory_bytes = max_process_memory_bytes
        self._handle: int | None = None
        self._active = False
        self._kernel32: Any = None
        if not is_windows_job_supported():
            return
        try:
            win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
            if win_dll_cls is None:
                return
            import ctypes.wintypes as wt

            k32: Any = win_dll_cls("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
            k32.CreateJobObjectW.restype = wt.HANDLE
            k32.SetInformationJobObject.argtypes = [
                wt.HANDLE,
                ctypes.c_int,
                wt.LPVOID,
                wt.DWORD,
            ]
            k32.SetInformationJobObject.restype = wt.BOOL
            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.OpenProcess.restype = wt.HANDLE
            k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
            k32.AssignProcessToJobObject.restype = wt.BOOL
            k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
            k32.TerminateJobObject.restype = wt.BOOL
            k32.CloseHandle.argtypes = [wt.HANDLE]
            k32.CloseHandle.restype = wt.BOOL

            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JobObjectExtendedLimitInfo()
            flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if max_process_memory_bytes is not None and max_process_memory_bytes > 0:
                flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
                info.ProcessMemoryLimit = max_process_memory_bytes
            info.BasicLimitInformation.LimitFlags = flags
            ok = k32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                k32.CloseHandle(handle)
                return
            self._kernel32 = k32
            self._handle = int(handle)
            self._active = True
        except Exception:
            self._handle = None
            self._active = False

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    @property
    def active(self) -> bool:
        """Return True if a live Win32 Job Object handle was configured."""
        return self._active and self._handle is not None

    def assign_pid(self, pid: int) -> bool:
        """Attach an already-spawned process ID to this Job Object (best-effort)."""
        if not self.active or self._kernel32 is None or self._handle is None:
            return False
        proc_handle = None
        try:
            proc_handle = self._kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid)
            )
            if not proc_handle:
                return False
            return bool(self._kernel32.AssignProcessToJobObject(self._handle, proc_handle))
        except Exception:
            return False
        finally:
            if proc_handle:
                with contextlib.suppress(Exception):
                    self._kernel32.CloseHandle(proc_handle)

    def terminate(self, exit_code: int = 1) -> None:
        """Terminate all processes currently inside this Job Object."""
        if not self.active or self._kernel32 is None or self._handle is None:
            return
        with contextlib.suppress(Exception):
            self._kernel32.TerminateJobObject(self._handle, int(exit_code))

    def close(self) -> None:
        """Close the Job Object handle (triggers kill-on-close for remaining children)."""
        if self._kernel32 is not None and self._handle is not None:
            with contextlib.suppress(Exception):
                self._kernel32.CloseHandle(self._handle)
        self._handle = None
        self._active = False

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
