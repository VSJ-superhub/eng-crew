"""Run a command so that a time limit stops everything it started.

``subprocess.run`` kills only its direct child on a timeout. A test runner's
own processes — pytest-xdist workers, a server a test started — then live on,
keep the output pipes open (on Windows the caller waits for them for ever) and
load the computer under the next check.

Windows: the child is put in a job object, which holds every process it starts,
also one whose parent has already ended. POSIX: the child leads a new session,
so its process group is killed, and so is each descendant that left the group.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from typing import Any

log = logging.getLogger(__name__)

#: How long to wait for a killed tree to close its output.
_DRAIN_SECONDS = 10


def run(cmd: list[str], *, timeout: float, **options: Any) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` with captured text output, never a shell.

    On a timeout the whole process tree is killed and ``TimeoutExpired`` carries
    the output written up to then.
    """
    if sys.platform != "win32":
        options["start_new_session"] = True
    process = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", shell=False, **options)
    job = _windows_job(process) if sys.platform == "win32" else None
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(process, job)
        stdout, stderr = _drain(process)
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr) from None
    except BaseException:  # Ctrl+C: a new session does not receive it by itself
        _kill_tree(process, job)
        raise
    finally:
        if job is not None:
            _close_handle(job)
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


def _drain(process: subprocess.Popen[str]) -> tuple[str, str]:
    """The output of a killed tree. A process that escaped the kill can hold the
    pipes open; its output is then given up, not waited for."""
    try:
        return process.communicate(timeout=_DRAIN_SECONDS)
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        log.warning("a process of a stopped check still holds its output: %s", exc)
        return "", ""


def _kill_tree(process: subprocess.Popen[str], job: Any) -> None:
    if sys.platform == "win32":
        _kill_windows(process, job)
    else:
        _kill_posix(process)


def _kill_windows(process: subprocess.Popen[str], job: Any) -> None:
    # The tree walk first, while the parents are alive: it finds a process
    # that started before the job held its parent. The job then finds orphans.
    if process.poll() is None:
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("taskkill could not stop process %s: %s", process.pid, exc)
    if job is not None:
        _terminate_job(job)
    if process.poll() is None:
        process.kill()


def _descendants(pid: int) -> list[int]:
    """Every process below ``pid``, as ``ps`` sees the parents now."""
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                                 text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("cannot list processes: %s", exc)
        return []
    children: dict[int, list[int]] = {}
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, queue = [], [pid]
    while queue:
        below = children.get(queue.pop(), [])
        found += below
        queue += below
    return found


def _kill_posix(process: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":  # no process groups; _kill_windows does this
        return
    others = _descendants(process.pid)  # before the kill re-parents them
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for pid in others:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


# ── Windows job objects ──────────────────────────────────────────────────────

_EXTENDED_LIMIT_INFORMATION = 9
#: A process that asks to leave the job may; without this it could not start.
_BREAKAWAY_OK = 0x0800


def _kernel32() -> Any:
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


def _windows_job(process: subprocess.Popen[str]) -> Any:
    """A job holding ``process`` and what it starts from now on, or None."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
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

    class Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    try:
        k32 = _kernel32()
        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended()
        limits.BasicLimitInformation.LimitFlags = _BREAKAWAY_OK
        k32.SetInformationJobObject(job, _EXTENDED_LIMIT_INFORMATION,
                                    ctypes.byref(limits), ctypes.sizeof(limits))
        if not k32.AssignProcessToJobObject(job, int(getattr(process, "_handle"))):
            error = ctypes.WinError(ctypes.get_last_error())
            k32.CloseHandle(job)
            raise error
        return job
    except (OSError, AttributeError) as exc:  # taskkill still walks the tree
        log.info("no job object for process %s: %s", process.pid, exc)
        return None


def _terminate_job(job: Any) -> None:
    _kernel32().TerminateJobObject(job, 1)


def _close_handle(job: Any) -> None:
    _kernel32().CloseHandle(job)

