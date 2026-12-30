"""Enforcement: turn a lane classification into a decision the agent must obey.

Lane 1 runs. Lane 2 runs once a cross-family consult is on record for this exact
decision. Lane 3 runs only on a valid signed approval for this exact action;
otherwise a request is opened for the approver.
"""

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path

from . import codes, consult, gate, gitallow, gitpolicy, gitscan, hooks, lanes, prmerge

# Every way gh has to merge: the command, the REST paths, the GraphQL calls by name, and a GraphQL
# call whose text is in a file or on stdin, where nobody can see here what it does.
PR_MERGE = re.compile(r"\bpr\b.*\bmerge\b|/merges?\b|PullRequestAutoMerge|mergePullRequest|mergeBranch"
                      r"|enqueuePullRequest|\bgraphql\b.*(?:--input\b|=[\x22']?@)|(?:--input\b|=[\x22']?@).*\bgraphql\b", re.I | re.S)
RUN_PREFIX = re.compile(
    # agent-babysitter and babysitter are the pre-0.2.0 names.
    r"""^\s*(?:(?:agentsitter|(?:agent-)?babysitter)(?:\.exe)?|(?:"[^"]*python[^"]*"|'[^']*python[^']*'|\S*python\S*)\s+-m\s+(?:agentsitter|agent_babysitter))\s+run\s+--(?:\s+|$)""",
    re.IGNORECASE,
)


@dataclass
class Outcome:
    code: int
    lane: int
    status: str
    message: str
    decision: str = ""
    seat: str = ""
    request_id: str = ""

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
    if len(consult.attempts(state, decision)) >= cfg["budget"]["per_decision"] or len(consult.window(state, cfg)) >= cfg["budget"]["per_window"]:
        return Outcome(codes.BUDGET_EXHAUSTED, lane, "budget-exhausted",
                       f"{what}: no approving review of {sha[:12]} is on record and the consult budget is used up. "
                       "Failed or rejecting reviews never unlock a merge. Fix the branch, since a new commit is a new "
                       "decision, or leave the merge to the approver.", decision=decision, seat="code")
    return Outcome(codes.CONSULT_REQUIRED, lane, "consult-required",
                   f"{what} needs an independent review that approves exactly this commit. Write what the pull request "
                   f"does to a brief file, then run: agentsitter consult --decision {decision} --seat code "
                   "--brief-file <file> and retry. Only `VERDICT: APPROVE` unlocks it.", decision=decision, seat="code")


def _merges_unseen(segment):
    """True for a gh command that merges, or a GraphQL call whose text the shell fills in."""
    if PR_MERGE.search(segment):
        return True
    # In single quotes a `$` is a GraphQL variable. Anywhere else the shell replaces it.
    # A command in backticks was split off before, which leaves a value that is empty.
    seen = re.sub(r"'[^']*'", "''", segment)
    if re.search(r"\bgraphql\b", segment) and re.search(r"[$`]|=[\x22']?\s*$", seen):
        return True
    # An address that is one variable and nothing else can be a merge. A field or header may be one.
    return bool(re.search(r"\bapi\b.*(?<!-[fFHqt])\s\x22?\$\{?\w*\}?\x22?(?:\s|$)", seen, re.S))


def _commands(command):
    """The segments of a line, and those of a line that it hands to another shell (`bash -c '...'`)."""
    for segment in lanes.split_segments(lanes.strip_heredocs(command)):
        yield segment
        word, args = lanes._command_and_args(segment)[:2]
        if word in ("bash", "sh", "zsh", "dash", "pwsh", "powershell"):
            for arg in args:
                if " " in arg:
                    yield from _commands(arg)


def _program(segment):
    """(`git`, `gh` or another command word, its arguments), whatever wrapper stands in front of git or gh."""
    tokens = lanes._tokens(segment)
    for index, token in enumerate(tokens):
        if lanes._word(token) in ("git", "gh"):
            return lanes._word(token), tokens[index + 1:]
    return lanes._command_and_args(segment)[:2]


def _pushes_submodules(segment):
    """True for a `git push` told on the command line to push submodules too. Its hook is not told."""
    args = [arg for part in _commands(segment) for arg in _program(part)[1]]
    for index, arg in enumerate(args):
        option, given, value = arg.partition("=")
        # git accepts any shorter form that is still unique: --recu is, --rec could be --receive-pack.
        if option.startswith("--recu") and (value if given else "".join(args[index + 1:index + 2])) not in ("no", "check"):
            return True
    return False


