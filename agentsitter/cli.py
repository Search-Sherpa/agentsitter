"""Command-line entry point: `python -m agentsitter <command> ...`."""

import argparse
import functools
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from . import auto, codes, config, consult, enforce, envkeys, gate, gitpolicy, gitscan, hooks, lanes, report, runs, state


def _fail(message, code):
    print(f"agentsitter: {message}", file=sys.stderr)
    return code


def _state(cwd=None):
    """The state of the project at `cwd`, which a person named with --cwd, or of this directory."""
    if cwd is not None and not os.path.isdir(cwd):
        raise UsageError(f"--cwd is not a directory: {cwd}")
    return state.for_project(lanes.project_root(cwd or os.getcwd()), os.environ)


OPERATOR_WORD = re.compile(r"^\d*[&|;<>()]+[\d&-]*$")


def _command_words(words, name):
    """The shell command line to classify, approve and run.

    One argument is taken as a command line, exactly as written. Several
    arguments are separate words and stay separate: each is quoted for the
    shell, except a bare operator such as `&&` or `|`, which keeps its meaning.
    """
    words = list(words)
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        raise UsageError(f"{name} needs a command after --")
    if len(words) == 1:
        return words[0]
    return " ".join(word if OPERATOR_WORD.match(word) else shlex.quote(word) for word in words)


class UsageError(Exception):
    pass


def _print_outcome(outcome, as_json, stream=None):
    if as_json:
        print(json.dumps(outcome.as_dict(), sort_keys=True))
    else:
        print(outcome.message, file=stream or sys.stdout)


def cmd_consult(args):
    cfg = config.load(os.environ)
    cwd = Path(args.cwd or os.getcwd())
    try:
        brief = Path(args.brief_file).read_text(encoding="utf-8")
    except OSError as exc:
        return _fail(f"cannot read brief file: {exc}", codes.USAGE)
    st = _state(args.cwd)

    def passed_over(result):
        if result.status == "failed" and result.stderr:
            sys.stderr.write(result.stderr if result.stderr.endswith("\n") else result.stderr + "\n")
        print(f"agentsitter: {result.advisor} gave no verdict ({result.status}); asking the next advisor.",
              file=sys.stderr, flush=True)

    if args.advisor:
        result = consult.consult(st, cfg, os.environ, args.decision, args.seat, brief, cwd, advisor=args.advisor)
    else:
        result = consult.consult_in_order(st, cfg, os.environ, args.decision, args.seat, brief, cwd, tell=passed_over)
    if result.output:
        sys.stdout.write(result.output if result.output.endswith("\n") else result.output + "\n")
    if result.status == "failed" and result.stderr:
        sys.stderr.write(result.stderr if result.stderr.endswith("\n") else result.stderr + "\n")
    print(f"Advisor: {args.seat} via {result.advisor} | Verdict: {result.verdict or result.status} | "
          "Decide, verify against the files, and log your action.", file=sys.stderr)
    return result.code


def cmd_gitscan(args):
    if args.paths:
        if args.cwd is not None:
            raise UsageError("--cwd cannot be combined with --paths")
        try:
            findings, scanned = gitscan.scan_paths(args.paths)
        except gitscan.ScanError as exc:
            return _fail(str(exc), codes.USAGE)
        mode = "paths"
    else:
        cwd = args.cwd or os.getcwd()
        if not os.path.isdir(cwd):
            raise UsageError(f"--cwd is not a directory: {cwd}")
        try:
            findings, scanned = gitscan.scan_staged(gitscan.Git(cwd=cwd))
        except gitscan.ScanError as exc:
            return _fail(str(exc), codes.USAGE)
        mode = "staged"
    if args.json:
        print(json.dumps({"mode": mode, "scanned": scanned, "findings": findings}, sort_keys=True))
    elif findings:
        for item in findings:
            print(f"FINDING: {item}", file=sys.stderr)
        print(f"gitscan FAIL: {len(findings)} finding(s) across {scanned} {mode} file(s)", file=sys.stderr)
    else:
        print(f"gitscan PASS: 0 findings across {scanned} {mode} file(s)")
    return 1 if findings else codes.OK


