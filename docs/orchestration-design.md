# Design: choosing an advisor (P1)

Status: proposal. Nothing in this document is implemented.

## Goal

An agent that needs a second opinion gets one from the most suitable command line tool
(CLI) that works right now, of another model family, within a known time and a known
number of calls. No person has to step in because one CLI is missing, logged out or slow.

## What happens today

| Subject | Today | Effect |
|---|---|---|
| Choice | `consult.route` reads one advisor per builder and seat from a fixed table | A missing CLI is still chosen |
| Availability | `agentsitter supervise` checks it before a run. `agentsitter consult` does not: the wrapper fails | The failure uses up an attempt |
| Model | `advisors.gemini.model` is `null` by default, and `ask-gemini.sh` refuses to run without a model (exit 2) | The default Gemini route cannot work until it is configured |
| Failure | Each command makes one attempt. After `budget.per_decision` failures, which may all be of one CLI, the builder decides alone (not in a supervised run) | The review ends although two other families were never asked |
| Budget | `budget.per_window` counts all consults since the last signed reset | The "window" never renews by itself, so long work always ends at a person |
| Time | One timeout per advisor (180 to 900 seconds) or per seat, for a short question and for a review of many files alike | File reviews time out. 1500 seconds is what they have needed |

## Rules that do not change

1. An advisor is never of the builder's own family. This holds for every fallback too.
2. An unknown builder family refuses the consult.
3. An advisor's answer never authorizes a lane 3 action.
4. Consults do not nest (`ADVISOR_DEPTH`).
5. A blank answer, a timeout or an answer without a verdict is not a review.
6. Every attempt is logged, with the reason it was made and how it ended.
7. That no advisor can be reached never counts as a review, and never waives one.
8. Config is read from the user-level file only, which agents may not edit.

## Architecture

```
seat + builder + kind of request
        |
        v
  candidates()   config order, own family removed          pure, no processes
        |
        v
  readiness()    CLI found? model set? cooling down?       no model is called
        |
        v
  consult()      first ready one; on an unusable answer    at most 2 attempts,
                 the next family                           each with its own limit
        |
        v
  record         attempt log, receipt, rolling budget
```

One new module, `agentsitter/routing.py`, holds the first two steps. `consult.consult`,
`agentsitter supervise` and its preflight all use it, so there is one answer to "who
reviews this". The preflight passes when every seat of the plan has at least one ready
advisor. The wrappers in `agentsitter/advisors/` stay as they are.

### 1. Capability-aware choice

A seat names what a decision needs. It gets a list in order of preference:

```json
"seats": {"claude": {"code": {"advisors": ["codex", "grok", "gemini"]}}}
```

- The old form `{"advisor": "codex"}` stays valid and means that one only, without fallback.
  The built-in defaults use the list form.
- `config.validate` still refuses a seat that names the builder's own family. `candidates()`
  removes it once more, in case it is ever given an unchecked config.
- The one capability that differs between the CLIs is the length of a brief: two wrappers
  pass it as an argument, which Windows limits. `consult` measures the brief and skips
  those two when it is too long, also for a fallback. This replaces the check in
  `engine.py`, which looks at the first choice only.
- `agentsitter consult --advisor X` asks X only.
- The order is configuration, not a score computed from past results. A learned ranking
  is left out on purpose: there is too little data, and it could not be explained.

### 2. Availability

`agentsitter advisors` (lane 1) prints one line per family: ready or not, and why. It
starts no model and costs nothing. It checks:

- bash and the CLI are found, as `preflight.check_reviewers` does it now;
- a model is set where the wrapper needs one;
- the family is not cooling down. After a login or quota failure it is skipped for
  `advisors.cooldown_seconds`.

Cooldowns belong to the account, not to a project, so they are kept once per user under
the state folder. Whether a login is still valid cannot be known in general without a
call, so the output says "installed", not "logged in".

### 3. Bounded fallback

