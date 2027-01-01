"""Enforcement: turn a lane classification into a decision the agent must obey.

Lane 1 runs. Lane 2 runs once a cross-family consult is on record for this exact
decision. Lane 3 runs only on a valid signed approval for this exact action;
otherwise a request is opened for the approver.
"""

import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

from . import codes, consult, gate, gitallow, gitpolicy, gitscan, hooks, lanes, prmerge, state as state_mod

# `agentsitter run --`, however this program is started.
RUN_PREFIX = re.compile(r"^\s*(?:(?:\"[^\"]*python[^\"]*\"|'[^']*python[^']*'|\S*python\S*|py(?:\.exe)?)\s+(?:-(?!m)\S+\s+)*"
                        r"(?:-m\s*[\"']?)?)?" + lanes.OURS + r"run\s+--(?:\s+|$)", re.IGNORECASE)


@dataclass
class Outcome:
    code: int
    lane: int
    status: str
    message: str
    decision: str = ""
    seat: str = ""
    request_id: str = ""
    # Of a checkpoint: (path, what it was and is) of all it looked at, and whether a verdict covers that
    # with nothing left uncommitted.
    changes: tuple = ()
    whole: bool = False

    def as_dict(self):
        return {"lane": self.lane, "code": self.code, "status": self.status, "message": self.message,
                "decision": self.decision, "seat": self.seat, "request_id": self.request_id}


def _slash(path):
    return os.path.realpath(str(path)).replace("\\", "/")


USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@'\x22]+@", re.IGNORECASE)


def redact(text):
    """The text with any URL credential (`scheme://user:secret@host`) hidden. For display and logs only."""
    return USERINFO.sub(r"\1***@", text)


def summarize(action):
    kind = action.get("kind")
    if kind == "command":
        return f"{action.get('command')}  (in {action.get('cwd')})"
    if kind in ("git-commit", "git-merge-commit"):
        return f"commit tree {str(action.get('tree'))[:12]} on {str(action.get('parent'))[:12]} in {action.get('repo')}"
    if kind == "git-push":
        refs = ", ".join(f"{u[0]} -> {u[2]}" for u in action.get("updates", []) if len(u) >= 3)
        found = action.get("scan_findings")
        return f"push to {action.get('remote')}: {refs}" + (f" ({len(found)} scan findings)" if found else "")
    if kind == "git-rebase":
        return f"rebase {action.get('branch')} onto {action.get('upstream')} in {action.get('repo')}"
    if kind == "edit":
        return f"{action.get('tool')} {action.get('path')}"
    if kind == "budget-reset":
        return f"reset the consult budget ({action.get('consults')} consults so far)"
    return json.dumps(action, sort_keys=True)[:200]


def command_action(command, cwd):
    return {"kind": "command", "command": RUN_PREFIX.sub("", command.strip(), count=1).strip(),
            "cwd": _slash(cwd)}


def approval_outcome(state, action, cfg, env, consume, lane, what, detail=None, why=""):
    """Lane 3 for any action: approved, or a request opened with instructions."""
    verdict = gate.verify(state, action, cfg, env, consume=consume)
    if verdict.ok:
        return Outcome(codes.OK, lane, "approved", f"{what}: a valid signed approval is on file.",
                       request_id=verdict.request_id)
    request_id = gate.open_request(state, action, detail)
    if verdict.code == "invalid":
        code, status = codes.APPROVAL_INVALID, "approval-invalid"
        lead = f"{what} is lane 3 and the approval on file is not valid ({verdict.reason})."
    else:
        code, status = codes.APPROVAL_REQUIRED, "approval-required"
        lead = f"{what} is lane 3 and needs a signed human approval."
    message = (f"{lead} Request {request_id} is open. Ask the approver to run "
               f"`agentsitter approve {request_id}` in their own terminal, then retry the identical "
               "action. An advisor's opinion never substitutes for this approval.")
    if why:
        message += f" Matched: {why}."
    return Outcome(code, lane, status, message, request_id=request_id)


def record_autonomy(state, hook, allowed, reason, owner=False):
    """Log one branch-aware git decision. The reason names checks, never secret text."""
    waived = "owner-repository" if owner else "autonomous-feature-branch"
    state.append("audit", {"git_hook": hook, "lane": 3,
                           "status": waived if allowed else "autonomy-declined",
                           "code": codes.OK if allowed else codes.APPROVAL_REQUIRED,
                           "reason": reason[:500]})


