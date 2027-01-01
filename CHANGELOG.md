# Changelog

All notable changes to this project are recorded here. Versions follow
[Semantic Versioning](https://semver.org/). While the version is below 1.0,
any release may change behaviour.

## 0.3.0.dev0 (unreleased)

Development version, not a release. It holds what is on `main` since 0.2.1.

One advisor order, and a mode without signatures.

- New `advisor_order` (default `grok`, `gemini`, `claude`, `codex`) replaces the built-in seat
  table. `agentsitter consult` asks the next advisor when one fails, gives no verdict or
  cannot be given the brief because it is too long for its CLI, and stops at the first verdict, also one that rejects. **Changed for everyone:** a seat without
  an advisor of its own in the config now goes to the first in the order. One pass down the
  order is one attempt for `budget.per_decision`; each call counts for `budget.per_window`.
- New `mode` (default `governed`). `advisor-only` asks for no signatures. It still refuses a
  push that may hold a secret or cannot be scanned, an unreviewed `gh pr merge` in an owner
  mode repository, and edits to protected files.
- The push scan no longer reports a generated-looking value on a line that the same file
  already held in the parent commit, nor the name of an environment variable (capital words
  joined by underscores, with digits in fewer than half of them).
- Codex and Antigravity sessions are recognized by their environment.
- The Grok wrapper lets the CLI renew a login that has run out or soon will, instead of asking
  for a new sign-in every few hours.

Tests on several processors.

- New `python -m tests.parallel` runs the same tests as `python -m unittest discover -s tests -t .`,
  which still works, several at once. It fails when the tests that ran are not the tests that were
  discovered, and when a worker process dies or reports nothing. The Windows and macOS jobs in
  CI use it, because the Windows ones had reached their time limit.
- The Windows jobs in CI run every test for Windows. They used to leave out 73 slow ones.

Owner mode for repositories you list.

- New `git.autonomous_repositories` (default `[]`): absolute paths of main checkouts.
  With `git.autonomous_feature_branch` on, a merge of an allowed remote's default branch
  into a feature branch needs no signature there, nor does a `gh pr merge` pinned with
  `--match-head-commit` to a commit that another model family approved.
- `agentsitter consult --decision pr-merge:<sha>` checks that `HEAD` is that commit and
  adds the real diff to the brief. Only a plain `VERDICT: APPROVE` on the first line
  counts for it, and failed consults never unlock the merge.
- Changed for everyone: the secret and size scan runs on every push, before a signed
  approval is considered. Findings are part of what is signed and are shown to the
  approver. A scan that cannot run refuses the push. In owner mode a finding does too.
- Changed for everyone: an option in front of the subcommand no longer hides a `gh`
  publishing command. `gh pr -R o/r merge 1`, `gh release -R o/r create v1` and
  `gh workflow -R o/r run ci.yml` were lane 1 and are now lane 3, like the plain forms.
- Changed for everyone: the same holds for `gh secret` and `gh variable`
  (`gh secret -R o/r set X`). `gh release new` is a publishing command like
  `gh release create`. A program with its Windows suffix is recognized behind a wrapper
  whose option takes a value (`env -u NAME gh.exe pr merge 1`), and `gh.exe` also in a
  string that a shell runs. All of these were lane 1 and are now lane 3.
- New `budget.window_seconds` (default `null`, which changes nothing): a consult counts
  against `budget.per_window` only for that many seconds. The cap for one decision does
  not roll.
- Owner mode is off for a command that runs with any variable set that moves git's index,
  objects, namespace or settings, not only the repository. `agentsitter status` names it.
- Every advisor starts at the top of the checkout, also when the consult is run from a
  folder inside it.
- New exit code 23: a push was refused by the scan.
- The scan leaves out every commit the destination already holds, also for a branch that
  was pushed before. Merging the default branch no longer has its commits scanned again.
- A push of a tag that names a file or a tree is refused, because it cannot be scanned.
- `agentsitter status` says whether the repository is in owner mode.

Fewer approvals for work that changes nothing.

- A command line on which every command is known to only read is lane 1, whatever
  words it holds: a search for `npm publish`, a look at the harness settings, a
  listing of the state folder. The content of the config and state folders, your own
  rules and protected paths, and git's state files stay gated for reading too.
- `agentsitter classify -- <command>` and `check -- <command>` no longer count as the
  command they ask about.
- With autonomous feature branches on, these are routine: `git --version`,
  `git config <key>`, `git -C <path>` before a reading command or `fetch`, the same
  behind `rtk proxy` or `env -u GITHUB_TOKEN -u GH_TOKEN`, and every order of words
  and full path that names the same new `.worktrees/NAME` checkout.
- With it on, `git diff --outp=x` and other shortened spellings of the refused options
  are refused as well, and `git hash-object -w` in any position. `git diff -w` is not.
- A blocked command says which rules matched.

Supervised runs (`agentsitter supervise`), started by a person only.

- New `agentsitter supervise --manifest|--resume|--cleanup`: a host-side process
  runs the tasks of a manifest in a worktree of its own. Each task becomes one
  scanned commit, must pass its verify commands, and needs a plain approval from
  another model family. Work that is not accepted is parked, never dropped. The
  command is refused in agent sessions and without a terminal (exit 22), and the
  new rule `governance-supervise` makes it terminal-only in shell commands.
- A file that a builder staged, or committed itself, and then deleted from the
  worktree is parked as well when its task is not accepted, also after a crash.
  A lane 3 block of such a task goes to `needs_review` and not to an approval.
- A run with a branch name of its own (`--branch`) can be resumed after a crash
  between making the branch and making the worktree.
- New `agentsitter report [RUN_ID]`, lane 1, shows the handoff report of a run.
- `agentsitter approve` and `agentsitter requests` take `--cwd DIR` to act on the
  requests of another worktree. Nothing is searched for.
- New `supervise` config section with fixed bounds. A manifest's `max_retries` is
  now held to at most 5 through it.
- New exit code 30: a supervised run ended with tasks that are not done.
- `approve`, `auto on`, `auto off` and `supervise` also refuse to run in anything a
  supervised run started, and where `ADVISOR_DEPTH` is not a plain number.
- `gitscan.scan_commit_range` scans a local range of commits with the checks of
  the push scan.

Documentation.

- New `AGENTS.md` with the working rules for coding agents in this repository.
  `CLAUDE.md` and `GEMINI.md` only point to it.
- `README.md` now says when a failed checkpoint disables `auto`: it raises the
  stalled count and nudges first, and disables `auto` only at
  `max_stalled_nudges`. An error in the last checkpoint before a release does not
  nudge again.
- `docs/architecture.svg` shows `apply_patch`, `AskUserQuestion`, autonomous
  feature-branch git and `auto`, and no longer states a line count, a test count
  or a commit.

- Setting `AGENTSITTER_LINT_BANNED` or `AGENTSITTER_LINT_BANNED_FILE` for the
  clean-room test no longer needs a signed approval. Nothing in the package
  reads them by default. Every other `AGENTSITTER_*` and `BABYSITTER_*`
  variable stays lane 3, and so does any lane 3 command on the same line.
- `tests/test_clean_room.py` loads `.lint-banned.local` automatically, also
  from the primary checkout of a linked worktree. It says so on stderr when no
  private list was applied, fails when a named list cannot be read, and reports
  a private term by its number, never by its text.

Review and enforcement.

- `agentsitter checkpoint` and the `Stop` hook now also cover commits that went
  through without a signature, until a consult verdict covers them. Before, the same
  work needed a review only as long as it was not committed. Of an owner-mode merge they
  count what differs from the merge that git makes by itself.
- The decision id of a change set no longer depends on what is staged or committed.
  A verdict from before this change does not carry over.
- `python -m agentsitter.__main__`, `python agentsitter/__main__.py`,
  `python path/to/agentsitter` and `python -magentsitter` are held to the same rules as
  `agentsitter` for `approve`, `auto on`, `auto off` and
  `supervise`. Those commands refused agent sessions already; now the rules do too.

Opt-in bounded autonomous continuation (`agentsitter auto`), off by default.

- New `agentsitter auto on|off|status` subcommands and `auto` config section
  (`max_nudges`, `max_stalled_nudges`, `max_question_blocks`,
  `default_ttl_seconds`, `max_ttl_seconds`, `block_ask_user`, `question_tools`,
  `plan_must_be_in_repo`, `hook_timeout_seconds`). Invalid shapes or out-of-range
  caps fail closed in `config.validate`.
- `agentsitter auto on` and `off` are refused in agent sessions and non-TTY
  terminals (exit 22). The new `governance-auto` rule refuses shell attempts to
  mutate `auto` mode without opening an approval request while leaving
  `agentsitter auto status` lane 1. `governance-state` now protects custom
  `AGENTSITTER_STATE_DIR` paths in shell commands.
- `PreToolUse` intercepts configured `auto.question_tools` (and
  `examples/agent-hook-settings.json` adds `AskUserQuestion` to the matcher),
  blocking with exit 2 up to `max_question_blocks` and logging only tool name
  and `input_sha256` (never raw question text).
- First `PreToolUse` or `Stop` event binds `auto.json` to that `session_id`;
  other, empty or missing sessions treat `auto` as off.
- Bound plan mode (`--plan`) tracks markdown checklist tasks outside fenced code
  blocks, enforces `plan_must_be_in_repo` without symbolic links, reports task
  deltas against initial hashes, accepts only genuinely opened, unapproved,
  activation-scoped `BLOCKED_LANE_3(<id>)` blockers with redacted summaries,
  and checks cumulative changes against `start_head` (including unborn repos)
  when commits were made during the plan. Ad-hoc mode (no `--plan`) requires an
  explicit `--ttl`.
- Circuit breakers (`max_nudges`, `max_stalled_nudges` fingerprint,
  `max_question_blocks`, TTL expiry, persistent `budget_blocked`, bounded
  `CheckpointError` and corrupt `auto.json` recovery) disable `auto`, so a
  session is not trapped. `activation_id` generation guards reject stale
  updates. Legacy `Stop` behaviour when `auto` is off is unchanged.
- `.gitignore` ignores `.worktrees/`, and `tests/test_clean_room.py` skips
  `.worktrees/` at the repository root.

Opt-in autonomy for feature-branch git, off by default.

- New `git` config section: `autonomous_feature_branch` (default `false`),
  `protected_branches`, `allowed_remotes` and `max_file_bytes`. A wrong shape is
  a config error.
- With it on, the `pre-commit` and `pre-push` git hooks let a commit on a
  feature branch and a non-force push of a feature branch to an allowed remote
  through without a signed approval. Protected branches (and the default branch
  named by `origin/HEAD`), tags, deletions, history rewrites, unlisted remotes
  and raw URLs, a detached `HEAD` and a merge in progress all fall back to the
  signed approval. `pre-merge-commit` and `pre-rebase` are never waived.
- Before a push is waived, the pushed commits are scanned with the standard
  library only: file size, sensitive file names and common secret patterns,
  across every commit of the range rather than only the tip. Any git or scan
  error blocks the push.
- The `git-commit` and `git-push` shell rules are not loosened: an amend, `--no-verify`, an
  option before the git subcommand, a changed directory or an environment assignment is still
  lane 3.
- `agentsitter status` reports the setting and warns when its hooks are not installed.
- While the setting is on, and only then, git command lines are judged by an allowlist: reading,
  local file and index work, creating and switching branches, `fetch`, plain
  `commit` and plain `push <allowed remote> <branch>` are routine or left to the hooks, and every
  other git form is lane 3. So are git options before the subcommand, a line the shell rewrites
  before git sees it (`$`, a backtick, `{a,b}`, a backslash escape), git run through another
  program, a wildcard that could expand into an option, and any other command that names or
  writes the git directory's state (`HEAD`, `MERGE_HEAD`, refs, config) or writes over a path
  named `.git`. Git named by a path (`/usr/bin/git`) is judged like plain `git`. `pull` is lane 3, since it can fast-forward a
  protected local branch. Messages and the audit ledger hide URL credentials. With the setting off
  none of this applies.
- For a new branch the push scan excludes only commits the destination holds now, asked of the
  destination itself with `git ls-remote`, so a stale or forged remote-tracking ref hides nothing.
  A push that `push.recurseSubmodules` or `submodule.recurse` would extend to submodules needs an
  approval. A refused push target is never repeated in messages, since it may be a URL carrying
  a credential.
- The push checks read the repository with replace objects and the graft file switched off, refuse
  a shallow repository, and read every ref name strictly as UTF-8. The `pre-push` hook reads its
  input as UTF-8 bytes, so a non-ASCII branch name is matched the same way on every platform.
- Fixes that apply with the setting off too: a git global option whose value holds a quote or a
  space or a backslash escape (`git -c k="a b" push`), or `--attr-source`, no longer hides the subcommand from the
  rules; `git send-pack` and `git http-push` are lane 3; the check that decides whether a commit
  or push is left to the git hook now reads every word after the subcommand, so
  `git commit -m -- --amend` and `-m -- -nm1` can no longer hide an amend or `--no-verify`;
  `git-hook-bypass` sees `-n` inside a flag cluster that contains a digit.

## 0.2.1 (alpha)

Codex support for the agent hook, and a security fix for every edit tool.

- Security: on Linux and macOS, an edit whose path went through a linked
  folder and then `..` (for example `link/../policy.json`) was judged at the
  wrong place. The path was shortened as text before the link was followed, so
  an edit could reach a protected file without an approval. Each edit target
  is now also judged where the file system resolves it. This affected the
  `Write`, `Edit`, `MultiEdit` and `NotebookEdit` tools in 0.2.0 and earlier.
  Windows was not affected, because it applies `..` before following links.
- The agent hook now checks Codex `apply_patch` calls. Every file a patch adds,
  deletes or updates is checked, and both sides of a move. A patch the hook
  cannot read is blocked. An approval for a patch is also bound to the
  directory it runs in.
- `.codex/hooks.json` and `.codex/config.toml` are protected by default.
- The agent hook reads its input as UTF-8, so paths with non-ASCII characters
  are checked correctly whatever the console encoding.
- At `Stop`, a change set that still needs a consult when the consult budget is
  used up now blocks once, so the agent reports the blocker.
- `examples/agent-hook-settings.json` and the setup steps in `README.md` now
  cover Codex.

## 0.2.0 (alpha)

Renamed from agent-babysitter to Agentsitter. No behaviour changes beyond the
names. See "Upgrading from agent-babysitter 0.1.0" in `README.md`.

- Breaking: the repository, the distribution and the Python package are now
  `agentsitter`; the `babysitter` and `agent-babysitter` commands are now one
  command, `agentsitter`.
- Breaking: the default folders are now `~/.config/agentsitter` and
  `~/.local/state/agentsitter`, the default signing namespace is `agentsitter`,
  and the `BABYSITTER_*` environment variables are now `AGENTSITTER_*`.
- `agentsitter install-hooks` replaces hooks written by 0.1.0 without `--force`.
- The lane-3 self-protection rules and the agent hook still guard the 0.1.0
  command names, variables and folders, so an old copy installed alongside this
  one cannot be used to approve or to change the governance files.
- The clean-room test no longer reads the `.git` file of a git worktree.

## 0.1.0 (alpha)

First public release.

- Three lanes for agent commands: routine work runs, non-trivial work needs
  one consult with an advisor from another model family, irreversible work
  needs a signed human approval.
- Approvals are signed with `ssh-keygen -Y sign`, checked with
  `ssh-keygen -Y verify`, bound to one action, single use, and expire.
- Enforcement points: git hooks (`pre-commit`, `pre-merge-commit`, `pre-push`,
  `pre-rebase`), the `babysitter run` and `babysitter check` commands, and a
  hook for agent harnesses that speak the JSON-on-stdin hook protocol.
- Read-only advisor wrappers for the `claude`, `codex`, `grok` and Gemini
  (`agy`) CLIs, with a consult budget.
- Standard library only. Python 3.9 or newer.

Known limits are listed in `README.md`.
