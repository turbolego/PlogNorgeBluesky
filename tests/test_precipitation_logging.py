import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "log_past_precipitation", ROOT / "tools" / "log_past_precipitation.py"
)
log_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(log_module)


class PrecipitationLoggingTests(unittest.TestCase):
    def _payload(self):
        return json.loads(
            (ROOT / "tests/fixtures/open_meteo_archive.json").read_text(encoding="utf-8")
        )

    def test_parse_archive(self):
        entries = log_module._parse_archive(self._payload())
        self.assertEqual(len(entries), 240)
        self.assertEqual(entries[0]["source"], "open-meteo")
        self.assertEqual(entries[0]["time"], "2026-12-01T00:00")
        self.assertEqual(entries[-1]["time"], "2026-12-10T23:00")
        self.assertIn("precipitation", entries[0])
        self.assertIn("snow_depth", entries[-1])

    def test_dedupe(self):
        entries = log_module._parse_archive(self._payload())
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "precipitation_log.jsonl"
            original = log_module.LOG
            log_module.LOG = log_path
            try:
                self.assertEqual(len(log_module.append_entries(entries)), 240)
                self.assertEqual(log_module.append_entries(entries), [])
                self.assertEqual(len(log_path.read_text().splitlines()), 240)
            finally:
                log_module.LOG = original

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
                ["precipitation", "snowfall", "snow_depth"],
                "2026-12-01",
                "2026-12-10",
                "Europe/Oslo",
            )
        finally:
            log_module.requests.get = original
        self.assertEqual(captured["url"], log_module.ARCHIVE)
        self.assertEqual(captured["params"]["latitude"], 59.9636663)
        self.assertEqual(captured["params"]["hourly"], "precipitation,snowfall,snow_depth")
        self.assertEqual(captured["params"]["timezone"], "Europe/Oslo")
        self.assertNotIn("auth", captured)

    def test_workflow_and_config_guards(self):
        workflow = (ROOT / ".github/workflows/precipitation-log.yml").read_text()
        self.assertIn("git pull --rebase origin main", workflow)
        self.assertIn("data/precipitation_log.jsonl", workflow)
        self.assertNotIn("secrets.", workflow)
        config = (ROOT / "config.toml").read_text()
        self.assertIn("[past_precipitation]", config)
        self.assertIn("lookback_days", config)
        self.assertIn("precipitation", config)
        self.assertIn("snow_depth", config)
        self.assertIn("data/*.jsonl merge=union", (ROOT / ".gitattributes").read_text())


if __name__ == "__main__":
    unittest.main()