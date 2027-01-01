# Agentsitter

> **Alpha (0.3.0.dev0).** This is an unreleased development version; the latest
> release is 0.2.1. The automated tests run on Linux, macOS and Windows in CI. A
> real approval at a terminal, with a passphrase-protected key, has been checked
> by hand on Windows 11 only, with release 0.1.0 (named agent-babysitter; 0.2.0
> renames it). It reduces the chance that an agent takes an irreversible step unnoticed; it
> is not a sandbox. Read [what it does not enforce](#what-this-does-and-does-not-enforce) first.

By default, Agentsitter puts three lanes of governance around an autonomous coding
agent. Routine commands run without fuss. Non-trivial commands, such as adding
a dependency, need one consult with an advisor CLI from a different model
family on record first. Irreversible commands, such as a commit, a push or a
publish, need a signed, single-use approval from a human, bound to that
action (a table below says to what, for each kind of action) and checked with
`ssh-keygen -Y verify`. It is a small, standard-library
Python package plus four shell wrappers for advisor CLIs. It is meant to let an
agent keep working on its own while the decisions that matter still reach a
second model or a person.

## Advisor-only mode

In this mode other models answer the decisions, and nothing waits for a signature. An
agent asks for advice, checks it against the files, and keeps working.

```sh
agentsitter consult --seat architecture --decision storage --brief-file question.md
```

**One order for every agent.** `advisor_order` in the config (default `grok`, `gemini`,
`claude`, `codex`) says who is asked, whichever agent is asking and whatever the seat.
The asking agent's own family is skipped. The next advisor is asked only when one fails,
gives no verdict, or has a CLI that cannot take a brief that long. A verdict ends the turn, also one that rejects, so nobody can go on
asking until someone agrees. `agentsitter status` prints the order for the current
session. To put a question to one family, name it with `--advisor`.

To turn the mode on, install this version first. In your own
`~/.config/agentsitter/config.json`, add the top-level field `"mode": "advisor-only"`.
Run `agentsitter status` from the project and check that no hook needs reinstalling. To
go back, set `"mode": "governed"` or remove the field. Finish supervised runs and turn off
active continuation before switching. The setting affects every project that uses that
config.

What is still refused:

- a push whose commits may hold a secret (a credential format, a sensitive file name, or a
  new generated-looking value under a secret-like name), and a push that cannot be scanned.
  This holds with `git.autonomous_feature_branch` on or off. The scan is the `pre-push` hook,
  so it covers only repositories where `agentsitter install-hooks` was run. In a repository
  in owner mode an agent's push is refused while that hook is missing. A push from a shallow
  repository, or one that would push submodules as well, counts as one that cannot be scanned;
- in a repository in owner mode, `gh pr merge` until another model family has approved the
  exact commit, and every form of it that does not name that commit;
- edits to protected files, actions against agentsitter itself, and the commands that
  belong to a person's own terminal.

What only warns or runs: files over `git.max_file_bytes` (their content is still scanned),
pushes to a protected branch, force pushes, rebases, publishing, deploying and deleting.
**Agentsitter does not guard those in this mode.** Keep branch protection on at the remote,
and keep your own rules for what an agent may publish. Lanes, checks and checkpoints are
advice, and the stop hook lets the session end. Budgets still apply, and only a person at a
terminal can reset them. Supervised runs need governed mode.

Which repository a command acts on is read from its text: the current directory, a `cd`
before it, and git's `-C` or `--git-dir`, also behind a wrapper such as `env` and inside
`bash -c`. A path in a variable, or `gh --repo` from elsewhere, is not followed.

The rest of this document describes governed mode unless it says otherwise.

## The three lanes

| Lane | What triggers it | What unlocks it | How it is enforced |
|---|---|---|---|
| 1, routine | Anything no rule matches: reading, editing source, tests, `git status`, deleting scratch output | Nothing; it runs | Nothing to enforce |
| 2, non-trivial | Dependency changes (`npm install <pkg>`, `pip install <pkg>`, `cargo add`, ...), migration authoring (`alembic revision`, `prisma migrate dev`, ...), and a finished change set that is large or touches sensitive paths | One consult verdict on record for that exact decision, from an advisor of another model family (or two failed consult attempts, after which the agent proceeds on its own judgment and that is logged) | `agentsitter run` / `check`, the agent-harness hook, and the harness `Stop` hook for change sets |
| 3, irreversible | Commits, pushes, merges, rebases, history rewrites, publishes, deploys, infrastructure applies, HTTP writes to non-local hosts, mail, secret-store writes, `.env` writes, privilege elevation, deletion outside scratch space, and anything that touches the governance system itself | A signed approval for that exact action, made by the approver with `agentsitter approve` in their own terminal; each approval works once and expires (15 minutes by default). Opt-in exception: feature-branch commits and non-force pushes, see [below](#autonomous-feature-branch-git-opt-in), and in repositories you list, default-branch merges and reviewed pull request merges, see [owner mode](#owner-mode-for-listed-repositories) | Git hooks (commit, merge commit, push, rebase), `agentsitter run` / `check`, and the agent-harness hook (shell commands and edits to protected files) |

The highest lane found in a command wins. `npm install left-pad && git push` is lane 3.

![Agentsitter three-lane governance architecture](docs/architecture.svg)

## Requirements

- Python 3.9 or newer. No third-party packages.
- git.
- A POSIX bash for the advisor wrappers. On Windows, the bash that ships with
  Git for Windows is found automatically.
- OpenSSH `ssh-keygen` with `-Y sign` and `-Y verify` support (OpenSSH 8.1 or newer).
- At least one advisor CLI from a model family other than the one driving
  your agent. Supported advisors: `claude`, a Gemini CLI (`agy` by default),
  `codex` and `grok`.

## Install

```sh
pip install -e .
```

This installs the `agentsitter` command. Without installing, run
`python -m agentsitter <command>` from the repository root.

### Upgrading from agent-babysitter 0.1.0

Release 0.1.0 was called agent-babysitter. Release 0.2.0 renames everything
and changes nothing else. Do these steps in your own terminal, in this order.

1. Install this release next to the old one: `pip install .`
2. Move your key, config and state to the new folders:

   ```sh
   mv ~/.config/agent-babysitter ~/.config/agentsitter
   mv ~/.local/state/agent-babysitter ~/.local/state/agentsitter
   ```

3. Rename the variables you set: `BABYSITTER_HOST_FAMILY`, `BABYSITTER_CONFIG`,
   `BABYSITTER_STATE_DIR` and `BABYSITTER_BASH` become `AGENTSITTER_HOST_FAMILY`,
   `AGENTSITTER_CONFIG`, `AGENTSITTER_STATE_DIR` and `AGENTSITTER_BASH`. The old
   names are ignored.
4. In your agent harness settings, change the command `babysitter hook agent`
   to `agentsitter hook agent`. Do this before step 7: a harness may let a tool
   call through when its hook command cannot run (Claude Code blocks only on
   exit 2).
5. Run `agentsitter install-hooks` in each governed repository. It replaces the
   0.1.0 hooks without `--force`.
6. Replace the skill you gave the agent with the new `skill/SKILL.md`.
7. Remove the old release: `pip uninstall agent-babysitter`. Then check
   everything with `agentsitter status`.

The default signing namespace is now `agentsitter`. A `config.json` copied from
the 0.1.0 example sets `"agent-babysitter"` explicitly, which keeps working as
long as your allowed-signers line names the same namespace. To switch, change
both. An approval requested under 0.1.0 does not carry over; request it again.

## Setup

Do these steps yourself, in your own terminal, not through the agent. Several
of them are lane 3 by design when an agent tries them.

1. Create a signing key with a passphrase (you are prompted for it):

   ```sh
   mkdir -p ~/.config/agentsitter
   ssh-keygen -t ed25519 -C approver -f ~/.config/agentsitter/approver_ed25519
   ```

   Do not leave the passphrase empty. A hardware-backed key (`-t ed25519-sk`) also works.

2. Write the allowed-signers file. The principal must match
   `approver.identity` and the namespace must match `approval.namespace`:

   ```sh
   printf 'approver namespaces="agentsitter" %s\n' \
     "$(cat ~/.config/agentsitter/approver_ed25519.pub)" \
     > ~/.config/agentsitter/allowed_signers
   ```

3. Copy the example config and edit it:

   ```sh
   cp agentsitter.config.example.json ~/.config/agentsitter/config.json
   ```

   Replace the `gemini-REPLACE-...` placeholders with a real Gemini model id
   if you use the Gemini advisor, or remove those entries if you do not.

4. Tell each agent session which model family drives it, for example in the
   shell that launches the agent:

   ```sh
   export AGENTSITTER_HOST_FAMILY=claude   # or gemini, codex, grok
   ```

   If this is unset and no session marker identifies the family, every
   consult fails closed with exit 14.

5. Install the git hooks in each repository you want governed:

   ```sh
   cd path/to/repo
   agentsitter install-hooks
   ```

   This refuses to overwrite hooks it did not write unless you pass
   `--force`. The hooks record the Python interpreter and package location at
   install time, so run it again if either moves. A hook counts as installed
   only when it is exactly the hook this installation writes; `agentsitter
   status` lists any hook of ours that needs reinstalling. The hook runs
   Python with `-I -S` and loads this package from the recorded location only,
   so neither a file in the work tree, a `PYTHON*` variable nor a start-up file
   in site-packages can stand in for the standard library or for this package.

6. Add the agent hook to your harness. Merge `examples/agent-hook-settings.json`
   into Claude Code's settings or a trusted Codex project's `.codex/hooks.json`.
   In Codex, review and trust the hook in `/hooks`. The example runs
   `agentsitter hook agent` for shell calls, Claude Code file-edit tools,
   Codex `apply_patch` calls, `AskUserQuestion`, and `Stop`. A Codex patch
   checks each file header and both sides of a move. If you customize
   `auto.question_tools` in `config.json`, keep the `PreToolUse` matcher in
   your harness settings synchronized so the hook is invoked for those tools.
   At `Stop`, an uncovered change set asks the agent to consult, or to report
   the blocker if the consult budget is exhausted. The continuation can then
   finish without another `Stop` prompt.

7. Give the agent `skill/SKILL.md`, which tells it how to behave under these lanes.

Check the result with `agentsitter status`.

## The approval flow, worked through

The agent tries to publish a package. With the harness hook installed, the
tool call is blocked and the agent sees:

```text
agentsitter: `npm publish` is lane 3 and needs a signed human approval. Request ccff4ed366e2208e is open. Ask the approver to run `agentsitter approve ccff4ed366e2208e` in their own terminal, then retry the identical action. An advisor's opinion never substitutes for this approval.
```

Without the harness hook, `agentsitter run -- npm publish` prints the same
message and exits 20. The agent stops and gives you a readiness summary with
the request id. You look at what is pending:

```text
$ agentsitter requests
ccff4ed366e2208e  command  npm publish  (in /work/myapp)
```

You approve it in your own terminal:

```text
$ agentsitter approve ccff4ed366e2208e
Request ccff4ed366e2208e
  command: "npm publish"
  cwd: "/work/myapp"
  kind: "command"
Sign this approval? [y/N] y
```

`ssh-keygen` then asks for your key's passphrase on your terminal (it is
handed the terminal directly, and prints its own messages there), and the command prints
`Signed approval for request ccff4ed366e2208e.` The agent retries the identical
command and it runs. A second `npm publish` needs a new approval.

`approve` refuses to sign (exit 22) when stdin is not a terminal, when
`ADVISOR_DEPTH` is set, or when a session marker such as `CLAUDECODE` is set.
Run it in a plain terminal, not inside an agent session.

Commits work the same way through the git hook. A blocked commit prints:

```text
agentsitter: blocked git commit (git-commit) in /work/myapp.
git commit (git-commit) is lane 3 and needs a signed human approval. Request 8fd20687fb44498d is open. Ask the approver to run `agentsitter approve 8fd20687fb44498d` in their own terminal, then retry the identical action. An advisor's opinion never substitutes for this approval.
Retry the same git command after approving. A human can bypass their own hooks with git's --no-verify.
```

What an approval is bound to depends on the kind of action:

| Action | The approval covers |
|---|---|
| Commit | The repository, the staged tree, the parent commit, and the other parents when a merge is being concluded |
| Push | The repository, the remote and the exact ref updates |
| Rebase | The repository, the upstream and the branch (by name and by the commit each names now) and the current HEAD. A rebase with any option (`--onto`, `-i`, ...) is approved as a command as well, because git tells the hook only the upstream and the branch |
| Edit of a protected file | The tool, the path and the full edit. For a Codex patch, this also includes its working directory. `agentsitter approve` prints the edit itself, and refuses to sign if the request no longer carries it |
| Any other command | The command text and the directory it runs in, nothing more. `npm publish` approved in a directory publishes whatever that directory holds when it runs, within the approval's lifetime |

Staging different content after a commit approval needs a new approval.

A blocked merge commit leaves the merge staged, and git refuses a second
`git merge` until it is concluded. After approving the `git-merge-commit`
request, run `git merge --abort` and then the identical `git merge` again.
Concluding with `git commit` (or `git merge --continue`) instead runs the
`pre-commit` hook, which opens a separate `git-commit` request that also needs
an approval.

For lane 2 the agent sees, for example:

```text
`npm install left-pad` is lane 2 and needs one cross-family consult on record first. Write the question and its context to a brief file, then run: agentsitter consult --decision sha256:3d2f... --seat architecture --brief-file <file> and retry once you have weighed the verdict.
```

### Lines that only read

The rules match text, so words such as `npm publish` in a search, or the path of a
protected file in a listing, would match as well. They are not asked about a command
line that can only read. That is decided by an allowlist and for the whole line: every
command on it must be known to only read (`ls`, `cat`, `grep`, `find` without actions,
`sed -n '1,20p'`, `Get-Content`, reading git commands, ...) and named by one plain word.
What may stand outside quotes is an allowlist too, because a POSIX shell and PowerShell
have to read the line the same way: no redirection to a file (`/dev/null` is fine), no
`$` or backtick outside single quotes, no brackets, parentheses or braces. One command
that is not known, and the rules apply to the whole line as before.
`agentsitter classify -- <command>` and `agentsitter check -- <command>` are questions
about a command and are treated the same way.

These hold for reading too:

- the config and state folders, the allowed-signers file and the signing key: names may
  be listed (`ls`, `Get-ChildItem`, not `find`), content may not be read;
- your own `rules.extra`, and paths you added to `protected_paths`;
- while autonomous feature-branch git is on, git's own state files.

A blocked command names the rules that matched, so that the part that needs the
approval can be told from the rest.

## Autonomous feature-branch git (opt-in)

By default every commit and push is lane 3. If you want an agent to commit and
push its own feature branches without waiting on you, turn on the `git` section
of the config. It is off for everyone until you do:

```json
{
  "git": {
    "autonomous_feature_branch": true,
    "protected_branches": ["main", "master"],
    "allowed_remotes": ["origin"],
    "max_file_bytes": 5242880,
    "autonomous_repositories": []
  }
}
```

Only the installed `pre-commit` and `pre-push` hooks ever act on this. The
shell rules keep guarding what the hooks cannot see, so an amend, `--no-verify` or `-n`, an option before
the subcommand (`-C`, `-c`, `--git-dir`, ...), a changed directory or an
environment assignment still makes the command itself lane 3. A rebase is never
waived, and a merge commit only in [owner mode](#owner-mode-for-listed-repositories). The waiver only replaces the signed approval that the
hook would otherwise ask for, and it fails closed: whenever a check cannot be
settled, or git errors or times out, the hook falls back to the normal signed
approval and says why on stderr and in the audit ledger (`audit.jsonl` in the
state directory).

A commit needs no approval only when all of these hold:

- `HEAD` is a branch (`refs/heads/...`), not a detached commit;
- no merge is being concluded (`MERGE_HEAD` is absent), except in owner mode;
- the branch is not protected.

A push needs no approval only when every ref update in it meets all of these:

- the remote is named in `allowed_remotes` and is a configured remote of the
  repository. A URL, a path or any other remote is never allowed;
- the target is a branch (`refs/heads/...`). Tags and every other ref need an
  approval, so `--tags` and `--mirror` do;
- the target branch is not protected;
- the local side is not empty, so deleting a remote branch needs an approval;
- if the remote branch exists, the push is a strict fast-forward. `--force`,
  `--force-with-lease` and a `+` refspec that rewrite history need an approval;
- the pushed commits pass the scan below.

"Protected" means any entry of `protected_branches` and the default branch that
`origin/HEAD` names (for each allowed remote). Branches are compared as full
refs and ignoring case, so `Main` is `main`, and an entry may use shell-style
wildcards (`release/*`). Run `git remote set-head origin -a` once so that a
default branch such as `trunk` is picked up; `agentsitter status` tells you when
it is not set.

The scan runs on every push, with this setting on or off, before anything can let
the push through. If it cannot run, the push is refused (exit 23) and no approval
request is opened. It reads the commits the push would publish, not the work tree
and not only the tip: everything not already reachable from a commit the
destination holds now, on any of its branches. The hook asks the destination itself (`git ls-remote` on
the URL git is pushing to), because local remote-tracking refs can be stale or
belong to another URL; if it cannot ask, the push is refused. It uses only the Python standard library. In every file a commit adds or
changes (a merge is judged by what differs from all its parents), it looks for:

- a blob larger than `max_file_bytes`;
- sensitive file names: `.env` and `.env.*` (but not `.example`, `.sample`,
  `.template` or `.dist`), `*.pem`, `*.key`, `id_rsa`, `id_ed25519`, `id_ecdsa`,
  `id_dsa`, `allowed_signers` and `master_token.json`;
- private key headers, GitHub, AWS, OpenAI, Anthropic, Google, Stripe (live),
  Slack and npm token formats, and a long high-entropy value assigned to a name
  such as `secret`, `token`, `password` or `api_key`.

For the generic high-entropy check only, a push discounts an exact line
already present in the same regular file in its single parent. Extra copies,
changed lines, new paths and recognized credential formats still count.
Every commit in the push is checked, so removing a new value later still
leaves a finding. Supervised reviews retain the full-file check.

A finding names the kind, the path and a short commit id. It never repeats the
matched text. This is a tripwire for accidents, not a secret manager: a
determined agent can encode a secret past a pattern, and commit messages are not
scanned. Outside owner mode an approver can still sign the push if a finding is a
false positive: the findings are part of what is signed, and `agentsitter approve`
shows them. In owner mode nothing carries a finding through.

The checks trust the repository's own state, and git has too many ways to change
that state for a list of dangerous commands ever to be complete. So while the
setting is on (and only then), the shell rules for git work the other way round:
a git command line is routine only when it has one of these forms, and anything
else is lane 3.

| Kind | Allowed forms |
|---|---|
| Reading | `status`, `diff`, `log`, `show`, `blame`, `grep`, `rev-parse`, `ls-files`, `cat-file` and other read-only commands, without options that run a program or write a file (`--output`, `-O`, `--ext-diff`, `--textconv`) |
| Local files and index | `add`, `rm`, `mv`, `restore`, `format-patch` (not `apply`, which can write into `.git` with `--unsafe-paths`), `stash` (`push`, `list`, `show`, `apply`, `pop`), `clean -n`, and `reset` that only unstages (`git reset`, `git reset HEAD [paths]`, `git reset -- paths`) |
| Branches | `branch` to list or to create a new branch, `checkout <branch>`, `checkout -b <new>`, `checkout -- <paths>`, `switch <branch>`, `switch -c <new>` |
| Remotes and config | `fetch` without a refspec that writes a ref (not `pull`, which can fast-forward a protected local branch), `remote`, `remote -v`, `remote show`, `remote get-url`, reading `config`, and setting `user.name` or `user.email` |
| Elsewhere | `git -C <path>` before one of the reading forms above or `fetch`, and `git --version` |
| Commit | `commit` with `-m`, `-F`, `-a`, `-q`, `-v`, `-s`, `--allow-empty` and paths, left to the `pre-commit` hook. No `--amend`, `-n`, `--no-verify`, `-C` or `-c` |
| Push | `push [-q] [-u] <allowed remote> <branch or src:dst>...`, left to the `pre-push` hook. No `+`, `--force`, `--tags`, `--all`, `--mirror`, `-o`, `--recurse-submodules` or `--exec` |

These are lane 3 as well, because they hide what git will really run:

- an option before the subcommand other than `--no-pager` and a reading `-C` (`-c`,
  `--git-dir`, ...);
- a line that a shell rewrites before git sees it: `$`, a backtick, `{a,b}`, a
  backslash before a space, a quote or another backslash, and a wildcard in an
  option word. A commit message with a `$` in it therefore needs an approval;
- a wildcard that the shell could expand into an option (`git commit -m x *`
  beside a file named `-n`): an unquoted `*`, `?` or `[` at the start of a word
  or after a leading `-`. A `--` does not end this check, because it can be an
  option's value (`git commit -m -- ?n`), so `git add -- *` needs an approval too;
- git run through another program (`bash -c`, `xargs`, `env`), except `rtk proxy` and
  `env -u GITHUB_TOKEN -u GH_TOKEN` before a reading form or `fetch`, and programs
  that only print text, such as `echo` and `grep`;
- other commands that name, change into or write the git directory's state:
  `.git/HEAD`, `.git/MERGE_HEAD`, `.git/refs`, `.git/reftable`,
  `.git/packed-refs`, `.git/config` and `config.worktree`, `.git/shallow`,
  `.git/info/grafts`, `.git/objects/info`, `.git/modules`, `.git/worktrees`,
  `cd <path>/.git`, and any command other than a reader (`cat`, `ls`, ...) that
  names a path ending in `.git`, since copying or moving onto it can replace a
  linked worktree's pointer file. The agent hook blocks edits to the same files.

Git named by a path (`/usr/bin/git`, `"%ProgramFiles%\Git\cmd\git.exe"`) is judged the same way as
plain `git`. Messages and the audit ledger hide a credential in a URL
(`https://***@host`); the approval itself still binds to the exact command.

On the hook side, the checks also read the repository with replace objects and
the graft file switched off, refuse a shallow repository, and refuse a push when
`push.recurseSubmodules` or `submodule.recurse` (including a bare `recurse` line,
which git reads as true) would push submodules as well, which `pre-push` cannot
see. A merge state or any other fact the hook cannot read is a refusal.

With autonomous feature branches enabled, a new task checkout can use
`git worktree add --no-track -b docs/topic .worktrees/topic origin/main`.
The destination must be a single named directory under `.worktrees/` or
`.claude/worktrees/`. It may be a full path when that folder is in this
repository (the checkout the command runs in, or its main checkout) and the line
does not change directory first, written with forward slashes. Use a fresh, unprotected branch with `-b`. The
words may come in any order; `--no-track` and `-q` are optional. The base may be
omitted, `HEAD`, `main`, `master`, or `main` or `master` on an allowed remote.
Force, reset, removal, move and prune still need approval.

Two fixes apply with the setting off as well, because they are plain bugs: a
global option whose value holds a quote, a space or a backslash escape
(`git -c k="a b" push ...`, `git -c k=a\ b push ...`) or that older rules did not know (`--attr-source`) no longer hides the
subcommand, and `git send-pack` and `git http-push`, which publish without
running `pre-push`, are lane 3. The check that decides whether a commit or push
is left to the git hook also reads every word after the subcommand, not only
those before a `--`.

Limits to keep in mind. This is a tripwire for a cooperative agent and for
accidents, not a sandbox, as the rest of this document says. Rules match command
text, so a script, a Makefile target, another git client or a library that
rewrites the same state is not seen, nor is a git command that a script pipes
into a shell. A repository whose git directory is elsewhere
(`--separate-git-dir`) is not covered by the `.git/...` path rules. A human or a script
that passes a push option (`git push -o ...`) or `--recurse-submodules` is not
seen by `pre-push`; the allowlist keeps the agent from doing either. A shallow repository
cannot show everything a push would send, so its pushes need an approval. The
hook sees a commit only as a tree, so an amend that bypasses the harness hook is
not noticed at commit time (the push fast-forward check still catches the
rewrite). Remote names are trusted as configured. Keep the remote's real branch
protection on: it is the only control that does not depend on this machine.
`agentsitter status` warns for each of these hooks that is not installed in
the repository: without `pre-commit` no commit is waived, without
`pre-push` no push is, and in owner mode without `pre-merge-commit` no merge is.

### Owner mode for listed repositories

In a repository that is yours alone, you can also let the agent bring a feature
branch up to date and merge a reviewed pull request without a signature. List the
main checkout of each such repository:

```json
{
  "git": {
    "autonomous_feature_branch": true,
    "autonomous_repositories": ["/work/myapp"]
  }
}
```

Each entry is the absolute path of one main checkout. There is no wildcard. A linked
worktree counts as the checkout it belongs to, which git's common directory names,
wherever the worktree is. Paths are compared as they resolve, and on Windows ignoring
case and the kind of slash. If git cannot answer, or the repository is a submodule,
is bare or keeps its git directory elsewhere, it is not in owner mode. Neither is a
command that runs while one of these is set, even to nothing: `GIT_DIR`, `GIT_COMMON_DIR`,
`GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`,
`GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_NAMESPACE`, `GIT_CONFIG_COUNT` or
`GIT_CONFIG_PARAMETERS`.
`agentsitter status` says which holds. Every other repository keeps the rules above.

What changes in owner mode:

- **Merging the default branch.** `git merge origin/main` into a feature branch needs no
  signature. The hooks waive a merge commit, and a commit that concludes a merge, when
  `HEAD` is on a branch that is not protected and every merged commit is on the default
  branch of an allowed remote, as last fetched. That needs `<remote>/HEAD` to be set
  (`git remote set-head origin -a`). The command is left to the hooks only when
  `pre-merge-commit` and `pre-commit` are installed, nothing else on the line can switch
  branches, and it has a plain form: one ref with `--no-edit`, `--no-ff`, `--ff`, `-m`,
  `--message`, `-q` or `-v`, or `--abort` or `--continue` alone. On a protected branch it
  stays lane 3, because git runs no hook on a fast-forward.
- **A failed scan is final.** A push with a finding is refused (exit 23), without an
  approval request. Take the file out of the branch history, then push again.
- **A reviewed pull request.** `gh pr merge <number> --merge --match-head-commit <sha>`
  (or `--squash` or `--rebase`) needs no signature when it stands alone on its line, the
  full commit id is the local `HEAD`, and another model family approved exactly that
  commit:

  ```sh
  agentsitter consult --decision pr-merge:<sha> --seat code --brief-file <file>
  gh pr merge <number> --merge --match-head-commit <sha>
  ```

  Only a first line that says `VERDICT: APPROVE` and nothing else counts. Unlike lane 2,
  there is no fallback: a failed, timed out or rejecting review never unlocks the merge.
  The consult adds the real diff against the remote's default branch to the brief, up to
  `supervise.max_review_diff_bytes` (less for an advisor CLI that takes its prompt as an
  argument), lists every changed file and names those not shown in full. The reviewer may
  read those in the checkout, so the consult is refused while tracked files differ from
  `HEAD`. It is also refused when git gives no diff for a changed file. Any other form
  stays lane 3: `--admin`, `--delete-branch`, `--repo`, `--auto`, a URL, a branch name, a
  message option, a variable, or `GH_REPO` or `GH_HOST` in the environment.

Each waived step and each refusal is written to `audit.jsonl` with its reason.
Commits, merges and pushes on a protected branch, force pushes, rebase, amend, remote
branch deletion, tags, `gh api` writes, releases and edits to agentsitter's own files
stop for you as before.

Limits. Agentsitter does not look at CI: branch protection with required checks does
that on the server, and `--admin`, which would go around it, stays lane 3. The review is
of the diff against the default branch; a pull request with another base is not told
apart. The commit pin holds, whichever pull request the number names. A fast-forward
of a feature branch runs no hook, so its commits are first checked when they are pushed.

### Review of committed work

A commit that needed no signature is not reviewed by that. The commit hooks
note the first parent and the tree of each such commit, for all worktrees of the
repository, and `agentsitter checkpoint` (also at `Stop`) counts them in until a review
has covered them. Small commits add up.

- The change set is what differs from this: the files of `HEAD`, with every path those
  commits touched put back to what it was before the first of them. So a person's own
  commits and what a merge brought in are left out. When somebody else changed
  the same file in between, what the unsigned commits did before and after that both count.
- Of a merge that needed no signature (owner mode), what counts is the difference from the
  merge that git makes by itself: work added to it, what it leaves out, and how conflicts
  were resolved, also when one side was kept as it was. Git older than 2.38 cannot redo a
  merge, so there every difference from either side counts.
- A commit that a protected branch of an allowed remote holds is settled.
- The decision id is made of git's own ids for what each changed path was and is.
  Staging or committing the same work does not change it, so one review does for both.
  It covers the result, not a step in between that was undone.
- A verdict closes the commits once nothing is left staged, changed or untracked. Two
  failed consults let the agent finish, but close nothing: the commits count again with
  the next ones. A verdict given on one branch says nothing about a branch that does not
  hold the commit it was given at.
- Commits of a supervised run are exempt. The run has each of them reviewed.

Limits. The checkpoint looks at the branch that is checked out; work left on another
branch counts when that branch is checked out again. An amend, a rebase and a cherry-pick
make new commits that the hook has no note of. They need a signature here, and with it
the signer takes the place of the review. Only the newest 10000 commits are read.

## Autonomous continuation mode (opt-in)

By default the `Stop` hook only checks the working tree once per stop. If you
want an agent to keep working through a checklist plan (or until a time limit)
without pausing on routine clarifying questions or early stops, enable
autonomous continuation from your own terminal:

```sh
# Bound to a markdown checklist plan in the repository:
agentsitter auto on --plan docs/plan.md

# Ad-hoc mode (no plan file; --ttl in seconds is required):
agentsitter auto on --ttl 3600

# Inspect or turn off:
agentsitter auto status
agentsitter auto off
```

`agentsitter auto on` and `agentsitter auto off` are terminal-only (exit 22 if
run inside an agent session or without a TTY). The `governance-auto` rule also
blocks agents from invoking `agentsitter auto` mutations in shell commands
without opening an approval request, while leaving `agentsitter auto status`
(and `--json`) lane 1 so the agent can check status.

How it works:

- **Session binding:** the first `PreToolUse` or `Stop` hook event after
  `agentsitter auto on` binds `auto.json` to that `session_id`. Once bound,
  other, empty, missing or non-string `session_id` payloads see autonomous mode
  as off.
- **Question tools:** when `auto.block_ask_user` is true (unless overridden by
  `--allow-ask-user`), `PreToolUse` blocks `AskUserQuestion` (and any tool in
  `auto.question_tools`) with exit 2 and records only the tool name and input
  SHA-256 in the audit ledger, never raw question text. Keep your harness
  `PreToolUse` matcher synchronized with `auto.question_tools` (see
  `examples/agent-hook-settings.json`).
- **Bound plan mode (`--plan`):** parses markdown checklists (`- [ ]`, `* [ ]`,
  `+ [ ]`, `1. [ ]`) outside fenced code blocks (`` ``` `` and `~~~`). At
  `Stop`, unchecked tasks nudge the agent back to work (exit 2), report any
  missing or altered initial tasks, and allow stopping only once all unblocked
  tasks are checked off (or tagged with a verified `BLOCKED_LANE_3(<id>)`) and
  the checkpoint passes. If commits were made after `auto on`, the final
  checkpoint also checks the cumulative diff against `start_head`.
- **Verified `BLOCKED_LANE_3(<id>)` blockers:** when an agent hits a real Lane 3
  gate, it can finish remaining unblocked tasks and tag the blocked task with
  `BLOCKED_LANE_3(<request_id>)`. The `Stop` hook accepts the tag only when
  `<request_id>` was genuinely opened during the active `auto` run
  (`requested_at >= enabled_at`, recorded in `opened_requests`), is still
  unapproved and unspent, and is not reused across multiple tasks. Fake, stale,
  unrecorded, approved, spent or duplicate tags are treated as unblocked.
- **Ad-hoc mode (no `--plan`):** requires an explicit `--ttl`. `Stop` runs the
  checkpoint (blocking if a consult or budget-exhausted report is needed) and
  keeps `auto` active until TTL expiry or `agentsitter auto off`.
- **Circuit breakers and safe degradation:** `auto` disables itself on TTL
  expiry, `max_nudges`, `max_stalled_nudges`, `max_question_blocks`, a repeated
  `BUDGET_EXHAUSTED` checkpoint (`budget_blocked` persists after the first
  block until an ad-hoc checkpoint passes), or corrupt `auto.json`. The stalled
  count rises on each stop where the workspace, plan, consult-count and blocker
  fingerprint is unchanged, or where the fingerprint or the checkpoint cannot be
  computed; in ad-hoc mode a passing checkpoint resets it. A failed checkpoint
  (`CheckpointError`) therefore nudges the agent first (exit 2). If it brings the
  count to `max_stalled_nudges`, it disables `auto` directly. When `max_nudges` or
  an unchanged or failed fingerprint trips the breaker instead, and `HEAD` has
  moved since `start_head`, one last cumulative checkpoint runs before the
  release. It can block once; if it fails with an error, `auto` is released
  without another nudge. An `activation_id` generation guard prevents stale hook
  snapshots from resurrecting a disabled run.
- **Git worktrees:** state is keyed by `project_root` (each repository or git
  worktree's toplevel path). A linked worktree (for example under `.worktrees/`)
  has its own `auto.json` separate from the main checkout, so run
  `agentsitter auto on|off|status` from inside the target worktree.

## Supervised runs (opt-in)

`agentsitter supervise` works through a list of tasks without you, for example
overnight. A Python process that you start in your own terminal gives each task
to a fresh builder session, commits the result, checks it, has another model
family review it, and only then accepts it. In the morning `agentsitter report`
shows what is done, what was decided and what waits for you. No model decides
whether a task counts as done.

**No real overnight run is on record yet.** The tests use real git, the real
hooks and stub advisors, and never call a model. Begin with a dry run and one
small task in a repository you can throw away.

Write the tasks in a JSON file (see `examples/tasks.example.json`). Each has an
`id`, a `title`, a `prompt`, optional `depends_on`, and `verify`: the commands
that must pass, which must all be lane 1. Then:

```sh
agentsitter supervise --manifest tasks.json --builder claude --dry-run
agentsitter supervise --manifest tasks.json --builder claude
agentsitter report
```

What must hold before a run starts:

- `git.autonomous_feature_branch` is on, and all four git hooks are installed
  and current;
- the builder's user settings call `agentsitter hook agent` for shell commands
  and edits. This is checked for Claude Code (`settings.json`) and Codex
  (`hooks.json`). For any other CLI, or a hook you wired in elsewhere, set
  `supervise.builders.<family>.harness_hooks` to `true`; the preview then says
  that nobody checked it;
- the advisor CLI for each seat the tasks use is there, and is of another family;
- the new branch is not protected and does not exist, and the worktree folder
  does not overlap the repository, the state, the config or this package.

The preview shows the builder's command line, the limits and every verify
command exactly. Nothing is created before you answer `y`.

What happens to each task:

1. The builder works in a linked git worktree of its own, on the run's branch
   (`agentsitter/run-<run id>`). Its prompt is given on stdin or as a file, never
   on the command line, and no shell is involved.
2. If any other ref, any worktree, the git config or a git hook has changed, the
   task goes to `needs_review` and the run halts.
3. All changes become one commit on the last accepted commit, made through the
   `pre-commit` hook. It is scanned for secrets and large files.
4. The verify commands run on exactly that commit. One that changes a tracked
   file counts as failed.
5. An advisor of another family gets the whole diff. A diff over
   `max_review_diff_bytes`, or one with binary content, is not sent: the task goes
   to `needs_review`. Only a first line that says `VERDICT: APPROVE` and nothing
   else accepts the task.
6. A failed check or `CHANGES_REQUESTED` starts another attempt, up to
   `max_retries`. Everything else ends the task without accepting it.

Work that is not accepted is kept as a commit under
`refs/agentsitter/parked/<run id>/` and as a patch in the run's folder, and the
branch goes back to the last accepted commit. Files that git ignores are in
neither. They stay in the worktree until you clean up, or move to
`artifacts/leftover.<n>` in the run's folder when only the rejected work ignored
them. A file that the builder staged, or committed itself, and then deleted from
the worktree is in a further commit under the same refs, which the task's reason
names. Such a task is never offered for approval: approving would bring back the
files of the worktree only.

**Lane 3.** When the builder asks for something that needs your approval, the
task waits and independent tasks go on. The report prints the exact
`agentsitter approve --cwd <worktree> <id>` for it. Approve, then run
`agentsitter supervise --resume <run id>` before the approval expires (15
minutes by default). A blocked commit is bound to its parent, so when the branch
has moved since, the run opens a new request and the report shows that one.
Protected edits, pushes and secret findings cannot be resumed by an approval.

**Stopping.** Ctrl+C ends the run in order: the work in progress is parked and
its task is ready again. After a crash or a power cut, `--resume` does the same.
A task that was stopped after an approved command had started goes to
`needs_review` instead, since only you can tell how far the command got.
A crash while the branch and the worktree are being made can be resumed too, also
with a branch name of your own (`--branch`). The run knows that branch by the one
entry it wrote into the branch's reflog, so a branch of that name that somebody
else made is never taken over. If a lock file of that branch is left, the resume
names it and stops: delete it when no git is running, then resume.
A review that was on its way when the run ended is never taken over; the task is
built and reviewed again. `--retry <task id>` tries a failed task again. It
cannot go past the retry limit, because the report would not accept such an
attempt.

**Where things are.** The record is in
`<state directory>/<key of the main worktree>/supervise/<run id>/`: `run.json`,
the locked manifest, `report.md`, and the folders `logs`, `prompts` and
`artifacts`. `agentsitter supervise --cleanup <run id>` removes the worktree and
keeps all of that, the branch and the parked work. Files that git ignores go with
the worktree. Only one run of a repository can be active.

Leave the repository alone while a run lasts. A commit, a fetch or a new branch
of yours in any of its worktrees looks like tampering and halts the run.

## Command reference

| Command | What it does |
|---|---|
| `agentsitter consult --decision ID --seat SEAT --brief-file FILE [--advisor FAMILY] [--cwd DIR]` | Run one consult. The advisors in `advisor_order` are asked in turn until one gives a verdict. The seat (`architecture`, `ux`, `code`, `tiebreak`) says what kind of question it is and can have an advisor of its own in the config. `--advisor` asks one family only, never the builder's own. The advisor starts at the top of the checkout that holds `--cwd` (default: the current directory) and may read it; outside a repository that is the directory itself. A reply with a `VERDICT:` line is put on record. |
| `agentsitter classify -- CMD...` | Print the lane of a command and the rules it matched. Changes nothing. |
| `agentsitter check [--json] -- CMD...` | Say whether a command may run now and what to do if not. Opens an approval request for lane 3. Does not use up an approval. |
| `agentsitter run -- CMD...` | Run the command with bash only if its lane allows it now. Uses up the approval it relies on, after checking that bash starts, so a broken bash path does not cost an approval. Exits with the command's own code when it runs. One argument after `--` is a shell command line, taken as written (`agentsitter run -- "make build && make test"`). Several arguments are separate words and stay separate, except a bare operator such as `&&`. The same holds for `classify` and `check`. |
| `agentsitter checkpoint [--json]` | Check the change set of the current repository: what is not committed, untracked files included, and every commit that went through without a signature and that no review has covered. Lane 2 when it is large or touches sensitive paths. |
| `agentsitter requests [--json] [--cwd DIR]` | List pending approval requests of this project, or of the worktree `--cwd` names. |
| `agentsitter approve REQUEST_ID [--key PATH] [--cwd DIR]` | Approver only. Show the request and sign it after a `y`. The key defaults to `approver.signing_key`. A request of another worktree is found only when `--cwd` names that worktree. |
| `agentsitter supervise --manifest PATH [--builder FAMILY] [--branch NAME] [--base REF] [--max-hours H] [--max-consults N] [--worktree-root PATH] [--dry-run] [--yes]` | Approver only. Check everything, show the plan, and run the tasks. See [Supervised runs](#supervised-runs-opt-in). |
| `agentsitter supervise --resume RUN_ID [--retry TASK_ID] [--max-hours H] [--max-consults N] [--yes]` | Approver only. Go on with a run that has ended. `--max-consults` counts the consults of the whole run, the earlier ones included. |
| `agentsitter supervise --cleanup RUN_ID` | Approver only. Remove the run's worktree, unless it holds changes that are not committed. |
| `agentsitter report [RUN_ID] [--format markdown\|json] [--out PATH]` | Show what a run did, by default the latest. Reads only, and lane 1. |
| `agentsitter budget reset` | Reset the consult budget window. This is itself lane 3 and needs an approval. |
| `agentsitter install-hooks [--repo DIR] [--force]` | Install the `pre-commit`, `pre-merge-commit`, `pre-push` and `pre-rebase` hooks. |
| `agentsitter auto on [--plan FILE] [--ttl SEC] [--max-nudges N] [--max-stalled N] [--max-question-blocks N] [--allow-ask-user]` | Approver only. Enable bounded autonomous continuation for the current project/worktree. `--ttl` is required when `--plan` is omitted. |
| `agentsitter auto off` | Approver only. Disable autonomous continuation for the current project/worktree. |
| `agentsitter auto status [--json]` | Show autonomous continuation state, mode, session binding, counters and remaining TTL. Lane 1 (safe in agent sessions). |
| `agentsitter status` | Show the builder family, consults used, installed hooks, autonomous feature-branch git and continuation status, the trust anchor and pending requests. |
| `agentsitter hook agent` | Entry point for the agent harness. Reads the hook JSON on stdin. Any internal error blocks the tool call. |
| `agentsitter hook git NAME ...` | Entry point for the installed git hooks. |

When the agent hook is active, a plain `git commit`, `git push` or
`git rebase` is left to the installed git hook, which binds the approval to
the exact content. This deferral applies only when all of these hold:

- every command on the line is git itself (`git add -A && git commit` is
  fine), not a string handed to `bash -c`, `eval` or `ssh`, and not behind a
  wrapper other than `time` or `rtk`. Anything else on the line can change
  what `git` means, for example a shell function of that name;
- the commit is not an amend and carries no `--no-verify` or `-n`, in any
  spelling git accepts;
- no option comes before the subcommand (`-C`, `-c`, `--git-dir`,
  `--work-tree`, `--config-env` and the rest);
- the command line changes no directory and sets or removes no variable at
  all. The hook finds its config, trust anchor and state through `HOME`, and
  its tools through `PATH`, so `HOME=... git commit` is not left to the hook;
- a rebase carries no option;
- the hook git would run is exactly the one this installation writes.

Otherwise the command itself needs an approval, and the git hook asks for its
own on top.

Inside a session governed by the harness hook, do not wrap commands in
`agentsitter run --`. A wrapped lane 3 command is blocked with an instruction
to run it directly, and no request is opened for the wrapped form.

## Exit codes

Codes from `agentsitter` commands (`agentsitter/codes.py`):

| Code | Meaning |
|---|---|
| 0 | Done; the command may proceed |
| 2 | Bad arguments, unusable config or a missing tool |
| 4 | Called from inside an advisor; consults do not nest |
| 10 | Lane 2: a consult must be on record first |
| 11 | The advisor failed or gave no verdict |
| 12 | A consult budget cap was hit; the approver can reset it, and with `budget.window_seconds` the window cap also empties by itself |
| 13 | The advisor is the builder's own model family |
| 14 | The builder's model family cannot be established |
| 20 | Lane 3: a signed human approval is required |
| 21 | The approval on file is not valid (expired, badly signed, or for another action) |
| 22 | The `approve`, `auto on`/`off` or `supervise` command refused (agent session, non-TTY, or not confirmed) |
| 23 | A push was refused by the secret and size scan, or could not be scanned; no approval request was opened |
| 30 | A supervised run ended, and not every task is done |

The agent-harness hook itself exits 0 (allow) or 2 (block). A git hook exits
with the agentsitter code, and git reports the hook as failed.

Codes from the advisor wrappers, when you run them directly. `agentsitter
consult` reports any wrapper failure as 11 and shows the wrapper's stderr.

| Code | Meaning |
|---|---|
| 1 | Codex wrapper only: the run failed or the answer was empty |
| 2 | Usage error or an invalid tunable; the wrapper refused to run |
| 3 | The CLI exited 0 but printed no answer; treated as no review |
| 4 | Recursive advisor call blocked (`ADVISOR_DEPTH` is 1 or more) |
| 5 | Grok wrapper only: no Grok login, or it expires before the timeout ends and could not be renewed |
| 6 | The builder family is unknown (`AGENTSITTER_HOST_FAMILY` unset or not recognised) |
| 7 | The builder is the advisor's own family; a same-family consult is blocked |
| 124 | Timed out; no review was produced |

## Configuration reference

The config is one JSON file, `~/.config/agentsitter/config.json` (or the
path in `AGENTSITTER_CONFIG`), deep-merged over the built-in defaults. There is
deliberately no per-repository config file, because the agent edits the
working tree all day. Unknown top-level keys are an error.

| Key | Default | Meaning |
|---|---|---|
| `approver.name` | `"the approver"` | A display label. The code does not currently use it. |
| `approver.identity` | `"approver"` | The principal checked in the allowed-signers file. |
| `approver.allowed_signers` | `null` | Path to the allowed-signers file (the trust anchor). `null` means `~/.config/agentsitter/allowed_signers`. |
| `approver.signing_key` | `null` | Default private key for `agentsitter approve`. |
| `approval.namespace` | `"agentsitter"` | The `ssh-keygen -Y` namespace. Must match `namespaces=` in the allowed-signers line. |
| `approval.ttl_seconds` | `900` | How long a signed approval stays valid. |
| `host_family` | `null` | The builder family when `AGENTSITTER_HOST_FAMILY` is not set. |
| `mode` | `"governed"` | `"advisor-only"` removes signature requests, see [Advisor-only mode](#advisor-only-mode). Accepted only in the standard user config. |
| `family_markers` | `{"CLAUDECODE": "claude", "GEMINI_CLI": "gemini", "CODEX_THREAD_ID": "codex", "ANTIGRAVITY_CONVERSATION_ID": "gemini"}` | Environment variables that identify the running family. A declared family that contradicts a marker fails closed. |
| `budget.per_decision` | `2` | Consult attempts allowed per decision (one pass down `advisor_order` is one attempt), until the approver resets the budget. |
| `budget.per_window` | `6` | Consults allowed until the approver resets the budget, or within `budget.window_seconds`. |
| `budget.window_seconds` | `null` | With a whole number from 1 to 31536000 (a year) the window rolls: a consult counts against `budget.per_window` only for that many seconds (`86400` is one day). Attempts at one decision do not roll: waiting gives no new ones, only a reset does. |
| `advisors.<family>.model` | `null` | Model passed to that advisor's CLI. `null` uses the CLI's default, except that the Gemini wrapper requires a `gemini-*` model. |
| `advisors.<family>.timeout` | 180, 360, 600, 900 | Seconds for claude, gemini, codex and grok. |
| `advisor_order` | `["grok", "gemini", "claude", "codex"]` | Who is asked, in turn, for every builder and seat. The builder's own family is skipped. A supervised run asks only the first. |
| `seats.<builder>.<seat>.advisor` | unset | One family for this seat instead of the order. Routing a builder to its own family is an error. |
| `seats.<builder>.<seat>.model`, `.timeout` | unset | Optional per-seat overrides of the advisor's model and timeout. |
| `scratch_dirs` | `scratch`, `tmp`, `build`, `dist`, `node_modules`, ... | Directory names whose contents are disposable anywhere below the project root. |
| `scratch_roots` | the system temp directory | Absolute directories whose contents are disposable. |
| `changeset.max_files` | `8` | A finished change set with more files is lane 2. |
| `changeset.max_lines` | `300` | A finished change set with more changed lines is lane 2. |
| `changeset.sensitive_paths` | migrations, schema, CI workflows, Docker, Terraform, auth and payments code, dependency manifests | Regular expressions; a change set touching a match is lane 2. |
| `rules.extra` | `[]` | Your own rules. Each needs an `id`, a `lane` of 2 or 3 and a regular expression `pattern`. Optional: `unless` (a pattern that cancels the match), `category`, and `seat` for lane 2. |
| `rules.disable` | `[]` | Rule ids to turn off, including built-in ones and `delete-outside-scratch`, `protected-path` and `governance-code`. |
| `protected_paths` | Claude Code's `.claude/settings.json` and `.claude/settings.local.json` and Codex's `.codex/hooks.json` and `.codex/config.toml` | Regular expressions, matched against paths with forward slashes. A match is lane 3 to edit or to name in a shell command. Include your own hook and configuration paths when overriding this list. The config, the trust anchor, the state directory, git hooks and this package's own files are always protected. |
| `git.autonomous_feature_branch` | `false` | Opt in to commits and non-force pushes of feature branches without a signed approval. See [Autonomous feature-branch git](#autonomous-feature-branch-git-opt-in). |
| `git.protected_branches` | `["main", "master"]` | Branches that always need an approval. Compared as full refs, ignoring case; wildcards allowed. The default branch named by `origin/HEAD` is protected as well. Must not be empty. |
| `git.allowed_remotes` | `["origin"]` | Remote names a feature branch may be pushed to without an approval. Plain names only, never URLs. Must not be empty. |
| `git.max_file_bytes` | `5242880` | A pushed file larger than this is a scan finding: the push needs an approval, and in owner mode it is refused. A positive integer. |
| `git.autonomous_repositories` | `[]` | Absolute paths of main checkouts in owner mode. Acts only while `git.autonomous_feature_branch` is on. See [Owner mode](#owner-mode-for-listed-repositories). |
| `auto.max_nudges` | `10` | Maximum `Stop` nudges per activation (1..100). |
| `auto.max_stalled_nudges` | `2` | The stall breaker trips when this many consecutive stops show an unchanged fingerprint, or a fingerprint or checkpoint error (1..20). A passing ad-hoc checkpoint resets the count. |
| `auto.max_question_blocks` | `5` | Maximum blocked `question_tools` calls before disabling `auto` (1..50). |
| `auto.default_ttl_seconds` | `28800` | Default activation lifetime in seconds when `--plan` is given and `--ttl` is omitted (1..`max_ttl_seconds`). |
| `auto.max_ttl_seconds` | `604800` | Upper bound on activation lifetime in seconds (1..604800, 7 days). |
| `auto.block_ask_user` | `true` | Block `question_tools` during an active run unless `--allow-ask-user` is passed. |
| `auto.question_tools` | `["AskUserQuestion"]` | Tool names intercepted by `PreToolUse` during `auto` (non-empty strings; cannot overlap shell or edit tools). Keep the harness `PreToolUse` matcher in sync. |
| `auto.plan_must_be_in_repo` | `true` | Require `--plan` files to reside inside the repository root without symbolic links or reparse points. |
| `auto.hook_timeout_seconds` | `15` | Shared deadline in seconds for fingerprint and checkpoint work inside `Stop` (1..60). |
| `supervise.builder` | `null` | The family that builds when `--builder` is not given. |
| `supervise.max_hours` | `4.0` | Time budget of one launch or resume (above 0, at most 24). |
| `supervise.max_consults` | `20` | Cap on all consults of a run (1..100). It replaces `budget.per_window` for the run's own reviews and does not reset anything. |
| `supervise.max_retries` | `2` | Further attempts a task may have (0..5). A task can ask for fewer. |
| `supervise.max_infra_failures` | `3` | The run stops when this many builder sessions in a row fail without a change, or this many reviews in a row give no verdict (1..10). |
| `supervise.backoff_base_seconds`, `.backoff_cap_seconds` | `30`, `300` | The wait after such a failure doubles from the first to the second (1..600, and up to 3600). |
| `supervise.task_timeout_seconds` | `1800` | Longest builder session (30..14400). |
| `supervise.verify_timeout_seconds` | `300` | Longest verify command, unless the manifest sets its own (5..3600). |
| `supervise.min_task_headroom_seconds` | `120` | No task starts with less time than this left (0..3600). |
| `supervise.max_review_diff_bytes` | `65536` | A larger diff is not reviewed; its task goes to `needs_review` (4096..524288). |
| `supervise.worktree_root` | `null` | Folder for run worktrees. `null` means `~/.local/share/agentsitter/worktrees`. |
| `supervise.builders.<family>` | claude and codex | How to start a builder: `command` (a list of words, never a shell line), `prompt_mode` (`stdin`, or `file_arg` for a file path as the last argument) and `harness_hooks`. |
| `bash` | `null` | Path to a POSIX bash for the wrappers when `AGENTSITTER_BASH` is not set. |

Environment variables are listed in `.env.example`.

## What the advisor wrappers lock down

Each wrapper in `agentsitter/advisors/` runs its CLI non-interactively
and read-only, and all of them:

- refuse to run inside another advisor (`ADVISOR_DEPTH`), so consults never nest;
- refuse when the builder family is unknown or is the advisor's own family;
- close stdin, enforce a wall-clock timeout, and treat empty output as a failure, never as a clean review.

Per CLI:

- Claude: `--permission-mode plan`, `--restricted`, `--no-session-persistence`, `--strict-mcp-config`.
- Gemini: `--sandbox --mode plan`, and an explicit `gemini-*` model is required, because the host CLI can serve other model families.
- Codex: `--sandbox read-only`, an ephemeral run, the user config ignored (which keeps configured MCP servers and plugins out), web search off, and connectors, plugins, browser, computer-use and image tools disabled by name.
- Grok: only the `read_file`, `grep` and `list_dir` tools, `--sandbox strict`, no subagents, no web search, MCP tools denied, and a check that the login will not expire mid-call. A login that would is first renewed by the CLI itself: `grok models` runs once outside the sandbox, without the prompt, in an empty directory.

## What this does and does not enforce

Read this before you rely on it.

- It is a tripwire, not a sandbox. The agent runs with your own user
  permissions. Agentsitter stops the commands it recognises at the
  points where it is wired in. It cannot stop a process that goes around it.
  Without the harness hook, `agentsitter run` and `agentsitter check` are
  opt-in: only the git hooks act on an agent that never calls them.
- The signing key must be passphrase-protected or hardware-backed. Reading
  files is not gated. An unencrypted private key that the agent can read lets
  the agent sign its own approvals.
- Git hooks can be skipped. `--no-verify` skips them, and the agent hook
  treats it as lane 3, but an agent running without the harness hook can use
  it freely. Protect important branches on the server as well.
- Classification is pattern matching on command text. It can be evaded by
  indirection, for example a script or a Makefile target that runs the gated
  command. Add `rules.extra` entries for the indirections you know about.
  Known gaps in what the built-in rules catch: `git rm` without `--force` is
  routine (git can restore the file), a glob that reaches outside scratch
  space through a symbolic link is judged by its fixed prefix, an HTTP
  client that posts without being told to (HTTPie with request items) is
  missed, a write to this machine is waived even when a second destination
  is written without `http://` or the request is steered elsewhere with
  `--connect-to`, and a shell redirection into a link that points at a
  protected file is judged by the link's own name. Two independent reviews
  each found further spellings the rules missed; expect more.
- The Python interpreter and its standard library are not protected. They
  are ordinary files the agent can write when they sit in your home
  directory or in a virtual environment, and the hooks run them.
- Lane 2 is advice, not a gate. The agent writes the brief, so it shapes the
  verdict; two failed attempts let it proceed on its own judgment; and the
  budget is counted after each consult, so concurrent consults can overrun it.
  Nothing binds the advisor's answer to the decision beyond the id the agent
  passes.
- A commit approval can be raced. The hook reads the staged tree, checks the
  approval, and git then builds the commit from the index. A second process
  that restages between those two moments changes what is committed.
- The harness hook protects this package's own files and the harness settings
  named in `protected_paths`. If you install with `pip install -e .` and then
  govern work on that same checkout, every edit to the package needs an
  approval; install a separate copy to govern its own development.
- A consult for an architectural or product fork that no rule detects still
  depends on the agent deciding to ask.
- Config and state live in your home directory (`~/.config/agentsitter`
  and `~/.local/state/agentsitter`). The harness hook gates the agent's
  edits and commands that touch them, but an agent without the harness hook
  could alter them.
- Autonomous continuation (`agentsitter auto`) is also a cooperative-agent
  tripwire, not a confinement boundary:
  - Question blocking only fires for tools included in both
    `auto.question_tools` and your harness `PreToolUse` matcher.
  - With `auto.plan_must_be_in_repo: true`, the agent can edit the plan file
    itself and check off (`- [x]`) or rewrite tasks; initial task hashes detect
    missing or altered tasks as a warning, not a proof of completion.
  - `BLOCKED_LANE_3(<id>)` proves that an unapproved request was genuinely
    opened during the current activation, not that the task text accurately
    describes that request.
  - `auto on`/`off` is heuristically human-only (TTY + session marker check +
    `governance-auto` shell rule, not cryptographically signed); its impact is
    limited to nudges and question blocking and never waives Lane 2 or Lane 3.
  - `session_id` isolation trusts the `session_id` supplied by the harness on
    hook payloads; the first hook event in a project binds `session_id`
    (including parallel or advisor sessions, failing safe to `auto` off for other
    sessions).
  - `git_hook` requests do not carry `session_id`, so a Lane 3 request opened by
    a git hook is recorded in `opened_requests` without session filtering.
  - The `auto` circuit breakers (`max_nudges`, `max_stalled_nudges`,
    `max_question_blocks`, TTL, corrupt `auto.json`) disable `auto`. A single
    `CheckpointError` does not, unless it brings the stalled count to
    `max_stalled_nudges` (default 2) or happens in the last checkpoint before a
    release; otherwise it only nudges. Once `auto` is disabled, `Stop` falls back
    to the normal checkpoint when `stop_hook_active` is false (and allows stopping
    when `stop_hook_active` is true so a session cannot be trapped in a loop).
  - State is keyed per `project_root` (including each linked git worktree), so
    an activation in the main checkout does not govern a worktree or vice versa.
- A supervised run (`agentsitter supervise`) is held together by the same
  tripwires:
  - The builder and the verify commands run with your permissions. The run
    notices a changed ref, worktree, git config or hook after the fact and halts;
    it does not prevent the change or undo it. An edit to a file of another
    checkout is not noticed by the run, only by the agent hook if that applies.
  - Verify commands run code the builder wrote. Files that git ignores stay in
    the worktree, so a check can pass because of one, also one that an earlier
    task left.
  - The reviewer is a model. It gets the whole diff, but the Gemini wrapper hands
    a brief over 24 KB to its CLI as a file to read, and nothing proves that the
    CLI read all of it. The Claude and Grok wrappers pass the brief as an
    argument, so a diff that would not fit goes to `needs_review`.
  - An approved command that was used is known to have been allowed, not to have
    succeeded.
  - Logs, prompts, parked commits and patches can hold what a builder printed or
    wrote, a secret included. They stay on this computer. Do not push
    `refs/agentsitter/`.
  - `AGENTSITTER_SUPERVISE_RUN` is set for everything a run starts. The commands
    that belong to you refuse to run where it is set. Like the other checks of
    the session, that is a tripwire: a process can remove the variable.
- The terminal check and the real passphrase prompt in `agentsitter approve`
  cannot be exercised by the automated tests. They were checked by hand once,
  on Windows 11 with OpenSSH for Windows 9.5 in PowerShell: the prompt was
  visible, the approval was signed, the command ran once, and the next run
  was refused. No other platform has had that check.
- The advisor wrappers depend on each vendor CLI's current flags. A CLI
  release that renames or drops a flag can break a wrapper or weaken its
  lockdown.

  One live call per wrapper was made on 2026-11-19 on Windows 11, each asking
  for a one-word reply:

  | Wrapper | CLI version | Result |
  |---|---|---|
  | `ask-claude.sh` | Claude Code 2.1.319 | Answered, exit 0 |
  | `ask-codex.sh` | codex-cli 0.162.1 | Answered, exit 0 |
  | `ask-gemini.sh` | agy 1.5.13 | Answered, exit 0 |
  | `ask-grok.sh` | grok 1.0.77 | Not exercised: the wrapper's login check stopped before the call (exit 5, login expired) |

  This shows the flags were accepted on those versions. It does not test the
  lockdown each wrapper asks the CLI for.

## Running the tests

```sh
python -m unittest discover -s tests -t .
```

To run the same tests several at once, by default one per processor:

```sh
python -m tests.parallel
```

It fails if a test that was discovered did not run, or if a worker process dies or
says nothing. It refuses a test module with a `load_tests` hook. The macOS and
Windows jobs in CI use it. The Linux jobs run the plain command.

The suite needs git, bash and `ssh-keygen`. It uses stub advisor CLIs from
`tests/stubs/`, throwaway keys and temporary repositories, and never calls a
real model.

`tests/test_clean_room.py` scans every file in the repository for absolute
machine paths, email addresses outside `example.invalid`, pinned model ids and
CR line endings. To also ban your own terms (names, hostnames) without putting
the list in the repository, supply them from outside:

```sh
AGENTSITTER_LINT_BANNED="first term,second term" python -m unittest tests.test_clean_room
AGENTSITTER_LINT_BANNED_FILE=/path/to/terms.txt python -m unittest tests.test_clean_room
```

The file holds one term per line. Matching ignores case. A file named
`.lint-banned.local` at the repository root is ignored by git and skipped by
the scan, so you can keep a local list there. The clean-room test loads that
file automatically, from this checkout or, in a linked worktree, from the
primary checkout, and it names a private term in a finding only by its number.

## Licence

MIT. See `LICENSE`.