def consult_outcome(state, cfg, decision, seat, lane, what):
    """Lane 2 for any decision: covered, budget exhausted, or consult required."""
    covered, _ = consult.has_cover(state, cfg, decision)
    if covered:
        verdict_on_file = consult._receipt_path(state, decision).is_file()
        status = "consulted" if verdict_on_file else "consult-fallback"
        note = ("a consult verdict is on record" if verdict_on_file
                else "the consult attempts failed; proceed on your own judgment, which is logged")
        return Outcome(codes.OK, lane, status, f"{what}: {note}.", decision=decision, seat=seat)
    if len(consult.window(state, cfg)) >= cfg["budget"]["per_window"]:
        message = (f"{what} needs a consult, but the consult budget for this window is used up. Stop and "
                   "report your progress to the approver, who can run `agentsitter budget reset`." + consult.rolls(cfg))
        return Outcome(codes.BUDGET_EXHAUSTED, lane, "budget-exhausted", message, decision=decision, seat=seat)
    message = (f"{what} is lane 2 and needs one cross-family consult on record first. Write the question "
               "and its context to a brief file, then run: "
               f"agentsitter consult --decision {decision} --seat {seat} --brief-file <file> "
               "and retry once you have weighed the verdict.")
    return Outcome(codes.CONSULT_REQUIRED, lane, "consult-required", message, decision=decision, seat=seat)


# Wrappers that only time or reshape output, taken with no options of their own.
OUTPUT_WRAPPERS = {"rtk", "time"}
# Words that set variables for what runs after them, or load a file that may.
ENV_WORDS = {"export", "unset", "declare", "typeset", "readonly", "local", "setx", "setenv", "source", "."}
POWERSHELL_ENV = re.compile(
    r"\$env:\w+\s*[-+]?=|SetEnvironmentVariable"
    r"|\b(?:Set-Item|si|New-Item|ni|Set-Content|sc|Remove-Item|ri|rm|del|Clear-Item|cli)\b[^;|\n]*\benv:",
    re.IGNORECASE)


def _sets_environment(command):
    """True when the command line may change the environment a later program runs in.

    Our git hook finds its config, trust anchor and state through HOME, its tools
    through PATH and git's own behaviour through GIT_*. A commit that sets any
    variable is therefore not left to the hook alone.
    """
    text = lanes.strip_heredocs(command)
    if POWERSHELL_ENV.search(text):
        return True
    for segment in lanes.split_segments(text):
        tokens = lanes._tokens(segment)
        while tokens:
            word = os.path.basename(tokens[0].replace("\\", "/")).lower()
            if lanes.ASSIGNMENT.match(tokens[0]) or word in ENV_WORDS:
                return True
            if word == "env" and len(tokens) > 1 and tokens[1].startswith("-"):
                return True
            if word == "set" and any(lanes.ASSIGNMENT.match(token) for token in tokens[1:]):
                return True
            if word not in lanes.PREFIX_WORDS:
                break
            tokens = tokens[1:]
            while tokens and (tokens[0].startswith("-") or tokens[0].isdigit()):
                tokens = tokens[1:]
    return False


def _changes_directory(command):
    segments = lanes.split_segments(lanes.strip_heredocs(command))
    return any(lanes._command_and_args(segment)[0] in lanes.CHDIR_WORDS for segment in segments)


def _git_words(segment):
    """The words of a segment that runs git itself, unquoted as the shell would, else None.

    A wrapper that only times or reshapes output may stand in front. Any other
    wrapper may change how git runs: `exec -c` clears the environment, and `env`,
    `command`, `nohup` and `xargs` take options we do not model.
    """
    try:
        words = shlex.split(segment, posix=True)
    except ValueError:
        return None
    if len(words) > 1 and lanes._word(words[0]) in OUTPUT_WRAPPERS:
        words = words[1:]
    return words if words and lanes._word(words[0]) == "git" else None


