import unittest

from check_active_vehicles import summarize_active_vehicles


class FakeResponse:
    def __init__(self, status_code, payload=None, text="", json_ok=True):
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}
        self._payload = payload
        self.text = text
        self._json_ok = json_ok

    def json(self):
        if not self._json_ok:
            raise ValueError("No JSON")
        return self._payload


class SummarizeActiveVehiclesTests(unittest.TestCase):
    def test_empty_list_is_ok_and_reports_zero(self):
        ok, lines = summarize_active_vehicles(FakeResponse(200, []))
        self.assertTrue(ok)
        text = "\n".join(lines)
        self.assertIn("HTTP 200", text)
        self.assertIn("count=0", text)

    def test_list_count_is_reported_without_raw_body_by_default(self):
        payload = [{"VehicleName": "PLOG-1", "lat": 59.9, "lon": 10.4}]
        ok, lines = summarize_active_vehicles(FakeResponse(200, payload))
        self.assertTrue(ok)
        text = "\n".join(lines)
        self.assertIn("count=1", text)
        self.assertNotIn("PLOG-1", text)
        self.assertNotIn("59.9", text)

    def test_full_mode_includes_raw_body(self):
        payload = [{"VehicleName": "PLOG-1", "lat": 59.9, "lon": 10.4}]
        ok, lines = summarize_active_vehicles(
            FakeResponse(200, payload), full=True
        )
        self.assertTrue(ok)
        text = "\n".join(lines)
        self.assertIn("count=1", text)
        self.assertIn("PLOG-1", text)

    def test_dict_wrapper_counts_are_reported(self):
        payload = {"vehicles": [{"id": 1}, {"id": 2}], "updated_at": "x"}
        ok, lines = summarize_active_vehicles(FakeResponse(200, payload))
        self.assertTrue(ok)
        text = "\n".join(lines)
        self.assertIn("keys=['vehicles', 'updated_at']", text)
        self.assertIn("vehicles_count=2", text)

    def test_http_error_is_not_ok(self):
        ok, lines = summarize_active_vehicles(
            FakeResponse(403, text="Forbidden")
        )
        self.assertFalse(ok)
        self.assertIn("HTTP 403", "\n".join(lines))

    def test_non_json_is_not_ok(self):
        ok, lines = summarize_active_vehicles(
            FakeResponse(200, json_ok=False, text="not json")
        )
        self.assertFalse(ok)
        self.assertIn("Non-JSON", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()