def _acted_on(command, cwd):
    """The folders that git and gh on this line work in, as far as its text shows them: a `cd`
    before them, and git's own -C and --git-dir. A path that only the shell knows is not followed."""
    def step(folder, path):
        path = os.path.expanduser(path)
        if os.name == "nt":
            path = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:/", path)  # as Git Bash writes a drive
        there = os.path.join(folder, path)
        if os.path.isfile(there) and os.path.basename(there) == ".git":
            there = os.path.dirname(there)  # a linked worktree names its git directory in this file
        return there if os.path.isdir(there) else folder

    here, folders = str(cwd), []
    for segment in _commands(command):
        word, args = lanes._command_and_args(segment)[:2]
        if word not in lanes.CHDIR_WORDS:
            word, args = _program(segment)
        if word in lanes.CHDIR_WORDS:
            here = step(here, next((arg for arg in args if not arg.startswith("-")), ""))
        elif word == "gh":
            folders.append(here)
        elif word == "git":
            folder, git_dir, index = here, "", 0
            while index < len(args) and args[index].startswith("-"):
                option, given, value = args[index].partition("=")
                if not given and option in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"):
                    index += 1
                    value = "".join(args[index:index + 1])
                if option == "-C":
                    folder = step(folder, value)
                elif option == "--git-dir":
                    git_dir = value
                index += 1
            folders.append(step(folder, git_dir) if git_dir else folder)
    return list(dict.fromkeys(folders)) or [str(cwd)]


def _advisor_only_refusal(live, command, cwd, cfg, env):
    """(status, message) for what advisor-only mode still refuses, or None. No signature lifts it."""
    if any(m.category == "self-protection" or m.rule_id == "env-file-write" for m in live):
        return "protected", "It touches a protected file or agentsitter itself, and this mode has no approval queue."
    if any(m.rule_id == "git-plumbing-publish" for m in live):
        return "unscanned-push", "It publishes without the secret scan. Use a plain `git push`."
    pushes = [m for m in live if m.rule_id == "git-push"]
    if any(_pushes_submodules(m.segment) for m in pushes):
        return "unscanned-push", "It also pushes submodules, which the secret scan does not see. Push each on its own."
    merging = any(m.rule_id == "gh-publish" and _merges_unseen(m.segment) for m in live)
    if not (pushes or merging):
        return None
    owned = [folder for folder in _acted_on(command, cwd) if gitpolicy.owner_mode(cfg, folder, env)]
    if not owned:
        return None
    roots = [lanes.project_root(folder) for folder in owned]
    if pushes and not all(hooks.installed(root, "pre-push") or hooks.stale(root, "pre-push") for root in roots):
        return "unscanned-push", ("The pre-push hook that scans for secrets is not installed in that repository. The owner "
                                  "can run `agentsitter install-hooks` there.")
    if merging:
        # The pinned form is judged elsewhere. Any other would merge a commit that nobody reviewed.
        return "pr-merge-form", ("With the pull request's head commit checked out and pushed, run "
                                 "`agentsitter consult --decision pr-merge:<sha> --seat code --brief-file <file>`, then "
                                 "`gh pr merge <number> --merge --match-head-commit <sha>` alone on its line. If this is a "
                                 "GraphQL query and no merge, put its text on the command line in single quotes.")
    return None


def check_command(command, cwd, cfg, env, state, mode="run", consume=False):
    result = lanes.classify(command, cwd, cfg, env=env)
    chdir = _changes_directory(command)
    live, deferred_to_git, merging, pr_head = [], False, False, None
    for match in result.matches:
        if cfg["mode"] == "governed" and match.lane == 3 and match.git_hook and _git_hook_covers(
                match, command, cwd, chdir, cfg["git"]["autonomous_feature_branch"]):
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
    elif cfg["mode"] == "advisor-only" and pr_head:
        outcome = _pr_merge_outcome(state, cfg, pr_head, result.lane, shown)
    elif cfg["mode"] == "advisor-only":
        refusal = _advisor_only_refusal(live, command, cwd, cfg, env)
        if refusal:
            status, message = refusal
            outcome = Outcome(codes.APPROVE_REFUSED, result.lane, status, f"{shown} is refused. {message}")
        else:
            seat = result.seat if any(m.lane == 2 for m in live) else ""
            outcome = Outcome(codes.OK, result.lane, "advisor-only",
                              f"Advisor-only mode. Lane {result.lane} is informational.",
                              decision=gate.action_digest(action) if seat else "", seat=seat)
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


def _git(root, *args, deadline=None):
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args],
                              capture_output=True, timeout=_remaining_timeout(deadline))
    except subprocess.TimeoutExpired as exc:
        raise CheckpointError(f"cannot read the change set: git {args[0]} timed out") from exc
    except OSError as exc:
        raise CheckpointError(f"cannot read the change set: git {args[0]} failed ({exc})") from exc


