"""Ending a browser whose Playwright driver is gone, on Windows.

The driver normally closes the browser, also when Python dies. When the driver
is killed too (out of memory, a killed process tree), Windows keeps a page that
is busy running, with all its memory. So the driver and the browser it starts
are put in a job, which the system ends together with this process.
"""

from __future__ import annotations

import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _KILL_ON_JOB_CLOSE = 0x2000
    _EXTENDED_LIMITS = 9
    _SET_QUOTA_AND_TERMINATE = 0x0101

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _k32.CloseHandle.argtypes = (wintypes.HANDLE,)

    def tie(pid: int | None) -> int | None:
        """Put process `pid` and all it starts from now on in a job that ends
        with this process or with `release`. None when the system refuses."""
        job = _k32.CreateJobObjectW(None, None) if pid else None
        if not job:
            return None
        limits = _ExtendedLimits(_BasicLimits(LimitFlags=_KILL_ON_JOB_CLOSE))
        size = ctypes.sizeof(limits)
        process = _k32.OpenProcess(_SET_QUOTA_AND_TERMINATE, False, pid)
        tied = (
            process
            and _k32.SetInformationJobObject(job, _EXTENDED_LIMITS, ctypes.byref(limits), size)
            and _k32.AssignProcessToJobObject(job, process)
        )
        if process:
            _k32.CloseHandle(process)
        if tied:
            return job
        _k32.CloseHandle(job)
        return None

    def release(job: int | None) -> None:
        """End whatever is still running in the job."""
        if job:
            _k32.CloseHandle(job)

else:

    def tie(pid: int | None) -> int | None:
        return None

    def release(job: int | None) -> None:
        pass


def driver_pid(playwright) -> int | None:
    """The process id of a started Playwright's driver; None if Playwright no
    longer keeps it there."""
    try:
        return playwright._impl_obj._connection._transport._proc.pid
    except AttributeError:
        return None
