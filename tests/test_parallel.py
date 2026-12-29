"""The parallel runner fails whenever a test did not run, or was not heard of again."""

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "parallel.py"


class ParallelRunnerTest(unittest.TestCase):
    def suite(self, body, *options):
        """Run a suite made of this one module. Returns the exit code and all the output."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name) / "made"
        folder.mkdir()
        (folder / "__init__.py").touch()
        (folder / "test_made.py").write_text(
            "import atexit, os, time, unittest\n" + textwrap.dedent(body), encoding="utf-8")
        done = subprocess.run([sys.executable, "-B", str(RUNNER), "-s", str(folder), "-t", tmp.name, "-j", "2", *options],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        return done.returncode, done.stdout

    def assert_fails(self, body, *words, options=()):
        code, output = self.suite(body, *options)
        self.assertEqual(code, 1, output)
        for word in words:
            self.assertIn(word, output)
        self.assertTrue(output.rstrip().endswith("FAILED") or "FAILED:" in output, output)

    def test_a_suite_that_passes(self):
        code, output = self.suite("""
            class T(unittest.TestCase):
                def test_a(self): pass
                def test_b(self): self.assertEqual(os.getcwd(), os.getcwd())
                @unittest.skip("not today")
                def test_c(self): pass
                @unittest.expectedFailure
                def test_d(self): self.fail()
            """)
        self.assertEqual(code, 0, output)
        self.assertIn("skipped 1: not today", output)
        self.assertIn("Discovered 4 tests, ran 4 ", output)
        self.assertTrue(output.rstrip().endswith("OK"), output)

    def test_every_way_to_fail_is_a_failure(self):
        self.assert_fails("""
            class T(unittest.TestCase):
                def test_fails(self): self.fail("words of a failure")
                def test_breaks(self): raise ValueError("words of an error")
                def test_exits(self): raise SystemExit(0)
                @unittest.expectedFailure
                def test_passes_after_all(self): pass
                def test_part(self):
                    with self.subTest(part=7): self.fail()
            """, "words of a failure", "words of an error", "SystemExit", "was expected to fail", "part=7",
                          "Discovered 5 tests, ran 5 ", "problems 5")

    def test_a_worker_that_crashes(self):
        self.assert_fails("""
            class T(unittest.TestCase):
                def test_a(self): os._exit(7)
                def test_b(self): pass
                def test_c(self): pass
                def test_d(self): pass
            """, "PROBLEM: made.test_made.T.test_a\nits worker ended with exit code 7", "Discovered 4 tests, ran 3 ")

    def test_a_worker_that_ends_well_and_reports_nothing(self):
        self.assert_fails("""
            class T(unittest.TestCase):
                def test_a(self): os._exit(0)
                def test_b(self): pass
            """, "PROBLEM: made.test_made.T.test_a\nits worker ended with exit code 0", "Discovered 2 tests, ran 1 ")

    def test_a_worker_that_never_reports(self):
        self.assert_fails("""
            class T(unittest.TestCase):
                def test_a(self): time.sleep(600)
            """, "its worker did not report it within 5.0 seconds", "Discovered 1 tests, ran 0 ",
                          options=("--limit", "5"))

    def test_a_worker_that_breaks_after_its_last_test(self):
        self.assert_fails("""
            class T(unittest.TestCase):
                def test_a(self): atexit.register(os._exit, 5)
            """, "a worker ended with exit code 5 after its last test", "Discovered 1 tests, ran 1 ")

    def test_a_test_that_was_discovered_and_did_not_run(self):
        """`unittest discover` calls this OK, with 0 tests run."""
        self.assert_fails("""
            class T(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise unittest.SkipTest("none of them")
                def test_a(self): pass
            """, "was discovered, and ran 0 times", "Discovered 1 tests, ran 0 ")

    def test_a_worker_that_ends_quietly_while_it_has_nothing_to_do(self):
        self.assert_fails("""
            import threading
            class T(unittest.TestCase):
                def test_a(self): threading.Timer(0.3, os._exit, args=(0,)).start()
                def test_b(self): time.sleep(3)
            """, "a worker ended with exit code 0 after its last test", "Discovered 2 tests, ran 2 ", "problems 1")

    def test_the_very_test_that_was_discovered_is_run(self):
        """It has a setting of its own, and one made again from its name would pass."""
        self.assert_fails("""
            class T(unittest.TestCase):
                wrong = False
                def test_a(self): self.assertFalse(self.wrong, "words of the setting")
            def load_tests(loader, tests, pattern):
                test = T("test_a")
                test.wrong = True
                return unittest.TestSuite([test])
            """, "words of the setting", "Discovered 1 tests, ran 1 ", "problems 1")

    def test_two_tests_with_one_name(self):
        """Each worker has them in another order here, so both run the one that passes."""
        self.assert_fails("""
            import multiprocessing
            class T(unittest.TestCase):
                wrong = False
                def test_a(self): self.assertFalse(self.wrong)
            def load_tests(loader, tests, pattern):
                pair = [T("test_a"), T("test_a")]
                pair[multiprocessing.current_process().name.endswith("-1")].wrong = True
                return unittest.TestSuite(pair)
            """, "PROBLEM: made.test_made.T.test_a\n2 tests have this name", "Discovered 2 tests, ran 2 ", "problems 1")

    def test_a_worker_that_discovers_other_tests(self):
        self.assert_fails("""
            import multiprocessing
            class T(unittest.TestCase):
                def test_b(self): pass
                if not multiprocessing.parent_process():
                    def test_a(self): pass
                else:
                    def test_c(self): pass
            """, "its worker found made.test_made.T.test_b in its place", "Discovered 2 tests, ran 0 ")

    def test_a_module_that_cannot_be_loaded(self):
        self.assert_fails("import no_such_module_anywhere", "no_such_module_anywhere", "could not be loaded")

    def test_a_suite_without_tests(self):
        self.assert_fails("", "no test was discovered")


if __name__ == "__main__":
    unittest.main()
