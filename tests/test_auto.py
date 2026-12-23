"""Phase 2 autonomous continuation engine tests: config, CLI, hooks, plans, and circuit breakers."""

import hashlib
import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import auto, cli, codes, config, enforce, gate, hooks, lanes, state

from . import helpers

BLOCK = 2  # agent-harness hook protocol: exit 2 blocks and shows stderr to the agent
APPROVE_RE = re.compile(r"agentsitter approve ([0-9a-f]{16})")
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class AutoTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.key, public = helpers.make_key(self.tmp, "approver_key")
        self.anchor = helpers.trust(self.tmp, public)
        self.repo = helpers.make_repo(self.tmp / "repo")
        self.brief = self.tmp / "brief.md"
        self.brief.write_text("Question: is this change set safe to finish?\n", encoding="utf-8")
        self.configure()

    def tearDown(self):
        self._tmp.cleanup()

    def configure(self, override=None, stub_mode="verdict"):
        self.override = config.merge({
            "approver": {"allowed_signers": str(self.anchor)},
            "advisors": {"gemini": {"model": "gemini-test-model"}},
            "changeset": {"max_files": 3},
            "scratch_roots": [],
        }, override or {})
        self.env = helpers.base_env(self.tmp, config=self.override, family="claude", stub_mode=stub_mode)
        self.cfg = config.merge(config.defaults(), self.override)
        self.state = state.for_project(lanes.project_root(self.repo), self.env)

    def cli(self, *args, env=None, stdin=None, cwd=None):
        return helpers.cli(list(args), env or self.env, cwd or self.repo, stdin=stdin)

    def hook(self, payload, env=None, cwd=None):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return self.cli("hook", "agent", env=env, stdin=text, cwd=cwd)

    def pre_tool(self, tool, session_id="sess-1", env=None, cwd=None, **tool_input):
        payload = {
            "cwd": str(cwd or self.repo),
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": tool_input,
        }
        if session_id is not None:
            payload["session_id"] = session_id
        return self.hook(payload, env=env, cwd=cwd)

    def stop(self, session_id="sess-1", active=False, env=None, cwd=None):
        payload = {
            "cwd": str(cwd or self.repo),
            "hook_event_name": "Stop",
            "stop_hook_active": active,
        }
        if session_id is not None:
            payload["session_id"] = session_id
        return self.hook(payload, env=env, cwd=cwd)

    def write_plan(self, content, name="PLAN.md", repo=None):
        target = (repo or self.repo) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        return target

    def read_auto_doc(self):
        return json.loads((self.state.root / "auto.json").read_text(encoding="utf-8"))

    def write_auto_doc(self, doc):
        self.state.root.mkdir(parents=True, exist_ok=True)
        with open(self.state.root / "auto.json", "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(doc, indent=2, sort_keys=True) + "\n")

    def add_files(self, count, prefix="file"):
        for idx in range(count):
            (self.repo / f"{prefix}{idx}.txt").write_text(f"line {idx}\n", encoding="utf-8")


class AutoConfigTest(unittest.TestCase):
    def merged(self, auto_override):
        return config.merge(config.defaults(), {"auto": auto_override})

    def test_valid_defaults_and_overrides_pass(self):
        cfg = config.validate(config.defaults())
        self.assertEqual(cfg["auto"]["question_tools"], ["AskUserQuestion"])
        self.assertTrue(cfg["auto"]["block_ask_user"])
        self.assertTrue(cfg["auto"]["plan_must_be_in_repo"])

        overridden = config.validate(self.merged({
            "max_nudges": 50,
            "max_stalled_nudges": 5,
            "max_question_blocks": 10,
            "max_ttl_seconds": 3600,
            "default_ttl_seconds": 1800,
            "block_ask_user": False,
            "question_tools": ["AskUserQuestion", "ExitPlanMode"],
            "plan_must_be_in_repo": False,
            "hook_timeout_seconds": 30,
        }))
        self.assertEqual(overridden["auto"]["max_nudges"], 50)
        self.assertEqual(overridden["auto"]["question_tools"], ["AskUserQuestion", "ExitPlanMode"])
        self.assertFalse(overridden["auto"]["block_ask_user"])
        self.assertFalse(overridden["auto"]["plan_must_be_in_repo"])

    def test_rejects_unknown_missing_and_non_object(self):
        with self.assertRaises(config.ConfigError):
            config.validate(self.merged({"unknown_flag": True}))
        for bad in ([], "on", None, 42):
            with self.subTest(bad=bad):
                cfg = config.defaults()
                cfg["auto"] = bad
                with self.assertRaises(config.ConfigError):
                    config.validate(cfg)
        incomplete = dict(config.defaults()["auto"])
        del incomplete["max_nudges"]
        with self.assertRaises(config.ConfigError):
            config.validate_auto(incomplete)

    def test_rejects_bool_as_int_and_out_of_range_caps(self):
        int_fields = (
            "max_nudges",
            "max_stalled_nudges",
            "max_question_blocks",
            "default_ttl_seconds",
            "max_ttl_seconds",
            "hook_timeout_seconds",
        )
        for field in int_fields:
            for bad in (True, False, 0, -1, "5"):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(config.ConfigError):
                        config.validate(self.merged({field: bad}))

        over_caps = {
            "max_nudges": 101,
            "max_stalled_nudges": 21,
            "max_question_blocks": 51,
            "max_ttl_seconds": 604801,
            "hook_timeout_seconds": 61,
        }
        for field, bad in over_caps.items():
            with self.subTest(field=field, bad=bad):
                with self.assertRaises(config.ConfigError):
                    config.validate(self.merged({field: bad}))

        with self.assertRaises(config.ConfigError):
            config.validate(self.merged({"max_ttl_seconds": 100, "default_ttl_seconds": 101}))

    def test_rejects_non_bool_flags(self):
        for field in ("block_ask_user", "plan_must_be_in_repo"):
            for bad in (1, 0, "true", None):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(config.ConfigError):
                        config.validate(self.merged({field: bad}))

    def test_rejects_empty_non_string_and_overlapping_question_tools(self):
        for bad in ("AskUserQuestion", None, [""], ["   "], [" AskUserQuestion "], [123], [None]):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError):
                    config.validate(self.merged({"question_tools": bad}))
        for reserved in sorted(config.SHELL_TOOLS | config.EDIT_TOOLS):
            with self.subTest(reserved=reserved):
                with self.assertRaises(config.ConfigError):
                    config.validate(self.merged({"question_tools": ["AskUserQuestion", reserved]}))


