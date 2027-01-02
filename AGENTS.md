# Working in this repository

Agentsitter is a Python tool that sorts a coding agent's actions into three
lanes. These rules are for coding agents that change this repository. If your
session is governed by agentsitter, follow `skill/SKILL.md` as the operating
procedure: exit codes, consults, approvals and autonomous continuation.

## Layout

- `agentsitter/`: the package. `lanes.py` classifies commands, `reading.py` names
  the lines that can only read, `enforce.py` decides, `hooks.py` holds the git and agent-harness hooks, `gate.py` handles
  signed approvals, `consult.py` runs advisors, `gitallow.py`, `gitpolicy.py` and
  `gitscan.py` cover feature-branch git, `prmerge.py` reviewed pull request merges, `auto.py` is autonomous continuation,
  `manifest.py` validates the task manifest, `report.py` writes the handoff
  report, `display.py` makes untrusted text safe to show, and `config.py` holds
  the defaults. A supervised run is `supervise.py` (start, resume, clean up),
  `preflight.py` (what must hold first), `engine.py` (the task loop), `procs.py`
  (child processes) and `runs.py` (the record on disk).
- `agentsitter/advisors/`: shell wrappers for the advisor CLIs.
- `skill/SKILL.md`: the procedure for agents in governed sessions.
- `examples/`: agent hook settings. `docs/`: the architecture diagram.
- `tests/`: `unittest` tests, with stub advisor CLIs in `tests/stubs/`.

## Code and tests

- Python 3.9 or newer, standard library only. Add no dependency.
- Run the suite from the repository root. It needs git, bash and `ssh-keygen`:

  ```sh
  python -m unittest discover -s tests -t .
  ```

  `python -m tests.parallel` runs the same tests in several processes, and fails if
  one of them did not run. The macOS and Windows jobs in CI use it.

- When code and documentation disagree, check the code, then correct the text.

## The three lanes

The highest lane found in a command wins.

- **Lane 1, routine and reversible. It runs.** Reading, editing source, running
  tests, `git status`, deleting inside scratch directories such as `build` and
  `tmp`.
- **Lane 2, non-trivial. It needs one consult on record from a different model
  family.** `npm install <pkg>`, `pip install <pkg>`, `cargo add`,
  `alembic revision`, and by default a finished change set of more than 8 files
  or 300 lines, or one that touches a sensitive path such as `pyproject.toml` or
  `.github/workflows/`.
- **Lane 3, irreversible or outward-facing. It needs a signed human approval.**
  `git commit`, `git push`, `git merge`, `git rebase`, `npm publish`,
  `terraform apply`, HTTP writes to other hosts, `.env` writes, `sudo`, and
  deletion outside scratch space. An advisor's verdict never replaces the
  approval.

## Never do these

- Never run `agentsitter approve`, `agentsitter auto on`, `agentsitter auto off`
  or `agentsitter supervise`. They belong to the human approver, in their own
  terminal.
- Never set or change an `AGENTSITTER_*` variable. The only exceptions are
  `AGENTSITTER_LINT_BANNED` and `AGENTSITTER_LINT_BANNED_FILE`, which only the
  clean-room test reads.
- Never use `--no-verify`.
- Never work around a block by another route: no other tool, script, wrapper or
  subagent to get the same result. Finish what else you can, then report the
  exact command and its request id.

A commit that needed no signature still counts for `agentsitter checkpoint` until a
consult has covered it. Consult before or after the commit; one verdict does for both.

## Protected files

Editing these is lane 3:

- `.env` and `.env.*`, except `.example`, `.sample`, `.template` and `.dist`;
- `allowed_signers`, the agentsitter config and the state directory;
- anything in `.git/hooks/`, and, while autonomous feature-branch git is on, the
  git state the push checks rely on, such as `.git/HEAD`, `.git/config` and
  `.git/refs/` (full list in `_protected` in `agentsitter/hooks.py`);
- `.claude/settings.json`, `.claude/settings.local.json`, `.codex/hooks.json` and
  `.codex/config.toml` (the default `protected_paths`);
- the agentsitter package that is doing the enforcing. If it is installed in
  editable mode from this checkout, that includes `agentsitter/` here.

## Git on a feature branch

Every commit and push is lane 3. If the approver has turned on
`git.autonomous_feature_branch`, the installed git hooks waive the signed approval
for a commit on a feature branch and for a non-force push of one to an allowed
remote. The waiver never applies to a commit on a detached `HEAD` or one that
concludes a merge, to a push from a shallow repository or one that would also push
submodules, or to a push that is not a scan-clean new branch or fast-forward.
Check with `agentsitter status`. If it also says owner mode is on for the repository, a
merge of the remote default branch into a feature branch and a reviewed `gh pr merge` need
no approval, in the forms that `skill/SKILL.md` gives. While the setting is on, use plain forms:

- read-only commands such as `git status`, `git diff`, `git log`, `git show`;
- `git add`, `git fetch`, `git checkout -b <new>`, `git switch -c <new>`;
- `git commit -m "..."` and `git push origin <branch>`.

For a new task worktree, use a fresh branch that does not match a configured
protected branch. For example, from the repository root:

```sh
git worktree add --no-track -b docs/topic .worktrees/topic origin/main
```

The destination is one named directory under `.worktrees/` or
`.claude/worktrees/`, or its full path in this repository
with forward slashes, on a line that does not change directory first. The words may come in any
order. The `--no-track` flag is optional. Omit the base or
use `HEAD`, `main`, `master`, or main or master on an allowed remote. If
the installed version is uncertain, use `agentsitter classify` on the exact
command first. A lane 1 result needs no signature.

These still need an approval:

- a commit on or a push to a protected branch: any `git.protected_branches`
  pattern (default `main` and `master`) or the default branch of an allowed
  remote, when its `<remote>/HEAD` is set locally. Case is ignored;
- amend, merge, rebase, `git pull`, force pushes and branch deletion;
- creating, deleting or pushing a tag (listing tags is fine);
- other forms of `git worktree add`, plus worktree removal, move, prune and repair;
- an option before the subcommand, such as `git -c`. `git -C <path>` is accepted
  before a command that only reads and before `fetch`. Otherwise only
  `--no-pager`, `-P` and `--no-optional-locks` are accepted, and not on a commit
  or push;
- `$`, a backtick or another shell rewrite in a git command;
- git run through another program, such as `bash -c` or `env` (except `rtk proxy`
  and `env -u GITHUB_TOKEN -u GH_TOKEN` before reading or `fetch`). Only the wrappers
  `rtk` and `time` are recognized;
- a push whose commits fail the secret and file-size scan (in owner mode it is refused).

## This repository is public

In files, commit messages and pull requests, write:

- no machine paths and no email addresses;
- no private repository names, and no description of any one machine's setup;
- no em dashes or en dashes.

`tests/test_clean_room.py` scans the files for absolute machine paths, email
addresses, pinned model ids, CR line endings and any extra banned terms supplied
from outside the repository. It does not check the other rules or commit
messages, so check those yourself.
