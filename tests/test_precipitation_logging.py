import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "log_past_precipitation", ROOT / "tools" / "log_past_precipitation.py"
)
log_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(log_module)

FORECAST_FIXTURE = ROOT / "tests/fixtures/open_meteo_forecast.json"
ARCHIVE_UTC_FIXTURE = ROOT / "tests/fixtures/open_meteo_archive_utc.json"
ARCHIVE_LOCAL_FIXTURE = ROOT / "tests/fixtures/open_meteo_archive.json"
VARIABLES = ["precipitation", "snowfall", "snow_depth"]


def _payload(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class PrecipitationLoggingTests(unittest.TestCase):
    def test_parse_forecast_is_model_data_in_utc(self):
        entries = log_module._parse_forecast(_payload(FORECAST_FIXTURE), VARIABLES)
        self.assertEqual(len(entries), 216)
        self.assertEqual(entries[0]["source"], "open-meteo-forecast")
        self.assertEqual(entries[0]["data_type"], "model")
        self.assertEqual(entries[0]["time"], "2026-12-29T00:00:00Z")
        self.assertEqual(entries[-1]["time"], "2027-01-06T23:00:00Z")
        self.assertIn("precipitation", entries[0])

    def test_parse_archive_utc_stays_utc(self):
        entries = log_module._parse_archive(_payload(ARCHIVE_UTC_FIXTURE), VARIABLES)
        self.assertEqual(len(entries), 240)
        self.assertEqual(entries[0]["source"], "open-meteo-archive")
        self.assertEqual(entries[0]["data_type"], "model")
        self.assertEqual(entries[0]["time"], "2026-12-01T00:00:00Z")
        self.assertEqual(entries[-1]["time"], "2026-12-10T23:00:00Z")
        self.assertEqual(entries[0]["precipitation"], 0.4)

    def test_parse_local_archive_converts_to_utc(self):
        # The saved Europe/Oslo response is real, but its hourly labels are local.
        entries = log_module._parse_archive(_payload(ARCHIVE_LOCAL_FIXTURE), VARIABLES)
        self.assertEqual(len(entries), 240)
        self.assertEqual(entries[0]["time"], "2026-11-30T23:00:00Z")
        self.assertEqual(entries[-1]["time"], "2026-12-10T22:00:00Z")

    def test_upsert_replaces_newer_value_for_same_hour(self):
        entries = log_module._parse_archive(_payload(ARCHIVE_UTC_FIXTURE), VARIABLES)
        seeded_fetched = datetime.fromisoformat(entries[0]["fetched_at"].replace("Z", "+00:00"))
        replacement = dict(entries[0])
        replacement.update(
            source="open-meteo-forecast",
            fetched_at=(seeded_fetched + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            precipitation=9.9,
        )
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "precipitation_log.jsonl"
            original = log_module.LOG
            log_module.LOG = log_path
            try:
                self.assertEqual(len(log_module.append_entries(entries)), 240)
                written = log_module.append_entries([replacement])
                self.assertEqual(len(written), 1)
                lines = _read(log_path)
                self.assertEqual(len(lines), 240)
                hour = [line for line in lines if line["time"] == "2026-12-01T00:00:00Z"]
                self.assertEqual(len(hour), 1)
                self.assertEqual(hour[0]["precipitation"], 9.9)
                self.assertEqual(hour[0]["source"], "open-meteo-forecast")
                self.assertEqual(hour[0]["data_type"], "model")
            finally:
                log_module.LOG = original

    def test_upsert_keeps_existing_newer_value(self):
        entries = log_module._parse_archive(_payload(ARCHIVE_UTC_FIXTURE), VARIABLES)
        stale = dict(entries[0])
        stale.update(
            source="open-meteo-forecast",
            fetched_at="2026-12-01T00:00:01Z",
            precipitation=9.9,
        )
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "precipitation_log.jsonl"
            original = log_module.LOG
            log_module.LOG = log_path
            try:
                log_module.append_entries(entries)
                self.assertEqual(log_module.append_entries([stale]), [])
                line = _read(log_path)[0]
                self.assertEqual(line["precipitation"], 0.4)
                self.assertEqual(line["source"], "open-meteo-archive")
            finally:
                log_module.LOG = original

    def test_plan_windows_uses_recent_hours_and_backfill_days(self):
        now = datetime(2026, 12, 11, 3, 17, tzinfo=timezone.utc)
        past_days, archive_start, archive_end = log_module._plan_windows(
            now, recent_hours=72, backfill_days=10
        )
        self.assertEqual(past_days, 3)
        self.assertEqual(archive_start, "2026-11-28")
        self.assertEqual(archive_end, "2026-12-07")

    def test_fetch_forecast_params(self):
        captured = {}

        class Response:
            def raise_for_status(self):
                pass

        def fake_get(url, params, timeout):
            captured.update(url=url, params=params, timeout=timeout)
            return Response()

        original = log_module.requests.get
        log_module.requests.get = fake_get
        try:
            log_module._fetch_forecast(
                {"latitude": 59.9636663, "longitude": 10.4678833},
                VARIABLES,
                past_days=3,
                timezone="UTC",
            )
        finally:
            log_module.requests.get = original
        self.assertEqual(captured["url"], log_module.FORECAST_URL)
        self.assertEqual(captured["params"]["latitude"], 59.9636663)
        self.assertEqual(captured["params"]["hourly"], "precipitation,snowfall,snow_depth")
        self.assertEqual(captured["params"]["past_days"], 3)
        self.assertEqual(captured["params"]["timezone"], "UTC")
        self.assertNotIn("auth", captured["params"])

    def test_fetch_archive_params(self):
        captured = {}

        class Response:
            def raise_for_status(self):
                pass

        def fake_get(url, params, timeout):
            captured.update(url=url, params=params, timeout=timeout)
            return Response()

        original = log_module.requests.get
        log_module.requests.get = fake_get
        try:
            log_module._fetch_archive(
                {"latitude": 59.9636663, "longitude": 10.4678833},
                VARIABLES,
                "2026-11-28",
                "2026-12-07",
                "UTC",
            )
        finally:
            log_module.requests.get = original
        self.assertEqual(captured["url"], log_module.ARCHIVE_URL)
        self.assertEqual(captured["params"]["start_date"], "2026-11-28")
        self.assertEqual(captured["params"]["end_date"], "2026-12-07")
        self.assertEqual(captured["params"]["timezone"], "UTC")

    def test_plan_windows_rounds_up_recent_hours(self):
        now = datetime(2026, 12, 11, 3, 17, tzinfo=timezone.utc)
        past_days, _, _ = log_module._plan_windows(now, recent_hours=36, backfill_days=10)
        self.assertEqual(past_days, 2)

    def test_main_wires_forecast_for_recent_and_archive_for_backfill(self):
        config = {
            "location": {"latitude": 59.9636663, "longitude": 10.4678833},
            "past_precipitation": {
                "recent_hours": 72,
                "backfill_days": 10,
                "timezone": "UTC",
                "variables": VARIABLES,
            },
        }
        expected_past_days, expected_start, expected_end = log_module._plan_windows(
            datetime.now(timezone.utc), recent_hours=72, backfill_days=10
        )
        calls = {}

        class Response:
            def __init__(self, payload):
                self.payload = payload

            def raise_for_status(self):
                pass

            def json(self):
                return self.payload

        def fake_forecast(location, variables, past_days, tz):
            calls["forecast"] = (location, list(variables), past_days, tz)
            return Response(_payload(FORECAST_FIXTURE))

        def fake_archive(location, variables, start, end, tz):
            calls["archive"] = (start, end, tz)
            return Response(_payload(ARCHIVE_UTC_FIXTURE))

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "precipitation_log.jsonl"
            original_log = log_module.LOG
            original_load = log_module._load_config
            log_module.LOG = log_path
            log_module._load_config = lambda: config
            try:
                with mock.patch.object(log_module, "_fetch_forecast", fake_forecast), \
                     mock.patch.object(log_module, "_fetch_archive", fake_archive):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(log_module.main(), 0)
            finally:
                log_module.LOG = original_log
                log_module._load_config = original_load
            lines = _read(log_path)

        self.assertEqual(calls["forecast"][2], expected_past_days)
        self.assertEqual(calls["forecast"][3], "UTC")
        self.assertEqual(calls["archive"], (expected_start, expected_end, "UTC"))
        self.assertEqual(len(lines), 456)
        self.assertEqual(
            {line["source"] for line in lines},
            {"open-meteo-forecast", "open-meteo-archive"},
        )
        self.assertTrue(all(line["data_type"] == "model" for line in lines))
        self.assertTrue(
            all(line["attribution"].startswith("Open-Meteo.com") for line in lines)
        )
        self.assertEqual([line["time"] for line in lines], sorted(line["time"] for line in lines))

    def test_upsert_merges_legacy_unzipped_hour(self):
        legacy = {
            "source": "open-meteo-archive",
            "time": "2026-12-01T00:00",
            "precipitation": 0.4,
            "snowfall": 0.0,
            "snow_depth": 0.07,
            "fetched_at": "2026-12-01T00:00:00Z",
        }
        fresh = dict(legacy)
        fresh.update(
            source="open-meteo-forecast",
            precipitation=9.9,
            fetched_at="2026-12-02T00:00:00Z",
        )
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "precipitation_log.jsonl"
            original = log_module.LOG
            log_module.LOG = log_path
            try:
                log_module.append_entries([legacy])
                self.assertEqual(len(log_module.append_entries([fresh])), 1)
                lines = _read(log_path)
                self.assertEqual(len(lines), 1)
                self.assertEqual(lines[0]["time"], "2026-12-01T00:00:00Z")
                self.assertEqual(lines[0]["precipitation"], 9.9)
                self.assertEqual(lines[0]["source"], "open-meteo-forecast")
            finally:
                log_module.LOG = original

    def test_workflow_and_config_guards(self):
        workflow = (ROOT / ".github/workflows/precipitation-log.yml").read_text()
        self.assertIn("git pull --rebase origin main", workflow)
        self.assertIn("data/precipitation_log.jsonl", workflow)
        self.assertNotIn("secrets.", workflow)
        config = (ROOT / "config.toml").read_text()
        self.assertIn("[past_precipitation]", config)
        self.assertIn("recent_hours", config)
        self.assertIn("backfill_days", config)
        self.assertIn("timezone", config)
        self.assertIn("precipitation", config)
        self.assertIn("snow_depth", config)
        self.assertNotIn("lookback_days", config)
        self.assertIn("data/*.jsonl merge=union", (ROOT / ".gitattributes").read_text())
        readme = (ROOT / "README.md").read_text()
        self.assertIn("Open-Meteo.com", readme)
        self.assertIn("non-commercial", readme)
        self.assertIn("model", readme.lower())
        tool = (ROOT / "tools/log_past_precipitation.py").read_text()
        self.assertNotIn("frost", tool.lower())
        self.assertNotIn("api.met.no", tool)
        self.assertNotIn("yr.no", tool.lower())


if __name__ == "__main__":
    unittest.main()