class AutoCliAndSelfProtectionTest(AutoTestBase):
    def test_auto_on_and_off_refused_under_session_markers_and_non_tty(self):
        cases = (
            ("CLAUDECODE", {"CLAUDECODE": "1"}, None),
            ("ADVISOR_DEPTH", {"ADVISOR_DEPTH": "1"}, None),
            ("stdin is not a terminal", {}, None),  # the null device: NUL on Windows
            ("stdin is not a terminal", {}, ""),  # a pipe
        )
        for expected_fragment, extra_env, stdin in cases:
            for action_args in (["auto", "on", "--ttl", "60"], ["auto", "off"]):
                with self.subTest(reason=expected_fragment, action=action_args,
                                  stdin="null device" if stdin is None else "pipe"):
                    env = dict(self.env)
                    env.update(extra_env)
                    done = self.cli(*action_args, env=env, stdin=stdin)
                    self.assertEqual(done.returncode, codes.APPROVE_REFUSED, done.stderr)
                    self.assertIn(expected_fragment, done.stderr)
                    self.assertFalse((self.state.root / "auto.json").exists())

    def test_auto_on_and_off_succeed_with_tty_and_no_markers(self):
        done = helpers.cli_at_terminal(["auto", "on", "--ttl", "120"], self.env, self.repo)
        self.assertEqual(done.returncode, codes.OK, done.stderr)
        self.assertIn("Autonomous continuation enabled", done.stdout)

        done = helpers.cli_at_terminal(["auto", "off"], self.env, self.repo)
        self.assertEqual(done.returncode, codes.OK, done.stderr)
        self.assertIn("Autonomous continuation disabled", done.stdout)

    def test_a_stdin_that_cannot_be_checked_is_not_a_terminal(self):
        cfg = config.defaults()
        closed = io.StringIO()
        closed.close()
        unreadable = mock.Mock()
        unreadable.isatty.side_effect = OSError("bad handle")
        cases = {"missing": None, "closed": closed, "unreadable": unreadable}
        if os.name == "nt":
            # Claims to be a terminal, but has no handle to ask the console about.
            no_handle = mock.Mock()
            no_handle.isatty.return_value = True
            no_handle.fileno.side_effect = OSError("no handle")
            cases["no handle"] = no_handle
        with mock.patch.dict(os.environ, self.env, clear=True):
            for name, stdin in cases.items():
                with self.subTest(stdin=name), mock.patch.object(cli.sys, "stdin", stdin):
                    self.assertEqual(cli._agent_session_reason(cfg), "stdin is not a terminal")

    def test_auto_status_and_json_work_inside_agent_sessions(self):
        agent_env = dict(self.env, CLAUDECODE="1", ADVISOR_DEPTH="1")

        off_txt = self.cli("auto", "status", env=agent_env)
        self.assertEqual(off_txt.returncode, codes.OK, off_txt.stderr)
        self.assertIn("off", off_txt.stdout.lower())

        off_json = self.cli("auto", "status", "--json", env=agent_env)
        self.assertEqual(off_json.returncode, codes.OK, off_json.stderr)
        self.assertEqual(json.loads(off_json.stdout), {"enabled": False, "status": "off"})

        plan = self.write_plan("- [ ] Task one\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        on_txt = self.cli("auto", "status", env=agent_env)
        self.assertEqual(on_txt.returncode, codes.OK, on_txt.stderr)
        self.assertIn("plan PLAN.md", on_txt.stdout)

        on_json = self.cli("auto", "status", "--json", env=agent_env)
        self.assertEqual(on_json.returncode, codes.OK, on_json.stderr)
        info = json.loads(on_json.stdout)
        self.assertTrue(info["enabled"])
        self.assertEqual(info["status"], "on")
        self.assertEqual(info["plan"], "PLAN.md")
        self.assertGreater(info["remaining_seconds"], 0)

        doc = self.read_auto_doc()
        doc["enabled_at"] -= 700
        doc["expires_at"] = doc["enabled_at"] + 600
        self.write_auto_doc(doc)
        exp_json = self.cli("auto", "status", "--json", env=agent_env)
        self.assertEqual(exp_json.returncode, codes.OK, exp_json.stderr)
        self.assertEqual(json.loads(exp_json.stdout)["status"], "expired")

    def test_governance_auto_rule_blocks_mutations_without_opening_request_and_keeps_status_lane_1(self):
        blocked_cmds = (
            "agentsitter auto on",
            "agentsitter auto off",
            "agentsitter.exe auto --plan x on",
            "python -m agentsitter auto off",
            "agent-babysitter auto on",
        )
        for cmd in blocked_cmds:
            with self.subTest(cmd=cmd):
                res = lanes.classify(cmd, self.repo, self.cfg, env=self.env)
                self.assertEqual(res.lane, 3)
                self.assertTrue(any(m.rule_id == "governance-auto" and m.terminal_only for m in res.matches))

                checked = self.cli("check", "--", cmd)
                self.assertEqual(checked.returncode, codes.APPROVE_REFUSED, checked.stderr)
                self.assertIsNone(APPROVE_RE.search(checked.stdout + checked.stderr))

                hooked = self.pre_tool("Bash", command=cmd)
                self.assertEqual(hooked.returncode, BLOCK, hooked.stderr)
                self.assertIsNone(APPROVE_RE.search(hooked.stderr))

        self.assertEqual(gate.pending(self.state), [])

        for allowed_cmd in ("agentsitter auto status", "agentsitter auto status --json",
                            "python -m agentsitter auto status"):
            with self.subTest(allowed=allowed_cmd):
                res = lanes.classify(allowed_cmd, self.repo, self.cfg, env=self.env)
                self.assertEqual(res.lane, 1, res)
                self.assertEqual(self.cli("check", "--", allowed_cmd).returncode, codes.OK)
                self.assertEqual(self.pre_tool("Bash", command=allowed_cmd).returncode, 0)

    def test_custom_state_dir_is_protected_in_shell_commands_and_edits(self):
        custom_state = Path(self.env["AGENTSITTER_STATE_DIR"])
        auto_file = (custom_state / "auto.json").as_posix()
        for cmd in (f"cat {auto_file}", f"rm -rf {custom_state.as_posix()}"):
            with self.subTest(cmd=cmd):
                res = lanes.classify(cmd, self.repo, self.cfg, env=self.env)
                self.assertEqual(res.lane, 3)
                self.assertTrue(any(m.rule_id == "governance-state" for m in res.matches), res.matches)
                done = self.pre_tool("Bash", command=cmd)
                self.assertEqual(done.returncode, BLOCK, done.stderr)
        write_done = self.pre_tool("Write", file_path=str(self.state.root / "auto.json"), content="{}")
        self.assertEqual(write_done.returncode, BLOCK, write_done.stderr)

    def test_custom_state_dir_relative_and_symlink_protected_as_lane_3(self):
        custom_state = Path(self.env["AGENTSITTER_STATE_DIR"])
        custom_state.mkdir(parents=True, exist_ok=True)
        rel_state = os.path.relpath(str(custom_state), str(self.repo)).replace("\\", "/")
        rel_cmds = (
            f"rm -rf {rel_state}/auto.json",
            f"cat < {rel_state}/auto.json",
            f"python script.py --out={rel_state}/auto.json",
            f"Remove-Item -Path:{rel_state}/auto.json",
        )
        for cmd in rel_cmds:
            with self.subTest(cmd=cmd):
                res = lanes.classify(cmd, self.repo, self.cfg, env=self.env)
                self.assertEqual(res.lane, 3, res)
                self.assertTrue(any(m.rule_id == "governance-state" for m in res.matches), res.matches)
                done = self.pre_tool("Bash", command=cmd)
                self.assertEqual(done.returncode, BLOCK, done.stderr)

        alias = self.repo / "state-alias"
        try:
            os.symlink(custom_state, alias, target_is_directory=True)
        except (OSError, NotImplementedError):
            return
        try:
            for cmd in ("cat state-alias/auto.json", "rm -rf state-alias"):
                with self.subTest(alias_cmd=cmd):
                    res = lanes.classify(cmd, self.repo, self.cfg, env=self.env)
                    self.assertEqual(res.lane, 3, res)
                    self.assertTrue(any(m.rule_id == "governance-state" for m in res.matches), res.matches)
                    done = self.pre_tool("Bash", command=cmd)
                    self.assertEqual(done.returncode, BLOCK, done.stderr)
        finally:
            alias.unlink(missing_ok=True)


class QuestionToolsTest(AutoTestBase):
    def test_question_allowed_when_off_expired_other_session_or_allow_ask_user(self):
        self.assertEqual(self.pre_tool("AskUserQuestion", question="proceed?").returncode, 0)

        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        doc = self.read_auto_doc()
        doc["enabled_at"] -= 700
        doc["expires_at"] = doc["enabled_at"] + 600
        self.write_auto_doc(doc)
        self.assertEqual(self.pre_tool("AskUserQuestion", question="expired?").returncode, 0)
        expired_doc = self.read_auto_doc()
        self.assertFalse(expired_doc["enabled"])
        self.assertEqual(expired_doc["ended_reason"], "expired")

        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        self.assertEqual(self.pre_tool("Bash", session_id="sess-owner", command="git status").returncode, 0)
        self.assertEqual(
            self.pre_tool("AskUserQuestion", session_id="sess-other", question="other?").returncode, 0
        )
        self.assertEqual(self.read_auto_doc()["question_blocks"], 0)

        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, allow_ask_user=True)
        self.assertEqual(
            self.pre_tool("AskUserQuestion", session_id="sess-allow", question="allowed?").returncode, 0
        )
        self.assertEqual(self.read_auto_doc()["session_id"], "sess-allow")

    def test_question_blocked_audits_hash_only_never_raw_text(self):
        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        secret_q = "SENSITIVE_QUESTION_TEXT_NEVER_LOG_ME"
        tool_input = {"questions": [{"question": secret_q}]}
        done = self.pre_tool("AskUserQuestion", **tool_input)
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("AskUserQuestion is blocked (1/5)", done.stderr)

        audit_text = (self.state.root / "audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret_q, audit_text)
        self.assertNotIn(secret_q, (self.state.root / "auto.json").read_text(encoding="utf-8"))
        records = self.state.records("audit")
        blocked = [r for r in records if r.get("event") == "ask-user-blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["tool"], "AskUserQuestion")
        self.assertEqual(blocked[0]["input_sha256"], gate.detail_digest(tool_input))

    def test_max_question_blocks_circuit_breaker(self):
        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(
            self.state, self.cfg, self.repo, self.repo,
            plan=str(plan), ttl=600, max_question_blocks=2,
        )
        self.assertEqual(self.pre_tool("AskUserQuestion", q="1").returncode, BLOCK)
        self.assertEqual(self.pre_tool("AskUserQuestion", q="2").returncode, BLOCK)
        third = self.pre_tool("AskUserQuestion", q="3")
        self.assertEqual(third.returncode, 0, third.stderr)
        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "max-question-blocks-reached")

    def test_custom_question_tools_respected(self):
        self.configure({"auto": {"question_tools": ["AskUserQuestion", "ExitPlanMode"]}})
        self.assertEqual(self.pre_tool("ExitPlanMode", plan="x").returncode, 0)
        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        done = self.pre_tool("ExitPlanMode", plan="x")
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertIn("ExitPlanMode is blocked", done.stderr)


class SessionBindingTest(AutoTestBase):
    def test_early_binding_on_first_pre_tool_use_and_isolation(self):
        plan = self.write_plan("- [ ] Unchecked task\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        self.assertEqual(self.read_auto_doc()["session_id"], "")

        self.assertEqual(self.pre_tool("Bash", session_id="sess-bound", command="git status").returncode, 0)
        self.assertEqual(self.read_auto_doc()["session_id"], "sess-bound")

        for bad_sid in ("sess-other", "", None, 123, ["sess-bound"]):
            with self.subTest(session_id=bad_sid):
                q = self.pre_tool("AskUserQuestion", session_id=bad_sid, q="hi")
                self.assertEqual(q.returncode, 0, q.stderr)
                s = self.stop(session_id=bad_sid)
                self.assertEqual(s.returncode, 0, s.stderr)

        self.assertEqual(self.read_auto_doc()["nudges"], 0)
        self.assertEqual(self.stop(session_id="sess-bound").returncode, BLOCK)

    def test_binding_on_first_stop(self):
        plan = self.write_plan("- [ ] Unchecked task\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        done = self.stop(session_id="sess-stop-first")
        self.assertEqual(done.returncode, BLOCK, done.stderr)
        self.assertEqual(self.read_auto_doc()["session_id"], "sess-stop-first")


class BoundPlanAndBlockedLane3Test(AutoTestBase):
    def test_ignores_checkboxes_inside_fenced_code_blocks(self):
        plan = self.write_plan(
            "# Plan\n"
            "- [ ] Real task\n"
            "```markdown\n"
            "- [ ] Fake backtick task\n"
            "```\n"
            "~~~\n"
            "- [ ] Fake tilde task\n"
            "~~~\n"
        )
        tasks = auto.parse_plan(plan.read_text(encoding="utf-8"))
        self.assertEqual([t["text"] for t in tasks], ["Real task"])

        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        self.write_plan(
            "# Plan\n"
            "- [x] Real task\n"
            "```markdown\n"
            "- [ ] Fake backtick task\n"
            "```\n"
            "~~~\n"
            "- [ ] Fake tilde task\n"
            "~~~\n"
        )
        done = self.stop()
        self.assertEqual(done.returncode, 0, done.stderr)
        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "completed")

    def test_unchecked_plan_tasks_block_then_auto_disable_on_completion(self):
        plan = self.write_plan("- [ ] First\n- [ ] Second\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)

        s1 = self.stop()
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("2 unblocked plan task(s) remain (0/2 checked", s1.stderr)

        self.write_plan("- [x] First\n- [ ] Second\n")
        s2 = self.stop()
        self.assertEqual(s2.returncode, BLOCK, s2.stderr)
        self.assertIn("1 unblocked plan task(s) remain (1/2 checked", s2.stderr)

        self.write_plan("- [x] First\n- [x] Second\n")
        s3 = self.stop()
        self.assertEqual(s3.returncode, 0, s3.stderr)
        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "completed")

    def test_blocked_lane3_rejects_fake_stale_unrecorded_approved_spent_and_duplicate(self):
        plan = self.write_plan("- [ ] Placeholder\n")
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        enabled_at = doc["enabled_at"]

        # 1. Fake id
        fake_id = "0123456789abcdef"

        # 2. Stale request (requested_at < enabled_at, even if listed in opened_requests)
        stale_id = gate.open_request(self.state, {"kind": "command", "command": "stale", "cwd": str(self.repo)})
        stale_req_path = self.state.approvals / f"{stale_id}.request.json"
        stale_doc = json.loads(stale_req_path.read_text(encoding="utf-8"))
        stale_doc["requested_at"] = enabled_at - 100
        stale_req_path.write_bytes(gate.canonical(stale_doc))

        # 3. Unrecorded request (valid request on disk with requested_at >= enabled_at, not in opened_requests)
        unrecorded_id = gate.open_request(
            self.state, {"kind": "command", "command": "unrecorded", "cwd": str(self.repo)}
        )

        # 4. Already-approved request (opened via hook so recorded, then signed)
        r_approved = self.pre_tool("Bash", command="npm publish")
        self.assertEqual(r_approved.returncode, BLOCK)
        approved_id = APPROVE_RE.search(r_approved.stderr).group(1)
        gate.sign(self.state, approved_id, self.key, self.cfg)

        # 5. Already-spent request (opened, signed, then consumed)
        r_spent = self.pre_tool("Bash", command="docker push registry.example.com/app")
        self.assertEqual(r_spent.returncode, BLOCK)
        spent_id = APPROVE_RE.search(r_spent.stderr).group(1)
        gate.sign(self.state, spent_id, self.key, self.cfg)
        self.assertEqual(self.pre_tool("Bash", command="docker push registry.example.com/app").returncode, 0)

        # 6. Genuine unapproved request reused twice
        r_genuine = self.pre_tool("Bash", command="terraform apply")
        self.assertEqual(r_genuine.returncode, BLOCK)
        genuine_id = APPROVE_RE.search(r_genuine.stderr).group(1)

        # Inject stale_id into opened_requests to verify requested_at >= enabled_at is still enforced.
        cur = self.read_auto_doc()
        cur["opened_requests"].append(stale_id)
        self.write_auto_doc(cur)

        bad_cases = (
            ("fake", fake_id),
            ("stale", stale_id),
            ("unrecorded", unrecorded_id),
            ("approved", approved_id),
            ("spent", spent_id),
        )
        for label, bad_id in bad_cases:
            with self.subTest(case=label):
                self.write_plan(f"- [ ] Blocked task BLOCKED_LANE_3({bad_id})\n")
                res = self.stop()
                self.assertEqual(res.returncode, BLOCK, f"{label} should not unblock Stop: {res.stderr}")
                self.assertTrue(self.read_auto_doc()["enabled"])

        # Duplicate reuse: first task consumes genuine_id, second task reusing genuine_id stays unblocked.
        self.write_plan(
            f"- [ ] First blocked BLOCKED_LANE_3({genuine_id})\n"
            f"- [ ] Second duplicate BLOCKED_LANE_3({genuine_id})\n"
        )
        dup = self.stop()
        self.assertEqual(dup.returncode, BLOCK, dup.stderr)
        self.assertIn("1 unblocked plan task(s) remain", dup.stderr)

    def test_blocked_lane3_accepts_genuine_request_and_sanitizes_audit_summary(self):
        self.assertEqual(auto.sanitize_summary("https://user:secret@example.invalid/a\n\x07\x7f\x9fok"),
                         "https://***@example.invalid/a ok")

        plan = self.write_plan("- [ ] Done task\n- [ ] Publish\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)

        cmd = "curl -X POST https://alice:topsecret@example.invalid/hook -d 'x\n\x07=1'"
        blocked = self.pre_tool("Bash", command=cmd)
        self.assertEqual(blocked.returncode, BLOCK, blocked.stderr)
        req_id = APPROVE_RE.search(blocked.stderr).group(1)

        self.write_plan(f"- [x] Done task\n- [ ] Publish BLOCKED_LANE_3({req_id})\n")
        done = self.stop()
        self.assertEqual(done.returncode, 0, done.stderr)

        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "blocked-lane3")

        auto_off = [r for r in self.state.records("audit") if r.get("event") == "auto-off"]
        self.assertEqual(len(auto_off), 1)
        blockers = auto_off[0]["blockers"]
        self.assertEqual(len(blockers), 1)
        self.assertEqual(blockers[0]["id"], req_id)
        summary = blockers[0]["summary"]
        self.assertIn("https://***@example.invalid/hook", summary)
        self.assertNotIn("topsecret", summary)
        self.assertFalse(any(ord(ch) < 32 or ord(ch) == 127 or 0x80 <= ord(ch) <= 0x9F for ch in summary))

    def test_expired_and_spent_approval_is_not_valid_blocker(self):
        plan = self.write_plan("- [ ] Publish\n")
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=3600)

        blocked = self.pre_tool("Bash", command="npm publish")
        self.assertEqual(blocked.returncode, BLOCK, blocked.stderr)
        req_id = APPROVE_RE.search(blocked.stderr).group(1)

        gate.sign(self.state, req_id, self.key, self.cfg)
        self.assertEqual(self.pre_tool("Bash", command="npm publish").returncode, 0)

        self.write_plan(f"- [ ] Publish BLOCKED_LANE_3({req_id})\n")
        future = int(time.time()) + self.cfg["approval"]["ttl_seconds"] + 60
        action = gate.load_request(self.state, req_id)["action"]
        with mock.patch.object(gate.time, "time", return_value=future):
            verdict = gate.verify(self.state, action, self.cfg, self.env, consume=False)
            self.assertEqual((verdict.ok, verdict.code), (False, "invalid"))
            result = auto.on_stop(
                {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "sess-1"},
                self.cfg, self.env, self.state,
            )
        self.assertIsNotNone(result)
        self.assertEqual(result[0], BLOCK, result)
        self.assertIn("1 unblocked plan task(s) remain", result[1])
        self.assertTrue(self.read_auto_doc()["enabled"])

    def test_reports_task_delta_without_hard_blocking(self):
        plan = self.write_plan("- [ ] Task alpha\n- [ ] Task beta\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)

        self.write_plan("- [x] Task alpha revised\n- [ ] Task beta\n")
        nudged = self.stop()
        self.assertEqual(nudged.returncode, BLOCK, nudged.stderr)
        self.assertIn("1 task(s) from the initial plan are missing or altered", nudged.stderr)

        self.write_plan("- [x] Task alpha revised\n- [x] Task beta\n")
        finished = self.stop()
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "completed")

    def test_missing_or_symlink_plan_bounded_by_max_stalled_nudges(self):
        outside = self.tmp / "outside-plan.md"
        outside.write_text("- [ ] Outside task\n", encoding="utf-8")

        with self.assertRaises(auto.PlanError):
            auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(outside), ttl=600)

        # plan_must_be_in_repo=False permits outside plan
        permissive = config.merge(self.cfg, {"auto": {"plan_must_be_in_repo": False}})
        doc_out = auto.enable(self.state, permissive, self.repo, self.repo, plan=str(outside), ttl=600)
        self.assertTrue(doc_out["enabled"])
        auto.disable(self.state, reason="reset")

        # Symlink test (skip only if OS account cannot create symlinks)
        link_plan = self.repo / "linked-plan.md"
        symlink_ok = True
        try:
            os.symlink(outside, link_plan)
        except (OSError, NotImplementedError):
            symlink_ok = False
        if symlink_ok:
            with self.assertRaises(auto.PlanError):
                auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(link_plan), ttl=600)
            link_plan.unlink()

        # Missing plan after enable is bounded by max_stalled_nudges:
        # s1 sees plan change (present -> missing, stalled=0), s2 stalls once (1), s3 trips (2).
        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_stalled=2)
        plan.unlink()

        s1 = self.stop()
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("cannot read bound plan", s1.stderr)
        s2 = self.stop()
        self.assertEqual(s2.returncode, BLOCK, s2.stderr)
        s3 = self.stop()
        self.assertEqual(s3.returncode, 0, s3.stderr)
        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "no-progress-circuit-breaker")

        # Symlink escaping repo after enable is also bounded by max_stalled_nudges.
        if symlink_ok:
            plan2 = self.write_plan("- [ ] Task B\n", name="PLAN2.md")
            auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan2), ttl=600, max_stalled=2)
            plan2.unlink()
            os.symlink(outside, plan2)
            self.assertEqual(self.stop().returncode, BLOCK)
            self.assertEqual(self.stop().returncode, BLOCK)
            self.assertEqual(self.stop().returncode, 0)
            self.assertEqual(self.read_auto_doc()["ended_reason"], "no-progress-circuit-breaker")

    def test_deleting_all_checklist_items_is_plan_error_bounded_by_stall_breaker(self):
        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_stalled=2)

        # Deleting every checklist line must NOT treat the plan as completed.
        self.write_plan("# Plan\n\nAll checklist items removed.\n")

        s1 = self.stop(active=False)
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("cannot read bound plan", s1.stderr)
        self.assertIn("plan file contains no checklist items", s1.stderr)
        doc1 = self.read_auto_doc()
        self.assertTrue(doc1["enabled"])
        self.assertEqual(doc1["ended_reason"], "")

        s2 = self.stop(active=True)
        self.assertEqual(s2.returncode, BLOCK, s2.stderr)
        self.assertIn("plan file contains no checklist items", s2.stderr)
        self.assertEqual(self.read_auto_doc()["stalled_nudges"], 1)

        s3 = self.stop(active=True)
        self.assertEqual(s3.returncode, 0, s3.stderr)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "no-progress-circuit-breaker")

    def test_cumulative_start_head_checkpoint_catches_committed_changes(self):
        plan = self.write_plan("- [ ] Implement feature\n")
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        start_head = doc["start_head"]
        self.assertTrue(start_head)

        # Commit 4 files (> max_files=3) so git diff HEAD is clean, then mark plan complete.
        self.add_files(4)
        self.write_plan("- [x] Implement feature\n")
        helpers.git(self.repo, "add", ".")
        helpers.git(self.repo, "commit", "-q", "-m", "add four files")

        # Working tree vs HEAD is clean, but cumulative checkpoint vs start_head catches 4+ files.
        s1 = self.stop()
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s1.stderr)
        decision = re.search(r"agentsitter consult --decision (changeset:[0-9a-f]+)", s1.stderr).group(1)

        consulted = self.cli("consult", "--decision", decision, "--seat", "code", "--brief-file", str(self.brief))
        self.assertEqual(consulted.returncode, codes.OK, consulted.stderr)

        s2 = self.stop()
        self.assertEqual(s2.returncode, 0, s2.stderr)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "completed")

    def test_cumulative_start_head_checkpoint_on_unborn_repo(self):
        unborn = self.tmp / "unborn"
        unborn.mkdir()
        helpers.git(unborn, "init", "-q")
        helpers.git(unborn, "config", "user.name", "Test Builder")
        helpers.git(unborn, "config", "user.email", "builder@example.invalid")
        helpers.git(unborn, "config", "commit.gpgsign", "false")
        unborn_state = state.for_project(lanes.project_root(unborn), self.env)
        plan = self.write_plan("- [ ] Bootstrap\n", repo=unborn)

        doc = auto.enable(unborn_state, self.cfg, unborn, unborn, plan=str(plan), ttl=600)
        self.assertEqual(doc["start_head"], EMPTY_TREE_SHA)

        for idx in range(4):
            (unborn / f"mod{idx}.txt").write_text("x\n", encoding="utf-8")
        self.write_plan("- [x] Bootstrap\n", repo=unborn)
        helpers.git(unborn, "add", ".")
        helpers.git(unborn, "commit", "-q", "-m", "initial commit")

        s1 = self.stop(cwd=unborn)
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s1.stderr)
        decision = re.search(r"agentsitter consult --decision (changeset:[0-9a-f]+)", s1.stderr).group(1)

        consulted = self.cli(
            "consult", "--decision", decision, "--seat", "code", "--brief-file", str(self.brief), cwd=unborn
        )
        self.assertEqual(consulted.returncode, codes.OK, consulted.stderr)

        s2 = self.stop(cwd=unborn)
        self.assertEqual(s2.returncode, 0, s2.stderr)
        final_doc = json.loads((unborn_state.root / "auto.json").read_text(encoding="utf-8"))
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "completed")