def _git_hook_covers(match, command, cwd, chdir, strict=False):
    """Our installed git hook will gate this match only if every part of the command
    line is git itself, git acts on cwd's repository, and it runs in the environment
    we were started in."""
    if chdir or _sets_environment(command):
        return False
    segments = lanes.split_segments(lanes.strip_heredocs(command))
    if any(_git_words(segment) is None for segment in segments):
        # Anything beside git on the line can change what `git` means or where it runs:
        # a shell function or alias named git, eval, a variable set in a way we do not model.
        return False
    words = _git_words(match.segment)
    if words is None:
        return False
    raw = match.segment
    if strict and (
            # A backslash before a quote is an escape to POSIX shells and a literal to PowerShell,
            # and a shell expands `${x}`, a backtick, `$'..'` and `{a,b}` before git sees any
            # word, so which words git receives is not known from the text.
            re.search(r"\\[\"']|\$|`|\{[^{}\s]*(?:,|\.\.)[^{}\s]*\}", raw)
            # The same flags, found in the text itself, wherever the words were split. This also
            # refuses a message that merely contains such a word; an approval covers it.
            or re.search(r"(?<![\w-])--no-v", raw)
            or (match.rule_id == "git-commit"
                and re.search(r"(?<![\w-])(?:--am|-[A-Za-z0-9]*n[A-Za-z0-9]*(?![\w-]))", raw))):
        return False
    args = words[1:]
    if not args or args[0].startswith("-"):
        # An option before the subcommand (-C, -c, --git-dir, --work-tree, --config-env,
        # --namespace, ...) can move git to another repository or change which hooks run.
        return False
    # Every word after the subcommand counts, including those after a "--": `-m` can take
    # "--" as its message, which leaves `--amend` or `-nm1` after it still live options.
    options = args[1:]
    if match.rule_id == "git-rebase" and any(arg.startswith("-") for arg in options):
        # The pre-rebase hook is told only the upstream and the branch. --onto (which git
        # also accepts abbreviated) and every other option are outside what it can bind.
        return False
    if any(arg.startswith("--no-v") for arg in options):
        return False  # --no-verify, which git accepts abbreviated, skips the hook
    if match.rule_id == "git-commit":
        if any(arg.startswith("--am") for arg in options):
            # The hook sees the same tree and HEAD for a new commit and for an amend, but
            # an amend replaces HEAD. git accepts --amend abbreviated.
            return False
        if any(arg.startswith("-") and not arg.startswith("--") and "n" in arg[1:] for arg in options):
            return False  # -n is --no-verify for git commit
    return hooks.installed(lanes.project_root(cwd), match.git_hook)


def _merge_left_to_hooks(match, command, cwd, chdir, cfg, env):
    """True when a `git merge` in owner mode can be left to our hooks.

    git runs no hook on a fast-forward, so the branch it would move is judged here, and
    nothing on the line may move HEAD to another branch first."""
    if match.rule_id != "git-merge" or not gitpolicy.owner_mode(cfg, cwd, env):
        return False
    for segment in lanes.split_segments(lanes.strip_heredocs(command)):
        words = _git_words(segment)
        name, args = gitallow.subcommand(words[1:]) if words else ("", [])
        if name not in gitallow.BESIDE_A_MERGE and not gitallow.reads_only(name, args):
            return False
    words = _git_words(match.segment)
    if gitallow.merge_problem(words[2:]) or not hooks.installed(lanes.project_root(cwd), "pre-commit"):
        return False
    try:
        if gitpolicy.current_branch_problem(gitscan.Git(cwd=cwd, env=env), cfg["git"]):
            return False
    except gitscan.ScanError:
        return False
    return _git_hook_covers(replace(match, git_hook="pre-merge-commit"), command, cwd, chdir, True)


def _pr_merge_head(match, command, cwd, cfg, env):
    """The commit a `gh pr merge` in owner mode is pinned to, or None when it stays lane 3."""
    if (match.rule_id != "gh-publish" or command.strip() != match.segment
            or not gitpolicy.owner_mode(cfg, cwd, env)):
        return None
    # These point gh at another repository, and a supervised builder never merges.
    if any(env.get(name) for name in ("GH_REPO", "GH_HOST", "AGENTSITTER_SUPERVISE_RUN")):
        return None
    sha = prmerge.pinned_head(match.segment)
    return sha if sha and sha == prmerge.local_head(cwd, env) else None


def _pr_merge_outcome(state, cfg, sha, lane, what):
    """Only an explicit approval of this commit by another model family. There is no fallback."""
    decision = prmerge.PREFIX + sha
    if prmerge.approved(consult._receipt_path(state, decision), decision):
        return Outcome(codes.OK, lane, "pr-merge-approved", f"{what}: another model family approved {sha[:12]}.",
                       decision=decision, seat="code")
    attempts = sum(1 for record in consult.since_reset(state) if record.get("decision") == decision)
    if attempts >= cfg["budget"]["per_decision"] or len(consult.window(state, cfg)) >= cfg["budget"]["per_window"]:
        return Outcome(codes.BUDGET_EXHAUSTED, lane, "budget-exhausted",
                       f"{what}: no approving review of {sha[:12]} is on record and the consult budget is used up. "
                       "Failed or rejecting reviews never unlock a merge. Fix the branch, since a new commit is a new "
                       "decision, or leave the merge to the approver.", decision=decision, seat="code")
    return Outcome(codes.CONSULT_REQUIRED, lane, "consult-required",
                   f"{what} needs an independent review that approves exactly this commit. Write what the pull request "
                   f"does to a brief file, then run: agentsitter consult --decision {decision} --seat code "
                   "--brief-file <file> and retry. Only `VERDICT: APPROVE` unlocks it.", decision=decision, seat="code")


