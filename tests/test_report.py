"""The morning handoff report: same input, same bytes; nothing lost, nothing unsafe shown."""

import itertools
import json
import os
import re
import tempfile
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import config, gate, manifest, report
from agentsitter.consult import _receipt_path
from agentsitter.display import quote_value, redact
from agentsitter.state import State

RUN = "run-7"
SHA = "a" * 40
WORKTREE = "/srv/work/run-7"
HEADINGS = ["## 1. Completed & Verified", "## 2. Advisor Decisions Logged",
            "## 3. Pending Lane 3 Approvals", "## 4. Skipped / Failed / Escalated"]
# Assembled, so this file holds nothing a secret scanner would stop.
GITHUB_TOKEN = "gh" + "p_" + "A1b2C3d4E5" * 4
KEY_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
RSA_KEY_BEGIN = "-----BEGIN RSA " + "PRIVATE KEY-----"
JWT = "ey" + "JhbGciOiJI" + "." + "eyJzdWIiOiIx" + "." + "c2lnbmF0dXJl"


def make_manifest(*tasks):
    """Tasks given as (id, [dependencies], {other fields})."""
    listed = [{"id": name, "title": f"Do {name}", "prompt": "Work.", "verify": ["check one", "check two"],
               "depends_on": depends_on, **fields} for name, depends_on, fields in tasks]
    return manifest.validate_schema({"v": 1, "name": "Night run", "tasks": listed}, config.defaults())


def done(task_id="t1", **fields):
    return {"status": "done", "commit_sha": SHA,
            "verify_results": [{"command": "check one", "exit_code": 0}, {"command": "check two", "exit_code": 0}],
            "review": {"advisor": "codex", "verdict": "VERDICT: APPROVE",
                       "decision": f"supervise:{RUN}:{task_id}:1"}, **fields}


def make_run(tasks, **fields):
    return {"v": 1, "run_id": RUN, "run_branch": "agentsitter/run-7", "base_sha": "b" * 40,
            "worktree": WORKTREE, "builder": "claude", "tasks": tasks, **fields}


def receipt_for(task, run, review, **fields):
    return {"decision": review["decision"], "advisor": review["advisor"], "builder": run["builder"],
            "seat": task["seat"], "model": None, "verdict": "VERDICT: APPROVE", **fields}


def build_data(plan, run, *more, **options):
    """The report data, for a run record that names this manifest unless it says otherwise."""
    if isinstance(run, dict):
        run = {"manifest_sha256": manifest.snapshot_digest(plan), **run}
    return report.build_report_data(plan, run, *more, **options)


def section(markdown, number):
    return markdown.split(HEADINGS[number - 1] + "\n")[1].split("\n## ")[0].strip()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state = State(self.tmp / "state")

    def build(self, plan, run, receipts=True):
        """The report. Unless told not to, first record the consult each review should have had."""
        for task in plan["tasks"] if receipts else ():
            entry = run["tasks"].get(task["id"]) if isinstance(run, dict) and isinstance(run["tasks"], dict) else None
            review = entry.get("review") if isinstance(entry, dict) else None
            if review and isinstance(review.get("decision"), str):
                path = _receipt_path(self.state, review["decision"])
                if not path.exists():
                    receipt = receipt_for(task, run, review)
                    path.write_text(json.dumps(receipt), encoding="utf-8")
                    self.state.append("consults", dict(receipt, status="verdict", exit=0))
        return build_data(plan, run, report.collect_records(self.state, run))

    def blocked(self, *actions, **fields):
        return {"status": "blocked_lane3",
                "request_ids": [gate.open_request(self.state, action) for action in actions], **fields}

    def command(self, text="make release"):
        return {"kind": "command", "command": text, "cwd": WORKTREE}


class LayoutTest(Base):
    def test_the_four_sections_are_always_there_in_order(self):
        plan = make_manifest(("t1", [], {}))
        everything = make_manifest(("t1", [], {}), ("t2", [], {}), ("t3", [], {}))
        self.state.append("consults", {"decision": "d", "status": "failed"})
        cases = [(plan, make_run({})), (plan, make_run({"t1": done()})),
                 (everything, make_run({"t1": done(), "t2": self.blocked(self.command()),
                                        "t3": {"status": "failed"}}))]
        for used, run in cases:
            text = report.render_markdown(self.build(used, run))
            self.assertEqual(re.findall(r"^## .*$", text, re.MULTILINE), HEADINGS)
        for number in range(1, 5):
            self.assertNotIn("_None._", section(text, number))

    def test_an_empty_section_says_none(self):
        text = report.render_markdown(self.build(make_manifest(("t1", [], {})), make_run({})))
        self.assertEqual([section(text, number) == "_None._" for number in (1, 2, 3, 4)], [True, True, True, False])
        text = report.render_markdown(self.build(make_manifest(("t1", [], {})), make_run({"t1": done()})))
        self.assertEqual([section(text, number) == "_None._" for number in (1, 2, 3, 4)], [False, False, True, True])

    def test_the_same_input_gives_the_same_bytes(self):
        plan = make_manifest(("t1", [], {}), ("t2", ["t1"], {}))
        run = make_run({"t2": {"status": "skipped"}, "t1": self.blocked(self.command())})
        turned = dict(reversed(list(run.items())), tasks=dict(reversed(list(run["tasks"].items()))))
        first, second = self.build(plan, run), self.build(plan, turned)
        for render in (report.render_markdown, report.render_json):
            self.assertEqual(render(first), render(second))
            self.assertTrue(render(first).endswith("\n"))
        self.assertEqual(json.loads(report.render_json(first)), first)

    def test_every_task_is_in_exactly_one_outcome_section(self):
        statuses = [*manifest.STATUSES, "invented", None, ["done"]]
        plan = make_manifest(*[(f"t{n}", [], {}) for n in range(len(statuses) + 1)])
        data = self.build(plan, make_run({f"t{n}": {"status": status} for n, status in enumerate(statuses)}))
        listed = [item["id"] for key in ("completed", "pending_approvals", "attention") for item in data[key]]
        self.assertEqual(sorted(listed), sorted(task["id"] for task in plan["tasks"]))
        self.assertEqual(data["counts"]["tasks"], len(listed))
        self.assertIn("unknown status invented", report.render_markdown(data))


