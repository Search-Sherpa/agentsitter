"""Measurement only: the same tests with the temporary folder on one disk and on the other, by turns."""
import os, subprocess, sys, time
SETS = (["tests.test_supervise.RefuseTest"], ["tests.test_supervise_resume.SignalTest", "tests.test_supervise_resume.RetryTest"],
        ["tests.test_supervise_resume.ApprovalTest"], ["tests.test_autonomous_git.AutonomousFeatureBranchTest"])
os.makedirs("D:/t", exist_ok=True)
for turn in range(4):
    env = dict(os.environ)
    if turn % 2:
        env.update(TEMP="D:\\t", TMP="D:\\t")
    began = time.time()
    running = [subprocess.Popen([sys.executable, "-m", "unittest", *names], env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL) for names in SETS]
    left, took = dict(enumerate(running)), {}
    while left:
        for n, p in list(left.items()):
            if p.poll() is not None:
                took[n] = time.time() - began
                del left[n]
        time.sleep(0.1)
    print("RESULT", "D" if turn % 2 else "C", "sum", round(sum(took.values())), [round(took[n]) for n in range(4)],
          "exit", [p.returncode for p in running], flush=True)
