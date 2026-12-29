"""The task manifest: what is accepted, what is refused, and the dependency graph."""

import copy
import json
import os
import tempfile
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

from agentsitter import config, manifest


def task(task_id, *depends_on, **fields):
    out = {"id": task_id, "title": f"Do {task_id}", "prompt": f"Work on {task_id}.",
           "verify": ["python -m unittest"]}
    if depends_on:
        out["depends_on"] = list(depends_on)
    return {**out, **fields}


def doc(*tasks, **fields):
    return {"v": 1, "name": "Night run", "tasks": list(tasks) or [task("t1")], **fields}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg = config.defaults()
        self.env = {"HOME": str(self.tmp), "AGENTSITTER_STATE_DIR": str(self.tmp / "state")}

    def validate(self, document):
        return manifest.validate_manifest(document, self.tmp, self.cfg, self.env)

    def load(self, raw):
        path = self.tmp / "tasks.json"
        path.write_bytes(raw if isinstance(raw, bytes) else json.dumps(raw).encode("utf-8"))
        return manifest.load_manifest(path, self.tmp, self.cfg, self.env)

    def refused(self, document, pattern):
        with self.assertRaisesRegex(manifest.ManifestError, pattern):
            self.validate(document)


class SchemaTest(Base):
    def test_a_minimal_manifest_gets_the_fixed_defaults(self):
        found = self.load(doc())
        self.assertEqual(found["tasks"][0], {
            "id": "t1", "title": "Do t1", "prompt": "Work on t1.", "depends_on": [],
            "verify": ["python -m unittest"], "seat": "code", "allow_empty_diff": False})
        self.assertIsNone(found["base_branch"])

    def test_every_optional_field_is_kept(self):
        found = self.validate(doc(
            task("t1", seat="ux", max_retries=0, allow_empty_diff=True),
            base_branch="release/1.x", verify_timeout_seconds=5))
        self.assertEqual((found["base_branch"], found["verify_timeout_seconds"]), ("release/1.x", 5))
        self.assertEqual((found["tasks"][0]["seat"], found["tasks"][0]["max_retries"]), ("ux", 0))
        self.assertIs(found["tasks"][0]["allow_empty_diff"], True)

    def test_validation_does_not_change_its_input(self):
        document = doc(task("t1"), task("t2", "t1"))
        before = copy.deepcopy(document)
        self.validate(document)["tasks"][1]["depends_on"].append("x")
        self.assertEqual(document, before)

    def test_bad_top_level_values_are_refused(self):
        cases = [
            ([], "must be an object"),
            (doc(extra=1), 'unknown keys: "extra"'),
            ({"v": 1, "name": "x"}, "missing: tasks"),
            (doc(v=2), "v must be"), (doc(v=True), "v must be"), (doc(v=1.0), "v must be"), (doc(v="1"), "v must be"),
            (doc(name=""), "name must be"), (doc(name="x" * 81), "name must be"), (doc(name=" x"), "name must be"),
            (doc(name="ok\n"), "name must be"), (doc(name="a/b"), "name must be"), (doc(name=3), "name must be"),
            (doc(base_branch=""), "base_branch"), (doc(base_branch=5), "base_branch"),
            (doc(base_branch="--upload-pack=x"), "not a ref name"), (doc(base_branch="a b"), "not a ref name"),
            (doc(verify_timeout_seconds=4), "between 5 and 3600"),
            (doc(verify_timeout_seconds=3601), "between 5 and 3600"),
            (doc(verify_timeout_seconds=True), "between 5 and 3600"),
            (doc(verify_timeout_seconds=None), "between 5 and 3600"),
            (dict(doc(), tasks=[]), "1 to 100"), (dict(doc(), tasks={}), "1 to 100"),
            (doc(*[task(f"t{n}") for n in range(101)]), "1 to 100"),
            (doc("t1"), r"tasks\[0\] must be an object"),
        ]
        for document, pattern in cases:
            with self.subTest(pattern=pattern, document=str(document)[:80]):
                self.refused(document, pattern)

    def test_a_base_branch_follows_gits_ref_rules(self):
        good = ["main", "origin/main", "refs/heads/feature.one", "a@b", "x/@", "v1.2-rc_3", "caf\u00e9"]
        bad = ["refs/heads/feature..oops", "a..b", "/a", "a/", "a//b", ".a", "a/.b", "a.lock", "a.lock/b", "a.",
               "@", "HEAD", "a@{1}", "a~1", "a^", "a:b", "a?", "a*", "a[b", "a\\b", "a\x7f", "a\u00a0b", "-a"]
        for name in good:
            with self.subTest(name=name):
                self.assertEqual(self.validate(doc(base_branch=name))["base_branch"], name)
        for name in bad:
            with self.subTest(name=name):
                self.refused(doc(base_branch=name), "base_branch")

    def test_the_limits_themselves_are_accepted(self):
        self.validate(doc(*[task(f"t{n}") for n in range(100)], name="x" * 80, verify_timeout_seconds=3600))
        self.validate(doc(task("a" * 64, title="t" * 160, prompt="p" * 32768,
                               verify=["x" * 2048] * 16, max_retries=2)))

    def test_bad_task_values_are_refused(self):
        cases = [
            ({"id": bad}, r"\.id must be") for bad in
            ("", "T1", "-a", "_a", "a b", "a.b", "a" * 65, "t1\n", "\u00e9", 7, None, ["t1"])
        ] + [
            ({"extra": 1}, 'unknown keys: "extra"'),
            ({"title": ""}, "title"), ({"title": "  "}, "title"), ({"title": 4}, "title"),
            ({"title": "x" * 161}, "longer than 160"), ({"title": "a\nb"}, "single line"),
            ({"title": "a\u2028b"}, "single line"), ({"title": "a\x1b[2Jb"}, "single line"),
            ({"prompt": ""}, "prompt"), ({"prompt": "x" * 32769}, "longer than 32768"),
            ({"prompt": "a\0b"}, "cannot be written"), ({"prompt": "\ud800"}, "cannot be written"),
            ({"depends_on": "t1"}, "list of task ids"), ({"depends_on": [1]}, "list of task ids"),
            ({"depends_on": None}, "list of task ids"),
            ({"verify": []}, "1 to 16"), ({"verify": "true"}, "1 to 16"), ({"verify": ["true"] * 17}, "1 to 16"),
            ({"verify": [""]}, r"verify\[0\] must be a non-empty"), ({"verify": [None]}, r"verify\[0\]"),
            ({"verify": ["x" * 2049]}, "longer than 2048"), ({"verify": ["true", "a\nb"]}, r"verify\[1\].*single line"),
            ({"seat": "boss"}, "seat must be"), ({"seat": ["code"]}, "seat must be"),
            ({"max_retries": True}, "max_retries"), ({"max_retries": -1}, "max_retries"),
            ({"max_retries": 3}, "between 0 and 2"), ({"max_retries": 1.0}, "max_retries"),
            ({"allow_empty_diff": 1}, "true or false"), ({"allow_empty_diff": None}, "true or false"),
        ]
        for fields, pattern in cases:
            with self.subTest(fields=str(fields)[:80]):
                self.refused(doc(task("t1", **{k: v for k, v in fields.items() if k != "id"})
                                 if "id" not in fields else dict(task("t1"), **fields)), pattern)
        for key in ("id", "title", "prompt", "verify"):
            with self.subTest(missing=key):
                partial = task("t1")
                del partial[key]
                self.refused(doc(partial), f"missing: {key}")

    def test_runtime_fields_are_refused_at_both_levels(self):
        for key, value in (("status", "done"), ("retry_count", 0), ("commit_sha", "a" * 40), ("request_ids", [])):
            with self.subTest(key=key):
                self.refused(doc(task("t1", **{key: value})), f"runtime fields \\({key}\\)")
                self.refused(doc(**{key: value}), f"runtime fields \\({key}\\)")

    def test_the_retry_limit_follows_the_config(self):
        self.cfg["supervise"] = {"max_retries": 5}
        self.validate(doc(task("t1", max_retries=5)))
        self.refused(doc(task("t1", max_retries=6)), "between 0 and 5")
        for number, bad in enumerate(({"max_retries": True}, {"max_retries": -1}, {"max_retries": 999999},
                                      {"max_retries": 10 ** 4400}, None)):
            with self.subTest(number=number):
                self.cfg["supervise"] = bad
                self.refused(doc(task("t1", max_retries=0)), "in the config")
                self.refused(doc(task("t1")), "in the config")

    def test_a_file_cut_short_while_it_is_read_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "f"
            path.write_bytes(b"x" * 120)
            self.assertEqual(manifest.read_regular_file(path, 200), b"x" * 120)
            real = os.fstat

            def cut(fd):
                found = real(fd)
                path.write_bytes(b"")
                return found
            with mock.patch("agentsitter.manifest.os.fstat", side_effect=cut):
                with self.assertRaisesRegex(ValueError, "cut short"):
                    manifest.read_regular_file(path, 200)

    def test_an_error_does_not_repeat_a_url_credential_or_a_raw_escape(self):
        with self.assertRaises(manifest.ManifestError) as caught:
            self.validate(doc(**{"https://user:hunter2@host/\x1b[2J": 1}))
        self.assertNotIn("hunter2", str(caught.exception))
        self.assertNotIn("\x1b", str(caught.exception))

    def test_a_refused_command_is_named_without_its_credentials(self):
        for command in ("git -c http.extraHeader='Authorization: Bearer hunterhunter2' push origin main",
                        "curl -u bob:hunter2 -d x https://example.com/", "npm publish --token hunter2",
                        "git push origin main pass\u200bword=hunter2", "git push origin main pwd=a\u00a0hunter2"):
            with self.subTest(command=command), self.assertRaises(manifest.ManifestError) as caught:
                self.validate(doc(task("t1", verify=[command])))
            self.assertNotIn("hunter2", str(caught.exception))
            self.assertIn(command[:8], str(caught.exception))

    def test_a_list_or_an_object_in_place_of_text_is_named_not_written_out(self):
        for value in ("bad\x1b]0;password=hunter2\x07", "bad\x1bPtoken=hunter2\x1b\\",
                      "bad\x1b]0;pass\u200bword=hunter2\x07"):
            with self.subTest(value=value):  # the whole credential is inside a removed escape
                self.assertEqual(manifest._shown(value), '"bad" (terminal escapes left out)')
        self.assertEqual(manifest._shown("bad\x1b\u200b"), json.dumps("bad\x1b\u200b"))
        for value, shown in ((["pass\u200bword=hunter2"], "a list"), ({"pass\u200bword=hunter2": 1}, "an object"),
                             (None, "null"), (7, "7")):
            with self.subTest(shown=shown), self.assertRaisesRegex(manifest.ManifestError, shown) as caught:
                self.validate(doc(dict(task("t1"), id=value)))
            self.assertNotIn("hunter2", str(caught.exception))

    def test_an_error_shows_an_odd_character_that_hides_no_credential(self):
        self.refused(doc(base_branch="ma\u200bin ok"), r'ma\\u200bin ok')

    def test_a_token_cannot_be_an_id_or_a_name(self):
        token = "gh" + "p_" + "a" * 36
        for document in (doc(task(token)), doc(name=token), doc(task("t1", token))):
            with self.assertRaises(manifest.ManifestError) as caught:
                self.validate(document)
            self.assertNotIn(token, str(caught.exception))

    def test_huge_or_many_unknown_keys_give_a_short_error_quickly(self):
        started = time.monotonic()
        with self.assertRaises(manifest.ManifestError) as caught:
            self.load(doc(**{"a." * 400000: 1}))
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("800000 characters", str(caught.exception))
        self.refused(doc(**{f"k{n:03}": 1 for n in range(500)}), 'keys: "k000", .*"k004" and 495 more$')


