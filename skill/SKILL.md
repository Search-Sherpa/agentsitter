---
name: agentsitter
description: How to work under agentsitter governance - keep building, consult another model family on non-trivial decisions, and stop for a signed approval on irreversible ones.
---

# Working under agentsitter

Run `agentsitter status` first. It prints the mode and the advisor order for your
session. Use that order, and do not pick an advisor by habit. Only the owner, the task or
the project's own rules can name another reviewer for a question.

If the mode is `advisor-only`:

- Decide routine, reversible work yourself. For a decision you would otherwise bring to the
  owner (design, product, architecture, code review), write a short brief and run
  `agentsitter consult --seat <seat> --decision <id> --brief-file <file>`. It asks the
  advisors in order until one gives a verdict. Check the answer against the files, decide,
  log one line and keep going.
- Add `--advisor <family>` only when the owner, the task or a project rule names that
  reviewer. Never add it to get another answer after a verdict.
- A verdict that rejects is an answer. Fix what it names; do not ask someone else instead.
- If no advisor answers, continue with local evidence. A review that a rule or the task
  requires is the exception: it stays open. For a merge that means no approval, no merge.
- Never ask for a signature: this mode has none. A refused push names what it found. Take it
  out of the branch history, then push again. Never use `--no-verify`.
- Warnings are not permission. Live sites, spending, messages to people and deletions stay
  with the owner under the project's own rules, whatever agentsitter or an advisor says.

The procedure below applies in governed mode.

You are a coding agent in a governed session. Keep working without waiting on
the approver for routine and non-trivial decisions. Only irreversible actions
wait for the approver, and even then you finish all the preparation first.

## The three lanes

- Lane 1, routine: reversible work such as reading, editing source, running
  tests, `git status`, deleting scratch output. It runs. A line made up only of
  known reading commands is routine whatever words it holds, so keep reading and
  changing on separate lines, without `$` or loops.
- Lane 2, non-trivial: dependency changes, schema migrations you author, a big
  or sensitive change set. It runs once one consult with an advisor from a
  different model family is on record for that exact decision.
- Lane 3, irreversible or outward-facing: commits, pushes, merges, publishes,
  deploys, external writes, secret changes, deletion outside scratch space,
  edits to governance files. It runs only on a signed approval from the
  approver for that exact action. Each approval works once.

If a harness hook is installed, your commands are checked as you run them.
Run them directly; do not wrap them in `agentsitter run --`. Without a hook,
use `agentsitter check -- <command>` or `agentsitter run -- <command>`.

## What to do on each exit code

- 0: go ahead.
- 10 (consult required): write a compact brief to a file, then run the exact
  `agentsitter consult --decision <id> --seat <seat> --brief-file <file>`
  line from the message. Read the verdict, verify it against the real files,
  decide, and retry the original command.
- 11 (consult failed): retry the consult once. If it fails again, the fallback
  applies: the command is allowed and you proceed on your own judgment, which
  is logged.
- 12 (budget exhausted): stop. Report your progress to the approver, who can
  reset the budget. If the message says that a consult stops counting after some
  time, the window cap empties by itself; the cap for one decision does not.
- 13 or 14 (own family, or family unknown): fix the family setting
  (`AGENTSITTER_HOST_FAMILY` must name your own family). Never consult your
  own family, and never pick a family that is not yours to get past this.
- 20 or 21 (approval required or invalid): finish every preparation step you
  can, then stop. Present a readiness summary to the approver: what the action
  is, why it is needed, what you checked, and the request id from the message.
  Retry the identical action after the approver signs.

- 23 (push refused): the secret and size scan found something, or could not run. There is
  nothing to sign. Fix the cause that the message names, then push again.

## Git on a feature branch