class CompletedTest(Base):
    def test_a_verified_task_shows_its_commit_checks_and_review(self):
        text = section(report.render_markdown(self.build(
            make_manifest(("t1", [], {})), make_run({"t1": done()}))), 1)
        self.assertIn("| t1 | Do t1 | aaaaaaaaaaaa | 2 passed | codex: VERDICT: APPROVE |", text)

    def test_done_without_the_evidence_is_not_reported_as_verified(self):
        passed = done()["verify_results"]
        cases = [
            ({"commit_sha": None}, "no commit"), ({"commit_sha": "HEAD"}, "no commit"),
            ({"commit_sha": "0" * 40}, "no commit"), ({"commit_sha": "0" * 64}, "no commit"),
            ({"commit_sha": None, "review": None, "empty_diff": True}, "no commit"),
            ({"verify_results": passed[:1]}, "do not cover"), ({"verify_results": None}, "do not cover"),
            ({"verify_results": [passed[0], {"command": "check two", "exit_code": 1}]}, "did not pass"),
            ({"verify_results": [passed[0], {"command": "check two", "exit_code": False}]}, "did not pass"),
            ({"review": None}, "no approving review"),
            ({"review": {"advisor": "codex", "verdict": "VERDICT: CHANGES_REQUESTED"}}, "no approving review"),
            ({"review": {"advisor": "codex", "verdict": "VERDICT: APPROVE-LATER"}}, "no approving review"),
            ({"review": {"advisor": "codex", "verdict": "VERDICT: APPROVE? No."}}, "no approving review"),
            ({"review": {"advisor": "codex", "verdict": "VERDICT: APPROVE\nVERDICT: CHANGES_REQUESTED"}},
             "no approving review"),
            ({"review": {"advisor": "codex", "verdict": "do not APPROVE"}}, "no approving review"),
            ({"review": {"advisor": "claude", "verdict": "VERDICT: APPROVE"}}, "another model family"),
            ({"review": {"advisor": ["codex"], "verdict": "VERDICT: APPROVE"}}, "another model family"),
        ]
        approved = done()["review"]
        cases += [({"review": dict(approved, decision=decision)}, "not made for this task") for decision in
                  (None, 7, "", f"supervise:{RUN}:t2:1", "supervise:other:t1:1", f"supervise:{RUN}:t1", "t1")]
        cases += [({"retry_count": count}, "latest attempt") for count in
                  (1, -1, True, "0", None, 999999, 10 ** 4300 - 1)]
        cases += [({"retry_count": -1, "review": dict(approved, decision=f"supervise:{RUN}:t1:0")}, "latest attempt")]
        cases += [({"review": dict(approved, decision=f"supervise:{RUN}:t1:{attempt}")}, "latest attempt")
                  for attempt in ("0", "2", "01", "9" * 5000)]
        for number, (fields, why) in enumerate(cases):
            self.state = State(self.tmp / f"state-{number}")
            with self.subTest(number=number, why=why):
                data = self.build(make_manifest(("t1", [], {})), make_run({"t1": done(**fields)}))
                self.assertEqual(data["completed"], [])
                self.assertEqual(data["attention"][0]["status"], "needs_review")
                self.assertIn(why, data["attention"][0]["reason"])
        data = self.build(make_manifest(("t1", [], {})), make_run({"t1": done()}, builder=None))
        self.assertEqual(data["completed"], [], "an unknown builder cannot show a cross-family review")

    def test_a_receipt_that_disagrees_with_the_review_is_not_ignored(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        good = receipt_for(plan["tasks"][0], run, done()["review"])
        for fields, completed in (({}, 1), ({"verdict": "VERDICT: CHANGES_REQUESTED"}, 0), ({"verdict": None}, 0),
                                  ({"verdict": "VERDICT: APPROVE-LATER"}, 0), ({"advisor": "grok"}, 0),
                                  ({"verdict": "VERDICT: APPROVE? No."}, 0),
                                  ({"verdict": "VERDICT: APPROVE - once the leak is fixed"}, 0),
                                  ({"verdict": "**VERDICT: APPROVE**"}, 1), ({"verdict": "VERDICT: **APPROVE**."}, 1),
                                  ({"builder": "grok"}, 0), ({"seat": "ux"}, 0),
                                  ({"seat": None}, 0)):
            with self.subTest(fields=fields):
                receipt = {**good, **fields}
                for line in (good, receipt):  # also when the ledger says the same as the receipt
                    line = {key: value for key, value in line.items() if key != "verdict"}
                    records = {"consults": [dict(line, status="verdict", exit=0)], "consults_complete": True,
                               "requests": {}, "receipts": {good["decision"]: receipt}}
                    data = build_data(plan, run, records)
                    self.assertEqual(len(data["completed"]), completed)
                self.assertEqual("receipt does not agree" in report.render_markdown(data), not completed)

    def test_a_disagreeing_receipt_is_found_without_its_ledger_line(self):
        decision = f"supervise:{RUN}:t1:1"
        _receipt_path(self.state, decision).write_text(json.dumps(
            {"decision": decision, "advisor": "codex", "builder": "claude",
             "verdict": "VERDICT: CHANGES_REQUESTED"}), encoding="utf-8")
        data = self.build(make_manifest(("t1", [], {})), make_run({"t1": done()}))
        self.assertEqual(data["completed"], [])
        self.assertIn("records are not complete", data["attention"][0]["reason"])

    def test_a_receipt_with_no_ledger_line_means_that_consults_were_lost(self):
        empty = {"commit_sha": None, "review": None, "empty_diff": True}
        plan, run = make_manifest(("t1", [], {"allow_empty_diff": True})), make_run({"t1": done(**empty)})
        name = _receipt_path(self.state, "x").parent
        (name / "notes.txt").write_text("not a receipt", encoding="utf-8")
        for decision, completed in ((f"supervise:{RUN}:t1:1", 0), (f"supervise:{RUN}:t1:2", 0),
                                    (f"supervise:{RUN}:t2:1", 0), ("supervise:other:t1:1", 1), ("changeset:a", 1)):
            with self.subTest(decision=decision):
                path = _receipt_path(self.state, decision)
                path.write_text(json.dumps({"decision": decision}), encoding="utf-8")
                data = self.build(plan, run)
                self.assertEqual(len(data["completed"]), completed)
                self.assertEqual(any("do not match" in warning for warning in data["warnings"]), not completed)
                path.unlink()
        shouted = name / _receipt_path(self.state, f"supervise:{RUN}:t1:2").name.replace(".json", ".JSON")
        shouted.write_text(json.dumps({"decision": f"supervise:{RUN}:t1:2"}), encoding="utf-8")
        self.assertEqual(self.build(plan, run)["completed"], [])
        shouted.unlink()
        for text in ("{half", "[]", "{}", '{"decision": 1}', '{"decision": "changeset:b"}'):
            with self.subTest(text=text):
                path = _receipt_path(self.state, "changeset:a")
                path.write_text(text, encoding="utf-8")
                self.assertEqual(self.build(plan, run)["completed"], [])
                path.unlink()
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)

    def test_a_ledger_line_must_say_what_it_is_about_and_how_it_went(self):
        empty = {"commit_sha": None, "review": None, "empty_diff": True}
        plan, run = make_manifest(("t1", [], {"allow_empty_diff": True})), make_run({"t1": done(**empty)})
        ledger = self.state.root / "consults.jsonl"
        good = {"decision": "changeset:a", "status": "failed"}
        for fields, completed in (({}, 1), ({"status": "no_verdict"}, 1), ({"status": "verdict"}, 1),
                                  ({"decision": None}, 0), ({"decision": " "}, 0), ({"decision": ["x"]}, 0),
                                  ({"status": None}, 0), ({"status": "other"}, 0), ({"status": ["failed"]}, 0)):
            with self.subTest(fields=fields):
                self.state.append("consults", dict(good, **fields))
                data = self.build(plan, run)
                self.assertEqual(len(data["completed"]), completed)
                self.assertEqual(any("do not name" in warning for warning in data["warnings"]), not completed)
                ledger.unlink()

    def test_a_receipt_whose_ledger_line_is_not_a_verdict_is_a_lost_consult_too(self):
        plan, run = make_manifest(("t1", [], {}), ("t2", [], {})), make_run({"t1": done()})
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)
        decision = f"supervise:{RUN}:t2:1"
        self.state.append("consults", {"decision": decision, "status": "failed", "exit": 1})
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)
        _receipt_path(self.state, decision).write_text(json.dumps({"decision": decision}), encoding="utf-8")
        self.assertEqual(self.build(plan, run)["completed"], [])

    def test_a_run_that_does_not_name_its_manifest_verifies_nothing(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)
        data = report.build_report_data(plan, run, report.collect_records(self.state, run))
        self.assertEqual(data["completed"], [])
        self.assertIn("does not say which manifest", data["attention"][0]["reason"])

    def test_a_state_path_that_no_file_can_have_is_incomplete_not_a_crash(self):
        records = report.collect_records(State(Path("bad\0state")), make_run({}))
        self.assertFalse(records["consults_complete"])

    def test_a_ledger_that_alone_cannot_be_looked_at_is_not_the_same_as_none(self):
        real = os.lstat

        def refuse(path, *more, **options):
            if str(path).endswith("consults.jsonl"):
                raise PermissionError("no")
            return real(path, *more, **options)
        self.state.root.mkdir()
        self.assertTrue(report.collect_records(self.state, make_run({}))["consults_complete"])
        with mock.patch("agentsitter.report.os.lstat", side_effect=refuse):
            self.assertFalse(report.collect_records(self.state, make_run({}))["consults_complete"])

    def test_only_a_place_that_is_truly_empty_counts_as_no_records(self):
        empty = {"commit_sha": None, "review": None, "empty_diff": True}
        plan, run = make_manifest(("t1", [], {"allow_empty_diff": True})), make_run({"t1": done(**empty)})
        root = self.state.root
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)
        root.mkdir()
        for name in ("receipts", "consults.jsonl"):
            (root / name).write_text("", encoding="utf-8")
            self.assertEqual(len(self.build(plan, run)["completed"]), int(name == "consults.jsonl"))
            (root / name).unlink()
        root.rmdir()
        root.write_text("", encoding="utf-8")
        self.assertEqual(self.build(plan, run)["completed"], [])
        root.unlink()
        for link in (root, root / "receipts", root / "consults.jsonl"):
            with self.subTest(link=link.name):
                link.parent.mkdir(exist_ok=True)
                try:
                    os.symlink(str(self.tmp / "nowhere"), str(link), target_is_directory=True)
                except OSError:
                    self.skipTest("this account cannot make symbolic links")
                self.assertEqual(self.build(plan, run)["completed"], [])
                link.unlink()

    def test_a_receipt_filed_under_another_decision_is_not_passed_over(self):
        empty = {"commit_sha": None, "review": None, "empty_diff": True}
        plan, run = make_manifest(("t1", [], {"allow_empty_diff": True})), make_run({"t1": done(**empty)})
        self.state.append("consults", {"decision": "other", "status": "verdict", "exit": 0})
        path = _receipt_path(self.state, "other")
        for decision, completed in (("other", 1), (f"supervise:{RUN}:t1:2", 0)):
            path.write_text(json.dumps({"decision": decision}), encoding="utf-8")
            self.assertEqual(len(self.build(plan, run)["completed"]), completed)

    def test_a_ledger_that_changes_while_the_records_are_read_is_noticed(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)
        ledger, real = self.state.root / "consults.jsonl", os.listdir
        whole = ledger.read_bytes()
        for changed in (whole * 2, whole.replace(b'"exit": 0', b'"exit": false'), b"{half"):
            def late(path):
                ledger.write_bytes(changed)
                return real(path)
            with self.subTest(changed=changed[-40:]):
                self.assertNotEqual(changed, whole)
                ledger.write_bytes(whole)
                with mock.patch("agentsitter.report.os.listdir", side_effect=late):
                    data = build_data(plan, run, report.collect_records(self.state, run))
                self.assertEqual(data["completed"], [])
                self.assertTrue(any("changed while" in warning for warning in data["warnings"]))

    def test_a_ledger_that_can_no_longer_be_read_is_noticed(self):
        real = report._read_ledger
        self.state.root.mkdir()
        for second, complete in ((([], True, None), True), (([], False, None), False)):
            with self.subTest(second=second), mock.patch("agentsitter.report._read_ledger") as read:
                read.side_effect = [real(self.state.root / "consults.jsonl", []), second]
                self.assertEqual(report.collect_records(self.state, make_run({}))["consults_complete"], complete)

    def test_a_lost_consult_is_noticed_in_whatever_order_the_receipts_are_listed(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        self.build(plan, run)
        orphan = f"supervise:{RUN}:t2:1"
        _receipt_path(self.state, orphan).write_text(json.dumps({"decision": orphan}), encoding="utf-8")
        names = sorted(os.listdir(str(self.state.root / "receipts")))
        self.assertEqual(len(names), 2)
        for order in (names, names[::-1]):
            with mock.patch("agentsitter.report.os.listdir", return_value=order):
                self.assertFalse(report.collect_records(self.state, run)["consults_complete"])

    def test_each_receipt_is_read_once(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        self.build(plan, run)
        for _ in range(5):
            self.state.append("consults", {"decision": f"supervise:{RUN}:t1:1", "status": "failed"})
        read = []

        def counted(path, limit):
            read.append(Path(path).name)
            return manifest.read_regular_file(path, limit)
        with mock.patch.object(report, "manifest_mod", mock.Mock(wraps=manifest, read_regular_file=counted,
                                                                 ManifestError=manifest.ManifestError)):
            records = report.collect_records(self.state, run)
        self.assertEqual(len(records["receipts"]), 1)
        self.assertEqual(sorted(name == "consults.jsonl" for name in read), [False, True, True])

    def test_request_ids_must_be_a_list(self):
        plan = make_manifest(("t1", [], {}))
        for value in (False, 0, "", {}, "a", [1]):
            with self.subTest(value=value), self.assertRaisesRegex(report.ReportError, "request_ids"):
                build_data(plan, make_run({"t1": {"status": "failed", "request_ids": value}}))
        self.assertEqual(len(build_data(plan, make_run({"t1": {"request_ids": None}}))["attention"]), 1)

    def test_a_ledger_that_goes_away_while_it_is_read_is_not_the_same_as_none(self):
        self.state.append("consults", {"decision": "changeset:a", "status": "failed"})
        with mock.patch("agentsitter.manifest.os.open", side_effect=FileNotFoundError("gone")):
            records = report.collect_records(self.state, make_run({}))
        self.assertFalse(records["consults_complete"])

    def test_state_that_cannot_be_looked_at_is_not_the_same_as_none(self):
        empty = {"commit_sha": None, "review": None, "empty_diff": True}
        plan, run = make_manifest(("t1", [], {"allow_empty_diff": True})), make_run({"t1": done(**empty)})
        for error, completed in ((None, 1), (PermissionError, 0), (NotADirectoryError, 0)):
            for target in ("agentsitter.report.os.lstat", "agentsitter.manifest.os.lstat"):
                with self.subTest(error=error, target=target):
                    with mock.patch(target, side_effect=error("no") if error else os.lstat):
                        records = report.collect_records(self.state, run)
                    data = build_data(plan, run, records)
                    self.assertEqual(len(data["completed"]), completed)

    def test_only_the_review_of_the_latest_attempt_counts(self):
        plan = make_manifest(("t1", [], {}), ("t2", [], {}))
        review = dict(done()["review"], decision=f"supervise:{RUN}:t1:2")
        run = make_run({"t1": done(retry_count=1, review=review)})
        for decision, completed in ((f"supervise:{RUN}:t1:1", 1), (f"supervise:{RUN}:t2:3", 1),
                                    ("supervise:other:t1:3", 1), (f"supervise:{RUN}:t1:3", 0),
                                    (f"supervise:{RUN}:t1:1000000", 0), (f"supervise:{RUN}:t1:" + "9" * 5000, 0),
                                    (f"supervise:{RUN}:t1:03", 0), (f"supervise:{RUN}:t1:x", 0)):
            with self.subTest(decision=decision[:60]):
                self.assertEqual(len(self.build(plan, run)["completed"]), 1)
                records = report.collect_records(self.state, run)
                records["consults"].append({"decision": decision, "status": "failed"})
                self.assertEqual(len(build_data(plan, run, records)["completed"]), completed)

    def test_a_task_retried_more_than_it_may_be_is_not_verified(self):
        def completed(retries, cfg=None, **fields):
            plan = make_manifest(("t1", [], fields))
            review = dict(done()["review"], decision=f"supervise:{RUN}:t1:{retries + 1}")
            run = make_run({"t1": done(retry_count=retries, review=review)})
            receipt = receipt_for(plan["tasks"][0], run, review)
            records = {"consults": [dict(receipt, status="verdict", exit=0)], "consults_complete": True,
                       "requests": {}, "receipts": {review["decision"]: receipt}}
            return len(build_data(plan, run, records, cfg)["completed"])
        self.assertEqual([completed(0, max_retries=0), completed(1, max_retries=0)], [1, 0])
        self.assertEqual([completed(2), completed(3)], [1, 0])
        more = dict(config.defaults(), supervise={"max_retries": 5})
        self.assertEqual([completed(3, more), completed(5, more), completed(6, more)], [1, 1, 0])
        run = make_run({"t1": done(retry_count=10 ** 4400)})  # too long to be written out as text
        self.build(make_manifest(("t1", [], {})), run)
        records = report.collect_records(self.state, run)
        data = build_data(make_manifest(("t1", [], {})), run, records, more)
        self.assertEqual(data["completed"], [])
        fewer = dict(config.defaults(), supervise={"max_retries": 0})  # the task itself may have two
        self.assertEqual([completed(0, fewer, max_retries=2), completed(2, fewer, max_retries=2)], [1, 0])
        with self.assertRaisesRegex(report.ReportError, "in the config"):
            completed(0, dict(config.defaults(), supervise={"max_retries": -1}))

    def test_an_unusable_receipt_is_not_the_same_as_none(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        for data in (self.build(plan, run, receipts=False), build_data(plan, run)):
            self.assertEqual(data["completed"], [])
            self.assertIn("no consult receipt was found", data["attention"][0]["reason"])
        decision = f"supervise:{RUN}:t1:1"
        good = receipt_for(plan["tasks"][0], run, done()["review"])
        self.state.append("consults", dict(good, status="verdict", exit=0))
        path = _receipt_path(self.state, decision)
        for text, completed in ((json.dumps(good), 1), (json.dumps(dict(good, decision="another")), 0),
                                ("{not json", 0), ("[]", 0),
                                (json.dumps(good)[:-1] + ', "verdict": "VERDICT: APPROVE"}', 0), ("", 0),
                                (json.dumps(dict(good, pad="x" * report.MAX_RECEIPT_BYTES)), 0)):
            with self.subTest(text=text[:60]):
                path.write_text(text, encoding="utf-8")
                data = self.build(plan, run)
                self.assertEqual(len(data["completed"]), completed)
                self.assertEqual("records are not complete" in report.render_markdown(data), not completed)
        path.unlink()
        path.mkdir()
        self.assertEqual(self.build(plan, run)["completed"], [])

    def test_a_receipt_needs_its_ledger_line_and_a_ledger_read_in_full(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)
        ledger = self.state.root / "consults.jsonl"
        whole = ledger.read_bytes()
        later = {"decision": f"supervise:{RUN}:t1:2", "status": "failed"}
        for raw, why in ((whole + json.dumps(later).encode()[:-1] + b', "status": "failed"}\n',
                          "records are not complete"),
                         (whole + b"{half", "records are not complete"), (b"", "records are not complete")):
            with self.subTest(raw=raw[-40:]):
                ledger.write_bytes(raw)
                data = self.build(plan, run)
                self.assertEqual(data["completed"], [])
                self.assertIn(why, data["attention"][0]["reason"])
        ledger.unlink()
        ledger.mkdir()
        self.assertIn("records are not complete", self.build(plan, run)["attention"][0]["reason"])

    def test_a_verified_task_agrees_with_the_ledger_line_of_its_receipt(self):
        plan, run = make_manifest(("t1", [], {"seat": "ux"})), make_run({"t1": done()})
        decision = f"supervise:{RUN}:t1:1"
        line = {"decision": decision, "seat": "ux", "builder": "claude", "advisor": "codex", "model": None,
                "status": "verdict", "exit": 0}
        self.assertEqual(len(self.build(plan, run)["completed"]), 1)
        whole = {key: line[key] for key in line if key != "exit"}
        cases = [([dict(line, **fields)], completed) for fields, completed in (
            ({}, 1), ({"seat": "code"}, 0), ({"model": "m"}, 0), ({"advisor": "grok"}, 0),
            ({"verdict": "VERDICT: APPROVE"}, 1), ({"verdict": "VERDICT: CHANGES_REQUESTED"}, 0),
            ({"verdict": None}, 0),
            ({"exit": 1}, 0), ({"exit": False}, 0), ({"exit": None}, 0), ({"exit": 0.0}, 0))]
        # A second verdict whose own receipt was never written leaves the first one's in place.
        cases += [([whole], 0), ([], 0), ([line, line], 0),
                  ([line, dict(line, status="failed", exit=1)], 1), ([dict(line, status="no_verdict"), line], 1)]
        for lines, completed in cases:
            with self.subTest(lines=lines):
                records = dict(report.collect_records(self.state, run), consults=lines)
                self.assertEqual(len(build_data(plan, run, records)["completed"]), completed)

    def test_a_model_is_a_name_or_null(self):
        plan, run = make_manifest(("t1", [], {})), make_run({"t1": done()})
        for ours, theirs, completed in (("m", "m", 1), (None, None, 1), (False, 0, 0), (0, 0, 0), ([], [], 0)):
            with self.subTest(ours=ours, theirs=theirs):
                receipt = receipt_for(plan["tasks"][0], run, done()["review"], model=ours)
                line = dict(receipt, model=theirs, status="verdict", exit=0)
                data = build_data(plan, run, {
                    "consults": [line], "consults_complete": True, "requests": {},
                    "receipts": {receipt["decision"]: receipt}})
                self.assertEqual(len(data["completed"]), completed)

    def test_an_allowed_empty_diff_needs_no_commit_or_review_but_still_its_checks(self):
        plan = make_manifest(("t1", [], {"allow_empty_diff": True}))
        empty = {"commit_sha": None, "review": None, "empty_diff": True}
        data = self.build(plan, make_run({"t1": done(**empty)}))
        self.assertIn("| no changes | 2 passed | - |", report.render_markdown(data))
        for fields in ({"verify_results": []}, {"empty_diff": None}, {"empty_diff": 1}, {"commit_sha": SHA},
                       {"review": {"advisor": "codex", "verdict": "VERDICT: CHANGES_REQUESTED"}},
                       {"commit_sha": SHA, "review": done()["review"]}):
            with self.subTest(fields=fields):
                data = self.build(plan, make_run({"t1": done(**{**empty, **fields})}))
                self.assertEqual(data["completed"], [])

    def test_an_empty_diff_is_held_to_the_latest_attempt_as_well(self):
        plan = make_manifest(("t1", [], {"allow_empty_diff": True, "max_retries": 1}))
        empty = {"commit_sha": None, "review": None, "empty_diff": True}
        read = {"consults": [], "consults_complete": True, "receipts": {}, "requests": {}}
        for retries, attempts, complete, completed in ((0, (), True, 1), (1, (1,), True, 1), (2, (), True, 0),
                                                       (-1, (), True, 0),
                                                       (0, (2,), True, 0), (1, (2,), True, 0), (0, (), False, 0)):
            with self.subTest(retries=retries, attempts=attempts, complete=complete):
                lines = [{"decision": f"supervise:{RUN}:t1:{number}", "status": "failed"} for number in attempts]
                data = build_data(plan, make_run({"t1": done(retry_count=retries, **empty)}),
                                                dict(read, consults=lines, consults_complete=complete))
                self.assertEqual(len(data["completed"]), completed)
        self.assertEqual(build_data(plan, make_run({"t1": done(**empty)}))["completed"], [])


class DecisionsTest(Base):
    def consult(self, decision, verdict="VERDICT: APPROVE", receipt=True, **fields):
        record = {"decision": decision, "seat": "code", "builder": "claude", "advisor": "codex", "model": None,
                  "status": "verdict", "exit": 0, **fields}
        self.state.append("consults", dict(record, at=0))
        if receipt:
            _receipt_path(self.state, decision).write_text(json.dumps(dict(record, verdict=verdict)), encoding="utf-8")

    def decisions(self):
        return self.build(make_manifest(("t1", [], {})), make_run({}))["advisor_decisions"]

    def test_a_consult_is_joined_to_its_receipt_and_its_task(self):
        self.consult(f"supervise:{RUN}:t1:1", "VERDICT: APPROVE with | care")
        self.consult("sha256:feed", "VERDICT: use option B")
        self.consult("supervise:other-run:t1:1")
        first, second, third = self.decisions()
        self.assertEqual((first["task"], first["at"], first["verdict"]),
                         ("t1", "1970-01-01 00:00:00Z", "VERDICT: APPROVE with | care"))
        self.assertEqual((second["task"], second["verdict"]), ("", "VERDICT: use option B"))
        self.assertEqual(third["task"], "")
        text = section(report.render_markdown(self.build(make_manifest(("t1", [], {})), make_run({}))), 2)
        self.assertIn("APPROVE with \\| care", text)

    def test_a_receipt_is_never_credited_to_another_consult(self):
        self.consult("d", receipt=False, status="failed", exit=1)
        self.consult("d", "VERDICT: ESCALATE")
        self.consult("d", "VERDICT: APPROVE")
        self.consult("lost", receipt=False)
        self.consult("other", receipt=False, advisor="grok")
        _receipt_path(self.state, "other").write_text(
            json.dumps({"decision": "other", "advisor": "codex", "verdict": "VERDICT: APPROVE"}), encoding="utf-8")
        verdicts = [item["verdict"] for item in self.decisions()]
        self.assertIn("did not succeed", verdicts[0])
        self.assertIn("Replaced by a later", verdicts[1])
        self.assertEqual(verdicts[2], "(several verdicts on this decision; may be an earlier one's) VERDICT: APPROVE")
        self.assertIn("does not match", verdicts[3])
        self.assertIn("does not match", verdicts[4])

    def test_every_shared_field_of_a_receipt_must_match(self):
        for field, other in (("decision", "x"), ("advisor", "grok"), ("builder", "gemini"), ("seat", "ux"),
                             ("model", "m")):
            with self.subTest(field=field):
                self.consult(field)
                path = _receipt_path(self.state, field)
                path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), field: other}),
                                encoding="utf-8")
                self.assertIn("does not match", self.decisions()[-1]["verdict"])

    def test_a_receipt_without_its_evidence_is_not_shown_as_a_verdict(self):
        for missing in ({"advisor": None}, {"builder": None}, {"seat": None},
                        {"advisor": "claude"}, {"seat": ["code"]}):
            with self.subTest(missing=missing):
                self.consult(f"d{missing}", "VERDICT: APPROVE", **missing)
                self.assertIn("does not match", self.decisions()[-1]["verdict"])
        for side in ("record", "receipt"):  # a null model is an answer, a missing one is not
            decision = f"no model in {side}"
            whole = {"decision": decision, "seat": "code", "builder": "claude", "advisor": "codex", "model": None,
                     "status": "verdict", "exit": 0, "verdict": "VERDICT: APPROVE"}
            part = {key: value for key, value in whole.items() if key != "model"}
            self.state.append("consults", part if side == "record" else whole)
            _receipt_path(self.state, decision).write_text(
                json.dumps(whole if side == "record" else part), encoding="utf-8")
            self.assertIn("does not match", self.decisions()[-1]["verdict"])
        self.consult("e", None)
        self.assertIn("does not match", self.decisions()[-1]["verdict"])

    def test_unreadable_ledger_lines_are_counted_not_hidden(self):
        self.consult("d")
        with open(self.state.root / "consults.jsonl", "ab") as handle:
            handle.write(b'{"half": \n[1]\n\xff\n\n' + b"[" * 100000 + b"\n")
        data = self.build(make_manifest(("t1", [], {})), make_run({}))
        self.assertEqual(len(data["advisor_decisions"]), 1)
        self.assertIn("4 line(s)", data["warnings"][0])
        self.assertIn("4 line(s)", report.render_markdown(data))

    def test_only_the_most_recent_consults_are_listed_and_that_is_said(self):
        lines = [{"decision": f"changeset:{number}", "status": "failed"} for number in range(501)]
        read = {"consults_complete": True, "receipts": {}, "requests": {}}
        for count, first, warned in ((500, 0, False), (501, 1, True)):
            data = build_data(make_manifest(("t1", [], {})), make_run({}), dict(read, consults=lines[:count]))
            self.assertEqual(len(data["advisor_decisions"]), 500)
            self.assertEqual(data["advisor_decisions"][0]["decision"], f"changeset:{first}")
            self.assertEqual(any("Only the last 500 of 501" in warning for warning in data["warnings"]), warned)

    def test_a_ledger_that_is_not_a_file_is_a_warning(self):
        (self.state.root / "consults.jsonl").mkdir(parents=True)
        self.assertIn("could not be read", self.build(make_manifest(("t1", [], {})), make_run({}))["warnings"][0])

    def test_odd_record_values_do_not_stop_the_report(self):
        self.state.append("consults", {"decision": ["x"], "status": "verdict", "at": 10 ** 30, "advisor": {"a": 1}})
        self.state.append("consults", {})
        report.render_markdown(self.build(make_manifest(("t1", [], {})), make_run({})))

    def test_reading_the_state_creates_nothing(self):
        run = make_run({"t1": {"status": "blocked_lane3", "request_ids": ["0" * 16]}})
        self.build(make_manifest(("t1", [], {})), run)
        self.assertFalse(self.state.root.exists())
        self.state.root.mkdir()
        self.build(make_manifest(("t1", [], {})), run)
        self.assertEqual(list(self.state.root.iterdir()), [])


