"""Tests for colour-based change detection in plowbot.py."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

import plowbot
from config import Config

GROUP = {
    "Id": 80,
    "ColorHexNotVisited": "#ff0000",
    "ColorHexRecentlyVisited": "#33ff00",
    "ColorHexVisisted": "#3333ff",
    "MinutesBackRecentlyVisited": 240,
    "MinutesBackVisited": 720,
}


def seg(seg_id: str, color: str | None, visit: str = "2026-12-19T12:00:00") -> dict:
    return {
        "id": seg_id,
        "color": color,
        "last_visit_raw": visit,
    }


class ChangeDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(os.chdir, self._old_cwd)
        self.cfg = Config(
            name="test",
            latitude=0.0,
            longitude=0.0,
            state_file="plowbot_state.json",
        )

    def write_state(self, payload: dict) -> None:
        with open(self.cfg.state_file, "w", encoding="utf-8") as f:
            json.dump(payload, f)

    def read_state(self) -> dict:
        with open(self.cfg.state_file, encoding="utf-8") as f:
            return json.load(f)

    def test_signature_uses_colours_not_timestamps(self):
        near = [seg("1", "#3333ff", "2026-12-19T12:00:00"),
                seg("2", "#33ff00", "2026-12-19T13:00:00")]
        self.assertEqual(
            plowbot.segment_signature(near, GROUP),
            {"1": "#3333ff", "2": "#33ff00"},
        )

    def test_signature_falls_back_to_group_colour(self):
        near = [seg("1", None)]
        self.assertEqual(
            plowbot.segment_signature(near, GROUP),
            {"1": "#ff0000"},
        )

    def test_same_colours_no_change(self):
        self.write_state({"version": 2, "segments": {"1": "#3333ff",
                                                    "2": "#33ff00"}})
        near = [seg("1", "#3333ff", "2026-12-19T12:00:00"),
                seg("2", "#33ff00", "2026-12-19T13:00:00")]
        self.assertFalse(plowbot.has_segment_changes(self.cfg, near, GROUP))

    def test_timestamp_refresh_with_same_colour_no_change(self):
        # The bug: a new plow visit that leaves the segment blue must not post.
        self.write_state({"version": 2, "segments": {"1": "#3333ff"}})
        near = [seg("1", "#3333ff", "2026-12-19T23:00:00")]
        self.assertFalse(plowbot.has_segment_changes(self.cfg, near, GROUP))

    def test_colour_change_detected(self):
        self.write_state({"version": 2, "segments": {"1": "#3333ff"}})
        near = [seg("1", "#33ff00", "2026-12-19T12:00:00")]
        self.assertTrue(plowbot.has_segment_changes(self.cfg, near, GROUP))

    def test_segment_set_change_detected(self):
        self.write_state({"version": 2, "segments": {"1": "#3333ff"}})
        near = [seg("1", "#3333ff"), seg("2", "#ff0000")]
        self.assertTrue(plowbot.has_segment_changes(self.cfg, near, GROUP))

    def test_colour_case_insensitive(self):
        self.write_state({"version": 2, "segments": {"1": "#3333FF"}})
        near = [seg("1", "#3333ff")]
        self.assertFalse(plowbot.has_segment_changes(self.cfg, near, GROUP))

    def test_missing_state_posts_baseline(self):
        self.assertFalse(os.path.exists(self.cfg.state_file))
        self.assertTrue(plowbot.has_segment_changes(self.cfg, [seg("1", "#3333ff")], GROUP))

    def test_legacy_timestamp_state_migrates_without_posting(self):
        self.write_state({"segments": {"1": "2026-12-19T12:00:00",
                                      "2": "2026-12-19T13:00:00"}})
        near = [seg("1", "#3333ff"), seg("2", "#33ff00")]
        self.assertFalse(plowbot.has_segment_changes(self.cfg, near, GROUP))
        state = self.read_state()
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["segments"], {"1": "#3333ff", "2": "#33ff00"})

    def test_save_state_is_idempotent(self):
        self.write_state({"version": 2, "segments": {"1": "#3333ff"}})
        before = self.read_state()
        plowbot.save_state(self.cfg, {"1": "#3333ff"})
        self.assertEqual(self.read_state(), before)

    def test_save_state_writes_version(self):
        plowbot.save_state(self.cfg, {"1": "#3333ff"})
        state = self.read_state()
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["segments"], {"1": "#3333ff"})
        self.assertIn("updated_at", state)

    def test_disabled_posting_always_true(self):
        cfg = Config(name="test", latitude=0.0, longitude=0.0,
                     state_file="plowbot_state.json",
                     post_on_changes_only=False)
        self.assertTrue(plowbot.has_segment_changes(cfg, [seg("1", "#3333ff")], GROUP))


if __name__ == "__main__":
    unittest.main()