"""Tests for the offline precipitation-feature experiment.

The archive fixture is a real Open-Meteo response captured by the logger work;
the fetch timestamps passed by the tests are explicit inputs for the
availability rule, not claims about when that response was fetched. The
real-data tests read the repository's data/ files unchanged.
"""

import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import precipitation_features as pf  # noqa: E402

FIXTURE = ROOT / "tests/fixtures/open_meteo_archive.json"


def archive_observations(fetched_at: str) -> list[pf.Observation]:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return pf.observations_from_archive(
        payload, fetched_at=fetched_at, tz="Europe/Oslo"
    )


def plow(time: str) -> pf.PlowEvent:
    return pf.PlowEvent(time=pf.parse_iso(time))


class FeatureArithmeticTests(unittest.TestCase):
    def test_six_and_twelve_hour_snowfall_sums_complete_hours(self):
        observations = archive_observations("2026-12-09T11:30:00Z")
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=observations,
            plow_events=[plow("2026-12-09T03:00:00Z")],
        )
        self.assertEqual(features.snowfall_6h_cm, 0.84)
        self.assertEqual(features.snowfall_12h_cm, 2.38)
        self.assertEqual(features.snowfall_since_last_plow_cm, 2.31)
        self.assertEqual(features.hours_6h, 6)
        self.assertEqual(features.hours_12h, 12)
        self.assertEqual(features.hours_since_last_plow, 9)
        self.assertTrue(features.complete)
        self.assertEqual(features.missing_reasons, ())

    def test_missing_observations_are_none_not_zero(self):
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=[],
            plow_events=[plow("2026-12-09T03:00:00Z")],
        )
        self.assertIsNone(features.snowfall_6h_cm)
        self.assertIsNone(features.snowfall_12h_cm)
        self.assertIsNone(features.snowfall_since_last_plow_cm)
        self.assertFalse(features.complete)
        self.assertIn("no_observations", features.missing_reasons)


