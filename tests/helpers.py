"""Shared test fixtures: throwaway signing keys, git repos, stub advisor CLIs, CLI runs."""

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STUBS = REPO_ROOT / "tests" / "stubs"
NAMESPACE = "agentsitter"


def need(tool):
    path = shutil.which(tool)
    if not path:
        raise RuntimeError(f"{tool} is required to run this test suite")
    return path


def make_key(directory, name):
    """Create an unencrypted ed25519 key pair. Returns (private, public) paths."""
    private = Path(directory) / name
    subprocess.run(
        [need("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(private)],
        check=True, capture_output=True,
    )
    return private, Path(str(private) + ".pub")


def trust(directory, public_key, identity="approver"):
    """Write an allowed-signers file trusting one public key."""
    path = Path(directory) / "allowed_signers"
    key = Path(public_key).read_text(encoding="utf-8").strip()
    # open() rather than Path.write_text: its newline argument needs Python 3.10.
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(f'{identity} namespaces="{NAMESPACE}" {key}\n')
    return path


def git(repo, *args, env=None, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env=env, check=check)


_made = {}


def copy_of(build, directory):
    """Copy into the directory what build(folder) makes. It is made once: git is slow to start on some systems."""
    if build not in _made:
        folder = tempfile.TemporaryDirectory()
        atexit.register(folder.cleanup)
        build(Path(folder.name))
        _made[build] = folder
    shutil.copytree(_made[build].name, directory, dirs_exist_ok=True)


def still(repo):
    """Nothing in the background after a commit or a push: its lock file would come and go in a copy."""
    git(repo, "config", "maintenance.auto", "false")


def make_repo(directory):
    """An initialised repo with one commit and a local identity."""
    copy_of(_new_repo, directory)
    return Path(directory)


def _new_repo(repo):
    git(repo, "init", "-q")
    still(repo)
    git(repo, "config", "user.name", "Test Builder")
    git(repo, "config", "user.email", "builder@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "seed")


def base_env(tmp, config=None, family="claude", stub_mode="verdict"):
    """An isolated environment: own state dir, own config, stub advisors first on PATH."""
    tmp = Path(tmp)
    env = dict(os.environ)
    for name in list(env):
        if name.startswith("AGENTSITTER_") or name in ("ADVISOR_DEPTH", "CLAUDECODE", "GEMINI_CLI", "CODEX_THREAD_ID",
                                                       "ANTIGRAVITY_CONVERSATION_ID"):
            del env[name]
    config_file = tmp / "config.json"
    config_file.write_text(json.dumps(config or {}), encoding="utf-8")
    # The grok wrapper checks a login file before it runs; give it a live one.
    grok_login = tmp / "grok-auth.json"
    grok_login.write_text('{"expires_at": "2099-01-01T00:00:00Z"}\n', encoding="utf-8")
    env.update({
        "ASK_GROK_AUTH_FILE": str(grok_login),
        "AGENTSITTER_CONFIG": str(config_file),
        "AGENTSITTER_STATE_DIR": str(tmp / "state"),
        "PYTHONPATH": str(REPO_ROOT),
        "PATH": str(STUBS) + os.pathsep + env["PATH"],
        "STUB_MODE": stub_mode,
        "STUB_LOG": str(tmp / "stub-calls.log"),
    })
    if family:
        env["AGENTSITTER_HOST_FAMILY"] = family
    return env


def cli(args, env, cwd, stdin=None):
    """Run the agentsitter CLI as a subprocess. Returns CompletedProcess.

    `stdin` is text sent through a pipe. Without it stdin is the null device, never
    the test runner's own stdin: that is a pipe in CI and a terminal on a desk.
    """
    source = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    return subprocess.run([sys.executable, "-m", "agentsitter", *args],
                          capture_output=True, text=True, env=env, cwd=str(cwd), **source)


# Runs the CLI with the console's own input as stdin, in a console nobody sees.
_CONSOLE_LAUNCHER = """
import subprocess, sys
with open("CONIN$") as console:
    sys.exit(subprocess.run([sys.executable, "-m", "agentsitter", *sys.argv[1:]], stdin=console).returncode)
"""


def cli_at_terminal(args, env, cwd):
    """Like cli, but stdin is a real terminal: a Windows console or a POSIX pty."""
    if os.name == "nt":
        return subprocess.run([sys.executable, "-c", _CONSOLE_LAUNCHER, *args],
                              capture_output=True, text=True, env=env, cwd=str(cwd),
                              stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    import pty
    master, slave = pty.openpty()
    try:
        return subprocess.run([sys.executable, "-m", "agentsitter", *args],
                              capture_output=True, text=True, env=env, cwd=str(cwd), stdin=slave)
    finally:
        os.close(slave)
        os.close(master)


def cli_bytes(args, env, cwd):
    """Like cli, but stdout and stderr come back as raw bytes, undecoded."""
    return subprocess.run([sys.executable, "-m", "agentsitter", *args],
                          capture_output=True, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL)