def check_command(command, cwd, cfg, env, state, mode="run", consume=False):
    result = lanes.classify(command, cwd, cfg, env=env)
    chdir = _changes_directory(command)
    live, deferred_to_git, merging, pr_head = [], False, False, None
    for match in result.matches:
        if match.lane == 3 and match.git_hook and _git_hook_covers(match, command, cwd, chdir, cfg["git"]["autonomous_feature_branch"]):
            deferred_to_git = True
            continue
        if _merge_left_to_hooks(match, command, cwd, chdir, cfg, env):
            deferred_to_git = merging = True
            continue
        found = _pr_merge_head(match, command, cwd, cfg, env)
        if found:
            pr_head = found
            continue
        live.append(match)

    action = command_action(command, cwd)
    shown = f"`{redact(action['command'])}`"
    if any(m.terminal_only for m in live):
        outcome = Outcome(codes.APPROVE_REFUSED, result.lane, "terminal-only",
                          f"{shown} can only be run by the approver in their own terminal; "
                          "refusing without opening an approval request.")
    elif mode == "hook" and any(m.lane == 3 for m in live) and RUN_PREFIX.match(command):
        # Approving here and again inside `agentsitter run` would spend the approval
        # twice, so the hook sends the agent to the unwrapped command instead.
        outcome = Outcome(codes.APPROVAL_REQUIRED, result.lane, "approval-required",
                          f"{shown} is lane 3. This session is already governed by a hook, so run the "
                          "command directly without the `agentsitter run --` wrapper; the hook will then "
                          "open an approval request for it.")
    elif any(m.lane == 3 for m in live):
        why = sorted({m.rule_id + (f" ({m.reason})" if m.reason else "") for m in live if m.lane == 3})
        outcome = approval_outcome(state, action, cfg, env, consume, result.lane, shown, why=redact(", ".join(why)))
    elif any(m.lane == 2 for m in live):
        seat = next(m.seat for m in live if m.lane == 2) or "code"
        outcome = consult_outcome(state, cfg, gate.action_digest(action), seat, result.lane, shown)
    elif pr_head:
        outcome = _pr_merge_outcome(state, cfg, pr_head, result.lane, shown)
    elif deferred_to_git:
        if merging:
            note = ("our git hooks will decide: a merge commit goes through when it brings in only an allowed "
                    "remote's default branch; anything else needs an approval bound to the exact content.")
        elif cfg["git"]["autonomous_feature_branch"]:
            note = ("our git hook will decide: a feature-branch commit, or a non-force push of a feature "
                    "branch to an allowed remote with a clean secret and size scan, goes through; anything "
                    "else needs an approval bound to the exact content.")
        else:
            note = "our git hook will require an approval bound to the exact content."
        outcome = Outcome(codes.OK, result.lane, "deferred-to-git-hook", f"{shown}: {note}")
    else:
        outcome = Outcome(codes.OK, result.lane, "routine", f"{shown}: routine.")
    record = {"command": redact(command), "lane": result.lane, "status": outcome.status, "code": outcome.code}
    if outcome.status == "deferred-to-git-hook" and merging or pr_head and outcome.decision:
        record.update(rule="gh-publish" if pr_head else "git-merge", reason=outcome.message[:500])
    state.append("audit", record)
    return outcome


class CheckpointError(Exception):
    """The change set cannot be read. Callers fail closed: unknown is not routine."""


CHECKPOINT_BASE_RE = re.compile(r"^(?:HEAD|[0-9a-f]{40}(?:[0-9a-f]{24})?)$")


def _remaining_timeout(deadline, default=60):
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CheckpointError("cannot read the change set: hook deadline exceeded")
    return remaining


def _git(root, *args, deadline=None, stdin=b"", env=None):
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args], input=stdin, capture_output=True,
                              timeout=_remaining_timeout(deadline), env=dict(os.environ, **env) if env else None)
    except subprocess.TimeoutExpired as exc:
        raise CheckpointError(f"cannot read the change set: git {args[0]} timed out") from exc
    except (OSError, UnicodeError) as exc:
        raise CheckpointError(f"cannot read the change set: git {args[0]} failed ({exc})") from exc


def _git_output(root, *args, deadline=None, stdin=b"", env=None):
    done = _git(root, *args, deadline=deadline, stdin=stdin, env=env)
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise CheckpointError(f"cannot read the change set: git {args[0]} failed"
                              + (f" ({detail[0]})" if detail else ""))
    return done.stdout