class PendingTest(Base):
    def pending(self, entry, *more, **fields):
        plan = make_manifest(("t1", [], {}), *more)
        data = self.build(plan, make_run({"t1": entry}, **fields))
        return data["pending_approvals"][0], report.render_markdown(data)

    def test_the_exact_commands_the_ttl_and_the_note_are_shown(self):
        commit = {"kind": "git-commit", "tree": "c" * 40, "parent": SHA, "repo": WORKTREE}
        for action in (self.command(), commit, dict(commit, parent="none")):
            with self.subTest(kind=action["kind"]):
                item, text = self.pending(self.blocked(action))
                request_id = gate.request_id_for(action)
                command = f"agentsitter approve --cwd {WORKTREE} {request_id}"
                self.assertEqual(item["requests"][0]["approve_command"], command)
                body = section(text, 3)
                for part in (f"`{command}`", "valid for 900 seconds", report.NOT_RESUMABLE_NOTE,
                             f"`agentsitter supervise --resume {RUN}`"):
                    self.assertIn(part, body)

    def test_the_ttl_comes_from_the_config(self):
        cfg = config.merge(config.defaults(), {"approval": {"ttl_seconds": 60}})
        run = make_run({"t1": self.blocked(self.command())})
        data = build_data(make_manifest(("t1", [], {})), run,
                                        report.collect_records(self.state, run), cfg)
        self.assertIn("valid for 60 seconds", report.render_markdown(data))

    def test_an_edit_is_shown_as_not_resumable_with_no_command(self):
        detail = {"file_path": "x"}
        action = {"kind": "edit", "tool": "Write", "path": "x", "input_sha256": gate.detail_digest(detail)}
        entry = {"status": "blocked_lane3", "request_ids": [gate.open_request(self.state, action, detail)]}
        item, text = self.pending(entry, ("t2", ["t1"], {}))
        self.assertEqual((item["requests"][0]["kind"], item["resumable"], item["unblocks"], item["still_blocked"]),
                         ("edit", False, [], ["t2"]))
        self.assertIn("Not resumable by an approval.", text)
        self.assertNotIn("agentsitter approve", text)
        self.assertNotIn("--resume", text)

    def test_no_part_of_a_request_or_a_reason_shows_a_credential_by_being_written_out_escaped(self):
        for name in ("pass\u200bword=hunter2", "pass\x1b[0mword=hunter2"):
            actions = [{"kind": "command", "command": [name], "cwd": {name: name}},
                       {"kind": "odd", "what": name, name: 1},
                       {"kind": "odd", "what": [name]},
                       {"kind": "git-push", "remote": [name], "updates": [[name, "", [name]]]},
                       {"kind": "git-commit", "tree": [name], "parent": name, "repo": name}, {"kind": [name]}]
            for action in actions:
                with self.subTest(action=ascii(action)):
                    item, text = self.pending(self.blocked(action, reason=[name]), run_branch=[name],
                                              base_sha={name: 1})
                    self.assertNotIn("hunter2", text)
                    self.assertNotIn("hunter2", json.dumps(item))
                    self.assertIn("Reason: (a list)", text)
        action = dict(self.command(), **{"command\u200b": "echo safe"})
        item, text = self.pending(self.blocked(action))
        self.assertIn("make release", item["requests"][0]["summary"])
        self.assertNotIn("echo safe", text)
        push = {"kind": "git-push", "remote": "origin", "updates": [["a", SHA, "b", SHA]]}
        item, _ = self.pending(self.blocked(push))
        self.assertEqual(item["requests"][0]["summary"], "push to origin: a -> b")

    def test_a_task_that_cannot_be_resumed_gets_no_command_for_any_of_its_requests(self):
        edit = {"kind": "edit", "tool": "Write", "path": "/srv/x"}
        for actions, shown in (((self.command(),), True), ((self.command(), edit), False)):
            with self.subTest(actions=len(actions)):
                item, text = self.pending(self.blocked(*actions))
                self.assertEqual(any(request["approve_command"] for request in item["requests"]), shown)
                self.assertEqual("agentsitter approve" in text, shown)
                self.assertEqual("Approving this is not enough" in text, not shown)

    def test_a_request_that_does_not_verify_gets_no_command(self):
        entry = self.blocked(self.command())
        path = self.state.approvals / f"{entry['request_ids'][0]}.request.json"
        path.write_text(path.read_text(encoding="utf-8").replace("make release", "make coffee"), encoding="utf-8")
        for request_ids in (entry["request_ids"], ["f" * 16], ["x; rm -rf ~"], ["../../x"], []):
            with self.subTest(request_ids=request_ids):
                item, text = self.pending({"status": "blocked_lane3", "request_ids": request_ids})
                self.assertFalse(item["resumable"])
                self.assertNotIn("agentsitter approve", text)

    def test_unblocked_tasks_leave_out_what_something_else_still_holds(self):
        plan = make_manifest(("late", ["mid"], {}), ("t1", [], {}), ("mid", ["t1", "ok"], {}), ("ok", [], {}),
                             ("bad", [], {}), ("both", ["t1", "bad"], {}), ("after", ["both"], {}), ("free", [], {}))
        run = make_run({"t1": self.blocked(self.command()), "ok": done("ok"), "bad": {"status": "failed"},
                        "late": {"status": "skipped"}, "mid": {"status": "skipped"}})
        [item] = self.build(plan, run)["pending_approvals"]
        self.assertEqual(item["unblocks"], ["late", "mid"])
        self.assertEqual(item["still_blocked"], ["both", "after"])

    def test_an_incomplete_action_gets_no_command(self):
        for action in ({"kind": "command"}, {"kind": "command", "command": " ", "cwd": "/x"}, {"kind": ["command"]},
                       {"kind": "git-commit", "tree": "c" * 40}, {"kind": "git-push", "remote": "origin"}, {},
                       {"kind": "git-commit", "tree": "invalid", "parent": SHA, "repo": WORKTREE},
                       {"kind": "git-commit", "tree": "none", "parent": SHA, "repo": WORKTREE},
                       {"kind": "git-commit", "tree": "c" * 40, "parent": "invalid", "repo": WORKTREE}):
            with self.subTest(action=action):
                item, text = self.pending(self.blocked(action))
                self.assertFalse(item["resumable"])
                self.assertNotIn("agentsitter approve", text)

    def test_a_task_that_does_not_wait_for_an_approval_gets_no_command(self):
        for status in ("needs_review", "failed", "skipped", "in_progress"):
            entry = dict(self.blocked(self.command()), status=status)
            data = self.build(make_manifest(("t1", [], {})), make_run({"t1": entry}))
            with self.subTest(status=status):
                self.assertEqual([request["approve_command"] for request in data["attention"][0]["requests"]], [None])
                self.assertNotIn("agentsitter approve", report.render_json(data) + report.render_markdown(data))

    def test_a_task_that_can_already_run_is_not_credited_to_the_approval(self):
        plan = make_manifest(("t1", [], {}), ("mid", ["t1"], {}), ("next", ["mid"], {}))
        run = make_run({"t1": self.blocked(self.command()), "mid": done("mid")})
        [item] = self.build(plan, run)["pending_approvals"]
        self.assertEqual((item["unblocks"], item["still_blocked"]), ([], []))

    def test_a_failed_task_downstream_is_not_called_unblocked(self):
        plan = make_manifest(("t1", [], {}), ("bad", ["t1"], {}), ("next", ["bad"], {}))
        run = make_run({"t1": self.blocked(self.command()), "bad": {"status": "failed"}})
        [item] = self.build(plan, run)["pending_approvals"]
        self.assertEqual((item["unblocks"], item["still_blocked"]), ([], ["bad", "next"]))

    def test_the_worktree_path_is_quoted_or_no_command_is_shown(self):
        drive = "C" + ":"
        cases = [
            ("/srv/my work", '"/srv/my work"'), ("/srv/$(reboot)", None),
            ("/srv/a$&whoami&rem x", None), ("/srv/a`b", None),
            ("/srv/it's", '"/srv/it\'s"'), (drive + "\\work\\run", drive + "/work/run"),
            (drive + "\\my work", f'"{drive}/my work"'), (drive + "\\$x&whoami&rem x", None),
            ("//server/share/$x&whoami&rem x", None), ("//server/a b", '"//server/a b"'),
            (drive + "\\a&b", f'"{drive}/a&b"'), ("/srv/password=hunter2", None), ("/srv/" + GITHUB_TOKEN, None),
            ("relative/path", None), ("--key=/x", None), ("/srv/a\nb", None), ("/srv/a\u202eb", None),
            ("/srv/a \u201d; b", None), (None, None), (7, None),
        ]
        entry = self.blocked(self.command())
        for path, quoted in cases:
            with self.subTest(path=path):
                item, text = self.pending(entry, worktree=path)
                command = item["requests"][0]["approve_command"]
                if quoted is None:
                    self.assertIsNone(command)
                    self.assertIn("no approve command is shown", text)
                else:
                    self.assertEqual(command, f"agentsitter approve --cwd {quoted} {entry['request_ids'][0]}")
                    self.assertIn(command, text)

    def test_a_long_path_is_never_shortened_in_the_command(self):
        path = "/srv/" + "d" * 3000
        item, text = self.pending(self.blocked(self.command()), worktree=path)
        self.assertIn(f"--cwd {path} ", item["requests"][0]["approve_command"])
        self.assertIn(f"--cwd {path} ", text)


