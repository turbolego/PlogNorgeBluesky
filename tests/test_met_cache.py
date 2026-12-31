"""Tests for the MET Locationforecast disk cache and conditional requests.

The cache layer must not change the forecast: a cached payload has to produce
the same hourly buckets and probability as a fresh response.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import requests

import prediction
import prediction_model as model
from config import load_config

UTC = timezone.utc
FIXTURE = Path(__file__).parent / "fixtures" / "yr_locationforecast_complete.json"


def _http_date(value: datetime) -> str:
    from email.utils import format_datetime

    return format_datetime(value.astimezone(UTC), usegmt=True)


class _FakeMET:
    """Tiny MET stand-in that can serve 200/304 conditionally or scripted codes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: list[tuple[str, dict[str, str]]] = []
        self._script: list[dict[str, Any]] = []
        self._served: dict[str, Any] | None = None
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/complete"

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                with outer._lock:
                    outer.requests.append((self.path, dict(self.headers)))
                    spec = outer._script.pop(0) if outer._script else None
                if spec is not None:
                    outer._send(self, spec)
                    return
                if outer._served is None:
                    outer._send(self, {"status": 503, "body": b"{}", "headers": {}})
                    return
                last_modified = outer._served["last_modified"]
                last_modified_header = _http_date(last_modified) if last_modified else None
                headers: dict[str, str] = {}
                if last_modified_header:
                    headers["Last-Modified"] = last_modified_header
                served_expires = outer._served["expires"]
                if served_expires is not None:
                    headers["Expires"] = _http_date(served_expires + timedelta(hours=1))
                if last_modified_header and self.headers.get("If-Modified-Since") == last_modified_header:
                    outer._send(self, {"status": 304, "body": b"", "headers": headers})
                else:
                    if served_expires is not None:
                        headers["Expires"] = _http_date(served_expires)
                    outer._send(
                        self,
                        {
                            "status": 200,
                            "body": json.dumps(outer._served["payload"]).encode(),
                            "headers": headers,
                        },
                    )

        return Handler

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, spec: dict[str, Any]) -> None:
        body = spec.get("body") or b""
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        handler.send_response(spec["status"])
        for key, value in spec.get("headers", {}).items():
            handler.send_header(key, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if body and spec["status"] != 304:
            handler.wfile.write(body)

    def serve(
        self,
        payload: dict[str, Any],
        *,
        expires: datetime | None = None,
        last_modified: datetime | None = None,
    ) -> None:
        with self._lock:
            self._served = {
                "payload": payload,
                "expires": expires,
                "last_modified": last_modified,
            }

    def script(self, responses: list[dict[str, Any]]) -> None:
        with self._lock:
            self._script.extend(responses)

    def set_expires(self, expires: datetime | None) -> None:
        """Change the Expires of the currently served response (304 tests)."""
        with self._lock:
            if self._served is None:
                raise RuntimeError("no response served to modify")
            self._served["expires"] = expires

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class METCacheTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = _FakeMET()
        self.addCleanup(self.server.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / "met_cache.json"
        self.session = requests.Session()
        self.session.trust_env = False
        self.addCleanup(self.session.close)
        self.sleeps: list[float] = []

    def fetch(self, now: datetime, **overrides: Any):
        kwargs = {
            "latitude": 59.9636663,
            "longitude": 10.4678833,
            "base_url": self.server.url,
            "cache_file": self.cache,
            "ttl_seconds": 1800,
            "session": self.session,
            "sleep": self.sleeps.append,
            "now": now,
        }
        kwargs.update(overrides)
        return prediction.fetch_forecast_cached(**kwargs)

    def _expire_cache(self, now: datetime) -> None:
        record = json.loads(self.cache.read_text(encoding="utf-8"))
        record["expires_at"] = _http_date(now - timedelta(seconds=1))
        self.cache.write_text(json.dumps(record), encoding="utf-8")

    def test_first_fetch_writes_metadata_and_uses_four_decimal_coordinates(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(minutes=20), last_modified=now
        )

        fetched, url = self.fetch(now)

        self.assertEqual(fetched, payload)
        self.assertEqual(url, f"{self.server.url}?lat=59.9637&lon=10.4679")
        self.assertEqual(len(self.server.requests), 1)
        path, headers = self.server.requests[0]
        self.assertEqual(headers["User-Agent"], prediction.MET_UA)
        self.assertNotIn("If-Modified-Since", headers)
        self.assertEqual(
            path, "/complete?lat=59.9637&lon=10.4679"
        )

        record = json.loads(self.cache.read_text(encoding="utf-8"))
        for key in ("request_url", "fetched_at", "expires_at", "last_modified", "payload"):
            self.assertIn(key, record)
        self.assertEqual(record["request_url"], url)
        self.assertEqual(record["payload"], payload)
        self.assertEqual(record["fetched_at"], _http_date(now))
        self.assertEqual(record["last_modified"], _http_date(now))
        self.assertEqual(record["expires_at"], _http_date(now + timedelta(minutes=20)))

        # Same rounded coordinates, written explicitly, hit the same entry.
        again, rounded_url = self.fetch(
            now + timedelta(minutes=1),
            latitude=59.9637,
            longitude=10.4679,
        )
        self.assertEqual(again, payload)
        self.assertEqual(rounded_url, url)
        self.assertEqual(len(self.server.requests), 1)

    def test_cache_hit_before_expires_does_not_call_met(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(minutes=30), last_modified=now
        )

        _, first_url = self.fetch(now)
        cached, second_url = self.fetch(now + timedelta(minutes=10))

        self.assertEqual(cached, payload)
        self.assertEqual(second_url, first_url)
        self.assertEqual(len(self.server.requests), 1)

    def test_304_reuses_payload_and_refreshes_metadata(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(hours=1), last_modified=now
        )

        first, url = self.fetch(now)
        self._expire_cache(now + timedelta(minutes=1))
        second, second_url = self.fetch(now + timedelta(minutes=1))

        self.assertEqual(first, payload)
        self.assertEqual(second, payload)
        self.assertEqual(second_url, url)
        self.assertEqual(len(self.server.requests), 2)
        _, headers = self.server.requests[1]
        self.assertEqual(headers["If-Modified-Since"], _http_date(now))

        record = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(record["fetched_at"], _http_date(now + timedelta(minutes=1)))
        # The 304 carried a fresh Expires one hour past the served time; it is
        # used verbatim instead of being capped at the 30 minute TTL.
        self.assertEqual(record["expires_at"], _http_date(now + timedelta(hours=2)))
        self.assertEqual(record["payload"], payload)

    def test_expires_shortens_cache_ttl(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(seconds=30), last_modified=now
        )

        self.fetch(now, ttl_seconds=3600)
        self._expire_cache(now + timedelta(seconds=60))
        self.fetch(now + timedelta(seconds=60), ttl_seconds=3600)

        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(
            self.server.requests[1][1]["If-Modified-Since"], _http_date(now)
        )

    def test_ttl_applies_when_expires_missing(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(payload, expires=None, last_modified=now)

        self.fetch(now, ttl_seconds=10)
        record = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(record["expires_at"], _http_date(now + timedelta(seconds=10)))

        # TTL elapsed and there is still no Expires: revalidate.
        self.fetch(now + timedelta(seconds=20), ttl_seconds=10)

        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(
            self.server.requests[1][1]["If-Modified-Since"], _http_date(now)
        )

    def test_expires_beyond_ttl_is_honoured(self):
        """Regression: a long Expires must not be capped at cache_ttl_seconds.

        With min(Expires, TTL) the cache expired after 10 s even though MET
        said it was good for two hours, forcing a revalidation long before
        the response was allowed to expire.
        """
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(hours=2), last_modified=now
        )

        self.fetch(now, ttl_seconds=10)
        # One hour later: far past the 10 s TTL, still inside MET's Expires.
        cached, url = self.fetch(now + timedelta(hours=1), ttl_seconds=10)

        self.assertEqual(cached, payload)
        self.assertEqual(url, f"{self.server.url}?lat=59.9637&lon=10.4679")
        self.assertEqual(len(self.server.requests), 1)

    def test_expires_is_written_verbatim_not_capped(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(hours=2), last_modified=now
        )

        self.fetch(now, ttl_seconds=10)

        record = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(record["expires_at"], _http_date(now + timedelta(hours=2)))

    def test_304_without_expires_does_not_extend_expiry(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(hours=2), last_modified=now
        )

        self.fetch(now, ttl_seconds=10)
        # A 304 without Expires must not reset the deadline to now + TTL.
        self.server.set_expires(None)
        second, _ = self.fetch(now + timedelta(hours=3), ttl_seconds=10)

        self.assertEqual(second, payload)
        self.assertEqual(len(self.server.requests), 2)
        record = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(record["fetched_at"], _http_date(now + timedelta(hours=3)))
        self.assertEqual(record["expires_at"], _http_date(now + timedelta(hours=2)))

    def test_refetch_without_last_modified_sends_no_conditional(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(hours=1), last_modified=None
        )

        self.fetch(now)
        self._expire_cache(now + timedelta(minutes=1))
        self.fetch(now + timedelta(minutes=1))

        self.assertEqual(len(self.server.requests), 2)
        self.assertNotIn("If-Modified-Since", self.server.requests[1][1])
        record = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertIsNone(record["last_modified"])

    def test_429_retries_after_retry_after_then_succeeds(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.script(
            [
                {
                    "status": 429,
                    "body": b"{}",
                    "headers": {"Retry-After": "1"},
                },
                {
                    "status": 200,
                    "body": payload,
                    "headers": {
                        "Expires": _http_date(now + timedelta(minutes=30)),
                        "Last-Modified": _http_date(now),
                    },
                },
            ]
        )

        fetched, url = self.fetch(now)

        self.assertEqual(fetched, payload)
        self.assertEqual(url, f"{self.server.url}?lat=59.9637&lon=10.4679")
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(self.sleeps, [1])
        record = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(record["payload"], payload)

    def test_429_exhausted_raises_without_hammering(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        self.server.script(
            [{"status": 429, "body": b"{}", "headers": {}} for _ in range(3)]
        )

        with self.assertRaises(RuntimeError) as ctx:
            self.fetch(now)

        self.assertIn("429", str(ctx.exception))
        self.assertEqual(len(self.server.requests), 3)
        self.assertEqual(self.sleeps, [2, 4])

    def test_403_fails_immediately(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        self.server.script([{"status": 403, "body": b"{}", "headers": {}}])

        with self.assertRaises(RuntimeError) as ctx:
            self.fetch(now)

        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.sleeps, [])

    def test_203_is_used_with_warning(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.script(
            [
                {
                    "status": 203,
                    "body": payload,
                    "headers": {
                        "Expires": _http_date(now + timedelta(minutes=30)),
                        "Last-Modified": _http_date(now),
                    },
                }
            ]
        )

        fetched, url = self.fetch(now)

        self.assertEqual(fetched, payload)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(json.loads(self.cache.read_text())["payload"], payload)

    def test_cache_write_failure_does_not_break_fetch(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(minutes=30), last_modified=now
        )
        blocker = Path(self._tmp.name) / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")

        fetched, url = self.fetch(now, cache_file=blocker / "met.json")

        self.assertEqual(fetched, payload)
        self.assertEqual(url, f"{self.server.url}?lat=59.9637&lon=10.4679")
        self.assertEqual(len(self.server.requests), 1)

    def test_corrupt_cache_is_ignored(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
        payload = {"properties": {"timeseries": []}}
        self.server.serve(
            payload, expires=now + timedelta(minutes=30), last_modified=now
        )
        self.cache.write_text("{not json", encoding="utf-8")

        fetched, url = self.fetch(now)

        self.assertEqual(fetched, payload)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(json.loads(self.cache.read_text())["payload"], payload)


class RealMETFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = _FakeMET()
        self.addCleanup(self.server.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / "met_cache.json"
        self.session = requests.Session()
        self.session.trust_env = False
        self.addCleanup(self.session.close)
        self.sleeps: list[float] = []

    def fetch(self, now: datetime, **overrides: Any):
        kwargs = {
            "latitude": 59.9636663,
            "longitude": 10.4678833,
            "base_url": self.server.url,
            "cache_file": self.cache,
            "ttl_seconds": 1800,
            "session": self.session,
            "sleep": self.sleeps.append,
            "now": now,
        }
        kwargs.update(overrides)
        return prediction.fetch_forecast_cached(**kwargs)

    def test_long_expires_is_not_capped_by_ttl(self):
        """Regression on a real MET response: a 2 h Expires outlives a 10 s TTL."""
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertGreater(len(payload["properties"]["timeseries"]), 24)
        now = datetime(2026, 12, 31, 15, 0, tzinfo=UTC)
        self.server.serve(
            payload, expires=now + timedelta(hours=2), last_modified=now
        )

        self.fetch(now, ttl_seconds=10)
        cached, url = self.fetch(now + timedelta(hours=1), ttl_seconds=10)

        self.assertEqual(cached, payload)
        self.assertEqual(url, f"{self.server.url}?lat=59.9637&lon=10.4679")
        self.assertEqual(len(self.server.requests), 1)

    def test_cached_payload_matches_fresh_response_and_probability(self):
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertGreater(len(payload["properties"]["timeseries"]), 24)
        now = datetime(2026, 12, 31, 15, 0, tzinfo=UTC)
        self.server.serve(
            payload, expires=now + timedelta(hours=1), last_modified=now
        )

        fresh_url = f"{self.server.url}?lat=59.9637&lon=10.4679"
        with requests.get(
            fresh_url,
            headers={"User-Agent": prediction.MET_UA, "Accept": "application/json"},
            timeout=10,
        ) as response:
            self.assertEqual(response.status_code, 200)
            fresh = response.json()

        cached, url = self.fetch(now)
        self.assertEqual(url, fresh_url)
        self.assertEqual(cached, fresh)

        snapshots = [
            {
                "timestamp": "2026-12-30T00:00:00Z",
                "last_visit": {"1": "2026-12-30T00:00:00Z"},
                "colors": {"1": "#ff0000"},
            },
            {
                "timestamp": "2026-12-31T00:00:00Z",
                "last_visit": {"1": "2026-12-31T00:00:00Z"},
                "colors": {"1": "#33ff00"},
            },
        ]
        hours_fresh = model.forecast_hours(fresh["properties"]["timeseries"], now, 12)
        hours_cached = model.forecast_hours(cached["properties"]["timeseries"], now, 12)
        self.assertEqual(hours_fresh, hours_cached)
        self.assertEqual(len(hours_fresh), 12)
        self.assertFalse(any(hour["unknown"] for hour in hours_fresh))

        result_fresh = model.predict(
            snapshots, hours_fresh, now, hours_since_last_plow=12.0
        )
        result_cached = model.predict(
            snapshots, hours_cached, now, hours_since_last_plow=12.0
        )
        self.assertEqual(
            result_fresh["probability_12h"], result_cached["probability_12h"]
        )
        self.assertGreater(result_fresh["probability_12h"], 0.0)


class ConfigCacheTests(unittest.TestCase):
    def _write_config(self, body: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.toml"
        path.write_text(body, encoding="utf-8")
        return path

    def test_defaults_when_no_weather_section(self):
        path = self._write_config(
            "[location]\nname = \"Test\"\nlatitude = 59.9636663\nlongitude = 10.4678833\n"
            "[plognorge]\narea = \"baerum\"\n"
        )
        cfg = load_config(path)
        self.assertEqual(cfg.met_cache_file, ".cache/met_forecast.json")
        self.assertEqual(cfg.met_cache_ttl_seconds, 1800)

    def test_reads_weather_cache_settings(self):
        path = self._write_config(
            "[location]\nname = \"Test\"\nlatitude = 59.9636663\nlongitude = 10.4678833\n"
            "[plognorge]\narea = \"baerum\"\n"
            "[weather]\ncache_file = \"tmp/met.json\"\ncache_ttl_seconds = 600\n"
        )
        cfg = load_config(path)
        self.assertEqual(cfg.met_cache_file, "tmp/met.json")
        self.assertEqual(cfg.met_cache_ttl_seconds, 600)

    def test_rejects_non_positive_cache_ttl(self):
        path = self._write_config(
            "[location]\nname = \"Test\"\nlatitude = 59.9636663\nlongitude = 10.4678833\n"
            "[plognorge]\narea = \"baerum\"\n"
            "[weather]\ncache_ttl_seconds = 0\n"
        )
        with self.assertRaises(ValueError):
            load_config(path)