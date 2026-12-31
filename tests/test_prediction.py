"""Tests for the 12-hour prediction model, renderer and payload builder."""

from __future__ import annotations

import math
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import prediction
import prediction_model as model
import validation
from config import load_config
from prediction_render import render_html

ROOT = Path(__file__).resolve().parents[1]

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
            "validation": {
                "status": "validated",
                "scored": 340,
                "pending": 0,
                "min_samples": 20,
                "brier_weather": 0.12,
                "brier_baseline": 0.42,
                "brier_difference": -0.30,
                "bootstrap_ci": [-0.40, -0.20],
                "ci_excludes_zero": True,
                "span_days": 170.0,
                "full_season": True,
                "min_validation_days": 150,
                "min_windows_per_month": 5,
                "windows_by_month": {"11": 60, "12": 60, "1": 62, "2": 60, "3": 60},
                "bootstrap_iterations": 1000,
                "beats_baseline": True,
            },
        }
        page = render_html(payload)
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertEqual(page.count("<svg"), 2)
        self.assertIn(" at 12 h", page)
        self.assertIn("Hour (local)", page)
        self.assertIn("Validated", page)
        self.assertIn("Brier diff (weather − base)", page)
        self.assertIn("95% bootstrap CI", page)
        self.assertIn("Full season / CI excludes 0", page)
        self.assertIn("Windows per month (min 5)", page)
        self.assertIn("Nov 60 · Dec 60 · Jan 62 · Feb 60 · Mar 60", page)
        self.assertIn("Yes / Yes", page)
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


def _event_snapshots() -> list[dict]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        {
            "timestamp": (start + timedelta(hours=100 * index)).isoformat().replace("+00:00", "Z"),
            "last_visit": {
                "1": (start + timedelta(hours=100 * index)).isoformat().replace("+00:00", "Z")
            },
        }
        for index in range(9)
    ]


def _forecast_entry(start: datetime, score: float) -> dict:
    iso = start.isoformat().replace("+00:00", "Z")
    return {
        "generated_at": iso,
        "hours": [{"time": iso, "score": score, "unknown": False} for _ in range(12)],
    }


def _forecast_history(start: datetime, count: int, score: float = 1.0) -> list[dict]:
    return [_forecast_entry(start + timedelta(hours=12 * index), score) for index in range(count)]


def _season_data() -> tuple[list[dict], list[dict]]:
    """~170 days of plows/visits and 12 h predictions with a strong signal."""
    start = datetime(2025, 11, 1, tzinfo=UTC)
    first = start - timedelta(days=2, hours=5)
    plows = [first + timedelta(days=5 * index) for index in range(40)]
    visits: list[dict] = []
    timestamp = start
    while timestamp < start + timedelta(days=180):
        last = plows[0]
        for plow in plows:
            if plow <= timestamp:
                last = plow
            else:
                break
        visits.append({
            "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
            "segments": {"1": {"last_visit": last.isoformat().replace("+00:00", "Z")}},
        })
        timestamp += timedelta(hours=6)
    predictions: list[dict] = []
    timestamp = start
    while timestamp < start + timedelta(days=170):
        end = timestamp + timedelta(hours=12)
        outcome = 1 if any(timestamp < plow <= end for plow in plows) else 0
        predictions.append({
            "window_start": timestamp.isoformat().replace("+00:00", "Z"),
            "window_end": end.isoformat().replace("+00:00", "Z"),
            "probability_12h": 0.95 if outcome else 0.05,
            "base_rate": 0.5,
        })
        timestamp += timedelta(hours=12)
    return predictions, visits


