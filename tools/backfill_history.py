#!/usr/bin/env python3
"""Rebuild data/plow_history.json from the git history of plowbot_state.json.

The bot used to store raw LatestVisitTime strings (v1 state) until 2026-12-20,
so the old commits still carry per-segment last-visit times. This tool extracts
those timestamp-only snapshots, converts the naive local Oslo timestamps to
UTC, and writes the history file used by prediction.py.

v2 snapshots store colours instead of timestamps and are skipped (they carry no
last-visit information); the count is reported in the output metadata.

Usage: python3 tools/backfill_history.py [--force]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import load_config  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
HISTORY = REPO / "data" / "plow_history.json"


def git(*args: str) -> str:
    return subprocess.check_output(["git", "-C", str(REPO), *args], text=True)


def parse_local(raw: str, tz: ZoneInfo) -> datetime:
    """Parse a naive PlogNorge timestamp as local time and return UTC."""
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="overwrite an existing history file")
    args = parser.parse_args()
    if HISTORY.exists() and not args.force:
        print(f"{HISTORY.relative_to(REPO)} already exists (use --force to rebuild)")
        return 1

    cfg = load_config(REPO / "config.toml")
    tz = ZoneInfo(cfg.timezone)
    log = git("log", "--format=%H %cI", "--reverse", "--", "plowbot_state.json").splitlines()

    snapshots: list[dict] = []
    skipped_color_only = 0
    skipped_unreadable = 0
    for line in log:
        if not line.strip():
            continue
        commit, committed = line.split(" ", 1)
        try:
            data = json.loads(git("show", f"{commit}:plowbot_state.json"))
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            skipped_unreadable += 1
            continue
        segments = data.get("segments") or {}
        if not segments:
            skipped_unreadable += 1
            continue
        # v2 state files store colours, not last-visit times.
        if all(str(value).startswith("#") for value in segments.values()):
            skipped_color_only += 1
            continue
        last_visit: dict[str, str] = {}
        readable = True
        for seg_id, raw in segments.items():
            try:
                last_visit[str(seg_id)] = iso_z(parse_local(str(raw), tz))
            except ValueError:
                readable = False
                break
        if not readable:
            skipped_unreadable += 1
            continue
        snapshots.append(
            {
                "timestamp": iso_z(datetime.fromisoformat(committed)),
                "source": f"plowbot_state.json@{commit[:8]}",
                "last_visit": last_visit,
            }
        )

    # Keep the last snapshot for a given timestamp (the state file is one file).
    deduped: dict[str, dict] = {}
    for snap in snapshots:
        deduped[snap["timestamp"]] = snap
    snapshots = [deduped[key] for key in sorted(deduped)]

    # Derive the plow events used for the historical base rate.
    events: list[dict] = []
    previous: dict[str, datetime] | None = None
    for snap in snapshots:
        current = {
            seg_id: datetime.fromisoformat(value)
            for seg_id, value in snap["last_visit"].items()
        }
        if previous is not None:
            increased = [
                seg_id
                for seg_id, visited in current.items()
                if seg_id in previous and visited > previous[seg_id]
            ]
            if increased:
                events.append(
                    {
                        "timestamp": iso_z(max(current[seg_id] for seg_id in increased)),
                        "segment_ids": sorted(increased),
                    }
                )
        previous = current

    first_baseline = max(
        datetime.fromisoformat(value)
        for snap in snapshots[:1]
        for value in snap["last_visit"].values()
    ) if snapshots else None
    last_seen = datetime.fromisoformat(snapshots[-1]["timestamp"]) if snapshots else None
    exposure_hours = (
        (last_seen - first_baseline).total_seconds() / 3600
        if first_baseline and last_seen
        else 0.0
    )

    history = {
        "schema": 1,
        "location": {
            "name": cfg.name,
            "latitude": cfg.latitude,
            "longitude": cfg.longitude,
            "status_group_id": cfg.status_group_id,
            "timezone": cfg.timezone,
        },
        "backfill": {
            "source": "git history of plowbot_state.json (v1 timestamp states)",
            "generated_at": iso_z(datetime.now(timezone.utc)),
            "snapshot_count": len(snapshots),
            "skipped_color_only_snapshots": skipped_color_only,
            "skipped_unreadable_snapshots": skipped_unreadable,
            "event_count": len(events),
            "exposure_hours": round(exposure_hours, 1),
            "note": (
                "Snapshots are the bot state commits before the 2026-12-20 "
                "colour-only migration. Event times are per-segment LatestVisitTime "
                "increases; a batch of segments re-plowed between snapshots is one event."
            ),
        },
        "snapshots": snapshots,
        "events": events,
    }

    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text(json.dumps(history, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"Wrote {HISTORY.relative_to(REPO)}: {len(snapshots)} snapshots, "
        f"{len(events)} events, {exposure_hours:.0f} h exposure"
        f" ({skipped_color_only} colour-only, {skipped_unreadable} unreadable skipped)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())