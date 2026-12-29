"""Run the suite on several processes at once: the same tests as `unittest discover`, sooner.

    python -m tests.parallel [--jobs N]

Each worker process discovers the same tests, takes one at a time by its place in that list, and
reports it before it gets the next one. The run passes only if every worker discovered the very same
list, every test on it is reported as run and passed, and every worker signs off and ends in order.
So a worker that dies, says nothing, finds other tests or runs another number of them fails the run.

A test is told apart by its name. So two tests with one name fail the run, and so does a `load_tests`
hook, which could build tests that differ in more than that. Use `unittest discover` for those.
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
MOST = 60  # workers; Windows can wait for no more than some sixty things at once
SIGNED_OFF = "signed off"


class Loader(unittest.TestLoader):
    def loadTestsFromModule(self, module, *args, **options):
        if hasattr(module, "load_tests"):
            self.errors.append(f"{module.__name__} has a load_tests hook, which only `unittest discover` can run")
        return super().loadTestsFromModule(module, *args, **options)


def discover(start, top):
    """The tests that `unittest discover` runs, in its order, and what could not be loaded."""
    def tests_in(suite):
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                yield from tests_in(item)
            else:
                yield item
    loader = Loader()
    return list(tests_in(loader.discover(start, top_level_dir=top))), loader.errors


def work(pipe, start, top, names):
    """In a worker: run each test whose place arrives, until None does, and report each one."""
    tests, errors = discover(start, top)
    same = [test.id() for test in tests] == names
    while True:
        place = pipe.recv()
        if place is None:
            pipe.send(SIGNED_OFF)
            return
        if not same:
            pipe.send((0, ["\n".join(["its worker did not discover the same tests", *errors])], [], 0.0))
            continue
        test, tests[place] = tests[place], None  # let go of what a test leaves on itself
        result, began = unittest.TestResult(), time.monotonic()
        unittest.TestSuite([test]).run(result)
        problems = [f"{test}\n{text}" for test, text in result.errors + result.failures]
        problems += [f"{test}\npassed, and was expected to fail" for test in result.unexpectedSuccesses]
        pipe.send((result.testsRun, problems, [why for _, why in result.skipped], time.monotonic() - began))


class Worker:
    def __init__(self, context, start, top, names):
        self.pipe, theirs = context.Pipe()
        self.process = context.Process(target=work, args=(theirs, start, top, names), daemon=True)
        self.process.start()
        theirs.close()

    def give(self, place, name, limit):
        self.place, self.name, self.limit, self.deadline = place, name, limit, time.monotonic() + limit
        try:
            self.pipe.send(place)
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
        last = None
        try:
            self.pipe.send(None)
            if self.pipe.poll(60):
                last = self.pipe.recv()
        except (EOFError, OSError):
            pass  # it has died, perhaps with exit code 0
        self.process.join(60)
        if self.process.exitcode is None:
            self.process.kill()
            return "a worker did not end after its last test"
        if self.process.exitcode or last != SIGNED_OFF:
            return f"a worker ended with exit code {self.process.exitcode} after its last test"
        return None


def run(names, start, top, jobs, limit, say=print):
    """Run the tests that were discovered under these names. Returns True if all is well."""
    context = multiprocessing.get_context("spawn")
    began, waiting, idle, busy = time.monotonic(), collections.deque(enumerate(names)), [], []
    ran, skipped, times, bad = collections.Counter(), collections.Counter(), [], []

    def problem(what, text):
        bad.append(what)
        say(f"{'=' * 70}\nPROBLEM: {what}\n{text}")

    while waiting or busy:
        while waiting and len(busy) < jobs:
            worker = idle.pop() if idle else Worker(context, start, top, names)
            worker.give(*waiting.popleft(), limit)
            busy.append(worker)
        connection.wait([worker.pipe for worker in busy], timeout=1)  # one that dies closes its pipe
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
            ran[worker.place] += count
            skipped.update(reasons)
            times.append((took, worker.name))
            for text in problems:
                problem(worker.name, text)
    for worker in idle:
        trouble = worker.finish()
        if trouble:
            problem("a worker", trouble)
    for place, name in enumerate(names):
        if ran[place] != 1:
            problem(name, f"was discovered, and ran {ran[place]} times")
    for name, count in collections.Counter(names).items():
        if count > 1:
            problem(name, f"{count} tests have this name, and only a name of its own tells a test apart")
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
    # Some tests wait more than they work, so two more workers than processors keep those busy.
    parser.add_argument("-j", "--jobs", type=int, default=(os.cpu_count() or 1) + 2, help=f"how many at once, up to {MOST}")
    parser.add_argument("--limit", type=float, default=LIMIT, help="seconds that one test may take")
    chosen = parser.parse_args(argv)
    if chosen.jobs < 1:
        parser.error("--jobs must be 1 or more")
    sys.stdout.reconfigure(errors="backslashreplace", line_buffering=True)
    tests, errors = discover(chosen.start, chosen.top)
    if errors:
        print("\n".join(errors))
        print("FAILED: some tests could not be loaded")
        return 1
    return 0 if run([test.id() for test in tests], chosen.start, chosen.top, min(chosen.jobs, MOST),
                    chosen.limit) else 1


if __name__ == "__main__":
    sys.exit(main())
