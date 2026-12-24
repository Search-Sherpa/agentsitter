"""The `supervise` config section: its defaults, its bounds and its agreement with the manifest."""

import json
import unittest

from agentsitter import config, manifest

from .helpers import REPO_ROOT


class SuperviseConfigTest(unittest.TestCase):
    def merged(self, **override):
        return config.merge(config.defaults(), {"supervise": override})

    def refused(self, pattern="supervise", **override):
        with self.assertRaisesRegex(config.ConfigError, pattern, msg=repr(override)):
            config.validate(self.merged(**override))

    def test_the_defaults_are_valid_and_the_ones_the_docs_name(self):
        section = config.validate(config.defaults())["supervise"]
        self.assertIsNone(section["builder"])
        self.assertIsNone(section["worktree_root"])
        self.assertEqual({key: section[key] for key in ("max_hours", *config.SUPERVISE_INTS)}, {
            "max_hours": 4.0, "max_consults": 20, "max_retries": 2, "max_infra_failures": 3,
            "backoff_base_seconds": 30, "backoff_cap_seconds": 300, "task_timeout_seconds": 1800,
            "verify_timeout_seconds": 300, "min_task_headroom_seconds": 120, "max_review_diff_bytes": 65536})
        self.assertFalse(any(entry["harness_hooks"] for entry in section["builders"].values()))

    def test_every_whole_number_is_held_to_its_bounds(self):
        for key, (minimum, maximum) in config.SUPERVISE_INTS.items():
            for bad in (minimum - 1, maximum + 1, True, False, float(minimum + 1), str(minimum), None, [minimum]):
                self.refused(key, **{key: bad})
            more = {"backoff_base_seconds": 1} if key == "backoff_cap_seconds" else {}
            more = {"backoff_cap_seconds": 3600} if key == "backoff_base_seconds" else more
            for good in (minimum, maximum):
                config.validate(self.merged(**{**more, key: good}))

    def test_the_backoff_cap_is_not_below_its_base(self):
        self.refused("backoff_cap_seconds", backoff_base_seconds=60, backoff_cap_seconds=59)
        config.validate(self.merged(backoff_base_seconds=60, backoff_cap_seconds=60))

    def test_the_hours_are_a_real_number_above_zero_and_at_most_a_day(self):
        for bad in (0, -1, 24.01, True, "4", None, float("nan"), float("inf")):
            self.refused("max_hours", max_hours=bad)
        for good in (0.01, 1, 24, 23.5):
            config.validate(self.merged(max_hours=good))

    def test_unknown_missing_and_misshapen_sections_are_refused(self):
        self.refused("unknown supervise keys", max_hour=1)
        for bad in (None, [], "on", 3):
            with self.assertRaises(config.ConfigError):
                config.validate(dict(config.defaults(), supervise=bad))
        incomplete = config.defaults()
        del incomplete["supervise"]["max_consults"]
        with self.assertRaisesRegex(config.ConfigError, "missing supervise keys: max_consults"):
            config.validate(incomplete)

    def test_the_builder_and_the_worktree_root(self):
        for bad in ("gpt", "", 1, True, ["claude"]):
            self.refused("supervise.builder", builder=bad)
        for bad in ("", "  ", 3, "a\0b"):
            self.refused("worktree_root", worktree_root=bad)
        config.validate(self.merged(builder="grok", worktree_root="/srv/worktrees"))

    def test_builder_entries(self):
        good = {"command": ["grok", "--headless"], "prompt_mode": "file_arg", "harness_hooks": True}
        config.validate(self.merged(builders={"grok": good}))
        config.validate(self.merged(builders={"grok": {"command": ["grok"], "prompt_mode": "stdin"}}))
        for change in ({"command": "grok --headless"}, {"command": []}, {"command": [""]}, {"command": ["grok", 1]},
                       {"command": ["grok\n"]}, {"prompt_mode": "argv"}, {"prompt_mode": None}, {"prompt_mode": ["stdin"]},
                       {"harness_hooks": 1}, {"harness_hooks": "yes"}, {"shell": True}):
            self.refused("supervise.builders.grok", builders={"grok": {**good, **change}})
        self.refused("unknown family", builders={"other": good})
        self.refused("supervise.builders", builders=[])
        self.refused("supervise.builders.grok", builders={"grok": None})

    def test_the_manifest_takes_its_retry_limit_from_here(self):
        self.assertEqual(config.SUPERVISE_INTS["max_retries"], (0, manifest.MAX_CONFIG_RETRIES))
        self.assertEqual(manifest.max_retries_limit(config.defaults()), manifest.max_retries_limit({}))
        for limit in (0, 5):
            self.assertEqual(manifest.max_retries_limit(config.validate(self.merged(max_retries=limit))), limit)
        with self.assertRaises(manifest.ManifestError):
            manifest.max_retries_limit(self.merged(max_retries=6))

    def test_the_example_config_is_valid(self):
        text = (REPO_ROOT / "agentsitter.config.example.json").read_text(encoding="utf-8")
        config.validate(config.merge(config.defaults(), json.loads(text)))


if __name__ == "__main__":
    unittest.main()