def _git_output(root, *args, deadline=None):
    done = _git(root, *args, deadline=deadline)
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise CheckpointError(f"cannot read the change set: git {args[0]} failed"
                              + (f" ({detail[0]})" if detail else ""))
    return done.stdout


def checkpoint(cwd, cfg, env, state, base=None, deadline=None):
    """Lane 2 when the finished change set is big or touches sensitive paths."""
    found = _git(cwd, "rev-parse", "--show-toplevel", deadline=deadline)
    if found.returncode != 0 or not found.stdout.strip():
        return Outcome(codes.OK, 1, "routine", "Not a git repository: no change set to check.")
    root = Path(found.stdout.decode("utf-8").strip())
    if base is not None:
        if not isinstance(base, str) or not CHECKPOINT_BASE_RE.fullmatch(base):
            raise CheckpointError("cannot read the change set: invalid checkpoint base")
    else:
        head = _git(root, "rev-parse", "--verify", "-q", "HEAD", deadline=deadline)
        if head.returncode == 0:
            base = "HEAD"
        else:
            try:
                done = subprocess.run(
                    ["git", "-C", str(root), "hash-object", "-t", "tree", "--stdin"],
                    input=b"", capture_output=True, timeout=_remaining_timeout(deadline),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise CheckpointError(f"cannot read the change set: git hash-object failed ({exc})") from exc
            base = done.stdout.decode("ascii").strip()
    if not base:
        raise CheckpointError("cannot read the change set: git could not name a base to compare against")
    diff_args = ("diff", "--no-color", "--no-ext-diff", "--no-renames")
    patch = _git_output(root, *diff_args, "--binary", base, "--", deadline=deadline)
    numstat = _git_output(root, *diff_args, "--numstat", "-z", base, "--", deadline=deadline).decode("utf-8", "replace")
    untracked = [p for p in _git_output(root, "ls-files", "--others", "--exclude-standard", "-z", deadline=deadline)
                 .decode("utf-8", "replace").split("\0") if p]

    files, lines = [], 0
    for record in numstat.split("\0"):
        parts = record.split("\t", 2)
        if len(parts) == 3:
            files.append(parts[2])
            lines += sum(int(n) for n in parts[:2] if n.isdigit())
    digest = hashlib.sha256(patch)
    for path in sorted(untracked):
        if deadline is not None and time.monotonic() > deadline:
            raise CheckpointError("cannot read the change set: hook deadline exceeded")
        full = root / path
        try:
            st_info = os.lstat(str(full))
        except OSError as exc:
            raise CheckpointError(f"cannot read the change set: {path}: {exc}") from exc
        if stat.S_ISLNK(st_info.st_mode):
            try:
                target = os.readlink(str(full))
            except OSError as exc:
                raise CheckpointError(f"cannot read the change set: {path}: {exc}") from exc
            try:
                target_bytes = ("symlink:" + target).encode("utf-8", "surrogateescape")
            except UnicodeEncodeError:
                target_bytes = ("symlink:" + target).encode("utf-8", "replace")
            files.append(path)
            digest.update(f"\0{path}\0symlink:{hashlib.sha256(target_bytes).hexdigest()}".encode("utf-8"))
            continue
        if not stat.S_ISREG(st_info.st_mode):
            raise CheckpointError(f"cannot read the change set: {path} is not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if os.name != "nt":
            flags |= getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(str(full), flags)
        except OSError as exc:
            raise CheckpointError(f"cannot read the change set: {path}: {exc}") from exc
        try:
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or (finfo.st_dev, finfo.st_ino) != (st_info.st_dev, st_info.st_ino):
                raise CheckpointError(f"cannot read the change set: {path} changed while reading")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                content = handle.read()
        except OSError as exc:
            raise CheckpointError(f"cannot read the change set: {path}: {exc}") from exc
        finally:
            if fd >= 0:
                os.close(fd)
        files.append(path)
        lines += content.count(b"\n") + (1 if content and not content.endswith(b"\n") else 0)
        digest.update(f"\0{path}\0{hashlib.sha256(content).hexdigest()}".encode("utf-8"))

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
        return Outcome(codes.OK, 1, "routine", f"Change set is routine ({len(files)} files, {lines} lines).")
    what = "This change set (" + "; ".join(reasons) + ")"
    if cfg["mode"] == "advisor-only":
        return Outcome(codes.OK, 2, "advisor-only", f"{what} merits a code consult.",
                       decision="changeset:" + digest.hexdigest(), seat="code")
    return consult_outcome(state, cfg, "changeset:" + digest.hexdigest(), "code", 2, what)