class CircuitBreakersAndRecoveryTest(AutoTestBase):
    def test_checkpoint_error_bounded_by_max_stalled_nudges(self):
        for cap in (2, 3):
            with self.subTest(max_stalled=cap):
                self.configure({"auto": {"max_stalled_nudges": cap}})
                plan = self.write_plan("- [x] Ready\n")
                auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_stalled=cap)
                orig_index = (self.repo / ".git" / "index").read_bytes()
                try:
                    (self.repo / ".git" / "index").write_bytes(b"corrupt index")
                    for _ in range(cap):
                        res = self.stop(active=False)
                        self.assertEqual(res.returncode, BLOCK, res.stderr)
                    doc = self.read_auto_doc()
                    self.assertFalse(doc["enabled"])
                    self.assertIn(
                        doc["ended_reason"],
                        ("checkpoint-error-circuit-breaker", "no-progress-circuit-breaker"),
                    )
                    self.assertEqual(self.stop(active=True).returncode, 0)
                finally:
                    (self.repo / ".git" / "index").write_bytes(orig_index)

    def test_single_stop_does_not_double_count_stall_on_unchanged_fp_plus_checkpoint_error(self):
        self.configure({"auto": {"max_stalled_nudges": 3}})
        plan = self.write_plan("- [x] Ready\n")
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_stalled=3)
        with mock.patch.object(auto, "compute_fingerprint", return_value=doc["last_fingerprint"]), \
                mock.patch.object(enforce, "checkpoint", side_effect=enforce.CheckpointError("boom")):
            res1 = auto.on_stop(
                {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "sess-1"},
                self.cfg, self.env, self.state,
            )
            self.assertIsNotNone(res1)
            self.assertEqual(res1[0], BLOCK, res1)
            self.assertEqual(self.read_auto_doc()["stalled_nudges"], 1)

            res2 = auto.on_stop(
                {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "sess-1"},
                self.cfg, self.env, self.state,
            )
            self.assertIsNotNone(res2)
            self.assertEqual(res2[0], BLOCK, res2)
            self.assertEqual(self.read_auto_doc()["stalled_nudges"], 2)

            res3 = auto.on_stop(
                {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "sess-1"},
                self.cfg, self.env, self.state,
            )
            self.assertIsNone(res3)
            final_doc = self.read_auto_doc()
            self.assertFalse(final_doc["enabled"])
            self.assertEqual(final_doc["ended_reason"], "no-progress-circuit-breaker")
            self.assertEqual(final_doc["stalled_nudges"], 3)

    def test_corrupt_auto_json_disables_and_allows_stop_and_question(self):
        self.state.root.mkdir(parents=True, exist_ok=True)
        (self.state.root / "auto.json").write_text("{not valid json", encoding="utf-8")

        q = self.pre_tool("AskUserQuestion", q="hi")
        self.assertEqual(q.returncode, 0, q.stderr)

        s = self.stop()
        self.assertEqual(s.returncode, 0, s.stderr)
        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "corrupt-state")

        # Schema-invalid auto.json (bool-as-int / missing keys) also degrades cleanly
        self.write_auto_doc({"v": 1, "enabled": True})
        s2 = self.stop()
        self.assertEqual(s2.returncode, 0, s2.stderr)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "corrupt-state")

    def test_stalled_nudges_resets_on_dirty_tracked_file_reedit_and_trips_on_identical(self):
        plan = self.write_plan("- [ ] Keep working\n")
        auto.enable(
            self.state, self.cfg, self.repo, self.repo,
            plan=str(plan), ttl=600, max_nudges=10, max_stalled=2,
        )
        # First edit to tracked README.md (dirty in git status)
        (self.repo / "README.md").write_text("seed\nedit 1\n", encoding="utf-8")
        s1 = self.stop()
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertEqual(self.read_auto_doc()["stalled_nudges"], 0)

        # No change -> stalled_nudges becomes 1
        s2 = self.stop()
        self.assertEqual(s2.returncode, BLOCK, s2.stderr)
        self.assertEqual(self.read_auto_doc()["stalled_nudges"], 1)

        # Re-edit the same already-dirty tracked file -> fingerprint detects size/mtime_ns, resets stalled_nudges
        (self.repo / "README.md").write_text("seed\nedit 1\nedit 2 with more bytes\n", encoding="utf-8")
        s3 = self.stop()
        self.assertEqual(s3.returncode, BLOCK, s3.stderr)
        self.assertEqual(self.read_auto_doc()["stalled_nudges"], 0)

        # Two consecutive stops without changes trip no-progress-circuit-breaker
        s4 = self.stop()
        self.assertEqual(s4.returncode, BLOCK, s4.stderr)
        self.assertEqual(self.read_auto_doc()["stalled_nudges"], 1)

        s5 = self.stop()
        self.assertEqual(s5.returncode, 0, s5.stderr)
        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "no-progress-circuit-breaker")

    def test_max_nudges_stops_cleanly(self):
        self.configure({"auto": {"max_stalled_nudges": 5}})
        plan = self.write_plan("- [ ] Long task\n")
        auto.enable(
            self.state, self.cfg, self.repo, self.repo,
            plan=str(plan), ttl=600, max_nudges=2, max_stalled=5,
        )
        (self.repo / "README.md").write_text("seed\n1\n", encoding="utf-8")
        self.assertEqual(self.stop().returncode, BLOCK)
        (self.repo / "README.md").write_text("seed\n1\n22\n", encoding="utf-8")
        self.assertEqual(self.stop().returncode, BLOCK)
        (self.repo / "README.md").write_text("seed\n1\n22\n333\n", encoding="utf-8")
        s3 = self.stop()
        self.assertEqual(s3.returncode, 0, s3.stderr)
        doc = self.read_auto_doc()
        self.assertFalse(doc["enabled"])
        self.assertEqual(doc["ended_reason"], "max-nudges-reached")

    def test_ttl_expiry_auto_disables_on_stop(self):
        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        doc = self.read_auto_doc()
        doc["enabled_at"] -= 700
        doc["expires_at"] = doc["enabled_at"] + 600
        self.write_auto_doc(doc)

        self.assertEqual(auto.status(self.state)["status"], "expired")
        done = self.stop()
        self.assertEqual(done.returncode, 0, done.stderr)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "expired")

    def test_budget_blocked_persists_and_allows_second_stop(self):
        plan = self.write_plan("- [x] Finished task\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        self.add_files(4)
        for call in range(self.cfg["budget"]["per_window"]):
            self.state.append("consults", {"decision": f"prev-{call}", "status": "verdict"})

        s1 = self.stop()
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("consult budget for this window is used up", s1.stderr)
        mid = self.read_auto_doc()
        self.assertTrue(mid["enabled"])
        self.assertTrue(mid["budget_blocked"])

        s2 = self.stop()
        self.assertEqual(s2.returncode, 0, s2.stderr)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "budget-exhausted")

    def test_activation_id_generation_guard_prevents_resurrection(self):
        plan = self.write_plan("- [ ] Task A\n")
        doc1 = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        id1 = doc1["activation_id"]
        auto.disable(self.state, reason="manual")

        def _try_resurrect(cur):
            cur["nudges"] += 1

        saved, _ = auto._best_effort_mutate(self.state, id1, _try_resurrect)
        self.assertFalse(saved)
        self.assertFalse(self.read_auto_doc()["enabled"])

        # Re-enable with a new activation_id; old activation_id still cannot mutate it.
        doc2 = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        self.assertNotEqual(doc2["activation_id"], id1)
        saved2, _ = auto._best_effort_mutate(self.state, id1, _try_resurrect)
        self.assertFalse(saved2)
        self.assertEqual(self.read_auto_doc()["nudges"], 0)

        # In-flight disable during on_stop cannot be overwritten by stale snapshot.
        orig_fp = auto.compute_fingerprint

        def _disable_mid_flight(*args, **kwargs):
            auto.disable(self.state, reason="manual")
            return orig_fp(*args, **kwargs)

        with mock.patch.object(auto, "compute_fingerprint", side_effect=_disable_mid_flight):
            result = auto.on_stop(
                {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "sess-mid"},
                self.cfg, self.env, self.state,
            )
        self.assertIsNone(result)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "manual")

    def test_adhoc_mode_requires_ttl_prints_expiry_note_and_stays_active(self):
        with self.assertRaises(auto.AutoError):
            auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=None)

        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        q = self.pre_tool("AskUserQuestion", question="which color?")
        self.assertEqual(q.returncode, BLOCK, q.stderr)
        self.assertIn("Ad-hoc mode is active (no plan;", q.stderr)
        self.assertIn("TTL remaining)", q.stderr)

        # Routine Stop returns 0 and keeps ad-hoc mode active until TTL or manual off.
        s1 = self.stop()
        self.assertEqual(s1.returncode, 0, s1.stderr)
        self.assertTrue(self.read_auto_doc()["enabled"])

        # Large change set still triggers checkpoint consult in ad-hoc mode.
        self.add_files(4)
        s2 = self.stop()
        self.assertEqual(s2.returncode, BLOCK, s2.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s2.stderr)
        decision = re.search(r"agentsitter consult --decision (changeset:[0-9a-f]+)", s2.stderr).group(1)
        self.assertEqual(
            self.cli("consult", "--decision", decision, "--seat", "code", "--brief-file", str(self.brief)).returncode,
            codes.OK,
        )
        s3 = self.stop()
        self.assertEqual(s3.returncode, 0, s3.stderr)
        self.assertTrue(self.read_auto_doc()["enabled"])

    def test_adhoc_mode_cumulative_start_head_checkpoint_catches_committed_changes(self):
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=None, ttl=1200)
        self.assertTrue(doc["start_head"])

        self.add_files(4)
        helpers.git(self.repo, "add", ".")
        helpers.git(self.repo, "commit", "-q", "-m", "commit four files in ad-hoc mode")

        s1 = self.stop()
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s1.stderr)
        decision = re.search(r"agentsitter consult --decision (changeset:[0-9a-f]+)", s1.stderr).group(1)

        consulted = self.cli("consult", "--decision", decision, "--seat", "code", "--brief-file", str(self.brief))
        self.assertEqual(consulted.returncode, codes.OK, consulted.stderr)

        s2 = self.stop()
        self.assertEqual(s2.returncode, 0, s2.stderr)
        self.assertTrue(self.read_auto_doc()["enabled"])

    def test_auto_release_paths_fall_back_to_legacy_checkpoint(self):
        # 1. no-progress-circuit-breaker with large uncommitted diff
        self.add_files(4)
        plan = self.write_plan("- [ ] Unfinished\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_stalled=1)
        s_stall = self.stop(active=False)
        self.assertEqual(s_stall.returncode, BLOCK, s_stall.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s_stall.stderr)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "no-progress-circuit-breaker")
        self.assertEqual(self.stop(active=True).returncode, 0)

        # 2. max-nudges-reached with large uncommitted diff
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_nudges=1, max_stalled=2)
        doc = self.read_auto_doc()
        doc["nudges"] = 1
        self.write_auto_doc(doc)
        s_nudge = self.stop(active=False)
        self.assertEqual(s_nudge.returncode, BLOCK, s_nudge.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s_nudge.stderr)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "max-nudges-reached")
        self.assertEqual(self.stop(active=True).returncode, 0)

        # 3. corrupt-state with large uncommitted diff
        (self.state.root / "auto.json").write_text("{bad json", encoding="utf-8")
        s_corrupt = self.stop(active=False)
        self.assertEqual(s_corrupt.returncode, BLOCK, s_corrupt.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s_corrupt.stderr)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "corrupt-state")
        self.assertEqual(self.stop(active=True).returncode, 0)

        # 4. mid-stop TTL expiry with large uncommitted diff
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_stalled=2)
        real_time = auto.time.time
        clock = {"now": doc["enabled_at"] + 1}

        def _advance_mid_stop(*args, **kwargs):
            clock["now"] = doc["expires_at"] + 10
            return "f" * 64

        with mock.patch.object(auto.time, "time", side_effect=lambda: clock["now"]), \
                mock.patch.object(auto, "compute_fingerprint", side_effect=_advance_mid_stop):
            res = auto.on_stop(
                {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "sess-mid-exp"},
                self.cfg, self.env, self.state,
            )
        self.assertIsNone(res)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "expired")
        self.assertEqual(self.stop(active=False).returncode, BLOCK)
        self.assertEqual(self.stop(active=True).returncode, 0)
        self.assertTrue(callable(real_time))

        # 5. checkpoint-error-circuit-breaker with corrupt index
        self.write_plan("- [x] Ready\n")
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_stalled=1)
        orig_index = (self.repo / ".git" / "index").read_bytes()
        try:
            (self.repo / ".git" / "index").write_bytes(b"corrupt index")
            s_ckpt = self.stop(active=False)
            self.assertEqual(s_ckpt.returncode, BLOCK, s_ckpt.stderr)
            self.assertIn(
                self.read_auto_doc()["ended_reason"],
                ("checkpoint-error-circuit-breaker", "no-progress-circuit-breaker"),
            )
            self.assertEqual(self.stop(active=True).returncode, 0)
        finally:
            (self.repo / ".git" / "index").write_bytes(orig_index)

    def test_invalid_start_head_fails_validation_and_degrades_cleanly(self):
        plan = self.write_plan("- [ ] Task A\n")
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600)
        for bad_head in ("--output=/x", "HEAD", "z" * 40, "0" * 39):
            with self.subTest(start_head=bad_head):
                bad_doc = dict(doc, start_head=bad_head)
                self.write_auto_doc(bad_doc)
                self.assertEqual(auto.status(self.state)["status"], "corrupt")
                s = self.stop(active=False)
                self.assertEqual(s.returncode, 0, s.stderr)
                self.assertEqual(self.read_auto_doc()["ended_reason"], "corrupt-state")
        with self.assertRaises(enforce.CheckpointError):
            enforce.checkpoint(self.repo, self.cfg, self.env, self.state, base="--output=/x")

    def test_deeply_nested_auto_json_does_not_break_hooks_and_disable_recovers(self):
        self.state.root.mkdir(parents=True, exist_ok=True)
        (self.state.root / "auto.json").write_text("[" * 5000 + "]" * 5000, encoding="utf-8")

        self.assertEqual(self.pre_tool("Bash", command="git status").returncode, 0)
        self.assertEqual(self.pre_tool("AskUserQuestion", q="hi").returncode, 0)
        self.assertEqual(auto.status(self.state)["status"], "corrupt")

        disabled, changed = auto.disable(self.state, reason="manual")
        self.assertTrue(changed)
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["ended_reason"], "manual")

        (self.state.root / "auto.json").write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
        self.add_files(4)
        s = self.stop(active=False)
        self.assertEqual(s.returncode, BLOCK, s.stderr)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "corrupt-state")
        self.assertEqual(self.stop(active=True).returncode, 0)

    def test_status_does_not_create_state_dir_or_lock_when_auto_json_absent(self):
        fresh_repo = helpers.make_repo(self.tmp / "fresh-repo")
        fresh_state = state.for_project(lanes.project_root(fresh_repo), self.env)
        self.assertFalse(fresh_state.root.exists())

        self.assertEqual(self.cli("auto", "status", cwd=fresh_repo).returncode, codes.OK)
        self.assertFalse((fresh_state.root / "auto.lock").exists())
        self.assertFalse(fresh_state.root.exists())

        self.assertEqual(self.cli("auto", "status", "--json", cwd=fresh_repo).returncode, codes.OK)
        self.assertFalse((fresh_state.root / "auto.lock").exists())
        self.assertFalse(fresh_state.root.exists())

        self.assertEqual(self.cli("status", cwd=fresh_repo).returncode, codes.OK)
        self.assertFalse((fresh_state.root / "auto.lock").exists())
        self.assertFalse(fresh_state.root.exists())

    def test_mutate_active_enforces_invariants_inside_lock(self):
        plan = self.write_plan("- [ ] Task A\n")
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_nudges=1)
        aid = doc["activation_id"]

        # Session mismatch inside lock rejected
        cur = self.read_auto_doc()
        cur["session_id"] = "sess-other"
        self.write_auto_doc(cur)
        saved, _ = auto._mutate_active(self.state, aid, lambda d: d.__setitem__("nudges", 1), session_id="sess-1")
        self.assertFalse(saved)
        self.assertEqual(self.read_auto_doc()["nudges"], 0)

        # Nudge cap inside lock cannot overshoot
        cur["session_id"] = "sess-1"
        cur["nudges"] = 1
        self.write_auto_doc(cur)
        saved2, _ = auto._mutate_active(
            self.state, aid, lambda d: d.__setitem__("nudges", d["nudges"] + 1),
            session_id="sess-1", require_nudge_budget=True,
        )
        self.assertFalse(saved2)
        after = self.read_auto_doc()
        self.assertEqual(after["nudges"], 1)
        self.assertFalse(after["enabled"])
        self.assertEqual(after["ended_reason"], "max-nudges-reached")

    def test_non_regular_plan_and_untracked_files_rejected_before_open(self):
        import stat as stat_mod

        plan = self.write_plan("- [ ] Task A\n")
        fake_fifo = os.stat_result((stat_mod.S_IFIFO | 0o600, 1, 1, 1, 0, 0, 0, 0, 0, 0))
        orig_lstat = os.lstat

        def _fifo_for_plan(path, *args, **kwargs):
            if os.path.basename(str(path)) == "PLAN.md":
                return fake_fifo
            return orig_lstat(path, *args, **kwargs)

        with mock.patch.object(auto.os, "lstat", side_effect=_fifo_for_plan):
            with self.assertRaises(auto.PlanError):
                auto._read_plan_bytes(str(plan), self.repo, True, cwd=self.repo)

        (self.repo / "untracked.txt").write_text("hi\n", encoding="utf-8")

        def _fifo_for_untracked(path, *args, **kwargs):
            if os.path.basename(str(path)) == "untracked.txt":
                return fake_fifo
            return orig_lstat(path, *args, **kwargs)

        with mock.patch.object(enforce.os, "lstat", side_effect=_fifo_for_untracked):
            with self.assertRaises(enforce.CheckpointError):
                enforce.checkpoint(self.repo, self.cfg, self.env, self.state)

    def test_max_nudges_runs_final_cumulative_checkpoint_once_then_releases(self):
        plan = self.write_plan("- [ ] Incomplete task\n")
        auto.enable(
            self.state, self.cfg, self.repo, self.repo,
            plan=str(plan), ttl=600, max_nudges=1, max_stalled=2,
        )
        self.add_files(4)
        helpers.git(self.repo, "add", ".")
        helpers.git(self.repo, "commit", "-q", "-m", "commit four files")

        # First Stop consumes the 1 allowed plan nudge.
        s1 = self.stop(active=False)
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("1 unblocked plan task(s) remain", s1.stderr)
        self.assertEqual(self.read_auto_doc()["nudges"], 1)

        # Second Stop reaches max_nudges and runs one bounded cumulative start_head checkpoint.
        s2 = self.stop(active=False)
        self.assertEqual(s2.returncode, BLOCK, s2.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s2.stderr)
        mid_doc = self.read_auto_doc()
        self.assertTrue(mid_doc["enabled"])
        self.assertTrue(mid_doc["final_checkpoint_blocked"])

        # Next Stop with stop_hook_active=True releases cleanly without looping.
        s3 = self.stop(active=True)
        self.assertEqual(s3.returncode, 0, s3.stderr)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "max-nudges-reached")

    def test_max_stalled_nudges_runs_final_cumulative_checkpoint_once_then_releases(self):
        plan = self.write_plan("- [ ] Stuck task\n")
        auto.enable(
            self.state, self.cfg, self.repo, self.repo,
            plan=str(plan), ttl=600, max_nudges=10, max_stalled=2,
        )
        self.add_files(4)
        helpers.git(self.repo, "add", ".")
        helpers.git(self.repo, "commit", "-q", "-m", "commit four files")

        # Stop 1: workspace changed from initial -> stalled=0, plan nudge 1.
        s1 = self.stop(active=False)
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertEqual(self.read_auto_doc()["stalled_nudges"], 0)

        # Stop 2: unchanged -> stalled=1, plan nudge 2.
        s2 = self.stop(active=True)
        self.assertEqual(s2.returncode, BLOCK, s2.stderr)
        self.assertEqual(self.read_auto_doc()["stalled_nudges"], 1)

        # Stop 3: stalled=2 trips max_stalled_nudges -> blocks ONCE on cumulative start_head checkpoint.
        s3 = self.stop(active=True)
        self.assertEqual(s3.returncode, BLOCK, s3.stderr)
        self.assertIn("agentsitter consult --decision changeset:", s3.stderr)
        mid_doc = self.read_auto_doc()
        self.assertTrue(mid_doc["enabled"])
        self.assertTrue(mid_doc["final_checkpoint_blocked"])
        self.assertEqual(mid_doc["stalled_nudges"], 2)

        # Stop 4: releases cleanly on next Stop without looping.
        s4 = self.stop(active=True)
        self.assertEqual(s4.returncode, 0, s4.stderr)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "no-progress-circuit-breaker")
        self.assertEqual(final_doc["stalled_nudges"], 2)

    def test_final_checkpoint_blocked_validation_and_error_bounded(self):
        plan = self.write_plan("- [ ] Task A\n")
        doc = auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_nudges=1)
        # Legacy auto.json without final_checkpoint_blocked remains valid.
        legacy_doc = dict(doc)
        del legacy_doc["final_checkpoint_blocked"]
        auto._validate_doc(legacy_doc)

        # Non-bool final_checkpoint_blocked is rejected as corrupt state.
        bad_doc = dict(doc, final_checkpoint_blocked="true")
        self.write_auto_doc(bad_doc)
        self.assertEqual(auto.status(self.state)["status"], "corrupt")
        self.assertEqual(self.stop(active=False).returncode, 0)
        self.assertEqual(self.read_auto_doc()["ended_reason"], "corrupt-state")

        # CheckpointError during final cumulative checkpoint disables immediately without looping.
        auto.enable(self.state, self.cfg, self.repo, self.repo, plan=str(plan), ttl=600, max_nudges=1)
        self.add_files(1)
        helpers.git(self.repo, "add", ".")
        helpers.git(self.repo, "commit", "-q", "-m", "advance head")
        cur = self.read_auto_doc()
        cur["nudges"] = 1
        self.write_auto_doc(cur)
        with mock.patch.object(enforce, "checkpoint", side_effect=enforce.CheckpointError("boom")):
            res = auto.on_stop(
                {"cwd": str(self.repo), "hook_event_name": "Stop", "session_id": "sess-err"},
                self.cfg, self.env, self.state,
            )
        self.assertIsNone(res)
        after = self.read_auto_doc()
        self.assertFalse(after["enabled"])
        self.assertEqual(after["ended_reason"], "max-nudges-reached")

    def test_untracked_symlink_retargeting_changes_changeset_digest(self):
        target_a = self.tmp / "target-a.txt"
        target_b = self.tmp / "target-b.txt"
        target_a.write_text("alpha\n", encoding="utf-8")
        target_b.write_text("beta\n", encoding="utf-8")

        self.add_files(3)  # +1 untracked symlink = 4 files > max_files=3
        link_path = self.repo / "untracked-link.txt"
        try:
            os.symlink(target_a, link_path)
        except (OSError, NotImplementedError):
            self.skipTest("this account cannot create symbolic links")

        o1 = enforce.checkpoint(self.repo, self.cfg, self.env, self.state)
        self.assertEqual(o1.code, codes.CONSULT_REQUIRED)
        self.assertTrue(o1.decision.startswith("changeset:"))

        consulted = self.cli(
            "consult", "--decision", o1.decision, "--seat", "code", "--brief-file", str(self.brief)
        )
        self.assertEqual(consulted.returncode, codes.OK, consulted.stderr)
        self.assertEqual(enforce.checkpoint(self.repo, self.cfg, self.env, self.state).code, codes.OK)

        # Retargeting the untracked symlink must change the changeset digest and invalidate the old receipt.
        link_path.unlink()
        os.symlink(target_b, link_path)
        o2 = enforce.checkpoint(self.repo, self.cfg, self.env, self.state)
        self.assertEqual(o2.code, codes.CONSULT_REQUIRED)
        self.assertNotEqual(o2.decision, o1.decision)

    def test_untracked_symlink_target_hashed_without_following_mocked(self):
        import stat as stat_mod

        self.add_files(3)
        (self.repo / "mock-link.txt").write_text("dummy\nline2\nline3\n", encoding="utf-8")
        fake_link_stat = os.stat_result((stat_mod.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 0, 0, 0, 0))
        orig_lstat = os.lstat
        orig_open = os.open
        opened_names = []

        def _lstat_with_link(path, *args, **kwargs):
            if os.path.basename(str(path)) == "mock-link.txt":
                return fake_link_stat
            return orig_lstat(path, *args, **kwargs)

        def _recording_open(path, *args, **kwargs):
            opened_names.append(os.path.basename(str(path)))
            return orig_open(path, *args, **kwargs)

        with mock.patch.object(enforce.os, "lstat", side_effect=_lstat_with_link), \
                mock.patch.object(enforce.os, "open", side_effect=_recording_open):
            with mock.patch.object(enforce.os, "readlink", return_value="targets/one.txt") as rl1:
                o1 = enforce.checkpoint(self.repo, self.cfg, self.env, self.state)
                self.assertEqual(rl1.call_count, 1)
            with mock.patch.object(enforce.os, "readlink", return_value="targets/two.txt") as rl2:
                o2 = enforce.checkpoint(self.repo, self.cfg, self.env, self.state)
                self.assertEqual(rl2.call_count, 1)
            with mock.patch.object(enforce.os, "readlink", side_effect=OSError("cannot readlink")):
                with self.assertRaises(enforce.CheckpointError):
                    enforce.checkpoint(self.repo, self.cfg, self.env, self.state)

        self.assertNotIn("mock-link.txt", opened_names)
        self.assertEqual(o1.code, codes.CONSULT_REQUIRED)
        self.assertEqual(o2.code, codes.CONSULT_REQUIRED)
        self.assertNotEqual(o1.decision, o2.decision)

    def test_final_checkpoint_budget_exhausted_blocks_once_then_releases(self):
        plan = self.write_plan("- [ ] Task A\n")
        auto.enable(
            self.state, self.cfg, self.repo, self.repo,
            plan=str(plan), ttl=600, max_nudges=1, max_stalled=2,
        )
        self.add_files(4)
        helpers.git(self.repo, "add", ".")
        helpers.git(self.repo, "commit", "-q", "-m", "commit four files")
        for call in range(self.cfg["budget"]["per_window"]):
            self.state.append("consults", {"decision": f"prev-{call}", "status": "verdict"})

        cur = self.read_auto_doc()
        cur["nudges"] = 1
        self.write_auto_doc(cur)

        s1 = self.stop(active=False)
        self.assertEqual(s1.returncode, BLOCK, s1.stderr)
        self.assertIn("consult budget for this window is used up", s1.stderr)
        mid = self.read_auto_doc()
        self.assertTrue(mid["enabled"])
        self.assertTrue(mid["final_checkpoint_blocked"])
        self.assertTrue(mid["budget_blocked"])

        s2 = self.stop(active=True)
        self.assertEqual(s2.returncode, 0, s2.stderr)
        final_doc = self.read_auto_doc()
        self.assertFalse(final_doc["enabled"])
        self.assertEqual(final_doc["ended_reason"], "max-nudges-reached")


class LegacyStopBehaviorUnchangedTest(AutoTestBase):
    def test_legacy_stop_behavior_when_auto_is_off(self):
        self.add_files(1)
        self.assertEqual(self.stop(active=False).returncode, 0)

        self.add_files(4)
        blocked = self.stop(active=False)
        self.assertEqual(blocked.returncode, BLOCK, blocked.stderr)
        self.assertIn("agentsitter consult --decision changeset:", blocked.stderr)
        self.assertEqual(self.stop(active=True).returncode, 0)

        for call in range(self.cfg["budget"]["per_window"]):
            self.state.append("consults", {"decision": f"legacy-{call}", "status": "verdict"})
        exhausted = self.stop(active=False)
        self.assertEqual(exhausted.returncode, BLOCK, exhausted.stderr)
        self.assertIn("consult budget for this window is used up", exhausted.stderr)
        self.assertEqual(self.stop(active=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