HISTORY_LIMIT = 10000
ZERO_SHA = re.compile(r"^0+$")


def commit_records(root, env, git_dir=None, deadline=None):
    """The state that all worktrees of a repository share: which commits went through unsigned."""
    common = git_dir or _git_output(root, "rev-parse", "--git-common-dir", deadline=deadline).decode(
        "utf-8", "surrogateescape").strip()
    return state_mod.for_project(os.path.join(str(root), common), env)


def record_waived_commit(root, env, action, git_dir):
    """Note a commit that the hook lets through unsigned, so that a later checkpoint still sees it.

    The commit does not exist yet. Its first parent and its tree name it once it does, a merge as well."""
    commit_records(root, env, git_dir).append("waived-commits", {"parent": action["parent"], "tree": action["tree"]})


def _names(raw):
    # As git holds them, so that every one of them can be opened.
    return [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\0") if part]


def _accepted_refs(root, cfg, deadline):
    """The protected branches of the allowed remotes. What they hold was accepted there."""
    try:
        branches = gitpolicy.Branches(gitscan.Git(seconds=_remaining_timeout(deadline), cwd=root), cfg["git"])
    except gitscan.ScanError as exc:
        raise CheckpointError(f"cannot read the change set: {exc}") from exc
    names = _git_output(root, "for-each-ref", "--format=%(refname)", "refs/remotes",
                        deadline=deadline).decode("utf-8", "surrogateescape").splitlines()
    return [name for name in names for prefix in (f"refs/remotes/{r}/" for r in cfg["git"]["allowed_remotes"])
            if name.startswith(prefix) and branches.protects(gitpolicy.HEADS + name[len(prefix):])]


def _history(root, cfg, deadline, start=None):
    """[(commit, parents, tree)] of HEAD, newest first, without what an allowed remote has accepted.
    With `start`, only what is not in its history either."""
    without = _accepted_refs(root, cfg, deadline) + ([start] if start else [])
    revisions = "\n".join(["HEAD", *("^" + name for name in without)]) + "\n"
    listed = _git_output(root, "log", "--no-show-signature", "--topo-order", f"--max-count={HISTORY_LIMIT}",
                         "--format=%H,%P,%T", "--stdin", deadline=deadline,
                         stdin=revisions.encode("utf-8", "surrogateescape"))
    return [tuple(line.split(",")) for line in listed.decode("ascii", "replace").splitlines()]


def _read_records(records, name):
    try:
        found = records.records(name)
        if all(isinstance(record, dict) for record in found):
            return found
        raise ValueError("an entry is not an object")
    except (OSError, ValueError) as exc:
        raise CheckpointError(f"cannot read the record {name}: {exc}") from exc


def _waived(records):
    return {("" if r.get("parent") == "none" else r.get("parent"), r.get("tree"))
            for r in _read_records(records, "waived-commits")}


def _unreviewed_commits(root, cfg, env, records, deadline):
    """{commit: parents} of the unsigned ones in this history that nobody has reviewed or accepted, newest first."""
    waived = set() if env.get("AGENTSITTER_SUPERVISE_RUN") else _waived(records)  # a run reviews its own
    if not waived:
        return {}
    history = _history(root, cfg, deadline)
    here = {commit for commit, _, _ in history}
    # A review saw the files as they were at one commit. It says nothing about a history without that commit.
    done = {commit for r in _read_records(records, "reviewed-commits") if r.get("head") in here
            for commit in r.get("commits", [])}
    return {commit: parents.split() for commit, parents, tree in history
            if (parents.partition(" ")[0], tree) in waived and commit not in done}


def _merged_by_git(root, parents, deadline):
    """The tree that git makes of these two commits by itself, with its marks where they conflict.

    When git cannot tell (before 2.38, or with more parents), the first parent: then all that the merge
    brought in counts too, which asks for a review too many and never for one too few."""
    if len(parents) == 2:
        done = _git(root, "merge-tree", "--write-tree", "--allow-unrelated-histories", "--no-messages", "-z", *parents,
                    deadline=deadline)
        tree = done.stdout.split(b"\0")[0].decode("ascii", "replace")
        if done.returncode in (0, 1) and CHECKPOINT_BASE_RE.fullmatch(tree):  # 1: there are conflicts
            return tree
    return parents[0]


def _steps(root, commits, deadline):
    """[(what it was, path)] for every path that each of these commits changed, the oldest commit first.

    A merge changed what differs from the merge that git makes by itself."""
    raw, tree = [], ("diff-tree", "-r", "--root", "--no-commit-id", "--raw", "--no-abbrev", "--no-renames", "-z")
    oldest_first = list(reversed(list(commits.items())))
    for merge, group in itertools.groupby(oldest_first, key=lambda item: len(item[1]) > 1):
        if merge:
            for commit, parents in group:
                raw += _names(_git_output(root, *tree, _merged_by_git(root, parents, deadline), commit, deadline=deadline))
        else:
            stdin = "".join(commit + "\n" for commit, _ in group).encode("ascii")
            raw += _names(_git_output(root, *tree, "--stdin", deadline=deadline, stdin=stdin))
    return list(zip(raw[::2], raw[1::2]))


def _tree_with(root, start, entries, deadline):
    """The id of a tree: that of `start`, or an empty one, with these (path, mode, content id) put in."""
    folder = tempfile.mkdtemp(prefix="agentsitter-index-")
    try:
        index = {"GIT_INDEX_FILE": os.path.join(folder, "index")}
        _git_output(root, "read-tree", start or "--empty", deadline=deadline, env=index)
        stdin = "".join(f"{mode} {sha}\t{path}\0" for path, mode, sha in entries)
        _git_output(root, "update-index", "-z", "--replace", "--index-info", deadline=deadline, env=index,
                    stdin=stdin.encode("utf-8", "surrogateescape"))
        return _git_output(root, "write-tree", "--missing-ok", deadline=deadline, env=index).decode("ascii").strip()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _folders(path):
    parts = path.split("/")[:-1]
    return ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]