class AttentionTest(Base):
    def test_failures_escalations_and_blocked_tasks_carry_their_reasons(self):
        plan = make_manifest(("bad", [], {}), ("look", [], {}), ("next", ["bad"], {}), ("idle", [], {}))
        run = make_run({"bad": {"status": "failed", "reason": "check two failed"},
                        "look": {"status": "needs_review", "reason": "secret-scan: GitHub token",
                                 "parked_ref": f"refs/agentsitter/parked/{RUN}/look", "patch": "artifacts/look.patch"},
                        "next": {"status": "skipped"}})
        text = section(report.render_markdown(self.build(plan, run)), 4)
        for part in ("| bad | Do bad | failed | check two failed |", "secret-scan: GitHub token",
                     f"work parked at refs/agentsitter/parked/{RUN}/look", "patch artifacts/look.patch",
                     "| next | Do next | skipped | waiting on bad |", "| idle | Do idle | ready | - |"):
            self.assertIn(part, text)


class RunRecordTest(Base):
    def test_a_record_that_does_not_fit_the_manifest_is_refused(self):
        plan = make_manifest(("t1", [], {}))
        cases = [([], "tasks must map"), (make_run([]), "tasks must map"), (make_run({"t1": "done"}), "tasks must map"),
                 (make_run({}, v=True), "v must be"), (make_run({}, run_id="x; reboot"), "run_id"),
                 (make_run({}, run_id=RUN + "\n"), "run_id"), (make_run({}, run_id="-x"), "run_id"),
                 (make_run({}, run_id=GITHUB_TOKEN), "looks like a credential"),
                 (make_run({"ghost": {}}), "does not have: ghost"),
                 (make_run({}, manifest_sha256="0"), "different manifest"),
                 (make_run({"t1": {"request_ids": [1]}}), "list of strings")]
        for run, pattern in cases:
            with self.subTest(pattern=pattern), self.assertRaisesRegex(report.ReportError, pattern):
                self.build(plan, run)
        self.build(plan, make_run({}, manifest_sha256=manifest.snapshot_digest(plan)))

    def test_leaving_out_the_state_is_said_in_the_report(self):
        data = build_data(make_manifest(("t1", [], {})), make_run({}))
        self.assertIn("state was not read", report.render_markdown(data))


