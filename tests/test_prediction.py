"""Tests for the 12-hour prediction model, renderer and payload builder."""

from __future__ import annotations

import math
import re
import unittest
from datetime import datetime, timedelta, timezone

import prediction
import prediction_model as model
from config import load_config
from prediction_render import render_html

UTC = timezone.utc


def step(
    iso: str,
    precip: float = 0.0,
    temp: float = 0.0,
    symbol: str = "snow",
    probability: float = 1.0,
    wind: float = 1.0,
) -> dict:
    """Build one MET-style hourly forecast step."""
    return {
        "time": iso,
        "data": {
            "instant": {"details": {"air_temperature": temp, "wind_speed": wind}},
            "next_1_hours": {
                "details": {
                    "precipitation_amount": precip,
                    "probability_of_precipitation": probability,
                },
                "summary": {"symbol_code": symbol},
            },
        },
    }


def hours_for(start_iso: str, count: int = 12, now=None, **kwargs) -> list[dict]:
    start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    series = [
        step((start + timedelta(hours=index)).isoformat().replace("+00:00", "Z"), **kwargs)
        for index in range(count)
    ]
    if now is None:
        now = start
    return model.forecast_hours(series, now, count)


def unknown_bucket(iso: str) -> dict:
    return {
        "time": iso,
        "unknown": True,
        "score": None,
        "precip_mm_h": None,
        "probability_of_precipitation": None,
        "temp_c": None,
        "wind_ms": None,
        "symbol": "",
        "snow_mm_h": None,
        "ice": None,
        "condition": "unknown",
    }


def history_snapshots() -> list[dict]:
    """Three snapshots with one plow event at the last transition."""
    return [
        {
            "timestamp": "2026-12-01T00:00:00Z",
            "last_visit": {"1": "2026-12-01T00:00:00Z"},
            "colors": {"1": "#ff0000"},
        },
        {
            "timestamp": "2026-12-01T12:00:00Z",
            "last_visit": {"1": "2026-12-01T00:00:00Z"},
            "colors": {"1": "#ff0000"},
        },
        {
            "timestamp": "2026-12-02T00:00:00Z",
            "last_visit": {"1": "2026-12-02T00:00:00Z"},
            "colors": {"1": "#33ff00"},
        },
    ]


class ForecastHoursTests(unittest.TestCase):
    def test_starts_with_current_hour_and_keeps_twelve_buckets(self):
        now = datetime(2026, 12, 31, 10, 30, tzinfo=UTC)
        series = [
            step(f"2026-12-31T{hour:02d}:00:00Z", precip=1.0, temp=-1.0)
            for hour in range(10, 24)
        ]
        buckets = model.forecast_hours(series, now, 12)
        self.assertEqual(len(buckets), 12)
        self.assertEqual(buckets[0]["time"], "2026-12-31T10:00:00Z")
        self.assertEqual(buckets[-1]["time"], "2026-12-31T21:00:00Z")
        self.assertTrue(all(not bucket["unknown"] for bucket in buckets))
        self.assertGreater(buckets[0]["score"], 0.5)

    def test_short_response_is_padded_with_unknown_hours(self):
        now = datetime(2026, 12, 31, 10, 30, tzinfo=UTC)
        series = [
            step(f"2026-12-31T{hour:02d}:00:00Z", precip=0.2, temp=-1.0)
            for hour in range(10, 13)
        ]
        buckets = model.forecast_hours(series, now, 12)
        self.assertEqual(len(buckets), 12)
        self.assertEqual(sum(1 for bucket in buckets if bucket["unknown"]), 9)
        self.assertEqual(buckets[-1]["time"], "2026-12-31T21:00:00Z")
        self.assertTrue(buckets[-1]["unknown"])


class BaseRateTests(unittest.TestCase):
    def test_one_event_over_twenty_four_hours(self):
        base = model.historical_base_rate(history_snapshots())
        self.assertEqual(base["snapshots"], 3)
        self.assertEqual(base["events"], 1)
        self.assertAlmostEqual(base["exposure_hours"], 24.0, places=6)
        self.assertAlmostEqual(base["rate_per_hour"], 1 / 24, places=9)
        self.assertAlmostEqual(
            base["probability_12h"], 1.0 - math.exp(-0.5), places=9
        )
        self.assertTrue(base["usable"])

    def test_empty_history_is_not_usable(self):
        base = model.historical_base_rate([])
        self.assertFalse(base["usable"])
        self.assertEqual(base["events"], 0)
        self.assertEqual(base["exposure_hours"], 0.0)