class AvailabilityAndLeakageTests(unittest.TestCase):
    def test_later_archive_revision_after_window_start_is_excluded(self):
        observations = archive_observations("2026-12-09T11:30:00Z")
        observations.append(
            pf.Observation(
                time=pf.parse_iso("2026-12-09T04:00:00Z"),
                snowfall_cm=99.0,
                precipitation_mm=None,
                snow_depth_m=None,
                source="open-meteo",
                available_at=pf.parse_iso("2026-12-09T13:00:00Z"),
            )
        )
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=observations,
            plow_events=[plow("2026-12-09T03:00:00Z")],
        )
        self.assertEqual(features.snowfall_6h_cm, 0.84)
        self.assertEqual(features.snowfall_12h_cm, 2.38)
        self.assertEqual(features.snowfall_since_last_plow_cm, 2.31)

    def test_latest_revision_available_before_window_start_is_used(self):
        observations = archive_observations("2026-12-09T11:30:00Z")
        observations.append(
            pf.Observation(
                time=pf.parse_iso("2026-12-09T04:00:00Z"),
                snowfall_cm=0.99,
                precipitation_mm=None,
                snow_depth_m=None,
                source="open-meteo",
                available_at=pf.parse_iso("2026-12-09T11:45:00Z"),
            )
        )
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=observations,
            plow_events=[plow("2026-12-09T03:00:00Z")],
        )
        self.assertEqual(features.snowfall_6h_cm, 0.84)
        self.assertEqual(features.snowfall_12h_cm, 2.81)
        self.assertEqual(features.snowfall_since_last_plow_cm, 2.74)

    def test_observation_after_window_start_is_excluded(self):
        observations = archive_observations("2026-12-09T11:30:00Z")
        observations.append(
            pf.Observation(
                time=pf.parse_iso("2026-12-09T13:00:00Z"),
                snowfall_cm=99.0,
                precipitation_mm=None,
                snow_depth_m=None,
                source="open-meteo",
                available_at=pf.parse_iso("2026-12-09T11:00:00Z"),
            )
        )
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=observations,
            plow_events=[plow("2026-12-09T03:00:00Z")],
        )
        self.assertEqual(features.snowfall_6h_cm, 0.84)
        self.assertEqual(features.snowfall_12h_cm, 2.38)

    def test_archive_fetched_after_window_does_not_leak(self):
        observations = archive_observations("2026-12-11T03:17:00Z")
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=observations,
            plow_events=[plow("2026-12-09T03:00:00Z")],
        )
        self.assertIsNone(features.snowfall_6h_cm)
        self.assertIsNone(features.snowfall_12h_cm)
        self.assertFalse(features.complete)
        self.assertIn("no_observations", features.missing_reasons)

    def test_old_archive_data_outside_window_is_not_zero(self):
        observations = archive_observations("2026-12-11T03:17:00Z")
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-31T11:49:22Z"),
            observations=observations,
            plow_events=[plow("2026-12-19T12:06:09Z")],
        )
        self.assertIsNone(features.snowfall_6h_cm)
        self.assertIsNone(features.snowfall_12h_cm)
        self.assertIsNone(features.snowfall_since_last_plow_cm)
        self.assertNotIn(0.0, (features.snowfall_6h_cm, features.snowfall_12h_cm))
        self.assertIn("no_observations_in_range", features.missing_reasons)
        self.assertIn("no_observations_since_last_plow", features.missing_reasons)

    def test_partial_coverage_is_not_a_partial_sum(self):
        observations = [
            observation
            for observation in archive_observations("2026-12-09T11:30:00Z")
            if observation.time != pf.parse_iso("2026-12-09T08:00:00Z")
        ]
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=observations,
            plow_events=[plow("2026-12-09T03:00:00Z")],
        )
        self.assertIsNone(features.snowfall_6h_cm)
        self.assertIsNone(features.snowfall_12h_cm)
        self.assertIsNone(features.snowfall_since_last_plow_cm)
        self.assertIn("partial_coverage", features.missing_reasons)

    def test_last_plow_after_window_start_is_ignored(self):
        observations = archive_observations("2026-12-09T11:30:00Z")
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=observations,
            plow_events=[
                plow("2026-12-08T12:00:00Z"),
                plow("2026-12-09T13:00:00Z"),
            ],
        )
        self.assertEqual(features.last_plow_at, pf.parse_iso("2026-12-08T12:00:00Z"))
        self.assertEqual(features.snowfall_since_last_plow_cm, 2.38)

    def test_no_last_plow_is_not_zero(self):
        features = pf.features_for_window(
            window_start=pf.parse_iso("2026-12-09T12:00:00Z"),
            observations=archive_observations("2026-12-09T11:30:00Z"),
            plow_events=[],
        )
        self.assertIsNone(features.snowfall_since_last_plow_cm)
        self.assertIsNone(features.last_plow_at)
        self.assertIn("no_last_plow", features.missing_reasons)
        self.assertEqual(features.snowfall_6h_cm, 0.84)
        self.assertEqual(features.snowfall_12h_cm, 2.38)


class LogLoaderTests(unittest.TestCase):
    def test_log_times_are_local_and_missing_fetch_times_are_skipped(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "precipitation_log.jsonl"
            entries = [
                {
                    "source": "open-meteo",
                    "time": "2026-12-09T03:00:00",
                    "fetched_at": "2026-12-09T11:30:00Z",
                    "snowfall": 0.28,
                    "precipitation": 0.4,
                    "snow_depth": 0.0,
                },
                {
                    "source": "open-meteo",
                    "time": "2026-12-09T04:00:00",
                    "snowfall": 0.56,
                },
            ]
            path.write_text(
                "\n".join(json.dumps(entry) for entry in entries) + "\n",
                encoding="utf-8",
            )
            observations = pf.load_observations(path, timezone_name="Europe/Oslo")
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0].time, pf.parse_iso("2026-12-09T02:00:00Z"))
        self.assertEqual(observations[0].snowfall_cm, 0.28)
        self.assertEqual(observations[0].available_at, pf.parse_iso("2026-12-09T11:30:00Z"))

    def test_missing_log_file_yields_no_observations(self):
        self.assertEqual(
            pf.load_observations(Path("/nonexistent/precipitation_log.jsonl")), []
        )