class SanitizeTest(unittest.TestCase):
    def test_terminal_escapes_and_control_characters_are_removed(self):
        cases = [("\x1b[31mred\x1b[0m", "red"), ("\x9b2Jx", "x"), ("a\x1b]0;title\x07b", "ab"),
                 ("\x1b]8;;https://example.com/\x1b\\link\x1b]8;;\x1b\\", "link"), ("a\x1bPq#0\x1b\\b", "ab"),
                 ("a\r\n\tb\x00\x08c\x7f\x85d", "a bc d"), ("a\u202eb\u200bc\ufeffd", "abcd"),
                 ("a\u2028b", "a b"), ("a\ud800b", "ab"), ("  a   b  ", "a b"), ("", ""), (None, ""), (7, "7")]
        for text, wanted in cases:
            with self.subTest(text=ascii(text)):
                self.assertEqual(report.sanitize_display(text), wanted)

    def test_a_cut_does_not_uncover_half_a_credential(self):
        long = "x" * report.MAX_DISPLAY_INPUT
        for middle in ("\x1b]0;window ", "\x1bPq \x07 ", "\x9d0;w ", "\u00a0"):
            with self.subTest(middle=ascii(middle)):
                shown = report.clean_text(f"see https://bob:hunter2{middle}{long}\x07@host")
                self.assertEqual(shown, "see...")
        end = "see https://bob:hunter2\x1b]0;window " + long
        self.assertEqual(report.clean_text(end[:report.MAX_DISPLAY_INPUT - 1] + "\x1b\\@host"), "see...")
        self.assertEqual(report.clean_text("\x1b[1mbold\x1b[0m words " + long), "bold words...")

    def test_an_ordinary_blank_beside_an_odd_one_still_ends_the_value(self):
        for blanks in ("\u00a0 ", " \u00a0", "\u00a0\n"):
            with self.subTest(blanks=ascii(blanks)):
                self.assertEqual(report.clean_text(f"password=x{blanks}next"), "password=*** next")

    def test_credentials_are_hidden(self):
        cases = [
            "https://user:hunter2@host/x", "https://user:hun@ter2@host/x", "postgres://u:hunter2@db",
            "password=hunter2", "PASSWORD: hunter2", "password: hunter2.txt", "token: hunter2",
            "secret: a/hunter2", "token: hunter2.txt", "secret: hunter2.io", "GitHub token: hunter2.py (commit x)",
            "password=ab,hunter2", 'password="ab hunter2', "password='ab hunter2", 'password="ab\\" hunter2"',
            '{\\"password\\": \\"ab hunter2\\"}', 'curl -u "bob:ab hunter2"', "Bearer hunterhunter2",
            'Authorization: Bearer "hunter2 x"', "Authorization: 'hunter2'", 'Bearer "hunter2"',
            'curl -u bob:"my hunter2"', "curl -u 'bob':'my hunter2'", 'password=ab"c hunter2"', "token=a\\ hunter2",
            "curl -H 'Authorization: Bearer hunter2' x",
            "curl -H 'Authorization: Bearer abc12345' -H 'X-API-Key: hunter2'",
            "curl -H 'token: abc' -H 'api_key: hunter2' -H 'X-Auth-Token: hunter2'", "Authorization: ApiKey hunter2==",
            '{"authorization": "Custom hunter2"}', "curl -u :hunter2 https://example.com/",
            'password="ab token=cd hunter2"', 'Authorization: Digest username="u", nonce="n", response="hunter2"',
            "Cookie: a=b; sessionid=hunter2", "curl -H 'Set-Cookie: hunter2' x", "PHPSESSIONID=hunter2",
            "https://example.com/a?X-Amz-Signature=hunter2", "https://example.com/a?b=c&X-Goog-Signature=hunter2",
            "curl -U bob:hunter2 -x http://proxy.example x", "curl --proxy-user bob:hunter2 x",
            "curl -sSu bob:hunter2 x", "curl -4sSU bob:hunter2 x", "https://example.com/?sig='hunter2'",
            "https://example.com/?a=b&sig=ab'hunter2'",
            "password='it'\\''s hunter2'", "https://example.com/?sig='it'\\''s hunter2'",
            'password=\\"a\\"b" hunter2"', 'tool --password \\"a\\"b" hunter2"', 'curl -u \\"a:\\"b" hunter2" x',
            '{\\"password\\": \\"ab\\\\\\" hunter2\\"}',
            "curl -4u bob\" smith\":hunter2 x", "curl -u bob\\ smith:hunter2 x", "https://bob:pa'hunter2@host/x",
            "MYSQL_PASS=hunter2", "tool --db-pass hunter2", "AccountKey=hunter2;", "passphrase: hunter2",
            KEY_BEGIN + "\nhunter2\n-----END PRIVATE KEY-----",
            RSA_KEY_BEGIN + "\nhunter2",
            '{"api_key": "hunter2"}', "DB_PASSWORD='hunter2 x'",
            "https://example.com/?token=hunter2&a=1", "https://example.com/?a=1&sig=hunter2",
            "tool --password hunter2", "tool --api-key=hunter2", "curl -u bob:hunter2 https://example.com/",
            "curl --user bob:hunter2 x", "Authorization: Basic hunter2", "authorization: hunter2",
            "Bearer hunter2hunter2", "pass\u200bword=hunter2", "password=\x1b[0mhunter2", "pass\x00word=hunter2",
            "curl -u bob:ab\u00a0hunter2", "password=ab\u3000hunter2", "tool --password ab\rhunter2",
            "password=ab\u2003hunter2 x", "a\u200b" + GITHUB_TOKEN.replace(GITHUB_TOKEN[8:], "hunter2" * 6),
        ]
        for text in cases:
            with self.subTest(text=ascii(text)):
                self.assertNotIn("hunter2", report.sanitize_display(text))
                self.assertNotIn("hunter2", report.clean_text(text))
        for token in (GITHUB_TOKEN, JWT, GITHUB_TOKEN[:9] + "\u200b" + GITHUB_TOKEN[9:]):
            with self.subTest(token=ascii(token[:12])):
                self.assertEqual(report.clean_text(f"used {token} here"), "used *** here")
        self.assertEqual(report.clean_text("Bearer abcdefghijklmnop"), "Bearer ***")
        self.assertNotIn("hunter2", report.clean_text('password="hunter2 ' + "z" * 17000 + '"'))

    def test_ordinary_text_is_left_alone(self):
        for text in ("Do t1", "VERDICT: APPROVE", "https://example.com/a@b", "the bearer of news",
                     "check tokens and secrets", "secret-scan: GitHub token",
                     "secret-scan: GitHub token: src/my app.py (commit 0123456789ab)",
                     "Google OAuth token or client secret: a/b-c.json (commit 0123456789ab)", "a snake_case_name",
                     "a -u flag", "caf\u00e9"):
            with self.subTest(text=text):
                self.assertEqual(report.sanitize_display(text), text)

    def test_markdown_structure_is_escaped(self):
        self.assertEqual(report.sanitize_display("a|b"), "a\\|b")
        self.assertEqual(report.sanitize_display("a\\|b"), "a\\\\\\|b")
        self.assertEqual(report.sanitize_display("![x](y) `z` <b>"), "!\\[x\\](y) \\`z\\` \\<b\\>")
        self.assertEqual(report.sanitize_display("~~a~~ **b** _c_ d_e"), "\\~\\~a\\~\\~ \\*\\*b\\*\\* \\_c\\_ d_e")

    def test_the_cap_counts_escapes_and_does_not_split_them(self):
        self.assertEqual(report.sanitize_display("x" * 160), "x" * 160)
        self.assertEqual(report.sanitize_display("x" * 161), "x" * 157 + "...")
        for limit in range(12):
            out = report.sanitize_display("|" * 50, limit)
            self.assertLessEqual(len(out), limit)
            self.assertRegex(out, r"^(?:\\\|)*\.{0,3}$")

    def test_a_scanner_finding_does_not_shield_a_credential_in_its_file_name(self):
        for text in ("GitHub token: Bearer hunter2222 (commit 0123456789ab)",
                     "GitHub token: a password: hunter2222 (commit 0123456789ab)"):
            with self.subTest(text=text):
                self.assertNotIn("hunter2222", report.clean_text(text))
                self.assertNotIn("hunter2222", quote_value(text))
        whole = "GitHub token: docs/notes.txt (commit 0123456789ab)"
        self.assertEqual(report.clean_text(whole), whole)

    def test_an_escaped_quote_inside_a_value_does_not_end_it(self):
        for text in ('tool --password -ab"c hunter2"', 'token=ab"c hunter2" x', "x --token a'b hunter2' y"):
            for written in (text, json.dumps(text), json.dumps(json.dumps(text))):
                with self.subTest(written=written):
                    self.assertNotIn("hunter2", report.clean_text(written))
                    self.assertNotIn("hunter2", quote_value(written))

    def test_no_way_to_quote_a_value_shows_part_of_it_however_often_it_is_written_as_json(self):
        pieces = ("hunter", "hunter\\ hunter", "hunter\\'hunter", 'hunter\\"hunter', '"hunter \\" hunter"',
                  '"hunter \\\\"', "'hunter \" hunter'", "'hunter\\ hunter'", '"it\'s hunter"')
        for parts in itertools.product(pieces, repeat=2):
            text = "tool --password " + "".join(parts) + " && echo 'ok'"
            for level in range(4):
                with self.subTest(parts=parts, level=level):
                    self.assertNotIn("hunter", report.clean_text(text, 4000))
                    self.assertNotIn("hunter", quote_value(text))
                text = json.dumps(text)

    def test_a_name_spelled_with_json_escapes_is_read(self):
        for text in ('{"x": "pass\\u0077ord=hunter2"}', '{"x": "pass\\u200bword=hunter2"}',
                     '{"x": "token=a\\/hunter2"}', '{"x": "token=\\\'a hunter2\\\'"}'):
            with self.subTest(text=text):
                self.assertNotIn("hunter2", report.clean_text(text))
                self.assertTrue(report.clean_text(text).startswith('{"x": "'))
        for text in ("C:\\new\\table.txt", '{"a": "one\\ntwo", "b": "\\u00e9"}'):
            self.assertEqual(report.clean_text(text), text)

    def test_what_is_not_shown_never_uncovers_a_value_however_often_it_is_written_as_json(self):
        junk = ("\u200b", "\x1b[31m", "\x00")
        texts = [f"pass{char}word=hunter2" for char in junk] + [f"ok{char}token: hunter2" for char in junk]
        texts += [f"pass{char}word=ab\\{char}\\\r\nhunter2" for char in junk]
        texts += ['-u "bob:ab hunter2"', "ok\U0001f600Authorization: Basic hunter2",
                  "ok\U0001f600Autho\u200brization: Basic hunter2", "ok\x00-u bob:a\\\nhunter2",
                  "x --to\u200bken\u00a0hunter2",
                  "tool --password\tab\rhunter2",
                  "tool --password ab\u00a0hunter2", "\x1b]0;pass\u200bword=hunter2\x07"]
        for text in texts:
            for ascii_only in (True, False):
                written = text
                for level in range(4):
                    with self.subTest(text=text, ascii_only=ascii_only, level=level):
                        self.assertNotIn("hunter2", report.clean_text(written, 4000))
                        self.assertNotIn("hunter2", quote_value(written))
                    written = json.dumps(written, ensure_ascii=ascii_only)

    def test_an_escape_that_noise_or_a_cut_took_apart_is_still_read(self):
        for text in ("pass\\u00\x1b[31m77ord=hunter2", json.dumps("pass\\u00\x1b[31m77ord=hunter2"),
                     json.dumps("https://bob:hunter2\x1b]0;window " + "x" * 4100 + "\x07@host"),
                     json.dumps(json.dumps("https://bob:hunter2\x1b]0;window " + "x" * 4100 + "\x07@host")),
                     '"passwo\\u0\u200b000rd=ab\u00a0hunter2"', "\\u007\x000" * 9 + "pass\\u00\x0077ord=hunter2"):
            with self.subTest(text=text[:60]):
                self.assertNotIn("hunter2", report.clean_text(text, 4096))

    def test_a_cut_escape_takes_only_what_follows_it(self):
        text = json.dumps("\n" * 100 + "some words here\x1b]0;window " + "x" * 4100)
        self.assertTrue(report.clean_text(text, 4096).endswith("some words..."))

    def test_the_whole_user_and_password_are_hidden_in_bundled_options(self):
        for option in ("-ubobuser:hunter2", "-sSubobuser:hunter2", "-Ubobuser:hunter2", "-su bobuser:hunter2"):
            with self.subTest(option=option):
                shown = report.clean_text("curl " + option)
                self.assertNotIn("bob", shown)
                self.assertNotIn("hunter2", shown)

    def test_more_readings_than_the_limit_hide_the_text(self):
        with mock.patch("agentsitter.display.MAX_READINGS", 1):
            self.assertEqual(report.clean_text("plain words"), "plain words")
            self.assertEqual(report.clean_text("a \\n b"), "***")

    def test_too_many_overlapping_values_hide_all_the_rest(self):
        shown = report.clean_text("curl -u bob:hunter2 " + "pwd=" * 1000, 4096)
        self.assertEqual(shown, "curl -u *** pwd=***")
        shown = report.clean_text("pwd=" * 1000 + "\\" * 8 + " ordinary words", 4096)
        self.assertEqual(shown, "pwd=***")

    def test_a_password_that_starts_with_a_dash_is_hidden(self):
        for text in ("docker login --password -hunter2", "x --token --hunter2 y", "x -password '-hunter2'"):
            with self.subTest(text=text):
                self.assertNotIn("hunter2", report.clean_text(text))

    def test_a_number_too_long_to_write_out_is_named(self):
        self.assertEqual(report.clean_text(10 ** 4400), "(a very large number)")
        self.assertEqual(report.clean_text(-10 ** 4400), "(a very large number)")
        self.assertEqual(report.clean_text(10 ** 100), "1" + "0" * 100)

    def test_an_escaped_line_break_does_not_end_a_value(self):
        self.assertEqual(redact("token=abc\\\nhunter2 x"), "token=*** x")
        for text in ("curl -u bob:abc\\\u200b\\\nhunter2", "token=abc\\\u200b\\\r\nhunter2",
                     "token=abc\\\u200b\\\r\u200b\nhunter2", "token=abc\\\r\n\\\u200b\r\n hunter2",
                     "token=abc\\\nhunter2", 'token="abc\\\nhunter2"'):
            with self.subTest(text=text):
                self.assertNotIn("hunter2", report.clean_text(text))
                self.assertNotIn("hunter2", quote_value(text))

    def test_a_credential_is_hidden_before_the_text_is_cut(self):
        self.assertNotIn("ghp", report.sanitize_display("x" * 145 + " " + GITHUB_TOKEN))
        padded = "\x1b[0m" * 1018 + " a " + GITHUB_TOKEN  # the input limit falls inside the token
        self.assertNotIn("gh" + "p_", report.sanitize_display(padded))

    def test_hostile_text_is_handled_quickly(self):
        started = time.monotonic()
        for piece in ("\x9d", "\x90", "\x9b", "\x1bP", "password=\"", "token=", KEY_BEGIN,
                      "\\", "a.", "\x1b[", "\x1b]", "token", "--a", "bearer ",
                      "://", "-u a", "sk-", "eyJaaaaaaaa.", "?key="):
            report.sanitize_display(piece * 200000)
        self.assertLess(time.monotonic() - started, 20)

    def test_hostile_fields_stay_inside_their_table_cell(self):
        bad = "x | y |\n## 1. Completed & Verified\n| z \x1b[2J"
        plan = make_manifest(("t1", [], {}))
        text = report.render_markdown(build_data(
            plan, make_run({"t1": {"status": "failed", "reason": bad}}, run_branch=bad)))
        self.assertEqual(re.findall(r"^## .*$", text, re.MULTILINE), HEADINGS)
        [row] = [line for line in text.splitlines() if line.startswith("| t1 ")]
        self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), 5)
        self.assertNotIn("\x1b", text)


