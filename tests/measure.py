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


def cost(label, argv, count=20):
    a = now()
    for _ in range(count):
        subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)
    b = now()
    print(f"UNIT {label}: {(b[0]-a[0])/count*1000:.0f} ms wall, {(b[1]-a[1])/count*1000:.0f} ms cpu, {(b[2]-a[2])/count:.1f} processes", flush=True)


print("cpus", os.cpu_count(), "temp", tempfile.gettempdir(), "git", shutil.which("git"), "bash", shutil.which("bash"))
cost("git --version", ["git", "--version"])
cost("git rev-parse", ["git", "rev-parse", "HEAD"])
cost("python -c pass", [sys.executable, "-c", "pass"])
cost("agentsitter --help", [sys.executable, "-m", "agentsitter", "--help"])
cost("bash -c true", ["bash", "-c", "true"])
rows = []
suite = unittest.TestLoader().discover("tests", top_level_dir=".")


def tests(s):
    for item in s:
        if isinstance(item, unittest.TestSuite):
            yield from tests(item)
        else:
            yield item


for test in list(tests(suite)):
    a = now()
    result = unittest.TestResult()
    test.run(result)
    b = now()
    rows.append((b[0] - a[0], b[1] - a[1], b[2] - a[2], test.id()))
    if not result.wasSuccessful():
        print("BAD", test.id(), result.errors, result.failures)
total = [sum(r[i] for r in rows) for i in range(3)]
print(f"TOTAL wall {total[0]:.0f} s, cpu {total[1]:.0f} s, processes {total[2]}, tests {len(rows)}")
files = collections.defaultdict(lambda: [0, 0, 0, 0])
for wall, cpu, procs, name in rows:
    f = files[".".join(name.split(".")[:3])]
    for i, v in enumerate((wall, cpu, procs, 1)):
        f[i] += v
for name, f in sorted(files.items(), key=lambda x: -x[1][0])[:30]:
    print(f"CLASS {f[0]:6.1f} s wall {f[1]:6.1f} s cpu {f[2]:6} procs {f[3]:4} tests {name}")
for r in sorted(rows, reverse=True)[:40]:
    print(f"TEST {r[0]:6.1f} s wall {r[1]:6.1f} s cpu {r[2]:5} procs {r[3]}")
