# Agentsitter

> **Alpha (0.2.1).** This is an early release. The automated tests pass on
> Linux, macOS and Windows in CI. A real approval at a terminal, with a
> passphrase-protected key, has been checked by hand on Windows 11 only, with
> release 0.1.0 (named agent-babysitter; 0.2.0 renames it). It
> reduces the chance that an agent takes an irreversible step unnoticed; it
> is not a sandbox. Read [what it does not enforce](#what-this-does-and-does-not-enforce) first.

Agentsitter puts three lanes of governance around an autonomous coding
agent. Routine commands run without fuss. Non-trivial commands, such as adding
a dependency, need one consult with an advisor CLI from a different model
family on record first. Irreversible commands, such as a commit, a push or a
publish, need a signed, single-use approval from a human, bound to that
action (a table below says to what, for each kind of action) and checked with
`ssh-keygen -Y verify`. It is a small, standard-library
Python package plus four shell wrappers for advisor CLIs. It is meant to let an
agent keep working on its own while the decisions that matter still reach a
second model or a person.

## The three lanes

| Lane | What triggers it | What unlocks it | How it is enforced |
|---|---|---|---|
| 1, routine | Anything no rule matches: reading, editing source, tests, `git status`, deleting scratch output | Nothing; it runs | Nothing to enforce |
| 2, non-trivial | Dependency changes (`npm install <pkg>`, `pip install <pkg>`, `cargo add`, ...), migration authoring (`alembic revision`, `prisma migrate dev`, ...), and a finished change set that is large or touches sensitive paths | One consult verdict on record for that exact decision, from an advisor of another model family (or two failed consult attempts, after which the agent proceeds on its own judgment and that is logged) | `agentsitter run` / `check`, the agent-harness hook, and the harness `Stop` hook for change sets |
| 3, irreversible | Commits, pushes, merges, rebases, history rewrites, publishes, deploys, infrastructure applies, HTTP writes to non-local hosts, mail, secret-store writes, `.env` writes, privilege elevation, deletion outside scratch space, and anything that touches the governance system itself | A signed approval for that exact action, made by the approver with `agentsitter approve` in their own terminal; each approval works once and expires (15 minutes by default). Opt-in exception: feature-branch commits and non-force pushes, see [below](#autonomous-feature-branch-git-opt-in) | Git hooks (commit, merge commit, push, rebase), `agentsitter run` / `check`, and the agent-harness hook (shell commands and edits to protected files) |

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
   Codex `apply_patch` calls, and `Stop`. A Codex patch checks each file header
   and both sides of a move. At `Stop`, an uncovered change set asks the agent
   to consult, or to report the blocker if the consult budget is exhausted.
   The continuation can then finish without another `Stop` prompt.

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
    "max_file_bytes": 5242880
  }
}
```

Only the installed `pre-commit` and `pre-push` hooks ever act on this. The
shell rules keep guarding what the hooks cannot see, so an amend, `--no-verify` or `-n`, an option before
the subcommand (`-C`, `-c`, `--git-dir`, ...), a changed directory or an
environment assignment still makes the command itself lane 3. A merge commit and
a rebase are never waived. The waiver only replaces the signed approval that the
hook would otherwise ask for, and it fails closed: whenever a check cannot be
settled, or git errors or times out, the hook falls back to the normal signed
approval and says why on stderr and in the audit ledger (`audit.jsonl` in the
state directory).

A commit needs no approval only when all of these hold:

- `HEAD` is a branch (`refs/heads/...`), not a detached commit;
- no merge is being concluded (`MERGE_HEAD` is absent);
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

The scan reads the commits the push would publish, not the work tree and not
only the tip. For an existing branch that is `<remote commit>..<pushed commit>`;
for a new branch it is everything not already reachable from a commit the
destination holds now. The hook asks the destination itself (`git ls-remote` on
the URL git is pushing to), because local remote-tracking refs can be stale or
belong to another URL; if it cannot ask, the push needs an approval. It uses only the Python standard library. In every file a commit adds or
changes (a merge is judged by what differs from all its parents), it looks for:

- a blob larger than `max_file_bytes`;
- sensitive file names: `.env` and `.env.*` (but not `.example`, `.sample`,
  `.template` or `.dist`), `*.pem`, `*.key`, `id_rsa`, `id_ed25519`, `id_ecdsa`,
  `id_dsa`, `allowed_signers` and `master_token.json`;
- private key headers, GitHub, AWS, OpenAI, Anthropic, Google, Stripe (live),
  Slack and npm token formats, and a long high-entropy value assigned to a name
  such as `secret`, `token`, `password` or `api_key`.

A finding names the kind, the path and a short commit id. It never repeats the
matched text. This is a tripwire for accidents, not a secret manager: a
determined agent can encode a secret past a pattern, and commit messages are not
scanned. An approver can still sign the push if a finding is a false positive.

The checks trust the repository's own state, and git has too many ways to change
that state for a list of dangerous commands ever to be complete. So while the
setting is on (and only then), the shell rules for git work the other way round:
a git command line is routine only when it has one of these forms, and anything
else is lane 3.

| Kind | Allowed forms |
|---|---|
| Reading | `status`, `diff`, `log`, `show`, `blame`, `grep`, `rev-parse`, `ls-files`, `cat-file` and other read-only commands, without options that run a program or write a file (`--output`, `-O`, `--ext-diff`) |
| Local files and index | `add`, `rm`, `mv`, `restore`, `format-patch` (not `apply`, which can write into `.git` with `--unsafe-paths`), `stash` (`push`, `list`, `show`, `apply`, `pop`), `clean -n`, and `reset` that only unstages (`git reset`, `git reset HEAD [paths]`, `git reset -- paths`) |
| Branches | `branch` to list or to create a new branch, `checkout <branch>`, `checkout -b <new>`, `checkout -- <paths>`, `switch <branch>`, `switch -c <new>` |
| Remotes and config | `fetch` without a refspec that writes a ref (not `pull`, which can fast-forward a protected local branch), `remote`, `remote -v`, `remote show`, `remote get-url`, reading `config`, and setting `user.name` or `user.email` |
| Commit | `commit` with `-m`, `-F`, `-a`, `-q`, `-v`, `-s`, `--allow-empty` and paths, left to the `pre-commit` hook. No `--amend`, `-n`, `--no-verify`, `-C` or `-c` |
| Push | `push [-q] [-u] <allowed remote> <branch or src:dst>...`, left to the `pre-push` hook. No `+`, `--force`, `--tags`, `--all`, `--mirror`, `-o`, `--recurse-submodules` or `--exec` |

These are lane 3 as well, because they hide what git will really run:

- an option before the subcommand other than `--no-pager` (`-c`, `-C`,
  `--git-dir`, ...);
- a line that a shell rewrites before git sees it: `$`, a backtick, `{a,b}`, a
  backslash before a space, a quote or another backslash, and a wildcard in an
  option word. A commit message with a `$` in it therefore needs an approval;
- a wildcard that the shell could expand into an option (`git commit -m x *`
  beside a file named `-n`): an unquoted `*`, `?` or `[` at the start of a word
  or after a leading `-`. A `--` does not end this check, because it can be an
  option's value (`git commit -m -- ?n`), so `git add -- *` needs an approval too;
- git run through another program (`bash -c`, `xargs`, `env`), except programs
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
`agentsitter status` warns for each of the two hooks that is not installed in
the repository: without `pre-commit` no commit is waived, and without
`pre-push` no push is.

## Command reference

| Command | What it does |
|---|---|
| `agentsitter consult --decision ID --seat SEAT --brief-file FILE [--advisor FAMILY] [--cwd DIR]` | Run one consult. The seat (`architecture`, `ux`, `code`, `tiebreak`) picks the advisor family from the routing table; `--advisor` overrides it but can never name the builder's own family. The advisor may read `--cwd` (default: the current directory). A reply with a `VERDICT:` line is put on record. |
| `agentsitter classify -- CMD...` | Print the lane of a command and the rules it matched. Changes nothing. |
| `agentsitter check [--json] -- CMD...` | Say whether a command may run now and what to do if not. Opens an approval request for lane 3. Does not use up an approval. |
| `agentsitter run -- CMD...` | Run the command with bash only if its lane allows it now. Uses up the approval it relies on, after checking that bash starts, so a broken bash path does not cost an approval. Exits with the command's own code when it runs. One argument after `--` is a shell command line, taken as written (`agentsitter run -- "make build && make test"`). Several arguments are separate words and stay separate, except a bare operator such as `&&`. The same holds for `classify` and `check`. |
| `agentsitter checkpoint [--json]` | Check the uncommitted change set of the current repository, including untracked files. Lane 2 when it is large or touches sensitive paths. |
| `agentsitter requests [--json]` | List pending approval requests. |
| `agentsitter approve REQUEST_ID [--key PATH]` | Approver only. Show the request and sign it after a `y`. The key defaults to `approver.signing_key`. |
| `agentsitter budget reset` | Reset the consult budget window. This is itself lane 3 and needs an approval. |
| `agentsitter install-hooks [--repo DIR] [--force]` | Install the `pre-commit`, `pre-merge-commit`, `pre-push` and `pre-rebase` hooks. |
| `agentsitter status` | Show the builder family, consults used, installed hooks, whether autonomous feature-branch git is on (with a warning if its hooks are missing), the trust anchor and pending requests. |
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
| 12 | A consult budget cap was hit; the approver must reset it |
| 13 | The advisor is the builder's own model family |
| 14 | The builder's model family cannot be established |
| 20 | Lane 3: a signed human approval is required |
| 21 | The approval on file is not valid (expired, badly signed, or for another action) |
| 22 | The approve command refused to sign |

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
| 5 | Grok wrapper only: no Grok login, or it expires before the timeout ends |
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
| `family_markers` | `{"CLAUDECODE": "claude", "GEMINI_CLI": "gemini"}` | Environment variables that identify the running family. A declared family that contradicts a marker fails closed. |
| `budget.per_decision` | `2` | Consult attempts allowed per decision. |
| `budget.per_window` | `6` | Consults allowed until the approver resets the budget. |
| `advisors.<family>.model` | `null` | Model passed to that advisor's CLI. `null` uses the CLI's default, except that the Gemini wrapper requires a `gemini-*` model. |
| `advisors.<family>.timeout` | 180, 360, 600, 900 | Seconds for claude, gemini, codex and grok. |
| `seats.<builder>.<seat>.advisor` | see `config.py` | Which family answers each seat for each builder. Routing a builder to its own family is an error. |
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
| `git.max_file_bytes` | `5242880` | A pushed file larger than this needs an approval. A positive integer. |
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
- Grok: only the `read_file`, `grep` and `list_dir` tools, `--sandbox strict`, no subagents, no web search, MCP tools denied, and a check that the login will not expire mid-call.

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
the scan, so you can keep a local list there.

## Licence

MIT. See `LICENSE`.