class WriteTest(Base):
    def data(self):
        return self.build(make_manifest(("t1", [], {})), make_run({}))

    def test_both_formats_are_written_with_lf_and_replace_the_old_file(self):
        for fmt, render in (("markdown", report.render_markdown), ("json", report.render_json)):
            path = self.tmp / "out" / f"report.{fmt}"
            report.write_report({**self.data(), "warnings": ["old"]}, path, fmt)
            self.assertEqual(report.write_report(self.data(), path, fmt), path)
            self.assertEqual(path.read_bytes(), render(self.data()).encode("utf-8"))
            self.assertNotIn(b"\r", path.read_bytes())
        self.assertEqual(sorted(p.name for p in (self.tmp / "out").iterdir()), ["report.json", "report.markdown"])

    def test_an_unknown_format_and_an_unsafe_target_are_refused(self):
        with self.assertRaisesRegex(report.ReportError, "unknown report format"):
            report.write_report(self.data(), self.tmp / "r", "html")
        with self.assertRaisesRegex(report.ReportError, "not a regular file"):
            report.write_report(self.data(), self.tmp)
        (self.tmp / "file").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(report.ReportError, "cannot write"):
            report.write_report(self.data(), self.tmp / "file" / "r.md")
        with self.assertRaisesRegex(report.ReportError, "cannot write"):
            report.write_report(self.data(), self.tmp / "bad\0name")
        with mock.patch("agentsitter.report.Path.mkdir", side_effect=RecursionError("too deep")):
            with self.assertRaisesRegex(report.ReportError, "too deep"):
                report.write_report(self.data(), self.tmp / "a" / "r.md")

    def test_a_path_in_an_error_or_a_warning_shows_no_credential(self):
        folder = self.tmp / "password=hunter2"
        folder.mkdir()
        (folder / "consults.jsonl").mkdir()
        refused = PermissionError(13, "Permission denied", str(folder))
        with mock.patch("agentsitter.report.os.replace", side_effect=refused), mock.patch("time.sleep"):
            with self.assertRaisesRegex(report.ReportError, "Permission denied") as denied:
                report.write_report(self.data(), folder / "r.md")
        with self.assertRaisesRegex(report.ReportError, "not a regular file") as odd:
            report.write_report(self.data(), folder)
        with mock.patch("agentsitter.manifest.os.lstat", side_effect=refused):
            warnings = report.collect_records(State(folder), make_run({}))["warnings"]
        self.assertIn("Permission denied", warnings[0])
        shown = ["".join(traceback.format_exception(None, caught.exception, caught.exception.__traceback__))
                 for caught in (denied, odd)]
        for text in (*shown, *warnings):
            self.assertNotIn("hunter2", text)


if __name__ == "__main__":
    unittest.main()
