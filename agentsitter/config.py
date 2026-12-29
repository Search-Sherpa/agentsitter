"""Configuration: built-in defaults merged with one user-level JSON file.

There is deliberately no per-repository config file. A file inside the working
tree is something the governed agent edits all day, so the rules, the budget
and the trust anchor live outside it.
"""

import copy
import json
import os
import re
from pathlib import Path

FAMILIES = ("claude", "gemini", "codex", "grok")
SEATS = ("architecture", "ux", "code", "tiebreak")
SYSTEM_TEMP = "<system-temp>"
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"})

DEFAULTS = {
    # Only the user configuration can select advisory operation.
    "mode": "governed",
    # Who signs approvals. `identity` is the principal in the allowed-signers file.
    "approver": {
        "name": "the approver",
        "identity": "approver",
        "allowed_signers": None,
        "signing_key": None,
    },
    "approval": {"namespace": "agentsitter", "ttl_seconds": 900},
    # Model family driving the session. Normally set per session through
    # AGENTSITTER_HOST_FAMILY; unknown means every consult fails closed.
    "host_family": None,
    # Environment variables that prove which family is running, when present.
    "family_markers": {"CLAUDECODE": "claude", "GEMINI_CLI": "gemini", "CODEX_THREAD_ID": "codex"},
    # A consult counts against `per_window` for `window_seconds`, or until the approver resets the
    # budget when that is null. Attempts at one decision always count until a reset.
    "budget": {"per_decision": 2, "per_window": 6, "window_seconds": None},
    # `model: null` means "use the CLI's own default model".
    "advisors": {
        "claude": {"model": None, "timeout": 180},
        "gemini": {"model": None, "timeout": 360},
        "codex": {"model": None, "timeout": 600},
        "grok": {"model": None, "timeout": 900},
    },
    # seats[builder family][seat] -> which advisor family answers.
    # A seat may also carry its own "model" and "timeout".
    "seats": {
        "claude": {
            "architecture": {"advisor": "gemini"},
            "ux": {"advisor": "gemini"},
            "code": {"advisor": "codex"},
            "tiebreak": {"advisor": "grok"},
        },
        "gemini": {
            "architecture": {"advisor": "claude"},
            "ux": {"advisor": "claude"},
            "code": {"advisor": "codex"},
            "tiebreak": {"advisor": "grok"},
        },
        "codex": {
            "architecture": {"advisor": "claude"},
            "ux": {"advisor": "gemini"},
            "code": {"advisor": "grok"},
            "tiebreak": {"advisor": "gemini"},
        },
        "grok": {
            "architecture": {"advisor": "claude"},
            "ux": {"advisor": "gemini"},
            "code": {"advisor": "codex"},
            "tiebreak": {"advisor": "gemini"},
        },
    },
    # Directory names that count as disposable anywhere below the project root.
    "scratch_dirs": [
        "scratch", "tmp", ".tmp", "temp", "node_modules", "dist", "build", "out",
        "target", "coverage", "__pycache__", ".pytest_cache", ".mypy_cache",
        ".ruff_cache", ".next", ".cache",
    ],
    # Absolute directories whose contents are disposable.
    "scratch_roots": [SYSTEM_TEMP],
    # When a finished change set is big or touches sensitive paths, it is lane 2.
    "changeset": {
        "max_files": 8,
        "max_lines": 300,
        "sensitive_paths": [
            r"(^|/)migrations?/", r"(^|/)schema\.", r"(^|/)\.github/workflows/",
            r"(^|/)Dockerfile", r"(^|/)docker-compose", r"\.tf$",
            r"(^|/)(auth|security|crypto|payments?|billing)(/|\.|_)",
            r"(^|/)(package\.json|pyproject\.toml|requirements[^/]*\.txt|Cargo\.toml|go\.mod|Gemfile|composer\.json)$",
        ],
    },
    "rules": {"extra": [], "disable": []},
    # Opt-in autonomy for plain git work. Off by default: every commit and push is
    # lane 3. When on, our git hooks (never the shell rules) let a commit on a
    # feature branch and a non-force push of a feature branch to an allowed remote
    # through without a signed approval, after secret and size checks. Everything
    # else stays lane 3. Branch names are matched as full refs, ignoring case, and
    # may use shell-style wildcards (for example "release/*").
    "git": {
        "autonomous_feature_branch": False,
        "protected_branches": ["main", "master"],
        "allowed_remotes": ["origin"],
        "max_file_bytes": 5242880,
        # Main checkouts (absolute paths) in which the owner also waives the signature for
        # merging the remote default branch into a feature branch and for an independently
        # approved `gh pr merge`. Acts only while autonomous_feature_branch is on.
        "autonomous_repositories": [],
    },
    # Opt-in autonomous continuation loop (off until `agentsitter auto on`).
    "auto": {
        "max_nudges": 10,
        "max_stalled_nudges": 2,
        "max_question_blocks": 5,
        "default_ttl_seconds": 28800,
        "max_ttl_seconds": 604800,
        "block_ask_user": True,
        "question_tools": ["AskUserQuestion"],
        "plan_must_be_in_repo": True,
        "hook_timeout_seconds": 15,
    },
    # Host-side runs that a person starts with `agentsitter supervise`.
    "supervise": {
        "builder": None,
        "max_hours": 4.0,
        "max_consults": 20,
        "max_retries": 2,
        "max_infra_failures": 3,
        "backoff_base_seconds": 30,
        "backoff_cap_seconds": 300,
        "task_timeout_seconds": 1800,
        "verify_timeout_seconds": 300,
        "min_task_headroom_seconds": 120,
        "max_review_diff_bytes": 65536,
        "worktree_root": None,
        # How to start each builder CLI. The prompt never goes on the command line: it is
        # the CLI's standard input, or a file whose path is the last argument (`file_arg`).
        # `harness_hooks: true` is a person's word that the agent hook is wired in, for a
        # CLI whose settings cannot be checked. A family without an entry cannot build.
        "builders": {
            "claude": {"command": ["claude", "-p", "--permission-mode", "acceptEdits"],
                       "prompt_mode": "stdin", "harness_hooks": False},
            "codex": {"command": ["codex", "exec", "--sandbox", "workspace-write", "-"],
                      "prompt_mode": "stdin", "harness_hooks": False},
        },
    },
    # Regular expressions for paths (with forward slashes) that are lane 3 to edit
    # or to name in a shell command, on top of the config, the trust anchor, the
    # state, git hooks and this package. Add your harness's settings paths if they differ.
    "protected_paths": [r"\.claude/settings(?:\.local)?\.json", r"\.codex/(?:hooks\.json|config\.toml)$"],
    # Path to a POSIX bash for the advisor wrappers (found automatically if null).
    "bash": None,
}


