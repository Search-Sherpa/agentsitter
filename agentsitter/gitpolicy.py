"""The branch-aware waiver for our git hooks. Standard library only.

With `git.autonomous_feature_branch` on, a commit on a feature branch and a
non-force push of a feature branch to an allowed remote need no signed approval.
Anything else is still lane 3. The rule is fail-closed: every check that cannot
be settled, and every git command that errors, counts as "not allowed", and the
caller then falls through to the ordinary signed-approval block.

Only `pre-commit` and `pre-push` are waived. The shell rules in `lanes.py`
are not touched: an amend, `--no-verify`, `git -C ...`, a changed directory or an
environment assignment still makes the command itself lane 3.

In a repository named in `git.autonomous_repositories` (owner mode) a merge of an
allowed remote's default branch into a feature branch is waived as well, and a push
that fails the scan is refused without the way out of a signed approval.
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
        self.tracking = []  # the same default branches as this repository last fetched them
        for remote in settings["allowed_remotes"]:
            head = text(git.run(["symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD"], ok=(0, 1)).stdout)
            if not head:
                continue
            prefix = f"refs/remotes/{remote}/"
            if not head.startswith(prefix) or head == prefix:
                raise gitscan.ScanError(f"{prefix}HEAD points at {head}, which is not a branch of that remote")
            self.defaults.add((HEADS + head[len(prefix):]).casefold())
            self.tracking.append(head)

    def protects(self, ref):
        """True when the full ref is protected. Case is ignored, so `Main` is `main`."""
        folded = ref.casefold()
        return folded in self.defaults or any(fnmatch.fnmatchcase(folded, p) for p in self.patterns)


# Set in the environment, these make git act on another repository than the one it is run in, read
# its objects or its index from another place, or follow settings that no config file holds.
REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
             "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")


def redirected(env=None):
    """True when the environment of a command points git somewhere of its own choice."""
    return any(name in (os.environ if env is None else env) for name in REDIRECTS)


def owner_mode(cfg, cwd=None, env=None):
    """True when the repository at `cwd` is one the owner listed. Every doubt is False.

    A linked worktree counts as its main checkout, which git's common directory names. The
    worktree's own path proves nothing, and neither does a git directory that only claims
    that common directory: it must be the common directory or lie in its `worktrees`.

    With `cwd` a command that is still to run is judged, in the environment `env`. Without
    it one of our git hooks asks. There git itself has set GIT_DIR and others, but never GIT_COMMON_DIR.
    """
    settings = cfg.get("git", {})
    if not settings.get("autonomous_feature_branch") or not settings.get("autonomous_repositories"):
        return False
    if redirected(env) if cwd is not None else "GIT_COMMON_DIR" in os.environ:
        return False
    try:
        common, own = text(gitscan.Git(cwd=cwd, env=env).run(
            ["rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir"]).stdout).splitlines()
        if _real(own) != _real(common) and os.path.split(os.path.dirname(_real(own))) != (_real(common), "worktrees"):
            return False
        folder, name = os.path.split(os.path.normpath(common))
        if name.casefold() != ".git" or not os.path.isabs(common) or not os.path.isdir(common):
            return False  # a bare repository, a submodule, or a git directory kept elsewhere
        return _real(folder) in {_real(entry) for entry in settings["autonomous_repositories"]}
    except (gitscan.ScanError, OSError, ValueError):
        return False


def _real(path):
    return os.path.normcase(os.path.realpath(path))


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


def _merge_heads(git, name):
    """The commits a merge brings in, or [] when a plain commit is being made."""
    heads = set()
    if _merge_in_progress(git):
        with open(text(git.run(["rev-parse", "--git-path", "MERGE_HEAD"]).stdout), encoding="ascii") as handle:
            heads.update(handle.read().split())
        if not heads:
            raise gitscan.ScanError("MERGE_HEAD is empty")
    if name == "pre-merge-commit":
        # git writes MERGE_HEAD only after this hook, but `git merge` itself exports one
        # GITHEAD_<commit> for every commit it merges. A stray one can only cause a refusal.
        named = {key[len("GITHEAD_"):] for key in os.environ if key.startswith("GITHEAD_")}
        if not named:
            raise gitscan.ScanError("git did not name the commits being merged")
        heads |= {sha.lower() for sha in named}  # Windows gives variable names in upper case
    if not all(gitscan.HEX_ID.match(sha) for sha in heads):
        raise gitscan.ScanError("a merged commit is named in a form that cannot be read")
    return sorted(heads)


def current_branch_problem(git, settings):
    """Why HEAD is not on a branch an agent may work on, or None."""
    head = text(git.run(["symbolic-ref", "-q", "HEAD"], ok=(0, 1)).stdout)
    if not head.startswith(HEADS) or head == HEADS:
        return "HEAD is not on a branch"
    return f"{head} is a protected branch" if Branches(git, settings).protects(head) else None


def _merge(git, name, settings):
    """A merge commit in owner mode: only an allowed remote's default branch, only into a feature branch."""
    problem = current_branch_problem(git, settings)
    if problem:
        return False, problem
    tracking = Branches(git, settings).tracking
    if not tracking:
        return False, "no allowed remote has its default branch recorded here (git remote set-head <remote> -a)"
    for sha in _merge_heads(git, name):
        if not any(git.run(["merge-base", "--is-ancestor", sha, ref], ok=(0, 1)).returncode == 0 for ref in tracking):
            return False, f"the merged commit {sha[:12]} is not on {' or '.join(tracking)}"
    return True, f"merge of {' or '.join(tracking)} into a feature branch"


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