The wrappers do not report failures in one way, so `routing.classify_failure(advisor, exit
code, stderr)` names them, from a table with one row per case and a recorded sample of
each message:

| Outcome | How it is known | What follows |
|---|---|---|
| Verdict of any kind | exit 0 and a verdict line | Done. A verdict that asks for changes **never** leads to another advisor: that would be shopping for an approval |
| `timeout` | 124 | Next family |
| `blank`, `no_verdict` | 3, or 1 from Codex with an empty answer; exit 0 without a verdict line | Next family |
| `login` | 5, or a known message | Next family, and a cooldown |
| `quota` | a known message | Next family, and a cooldown |
| `other` | anything else | Next family, no cooldown |

- One command asks each family at most once, and at most 2 families.
- A family that is not ready is skipped before the call. That is no attempt.
- When **none** is ready, nothing is recorded as a failed consult, so nothing is waived.
  The command names the reason for each family and when the first cooldown ends.
- The builder may decide alone only after 2 failed attempts, as today, and they must be of
  2 families when 2 were ready. In a supervised run it may never: the task goes to
  `needs_review`.
- A decision that has a verdict takes no further consult, with or without `--advisor`.
  Changed work has a new decision id and gets a new review.
- The log keeps its three `status` values, which the handoff report depends on. The kind
  of failure goes in a field of its own.

### 4. Renewable budget

`budget.window_hours` makes the window roll: consults older than that no longer count.
`null` keeps today's behaviour.

- Every wrapper call uses one unit, a fallback too. It starts only if a unit is left.
- The window applies to `per_window` only. `per_decision` does not roll: it is what stops
  an agent from asking until it likes the answer.
- When the budget is used up, the message says when the next consult becomes free, so
  that an agent can do other work instead of stopping.
- A signed `agentsitter budget reset` still resets both.
- A supervised run keeps its own bound, `supervise.max_consults`, for the whole run. It
  switches the rolling window off.
- A log that cannot be read refuses the consult, as today.

### 5. Consistent time limits

- Two kinds of request: `question` (default) and `review` (`agentsitter consult --kind
  review`, and always for `changeset:` decisions and the reviews of a supervised run).
- `advisors.<family>.timeout` takes a number for both, or `{"question": n, "review": n}`.
- Each attempt gets its own full limit. The longest time of a command is the sum of the
  limits of the (at most 2) families it may ask, plus the fixed margin that exists today
  for each. The command prints it before the first call, so that a harness with a shorter
  limit can run it in the background.
- The number goes to the wrapper, and from there to a CLI that has such an option.
- In a supervised run an attempt also ends with the time left of `max_hours`, which is not
  so today.

## Relation to a prompt-level advisor skill

The owner also uses a separate skill that tells agents how to ask another CLI.

| | That skill | Agentsitter |
|---|---|---|
| Purpose | Tells an agent how to ask for an opinion in a conversation | Requires an opinion, records it, and checks that it is there |
| Works without the other | Yes | Yes |

The skill is not changed and not copied. The two agree on seats and on the time limit of
a review. Their wrappers are separate programs, and their exit codes differ in places. The
tests here pin the exit codes of this repository's wrappers only. Having the skill call `agentsitter consult` when that is
installed would remove the last overlap. It is a change to the skill and a decision of
its own.

## Acceptance criteria

Each one is a test with stub CLIs. None calls a real model.

**Choice**
1. For every builder and seat, the chosen advisor is of another family, also after a
   fallback. A config that names the builder's own family is refused, and `candidates()`
   removes it when called directly.
2. Configs in the old form choose the same advisor as before, and no other.
3. A brief that is too long for an argument never reaches a wrapper that would pass it as
   one, neither as first choice nor as fallback.

**Availability**
4. With the CLI of the first choice removed from `PATH`, a consult succeeds through the next
   family, and the missing one uses no attempt and no budget.
5. `agentsitter advisors` is lane 1 and starts no advisor CLI. The stubs prove it.
6. With the default config and one ready CLI of another family, that one is asked, although
   the default Gemini entry has no model.
