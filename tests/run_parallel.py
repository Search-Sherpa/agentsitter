"""Run the whole test suite in several processes, and prove that no test was left out.

    python tests/run_parallel.py [--workers N] [--group-timeout SECONDS] [--tests DIR]

Most tests start git many times and wait for it, so one process leaves most of a
machine idle. This runs what `python -m unittest discover -s tests -t .` runs. It
fails when a test fails, when a module cannot be loaded, when a group does not end in
time, and when the number of tests that ran is not the number that was discovered.
"""

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

GROUP = 8


def flat(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flat(item)
        else:
            yield item.id()


def grouped(names):
    """Groups of tests of one class each, so that what a class sets up is not repeated for every test."""
    classes = {}
    for name in names:
        classes.setdefault(name.rsplit(".", 1)[0], []).append(name)
    return [tests[at:at + GROUP] for tests in classes.values() for at in range(0, len(tests), GROUP)]


def run_here(top, result_file, names):
    """What one process does: run these tests and leave the counts in a file, when all of it is over."""
    sys.path[0] = top  # as `python -m unittest` in that folder has it
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromNames(names))
    with open(result_file, "w", encoding="utf-8") as handle:
        json.dump({"ran": result.testsRun, "skipped": len(result.skipped), "ok": result.wasSuccessful()}, handle)
    return 0 if result.wasSuccessful() else 1


def run_group(group, top, timeout):
    """(number that ran, number skipped, what is wrong or "", seconds)

    The counts come from a file, because a test can print anything, and can end the process."""
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as folder:
        result_file = os.path.join(folder, "result.json")
        command = [sys.executable, os.path.abspath(__file__), "--run", top, result_file, *group]
        try:
            done = subprocess.run(command, cwd=top, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=timeout)
            text, code = done.stdout.decode("utf-8", "replace"), done.returncode
        except subprocess.TimeoutExpired as exc:
            text, code = (exc.stdout or b"").decode("utf-8", "replace") + f"\nnot finished after {timeout} seconds", 1
        try:
            with open(result_file, encoding="utf-8") as handle:
                result = json.load(handle)
        except (OSError, ValueError):
            result = {"ran": 0, "skipped": 0, "ok": False}
            text += "\nthe process left no result"
    good = code == 0 and result["ok"] and result["ran"] == len(group)
    return result["ran"], result["skipped"], "" if good else text + f"\nthe group failed (exit {code})", time.monotonic() - start


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--run"]:
        return run_here(argv[1], argv[2], argv[3:])
    parser = argparse.ArgumentParser(description="Run the test suite in several processes.")
    parser.add_argument("--workers", type=int, default=max(2, min(os.cpu_count() or 2, 12)))
    parser.add_argument("--group-timeout", type=float, default=420)
    parser.add_argument("--tests", default=str(Path(__file__).resolve().parent))
    args = parser.parse_args(argv)
    tests = Path(args.tests).resolve()
    top = tests.parent
    sys.path.insert(0, str(top))
    loader = unittest.TestLoader()
    names = list(flat(loader.discover(str(tests), top_level_dir=str(top))))
    for error in loader.errors:
        print(error)
    if loader.errors or not names or len(set(names)) != len(names):
        print("The tests could not be discovered.")
        return 1
    start, ran, skipped, failed, slow = time.monotonic(), 0, 0, 0, []
    groups = grouped(names)
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        jobs = {pool.submit(run_group, group, str(top), args.group_timeout): group for group in groups}
        for job in concurrent.futures.as_completed(jobs):
            count, skips, problem, seconds = job.result()
            ran, skipped = ran + count, skipped + skips
            slow.append((seconds, jobs[job][0].rsplit(".", 1)[0]))
            if problem:
                failed += 1
                shown = "\n".join(["", "=" * 70, "FAILED GROUP: " + " ".join(jobs[job]), problem])
                print(shown.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
    for seconds, name in sorted(slow, reverse=True)[:5]:
        print(f"{seconds:6.1f}s  {name}")
    print(f"Discovered {len(names)} tests, ran {ran} (skipped={skipped}) in {len(groups)} groups "
          f"with {args.workers} workers in {time.monotonic() - start:.0f}s")
    if failed or ran != len(names):
        print(f"FAILED: {failed} group(s), {len(names) - ran} test(s) did not run")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