class Finding(str):
    """What the scan says about one file. `secret` is False when the file is only too large."""
    secret = True


def _finding(where, found):
    finding = Finding(f"{where}: {found}")
    finding.secret = not found.startswith(gitscan.SIZE_LABEL)  # the label comes first, before any path
    return finding


def out_of_sight(git):
    """Why a push from this repository can publish what the scan does not see, or ""."""
    recurse = _config_value(git, "push.recurseSubmodules")
    if recurse is None:
        recurse = _config_value(git, "submodule.recurse", boolean=True) or "false"
    if recurse.lower() not in ("no", "false", "check", "0", "off"):
        return "push.recurseSubmodules or submodule.recurse would also push submodules, which the hook cannot see"
    if text(git.run(["rev-parse", "--is-shallow-repository"]).stdout) != "false":
        return "this repository is shallow, so its history cannot show everything a push would send"
    return ""


def scan(argv, stdin_text, cfg):
    """What the secret and size scan finds in the commits a push would publish, over all its updates.

    Raises ScanError when that cannot be settled, whatever the cause.
    """
    git, url, found = gitscan.Git(), argv[1] if len(argv) > 1 else "", []
    try:
        for local_ref, local_sha, remote_ref, remote_sha in _updates(stdin_text):
            if not gitscan.is_zero(local_sha):  # a deletion publishes nothing
                found += [_finding(f"{local_ref} -> {remote_ref}", finding) for finding in
                          gitscan.scan_push(git, local_sha, remote_sha, cfg["git"]["max_file_bytes"], url)]
    except gitscan.ScanError:
        raise
    except Exception as exc:  # a bug in a check must never read as a clean scan
        raise gitscan.ScanError(exc.__class__.__name__) from None
    return found


def shown(findings):
    more = f" (and {len(findings) - 3} more)" if len(findings) > 3 else ""
    return "; ".join(findings[:3]) + more


def _push(git, argv, stdin_text, cfg, findings):
    settings = cfg["git"]
    remote = argv[0] if argv else ""
    # Never repeat an unlisted target: it may be a URL that carries a credential.
    if remote not in settings["allowed_remotes"]:
        return False, "the push target is not a remote named in git.allowed_remotes (a URL never is)"
    if remote not in text(git.run(["remote"]).stdout).split():
        return False, f"{remote} is listed but is not a configured remote of this repository"
    unseen = out_of_sight(git)
    if unseen:
        return False, unseen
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
    findings = scan(argv, stdin_text, cfg) if findings is None else findings
    if findings:
        return False, "the pushed commits fail the secret and size scan: " + shown(findings)
    return True, f"{len(updates)} branch update(s) to {remote}, fast-forward, scan clean"


def decide(name, argv, stdin_text, cfg, findings=None):
    """(allowed, reason) for one git hook run. Every doubt is a refusal.

    `findings` is what `scan` returned for this push, when the caller has it already.
    """
    settings = cfg["git"]
    if not settings["autonomous_feature_branch"]:
        return False, "git.autonomous_feature_branch is off"
    if name not in ("pre-commit", "pre-push") and not (name == "pre-merge-commit" and owner_mode(cfg)):
        return False, f"{name} is never waived"
    git = gitscan.Git()
    try:
        if name == "pre-merge-commit" or (name == "pre-commit" and _merge_in_progress(git) and owner_mode(cfg)):
            return _merge(git, name, settings)
        if name == "pre-commit":
            return _commit(git, settings)
        return _push(git, list(argv), stdin_text, cfg, findings)
    except gitscan.ScanError as exc:
        return False, f"could not be checked: {exc}"
    except Exception as exc:  # a bug in a check must never read as permission
        return False, f"could not be checked ({exc.__class__.__name__})"