class PredictTests(unittest.TestCase):
    def test_weather_increases_probability_and_cumulative_curve(self):
        now = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
        hours = hours_for("2026-12-02T01:00:00Z", 12, precip=1.0, temp=-1.0)
        result = model.predict(
            history_snapshots(), hours, now, hours_since_last_plow=1.0
        )
        base = result["base_rate"]
        self.assertGreater(result["probability_12h"], base["probability_12h"])
        self.assertEqual(len(result["cumulative"]), 12)
        self.assertAlmostEqual(
            result["cumulative"][-1]["probability"],
            result["probability_12h"],
            places=12,
        )
        self.assertEqual(result["data_completeness"], "ok")
        self.assertEqual(result["unknown_hours"], 0)
        self.assertIn("peak weather score", result["reasons"][1])

    def test_partial_unknown_hours_are_filled(self):
        now = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
        known = hours_for("2026-12-02T01:00:00Z", 9, precip=1.0, temp=-1.0)
        unknown = [
            unknown_bucket(
                (datetime(2026, 12, 2, 9, tzinfo=UTC) + timedelta(hours=index)).isoformat().replace("+00:00", "Z")
            )
            for index in range(3)
        ]
        result = model.predict(history_snapshots(), known + unknown, now)
        self.assertEqual(result["data_completeness"], "partial")
        self.assertEqual(result["unknown_hours"], 3)
        self.assertEqual(len(result["cumulative"]), 12)
        self.assertTrue(
            any("unknown hours filled" in reason for reason in result["reasons"])
        )

    def test_many_unknown_hours_lowers_completeness(self):
        now = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
        known = hours_for("2026-12-02T01:00:00Z", 4, precip=1.0, temp=-1.0)
        unknown = [
            unknown_bucket(
                (datetime(2026, 12, 2, 5, tzinfo=UTC) + timedelta(hours=index)).isoformat().replace("+00:00", "Z")
            )
            for index in range(8)
        ]
        result = model.predict(history_snapshots(), known + unknown, now)
        self.assertEqual(result["data_completeness"], "low")
        self.assertEqual(result["unknown_hours"], 8)
        self.assertTrue(
            any("more than 3 unknown hours" in reason for reason in result["reasons"])
        )


class RendererTests(unittest.TestCase):
    def test_page_contains_chart_table_and_no_placeholders(self):
        now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
        hours = hours_for(
            "2026-12-31T10:00:00Z", 12, precip=0.2, temp=-1.0, symbol="snow"
        )
        result = model.predict(
            history_snapshots(), hours, now, hours_since_last_plow=285.0
        )
        payload = {
            "generated_at": model.iso_z(now),
            "window": {
                "start": model.iso_z(now),
                "end": model.iso_z(now + timedelta(hours=12)),
                "hours": 12,
            },
            "location": {
                "name": "Bjerkehaugen test",
                "latitude": 59.96,
                "longitude": 10.46,
                "timezone": "Europe/Oslo",
                "status_group_id": 80,
            },
            "current": {
                "count": 2,
                "last_plow": "2026-12-19T12:06:09Z",
                "oldest_plow": "2026-12-19T12:00:00Z",
                "hours_since_last_plow": 285.0,
                "color_counts": {"#ff0000": 2},
                "segments": [
                    {
                        "id": "1",
                        "color": "#ff0000",
                        "last_visit": "2026-12-19T12:06:09Z",
                        "distance_m": 12.0,
                    },
                    {
                        "id": "2",
                        "color": "#ff0000",
                        "last_visit": "2026-12-19T12:00:00Z",
                        "distance_m": 80.0,
                    },
                ],
                "map_url": "https://example.invalid/PlorgNorge?groupId=80",
            },
            "forecast": {
                "source": "test forecast",
                "url": "https://example.invalid/met",
                "license": "CC BY 4.0",
                "fetched_at": model.iso_z(now),
                "hours": hours,
            },
            "history": {"snapshots": 3, "backfill": {}},
            "prediction": result,
        }
        page = render_html(payload)
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertEqual(page.count("<svg"), 2)
        self.assertIn(" at 12 h", page)
        self.assertIn("Hour (local)", page)
        self.assertNotRegex(page, r"\bNone\b|\bnan\b")
        self.assertNotIn("{_", page)
        body = re.search(r"<tbody>(.*?)</tbody>", page, re.S)
        self.assertIsNotNone(body)
        self.assertEqual(len(re.findall(r"<tr>", body.group(1))), 12)