7. With none ready, no wrapper starts, the decision stays uncovered, and this is still so
   after any number of tries.
8. A quota failure in one project makes another project skip that family until the cooldown
   ends.

**Fallback**
9. Each row of the failure table leads to its outcome, for the sample of each wrapper.
10. A verdict that asks for changes leads to no further attempt, and a second command for the
    same decision is refused, also with `--advisor`.
11. No input leads to more than 2 attempts in one command, or to 2 of the same family.
12. When both fail, the result is a recorded failure, never a verdict. In a supervised run
    the task ends as `needs_review`.

**Budget**
13. With `window_hours` set, a consult is refused at the limit and allowed once the oldest
    one has aged out, by a clock the test sets.
14. A clock that was set back, or a damaged log line, never enlarges the budget.
15. With one unit left, a failed attempt is not followed by another.
16. `supervise.max_consults` holds for the whole run, whatever `window_hours` says.

**Time**
17. The whole consult ends within the printed longest time, with stubs that hang.
18. `changeset:` decisions and supervised reviews use the review limit without a flag.
19. A review in a supervised run does not outlast `max_hours`.

**Everywhere**
20. Supervised runs and their preflight choose through the same function as `consult`.
21. Existing tests pass unchanged, except those that state the fixed route or that a second
    command may ask again for one decision. Each changed test is named in the pull request.

They hold on Python 3.9 with the standard library only, on Windows, macOS and Linux.

## Delivery

Three pull requests, each useful alone and reviewed alone:

1. **Choice and availability**: `routing.py`, `agentsitter advisors`, the list form of seats,
   the brief length. One attempt per command, as today.
2. **Fallback and time limits**: the failure table, cooldowns. Needs the first.
3. **Rolling budget**: independent of the other two.

Left out: choosing the *builder* CLI of a task, learned rankings, calling several
advisors at once, and any change to the installed copy or its live config.

## Decisions for the owner

| Question | Recommendation |
|---|---|
| Default for `window_hours` | `null` in the package, so that nobody's limits change by an update. `5` in the documentation as the suggested value |
| Default review limit | 1500 seconds for every family. It is what file reviews have needed |
| Cooldown after a login or quota failure | 900 seconds |

## Roadmap

State on 2026-12-25. Implementation of P1 is on hold until P0 is merged and the owner
releases it.

| Step | What | Waits for |
|---|---|---|
| 0 | P0 on `main`: pull requests 19, 17 and 18 | Final validation and the owner's merge |
| 1 | A second look at this design. It was changed after its one outside review and has not been reviewed since | - |
| 2 | The three decisions above | The owner |
| 3 | Choice and availability | 0, 1, 2 |
| 4 | Fallback and time limits | 3 |
| 5 | Rolling budget | 0, 2. Can go beside 3 or 4 |

Each of the steps 3 to 5 is done when its acceptance criteria are tests that fail without
the change, CI passes on all ten jobs, and a reviewer of another family has approved it.

| Pull request | Acceptance criteria |
|---|---|
| Choice and availability | 1 to 7, 20 |
| Fallback and time limits | 8 to 12, 15 (its refusal of a second attempt), 17 to 19 |
| Rolling budget | 13, 14, 16 |

Criterion 21 holds for each.

After P1, each needing its own approval:

- a first supervised run, dry and then with one task, started by a person;
- `setup`, `upgrade`, `doctor` and `smoke` commands, so that installing and checking need no
  list of manual steps;
- an agent hook that a supervised run brings along for its builder, instead of relying on
  the user's settings;
- choosing the builder CLI of a task;
- letting the separate skill call `agentsitter consult`.

Small things left open by P0:

- `README.md` says in the section on the default `Stop` hook that only uncommitted work is
  checked. Unsigned commits are checked as well now.
- A config path with quotes inside a folder name (`agent''sitter/config.json`) is not
  recognized as protected. It was so before P0.
