"""The repositories that the tests copy hold still while they are copied."""

import os
import tempfile
import unittest
from pathlib import Path

from . import helpers
from .test_autonomous_git import _pushed


class PreparedRepositoryTest(unittest.TestCase):
    def test_git_starts_nothing_in_the_background(self):
        """After a commit or a push git can go on alone, with a lock file that comes and goes."""
        with tempfile.TemporaryDirectory() as tmp:
            helpers.copy_of(_pushed, tmp)
            repo, traced = Path(tmp) / "repo", dict(os.environ, GIT_TRACE="1")
            helpers.git(repo, "remote", "set-url", "origin", str(Path(tmp) / "remote.git"))
            said = [helpers.git(repo, *args, env=traced).stderr for args in (
                ("commit", "-q", "--allow-empty", "-m", "more"), ("push", "-q", "origin", "main"))]
        self.assertIn("receive-pack", said[1])  # the trace works, on both ends
        self.assertNotIn("maintenance", "".join(said))


if __name__ == "__main__":
    unittest.main()
