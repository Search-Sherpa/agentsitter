"""Measurement only: wall time, CPU time and processes started for every test, one at a time."""
import collections, ctypes, json, os, shutil, subprocess, sys, tempfile, time, unittest
from ctypes import wintypes

from tests.parallel import names_in


class Accounting(ctypes.Structure):
    _fields_ = [("user", ctypes.c_int64), ("kernel", ctypes.c_int64), ("u2", ctypes.c_int64), ("k2", ctypes.c_int64),
                ("faults", wintypes.DWORD), ("total", wintypes.DWORD), ("active", wintypes.DWORD), ("ended", wintypes.DWORD)]


k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateJobObjectW.restype = wintypes.HANDLE
k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
k.GetCurrentProcess.restype = wintypes.HANDLE
k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
job = k.CreateJobObjectW(None, None)
assert k.AssignProcessToJobObject(job, k.GetCurrentProcess()), ctypes.get_last_error()


def now():
    a = Accounting()
    assert k.QueryInformationJobObject(job, 1, ctypes.byref(a), ctypes.sizeof(a), None), ctypes.get_last_error()
    return time.perf_counter(), (a.user + a.kernel) / 1e7, a.total