def _before(root, head, commits, deadline):
    """(base, earlier) for the unsigned commits, newest first.

    The base is the tree of HEAD with every path that they touched put back to what it was before. What
    differs from it now is theirs or not committed: not a person's commits, and not what a merge brought in.
    When somebody else changed a path in between, it is put back to the state after that, and what the
    unsigned commits did to it earlier is in `earlier`: [(path, old mode, old id, new mode, new id)]."""
    if not commits:
        return head or _empty_tree(root, deadline), []
    spans, earlier = {}, []
    for info, path in _steps(root, commits, deadline):
        old_mode, new_mode, old, new = info.lstrip(":").split()[:4]
        span = spans.get(path)
        if span and span[2:] == (old_mode, old):
            spans[path] = span[:2] + (new_mode, new)
            continue
        if span:
            earlier.append((path, *span))
        spans[path] = old_mode, old, new_mode, new
    now, files = dict.fromkeys(spans, ("000000", "0" * len(head))), set()
    for entry in _names(_git_output(root, "ls-tree", "-r", "-z", "--full-tree", head, deadline=deadline)):
        info, path = entry.split("\t", 1)
        if path in now:
            now[path] = info.split()[0], info.split()[2]
        else:
            files.add(path)
    for path, span in spans.items():
        if span[2:] != now[path]:  # somebody else had the last word
            earlier.append((path, *span))
            spans[path] = now[path] * 2
    # A tree cannot hold a path that was a file and is a folder of another one. Such a path stays as it is now.
    files.update(path for path, span in spans.items() if span[0] != "000000")
    folders = {folder for path in files for folder in _folders(path)}
    for path in files & set(spans):
        if path in folders or not files.isdisjoint(_folders(path)):
            earlier.append((path, *spans[path]))
            spans[path] = now[path] * 2
    base = _tree_with(root, head, [(path, *span[:2]) for path, span in spans.items()], deadline)
    return base, sorted(change for change in earlier if change[1:3] != change[3:])


def _count_lines(root, *trees, deadline):
    return sum(int(n) for record in _names(_git_output(root, "diff", "--no-color", "--no-ext-diff", "--no-renames", "-z",
                                                       "--numstat", *trees, "--", deadline=deadline))
               for n in record.split("\t", 2)[:2] if n.isdigit())


def _empty_tree(root, deadline):
    return _git_output(root, "hash-object", "-t", "tree", "--stdin", deadline=deadline, stdin=b"").decode("ascii").strip()


def _untracked(root, path):
    """(is a link, lines, content of a link, may be run) of an untracked file. CheckpointError for anything else."""
    full = os.path.join(str(root), path)
    shown = path.encode("utf-8", "replace").decode("utf-8")
    try:
        before = os.lstat(full)
        if stat.S_ISLNK(before.st_mode):
            return True, 1, os.readlink(full), False
        if not stat.S_ISREG(before.st_mode):
            raise CheckpointError(f"cannot read the change set: {shown} is not a regular file")
        executable = os.name != "nt" and bool(before.st_mode & stat.S_IXUSR)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if os.name != "nt":
            flags |= getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(full, flags), "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                raise CheckpointError(f"cannot read the change set: {shown} changed while reading")
            lines, last = 0, b""
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                lines, last = lines + chunk.count(b"\n"), chunk[-1:]
            return False, lines + (last not in (b"", b"\n")), "", executable
    except (OSError, UnicodeError) as exc:
        raise CheckpointError(f"cannot read the change set: {shown}: {exc}") from exc


