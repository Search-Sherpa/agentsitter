"""Measurement only: which git the tests get, and what one call costs."""
import shutil, subprocess, sys, tempfile
from tests import measure_job as m
print("RESULT", sys.argv[1], "git", shutil.which("git"), "| bash", shutil.which("bash"), "| temp", tempfile.gettempdir())
for what in (["git", "rev-parse", "HEAD"], ["bash", "-c", "true"]):
    a = m.now()
    for _ in range(100):
        subprocess.run(what, capture_output=True, stdin=subprocess.DEVNULL)
    b = m.now()
    print("RESULT", sys.argv[1], what[0], f"{(b[0]-a[0])*10:.1f} ms, {(b[2]-a[2])/100:.1f} processes")