class PayloadBuilderTests(unittest.TestCase):
    def test_build_payload_shape_and_current_status(self):
        cfg = load_config()
        now = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)
        hours = hours_for(
            "2026-12-31T09:00:00Z", 12, precip=0.2, temp=-1.0, symbol="snow"
        )
        result = model.predict(
            history_snapshots(), hours, now, hours_since_last_plow=285.0
        )
        near = [
            {
                "id": "1",
                "color": "#ff0000",
                "last_visit_raw": "2026-12-19T13:06:09",
                "distance_m": 12.0,
            },
            {
                "id": "2",
                "color": "#33ff00",
                "last_visit_raw": "2026-12-19T13:00:00",
                "distance_m": 80.0,
            },
        ]
        history = {
            "snapshots": history_snapshots(),
            "events": [],
            "backfill": {"snapshot_count": 3, "event_count": 1},
        }
        payload = prediction.build_payload(
            cfg,
            now=now,
            history=history,
            met_url="https://api.met.no/example",
            near=near,
            hours=hours,
            prediction=result,
        )
        self.assertEqual(payload["current"]["count"], 2)
        self.assertEqual(
            payload["current"]["color_counts"], {"#ff0000": 1, "#33ff00": 1}
        )
        self.assertEqual(payload["current"]["last_plow"], "2026-12-19T12:06:09Z")
        self.assertEqual(payload["current"]["oldest_plow"], "2026-12-19T12:00:00Z")
        self.assertGreater(payload["current"]["hours_since_last_plow"], 280)
        self.assertEqual(payload["window"]["hours"], 12)
        self.assertEqual(len(payload["forecast"]["hours"]), 12)
        self.assertEqual(payload["location"]["status_group_id"], cfg.status_group_id)
        self.assertEqual(payload["history"]["snapshots"], 3)
        self.assertEqual(payload["prediction"]["probability_12h"], result["probability_12h"])


class HistoryAppendTests(unittest.TestCase):
    def test_appends_and_replaces_within_one_hour(self):
        history = {
            "snapshots": [
                {
                    "timestamp": "2026-12-31T08:00:00Z",
                    "source": "plognorge-api",
                    "last_visit": {"1": "2026-12-19T12:06:09Z"},
                    "colors": {"1": "#ff0000"},
                }
            ],
            "events": [],
            "backfill": {},
        }
        new_snapshot = {
            "timestamp": "2026-12-31T10:00:00Z",
            "source": "plognorge-api",
            "last_visit": {"1": "2026-12-19T12:06:09Z"},
            "colors": {"1": "#ff0000"},
        }
        self.assertTrue(
            prediction.append_snapshot(
                history, new_snapshot, datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
            )
        )
        self.assertEqual(len(history["snapshots"]), 2)
        # A rerun within the hour replaces the previous observation.
        same_snapshot = dict(new_snapshot)
        self.assertFalse(
            prediction.append_snapshot(
                history, same_snapshot, datetime(2026, 12, 31, 10, 30, tzinfo=UTC)
            )
        )
        self.assertEqual(len(history["snapshots"]), 2)
        # A newer snapshot within the hour replaces it.
        newer = dict(new_snapshot, timestamp="2026-12-31T10:45:00Z")
        self.assertTrue(
            prediction.append_snapshot(
                history, newer, datetime(2026, 12, 31, 10, 45, tzinfo=UTC)
            )
        )
        self.assertEqual(len(history["snapshots"]), 2)
        self.assertEqual(history["snapshots"][-1]["timestamp"], "2026-12-31T10:45:00Z")


if __name__ == "__main__":
    unittest.main()