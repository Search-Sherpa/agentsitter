"""The branch-aware waiver for our git hooks. Standard library only.

With `git.autonomous_feature_branch` on, a commit on a feature branch and a
non-force push of a feature branch to an allowed remote need no signed approval.
Anything else is still lane 3. The rule is fail-closed: every check that cannot
be settled, and every git command that errors, counts as "not allowed", and the
caller then falls through to the ordinary signed-approval block.

Only `pre-commit` and `pre-push` are ever waived. The shell rules in `lanes.py`
are not touched: an amend, `--no-verify`, `git -C ...`, a changed directory or an
environment assignment still makes the command itself lane 3.
"""

import fnmatch
import os

from . import gitscan

HEADS = "refs/heads/"
UPDATE_FIELDS = 4  # local ref, local id, remote ref, remote id


def text(raw):
    """A git answer as text. A name that is not valid UTF-8 cannot be compared, so it is an error."""
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise gitscan.ScanError("a ref name is not valid UTF-8, so it cannot be compared") from None


class Branches:
    """Which branch refs are protected: the configured ones and each remote's default."""

    def __init__(self, git, settings):
        self.patterns = [(name if name.casefold().startswith("refs/") else HEADS + name).casefold()
                         for name in settings["protected_branches"]]
        self.defaults = set()
        for remote in settings["allowed_remotes"]:
            head = text(git.run(["symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD"], ok=(0, 1)).stdout)
            if not head:
                continue
            prefix = f"refs/remotes/{remote}/"
            if not head.startswith(prefix) or head == prefix:
                raise gitscan.ScanError(f"{prefix}HEAD points at {head}, which is not a branch of that remote")
            self.defaults.add((HEADS + head[len(prefix):]).casefold())

    def protects(self, ref):
        """True when the full ref is protected. Case is ignored, so `Main` is `main`."""
        folded = ref.casefold()
        return folded in self.defaults or any(fnmatch.fnmatchcase(folded, p) for p in self.patterns)


def _config_value(git, key, boolean=False):
    """A config value as git resolves it, or None when it is unset.

    A key written with no value (a bare `recurse` line) is true to git, so a boolean
    read goes through `--type=bool` rather than reading the empty text as "off".
    """
    args = ["config", "--get"] + (["--type=bool"] if boolean else []) + [key]
    done = git.run(args, ok=(0, 1))
    return text(done.stdout) if done.returncode == 0 else None


def _merge_in_progress(git):
    path = text(git.run(["rev-parse", "--git-path", "MERGE_HEAD"]).stdout)
    if not path:
        raise gitscan.ScanError("git could not name its MERGE_HEAD path")
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise gitscan.ScanError(f"cannot tell whether a merge is in progress ({exc.__class__.__name__})") from None
    return True


def _commit(git, settings):
    head = text(git.run(["symbolic-ref", "-q", "HEAD"], ok=(0, 1)).stdout)
    if not head:
        return False, "HEAD is detached"
    if not head.startswith(HEADS) or head == HEADS:
        return False, f"HEAD is {head}, not a branch"
    if _merge_in_progress(git):
        return False, "a merge is being concluded (MERGE_HEAD exists)"
    if Branches(git, settings).protects(head):
        return False, f"{head} is a protected branch"
    return True, f"commit on {head}"


def _updates(stdin_text):
    updates = []
    for line in (stdin_text or "").splitlines():
        if not line.strip():
            continue
        if "\ufffd" in line:
            raise gitscan.ScanError("a ref name in the push is not valid UTF-8, so it cannot be compared")
        fields = line.split()
        if len(fields) != UPDATE_FIELDS:
            raise gitscan.ScanError("git told the hook about a ref update in a form it cannot read")
        local_ref, local_sha, remote_ref, remote_sha = fields
        if not (gitscan.HEX_ID.match(local_sha) and gitscan.HEX_ID.match(remote_sha)):
            raise gitscan.ScanError("git told the hook about an object id it cannot read")
        updates.append((local_ref, local_sha, remote_ref, remote_sha))
    return updates


def _push(git, argv, stdin_text, settings):
    remote = argv[0] if argv else ""
    url = argv[1] if len(argv) > 1 else ""
    # Never repeat an unlisted target: it may be a URL that carries a credential.
    if remote not in settings["allowed_remotes"]:
        return False, "the push target is not a remote named in git.allowed_remotes (a URL never is)"
    if remote not in text(git.run(["remote"]).stdout).split():
        return False, f"{remote} is listed but is not a configured remote of this repository"
    recurse = _config_value(git, "push.recurseSubmodules")
    if recurse is None:
        recurse = _config_value(git, "submodule.recurse", boolean=True) or "false"
    if recurse.lower() not in ("no", "false", "check", "0", "off"):
        return False, "push.recurseSubmodules or submodule.recurse would also push submodules, which the hook cannot see"
    if text(git.run(["rev-parse", "--is-shallow-repository"]).stdout) != "false":
        return False, "this repository is shallow, so its history cannot show everything a push would send"
    updates = _updates(stdin_text)
    if not updates:
        return False, "the push names no ref update"
    branches = Branches(git, settings)
    for local_ref, local_sha, remote_ref, remote_sha in updates:
        where = f"{local_ref} -> {remote_ref}"
        if not remote_ref.startswith(HEADS) or remote_ref == HEADS:
            return False, f"{where}: the target is not a branch (tags and other refs need an approval)"
        if gitscan.is_zero(local_sha):
            return False, f"{where}: this deletes a remote branch"
        if branches.protects(remote_ref):
            return False, f"{where}: {remote_ref} is a protected branch"
        kind = git.run(["cat-file", "-t", local_sha]).stdout.decode("ascii", "replace").strip()
        if kind != "commit":
            return False, f"{where}: the pushed object is a {kind or 'missing object'}, not a commit"
        if not gitscan.is_zero(remote_sha):
            # 0: the remote's commit is an ancestor, so this only adds commits. 1: it is not.
            if git.run(["merge-base", "--is-ancestor", remote_sha, local_sha], ok=(0, 1)).returncode != 0:
                return False, f"{where}: not a fast-forward (a force push rewrites history)"
    limit = settings["max_file_bytes"]
    for local_ref, local_sha, remote_ref, remote_sha in updates:
        findings = gitscan.scan_push(git, local_sha, remote_sha, limit, url)
        if findings:
            more = f" (and {len(findings) - 3} more)" if len(findings) > 3 else ""
            return False, (f"{local_ref} -> {remote_ref}: the pushed commits fail the secret and size scan: "
                           + "; ".join(findings[:3]) + more)
    return True, f"{len(updates)} branch update(s) to {remote}, fast-forward, scan clean"


def decide(name, argv, stdin_text, cfg):
    """(allowed, reason) for one git hook run. Every doubt is a refusal."""
    settings = cfg["git"]
    if not settings["autonomous_feature_branch"]:
        return False, "git.autonomous_feature_branch is off"
    if name not in ("pre-commit", "pre-push"):
        return False, f"{name} is never waived"
    git = gitscan.Git()
    try:
        if name == "pre-commit":
            return _commit(git, settings)
        return _push(git, list(argv), stdin_text, settings)
    except gitscan.ScanError as exc:
        return False, f"could not be checked: {exc}"
    except Exception as exc:  # a bug in a check must never read as permission
        return False, f"could not be checked ({exc.__class__.__name__})"
