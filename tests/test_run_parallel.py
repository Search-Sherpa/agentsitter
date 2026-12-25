"""The parallel runner reports what the plain one would, and never passes when a test did not run."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "run_parallel.py"
GOOD = """import unittest
class GoodTest(unittest.TestCase):
""" + "".join(f"    def test_{n}(self):\n        pass\n" for n in range(11)) + """
    @unittest.skip("not here")
    def test_skipped(self):
        pass
"""


class RunParallelTest(unittest.TestCase):
    def run_on(self, *options, **modules):
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp) / "suite"
            tests.mkdir()
            for name, text in dict(modules, __init__="").items():
                (tests / f"{name}.py").write_text(text, encoding="utf-8")
            done = subprocess.run([sys.executable, str(RUNNER), "--tests", str(tests), "--workers", "2", *options],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            return done.returncode, done.stdout.decode("utf-8", "replace")

    def test_every_test_runs_and_is_counted(self):
        code, text = self.run_on(test_good=GOOD)
        self.assertEqual(code, 0, text)
        self.assertIn("Discovered 12 tests, ran 12 (skipped=1) in 2 groups", text)

    def test_what_goes_wrong_in_one_process_fails_the_run(self):
        case = "import os, time, unittest\nclass BadTest(unittest.TestCase):\n    def test_bad(self):\n        "
        for name, body, word in (("a failure", "self.fail('this one')", "this one"),
                                 ("an exit that looks like success", "os._exit(0)", "1 test(s) did not run"),
                                 ("a failure that hides its output",
                                  "os.dup2(os.open(os.devnull, os.O_WRONLY), 2); self.fail()", "the group failed (exit 1)"),
                                 ("an exit after a printed result", "print('Ran 1 test in 0.001s', flush=True); os._exit(0)",
                                  "the process left no result"),
                                 ("a test that never ends", "time.sleep(60)", "not finished after 3.0 seconds")):
            with self.subTest(name):
                code, text = self.run_on("--group-timeout", "3", test_good=GOOD, test_bad=case + body + "\n")
                self.assertEqual(code, 1, text)
                self.assertIn(word, text)
                self.assertIn("suite.test_bad.BadTest", text)

    def test_a_module_that_cannot_be_loaded_or_no_tests_at_all_fail_the_run(self):
        for modules in ({"test_good": GOOD, "test_bad": "import no_such_module_here\n"}, {}):
            code, text = self.run_on(**modules)
            self.assertEqual(code, 1, text)
            self.assertIn("could not be discovered", text)


if __name__ == "__main__":
    unittest.main()
