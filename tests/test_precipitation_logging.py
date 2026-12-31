import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timezone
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
            (ROOT / "tests/fixtures/frost_observations.json").read_text(encoding="utf-8")
        )

    def test_parse_uses_documented_shape(self):
        entries = log_module.parse_observations(self._payload())
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["source"], "SN18700")
        self.assertEqual(entries[0]["referenceTime"], "2026-12-31T00:00:00Z")
        self.assertEqual(entries[0]["elementId"], "sum(precipitation_amount PT1H)")
        self.assertEqual(entries[0]["timeOffset"], "PT1H")
        self.assertEqual(entries[0]["unit"], "mm")
        self.assertEqual(entries[1]["elementId"], "surface_snow_thickness")
        self.assertEqual(entries[2]["referenceTime"], "2026-12-31T01:00:00Z")

    def test_dedupe_includes_time_offset(self):
        entries = log_module.parse_observations(self._payload())
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "precipitation_log.jsonl"
            original = log_module.LOG
            log_module.LOG = log_path
            try:
                self.assertEqual(len(log_module.append_entries(entries)), 3)
                variant = dict(entries[0], timeOffset="PT30M")
                self.assertEqual(len(log_module.append_entries([variant])), 1)
                self.assertEqual(log_module.append_entries(entries), [])
                self.assertEqual(len(log_path.read_text().splitlines()), 4)
            finally:
                log_module.LOG = original

    def test_fetch_uses_referencetime_and_empty_password(self):
        captured = {}

        class Response:
            def json(self):
                return {"data": []}

            def raise_for_status(self):
                pass

        def fake_get(url, params, auth, timeout):
            captured.update(url=url, params=params, auth=auth, timeout=timeout)
            return Response()

        original = log_module.requests.get
        log_module.requests.get = fake_get
        try:
            log_module._fetch(
                "SN1",
                ["sum(precipitation_amount PT1H)", "surface_snow_thickness"],
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 2, tzinfo=timezone.utc),
                "client-id",
                "",
            )
        finally:
            log_module.requests.get = original
        self.assertEqual(
            captured["params"]["referencetime"],
            "2026-01-01T00:00:00Z/2026-01-02T00:00:00Z",
        )
        self.assertNotIn("starttime", captured["params"])
        self.assertNotIn("endtime", captured["params"])
        self.assertEqual(captured["auth"], ("client-id", ""))

    def test_workflow_and_config_guards(self):
        workflow = (ROOT / ".github/workflows/precipitation-log.yml").read_text()
        self.assertIn("MET_FROST_CLIENT_ID", workflow)
        self.assertIn("git pull --rebase origin main", workflow)
        self.assertIn("data/precipitation_log.jsonl", workflow)
        config = (ROOT / "config.toml").read_text()
        self.assertIn("[frost]", config)
        self.assertIn("source_id", config)
        self.assertIn("sum(precipitation_amount PT1H)", config)
        self.assertIn("surface_snow_thickness", config)
        self.assertIn("data/*.jsonl merge=union", (ROOT / ".gitattributes").read_text())


if __name__ == "__main__":
    unittest.main()