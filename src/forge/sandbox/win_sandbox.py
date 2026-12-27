"""Pure-Python Win32 Low-Integrity Restricted Token sandbox (no Docker/WSL2 required).

Uses Windows Mandatory Integrity Control (MIC) via `CreateRestrictedToken` +
`SetTokenInformation(TokenIntegrityLevel, S-1-16-4096)` + `CreateProcessAsUserW`
so child processes cannot modify, create, or delete medium-integrity files
(other repositories, `%USERPROFILE%`, system directories, or HKCU).
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from forge.errors import ForgeError
from forge.safety.redact import redact_text
from forge.sandbox.win_job import WindowsJobObject
from forge.tools.base import tail_text
from forge.types import CommandExecution

_LOW_INTEGRITY_SID = "S-1-16-4096"
_DISABLE_MAX_PRIVILEGE = 0x1
_TOKEN_INTEGRITY_LEVEL = 25
_SE_GROUP_INTEGRITY = 0x00000020
_TOKEN_ACCESS = 0x0008 | 0x0002 | 0x0001 | 0x0080 | 0x0020
_HANDLE_FLAG_INHERIT = 0x00000001
_STARTF_USESTDHANDLES = 0x00000100
_CREATE_NO_WINDOW = 0x08000000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_STILL_ACTIVE = 259


def _build_unicode_env_block(env: dict[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    raw = "".join(f"{k}={v}\0" for k, v in items) + "\0"
    return ctypes.create_unicode_buffer(raw)


def _read_handle_bounded(
    kernel32: Any,
    handle: Any,
    bucket: list[str],
    max_buf: int,
    lock: threading.Lock,
) -> None:
    from ctypes import wintypes

    buf = ctypes.create_string_buffer(8192)
    read_bytes = wintypes.DWORD(0)
    total = 0
    while True:
        ok = kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(read_bytes), None)
        if not ok or read_bytes.value == 0:
            break
        text = buf.raw[: read_bytes.value].decode("utf-8", errors="replace")
        with lock:
            bucket.append(text)
            total += len(text)
            while total > max_buf and len(bucket) > 1:
                total -= len(bucket.pop(0))


def _win_last_error() -> int:
    fn = getattr(ctypes, "get_last_error", None)
    return int(fn()) if callable(fn) else 0


def _create_low_il_token(advapi32: Any, kernel32: Any) -> tuple[Any, Any, Any]:
    """Create a restricted primary token lowered to Low Integrity (S-1-16-4096)."""
    from ctypes import wintypes

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]

    class _TokenMandatoryLabel(ctypes.Structure):
        _fields_ = [("Label", _SidAndAttributes)]

    h_tok = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), _TOKEN_ACCESS, ctypes.byref(h_tok)
    ):
        err = _win_last_error()
        raise ForgeError(f"Win32 OpenProcessToken failed (error {err}).")

    h_restricted = wintypes.HANDLE()
    p_sid = wintypes.LPVOID()
    try:
        if not advapi32.CreateRestrictedToken(
            h_tok, _DISABLE_MAX_PRIVILEGE, 0, None, 0, None, 0, None, ctypes.byref(h_restricted)
        ):
            err = _win_last_error()
            raise ForgeError(f"Win32 CreateRestrictedToken failed (error {err}).")
        if not advapi32.ConvertStringSidToSidW(_LOW_INTEGRITY_SID, ctypes.byref(p_sid)):
            err = _win_last_error()
            raise ForgeError(f"Win32 ConvertStringSidToSidW failed (error {err}).")
        sid_len = int(advapi32.GetLengthSid(p_sid))
        tml_size = ctypes.sizeof(_TokenMandatoryLabel)
        # Allocate one contiguous buffer holding TOKEN_MANDATORY_LABEL followed by the SID bytes
        # so SetTokenInformation never reads past the struct boundary.
        info_buf = ctypes.create_string_buffer(tml_size + sid_len)
        sid_dest_addr = ctypes.addressof(info_buf) + tml_size
        ctypes.memmove(sid_dest_addr, p_sid, sid_len)
        tml = _TokenMandatoryLabel.from_buffer(info_buf)
        tml.Label.Sid = wintypes.LPVOID(sid_dest_addr)
        tml.Label.Attributes = _SE_GROUP_INTEGRITY
        if not advapi32.SetTokenInformation(
            h_restricted, _TOKEN_INTEGRITY_LEVEL, info_buf, tml_size + sid_len
        ):
            err = _win_last_error()
            raise ForgeError(f"Win32 SetTokenInformation(LowIL) failed (error {err}).")
        return h_tok, h_restricted, p_sid
    except Exception:
        if p_sid.value:
            kernel32.LocalFree(p_sid)
        if h_restricted.value:
            kernel32.CloseHandle(h_restricted)
        if h_tok.value:
            kernel32.CloseHandle(h_tok)
        raise


def _configure_win32_apis(advapi32: Any, kernel32: Any) -> None:
    from ctypes import wintypes

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.LPVOID]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL
    kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel32.SetHandleInformation.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.CreateRestrictedToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.CreateRestrictedToken.restype = wintypes.BOOL
    advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID)]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    advapi32.GetLengthSid.argtypes = [wintypes.LPVOID]
    advapi32.GetLengthSid.restype = wintypes.DWORD
    advapi32.SetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    advapi32.SetTokenInformation.restype = wintypes.BOOL
    advapi32.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.CreateProcessAsUserW.restype = wintypes.BOOL


class WindowsRestrictedSandbox:
    """Executes commands under a Win32 Low-Integrity Restricted Token (read-mostly MIC jail).

    Matches `DockerSandbox` / `OSSandbox` `.run(...)` contract. Child processes run with
    stripped privileges and Low Integrity (`S-1-16-4096`), preventing writes/deletes against
    medium-integrity files across the host without requiring Docker, WSL2, or admin rights.
    """

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()

    @staticmethod
    def is_available() -> bool:
        """Return True on Windows when advapi32/kernel32 APIs are reachable."""
        return sys.platform == "win32"

    def run(
        self,
        shell_cmd: str,
        *,
        workdir_rel: str = ".",
        timeout_seconds: float = 120.0,
        max_output_chars: int = 20_000,
    ) -> CommandExecution:
        if sys.platform != "win32":
            raise ForgeError(
                f"Windows restricted-token sandbox is unavailable on platform '{sys.platform}'.",
                hint="Use `--sandbox os` (bwrap/sandbox-exec) or `--sandbox docker`.",
            )
        from ctypes import wintypes

        from forge.tools.shell import _can_run_without_shell, build_sanitized_env

        target_dir = (
            self.repo_root if workdir_rel in {"", "."} else (self.repo_root / workdir_rel).resolve()
        )
        try:
            rel_safe = target_dir.relative_to(self.repo_root).as_posix()
        except ValueError as exc:
            raise ForgeError(
                f"Windows sandbox workdir escapes repo root: {workdir_rel!r}",
                hint="Provide a relative path inside the repository.",
            ) from exc

        class _SecurityAttributes(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL),
            ]

        class _StartupInfoW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD),
                ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD),
                ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD),
                ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
                ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE),
            ]

        class _ProcessInformation(ctypes.Structure):
            _fields_ = [
                ("hProcess", wintypes.HANDLE),
                ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD),
            ]

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _configure_win32_apis(advapi32, kernel32)

        sub_env = build_sanitized_env(cwd=str(target_dir))
        direct_argv = _can_run_without_shell(shell_cmd, sub_env)
        if direct_argv is not None:
            cmdline = subprocess.list2cmdline(direct_argv)
        else:
            comspec = sub_env.get("COMSPEC") or os.environ.get("COMSPEC") or "cmd.exe"
            cmdline = f'"{comspec}" /d /s /c "{shell_cmd}"'

        start = time.perf_counter()
        h_tok, h_res, p_sid = _create_low_il_token(advapi32, kernel32)
        out_r = wintypes.HANDLE()
        out_w = wintypes.HANDLE()
        err_r = wintypes.HANDLE()
        err_w = wintypes.HANDLE()
        pi = _ProcessInformation()
        timed_out = False
        exit_code = -1
        out_buf: list[str] = []
        err_buf: list[str] = []
        lock = threading.Lock()
        max_buf = max(4096, max_output_chars * 4)
        t_out: threading.Thread | None = None
        t_err: threading.Thread | None = None

        try:
            sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), None, True)
            if not kernel32.CreatePipe(
                ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(sa), 0
            ):
                raise ForgeError(
                    f"Win32 CreatePipe(stdout) failed (error {ctypes.get_last_error()})."
                )
            if not kernel32.CreatePipe(
                ctypes.byref(err_r), ctypes.byref(err_w), ctypes.byref(sa), 0
            ):
                raise ForgeError(
                    f"Win32 CreatePipe(stderr) failed (error {ctypes.get_last_error()})."
                )
            kernel32.SetHandleInformation(out_r, _HANDLE_FLAG_INHERIT, 0)
            kernel32.SetHandleInformation(err_r, _HANDLE_FLAG_INHERIT, 0)

            si = _StartupInfoW()
            si.cb = ctypes.sizeof(_StartupInfoW)
            si.dwFlags = _STARTF_USESTDHANDLES
            si.hStdOutput = out_w
            si.hStdError = err_w
            env_block = _build_unicode_env_block(sub_env)
            cmd_buf = ctypes.create_unicode_buffer(cmdline)
            flags = _CREATE_NO_WINDOW | _CREATE_UNICODE_ENVIRONMENT

            with WindowsJobObject() as job:
                if not advapi32.CreateProcessAsUserW(
                    h_res,
                    None,
                    cmd_buf,
                    None,
                    None,
                    True,
                    flags,
                    ctypes.byref(env_block),
                    str(target_dir),
                    ctypes.byref(si),
                    ctypes.byref(pi),
                ):
                    raise ForgeError(
                        f"Win32 CreateProcessAsUserW (Low-IL) failed (error {ctypes.get_last_error()})."
                    )
                try:
                    job.assign_pid(int(pi.dwProcessId))
                except Exception:
                    kernel32.TerminateProcess(pi.hProcess, 1)
                    raise
                # Close child pipe ends in parent immediately so EOF triggers on child exit.
                kernel32.CloseHandle(out_w)
                out_w = wintypes.HANDLE()
                kernel32.CloseHandle(err_w)
                err_w = wintypes.HANDLE()

                t_out = threading.Thread(
                    target=_read_handle_bounded,
                    args=(kernel32, out_r, out_buf, max_buf, lock),
                    daemon=True,
                )
                t_err = threading.Thread(
                    target=_read_handle_bounded,
                    args=(kernel32, err_r, err_buf, max_buf, lock),
                    daemon=True,
                )
                t_out.start()
                t_err.start()

                timeout_ms = max(100, int(timeout_seconds * 1000))
                wait_rc = kernel32.WaitForSingleObject(pi.hProcess, timeout_ms)
                if wait_rc == _WAIT_TIMEOUT:
                    timed_out = True
                    job.terminate()
                    kernel32.TerminateProcess(pi.hProcess, 1)
                    kernel32.WaitForSingleObject(pi.hProcess, 2000)
                elif wait_rc == _WAIT_OBJECT_0:
                    ec = wintypes.DWORD(_STILL_ACTIVE)
                    if kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(ec)):
                        exit_code = int(ec.value)
        finally:
            if t_out is not None:
                t_out.join(timeout=2.0)
            if t_err is not None:
                t_err.join(timeout=2.0)
            for h in (out_w, err_w, out_r, err_r, pi.hThread, pi.hProcess, h_res, h_tok):
                raw_h = h.value if hasattr(h, "value") else h
                if raw_h:
                    with contextlib.suppress(Exception):
                        kernel32.CloseHandle(raw_h)
            raw_sid = p_sid.value if hasattr(p_sid, "value") else p_sid
            if raw_sid:
                with contextlib.suppress(Exception):
                    kernel32.LocalFree(raw_sid)

        with lock:
            stdout = redact_text("".join(out_buf))
            stderr = redact_text("".join(err_buf))
        if timed_out:
            exit_code = -1
            stderr = (
                stderr + f"\nWin32 Low-IL command timed out after {timeout_seconds}s."
            ).strip()

        duration_ms = int((time.perf_counter() - start) * 1000)
        stdout_tail, out_t = tail_text(stdout, max_output_chars)
        stderr_tail, err_t = tail_text(stderr, max_output_chars)
        combined_tail, comb_t = tail_text(
            (stdout + ("\n" + stderr if stderr else "")).strip(), max_output_chars
        )
        return CommandExecution(
            command=redact_text(shell_cmd),
            cwd=f"win-lowil:{'.' if rel_safe in {'', '.'} else rel_safe}",
            exit_code=exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            combined_tail=combined_tail,
            duration_ms=duration_ms,
            truncated=out_t or err_t or comb_t,
            timed_out=timed_out,
        )
