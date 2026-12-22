import ctypes
import subprocess
import sys
import threading
from typing import Optional

import psutil

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100


if sys.platform == "win32":
    from ctypes import wintypes

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class WindowsJobGuard:
    """Process-wide Windows Job Object that kills all child processes when the app exits."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handle: Optional[int] = None
        self._kernel32 = None
        if sys.platform == "win32":
            self._init_job()

    def _init_job(self) -> None:
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            k32.SetInformationJobObject.restype = ctypes.c_int
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = ctypes.c_int
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int

            h_job = k32.CreateJobObjectW(None, None)
            if not h_job:
                return

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                ctypes.c_void_p(h_job),
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                k32.CloseHandle(ctypes.c_void_p(h_job))
                return

            self._kernel32 = k32
            self._handle = int(h_job)
        except Exception:
            self._handle = None

    @property
    def is_active(self) -> bool:
        return bool(self._handle)

    def assign_process(self, proc: subprocess.Popen) -> bool:
        """Assign a running Popen child process to the kill-on-close Job Object."""
        if sys.platform != "win32" or not self._handle or not self._kernel32:
            return False

        with self._lock:
            if not self._handle:
                return False
            k32 = self._kernel32
            # Prefer Popen's native Win32 handle when available
            raw_handle = getattr(proc, "_handle", None)
            if raw_handle is not None:
                try:
                    ok = k32.AssignProcessToJobObject(
                        ctypes.c_void_p(self._handle),
                        ctypes.c_void_p(int(raw_handle)),
                    )
                    if ok:
                        return True
                except Exception:
                    pass

            # Fallback: open handle by PID
            h_proc = None
            try:
                h_proc = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, int(proc.pid))
                if not h_proc:
                    return False
                return bool(
                    k32.AssignProcessToJobObject(
                        ctypes.c_void_p(self._handle),
                        ctypes.c_void_p(h_proc),
                    )
                )
            except Exception:
                return False
            finally:
                if h_proc:
                    try:
                        k32.CloseHandle(ctypes.c_void_p(h_proc))
                    except Exception:
                        pass

    def close(self) -> None:
        """Close the Job Object handle, terminating any remaining child processes."""
        if sys.platform != "win32" or not self._kernel32:
            return
        with self._lock:
            if self._handle:
                try:
                    self._kernel32.CloseHandle(ctypes.c_void_p(self._handle))
                except Exception:
                    pass
                self._handle = None


_GLOBAL_JOB_GUARD: Optional[WindowsJobGuard] = None
_GUARD_LOCK = threading.Lock()


def get_job_guard() -> WindowsJobGuard:
    global _GLOBAL_JOB_GUARD
    if _GLOBAL_JOB_GUARD is None:
        with _GUARD_LOCK:
            if _GLOBAL_JOB_GUARD is None:
                _GLOBAL_JOB_GUARD = WindowsJobGuard()
    return _GLOBAL_JOB_GUARD


def suspend_process_tree(pid: int) -> bool:
    """Suspend a process and all recursive child processes."""
    try:
        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        for child in children:
            try:
                child.suspend()
            except Exception:
                pass
        proc.suspend()
        return True
    except Exception:
        return False


def resume_process_tree(pid: int) -> bool:
    """Resume a previously suspended process and all recursive child processes."""
    try:
        proc = psutil.Process(pid)
        proc.resume()
        for child in proc.children(recursive=True):
            try:
                child.resume()
            except Exception:
                pass
        return True
    except Exception:
        return False


def kill_process_tree(pid: int, popen_proc: Optional[subprocess.Popen] = None, wait_timeout: float = 3.0) -> None:
    """Forcefully terminate a process and all descendants, waiting for exit."""
    try:
        proc = psutil.Process(pid)
        targets = proc.children(recursive=True)
        targets.append(proc)
        for t in targets:
            try:
                t.resume()
            except Exception:
                pass
        for t in targets:
            try:
                t.kill()
            except Exception:
                pass
        try:
            psutil.wait_procs(targets, timeout=wait_timeout)
        except Exception:
            pass
    except psutil.NoSuchProcess:
        pass
    except Exception:
        if popen_proc is not None:
            try:
                popen_proc.kill()
            except Exception:
                pass

    # Windows safety net: ensure no descendant survived (e.g. wrapper shim)
    if sys.platform == "win32":
        still_alive = False
        if popen_proc is not None and popen_proc.poll() is None:
            still_alive = True
        else:
            try:
                still_alive = psutil.pid_exists(pid)
            except Exception:
                still_alive = False

        if still_alive:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=5,
                )
            except Exception:
                pass

    if popen_proc is not None:
        try:
            popen_proc.wait(timeout=wait_timeout)
        except Exception:
            pass