def _blob_ids(root, paths, deadline):
    """{path: the id git would give its content}, with the conversions `git add` would make."""
    plain = [path for path in paths if "\n" not in path and not path.startswith('"')]
    ids = {}
    if plain:
        stdin = "".join(path + "\n" for path in plain).encode("utf-8", "surrogateescape")
        found = _git_output(root, "hash-object", "--stdin-paths", deadline=deadline, stdin=stdin).decode("ascii").split()
        if len(found) != len(plain):
            raise CheckpointError("cannot read the change set: git hash-object did not answer for every file")
        ids = dict(zip(plain, found))
    for path in set(paths) - set(plain):
        ids[path] = _git_output(root, "hash-object", "--", path, deadline=deadline).decode("ascii").strip()
    return ids


def _submodule(root, path, deadline):
    """What a submodule holds now: the commit it is at, and whether it has changes of its own."""
    folder = os.path.join(str(root), path)
    head = _git(folder, "rev-parse", "--verify", "-q", "HEAD", deadline=deadline)
    changed = _git(folder, "status", "--porcelain", deadline=deadline)
    return head.stdout.decode("ascii", "replace").strip() + ("+" if changed.returncode or changed.stdout else "")


def _is_own_worktree(root, path, deadline):
    """True for a linked worktree of this repository that lies in this one. It has a checkpoint of its own."""
    commons = []
    for folder in (str(root), os.path.join(str(root), path)):
        found = _git(folder, "rev-parse", "--git-common-dir", deadline=deadline)
        commons.append(os.path.normcase(os.path.realpath(os.path.join(
            folder, found.stdout.decode("utf-8", "surrogateescape").strip()))) if found.returncode == 0 else folder)
    return commons[0] == commons[1]


def checkpoint_since(cwd, cfg, env, state, start, deadline=None, cumulative_first=False):
    """`checkpoint`, and one of everything since `start`, which sees what the first leaves out: signed
    commits, merges, and what undid or replaced unsigned work from before `start`.

    A verdict on the first does for both when it saw the same change of every path. With
    `cumulative_first` the second one is asked for first: the first comes back at any later stop."""
    ordinary = checkpoint(cwd, cfg, env, state, deadline=deadline)
    if ordinary.code != codes.OK and not cumulative_first:
        return ordinary
    root = lanes.project_root(cwd, timeout=_remaining_timeout(deadline))
    records = commit_records(root, env, deadline=deadline)
    since = [commit for commit, _, _ in _history(root, cfg, deadline, start)]
    done = {r.get("head") for r in _read_records(records, "covered-since") if r.get("start") == start}
    base = next((commit for commit in since if commit in done), start)
    outcome = checkpoint(cwd, cfg, env, state, base=base, deadline=deadline)
    if ordinary.status == "consulted" and set(outcome.changes) <= set(ordinary.changes):
        outcome = ordinary
    if outcome.whole and since and since[0] not in done:
        records.append("covered-since", {"start": start, "head": since[0]})
    return ordinary if outcome.code == codes.OK != ordinary.code else outcome