class GraphTest(Base):
    def test_duplicate_ids_and_bad_dependencies_are_refused(self):
        self.refused(doc(task("t1"), task("t1")), "t1 is used more than once")
        self.refused(doc(task("t1", "nope")), 'unknown task: "nope"')
        self.refused(doc(task("t1"), task("t2", "t1", "t1")), "dependency t1 more than once")

    def test_cycles_are_reported_with_their_exact_path(self):
        self.refused(doc(task("t1", "t1")), "itself: t1 -> t1")
        self.refused(doc(task("t1", "t2"), task("t2", "t1")), "cycle: t1 -> t2 -> t1$")
        self.refused(doc(task("t1", "t2"), task("t2", "t3"), task("t3", "t1")), "cycle: t1 -> t2 -> t3 -> t1$")

    def test_the_path_leaves_out_tasks_that_only_lead_to_the_cycle(self):
        tasks = [task("lead", "a"), task("a", "ok", "b"), task("b", "a"), task("ok")]
        self.assertEqual(manifest.detect_cycle(tasks), ["a", "b", "a"])
        self.assertEqual(manifest.detect_cycle([task("a", "a")]), ["a", "a"])

    def test_a_diamond_is_not_a_cycle_and_a_long_chain_does_not_recurse(self):
        self.assertIsNone(manifest.detect_cycle([task("a", "b", "c"), task("b", "d"), task("c", "d"), task("d")]))
        chain = [task(f"t{n}", f"t{n + 1}") for n in range(5000)] + [task("t5000")]
        self.assertIsNone(manifest.detect_cycle(chain))

    def test_downstream_dependents_are_transitive_and_in_manifest_order(self):
        tasks = [task("last", "mid"), task("root"), task("mid", "root"), task("other"), task("side", "root")]
        self.assertEqual(manifest.downstream_dependents(tasks, "root"), ["last", "mid", "side"])
        self.assertEqual(manifest.downstream_dependents(tasks, "last"), [])

    def test_the_next_task_is_the_first_ready_one_with_finished_dependencies(self):
        tasks = [task("b", "a"), task("a"), task("c")]

        def pick(**statuses):
            found = manifest.next_runnable_task(tasks, statuses)
            return found and found["id"]

        self.assertEqual(pick(), "a")
        self.assertEqual(pick(a="done"), "b")
        for blocked in ("failed", "blocked_lane3", "needs_review", "in_progress", "skipped"):
            self.assertEqual(pick(a=blocked), "c")
        self.assertIsNone(pick(a="done", b="done", c="done"))
        with self.assertRaisesRegex(manifest.ManifestError, "unknown status"):
            pick(a="finished")