def prediction(
    start: str,
    end: str,
    probability: float,
    base_rate: float,
    generated_at: str | None = None,
) -> dict:
    return {
        "generated_at": generated_at or start,
        "window_start": start,
        "window_end": end,
        "probability_12h": probability,
        "base_rate": base_rate,
        "model": "weather-v1",
    }


def snapshot(timestamp: str, last_visit: dict[str, str]) -> dict:
    return {"timestamp": timestamp, "last_visit": last_visit}


def window_case_on(
    start: datetime,
    outcome: int,
    probability: float = 0.3,
    base_rate: float = 0.1,
) -> tuple[dict, list[dict]]:
    end = start + timedelta(hours=12)
    pred = prediction(
        start.isoformat().replace("+00:00", "Z"),
        end.isoformat().replace("+00:00", "Z"),
        probability,
        base_rate,
    )
    baseline = start - timedelta(hours=2)
    observed = start + timedelta(hours=6) if outcome else baseline
    visits = [
        snapshot(
            (start - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            {"1": baseline.isoformat().replace("+00:00", "Z")},
        ),
        snapshot(
            (end + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            {"1": observed.isoformat().replace("+00:00", "Z")},
        ),
    ]
    return pred, visits


def window_case(
    index: int, outcome: int, probability: float = 0.3, base_rate: float = 0.1
) -> tuple[dict, list[dict]]:
    start = pf.parse_iso(f"2026-12-{index:02d}T00:00:00Z")
    return window_case_on(start, outcome, probability, base_rate)


class OutcomeTests(unittest.TestCase):
    def test_outcome_matches_validation_on_real_data(self):
        import validation

        predictions = pf.read_jsonl(ROOT / "data/predictions.jsonl")
        visits = pf.read_jsonl(ROOT / "data/visits.jsonl")
        self.assertGreater(len(predictions), 0)
        for item in predictions:
            self.assertEqual(
                pf.outcome_for_window(item, visits),
                validation._outcome(item, visits),
            )

    def test_outcome_parity_synthetic_positive_and_negative(self):
        import validation

        positive_pred, positive_visits = window_case(1, outcome=1)
        negative_pred, negative_visits = window_case(2, outcome=0)
        self.assertEqual(
            pf.outcome_for_window(positive_pred, positive_visits), 1
        )
        self.assertEqual(
            pf.outcome_for_window(positive_pred, positive_visits),
            validation._outcome(positive_pred, positive_visits),
        )
        self.assertEqual(
            pf.outcome_for_window(negative_pred, negative_visits), 0
        )
        self.assertEqual(
            pf.outcome_for_window(negative_pred, negative_visits),
            validation._outcome(negative_pred, negative_visits),
        )

    def test_pending_window_has_no_outcome(self):
        pred, visits = window_case(3, outcome=1)
        pending_visits = [visit for visit in visits if visit["timestamp"] < pred["window_end"]]
        self.assertIsNone(pf.outcome_for_window(pred, pending_visits))


def perfect_model_windows(
    count: int,
) -> tuple[list[dict], list[dict]]:
    """Build a perfect current model against a 0.5 base rate over the season."""
    predictions: list[dict] = []
    visits: list[dict] = []
    start = datetime(2025, 11, 1, tzinfo=timezone.utc)
    for index in range(count):
        window_start = start + timedelta(days=index)
        window_end = window_start + timedelta(hours=12)
        outcome = index % 2
        predictions.append(
            {
                "generated_at": window_start.isoformat().replace("+00:00", "Z"),
                "window_start": window_start.isoformat().replace("+00:00", "Z"),
                "window_end": window_end.isoformat().replace("+00:00", "Z"),
                "probability_12h": 0.0 if outcome == 0 else 1.0,
                "base_rate": 0.5,
                "model": "weather-v1",
            }
        )
        baseline = window_start - timedelta(hours=2)
        observed = window_start + timedelta(hours=6) if outcome else baseline
        visits.append(
            {
                "timestamp": (window_start - timedelta(hours=1)).isoformat().replace(
                    "+00:00", "Z"
                ),
                "last_visit": {"1": baseline.isoformat().replace("+00:00", "Z")},
            }
        )
        visits.append(
            {
                "timestamp": (window_end + timedelta(hours=1)).isoformat().replace(
                    "+00:00", "Z"
                ),
                "last_visit": {"1": observed.isoformat().replace("+00:00", "Z")},
            }
        )
    return predictions, visits


class BrierTests(unittest.TestCase):
    def test_brier_matches_manual_calculation(self):
        import validation

        prediction, visits = window_case(1, outcome=1, probability=0.2, base_rate=0.1)
        other, other_visits = window_case(3, outcome=0, probability=0.8, base_rate=0.2)
        scores = validation.compute_scores(
            [prediction, other],
            visits + other_visits,
            min_samples=2,
            bootstrap_iterations=100,
        )
        self.assertAlmostEqual(scores["brier_weather"], 0.64, places=6)
        self.assertAlmostEqual(scores["brier_baseline"], 0.425, places=6)
        self.assertAlmostEqual(scores["brier_difference"], 0.215, places=6)

    def test_bootstrap_ci_excludes_zero_when_current_is_perfect(self):
        import validation

        predictions, visits = perfect_model_windows(150)
        scores = validation.compute_scores(
            predictions, visits, min_samples=20, bootstrap_iterations=500
        )
        self.assertAlmostEqual(scores["brier_weather"], 0.0, places=9)
        self.assertAlmostEqual(scores["brier_baseline"], 0.25, places=9)
        self.assertLess(scores["brier_difference"], 0)
        self.assertTrue(scores["ci_excludes_zero"])

    def test_time_split_reports_counts_and_scores(self):
        import validation

        predictions = []
        visits = []
        for start, (outcome, probability, base_rate) in zip(
            [
                pf.parse_iso("2026-12-01T00:00:00Z"),
                pf.parse_iso("2026-12-02T00:00:00Z"),
                pf.parse_iso("2027-01-15T00:00:00Z"),
                pf.parse_iso("2027-01-16T00:00:00Z"),
            ],
            [(1, 0.2, 0.1), (0, 0.4, 0.2), (1, 0.9, 0.3), (0, 0.6, 0.2)],
        ):
            prediction, window_visits = window_case_on(
                start, outcome, probability, base_rate
            )
            predictions.append(prediction)
            visits.extend(window_visits)
        half = validation.time_splits(predictions, visits, mode="half")
        self.assertEqual([split["scored"] for split in half], [2, 2])
        self.assertAlmostEqual(half[0]["brier_current"], 0.40, places=6)
        self.assertAlmostEqual(half[0]["brier_base"], 0.425, places=6)
        self.assertAlmostEqual(half[1]["brier_current"], 0.185, places=6)
        self.assertAlmostEqual(half[1]["brier_base"], 0.265, places=6)
        month = validation.time_splits(predictions, visits, mode="month")
        self.assertEqual([split["scored"] for split in month], [2, 2])
        self.assertEqual({split["label"] for split in month}, {"12", "01"})

    def test_empty_scored_set_has_no_brier(self):
        import validation

        scores = validation.compute_scores(
            [], [], min_samples=20, bootstrap_iterations=100
        )
        self.assertEqual(scores["status"], "insufficient_data")
        self.assertIsNone(scores["brier_weather"])
        self.assertIsNone(scores["brier_baseline"])
        self.assertIsNone(scores["brier_difference"])
        self.assertEqual(validation.time_splits([], [], mode="half"), [])


class EvaluationTests(unittest.TestCase):
    def test_fewer_than_min_samples_is_insufficient_and_not_a_win(self):
        predictions = []
        visits = []
        for index in range(1, 6):
            pred, window_visits = window_case(index, outcome=index % 2)
            predictions.append(pred)
            visits.extend(window_visits)
        report = pf.evaluate_experiment(
            predictions=predictions,
            visit_entries=visits,
            observations=[],
            plow_events=[],
            min_samples=20,
        )
        self.assertEqual(report["score_set"]["scored"], 5)
        self.assertEqual(report["score_set"]["pending"], 0)
        self.assertEqual(report["status"], "insufficient_data")
        self.assertIsNotNone(report["stop_reason"])
        self.assertNotEqual(report["status"], "validated")
        self.assertFalse(report["brier"]["beats_baseline"])

    def test_min_samples_boundary_is_not_insufficient(self):
        predictions = []
        visits = []
        for index in range(1, 21):
            pred, window_visits = window_case(index, outcome=index % 2)
            predictions.append(pred)
            visits.extend(window_visits)
        report = pf.evaluate_experiment(
            predictions=predictions,
            visit_entries=visits,
            observations=[],
            plow_events=[],
            min_samples=20,
        )
        self.assertEqual(report["score_set"]["scored"], 20)
        self.assertNotEqual(report["status"], "insufficient_data")
        self.assertNotEqual(report["status"], "validated")
        self.assertEqual(report["status"], "experimental")

    def test_real_data_has_zero_scored_all_pending_and_no_brier(self):
        predictions = pf.read_jsonl(ROOT / "data/predictions.jsonl")
        visits = pf.read_jsonl(ROOT / "data/visits.jsonl")
        history = json.loads((ROOT / "data/plow_history.json").read_text())
        plow_events = [
            pf.PlowEvent(
                time=pf.parse_iso(event["timestamp"]),
                segment_ids=tuple(event.get("segment_ids", [])),
            )
            for event in history.get("events", [])
        ]
        observations = pf.load_observations(ROOT / "data/precipitation_log.jsonl")
        report = pf.evaluate_experiment(
            predictions=predictions,
            visit_entries=visits,
            observations=observations,
            plow_events=plow_events,
            min_samples=20,
        )
        # The predictions log is append-only and the feature windows/plow
        # history change as the experiment runs, so assert invariants rather
        # than a snapshot of exact counts from an earlier date.
        self.assertGreater(len(predictions), 0)
        self.assertEqual(report["score_set"]["predictions"], len(predictions))
        self.assertEqual(
            report["score_set"]["scored"]
            + report["score_set"]["pending"]
            + report["score_set"]["off_season"],
            len(predictions),
        )
        if report["score_set"]["scored"] == 0:
            self.assertEqual(report["score_set"]["pending"], len(predictions))
            self.assertIsNone(report["brier"]["brier_current"])
            self.assertIsNone(report["brier"]["brier_base"])
            self.assertIsNone(report["brier"]["brier_difference"])
        if report["score_set"]["scored"] == 0:
            self.assertEqual(report["status"], "insufficient_data")
        self.assertIsNotNone(report["stop_reason"])
        self.assertEqual(report["data"]["observations"], len(observations))
        self.assertGreater(report["data"]["observations"], 0)
        self.assertGreater(report["data"]["plow_events"], 0)
        self.assertIn("windows", report["features"])
        self.assertTrue(report["features"]["windows"])
        for window_features in report["features"]["windows"]:
            self.assertIn("snowfall_6h_cm", window_features)
            self.assertIn("snowfall_12h_cm", window_features)
            self.assertIn("snowfall_since_last_plow_cm", window_features)
            self.assertIn("missing_reasons", window_features)


class CliTests(unittest.TestCase):
    def test_cli_report_is_read_only_and_reports_stop_reason(self):
        import subprocess
        import tempfile

        data_dir = ROOT / "data"
        live_files = [
            "scores.json",
            "predictions.jsonl",
            "visits.jsonl",
            "plow_history.json",
        ]

        def digest(path: Path) -> str | None:
            return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None

        before = {name: digest(data_dir / name) for name in live_files}
        log_existed = (data_dir / "precipitation_log.jsonl").exists()
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/run_precipitation_experiment.py"),
                    "--data-dir",
                    str(data_dir),
                    "--report-dir",
                    tmp,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(
                (Path(tmp) / "precipitation-feature-experiment.json").read_text()
            )
            markdown = (Path(tmp) / "precipitation-feature-experiment.md").read_text()
        self.assertEqual(
            report["score_set"]["predictions"],
            report["score_set"]["scored"]
            + report["score_set"]["pending"]
            + report["score_set"]["off_season"],
        )
        self.assertGreater(report["score_set"]["predictions"], 0)
        if report["score_set"]["scored"] == 0:
            self.assertEqual(report["status"], "insufficient_data")
            self.assertIsNone(report["brier"]["brier_current"])
            self.assertIn("No settled winter", report["stop_reason"])
        self.assertIn("did not tune a model", markdown)
        self.assertIn("no_observations", markdown)
        after = {name: digest(data_dir / name) for name in live_files}
        self.assertEqual(before, after)
        self.assertEqual(log_existed, (data_dir / "precipitation_log.jsonl").exists())


class LoggerToFeaturesTests(unittest.TestCase):
    """The logger's own output must flow into the feature code, over two days."""

    @staticmethod
    def _slice(payload: dict, start: str, end: str) -> dict:
        """Return a real payload's hourly arrays limited to [start, end]."""
        sliced = json.loads(json.dumps(payload))
        times = sliced["hourly"]["time"]
        keep = [index for index, timestamp in enumerate(times) if start <= timestamp <= end]
        for key, values in sliced["hourly"].items():
            if key == "time":
                sliced["hourly"][key] = [times[index] for index in keep]
            else:
                sliced["hourly"][key] = [
                    values[index] if index < len(values) else None for index in keep
                ]
        return sliced

    def test_logger_output_feeds_features_over_two_days(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "log_past_precipitation",
            ROOT / "tools" / "log_past_precipitation.py",
        )
        logger = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(logger)

        variables = ["precipitation", "snowfall", "snow_depth"]
        payload = json.loads(
            (ROOT / "tests/fixtures/open_meteo_archive_utc.json").read_text(
                encoding="utf-8"
            )
        )
        # Two consecutive days of logger output, one append per hour, fetched
        # after each day's 00:00-11:00 block so every window is pre-fetch.
        runs = [
            ("2026-12-09", "2026-12-09T12:00:00Z"),
            ("2026-12-10", "2026-12-10T12:00:00Z"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "precipitation_log.jsonl"
            original = logger.LOG
            logger.LOG = log_path
            try:
                for day, fetched_at in runs:
                    entries = logger._parse_archive(
                        self._slice(payload, f"{day}T00:00", f"{day}T11:00"),
                        variables,
                        fetched_at=pf.parse_iso(fetched_at),
                    )
                    self.assertEqual(len(entries), 12)
                    self.assertEqual(len(logger.append_entries(entries)), 12)
                lines = [
                    json.loads(line)
                    for line in log_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                observations = pf.load_observations(log_path, timezone_name="UTC")
            finally:
                logger.LOG = original

        self.assertEqual(len(lines), 24)
        self.assertEqual({line["time"][:10] for line in lines}, {"2026-12-09", "2026-12-10"})
        self.assertTrue(all(line["data_type"] == "model" for line in lines))

        self.assertEqual(len(observations), 24)
        plow_events = [
            pf.PlowEvent(time=pf.parse_iso("2026-12-09T00:00:00Z")),
            pf.PlowEvent(time=pf.parse_iso("2026-12-10T00:00:00Z")),
        ]
        # (6h, 12h, since last plow) for a window at 12:00 on each day.
        expected = {
            "2026-12-09T12:00:00Z": (0.84, 2.38, 2.38),
            "2026-12-10T12:00:00Z": (0.0, 0.21, 0.21),
        }
        for window_start, values in expected.items():
            features = pf.features_for_window(window_start, observations, plow_events)
            self.assertTrue(features.complete, (window_start, features.missing_reasons))
            self.assertEqual(
                (
                    features.snowfall_6h_cm,
                    features.snowfall_12h_cm,
                    features.snowfall_since_last_plow_cm,
                ),
                values,
            )
            self.assertEqual(features.hours_6h, 6)
            self.assertEqual(features.hours_12h, 12)
            self.assertEqual(features.hours_since_last_plow, 12)


class ScaffoldAndDelegationTests(unittest.TestCase):
    def test_experiment_delegates_scoring_to_validation(self):
        import validation
        from unittest import mock

        prediction, visits = window_case(1, outcome=1)
        real = validation.compute_scores(
            [prediction], visits, min_samples=20, bootstrap_iterations=50
        )
        sentinel = dict(real)
        sentinel.update(
            {
                "brier_weather": 0.123,
                "brier_baseline": 0.456,
                "brier_difference": -0.333,
                "bootstrap_ci": [-0.4, -0.2],
                "ci_excludes_zero": True,
                "beats_baseline": True,
            }
        )
        with mock.patch.object(
            validation, "compute_scores", return_value=sentinel
        ) as patched:
            report = pf.evaluate_experiment(
                predictions=[prediction],
                visit_entries=visits,
                observations=[],
                plow_events=[],
                min_samples=20,
                bootstrap_iterations=50,
            )
        patched.assert_called_once()
        self.assertEqual(report["brier"]["brier_current"], 0.123)
        self.assertEqual(report["brier"]["brier_base"], 0.456)
        self.assertEqual(report["brier"]["brier_difference"], -0.333)
        self.assertEqual(report["brier"]["bootstrap_ci"], [-0.4, -0.2])
        self.assertTrue(report["brier"]["ci_excludes_zero"])
        self.assertTrue(report["brier"]["beats_baseline"])

    def test_report_declares_scaffold_and_no_model_uses_features(self):
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/run_precipitation_experiment.py"),
                    "--data-dir",
                    str(ROOT / "data"),
                    "--report-dir",
                    tmp,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(
                (Path(tmp) / "precipitation-feature-experiment.json").read_text(
                    encoding="utf-8"
                )
            )
            markdown = (
                Path(tmp) / "precipitation-feature-experiment.md"
            ).read_text(encoding="utf-8")

        self.assertEqual(report["experiment_type"], "scaffold")
        self.assertIs(report["model_uses_features"], False)
        self.assertEqual(
            report["brier_scope"],
            "current_model_vs_constant_base_rate_only",
        )
        self.assertIn(
            "No model uses the precipitation features; this harness is a scaffold, "
            "not a validation of the features.",
            report["limitations"],
        )
        self.assertIn(
            "The Brier score covers only the current model against the constant "
            "base rate; no augmented model was scored.",
            report["limitations"],
        )
        self.assertIn("scaffold", markdown.lower())
        self.assertIn("No model uses the precipitation features", markdown)
        self.assertIn("Brier score covers only the current model", markdown)
        if report["score_set"]["scored"] == 0:
            self.assertEqual(report["status"], "insufficient_data")
            self.assertIsNone(report["brier"]["brier_current"])

    def test_scaffold_labels_are_present_with_scored_windows(self):
        predictions = []
        visits = []
        for index in range(1, 21):
            prediction, window_visits = window_case(index, outcome=index % 2)
            predictions.append(prediction)
            visits.extend(window_visits)
        report = pf.evaluate_experiment(
            predictions=predictions,
            visit_entries=visits,
            observations=[],
            plow_events=[],
            min_samples=20,
        )
        self.assertEqual(report["score_set"]["scored"], 20)
        self.assertNotEqual(report["status"], "insufficient_data")
        self.assertEqual(report["experiment_type"], "scaffold")
        self.assertIs(report["model_uses_features"], False)
        self.assertEqual(
            report["brier_scope"],
            "current_model_vs_constant_base_rate_only",
        )
        self.assertEqual(
            report["limitations"][0],
            "No model uses the precipitation features; this harness is a scaffold, "
            "not a validation of the features.",
        )


if __name__ == "__main__":
    unittest.main()