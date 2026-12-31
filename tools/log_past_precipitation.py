#!/usr/bin/env python3
"""Append past precipitation/snow observations from Open-Meteo.

Recent hours come from the Open-Meteo forecast API (with past_days), which
covers recent hours and the current forecast. Older hours come from the
Historical Weather API, which has a few-day lag and is used for backfill.

Both endpoints return numerical weather model data, not station measurements.
All times are converted to and stored as UTC.

Open-Meteo's free tier is non-commercial and requires attribution to
Open-Meteo.com (CC BY 4.0). No API key is needed.
data/precipitation_log.jsonl is merge=union and the workflow rebases.
"""

from __future__ import annotations

import json
import math
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config.toml"
LOG = REPO / "data" / "precipitation_log.jsonl"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
ATTRIBUTION = "Open-Meteo.com (CC BY 4.0); free tier is non-commercial"
DEFAULT_VARIABLES = ("precipitation", "snowfall", "snow_depth")
DEFAULT_RECENT_HOURS = 72
DEFAULT_BACKFILL_DAYS = 10
DEFAULT_TIMEZONE = "UTC"
UTC_ALIASES = {"UTC", "GMT", "ETC/UTC", "UNIVERSAL", "Z"}


def _load_config() -> dict[str, Any]:
    with CONFIG.open("rb") as handle:
        return tomllib.load(handle)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_utc(
    value: str,
    timezone_name: str = DEFAULT_TIMEZONE,
    utc_offset_seconds: int = 0,
) -> str:
    """Return an ISO-8601 UTC timestamp with a Z suffix.

    Open-Meteo returns naive labels in the requested timezone. When the caller
    asked for UTC (or the payload carries a zero offset) those labels are UTC;
    otherwise the payload's timezone/offset localizes them before conversion.
    """
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        if utc_offset_seconds:
            parsed = parsed.replace(
                tzinfo=timezone(timedelta(seconds=int(utc_offset_seconds)))
            )
        elif str(timezone_name).upper() in UTC_ALIASES:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            try:
                parsed = parsed.replace(tzinfo=ZoneInfo(str(timezone_name)))
            except ZoneInfoNotFoundError as error:
                raise ValueError(f"unknown timezone {timezone_name!r}") from error
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _read_log() -> list[dict[str, Any]]:
    if not LOG.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line in LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _hour_key(entry: Mapping[str, Any]) -> str | None:
    """Canonical UTC hour key, so a local label and its UTC twin collide."""
    time = entry.get("time")
    if not time:
        return None
    try:
        return _canonical_utc(
            str(time),
            str(entry.get("timezone") or DEFAULT_TIMEZONE),
            int(entry.get("utc_offset_seconds") or 0),
        )
    except (TypeError, ValueError):
        return str(time)


def _fetched_at(entry: Mapping[str, Any]) -> datetime | None:
    value = entry.get("fetched_at")
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_payload(
    payload: Mapping[str, Any],
    source: str,
    variables: Iterable[str] = DEFAULT_VARIABLES,
) -> list[dict[str, Any]]:
    """Convert an Open-Meteo hourly payload into UTC model-data records."""
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    variables = list(variables)
    timezone_name = payload.get("timezone") or DEFAULT_TIMEZONE
    utc_offset_seconds = int(payload.get("utc_offset_seconds") or 0)
    entries: list[dict[str, Any]] = []
    for index, timestamp in enumerate(times):
        entry: dict[str, Any] = {
            "source": source,
            "data_type": "model",
            "time": _canonical_utc(timestamp, timezone_name, utc_offset_seconds),
            "fetched_at": _iso_now(),
            "attribution": ATTRIBUTION,
        }
        for variable in variables:
            values = hourly.get(variable) or []
            if index < len(values) and values[index] is not None:
                entry[variable] = values[index]
        if any(variable in entry for variable in variables):
            entries.append(entry)
    return entries


def _parse_forecast(
    payload: Mapping[str, Any],
    variables: Iterable[str] = DEFAULT_VARIABLES,
) -> list[dict[str, Any]]:
    return _parse_payload(payload, "open-meteo-forecast", variables)


def _parse_archive(
    payload: Mapping[str, Any],
    variables: Iterable[str] = DEFAULT_VARIABLES,
) -> list[dict[str, Any]]:
    return _parse_payload(payload, "open-meteo-archive", variables)