class VerifyLaneTest(Base):
    def test_a_command_above_lane_1_is_refused_with_its_rules(self):
        cases = [("npm install left-pad", 2, "dependency-node"), ("git push origin x", 3, "git-push"),
                 ("true && git push origin x", 3, "git-push"), ("rm -rf ~/src", 3, "delete-outside-scratch"),
                 ("curl -d x https://example.com/", 3, "http-write-curl")]
        for command, lane, rule in cases:
            with self.subTest(command=command), self.assertRaises(manifest.ManifestError) as caught:
                self.validate(doc(task("t1"), task("t2", verify=["true", command])))
            for part in ("task t2", json.dumps(command), f"lane {lane}", rule):
                self.assertIn(part, str(caught.exception))

    def test_config_rules_and_autonomous_git_apply(self):
        self.validate(doc(task("t1", verify=["make release"])))
        self.cfg["rules"]["extra"] = [{"id": "release", "lane": 3, "pattern": "make release"}]
        self.refused(doc(task("t1", verify=["make release"])), "rules: release")
        self.validate(doc(task("t1", verify=["git gc"])))
        self.cfg["git"]["autonomous_feature_branch"] = True
        self.refused(doc(task("t1", verify=["git gc"])), "rules: git-allowlist")

    def test_a_line_continuation_cannot_hide_a_command(self):
        self.refused(doc(task("t1", verify=["git \\\npush origin x"])), "single line")