def checkpoint(cwd, cfg, env, state, base=None, deadline=None):
    """Lane 2 when the finished change set is big or touches sensitive paths.

    The change set is what is not committed yet, and what the commits changed that were let
    through unsigned and that no review has covered."""
    found = _git(cwd, "rev-parse", "--show-toplevel", deadline=deadline)
    if found.returncode != 0 or not found.stdout.strip():
        return Outcome(codes.OK, 1, "routine", "Not a git repository: no change set to check.")
    root = Path(found.stdout.decode("utf-8").strip())
    if base is not None and (not isinstance(base, str) or not CHECKPOINT_BASE_RE.fullmatch(base)):
        raise CheckpointError("cannot read the change set: invalid checkpoint base")
    named = _git(root, "rev-parse", "--verify", "-q", "HEAD", deadline=deadline)
    head = named.stdout.decode("ascii", "replace").strip() if named.returncode == 0 else ""
    records = commit_records(root, env, deadline=deadline)
    commits = _unreviewed_commits(root, cfg, env, records, deadline) if head and base is None else {}
    earlier = []
    if base in (None, "HEAD"):
        base, earlier = _before(root, head, commits, deadline)
    if not base:
        raise CheckpointError("cannot read the change set: git could not name a base to compare against")

    diff = ("diff", "--no-color", "--no-ext-diff", "--no-renames", "-z")
    raw = _names(_git_output(root, *diff, "--raw", "--no-abbrev", base, "--", deadline=deadline))
    changed = dict(zip(raw[1::2], (info.lstrip(":").split() for info in raw[::2])))
    lines = _count_lines(root, base, deadline=deadline)
    if earlier:
        # Side by side in two trees, so that git counts them all at once.
        lines += _count_lines(root, *(_tree_with(root, None, [(str(at), *change[side:side + 2]) for at, change in
                                                             enumerate(earlier) if change[side] != "000000"], deadline)
                                      for side in (1, 3)), deadline=deadline)
    untracked = _names(_git_output(root, "ls-files", "--others", "--exclude-standard", "-z", deadline=deadline))
    # Git names a repository inside this one by its folder, with a slash at the end.
    untracked = [path for path in untracked if not (path.endswith("/") and _is_own_worktree(root, path, deadline))]
    modes = _git(root, "config", "--type=bool", "--get", "core.filemode", deadline=deadline).stdout.strip() != b"false"

    # The digest names, for each path, what it was and what it holds now, by git's own modes and content
    # ids. Staging or committing the same work changes neither, so a review done before the commit still
    # counts after it.
    held, unhashed, nothing = {}, [], _empty_tree(root, deadline)  # as long as any id here
    for path, (old_mode, mode, old_sha, sha, status) in changed.items():
        full = os.path.join(str(root), path)
        held[path] = f"{old_mode} {old_sha} {mode} "
        if mode == "160000":
            held[path] += _submodule(root, path, deadline) if ZERO_SHA.match(sha) else sha
        elif status == "U":
            held[path] += "conflict "
            unhashed += [path] if os.path.isfile(full) and not os.path.islink(full) else []
        elif mode == "120000" and os.path.islink(full):
            held[path] += "link " + os.readlink(full)
        elif mode != "000000":
            held[path] += "" if ZERO_SHA.match(sha) else sha
            unhashed += [path] if ZERO_SHA.match(sha) else []
    for path in untracked:
        _remaining_timeout(deadline)
        link, count, target, executable = _untracked(root, path)
        lines += count
        mode = "120000" if link else "100755" if executable and modes else "100644"
        held[path] = (held[path] + "untracked" if path in held else "000000 " + "0" * len(nothing)) + f" {mode} "
        held[path] += "link " + target if link else ""
        unhashed += [] if link else [path]
    for path, blob in _blob_ids(root, unhashed, deadline).items():
        held[path] += blob
    for path, *change in reversed(earlier):
        held[path] = " ".join(change) + " then " + held.get(path, "")
    digest = hashlib.sha256()
    for path, content in sorted(held.items()):
        digest.update(f"\0{path}\0{content}".encode("utf-8", "surrogateescape"))
    files = [path.encode("utf-8", "surrogateescape").decode("utf-8", "replace") for path in sorted(held)]

    limits = cfg["changeset"]
    sensitive = sorted({f for f in files for pattern in limits["sensitive_paths"] if re.search(pattern, f)})
    reasons = []
    if len(files) > limits["max_files"]:
        reasons.append(f"{len(files)} files changed (limit {limits['max_files']})")
    if lines > limits["max_lines"]:
        reasons.append(f"{lines} lines changed (limit {limits['max_lines']})")
    if sensitive:
        reasons.append("sensitive paths: " + ", ".join(sensitive))
    if not reasons:
        return Outcome(codes.OK, 1, "routine", f"Change set is routine ({len(files)} files, {lines} lines).",
                       changes=tuple(held.items()))
    since = f", with {len(commits)} unsigned commit(s) from {list(commits)[-1][:12]} on," if commits else ""
    what = f"This change set{since} (" + "; ".join(reasons) + ")"
    outcome = consult_outcome(state, cfg, "changeset:" + digest.hexdigest(), "code", 2, what)
    outcome.changes = tuple(held.items())
    outcome.whole = outcome.status == "consulted" and not untracked and all(
        _git(root, "diff", "--quiet", "--no-ext-diff", *where, "HEAD", "--", deadline=deadline).returncode == 0
        for where in ((), ("--cached",)))
    if commits and outcome.whole:
        # All of it is in these commits, and a verdict on it is on record. Failed consults do not count here.
        records.append("reviewed-commits", {"head": head, "commits": list(commits)})
    return outcome