def cmd_envkeys(args):
    path = Path(os.path.expanduser(args.file))
    if not path.is_file():
        return _fail(f"env file not found: {path}", codes.USAGE)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return _fail(f"cannot read env file {path}: {exc}", codes.USAGE)
    keys = envkeys.parse_env_keys(text)
    if args.match:
        try:
            pattern = re.compile(args.match, re.IGNORECASE)
        except re.error as exc:
            return _fail(f"invalid --match regex: {exc}", codes.USAGE)
        keys = [k for k in keys if pattern.search(k)]
    if args.json:
        print(json.dumps({"keys": keys, "count": len(keys)}, sort_keys=True))
    else:
        for key in keys:
            print(key)
    return codes.OK


def cmd_classify(args):
    command = _command_words(args.command, "classify")
    cfg = config.load(os.environ)
    result = lanes.classify(command, os.getcwd(), cfg)
    print(result.lane)
    for match in result.matches:
        print(f"{match.rule_id}\t{match.category}")
    return codes.OK


def cmd_check(args):
    command = _command_words(args.command, "check")
    cfg = config.load(os.environ)
    outcome = enforce.check_command(command, os.getcwd(), cfg, os.environ, _state(), mode="run", consume=False)
    _print_outcome(outcome, args.json)
    return outcome.code


