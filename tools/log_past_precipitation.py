#!/usr/bin/env python3
"""Append past precipitation/snow observations from Open-Meteo's archive.

Open-Meteo's Historical Weather API needs no API key (free, non-commercial
use). The archive has a few-day lag, so the job backfills the last N days
daily. data/precipitation_log.jsonl is merge=union and the workflow rebases.
"""

from __future__ import annotations

import json
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import requests

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config.toml"
LOG = REPO / "data" / "precipitation_log.jsonl"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
DEFAULT_VARIABLES = ("precipitation", "snowfall", "snow_depth")
DEFAULT_LOOKBACK_DAYS = 7


def _load_config() -> dict[str, Any]:
    with CONFIG.open("rb") as handle:
        return tomllib.load(handle)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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


def _key(entry: Mapping[str, Any]) -> tuple[str, str]:
    return (str(entry.get("source", "")), str(entry.get("time", "")))


def _parse_archive(
    payload: Mapping[str, Any],
    variables: Iterable[str] = DEFAULT_VARIABLES,
    source: str = "open-meteo",
) -> list[dict[str, Any]]:
    """Convert an Open-Meteo hourly archive payload into log records."""
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    variables = list(variables)
    entries: list[dict[str, Any]] = []
    for index, timestamp in enumerate(times):
        entry: dict[str, Any] = {
            "source": source,
            "time": timestamp,
            "fetched_at": _iso_now(),
        }
        for variable in variables:
            values = hourly.get(variable) or []
            if index < len(values) and values[index] is not None:
                entry[variable] = values[index]
        if any(variable in entry for variable in variables):
            entries.append(entry)
    return entries


def append_entries(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Append records not already in the log; return the appended records."""
    existing = {_key(entry) for entry in _read_log()}
    new: list[dict[str, Any]] = [dict(entry) for entry in entries if _key(entry) not in existing]
    if new:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            for entry in new:
                handle.write(json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n")
    return new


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
    return requests.get(ARCHIVE, params=params, timeout=30)


def main() -> int:
    config = _load_config()
    past = config.get("past_precipitation") or {}
    variables = past.get("variables") or list(DEFAULT_VARIABLES)
    lookback_days = int(past.get("lookback_days") or DEFAULT_LOOKBACK_DAYS)
    location = config.get("location") or {}
    if "latitude" not in location or "longitude" not in location:
        print("config.toml [location] latitude/longitude missing; skipping.")
        return 0
    tz = (config.get("post") or {}).get("timezone", "UTC")
    end = datetime.now(timezone.utc) - timedelta(days=1)
    start = end - timedelta(days=lookback_days)
    response = _fetch_archive(
        location,
        variables,
        start.date().isoformat(),
        end.date().isoformat(),
        tz,
    )
    response.raise_for_status()
    new = append_entries(_parse_archive(response.json(), variables))
    print(
        f"Open-Meteo: appended {len(new)} new hourly record(s) "
        f"for {start.date()}..{end.date()}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())