"""Run the suite on several processes at once: the same tests as `unittest discover`, sooner.

    python -m tests.parallel [--jobs N]

Each worker process takes one test at a time and reports it before it gets the next one. The run
passes only if every test that was discovered is reported as run and passed, and every worker ends
in order. So a worker that dies, says nothing or runs another number of tests fails the run.
"""

import argparse
import collections
import multiprocessing
import os
import sys
import time
import unittest
from multiprocessing import connection

LIMIT = 300  # seconds for one test; the slowest take well under one minute


def names_in(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from names_in(item)
        else:
            yield item.id()


def work(pipe):
    """In a worker: run each test whose name arrives, until None does, and report each one."""
    while True:
        name = pipe.recv()
        if name is None:
            return
        suite, result = unittest.TestLoader().loadTestsFromName(name), unittest.TestResult()
        found, began = list(names_in(suite)), time.monotonic()
        suite.run(result)
        problems = [f"{test}\n{text}" for test, text in result.errors + result.failures]
        problems += [f"{test}\npassed, and was expected to fail" for test in result.unexpectedSuccesses]
        if not result.wasSuccessful() and not problems:
            problems.append("failed without a word")
        pipe.send((result.testsRun if found == [name] else 0, problems, [why for _, why in result.skipped],
                   time.monotonic() - began))


class Worker:
    def __init__(self, context):
        self.pipe, theirs = context.Pipe()
        self.process = context.Process(target=work, args=(theirs,), daemon=True)
        self.process.start()
        theirs.close()

    def give(self, name, limit):
        self.name, self.limit, self.deadline = name, limit, time.monotonic() + limit
        try:
            self.pipe.send(name)
        except OSError:
            pass  # it has died; report() says so

    def report(self):
        """What came of the test: a report, the words for why there is none, or None for "not yet"."""
        alive = self.process.is_alive()  # asked first: a worker can report and then die
        try:
            if self.pipe.poll():
                return self.pipe.recv()
        except (EOFError, OSError):
            alive = False
        if not alive:
            self.process.join()
            return f"its worker ended with exit code {self.process.exitcode} and did not report it"
        if time.monotonic() > self.deadline:
            self.process.kill()
            return f"its worker did not report it within {self.limit} seconds"
        return None

    def finish(self):
        """End a worker that has nothing left to do. Returns what went wrong, if anything did."""
        try:
            self.pipe.send(None)
        except OSError:
            pass  # it has died, and its exit code says how
        self.process.join(60)
        if self.process.exitcode is None:
            self.process.kill()
            return "a worker did not end after its last test"
        if self.process.exitcode:
            return f"a worker ended with exit code {self.process.exitcode} after its last test"
        return None


def run(names, jobs, limit, say=print):
    """Run the named tests. Returns True if all of them ran, and all is well."""
    context = multiprocessing.get_context("spawn")
    began, waiting, idle, busy = time.monotonic(), collections.deque(names), [], []
    ran, skipped, times, bad = collections.Counter(), collections.Counter(), [], []

    def problem(what, text):
        bad.append(what)
        say(f"{'=' * 70}\nPROBLEM: {what}\n{text}")

    while waiting or busy:
        while waiting and len(busy) < jobs:
            worker = idle.pop() if idle else Worker(context)
            worker.give(waiting.popleft(), limit)
            busy.append(worker)
        connection.wait([end for worker in busy for end in (worker.pipe, worker.process.sentinel)], timeout=1)
        for worker in list(busy):
            report = worker.report()
            if report is None:
                continue
            busy.remove(worker)
            if isinstance(report, str):
                problem(worker.name, report)
                continue
            count, problems, reasons, took = report
            idle.append(worker)
            ran[worker.name] += count
            skipped.update(reasons)
            times.append((took, worker.name))
            for text in problems:
                problem(worker.name, text)
    for worker in idle:
        trouble = worker.finish()
        if trouble:
            problem("a worker", trouble)
    for name, count in collections.Counter(names).items():
        if ran[name] != count:
            problem(name, f"discovered {count} time(s), and ran {ran[name]}")
    if not names:
        problem("the suite", "no test was discovered")

    say("=" * 70)
    for took, name in sorted(times, reverse=True)[:10]:
        say(f"{took:6.1f} s  {name}")
    for why, count in skipped.items():
        say(f"skipped {count}: {why}")
    say(f"Discovered {len(names)} tests, ran {sum(ran.values())} in {time.monotonic() - began:.0f} s "
        f"on {jobs} workers, skipped {sum(skipped.values())}, problems {len(bad)}")
    say("FAILED" if bad else "OK")
    return not bad


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tests.parallel", description=__doc__.split("\n")[0])
    parser.add_argument("-s", "--start", default="tests", help="the folder with the tests")
    parser.add_argument("-t", "--top", default=".", help="the folder that the names of the tests start from")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1, help="how many at once")
    parser.add_argument("--limit", type=float, default=LIMIT, help="seconds that one test may take")
    chosen = parser.parse_args(argv)
    if chosen.jobs < 1:
        parser.error("--jobs must be 1 or more")
    sys.stdout.reconfigure(errors="backslashreplace", line_buffering=True)
    loader = unittest.TestLoader()
    names = list(names_in(loader.discover(chosen.start, top_level_dir=chosen.top)))
    if loader.errors:
        print("\n".join(loader.errors))
        print("FAILED: some tests could not be loaded")
        return 1
    return 0 if run(names, chosen.jobs, chosen.limit) else 1


if __name__ == "__main__":
    sys.exit(main())