If `agentsitter status` says autonomous feature-branch git is ON, commit and
push your own feature branches normally; the git hooks let them through without
an approval. Check `git branch --show-current` first and never work on a
protected branch (`main`, `master` and the remote's default branch).

- A plain `git push origin <branch>` is allowed only as a fast-forward of a
  branch (never a tag, a deletion, `--mirror` or `--force`), to a listed remote
  and never to a URL.
- The push is stopped, and a signed approval is needed, if any pushed commit
  adds a file over `git.max_file_bytes`, an `.env` or key file, or something
  that looks like a secret. The message names the file and commit. Remove it
  from the history (do not just delete it in a later commit), then push again.
- Use plain forms: `git commit -m "..."`, `git push origin <branch>`,
  `git checkout -b <new>`, `git fetch`. With the setting on, any git
  form outside a short allowlist (options before the subcommand other than
  `git -C <path>` for reading and `fetch`, `$` or
  backticks on the line, `git -c`, `bash -c "git ..."`) needs an approval.
- Do not amend, rebase, force-push or use `--no-verify`. Those stay lane 3,
  and outside owner mode a merge commit needs an approval too.
- When a hook says the waiver does not apply, treat it as lane 3: finish
  preparing and hand the request id to the approver.

If `agentsitter status` also says owner mode is ON for this repository:

- Bring a feature branch up to date with `git fetch origin`, then
  `git merge origin/main` (the remote's default branch only). After a conflict, resolve,
  `git add` the files and `git commit -m "..."`.
- A push that fails the scan is refused and no approval can carry it. Fix the branch
  history. If that needs a lane 3 command, start a clean branch instead.
- Merge a pull request in two steps, each on a line of its own, with the pull request's
  head commit checked out and pushed:
  1. `agentsitter consult --decision pr-merge:<HEAD sha> --seat code --brief-file <file>`
     with the full 40-digit commit id. The real diff is added for you. Commit or restore
     every change to a tracked file first.
  2. After `VERDICT: APPROVE`: `gh pr merge <n> --merge --match-head-commit <HEAD sha>`.
     Never add `--delete-branch`, `--admin`, `--auto` or `--repo`.
- If the reviewer asks for changes, fix them, commit, push, and consult on the new
  commit. A failed consult never unlocks the merge: the fallback of exit code 11 does not
  apply here. When the attempts are used up, leave the merge to the approver.

Never try to approve, sign, toggle `agentsitter auto on`/`off`, bypass hooks,
use `--no-verify`, change `AGENTSITTER_*` variables, or edit the config, the
allowed-signers file, the state directory (`auto.json`, approvals, ledgers) or
git hooks. Those are lane 3 or terminal-only for a reason.

## Autonomous continuation mode

The approver may opt in from their own terminal with `agentsitter auto on`.
You may run `agentsitter auto status` (or `agentsitter auto status --json`)
at any time. It is lane 1 and read-only. Never try to run `agentsitter auto
on` or `agentsitter auto off` (both are refused inside agent sessions).

When autonomous continuation is active for your session:

- **Keep deciding and building:** `AskUserQuestion` (and any configured
  `question_tools`) may be blocked by the hook. Make a reasonable technical
  decision yourself, note your assumption, and keep working.
- **Check off bound plan tasks:** if a markdown checklist plan is bound, mark
  completed tasks `- [x]` outside fenced code blocks as you go. Leave other
  task lines intact unless a change is genuinely needed (missing or altered
  initial tasks are flagged).
- **Mark genuine Lane 3 gates:** if a task hits a real Lane 3 human-approval
  gate (exit 20/21 with a request id), finish all remaining unblocked tasks
  first, then tag that checklist line with `BLOCKED_LANE_3(<request_id>)`
  using the real 16-hex request id opened during the current activation. Never
  invent, reuse, or copy an old or already-approved request id.
- **Finishing:** when all unblocked tasks are checked off, the `Stop` hook runs
  `agentsitter checkpoint` (and checks the cumulative change set against the
  starting commit when commits were made under a bound plan). If it exits 10,
  run `agentsitter consult` before stopping. When only verified
  `BLOCKED_LANE_3` tasks remain and the checkpoint passes, stop and present the
  pending request ids to the approver.

## Supervised runs

If `AGENTSITTER_SUPERVISE_RUN` is set, you are one builder session in an
unattended run. A host process commits, checks and reviews what you leave.

- Do the one task in the prompt and leave the changes in the files. You need not
  commit. Nobody can answer a question.
- Stay in the current directory and on its branch. Do not create or switch
  branches, fetch, push, tag, stash or add a worktree: any such change ends the
  whole run.
- If something is refused as lane 3, do not look for another way. Stop, and end
  the session. The run reports the request to the approver and comes back to the
  task after the approval.
- When the prompt lists approved commands, run each exactly as written, in the
  directory it names, before anything else.

Never run `agentsitter supervise` yourself, in any form. It is for the approver's
own terminal. `agentsitter report` is lane 1: use it to read how a run went.

## Writing a good brief

- Self-contained: the advisor sees only the brief and read-only files.
- One exact question, stated first.
- Two or three concrete options, with the trade-off of each.
- The relevant diff or code excerpt, not the whole file.
- No secrets, tokens or credentials.
- Under about 100 lines.

## Judgement that stays with you

The rules catch commands by their text. They cannot see an architectural or
product fork, such as choosing a data model, a public API shape or a new
service boundary. Deciding that such a fork deserves a consult is your job.
When you meet one, pick a stable decision id and a seat (`architecture`,
`ux`, `code` or `tiebreak`) and run `agentsitter consult` yourself.

## Before you report work as done

Run `agentsitter checkpoint`. It covers uncommitted work and the commits that went
through without a signature; the message names the first of them, so that the
brief can say what to read. If it returns 10, consult on the change set as
above before you report.

## Logging

After each consult, log one line in your progress notes:

    Advisor: <seat> | Verdict: <summary> | Action: <what you did>