def cmd_run(args):
    command = _command_words(args.command, "run")
    cfg = config.load(os.environ)
    cwd, st = os.getcwd(), _state()
    # Look first without spending anything. A blocked command is reported as blocked.
    outcome = enforce.check_command(command, cwd, cfg, os.environ, st, mode="run", consume=False)
    if outcome.code != codes.OK:
        return _fail(outcome.message, outcome.code)
    # An approval works once, so prove bash starts before the approval is used up.
    bash = None
    try:
        bash = consult.find_bash(cfg, os.environ)
        probe = subprocess.run([bash, "-c", "exit 0"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except consult.ConsultError as exc:
        return _fail(f"{exc}. Nothing ran and no approval was used.", codes.USAGE)
    except (OSError, subprocess.SubprocessError) as exc:
        return _fail(f"bash could not be started ({bash}): {exc}. Nothing ran and no approval was used.",
                     codes.USAGE)
    if probe.returncode != 0:
        return _fail(f"bash did not run a trivial command ({bash}, exit {probe.returncode}). "
                     "Nothing ran and no approval was used.", codes.USAGE)
    outcome = enforce.check_command(command, cwd, cfg, os.environ, st, mode="run", consume=True)
    if outcome.code != codes.OK:
        return _fail(outcome.message, outcome.code)
    try:
        return subprocess.run([bash, "-c", command]).returncode
    except OSError as exc:
        return _fail(f"bash could not be started ({bash}): {exc}. The command did not run; "
                     "any approval it relied on has been used.", codes.USAGE)


def cmd_checkpoint(args):
    cfg = config.load(os.environ)
    outcome = enforce.checkpoint(os.getcwd(), cfg, os.environ, _state())
    _print_outcome(outcome, args.json)
    return outcome.code


summarize = enforce.summarize


def cmd_requests(args):
    items = [{"id": rid, "kind": doc["action"].get("kind", "?"), "summary": summarize(doc["action"])}
             for rid, doc in gate.pending(_state(args.cwd))]
    if args.json:
        print(json.dumps(items))
    elif not items:
        print("No pending requests.")
    else:
        for item in items:
            print(f"{item['id']}  {item['kind']}  {item['summary']}")
    return codes.OK


def _stdin_is_terminal():
    """Whether stdin is a terminal. Anything that cannot be checked is not one."""
    try:
        if not sys.stdin.isatty():
            return False
        if os.name != "nt":
            return True
        # On Windows isatty() is true for every character device, NUL included.
        # Only a console has a console mode.
        import ctypes
        import msvcrt
        from ctypes import wintypes
        get_console_mode = ctypes.WinDLL("kernel32").GetConsoleMode
        get_console_mode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_console_mode.restype = wintypes.BOOL
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
        return bool(get_console_mode(handle, ctypes.byref(wintypes.DWORD())))
    except Exception:  # fail closed: no stdin, a closed one, or no answer from the console
        return False


def _agent_session_reason(cfg):
    depth = os.environ.get("ADVISOR_DEPTH", "0") or "0"
    if not (depth.isascii() and depth.isdigit()) or int(depth) >= 1:  # as in consult.consult
        return "ADVISOR_DEPTH is set: this is an advisor process"
    if os.environ.get("AGENTSITTER_SUPERVISE_RUN"):
        return "AGENTSITTER_SUPERVISE_RUN is set: this is a session of a supervised run"
    markers = [name for name in cfg["family_markers"] if os.environ.get(name)]
    if markers:
        return f"agent session marker {', '.join(sorted(markers))} is set"
    if not _stdin_is_terminal():
        return "stdin is not a terminal"
    return ""


def cmd_approve(args):
    cfg = config.load(os.environ)
    refusal = _agent_session_reason(cfg)
    if refusal:
        return _fail(f"approve refused: {refusal}. Approvals are signed by a human in their own terminal; "
                     "nothing was signed.", codes.APPROVE_REFUSED)
    return approve_request(_state(args.cwd), cfg, args.request_id, args.key)


def approve_request(st, cfg, request_id, key=None, confirm=input, out=None, err=None):
    """Show one pending request, ask for a `y`, and sign it. Returns the exit code.

    The caller has already refused agent sessions; this function never checks.
    """
    out = out or sys.stdout
    err = err or sys.stderr

    def fail(message, code):
        print(f"agentsitter: {message}", file=err)
        return code

    try:
        request = gate.load_request(st, request_id)
    except gate.GateError as exc:
        return fail(str(exc), codes.APPROVAL_INVALID)
    action = request["action"]
    print(f"Request {request_id}", file=out)
    for name in sorted(action):
        print(f"  {name}: {json.dumps(action[name])}", file=out)
    detail = request.get("detail")
    if isinstance(detail, dict):
        # The action names an edit by hash; this is the edit, checked against that hash.
        print("  the edit itself:", file=out)
        for name in sorted(detail):
            print(f"    {name}: {json.dumps(detail[name])}", file=out)
    if action.get("kind") == "git-commit" and action.get("repo"):
        staged = subprocess.run(["git", "-C", action["repo"], "write-tree"], capture_output=True, text=True)
        if staged.returncode == 0 and staged.stdout.strip() == action.get("tree"):
            stat = subprocess.run(["git", "-C", action["repo"], "diff", "--cached", "--stat"],
                                  capture_output=True, text=True)
            print(stat.stdout.rstrip(), file=out)
    key = key or cfg["approver"].get("signing_key")
    if not key:
        return fail("no signing key: pass --key or set approver.signing_key in the config", codes.USAGE)
    answer = confirm("Sign this approval? [y/N] ").strip().lower()
    if answer != "y":
        print("Not signed.", file=out)
        return codes.APPROVE_REFUSED
    try:
        gate.sign(st, request_id, key, cfg, interactive=True)
    except gate.GateError as exc:
        return fail(str(exc), codes.APPROVAL_INVALID)
    print(f"Signed approval for request {request_id}.", file=out)
    return codes.OK


def cmd_budget(args):
    cfg = config.load(os.environ)
    st = _state()
    consults = len(st.records("consults"))
    if cfg["mode"] == "advisor-only":
        if _agent_session_reason(cfg):
            return _fail("Budget reset requires a personal terminal.", codes.APPROVE_REFUSED)
    else:
        action = {"kind": "budget-reset", "project": st.root.name, "consults": consults}
        outcome = enforce.approval_outcome(st, action, cfg, os.environ, True, 3, "Resetting the consult budget")
        if outcome.code != codes.OK:
            return _fail(outcome.message, outcome.code)
    st.append("budget-resets", {"consults_before": consults})
    print("Consult budget reset.")
    return codes.OK


def cmd_install_hooks(args):
    repo = Path(args.repo or os.getcwd())
    written = hooks.install(lanes.project_root(repo), force=args.force)
    for path in written:
        print(f"wrote {path.as_posix()}")
    return codes.OK


def _autonomy_status(cfg, root):
    """The status lines for git.autonomous_feature_branch, with a warning when it cannot act."""
    settings = cfg["git"]
    if not settings["autonomous_feature_branch"]:
        return ["autonomous feature-branch git: off (every commit and push is lane 3)",
                "  owner mode: off for this repository (it needs git.autonomous_feature_branch)"]
    lines = ["autonomous feature-branch git: ON for commits and non-force pushes of feature branches",
             f"  protected branches: {', '.join(settings['protected_branches'])}",
             f"  allowed remotes: {', '.join(settings['allowed_remotes'])}; "
             f"largest file in a push: {settings['max_file_bytes']} bytes"]
    owner = gitpolicy.owner_mode(cfg, root)
    placed = [name for name in gitpolicy.REDIRECTS if name in os.environ]
    lines.append("  owner mode: " + (
        "ON for this repository: merging the remote default branch into a feature branch, and an independently "
        "approved `gh pr merge`, need no signature; a push that fails the scan is refused" if owner
        else f"off while {', '.join(placed)} is set in the environment" if placed
        else "off for this repository (its main checkout is not in git.autonomous_repositories)"))
    what = {"pre-commit": "commits", "pre-push": "pushes", "pre-merge-commit": "merges"}
    for name in hooks.OWNER_HOOKS if owner else hooks.AUTONOMOUS_HOOKS:
        if not hooks.installed(root, name):
            lines.append(f"  WARNING: the {name} hook is not installed in this repository, so autonomous "
                         f"{what[name]} do not apply here. Run `agentsitter install-hooks`.")
    unset = []
    for remote in settings["allowed_remotes"]:
        try:
            probe = subprocess.run(["git", "-C", str(root), "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD"],
                                   capture_output=True, text=True, timeout=30)
            found = probe.returncode == 0
        except (OSError, subprocess.SubprocessError):
            found = False
        if not found:
            unset.append(remote)
    if unset:
        lines.append(f"  note: {', '.join(unset)}/HEAD is not set, so that remote's default branch is "
                     "protected only if it is listed above. List it, or run `git remote set-head <remote> -a`.")
        if owner and len(unset) == len(settings["allowed_remotes"]):
            lines.append("  WARNING: without it no merge is waived here and no pull request can be reviewed for merging.")
    return lines


def cmd_status(args):
    cfg = config.load(os.environ)
    st = _state()
    try:
        family = consult.host_family(cfg, os.environ)
    except consult.ConsultError:
        family = "unknown: consults will fail closed"
    root = lanes.project_root(os.getcwd())
    budget = cfg["budget"]
    print(f"mode: {cfg['mode']}")
    print(f"builder family: {family}")
    if family in config.FAMILIES:
        print(f"advisor order: {', '.join(consult.order(cfg, family))} (the next is asked only when one gives no verdict)")
        for seat, entry in sorted(cfg["seats"].get(family, {}).items()):
            print(f"  only for {seat}: {entry['advisor']}")
    rolling = "" if budget["window_seconds"] is None else f"; a consult counts for {budget['window_seconds']} seconds"
    print(f"consults this window: {len(consult.window(st, cfg))} of {budget['per_window']} "
          f"(per decision: {budget['per_decision']}{rolling})")
    present = [name for name in hooks.HOOK_NAMES if hooks.installed(root, name)]
    print(f"git hooks installed: {', '.join(present) if present else 'none'}")
    old = [name for name in hooks.HOOK_NAMES if hooks.stale(root, name)]
    if old:
        print(f"git hooks to reinstall (written by another interpreter or release): {', '.join(old)}")
    if cfg["mode"] == "advisor-only":
        print("No signed approvals. Lanes are advice. Protected files and terminal-only commands stay refused.")
        if "pre-push" in present or "pre-push" in old:
            print("Pushes: refused when a secret is found or the scan cannot run; everything else is a warning.")
        else:
            print("WARNING: pushes are NOT scanned for secrets here. Run `agentsitter install-hooks`.")
        if gitpolicy.owner_mode(cfg, os.getcwd(), os.environ):
            print("owner mode: ON for this repository. Pull request merges: another model family must approve "
                  "the exact commit first.")
        return codes.OK
    for line in _autonomy_status(cfg, root):
        print(line)
    anchor = config.allowed_signers_path(cfg, os.environ)
    print(f"trust anchor: {anchor.as_posix()} ({'present' if anchor.is_file() else 'missing'})")
    print(f"pending requests: {len(gate.pending(st))}")
    auto_info = auto.status(st, cfg, os.environ)
    if auto_info["enabled"]:
        mode = f"plan {auto_info['plan']}" if auto_info.get("plan") else "ad-hoc"
        print(f"autonomous continuation: ON ({mode}; nudges {auto_info['nudges']}/{auto_info['max_nudges']}, "
              f"{auto_info['remaining_seconds']}s remaining)")
    else:
        print(f"autonomous continuation: {auto_info['status']}")
    return codes.OK


def cmd_auto(args):
    cfg = config.load(os.environ)
    action = args.auto_action
    if cfg["mode"] == "advisor-only" and action != "off":
        if action == "status":
            print(json.dumps({"enabled": False, "status": "inactive"}) if args.json else
                  "Autonomous continuation: inactive in advisor-only mode")
            return codes.OK
        return _fail("Autonomous continuation requires governed mode.", codes.USAGE)
    if action == "status":
        info = auto.status(_state(), cfg, os.environ)
        if args.json:
            print(json.dumps(info, sort_keys=True))
        elif info["status"] == "off":
            print("Autonomous continuation: off")
        elif info["status"] in ("corrupt", "unavailable"):
            print(f"Autonomous continuation: {info['status']} ({info.get('error', '')})")
        else:
            mode = f"plan {info['plan']}" if info.get("plan") else "ad-hoc"
            print(f"Autonomous continuation: {info['status']} ({mode})")
            print(f"  activation: {info['activation_id']}")
            print(f"  session_id: {info['session_id'] or '(unbound)'}")
            print(f"  nudges: {info['nudges']}/{info['max_nudges']} | "
                  f"stalled: {info['stalled_nudges']}/{info['max_stalled_nudges']} | "
                  f"question blocks: {info['question_blocks']}/{info['max_question_blocks']}")
            print(f"  remaining seconds: {info['remaining_seconds']}")
            if info.get("ended_reason"):
                print(f"  ended reason: {info['ended_reason']}")
        return codes.OK

    refusal = _agent_session_reason(cfg)
    if refusal:
        return _fail(
            f"auto {action} refused: {refusal}. Autonomous mode can only be changed by a human "
            "in their own terminal.",
            codes.APPROVE_REFUSED,
        )

    cwd = os.getcwd()
    root = lanes.project_root(cwd)
    st = state.for_project(root, os.environ)
    if action == "on":
        doc = auto.enable(
            st, cfg, root, cwd,
            plan=args.plan,
            ttl=args.ttl,
            max_nudges=args.max_nudges,
            max_stalled=args.max_stalled,
            max_question_blocks=args.max_question_blocks,
            allow_ask_user=args.allow_ask_user,
        )
        mode = f"plan={doc['plan']}" if doc["plan"] else "ad-hoc"
        ttl_s = doc["expires_at"] - doc["enabled_at"]
        print(f"Autonomous continuation enabled ({mode}, activation={doc['activation_id']}, "
              f"ttl={ttl_s}s, max_nudges={doc['max_nudges']}).")
        return codes.OK

    doc, changed = auto.disable(st, reason="manual")
    if changed:
        print("Autonomous continuation disabled.")
    else:
        print("Autonomous continuation is already off.")
    return codes.OK


def cmd_report(args):
    cfg = config.load(os.environ)
    run_dir = runs.find_run(runs.runs_root(runs.main_worktree(os.getcwd()), os.environ), args.run_id)
    run, plan = runs.load_run(run_dir)
    records = report.collect_records(state.for_project(Path(run["worktree"]), os.environ), run)
    data = report.build_report_data(plan, run, records, cfg)
    if args.out is None:
        sys.stdout.write(report.RENDERERS[args.format](data))
        return codes.OK
    out = os.path.abspath(os.path.expanduser(args.out))
    if hooks.protected(out.replace("\\", "/"), cfg, os.environ):
        return _fail("the report cannot be written over a protected file", codes.USAGE)
    print(f"wrote {report.write_report(data, out, args.format).as_posix()}")
    return codes.OK


def cmd_supervise(args):
    cfg = config.load(os.environ)
    refusal = _agent_session_reason(cfg)
    if refusal:
        return _fail(f"supervise refused: {refusal}. A supervised run is started, resumed and cleaned up by a "
                     "human in their own terminal; nothing was done.", codes.APPROVE_REFUSED)
    from . import supervise
    given = {name for name in ("builder", "branch", "base", "worktree_root", "dry_run", "max_hours", "max_consults",
                               "retry", "yes") if getattr(args, name) not in (None, False, [])}
    allowed = ({"max_hours", "max_consults", "retry", "yes"} if args.resume else set() if args.cleanup
               else {"builder", "branch", "base", "worktree_root", "dry_run", "max_hours", "max_consults", "yes"})
    if given - allowed:
        names = ", ".join("--" + name.replace("_", "-") for name in sorted(given - allowed))
        raise UsageError(f"{names} cannot be used with --{'resume' if args.resume else 'cleanup' if args.cleanup else 'manifest'}")
    cwd, out = os.getcwd(), functools.partial(print, flush=True)
    if args.cleanup:
        return supervise.cleanup(cwd, os.environ, args.cleanup, out=out)
    if cfg["mode"] == "advisor-only":
        return _fail("Supervised runs require governed mode.", codes.USAGE)
    if args.resume:
        return supervise.resume(cwd, cfg, os.environ, args.resume, args.max_hours, args.max_consults,
                                retry=args.retry, yes=args.yes, out=out)
    return supervise.launch(cwd, cfg, os.environ, args.manifest, args.builder, args.branch, args.base, args.max_hours,
                            args.max_consults, args.worktree_root, args.dry_run, args.yes, out=out)


def cmd_hook(args):
    if args.hook_kind == "agent":
        try:
            stdin_text = sys.stdin.buffer.read().decode("utf-8")
            payload = hooks.parse_hook_payload(stdin_text)
        except Exception as exc:
            print(f"agentsitter: hook input is not valid JSON ({exc}); blocking.", file=sys.stderr)
            return 2
        if payload.get("hook_event_name") == "Stop":
            try:
                cfg = config.load(os.environ)
                return hooks.agent_hook_payload(payload, cfg, os.environ)
            except Exception as exc:
                if payload.get("stop_hook_active"):
                    print(f"agentsitter: stop hook error ({exc}); allowing stop to avoid loop.",
                          file=sys.stderr)
                    return 0
                print(f"agentsitter: hook error ({exc}); blocking.", file=sys.stderr)
                return 2
        try:
            cfg = config.load(os.environ)
            return hooks.agent_hook_payload(payload, cfg, os.environ)
        except Exception as exc:  # fail closed: any error blocks the tool call
            print(f"agentsitter: hook error ({exc}); blocking.", file=sys.stderr)
            return 2
    cfg = config.load(os.environ)
    # Bytes, decoded as UTF-8: under `python -I -S` the console code page would otherwise
    # decide how a non-ASCII branch name reads, and a mis-decoded name matches no protection.
    stdin_text = sys.stdin.buffer.read().decode("utf-8", "replace") if args.name == "pre-push" else ""
    return hooks.git_hook(args.name, args.args, stdin_text, cfg, os.environ)


def build_parser():
    parser = argparse.ArgumentParser(prog="agentsitter", description="Three-lane governance for coding agents.")
    sub = parser.add_subparsers(dest="command_name", metavar="COMMAND")
    sub.required = True

    p = sub.add_parser("consult", help="run one cross-family advisor consult")
    p.add_argument("--decision", required=True, help="stable id of the decision being consulted on")
    p.add_argument("--seat", required=True, choices=config.SEATS)
    p.add_argument("--brief-file", required=True, help="file holding the question and its context")
    p.add_argument("--advisor", help="advisor family, overriding the seat routing")
    p.add_argument("--cwd", help="directory the advisor may read (default: current directory)")
    p.set_defaults(func=cmd_consult)

    p = sub.add_parser("gitscan", help="scan staged blobs or file paths for secrets without printing secret text")
    scan_mode = p.add_mutually_exclusive_group()
    scan_mode.add_argument("--staged", action="store_true", help="scan staged blobs in the git repository (default)")
    scan_mode.add_argument("--paths", nargs="+", metavar="PATH", help="scan explicit file paths instead of staged blobs")
    p.add_argument("--cwd", metavar="DIR", help="git repository or worktree to scan (default: current directory)")
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON summary")
    p.set_defaults(func=cmd_gitscan)

    p = sub.add_parser("envkeys", help="list environment variable key names from a dotenv file without reading values")
    p.add_argument("file", metavar="PATH", help="dotenv file to inspect")
    p.add_argument("--match", metavar="REGEX", help="case-insensitive regex applied to key names only")
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON list")
    p.set_defaults(func=cmd_envkeys)

    p = sub.add_parser("classify", help="print the lane of a shell command")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- <command...>")
    p.set_defaults(func=cmd_classify)

    p = sub.add_parser("check", help="say whether a command may run now, and what to do if not")
    p.add_argument("--json", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- <command...>")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("run", help="run a command only if its lane allows it")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- <command...>")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("checkpoint", help="check the finished change set of this repository")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_checkpoint)

    p = sub.add_parser("requests", help="list pending approval requests")
    p.add_argument("--json", action="store_true")
    p.add_argument("--cwd", metavar="DIR", help="project or worktree whose requests to list (default: this one)")
    p.set_defaults(func=cmd_requests)

    p = sub.add_parser("approve", help="(approver only) sign one pending request in your own terminal")
    p.add_argument("request_id")
    p.add_argument("--key", help="private signing key (default: approver.signing_key)")
    p.add_argument("--cwd", metavar="DIR", help="project or worktree the request is from (default: this one)")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("budget", help="manage the consult budget")
    p.add_argument("budget_action", choices=["reset"])
    p.set_defaults(func=cmd_budget)

    p = sub.add_parser("install-hooks", help="install the git hooks into a repository")
    p.add_argument("--repo", help="repository (default: current directory)")
    p.add_argument("--force", action="store_true", help="replace hooks not written by agentsitter")
    p.set_defaults(func=cmd_install_hooks)

    p = sub.add_parser("status", help="show governance status for this project")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("auto", help="manage bounded autonomous continuation mode")
    auto_sub = p.add_subparsers(dest="auto_action", metavar="ACTION")
    auto_sub.required = True
    on_p = auto_sub.add_parser("on", help="(approver only) enable autonomous continuation")
    on_p.add_argument("--plan", help="markdown checklist plan file path")
    on_p.add_argument("--ttl", type=int, help="time-to-live in seconds (required without --plan)")
    on_p.add_argument("--max-nudges", type=int, help="maximum Stop nudges for this activation")
    on_p.add_argument("--max-stalled", type=int, help="maximum no-progress Stop nudges before trip")
    on_p.add_argument("--max-question-blocks", type=int, help="maximum blocked question-tool calls")
    on_p.add_argument("--allow-ask-user", action="store_true", help="do not block question tools")
    on_p.set_defaults(func=cmd_auto)
    off_p = auto_sub.add_parser("off", help="(approver only) disable autonomous continuation")
    off_p.set_defaults(func=cmd_auto)
    st_p = auto_sub.add_parser("status", help="show autonomous continuation status")
    st_p.add_argument("--json", action="store_true")
    st_p.set_defaults(func=cmd_auto)

    p = sub.add_parser("supervise", help="(approver only) run a manifest of tasks unattended, or resume or clean up a run")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--manifest", metavar="PATH", help="start a run of the tasks in this file")
    mode.add_argument("--resume", metavar="RUN_ID", help="go on with a run that has ended")
    mode.add_argument("--cleanup", metavar="RUN_ID", help="remove the worktree of a run; everything else is kept")
    p.add_argument("--builder", choices=config.FAMILIES, help="model family that does the work")
    p.add_argument("--branch", metavar="NAME", help="new branch for the run (default: agentsitter/run-<run id>)")
    p.add_argument("--base", metavar="REF", help="commit to start from (default: the manifest's base_branch, or HEAD)")
    p.add_argument("--max-hours", type=float, metavar="HOURS")
    p.add_argument("--max-consults", type=int, metavar="N", help="cap on all consults of the run")
    p.add_argument("--worktree-root", metavar="PATH", help="folder for run worktrees, outside the repository")
    p.add_argument("--retry", action="append", default=[], metavar="TASK_ID",
                   help="with --resume: try a failed task again (may be repeated)")
    p.add_argument("--dry-run", action="store_true", help="check everything and show the plan, then stop")
    p.add_argument("--yes", action="store_true", help="do not ask before starting")
    p.set_defaults(func=cmd_supervise)

    p = sub.add_parser("report", help="show what a supervised run finished, decided and left for you")
    p.add_argument("run_id", nargs="?", metavar="RUN_ID", help="default: the latest run of this repository")
    p.add_argument("--format", choices=sorted(report.RENDERERS), default="markdown")
    p.add_argument("--out", metavar="PATH", help="write the report to a file instead of printing it")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("hook", help="entry points called by git and agent harnesses")
    hook_sub = p.add_subparsers(dest="hook_kind", metavar="KIND")
    hook_sub.required = True
    g = hook_sub.add_parser("git", help="called by an installed git hook")
    g.add_argument("name", choices=hooks.HOOK_NAMES)
    g.add_argument("args", nargs=argparse.REMAINDER)
    g.set_defaults(func=cmd_hook)
    a = hook_sub.add_parser("agent", help="called by an agent harness (JSON on stdin)")
    a.set_defaults(func=cmd_hook)
    return parser


def _utf8_streams():
    """Emit UTF-8 on stdout and stderr whatever the console code page is. Never raises."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # a stream that cannot switch keeps its encoding
            pass


def main(argv=None):
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except UsageError as exc:
        return _fail(str(exc), codes.USAGE)
    except hooks.HookError as exc:
        return _fail(str(exc), codes.USAGE)
    except consult.ConsultError as exc:
        return _fail(str(exc), exc.code)
    except config.ConfigError as exc:
        return _fail(str(exc), codes.USAGE)
    except enforce.CheckpointError as exc:
        return _fail(str(exc), codes.USAGE)
    except (auto.AutoError, runs.RunError, report.ReportError) as exc:
        return _fail(str(exc), codes.USAGE)
