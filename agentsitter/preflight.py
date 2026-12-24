"""What must hold before a supervised run may start or go on. Nothing here changes anything.

Every check that fails, or that cannot be made, raises RunError. A person reads what is left
in the launch preview.
"""

import json
import os
import re
import shutil
from pathlib import Path

from . import config, consult, gitpolicy, gitscan, hooks, lanes, manifest as manifest_mod
from .display import clean_text, has_credential
from .runs import RunError

# Set for one repository or one command, these would send every git call here somewhere else.
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
ADVISOR_CLI = {"claude": "claude", "gemini": "agy", "codex": "codex", "grok": "grok"}
# Options that make a harness skip the settings the agent hook is in.
HOOKLESS_OPTIONS = ("--bare", "--setting-sources", "--safe-mode", "--ignore-user-config")
# family: (variable naming its home, default home, settings file, tools the hook must cover)
HARNESS_FILES = {
    "claude": ("CLAUDE_CONFIG_DIR", ".claude", "settings.json", ("Bash", "Edit", "Write")),
    "codex": ("CODEX_HOME", ".codex", "hooks.json", ("Bash", "apply_patch")),
}
HOOK_COMMAND = re.compile(
    r"""^\s*(?:"(?:[^"]*[\\/])?agentsitter(?:\.exe)?"|(?:[^\s"']*[\\/])?agentsitter(?:\.exe)?"""
    r"""|(?:"[^"]*python[^"]*"|[^\s"']*python[^\s"']*)\s+-m\s+agentsitter)\s+hook\s+agent\s*$""", re.IGNORECASE)
WINDOWS_DEVICE = re.compile(r"con|prn|aux|nul|(?:com|lpt)[0-9]")
CMD_SPECIAL = re.compile(r'[&|<>^%"!()\r\n]')


def git_text(root, *args, ok=(0,)):
    """(exit code, output) of one read-only git command."""
    try:
        done = gitscan.Git(cwd=root).run(list(args), ok=ok)
        return done.returncode, gitpolicy.text(done.stdout)
    except gitscan.ScanError as exc:
        raise RunError(str(exc)) from None


def resolve_base(root, name):
    name = name or "HEAD"
    if name.startswith("-"):
        raise RunError("the base cannot start with a dash")
    code, sha = git_text(root, "rev-parse", "--verify", "-q", name + "^{commit}", ok=(0, 1, 128))
    if code != 0 or not gitscan.HEX_ID.match(sha):
        raise RunError(f"the base {clean_text(name)} does not name a commit")
    return sha


def check_repository(root, cfg, env):
    """What holds for the whole repository. Checked at launch and again on every resume."""
    placed = [name for name in GIT_LOCATION if env.get(name)]
    if placed:
        raise RunError(f"{', '.join(placed)} is set, so git would not act on this repository")
    if not cfg["git"]["autonomous_feature_branch"]:
        raise RunError("git.autonomous_feature_branch is off: every commit of the run would wait for an approval")
    check_hooks(root)
    if git_text(root, "var", "GIT_COMMITTER_IDENT", ok=(0, 128))[0] != 0:
        raise RunError("git has no committer identity here (user.name and user.email)")


def check_hooks(root):
    current = hooks.all_installed(root)
    missing = [name for name in hooks.HOOK_NAMES if name not in current]
    if missing:
        raise RunError(f"git hooks missing or not current: {', '.join(missing)}. "
                       "Run `agentsitter install-hooks` in the main worktree")


def branch_ref(root, branch, cfg):
    """The full ref of a run branch. RunError unless it is a branch name that is not protected."""
    if not manifest_mod._is_ref_name(branch) or branch.lower().startswith("refs/"):
        raise RunError(f"{clean_text(branch)} is not a branch name")
    ref = gitpolicy.HEADS + branch
    try:
        protected = gitpolicy.Branches(gitscan.Git(cwd=root), cfg["git"]).protects(ref)
    except gitscan.ScanError as exc:
        raise RunError(str(exc)) from None
    if protected:
        raise RunError(f"{clean_text(branch)} is a protected branch")
    return ref


def check_new_branch(root, ref):
    if git_text(root, "for-each-ref", "--format=%(refname)", ref, ref + "/")[1]:
        raise RunError(f"{clean_text(ref)} exists already")


def check_worktree_root(path, root, env):
    """The folder for run worktrees. It must not lie in, or hold, anything a run could disturb."""
    path = Path(os.path.realpath(os.path.expanduser(str(path))))
    for what, other in (("the repository", root), ("the state directory", config.state_root(env)),
                        ("the config directory", config.config_path(env).parent),
                        ("the agentsitter package", lanes.PACKAGE_DIR)):
        if lanes._is_under(path, other, strict=False) or lanes._is_under(other, path, strict=False):
            raise RunError(f"the worktree root {clean_text(str(path), 400)} overlaps {what}; choose another "
                           "with --worktree-root")
    return path


# ---- the builder and the reviewers -------------------------------------------------

def _covers(matcher, tools):
    if matcher in (None, "", "*"):
        return True
    try:
        return isinstance(matcher, str) and all(re.fullmatch(matcher, tool) for tool in tools)
    except re.error:
        return False


