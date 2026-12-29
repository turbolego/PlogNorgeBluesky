import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

import check_active_vehicles
from check_active_vehicles import (
    RAW_BODY_ENV,
    summarize_active_vehicles,
)


class FakeResponse:
    def __init__(self, status_code, payload=None, text="", json_ok=True, headers=None):
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}
        if headers:
            self.headers.update(headers)
        self._payload = payload
        self.text = text
        self._json_ok = json_ok

    def json(self):
        if not self._json_ok:
            raise ValueError("No JSON")
        return self._payload


class FakeSession:
    def __init__(self, get_response=None, get_exc=None):
        self.headers = {"RequestVerificationToken": "VERIFICATION-TOKEN-SECRET"}
        self._get_response = get_response
        self._get_exc = get_exc
        self.post_calls = []
        self.get_calls = []

    def post(self, url, json=None, timeout=None):
        self.post_calls.append((url, json, timeout))
        return FakeResponse(200, {"Enabled": True, "ShowHoursBack": 24})

    def get(self, url, params=None, timeout=None):
        self.get_calls.append((url, params, timeout))
        if self._get_exc is not None:
            raise self._get_exc
        return self._get_response


class FakeConfig:
    area = "Bærum"
    base_url = "https://example.test/PlogNorge"


FAKE_GROUP = {"Id": 80, "Name": "Bærum"}


def run_main(argv, session):
    """Run check_active_vehicles.main() with mocked setup + given session."""
    stdout = io.StringIO()
    with mock.patch.object(
        check_active_vehicles, "load_config", return_value=FakeConfig()
    ), mock.patch.object(
        check_active_vehicles, "fetch_status_session", return_value=session
    ), mock.patch.object(
        check_active_vehicles, "get_status_groups", return_value=[{"Id": 80, "Name": "Bærum"}]
    ), mock.patch.object(
        check_active_vehicles, "resolve_status_group", return_value=FAKE_GROUP
    ), mock.patch.object(
        sys, "argv", ["check_active_vehicles.py"] + argv
    ), contextlib.redirect_stdout(stdout):
        code = check_active_vehicles.main()
    return code, stdout.getvalue()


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
        ok, lines = summarize_active_vehicles(FakeResponse(403, text="Forbidden"))
        self.assertFalse(ok)
        self.assertIn("HTTP 403", "\n".join(lines))

    def test_non_json_is_not_ok(self):
        ok, lines = summarize_active_vehicles(
            FakeResponse(200, json_ok=False, text="not json")
        )
        self.assertFalse(ok)
        self.assertIn("Non-JSON", "\n".join(lines))


class MainGracefulFailureTests(unittest.TestCase):
    def test_403_exits_nonzero_with_clear_message(self):
        session = FakeSession(get_response=FakeResponse(403, text="Forbidden"))
        code, out = run_main([], session)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403", out)
        self.assertIn("ERROR: endpoint did not return 200", out)
        self.assertNotIn("Traceback", out)
        # The request used the configured timeout and passed the group id.
        self.assertEqual(session.get_calls[0][1], {"statusGroupId": 80})
        self.assertEqual(session.get_calls[0][2], 60.0)

    def test_timeout_exits_nonzero_with_clear_message(self):
        session = FakeSession(get_exc=requests.Timeout("read timed out"))
        code, out = run_main([], session)
        self.assertEqual(code, 1)
        self.assertIn("timed out", out)
        self.assertNotIn("Traceback", out)

    def test_connection_error_exits_nonzero(self):
        session = FakeSession(get_exc=requests.ConnectionError("connection reset"))
        code, out = run_main([], session)
        self.assertEqual(code, 1)
        self.assertIn("request failed", out)
        self.assertNotIn("Traceback", out)

    def test_slider_failure_does_not_block_the_check(self):
        session = FakeSession(get_response=FakeResponse(200, []))

        def post(*args, **kwargs):
            raise requests.Timeout("slider timed out")

        session.post = post
        code, out = run_main([], session)
        self.assertEqual(code, 0)
        self.assertIn("timed out", out)
        self.assertIn("count=0", out)

    def test_prepare_failure_exits_2_without_traceback(self):
        stdout = io.StringIO()
        with mock.patch.object(
            check_active_vehicles, "load_config", side_effect=RuntimeError("bad config")
        ), mock.patch.object(sys, "argv", ["check_active_vehicles.py"]), contextlib.redirect_stdout(
            stdout
        ):
            code = check_active_vehicles.main()
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", stdout.getvalue())


class FullBodyGateTests(unittest.TestCase):
    def test_full_flag_alone_does_not_log_raw_body(self):
        session = FakeSession(get_response=FakeResponse(200, [{"VehicleName": "PLOG-1"}]))
        with mock.patch.dict(os.environ, {RAW_BODY_ENV: ""}):
            code, out = run_main(["--full"], session)
        self.assertEqual(code, 0)
        self.assertNotIn("PLOG-1", out)
        self.assertIn("omitting the raw body", out)

    def test_full_body_logs_only_when_explicitly_allowed(self):
        session = FakeSession(get_response=FakeResponse(200, [{"VehicleName": "PLOG-1"}]))
        with mock.patch.dict(os.environ, {RAW_BODY_ENV: "1"}):
            code, out = run_main(["--full"], session)
        self.assertEqual(code, 0)
        self.assertIn("PLOG-1", out)
        self.assertIn("raw body logging enabled", out)

    def test_full_flag_without_flag_still_hides_body(self):
        session = FakeSession(get_response=FakeResponse(200, [{"VehicleName": "PLOG-1"}]))
        with mock.patch.dict(os.environ, {RAW_BODY_ENV: "1"}):
            code, out = run_main([], session)
        self.assertEqual(code, 0)
        self.assertNotIn("PLOG-1", out)


class RedactionTests(unittest.TestCase):
    def test_response_headers_are_not_logged(self):
        session = FakeSession(
            get_response=FakeResponse(
                200,
                [{"VehicleName": "PLOG-1"}],
                headers={
                    "Authorization": "Bearer SUPER-SECRET",
                    "RequestVerificationToken": "VERIFICATION-TOKEN-SECRET",
                    "Set-Cookie": "cookie=secret",
                },
            )
        )
        code, out = run_main([], session)
        self.assertEqual(code, 0)
        for secret in ("SUPER-SECRET", "VERIFICATION-TOKEN-SECRET", "cookie=secret"):
            self.assertNotIn(secret, out)


class WorkflowTests(unittest.TestCase):
    def test_workflow_does_not_enable_raw_body_and_continues_on_error(self):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/snow-plow-bot.yml"
        lines = workflow.read_text().splitlines()
        start = next(
            i for i, ln in enumerate(lines) if "Log PlogNorge live vehicle check" in ln
        )
        block = []
        for ln in lines[start:]:
            if block and ln.startswith("      - name:"):
                break
            block.append(ln)
        text = "\n".join(block)
        self.assertIn("continue-on-error: true", text)
        self.assertIn("run: python check_active_vehicles.py", text)
        self.assertNotIn("--full", text)


if __name__ == "__main__":
    unittest.main()