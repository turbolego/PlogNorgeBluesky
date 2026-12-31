"""Tests for colour-based change detection in plowbot.py."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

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


def near_seg(seg_id: str, color: str, hours_ago: float = 1000) -> dict:
    last_visit = datetime.now(ZoneInfo("Europe/Oslo")) - timedelta(hours=hours_ago)
    return {
        "id": seg_id,
        "color": color,
        "last_visit_raw": last_visit.isoformat(),
        "last_visit": last_visit,
        "distance_m": 10.0,
        "kind": "LINESTRING",
        "parts": [],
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

    def write_legacy_state(self, segments: dict[str, str], updated_at: str | None = None) -> None:
        state: dict = {"segments": segments}
        if updated_at is not None:
            state["updated_at"] = updated_at
        self.write_state(state)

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

    def test_legacy_colour_change_posts(self):
        # Regression: the 2026-12-19 -> 20 transition. The v1 timestamps were
        # green when the state was written (16:44 local), and the segments had
        # aged to red by the next run. Migrating silently used to swallow this.
        self.write_legacy_state(
            {"1": "2026-12-19T13:00:00", "2": "2026-12-19T13:00:00"},
            updated_at="2026-12-19T15:44:52.596529Z",  # 16:44 local: still green
        )
        near = [seg("1", "#ff0000"), seg("2", "#ff0000")]
        self.assertTrue(plowbot.has_segment_changes(self.cfg, near, GROUP))
        # The state must not be advanced before the post lands.
        state = self.read_state()
        self.assertNotIn("version", state)
        self.assertEqual(state["segments"]["1"], "2026-12-19T13:00:00")

    def test_legacy_matching_colours_migrate_without_posting(self):
        self.write_legacy_state(
            {"1": "2026-12-19T13:00:00", "2": "2026-12-19T13:00:00"},
            updated_at="2026-12-19T15:44:52.596529Z",
        )
        near = [seg("1", "#33ff00"), seg("2", "#33ff00")]
        self.assertFalse(plowbot.has_segment_changes(self.cfg, near, GROUP))
        # main() persists the migrated baseline when nothing changed.
        plowbot.save_state(self.cfg, plowbot.segment_signature(near, GROUP))
        state = self.read_state()
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["segments"], {"1": "#33ff00", "2": "#33ff00"})

    def test_legacy_without_updated_at_posts(self):
        self.write_legacy_state({"1": "2026-12-19T13:00:00"})
        self.assertTrue(
            plowbot.has_segment_changes(self.cfg, [seg("1", "#ff0000")], GROUP)
        )

    def test_legacy_unparseable_timestamp_posts(self):
        self.write_legacy_state(
            {"1": "not-a-timestamp"}, updated_at="2026-12-19T15:44:52Z"
        )
        self.assertTrue(
            plowbot.has_segment_changes(self.cfg, [seg("1", "#ff0000")], GROUP)
        )

    def test_read_state_preserves_legacy_timestamp_case(self):
        self.write_state({"segments": {"1": "2026-12-19T13:00:00Z"}})
        segments, legacy, _ = plowbot._read_state(self.cfg)
        self.assertTrue(legacy)
        # Lowercasing would turn the UTC "Z" into "z", which fromisoformat rejects.
        self.assertEqual(segments, {"1": "2026-12-19T13:00:00Z"})

    def test_legacy_z_timestamp_migrates_silently_when_colours_match(self):
        self.write_legacy_state(
            {"1": "2026-12-19T13:00:00Z", "2": "2026-12-19T13:00:00Z"},
            updated_at="2026-12-19T15:44:52.596529Z",
        )
        near = [seg("1", "#33ff00"), seg("2", "#33ff00")]
        self.assertFalse(plowbot.has_segment_changes(self.cfg, near, GROUP))

    def test_colour_for_last_visit_buckets(self):
        now = datetime(2026, 12, 20, 12, 0, tzinfo=ZoneInfo("Europe/Oslo"))
        self.assertEqual(
            plowbot.colour_for_last_visit(now - timedelta(hours=1), GROUP, now),
            "#33ff00",
        )
        self.assertEqual(
            plowbot.colour_for_last_visit(now - timedelta(hours=5), GROUP, now),
            "#3333ff",
        )
        self.assertEqual(
            plowbot.colour_for_last_visit(now - timedelta(hours=13), GROUP, now),
            "#ff0000",
        )
        self.assertEqual(plowbot.colour_for_last_visit(None, GROUP, now), "#ff0000")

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


class MainPostStateTests(unittest.TestCase):
    """main() must only advance the state after a post actually lands."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(os.chdir, self._old_cwd)
        with open("config.toml", "w", encoding="utf-8") as f:
            f.write(
                '[location]\nname = "test"\nlatitude = 0.0\nlongitude = 0.0\n'
                "[plognorge]\narea = 'baerum'\n"
                '[post]\nstate_file = "plowbot_state.json"\n'
            )
        env = patch.dict(os.environ, {"PLOWBOT_CONFIG": os.path.join(os.getcwd(), "config.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.write_state({"version": 2, "segments": {"1": "#3333ff"},
                          "updated_at": "2026-12-01T00:00:00Z"})
        plowbot.BSKY_HANDLE = "test"
        plowbot.BSKY_PASSWORD = "secret"

    def write_state(self, payload: dict) -> None:
        with open("plowbot_state.json", "w", encoding="utf-8") as f:
            json.dump(payload, f)

    def read_state(self) -> dict:
        with open("plowbot_state.json", encoding="utf-8") as f:
            return json.load(f)

    def run_main(self, post_result: bool):
        near = [near_seg("1", "#ff0000")]
        # Provide a stub render_map module: importing the real one pulls in
        # Pillow, which the unit-test job does not install.
        fake_render_map = types.ModuleType("render_map")
        setattr(fake_render_map, "render_map", lambda *a, **k: None)
        with patch.dict(sys.modules, {"render_map": fake_render_map}), \
             patch.object(plowbot, "get_plognorge_data", return_value=(GROUP, [])), \
             patch.object(plowbot, "segments_near_target", return_value=near), \
             patch.object(plowbot, "post_to_bluesky", return_value=post_result) as post:
            sys.argv = ["plowbot.py"]
            rc = plowbot.main()
        return rc, post

    def test_failed_post_does_not_advance_state(self):
        before = self.read_state()
        rc, post = self.run_main(False)
        self.assertEqual(rc, 1)
        post.assert_called_once()
        self.assertEqual(self.read_state(), before)

    def test_successful_post_advances_state(self):
        rc, post = self.run_main(True)
        self.assertEqual(rc, 0)
        post.assert_called_once()
        state = self.read_state()
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["segments"], {"1": "#ff0000"})


if __name__ == "__main__":
    unittest.main()