def _wires_the_hook(path, tools):
    try:
        raw = manifest_mod.read_regular_file(os.path.realpath(str(path)), 4 * 1024 * 1024)
        found = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(found, dict) or found.get("disableAllHooks") or not isinstance(found.get("hooks"), dict):
        return False
    entries = found["hooks"].get("PreToolUse")
    return isinstance(entries, list) and any(
        isinstance(entry, dict) and _covers(entry.get("matcher"), tools) and isinstance(entry.get("hooks"), list)
        and any(isinstance(hook, dict) and hook.get("type") == "command" and isinstance(hook.get("command"), str)
                and HOOK_COMMAND.match(hook["command"]) for hook in entry["hooks"])
        for entry in entries)


def harness_hook(family, cfg, env):
    """How we know that the builder's harness calls the agent hook. RunError when we do not.

    Only the settings of the user count: a project's own can be edited by an earlier task."""
    entry = cfg["supervise"]["builders"][family]
    if family in HARNESS_FILES and not any(word.split("=")[0] in HOOKLESS_OPTIONS for word in entry["command"]):
        variable, folder, name, tools = HARNESS_FILES[family]
        path = Path(env.get(variable) or config.home(env) / folder) / name
        if _wires_the_hook(path, tools):
            return f"found in {path.as_posix()}"
    if entry.get("harness_hooks") is True:
        return f"NOT CHECKED, declared by supervise.builders.{family}.harness_hooks"
    raise RunError(f"no `agentsitter hook agent` hook for {family} was found in its user settings, so its commands "
                   f"and edits would not be checked. Install it, or set supervise.builders.{family}.harness_hooks "
                   "to true if you have wired it in some other way")


def builder_command(family, cfg, env):
    """The builder's argument list, with its program resolved."""
    entry = cfg["supervise"]["builders"].get(family)
    if entry is None:
        raise RunError(f"supervise.builders.{family} is not configured")
    program = shutil.which(entry["command"][0], path=env.get("PATH"))
    if not program:
        raise RunError(f"the builder program {clean_text(entry['command'][0])} was not found")
    if program.lower().endswith((".cmd", ".bat")):
        # Windows runs such a file through cmd.exe, which reads the arguments again. They are
        # fixed words from the config; the prompt is never among them.
        if entry["prompt_mode"] != "stdin":
            raise RunError(f"{clean_text(program, 400)} is a batch file, which can only take its prompt on stdin")
        if any(CMD_SPECIAL.search(word) for word in entry["command"][1:]):
            raise RunError(f"{clean_text(program, 400)} is a batch file, and an argument holds a character that "
                           "cmd.exe would act on")
    return [os.path.abspath(program), *entry["command"][1:]]


def check_reviewers(plan, family, cfg, env):
    """{seat: advisor} for the seats the tasks use. Each must be of another family, and there to run."""
    found = {}
    try:
        consult.find_bash(cfg, env)
        for seat in sorted({task["seat"] for task in plan["tasks"]}):
            advisor, model, _ = consult.route(cfg, family, seat)
            if advisor == family or advisor not in consult.WRAPPERS:
                raise RunError(f"seat {seat} has no advisor of another family")
            program = ADVISOR_CLI[advisor]
            if advisor == "gemini":
                program = env.get("ASK_GEMINI_CLI") or program
                if not str(model or env.get("ASK_GEMINI_MODEL") or "").startswith("gemini-"):
                    raise RunError("the gemini advisor needs a gemini-* model (advisors.gemini.model)")
            if not shutil.which(program, path=env.get("PATH")):
                raise RunError(f"the {advisor} CLI for seat {seat} ({clean_text(program)}) was not found")
            found[seat] = advisor
    except consult.ConsultError as exc:
        raise RunError(str(exc)) from None
    return found


def git_warnings(root):
    """Git settings that can spoil an unattended run without being wrong."""
    def is_on(key):
        return git_text(root, "config", "--type=bool", "--get", key, ok=(0, 1))[1] == "true"
    warnings = []
    if os.name == "nt" and not is_on("core.longpaths"):
        warnings.append("core.longpaths is off: git commands of the builder may fail on long paths in the worktree")
    if is_on("commit.gpgsign"):
        warnings.append("commit.gpgsign is on: a signing key that asks for a passphrase will hold up every commit")
    return warnings


def load_plan(path, root, cfg, env):
    try:
        plan = manifest_mod.load_manifest(path, root, cfg, env)
    except manifest_mod.ManifestError as exc:
        raise RunError(str(exc)) from None
    for task in plan["tasks"]:
        if WINDOWS_DEVICE.fullmatch(task["id"]):
            raise RunError(f"task {task['id']}: Windows takes files of this name for a device, and the run names "
                           "files and refs after its tasks")
        if has_credential(task["title"]):
            raise RunError(f"task {task['id']}: the title looks like it holds a credential, and titles go into "
                           "commit messages")
    return plan


def check_verify_lanes(plan, worktree, cfg, env):
    try:
        manifest_mod.check_verify_lanes(plan, worktree, cfg, env)
    except manifest_mod.ManifestError as exc:
        raise RunError(str(exc)) from None