class ReviewFixTests(unittest.TestCase):
    def test_exact_poisson_ci_matches_reference(self):
        low, high = model.poisson_rate_ci(8, 1141.1)
        self.assertAlmostEqual(low, 0.003026756793224522, places=12)
        self.assertAlmostEqual(high, 0.013814029638237938, places=12)
        self.assertAlmostEqual(1 - 2.718281828459045 ** (-low * 12), 0.035669384968627926, places=12)
        self.assertAlmostEqual(1 - 2.718281828459045 ** (-high * 12), 0.15275752961613787, places=12)

    def test_partial_current_hour_is_weighted(self):
        start = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
        series = [
            step((start + timedelta(hours=index)).isoformat().replace("+00:00", "Z"),
                 precip=1.0, temp=0.0, symbol="snow")
            for index in range(3)
        ]
        buckets = model.forecast_hours(series, start + timedelta(minutes=30), 3)
        self.assertAlmostEqual(buckets[0]["weight"], 0.5, places=6)
        self.assertEqual(buckets[1]["weight"], 1.0)
        self.assertEqual(buckets[2]["weight"], 1.0)

    def test_empty_forecast_raises(self):
        with self.assertRaises(ValueError):
            model.predict(_event_snapshots(), [], datetime(2026, 12, 31, tzinfo=UTC))

    def test_weather_normalization_dry_hour_falls_below_base(self):
        snapshots = _event_snapshots()
        hours = hours_for("2026-03-01T00:00:00Z", 12,
                          now=datetime(2026, 3, 1, tzinfo=UTC),
                          precip=0.0, temp=0.0, symbol="clear", wind=1.0)
        applied_entries = _forecast_history(
            datetime(2026, 1, 1, tzinfo=UTC), 45, score=1.0
        )
        with_history = model.predict(
            snapshots, hours, datetime(2026, 3, 1, tzinfo=UTC),
            weather_history_entries=applied_entries,
        )
        without_history = model.predict(snapshots, hours, datetime(2026, 3, 1, tzinfo=UTC))
        base = with_history["base_rate"]["probability_12h"]
        self.assertLess(with_history["probability_12h"], base)
        self.assertAlmostEqual(without_history["probability_12h"], base, places=12)
        self.assertGreater(with_history["weather_normalization"], 1.0)
        self.assertFalse(with_history["weather_normalization_held_back"])

    def test_one_stormy_run_does_not_normalize_current_forecast(self):
        snapshots = _event_snapshots()
        hours = hours_for("2026-03-01T00:00:00Z", 12,
                          now=datetime(2026, 3, 1, tzinfo=UTC),
                          precip=0.0, temp=0.0, symbol="clear", wind=1.0)
        without_history = model.predict(snapshots, hours, datetime(2026, 3, 1, tzinfo=UTC))
        one_run = model.predict(
            snapshots, hours, datetime(2026, 3, 1, tzinfo=UTC),
            weather_history_entries=_forecast_history(
                datetime(2026, 1, 1, tzinfo=UTC), 1, score=1.0
            ),
        )
        self.assertTrue(one_run["weather_normalization_held_back"])
        self.assertEqual(one_run["weather_normalization"], 1.0)
        self.assertAlmostEqual(one_run["probability_12h"], without_history["probability_12h"], places=12)
        self.assertTrue(any("held back" in reason for reason in one_run["reasons"]))

    def test_normalization_ignores_summer_forecasts(self):
        snapshots = _event_snapshots()
        hours = hours_for("2026-03-01T00:00:00Z", 12,
                          now=datetime(2026, 3, 1, tzinfo=UTC),
                          precip=0.0, temp=0.0, symbol="clear", wind=1.0)
        entries = _forecast_history(datetime(2026, 1, 1, tzinfo=UTC), 45, score=1.0)
        entries += [
            _forecast_entry(datetime(2026, 7, 1, tzinfo=UTC) + timedelta(hours=12 * index), 0.0)
            for index in range(5)
        ]
        result = model.predict(
            snapshots, hours, datetime(2026, 3, 1, tzinfo=UTC),
            weather_history_entries=entries,
        )
        self.assertFalse(result["weather_normalization_held_back"])
        self.assertAlmostEqual(result["weather_normalization"], math.exp(2.0), places=6)
        self.assertTrue(any("45 forecasts" in reason for reason in result["reasons"]))

    def test_derive_events_does_not_cross_seasons(self):
        snapshots = [
            {"timestamp": "2026-03-01T00:00:00Z", "last_visit": {"1": "2025-11-01T00:00:00Z"}},
            {"timestamp": "2026-11-01T00:00:00Z", "last_visit": {"1": "2026-11-01T00:00:00Z"}},
        ]
        self.assertEqual(model.derive_events(snapshots), [])
        result = model.historical_base_rate(snapshots, winter_only=True)
        self.assertEqual(result["events"], 0)

    def test_winter_exposure_sums_per_season(self):
        snapshots = [
            {"timestamp": "2025-12-01T00:00:00Z", "last_visit": {"1": "2025-11-01T00:00:00Z"}},
            {"timestamp": "2026-01-01T00:00:00Z", "last_visit": {"1": "2025-12-01T00:00:00Z"}},
            {"timestamp": "2026-11-01T00:00:00Z", "last_visit": {"1": "2025-11-01T00:00:00Z"}},
        ]
        result = model.historical_base_rate(snapshots, winter_only=True)
        self.assertEqual(result["exposure_hours"], 1464.0)  # 61 d, no Apr-Oct gap
        self.assertEqual(result["events"], 1)

    def test_outcome_scans_all_later_snapshots(self):
        visits = [
            {"timestamp": "2026-12-01T00:00:00Z",
             "segments": {"1": {"last_visit": "2026-11-30T23:00:00Z"},
                          "2": {"last_visit": "2026-11-30T23:00:00Z"}}},
            {"timestamp": "2026-12-01T12:30:00Z",
             "segments": {"1": {"last_visit": "2026-11-30T23:00:00Z"},
                          "2": {"last_visit": "2026-11-30T23:00:00Z"}}},
            {"timestamp": "2026-12-01T13:30:00Z",
             "segments": {"1": {"last_visit": "2026-12-01T05:00:00Z"},
                          "2": {"last_visit": "2026-12-01T13:00:00Z"}}},
        ]
        prediction = {
            "window_start": "2026-12-01T00:00:00Z",
            "window_end": "2026-12-01T12:00:00Z",
            "probability_12h": 0.5,
            "base_rate": 0.1,
        }
        self.assertEqual(validation._outcome(prediction, visits), 1)

    def test_outcome_ignores_plow_before_window_start(self):
        visits = [
            {"timestamp": "2026-12-31T10:00:00Z",
             "segments": {"1": {"last_visit": "2026-12-31T09:00:00Z"}}},
            {"timestamp": "2026-12-31T10:20:00Z",
             "segments": {"1": {"last_visit": "2026-12-31T10:20:00Z"}}},
            {"timestamp": "2026-12-31T11:00:00Z",
             "segments": {"1": {"last_visit": "2026-12-31T10:20:00Z"}}},
            {"timestamp": "2026-12-31T23:00:00Z",
             "segments": {"1": {"last_visit": "2026-12-31T10:20:00Z"}}},
        ]
        prediction = {
            "window_start": "2026-12-31T10:39:00Z",
            "window_end": "2026-12-31T22:39:00Z",
            "probability_12h": 0.5,
            "base_rate": 0.1,
        }
        self.assertEqual(validation._outcome(prediction, visits), 0)

    def test_validation_requires_full_season_and_bootstrap(self):
        predictions, visits = _season_data()
        scores = validation.compute_scores(predictions, visits, bootstrap_iterations=200)
        self.assertEqual(scores["status"], "validated")
        self.assertTrue(scores["full_season"])
        self.assertTrue(scores["ci_excludes_zero"])
        self.assertLess(scores["brier_difference"], 0)

        start = datetime(2025, 11, 1, tzinfo=UTC)
        short = [
            prediction for prediction in predictions
            if datetime.fromisoformat(prediction["window_start"].replace("Z", "+00:00"))
            < start + timedelta(days=10)
        ]
        short_scores = validation.compute_scores(
            short, visits, min_samples=5, bootstrap_iterations=200
        )
        self.assertTrue(short_scores["beats_baseline"])
        self.assertFalse(short_scores["full_season"])
        self.assertEqual(short_scores["status"], "experimental")

    def test_validation_requires_winter_windows_each_month(self):
        predictions, visits = _season_data()
        january = [
            prediction for prediction in predictions
            if datetime.fromisoformat(prediction["window_start"].replace("Z", "+00:00")).month == 1
        ]
        july = {
            "window_start": "2026-07-01T00:00:00Z",
            "window_end": "2026-07-01T12:00:00Z",
            "probability_12h": 0.9,
            "base_rate": 0.5,
        }
        visits = visits + [
            {"timestamp": "2026-07-02T00:00:00Z",
             "segments": {"1": {"last_visit": "2026-06-01T00:00:00Z"}}}
        ]
        scores = validation.compute_scores(
            january + [july], visits, min_samples=5, bootstrap_iterations=200
        )
        self.assertFalse(scores["full_season"])
        self.assertNotEqual(scores["status"], "validated")
        self.assertGreaterEqual(scores["windows_by_month"]["1"], 20)
        self.assertEqual(scores["windows_by_month"].get("7", 0), 0)

    def test_workflow_collision_guards(self):
        bot = (ROOT / ".github/workflows/snow-plow-bot.yml").read_text()
        self.assertIn("git pull --rebase origin main", bot)
        attributes = (ROOT / ".gitattributes").read_text()
        self.assertIn("data/*.jsonl merge=union", attributes)

    def test_winter_only_excludes_summer_events(self):
        winter = [
            {"timestamp": "2026-01-01T00:00:00Z", "last_visit": {"1": "2025-12-01T00:00:00Z"}},
            {"timestamp": "2026-01-02T00:00:00Z", "last_visit": {"1": "2026-01-01T00:00:00Z"}},
        ]
        summer = [{"timestamp": "2026-07-01T00:00:00Z", "last_visit": {"1": "2026-06-01T00:00:00Z"}}]
        winter_only = model.historical_base_rate(winter + summer, winter_only=True)
        all_weather = model.historical_base_rate(winter + summer, winter_only=False)
        self.assertEqual(winter_only["events"], 1)  # the Jan 1 -> Jan 2 winter plow
        # The July snapshot starts a new season, so it is not a cross-season event.
        self.assertEqual(all_weather["events"], 1)

    def test_combined_history_deduplicates_and_includes_log(self):
        import validation

        git = {"snapshots": [
            {"timestamp": "2026-01-01T00:00:00Z", "last_visit": {"1": "2025-12-01T00:00:00Z"}},
        ]}
        log_entries = [
            {"timestamp": "2026-01-01T00:00:00Z", "segments": {"1": {"last_visit": "2025-12-01T00:00:00Z"}}},
            {"timestamp": "2026-01-02T00:00:00Z", "segments": {"1": {"last_visit": "2025-12-01T00:00:00Z"}}},
        ]
        combined = validation.combined_history(git, log_entries)
        self.assertEqual(len(combined), 2)
        self.assertEqual(combined[0]["source"], "visits_log")
        self.assertEqual(validation.forecast_scores([
            {"hours": [{"score": 0.5, "unknown": False}, {"score": None, "unknown": True}]},
        ]), [0.5])

    def test_scores_brier_and_min_samples(self):
        import validation

        visits = [
            {"timestamp": "2026-12-01T00:00:00Z", "segments": {"1": {"last_visit": "2026-11-01T00:00:00Z"}}},
            {"timestamp": "2026-12-02T00:00:00Z", "segments": {"1": {"last_visit": "2026-11-01T00:00:00Z"}}},
            {"timestamp": "2026-12-03T00:00:00Z", "segments": {"1": {"last_visit": "2026-12-02T12:00:00Z"}}},
        ]
        predictions = [
            {"window_start": "2026-12-01T00:00:00Z", "window_end": "2026-12-02T00:00:00Z",
             "probability_12h": 0.2, "base_rate": 0.1},
            {"window_start": "2026-12-02T00:00:00Z", "window_end": "2026-12-03T00:00:00Z",
             "probability_12h": 0.8, "base_rate": 0.1},
        ]
        scores = validation.compute_scores(predictions, visits, min_samples=2)
        self.assertEqual(scores["status"], "experimental")
        self.assertAlmostEqual(scores["brier_weather"], 0.04, places=6)
        self.assertAlmostEqual(scores["brier_baseline"], 0.41, places=6)
        self.assertTrue(scores["beats_baseline"])
        self.assertFalse(scores["full_season"])
        enough = validation.compute_scores(predictions, visits, min_samples=20)
        self.assertEqual(enough["status"], "insufficient_data")
        self.assertFalse(enough["beats_baseline"])


if __name__ == "__main__":
    unittest.main()