class ConfigError(Exception):
    """The configuration is unusable. Callers fail closed on this."""


def defaults():
    return copy.deepcopy(DEFAULTS)


def merge(base, override):
    """Deep-merge two dicts into a new one. Lists and scalars are replaced."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def home(env=None):
    env = os.environ if env is None else env
    return Path(env.get("HOME") or env.get("USERPROFILE") or Path.home())


def config_path(env=None):
    env = os.environ if env is None else env
    explicit = env.get("AGENTSITTER_CONFIG")
    return Path(explicit) if explicit else home(env) / ".config" / "agentsitter" / "config.json"


def state_root(env=None):
    env = os.environ if env is None else env
    explicit = env.get("AGENTSITTER_STATE_DIR")
    return Path(explicit) if explicit else home(env) / ".local" / "state" / "agentsitter"


def allowed_signers_path(cfg, env=None):
    explicit = cfg["approver"].get("allowed_signers")
    if explicit:
        return Path(explicit).expanduser()
    return home(env) / ".config" / "agentsitter" / "allowed_signers"


REMOTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def validate_git(section):
    """The git section fails closed: a wrong shape is an error, never a silent default."""
    if not isinstance(section, dict):
        raise ConfigError("git must be an object")
    unknown = set(section) - set(DEFAULTS["git"])
    if unknown:
        raise ConfigError(f"unknown git keys: {', '.join(sorted(map(str, unknown)))}")
    if not isinstance(section["autonomous_feature_branch"], bool):
        raise ConfigError("git.autonomous_feature_branch must be true or false")
    size = section["max_file_bytes"]
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise ConfigError("git.max_file_bytes must be a positive integer")
    for key in ("protected_branches", "allowed_remotes"):
        names = section[key]
        if not isinstance(names, list) or not names:
            raise ConfigError(f"git.{key} must be a non-empty list of strings")
        for name in names:
            if not isinstance(name, str) or not name.strip() or name != name.strip():
                raise ConfigError(f"git.{key} holds an empty or badly spaced entry: {name!r}")
    for name in section["allowed_remotes"]:
        # A remote is allowed by name. A URL or a path is never a name, because git
        # tells the hook the URL in the name's place when a push names no remote.
        if not REMOTE_NAME.match(name) or ".." in name or name.endswith(("/", ".lock")):
            raise ConfigError(f"git.allowed_remotes entry {name!r} is not a plain remote name")
    for name in section["protected_branches"]:
        if any(ord(char) < 32 or char in " ~^:\\" for char in name):
            raise ConfigError(f"git.protected_branches entry {name!r} is not a branch name or pattern")
    folders = section["autonomous_repositories"]
    if not isinstance(folders, list):
        raise ConfigError("git.autonomous_repositories must be a list of absolute folder paths")
    for folder in folders:
        if not isinstance(folder, str) or not folder.strip() or folder != folder.strip():
            raise ConfigError(f"git.autonomous_repositories holds an empty or badly spaced entry: {folder!r}")
        # On Windows a path without a drive depends on the current one, so it is not absolute.
        if (not os.path.isabs(folder) or (os.name == "nt" and not os.path.splitdrive(folder)[0])
                or any(ord(char) < 32 or char in "*?" for char in folder)):
            raise ConfigError(f"git.autonomous_repositories entry {folder!r} is not one absolute folder path")


def _check_auto_int(section, key, minimum, maximum):
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or value > maximum:
        raise ConfigError(f"auto.{key} must be an integer between {minimum} and {maximum}")


def validate_auto(section):
    """The auto section fails closed: a wrong shape is an error, never a silent default."""
    if not isinstance(section, dict):
        raise ConfigError("auto must be an object")
    unknown = set(section) - set(DEFAULTS["auto"])
    if unknown:
        raise ConfigError(f"unknown auto keys: {', '.join(sorted(map(str, unknown)))}")
    missing = set(DEFAULTS["auto"]) - set(section)
    if missing:
        raise ConfigError(f"missing auto keys: {', '.join(sorted(missing))}")
    _check_auto_int(section, "max_nudges", 1, 100)
    _check_auto_int(section, "max_stalled_nudges", 1, 20)
    _check_auto_int(section, "max_question_blocks", 1, 50)
    _check_auto_int(section, "max_ttl_seconds", 1, 604800)
    _check_auto_int(section, "default_ttl_seconds", 1, section["max_ttl_seconds"])
    _check_auto_int(section, "hook_timeout_seconds", 1, 60)
    for key in ("block_ask_user", "plan_must_be_in_repo"):
        if not isinstance(section[key], bool):
            raise ConfigError(f"auto.{key} must be true or false")
    tools = section["question_tools"]
    if not isinstance(tools, list):
        raise ConfigError("auto.question_tools must be a list of non-empty strings")
    reserved = SHELL_TOOLS | EDIT_TOOLS
    for name in tools:
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ConfigError(f"auto.question_tools holds an empty or badly spaced entry: {name!r}")
        if name in reserved:
            raise ConfigError(f"auto.question_tools cannot overlap governed tools: {name!r}")


# Bounds of every whole-number supervise setting. The report counts attempts by max_retries.
MAX_RETRIES_RANGE = (0, 5)
SUPERVISE_INTS = {
    "max_consults": (1, 100), "max_retries": MAX_RETRIES_RANGE, "max_infra_failures": (1, 10),
    "backoff_base_seconds": (1, 600), "backoff_cap_seconds": (1, 3600), "task_timeout_seconds": (30, 14400),
    "verify_timeout_seconds": (5, 3600), "min_task_headroom_seconds": (0, 3600),
    "max_review_diff_bytes": (4096, 524288),
}
MAX_RUN_HOURS = 24
PROMPT_MODES = ("stdin", "file_arg")
MAX_WINDOW_SECONDS = 365 * 86400


def check_supervise_int(key, value):
    minimum, maximum = SUPERVISE_INTS[key]
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ConfigError(f"supervise.{key} must be an integer between {minimum} and {maximum}")


def check_max_hours(value):
    # The comparison is false for NaN, so NaN is refused as well.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_RUN_HOURS:
        raise ConfigError(f"supervise.max_hours must be a number above 0 and at most {MAX_RUN_HOURS}")


def _validate_builder(family, entry):
    where = f"supervise.builders.{family}"
    if family not in FAMILIES:
        raise ConfigError(f"supervise.builders names unknown family {family!r}")
    if not isinstance(entry, dict):
        raise ConfigError(f"{where} must be an object")
    unknown = set(entry) - {"command", "prompt_mode", "harness_hooks"}
    if unknown:
        raise ConfigError(f"unknown {where} keys: {', '.join(sorted(map(str, unknown)))}")
    command = entry.get("command")
    if not isinstance(command, list) or not command or not all(
            isinstance(word, str) and word.strip() and not any(ord(char) < 32 for char in word) for word in command):
        raise ConfigError(f"{where}.command must be a non-empty list of non-empty strings")
    if entry.get("prompt_mode") not in PROMPT_MODES:
        raise ConfigError(f"{where}.prompt_mode must be one of {', '.join(PROMPT_MODES)}")
    if not isinstance(entry.get("harness_hooks", False), bool):
        raise ConfigError(f"{where}.harness_hooks must be true or false")


def validate_supervise(section):
    """The supervise section fails closed: a wrong shape is an error, never a silent default."""
    if not isinstance(section, dict):
        raise ConfigError("supervise must be an object")
    unknown = set(section) - set(DEFAULTS["supervise"])
    if unknown:
        raise ConfigError(f"unknown supervise keys: {', '.join(sorted(map(str, unknown)))}")
    missing = set(DEFAULTS["supervise"]) - set(section)
    if missing:
        raise ConfigError(f"missing supervise keys: {', '.join(sorted(missing))}")
    if section["builder"] is not None and section["builder"] not in FAMILIES:
        raise ConfigError(f"supervise.builder must be one of {', '.join(FAMILIES)} or null")
    check_max_hours(section["max_hours"])
    for key in SUPERVISE_INTS:
        check_supervise_int(key, section[key])
    if section["backoff_cap_seconds"] < section["backoff_base_seconds"]:
        raise ConfigError("supervise.backoff_cap_seconds must not be below supervise.backoff_base_seconds")
    root = section["worktree_root"]
    if root is not None and (not isinstance(root, str) or not root.strip() or "\0" in root):
        raise ConfigError("supervise.worktree_root must be a path or null")
    if not isinstance(section["builders"], dict):
        raise ConfigError("supervise.builders must be an object")
    for family, entry in section["builders"].items():
        _validate_builder(family, entry)


def validate(cfg):
    if cfg["mode"] not in ("governed", "advisor-only"):
        raise ConfigError("mode must be governed or advisor-only")
    unknown = set(cfg) - set(DEFAULTS)
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")
    if cfg["host_family"] not in (None, *FAMILIES):
        raise ConfigError(f"host_family must be one of {FAMILIES} or null")
    for marker, family in cfg["family_markers"].items():
        if family not in FAMILIES:
            raise ConfigError(f"family_markers[{marker}] names unknown family {family!r}")
    for key in ("per_decision", "per_window"):
        if not isinstance(cfg["budget"].get(key), int) or cfg["budget"][key] < 1:
            raise ConfigError(f"budget.{key} must be a positive integer")
    seconds = cfg["budget"].get("window_seconds")
    if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= MAX_WINDOW_SECONDS):
        raise ConfigError(f"budget.window_seconds must be null or an integer between 1 and {MAX_WINDOW_SECONDS}")
    if not isinstance(cfg["approval"].get("ttl_seconds"), int) or cfg["approval"]["ttl_seconds"] < 1:
        raise ConfigError("approval.ttl_seconds must be a positive integer")
    for builder, seats in cfg["seats"].items():
        if builder not in FAMILIES:
            raise ConfigError(f"seats names unknown builder family {builder!r}")
        for seat, entry in seats.items():
            if seat not in SEATS:
                raise ConfigError(f"seats.{builder} names unknown seat {seat!r}")
            advisor = entry.get("advisor")
            if advisor not in FAMILIES:
                raise ConfigError(f"seats.{builder}.{seat} names unknown advisor {advisor!r}")
            if advisor == builder:
                raise ConfigError(f"seats.{builder}.{seat} routes a builder to its own family")
    validate_git(cfg["git"])
    validate_auto(cfg["auto"])
    validate_supervise(cfg["supervise"])
    if not isinstance(cfg["protected_paths"], list):
        raise ConfigError("protected_paths must be a list of regular expressions")
    for pattern in cfg["protected_paths"]:
        try:
            re.compile(pattern)
        except (re.error, TypeError) as exc:
            raise ConfigError(f"protected_paths: bad pattern {pattern!r}: {exc}") from exc
    for rule in cfg["rules"]["extra"]:
        if not isinstance(rule, dict) or not rule.get("id") or rule.get("lane") not in (2, 3):
            raise ConfigError("each extra rule needs an id and a lane of 2 or 3")
        for field in ("pattern", "unless"):
            if rule.get(field):
                try:
                    re.compile(rule[field])
                except re.error as exc:
                    raise ConfigError(f"rule {rule['id']}: bad {field}: {exc}") from exc
        if not rule.get("pattern"):
            raise ConfigError(f"rule {rule['id']}: pattern is required")
    return cfg


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError(f"duplicate config key: {key}")
        result[key] = value
    return result


def load(env=None):
    """Defaults, overlaid with the user config file when it exists."""
    env = os.environ if env is None else env
    cfg = defaults()
    path = config_path(env)
    if path.is_file():
        try:
            override = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        if not isinstance(override, dict):
            raise ConfigError(f"{path} must hold a JSON object")
        cfg = merge(cfg, override)
    elif env.get("AGENTSITTER_CONFIG"):
        raise ConfigError(f"AGENTSITTER_CONFIG points at a missing file: {path}")
    try:
        validate(cfg)
        if cfg["mode"] == "advisor-only":
            if env.get("AGENTSITTER_SUPERVISE_RUN"):
                raise ConfigError("supervised sessions require governed mode")
            if path != home(env) / ".config" / "agentsitter" / "config.json":
                raise ConfigError("advisor-only requires the standard user config path")
        return cfg
    except (AttributeError, KeyError, TypeError) as exc:
        # A section of the wrong type (null, a list, a string) surfaces here.
        raise ConfigError(f"{path} has a section of the wrong shape: {exc}") from exc
