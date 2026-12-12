"""Configuration for the character thresholds used to send long messages as files."""

import json
import tempfile
import unittest
from pathlib import Path

from feishu_codex_bridge.config import ConfigError, load_settings


class FileThresholdTests(unittest.TestCase):
    def load(self, **overrides):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "config.json"
            path.write_text(json.dumps({"owner_open_id": "ou_owner", **overrides}), encoding="utf-8")
            return load_settings(path)

    def test_omitted_thresholds_match_example_defaults(self):
        settings = self.load()
        example = Path(__file__).resolve().parents[1] / "config.example.json"
        values = json.loads(example.read_text(encoding="utf-8"))
        self.assertEqual(settings.history_file_threshold, 1000)
        self.assertEqual(settings.summary_file_threshold, 4000)
        self.assertEqual(settings.reply_file_threshold, 4000)
        for key in ("history_file_threshold", "summary_file_threshold", "reply_file_threshold"):
            self.assertEqual(values[key], getattr(settings, key))

    def test_thresholds_can_be_overridden_independently(self):
        settings = self.load(summary_file_threshold=1, reply_file_threshold=30000)
        self.assertEqual(settings.history_file_threshold, 1000)
        self.assertEqual(settings.summary_file_threshold, 1)
        self.assertEqual(settings.reply_file_threshold, 30000)
        settings = self.load(history_file_threshold=9000)
        self.assertEqual(settings.history_file_threshold, 9000)
        self.assertEqual(settings.summary_file_threshold, 4000)
        self.assertEqual(settings.reply_file_threshold, 4000)

    def test_each_threshold_requires_an_integer_in_range(self):
        for key in ("history_file_threshold", "summary_file_threshold", "reply_file_threshold"):
            for value in (0, -1, 30001, True, False, "1000", 1.0, None, [], {}):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ConfigError, key):
                    self.load(**{key: value})
