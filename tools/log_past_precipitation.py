#!/usr/bin/env python3
"""Append new MET Frost past-precipitation observations to data/precipitation_log.jsonl.

The log is append-only and configured with merge=union in .gitattributes; the
workflow pulls with --rebase before pushing so concurrent runs cannot lose
entries. Runs without a Frost source or client ID exit 0 and log nothing, so
the scheduled job does not fail while the repository is being configured.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import requests

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config.toml"
LOG = REPO / "data" / "precipitation_log.jsonl"
FROST_OBSERVATIONS = "https://frost.met.no/observations/v0.jsonld"
FROST_AVAILABLE_TIME_SERIES = "https://frost.met.no/observations/availableTimeSeries/v0.jsonld"
FIXTURE = REPO / "tests" / "fixtures" / "frost_observations.json"
# Frost element IDs: aggregated hourly precipitation and snow depth. Confirm
# both for the station with --check-elements (observations/availableTimeSeries).
DEFAULT_ELEMENTS = ("sum(precipitation_amount PT1H)", "surface_snow_thickness")
DEFAULT_LOOKBACK_HOURS = 24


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


def _key(entry: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(entry.get("source", "")),
        str(entry.get("referenceTime", "")),
        str(entry.get("elementId", "")),
        str(entry.get("timeOffset", "")),
    )


def parse_observations(
    payload: Mapping[str, Any], source: str | None = None
) -> list[dict[str, Any]]:
    """Normalize a Frost observations JSON-LD response into log entries.

    Frost returns one item per reference time/source, each with an observations
    list; each observation carries elementId/value/timeOffset/unit.
    """
    entries: list[dict[str, Any]] = []
    for item in payload.get("data", []):
        if not isinstance(item, Mapping):
            continue
        reference_time = item.get("referenceTime")
        item_source = str(item.get("sourceId") or source or "")
        for observation in item.get("observations", []) or []:
            if not isinstance(observation, Mapping):
                continue
            element = observation.get("elementId")
            value = observation.get("value")
            time_offset = observation.get("timeOffset")
            unit = observation.get("unit")
            if reference_time and element and value is not None:
                entries.append(
                    {
                        "source": item_source,
                        "referenceTime": reference_time,
                        "elementId": element,
                        "value": value,
                        "unit": unit,
                        "timeOffset": time_offset,
                        "fetched_at": _iso_now(),
                    }
                )
    return entries


def append_entries(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Append entries not already in the log; return the appended entries."""
    existing = {_key(entry) for entry in _read_log()}
    new: list[dict[str, Any]] = [dict(entry) for entry in entries if _key(entry) not in existing]
    if new:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            for entry in new:
                handle.write(json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n")
    return new


def _last_time(entries: Sequence[Mapping[str, Any]]) -> datetime | None:
    times: list[datetime] = []
    for entry in entries:
        raw = entry.get("referenceTime") or entry.get("time")
        if raw is None:
            continue
        try:
            times.append(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
        except ValueError:
            continue
    return max(times) if times else None


def _auth(client_id: str, client_secret: str):
    # Frost accepts the client ID with an empty password for open data.
    return (client_id, client_secret) if client_secret else (client_id, "")


def _fetch(
    source: str,
    elements: Sequence[str],
    start: datetime,
    end: datetime,
    client_id: str,
    client_secret: str,
):
    return requests.get(
        FROST_OBSERVATIONS,
        params={
            "sources": source,
            "elements": ",".join(elements),
            "referencetime": (
                f"{start.isoformat().replace('+00:00', 'Z')}/"
                f"{end.isoformat().replace('+00:00', 'Z')}"
            ),
        },
        auth=_auth(client_id, client_secret),
        timeout=30,
    )


def _check_elements(
    source: str,
    elements: Sequence[str],
    client_id: str,
    client_secret: str,
) -> None:
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=DEFAULT_LOOKBACK_HOURS)
    response = requests.get(
        FROST_AVAILABLE_TIME_SERIES,
        params={
            "sources": source,
            "elements": ",".join(elements),
            "referencetime": (
                f"{start.isoformat().replace('+00:00', 'Z')}/"
                f"{end.isoformat().replace('+00:00', 'Z')}"
            ),
        },
        auth=_auth(client_id, client_secret),
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    print(json.dumps(payload, indent=2, sort_keys=True))
    text = json.dumps(payload)
    missing = [element for element in elements if element not in text]
    if missing:
        print("Not found in the available time series: " + ", ".join(missing))
    else:
        print("All requested elements appear in the available time series response.")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    config = _load_config().get("frost") or {}
    source = str(config.get("source_id") or os.environ.get("FROST_SOURCE_ID") or "").strip()
    elements = config.get("elements") or list(DEFAULT_ELEMENTS)
    lookback_hours = int(config.get("lookback_hours") or DEFAULT_LOOKBACK_HOURS)
    client_id = os.environ.get("MET_FROST_CLIENT_ID", "").strip()
    client_secret = os.environ.get("MET_FROST_CLIENT_SECRET", "").strip()
    if not source:
        print("Frost source_id not set in config.toml [frost]; skipping past-precipitation log.")
        return 0
    if not client_id:
        print("MET_FROST_CLIENT_ID secret not set; skipping past-precipitation log.")
        return 0

    if "--check-elements" in args:
        _check_elements(source, elements, client_id, client_secret)
        return 0

    entries = _read_log()
    last = _last_time(entries)
    end = datetime.now(timezone.utc)
    start = (last or end) - timedelta(hours=lookback_hours)
    response = _fetch(source, elements, start, end, client_id, client_secret)
    response.raise_for_status()
    payload = response.json()
    if "--save-response" in args:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"Saved real Frost response to {FIXTURE}.")
        return 0
    new = append_entries(parse_observations(payload, source))
    print(f"Frost: appended {len(new)} new observation(s) for {source}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())