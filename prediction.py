#!/usr/bin/env python3
"""Build the 12-hour snowplow prediction page and append today's snapshot.

Data sources
------------
* PlogNorge (Mobiwin/BM System) for the current segment statuses/last visits.
* MET Norway Locationforecast 2.0 (the data service behind yr.no) for the forecast.

Outputs
-------
* ``prediction.html`` - self-contained page for GitHub Pages.
* ``data/prediction.json`` - machine-readable prediction.
* ``data/plow_history.json`` - appended with the current observation.

The workflow runs every 12 hours. On any data/parse failure it exits non-zero
without overwriting the existing page, so the last good page stays online.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import requests

import plowbot
from config import load_config
from prediction_model import (
    derive_events,
    forecast_hours,
    iso_z,
    parse_iso,
    predict,
)
from prediction_render import render_html
from validation import (
    FORECAST_LOG,
    PREDICTIONS_LOG,
    VISITS_LOG,
    append_jsonl,
    combined_history,
    compute_scores,
    read_jsonl,
    write_scores,
)

REPO = Path(__file__).resolve().parent
HISTORY = REPO / "data" / "plow_history.json"
PAGE = REPO / "prediction.html"
PREDICTION_JSON = REPO / "data" / "prediction.json"
MET_UA = "PlogNorgeBluesky/1.1 (+https://github.com/turbolego/PlogNorgeBluesky)"
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/complete"


DEFAULT_MET_CACHE_FILE = ".cache/met_forecast.json"
DEFAULT_MET_TTL_SECONDS = 1800
MET_MAX_ATTEMPTS = 3


def _met_url(base_url: str, latitude: float, longitude: float) -> str:
    """Build the request URL with coordinates rounded to at most 4 decimals."""
    return f"{base_url}?lat={latitude:.4f}&lon={longitude:.4f}"


def _http_date(value: datetime) -> str:
    return format_datetime(value.astimezone(timezone.utc), usegmt=True)


def _parse_http_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _retry_after(response: requests.Response, now: datetime) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    retry_at = _parse_http_date(value)
    if retry_at is None:
        return None
    return max(0.0, (retry_at - now).total_seconds())


def _resolve_cache_path(cache_file: str | Path) -> Path:
    path = Path(cache_file).expanduser()
    return path if path.is_absolute() else REPO / path


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("payload"), dict):
        return None
    return data


def _write_cache(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(temporary, path)


def _safe_write_cache(path: Path, record: dict[str, Any]) -> None:
    try:
        _write_cache(path, record)
    except OSError as exc:
        logging.warning("MET forecast cache write failed (%s): %s", path, exc)


def _cache_expiry(
    record: dict[str, Any], ttl_seconds: float
) -> datetime | None:
    """Freshness deadline for a cached record.

    MET's ``Expires`` is authoritative: when the response carried one, that is
    the deadline.  ``ttl_seconds`` is only a fallback for responses without an
    ``Expires`` header.  Never take the earlier of the two, or a long Expires
    would be capped at the TTL and the cache would revalidate before MET
    allowed it.
    """
    stored_expires = _parse_http_date(record.get("expires_at"))
    if stored_expires is not None:
        return stored_expires
    fetched = _parse_http_date(record.get("fetched_at"))
    if fetched is None:
        return None
    return fetched + timedelta(seconds=float(ttl_seconds))


def _request_forecast(
    url: str,
    *,
    session: requests.Session,
    sleep: Callable[[float], None],
    now: datetime,
    if_modified_since: str | None = None,
) -> requests.Response:
    """GET the forecast, backing off on 429/5xx and honoring Retry-After."""
    headers = {"User-Agent": MET_UA, "Accept": "application/json"}
    if if_modified_since:
        headers["If-Modified-Since"] = if_modified_since
    last_error = "unknown error"
    for attempt in range(MET_MAX_ATTEMPTS):
        try:
            response = session.get(url, headers=headers, timeout=30)
        except requests.RequestException as exc:
            last_error = str(exc)
        else:
            status = response.status_code
            if status in (200, 203, 304):
                return response
            if status == 429 or 500 <= status < 600:
                last_error = f"HTTP {status}"
                retry_after = _retry_after(response, now)
                if attempt < MET_MAX_ATTEMPTS - 1:
                    sleep(retry_after if retry_after is not None else 2 * (attempt + 1))
                continue
            raise RuntimeError(f"MET forecast request failed: HTTP {status}")
        if attempt < MET_MAX_ATTEMPTS - 1:
            sleep(2 * (attempt + 1))
    raise RuntimeError(f"MET forecast request failed: {last_error}")


def fetch_forecast_cached(
    latitude: float,
    longitude: float,
    *,
    cache_file: str | Path = DEFAULT_MET_CACHE_FILE,
    ttl_seconds: float = DEFAULT_MET_TTL_SECONDS,
    base_url: str = MET_URL,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> tuple[dict[str, Any], str]:
    """Fetch the MET complete forecast, reusing a local disk cache.

    The cache record stores ``request_url``, ``fetched_at``, ``expires_at``,
    ``last_modified`` and ``payload``.  ``expires_at`` is MET's ``Expires`` when
    the response carried one and ``fetched_at + ttl`` otherwise; the TTL never
    caps ``Expires``.  When expired, the stored ``Last-Modified`` is sent as
    If-Modified-Since; a 304 reuses the cached body and refreshes the metadata.
    """
    now = now or datetime.now(timezone.utc)
    url = _met_url(base_url, latitude, longitude)
    path = _resolve_cache_path(cache_file)
    record = _read_cache(path)
    if_modified_since = None
    if record is not None and record.get("request_url") == url:
        expiry = _cache_expiry(record, ttl_seconds)
        if expiry is not None and now < expiry:
            logging.info(
                "MET forecast: cache hit (fresh until %s)", record.get("expires_at")
            )
            return record["payload"], url
        if_modified_since = record.get("last_modified")

    session = session or requests.Session()
    response = _request_forecast(
        url,
        session=session,
        sleep=sleep,
        now=now,
        if_modified_since=if_modified_since,
    )
    if response.status_code == 304:
        if record is None:
            raise RuntimeError("MET returned 304 Not Modified without a cached response")
        payload = record["payload"]
        last_modified = response.headers.get("Last-Modified") or record.get(
            "last_modified"
        )
        expires = _parse_http_date(response.headers.get("Expires"))
        if expires is None:
            # A 304 without Expires keeps the deadline from the 200 that
            # populated the cache; it neither caps nor extends it.
            expires = _parse_http_date(record.get("expires_at"))
        fetched = now
        if expires is None:
            expires = fetched + timedelta(seconds=float(ttl_seconds))
        _safe_write_cache(
            path,
            {
                "request_url": url,
                "fetched_at": _http_date(fetched),
                "expires_at": _http_date(expires),
                "last_modified": last_modified,
                "payload": payload,
            },
        )
        logging.info("MET forecast: 304 Not Modified; reused cached payload")
        return payload, url

    if response.status_code == 203:
        logging.warning("MET returned 203 Non-Authoritative Information; using response")
    payload = response.json()
    fetched = now
    header_expires = _parse_http_date(response.headers.get("Expires"))
    # Expires is authoritative; the TTL is only a fallback when it is missing.
    expiry = (
        header_expires
        if header_expires is not None
        else fetched + timedelta(seconds=float(ttl_seconds))
    )
    _safe_write_cache(
        path,
        {
            "request_url": url,
            "fetched_at": _http_date(fetched),
            "expires_at": _http_date(expiry),
            "last_modified": response.headers.get("Last-Modified"),
            "payload": payload,
        },
    )
    return payload, url


def fetch_forecast(
    latitude: float, longitude: float, **kwargs: Any
) -> tuple[dict[str, Any], str]:
    """Fetch the MET forecast, using the on-disk cache by default."""
    return fetch_forecast_cached(latitude, longitude, **kwargs)


def load_history() -> dict[str, Any]:
    if not HISTORY.exists():
        logging.warning("History file %s not found; starting empty", HISTORY)
        return {"schema": 1, "snapshots": [], "events": [], "backfill": {}}
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("history root is not an object")
        data.setdefault("snapshots", [])
        data.setdefault("events", [])
        return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"Cannot read {HISTORY}: {exc}") from exc


def _last_visit_utc(cfg, raw: str | None) -> str | None:
    if not raw:
        return None
    visited = plowbot.parse_visit_time(cfg, raw)
    return iso_z(visited.astimezone(timezone.utc)) if visited else None


def current_snapshot(cfg, near: list[dict], now: datetime | None = None) -> dict[str, Any]:
    """Build a history snapshot from the live PlogNorge segments."""
    now = now or datetime.now(timezone.utc)
    last_visit: dict[str, str] = {}
    colors: dict[str, str] = {}
    for segment in near:
        ident = str(segment["id"])
        visited = _last_visit_utc(cfg, segment.get("last_visit_raw"))
        if visited is not None:
            last_visit[ident] = visited
        if segment.get("color"):
            colors[ident] = str(segment["color"])
    return {
        "timestamp": iso_z(now),
        "source": "plognorge-api",
        "last_visit": last_visit,
        "colors": colors,
    }


def visit_log_entry(cfg, near: list[dict], now: datetime) -> dict[str, Any]:
    """Build the live snapshot for data/visits.jsonl in the bot/predictor log format."""
    return {
        "timestamp": iso_z(now),
        "source": "prediction",
        "group_id": cfg.status_group_id,
        "segments": {
            str(segment["id"]): {
                "last_visit": _last_visit_utc(cfg, segment.get("last_visit_raw")),
                "color": segment.get("color"),
                "distance_m": segment.get("distance_m"),
            }
            for segment in near
        },
    }


def append_snapshot(history: dict[str, Any], snapshot: dict[str, str], now: datetime) -> bool:
    """Append or replace the latest snapshot in an in-memory history; return True if changed.

    Used by tests/backfills; the scheduled prediction writes observations to
    data/visits.jsonl instead of rewriting data/plow_history.json.
    """
    snapshots = history.setdefault("snapshots", [])
    if snapshots:
        last = parse_iso(snapshots[-1]["timestamp"])
        if (now - last).total_seconds() < 3600:
            if snapshots[-1] == snapshot:
                return False
            snapshots[-1] = snapshot
        else:
            snapshots.append(snapshot)
    else:
        snapshots.append(snapshot)
    history["snapshots"] = sorted(snapshots, key=lambda item: item["timestamp"])
    history["events"] = derive_events(history["snapshots"])
    history["updated_at"] = iso_z(now)
    backfill = history.setdefault("backfill", {})
    backfill["snapshot_count"] = len(history["snapshots"])
    backfill["event_count"] = len(history["events"])
    return True


def build_payload(
    cfg,
    *,
    now: datetime,
    history: dict[str, Any],
    met_url: str,
    near: list[dict],
    hours: list[dict[str, Any]],
    prediction: dict[str, Any],
) -> dict[str, Any]:
    last_visits = {
        str(segment["id"]): plowbot.parse_visit_time(cfg, value).astimezone(timezone.utc)
        for segment in near
        if (value := segment.get("last_visit_raw"))
        and (visited := plowbot.parse_visit_time(cfg, value))
    }
    last_plow = max(last_visits.values()) if last_visits else None
    oldest_plow = min(last_visits.values()) if last_visits else None
    age_hours = (now - last_plow).total_seconds() / 3600 if last_plow else None

    colors = {
        str(segment["id"]): str(segment.get("color") or "#ff0000")
        for segment in near
    }
    color_counts: dict[str, int] = {}
    for color in colors.values():
        color_counts[color] = color_counts.get(color, 0) + 1

    segments = []
    for segment in near:
        visited = None
        raw = segment.get("last_visit_raw")
        if raw:
            parsed = plowbot.parse_visit_time(cfg, raw)
            if parsed is not None:
                visited = iso_z(parsed.astimezone(timezone.utc))
        segments.append(
            {
                "id": str(segment["id"]),
                "color": str(segment.get("color") or "#ff0000"),
                "last_visit": visited,
                "distance_m": segment.get("distance_m"),
            }
        )

    return {
        "generated_at": iso_z(now),
        "window": {
            "start": iso_z(now),
            "end": iso_z(now + timedelta(hours=12)),
            "hours": 12,
        },
        "location": {
            "name": cfg.name,
            "latitude": cfg.latitude,
            "longitude": cfg.longitude,
            "timezone": cfg.timezone,
            "status_group_id": cfg.status_group_id,
            "radius_m": cfg.radius_m,
        },
        "current": {
            "count": len(near),
            "last_plow": iso_z(last_plow) if last_plow else None,
            "oldest_plow": iso_z(oldest_plow) if oldest_plow else None,
            "hours_since_last_plow": age_hours,
            "color_counts": color_counts,
            "segments": segments,
            "map_url": cfg.map_url(cfg.status_group_id),
        },
        "forecast": {
            "source": "MET Norway Locationforecast 2.0 (yr.no data)",
            "url": met_url,
            "license": "CC BY 4.0",
            "fetched_at": iso_z(now),
            "hours": hours,
        },
        "history": {
            "snapshots": len(history.get("snapshots") or []),
            "backfill": history.get("backfill") or {},
        },
        "prediction": prediction,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument("--config", help="Path to config.toml (default: config.toml)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not write the page/history; print the prediction summary",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError, KeyError) as exc:
        logging.error("Invalid configuration: %s", exc)
        return 2

    now = datetime.now(timezone.utc)
    try:
        history = load_history()
        visit_entries = read_jsonl(VISITS_LOG)
        combined = combined_history(history, visit_entries)
        group, all_segments = plowbot.get_plognorge_data(cfg)
        near = plowbot.segments_near_target(cfg, all_segments)
        if not near:
            raise RuntimeError("no PlogNorge segments within the configured radius")
        snapshot = current_snapshot(cfg, near, now)
        if not args.dry_run:
            append_jsonl(VISITS_LOG, visit_log_entry(cfg, near, now))
            visit_entries = read_jsonl(VISITS_LOG)
            combined = combined_history(history, visit_entries)
        forecast_payload, met_url = fetch_forecast_cached(
            cfg.latitude,
            cfg.longitude,
            cache_file=cfg.met_cache_file,
            ttl_seconds=cfg.met_cache_ttl_seconds,
        )
        hours = forecast_hours(
            forecast_payload["properties"]["timeseries"], now, 12
        )
        last_plow = max(
            parse_iso(value) for value in snapshot["last_visit"].values()
        ) if snapshot["last_visit"] else None
        age_hours = (now - last_plow).total_seconds() / 3600 if last_plow else None
        weather_history = read_jsonl(FORECAST_LOG)
        snow_since = (
            sum(
                float(hour.get("snow_mm_h") or 0.0)
                for hour in hours
                if hour.get("snow_mm_h") is not None
                and last_plow is not None
                and parse_iso(hour["time"]) > last_plow
            )
            if last_plow is not None
            else None
        )
        prediction = predict(
            combined,
            hours,
            now,
            hours_since_last_plow=age_hours,
            weather_history_entries=weather_history,
            snow_since_last_plow_mm=snow_since,
        )
        window_start = iso_z(now)
        window_end = (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z")
        forecast_entry = {
            "generated_at": iso_z(now),
            "hours": [
                {
                    "time": hour["time"],
                    "score": hour.get("score"),
                    "weight": hour.get("weight", 1.0),
                    "unknown": bool(hour.get("unknown")),
                }
                for hour in hours
            ],
        }
        prediction_entry = {
            "generated_at": iso_z(now),
            "window_start": window_start,
            "window_end": window_end,
            "probability_12h": prediction["probability_12h"],
            "base_rate": prediction["base_rate"]["probability_12h"],
            "weather_normalization": prediction.get("weather_normalization"),
            "data_completeness": prediction["data_completeness"],
            "model": "weather-v1",
        }
        if args.dry_run:
            scores = compute_scores(
                read_jsonl(PREDICTIONS_LOG) + [prediction_entry],
                read_jsonl(VISITS_LOG) + [visit_log_entry(cfg, near, now)],
            )
            payload = build_payload(
                cfg,
                now=now,
                history={"snapshots": combined, "backfill": history.get("backfill", {})},
                met_url=met_url,
                near=near,
                hours=hours,
                prediction=prediction,
            )
            payload["data_source"] = {
                "base_url": cfg.base_url,
                "fetched_at": iso_z(now),
                "last_visit": iso_z(last_plow) if last_plow else None,
                "last_visit_age_hours": round(age_hours, 2) if age_hours is not None else None,
                "visits_returned": len(all_segments),
            }
            payload["validation"] = scores
            print("Dry run: prediction rendered in memory; files not written")
            print(
                json.dumps(
                    {
                        "probability_12h": prediction["probability_12h"],
                        "base_rate": prediction["base_rate"],
                        "max_score": prediction["max_score"],
                        "data_completeness": prediction["data_completeness"],
                        "weather_normalization": prediction.get("weather_normalization"),
                        "validation_status": scores["status"],
                        "history_snapshot": snapshot["timestamp"],
                    },
                    indent=2,
                )
            )
            return 0
        append_jsonl(FORECAST_LOG, forecast_entry)
        append_jsonl(PREDICTIONS_LOG, prediction_entry)
        scores = compute_scores(read_jsonl(PREDICTIONS_LOG), read_jsonl(VISITS_LOG))
        write_scores(scores)
        payload = build_payload(
            cfg,
            now=now,
            history={"snapshots": combined, "backfill": history.get("backfill", {})},
            met_url=met_url,
            near=near,
            hours=hours,
            prediction=prediction,
        )
        payload["data_source"] = {
            "base_url": cfg.base_url,
            "fetched_at": iso_z(now),
            "last_visit": iso_z(last_plow) if last_plow else None,
            "last_visit_age_hours": round(age_hours, 2) if age_hours is not None else None,
            "visits_returned": len(all_segments),
        }
        payload["validation"] = scores
        if isinstance(payload.get("history"), dict):
            payload["history"]["source"] = "git backfill + visits log"
            payload["history"]["visits_log_snapshots"] = len(visit_entries)
        html_page = render_html(payload)
        PREDICTION_JSON.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        PAGE.write_text(html_page, encoding="utf-8")
        logging.info(
            "Wrote %s and %s (P(1+ plow/12h)=%.2f%%, base=%.2f%%, validation=%s)",
            PAGE.relative_to(REPO),
            PREDICTION_JSON.relative_to(REPO),
            prediction["probability_12h"] * 100,
            prediction["base_rate"]["probability_12h"] * 100,
            scores["status"],
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - fail the workflow without overwriting the page
        logging.error("Prediction failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())