class ReadTest(Base):
    def test_text_that_is_not_plain_json_is_refused(self):
        good = json.dumps(doc())
        cases = [(b"\xff{}", "not valid UTF-8"), (b"{", "not valid JSON"), (b"", "not valid JSON"),
                 (b"\xef\xbb\xbf" + good.encode(), "not valid JSON"), (b"[" * 200000, "not valid JSON"),
                 (good.replace('"v": 1', '"v": 1, "v": 1').encode(), 'repeats the key "v"'),
                 (good.replace('"v": 1', '"v": NaN').encode(), "holds NaN")]
        for raw, pattern in cases:
            with self.subTest(pattern=pattern, raw=raw[:20]):
                with self.assertRaisesRegex(manifest.ManifestError, pattern):
                    self.load(raw)

    def test_the_size_limit_is_exact(self):
        good = json.dumps(doc()).encode()
        self.load(good + b" " * (manifest.MAX_MANIFEST_BYTES - len(good)))
        with self.assertRaisesRegex(manifest.ManifestError, "larger than 1048576 bytes"):
            self.load(good + b" " * (manifest.MAX_MANIFEST_BYTES - len(good) + 1))

    def test_a_file_that_grows_after_the_size_check_is_refused(self):
        path = self.tmp / "tasks.json"
        path.write_bytes(b"x" * 11)
        before = os.lstat(path)
        small = os.stat_result((*before[:6], 10, *before[7:]))
        with mock.patch.object(manifest.os, "lstat", return_value=small), \
                mock.patch.object(manifest.os, "fstat", return_value=small), \
                self.assertRaisesRegex(ValueError, "larger than 10 bytes"):
            manifest.read_regular_file(path, 10)

    def refused_path(self, path, pattern):
        with self.assertRaisesRegex(manifest.ManifestError, pattern):
            manifest.load_manifest(path, self.tmp, self.cfg, self.env)

    def test_missing_files_and_directories_are_refused(self):
        self.refused_path(self.tmp / "absent.json", "cannot read manifest")
        self.refused_path(self.tmp, "not a regular file")

    def test_an_unreadable_path_is_named_without_its_credentials(self):
        # The second name is assembled, so this file holds nothing a secret scanner would stop.
        for name in ("password=hunter2.json", "password=hunter2/" + "missing.json", "bad\0name"):
            with self.subTest(name=name), self.assertRaises(manifest.ManifestError) as caught:
                manifest.load_manifest(self.tmp / name, self.tmp, self.cfg)
            self.assertIn("cannot read manifest", str(caught.exception))
            shown = "".join(traceback.format_exception(None, caught.exception, caught.exception.__traceback__))
            self.assertNotIn("hunter2", shown)
            self.assertNotIn("\0", shown)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_is_refused_without_waiting_on_it(self):
        os.mkfifo(self.tmp / "pipe")
        self.refused_path(self.tmp / "pipe", "not a regular file")

    def test_a_symbolic_link_is_refused(self):
        (self.tmp / "real.json").write_text(json.dumps(doc()), encoding="utf-8")
        try:
            os.symlink(self.tmp / "real.json", self.tmp / "link.json")
        except OSError as exc:
            self.skipTest(f"cannot create a symbolic link: {exc}")
        self.refused_path(self.tmp / "link.json", "not a regular file")