def append_entries(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Upsert records by UTC hour; a newer fetch replaces an older one.

    Returns the records written (new or replaced). The file is rewritten with
    one record per hour, sorted by time, so a re-run cannot duplicate an hour.
    """
    by_hour: dict[str, dict[str, Any]] = {}
    for entry in _read_log():
        key = _hour_key(entry)
        if key is not None:
            by_hour[key] = dict(entry)
    changed_keys: set[str] = set()
    for entry in entries:
        record = dict(entry)
        key = _hour_key(record)
        if key is None:
            continue
        record["time"] = key
        existing = by_hour.get(key)
        if existing is not None:
            old_fetched = _fetched_at(existing)
            new_fetched = _fetched_at(record)
            if (
                old_fetched is not None
                and new_fetched is not None
                and new_fetched <= old_fetched
            ):
                continue
        by_hour[key] = record
        changed_keys.add(key)
    if not changed_keys:
        return []
    ordered = sorted(
        by_hour.values(),
        key=lambda item: (_hour_key(item) or "", str(item.get("fetched_at") or "")),
    )
    LOG.parent.mkdir(parents=True, exist_ok=True)
    temporary = LOG.with_suffix(LOG.suffix + ".tmp")
    temporary.write_text(
        "".join(
            json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
            for record in ordered
        ),
        encoding="utf-8",
    )
    temporary.replace(LOG)
    return [by_hour[key] for key in sorted(changed_keys)]


def _plan_windows(
    now: datetime,
    recent_hours: int,
    backfill_days: int,
) -> tuple[int, str, str]:
    """Return (forecast past_days, archive start_date, archive end_date)."""
    recent_days = max(1, math.ceil(max(0, recent_hours) / 24))
    forecast_start = (now - timedelta(days=recent_days)).date()
    archive_end = forecast_start - timedelta(days=1)
    archive_start = archive_end - timedelta(days=max(0, backfill_days) - 1)
    return recent_days, archive_start.isoformat(), archive_end.isoformat()


def _fetch_forecast(
    location: Mapping[str, Any],
    variables: Iterable[str],
    past_days: int,
    timezone: str,
):
    params = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "hourly": ",".join(variables),
        "past_days": past_days,
        "forecast_days": 1,
        "timezone": timezone,
    }
    return requests.get(FORECAST_URL, params=params, timeout=30)


def _fetch_archive(
    location: Mapping[str, Any],
    variables: Iterable[str],
    start_date: str,
    end_date: str,
    timezone: str,
):
    params = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "start_date": start_date,
        "end_date": end_date,
        "hourly": ",".join(variables),
        "timezone": timezone,
    }
    return requests.get(ARCHIVE_URL, params=params, timeout=30)


def _int_config(section: Mapping[str, Any], key: str, default: int) -> int:
    value = section.get(key)
    return default if value is None else int(value)


def main() -> int:
    config = _load_config()
    past = config.get("past_precipitation") or {}
    variables = list(past.get("variables") or DEFAULT_VARIABLES)
    recent_hours = _int_config(past, "recent_hours", DEFAULT_RECENT_HOURS)
    backfill_days = _int_config(past, "backfill_days", DEFAULT_BACKFILL_DAYS)
    timezone_name = str(past.get("timezone") or DEFAULT_TIMEZONE)
    location = config.get("location") or {}
    if "latitude" not in location or "longitude" not in location:
        print("config.toml [location] latitude/longitude missing; skipping.")
        return 0
    now = datetime.now(timezone.utc)
    past_days, archive_start, archive_end = _plan_windows(
        now, recent_hours, backfill_days
    )
    forecast = _fetch_forecast(location, variables, past_days, timezone_name)
    forecast.raise_for_status()
    entries = _parse_forecast(forecast.json(), variables)
    if backfill_days > 0 and archive_end >= archive_start:
        archive = _fetch_archive(location, variables, archive_start, archive_end, timezone_name)
        archive.raise_for_status()
        entries.extend(_parse_archive(archive.json(), variables))
    written = append_entries(entries)
    print(
        f"Open-Meteo: wrote/replaced {len(written)} hourly record(s) "
        f"for the last {recent_hours}h (forecast, past_days={past_days}) "
        f"plus {backfill_days} days of archive backfill "
        f"({archive_start}..{archive_end}), all in UTC."
    )
    print(f"Data: {ATTRIBUTION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())