class SnapshotTest(Base):
    def test_a_snapshot_reloads_to_itself(self):
        found = self.validate(doc(task("t1", title="Caf\u00e9"), task("t2", "t1", max_retries=1)))
        raw = manifest.canonical_snapshot(found)
        again = self.load(raw)
        self.assertEqual(again, found)
        self.assertEqual(manifest.canonical_snapshot(again), raw)

    def test_a_manifest_whose_snapshot_could_not_be_read_back_is_refused(self):
        document = doc(*[task(f"t{n}", prompt="\u00e9" * 32768) for n in range(6)])
        with self.assertRaisesRegex(manifest.ManifestError, "canonical form"):
            self.load(json.dumps(document, ensure_ascii=False).encode("utf-8"))
        document["tasks"].pop()
        self.load(manifest.canonical_snapshot(self.validate(document)))

    def test_the_digest_ignores_spelling_and_follows_meaning(self):
        spelled = {key: doc(task("t1", seat="code", depends_on=[]), base_branch=None)[key]
                   for key in ("tasks", "base_branch", "name", "v")}
        digest = manifest.snapshot_digest(self.validate(doc()))
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(manifest.snapshot_digest(self.validate(spelled)), digest)
        self.assertNotEqual(manifest.snapshot_digest(self.validate(doc(task("t1", seat="ux")))), digest)


if __name__ == "__main__":
    unittest.main()
