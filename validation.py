#!/usr/bin/env python3
"""Append-only logs for plow visits, forecasts and predictions, plus Brier scoring.

The bot and the predictor append one JSON object per line to ``data/visits.jsonl``
whenever they fetch PlogNorge. The predictor appends the 12-hour forecast and the
prediction to ``data/forecast_log.jsonl`` and ``data/predictions.jsonl``. Running
this module (or ``prediction.py``) compares every logged prediction with the
observed outcome and writes ``data/scores.json``.

Outcome: 1 when at least one in-range segment's last-visit time increased inside
the prediction window and after the baseline snapshot; 0 otherwise. Predictions
without a later observation are left pending, so scores only cover settled
windows.

Usage: python validation.py
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from prediction_model import iso_z, parse_iso

REPO = Path(__file__).resolve().parent
DATA = REPO / "data"
VISITS_LOG = DATA / "visits.jsonl"
FORECAST_LOG = DATA / "forecast_log.jsonl"
PREDICTIONS_LOG = DATA / "predictions.jsonl"
SCORES = DATA / "scores.json"
MIN_SAMPLES = 20


def append_jsonl(path: Path, entry: Mapping[str, Any]) -> None:
    """Append one compact JSON line, creating the file/directory if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read JSONL, skipping blank/unreadable lines (a partial last line is ignored)."""
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                entries.append(value)
    return entries


def _log_snapshot(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Convert a visits-log entry (segments keyed by id) to a last-visit snapshot."""
    last_visit: dict[str, str] = {}
    colors: dict[str, str] = {}
    for seg_id, segment in (entry.get("segments") or {}).items():
        last = segment.get("last_visit")
        if last:
            last_visit[str(seg_id)] = last
        color = segment.get("color")
        if color:
            colors[str(seg_id)] = color
    if not last_visit:
        return None
    return {
        "timestamp": entry["timestamp"],
        "last_visit": last_visit,
        "colors": colors,
        "source": entry.get("source", "visits_log"),
    }


def visit_snapshots(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    snapshots = [snap for snap in (_log_snapshot(e) for e in entries) if snap]
    snapshots.sort(key=lambda snap: snap["timestamp"])
    return snapshots


def combined_history(
    git_history: Mapping[str, Any] | None,
    visit_entries: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Git backfill snapshots plus frequent visits-log snapshots, deduplicated."""
    snapshots: list[dict[str, Any]] = []
    for snap in (git_history or {}).get("snapshots", []):
        item = dict(snap)
        item.setdefault("source", "git_backfill")
        snapshots.append(item)
    snapshots.extend(visit_snapshots(visit_entries))
    deduped: dict[str, dict[str, Any]] = {}
    for snap in snapshots:
        deduped[snap["timestamp"]] = snap
    return [deduped[key] for key in sorted(deduped)]


def forecast_scores(entries: Iterable[Mapping[str, Any]]) -> list[float]:
    """Known hourly weather scores from past forecast logs (weather normalization)."""
    scores: list[float] = []
    for entry in entries:
        for hour in entry.get("hours", []):
            if hour.get("unknown"):
                continue
            score = hour.get("score")
            if score is not None:
                scores.append(float(score))
    return scores


def _snapshot_last_visits(entry: Mapping[str, Any]) -> dict[str, datetime]:
    if "last_visit" in entry and entry["last_visit"]:
        return {
            str(seg_id): parse_iso(visited)
            for seg_id, visited in (entry.get("last_visit") or {}).items()
            if visited
        }
    result: dict[str, datetime] = {}
    for seg_id, segment in (entry.get("segments") or {}).items():
        if segment.get("last_visit"):
            result[str(seg_id)] = parse_iso(segment["last_visit"])
    return result


def _outcome(
    prediction: Mapping[str, Any],
    visit_entries: Sequence[Mapping[str, Any]],
) -> int | None:
    """Return 1/0 for a settled window, or None when no later snapshot exists."""
    start = parse_iso(prediction["window_start"])
    end = parse_iso(prediction["window_end"])
    before: Mapping[str, Any] | None = None
    after: Mapping[str, Any] | None = None
    for entry in visit_entries:
        timestamp = parse_iso(entry["timestamp"])
        if timestamp <= start:
            before = entry
        if timestamp >= end and after is None:
            after = entry
    if before is None or after is None:
        return None
    baseline = _snapshot_last_visits(before)
    observed = _snapshot_last_visits(after)
    for seg_id, visited in observed.items():
        old = baseline.get(seg_id)
        if old is None:
            continue
        if start < visited <= end and visited > old:
            return 1
    return 0


def compute_scores(
    predictions: Sequence[Mapping[str, Any]],
    visit_entries: Sequence[Mapping[str, Any]],
    min_samples: int = MIN_SAMPLES,
) -> dict[str, Any]:
    """Brier scores (weather vs constant historical rate) for settled predictions."""
    scored: list[tuple[float, float, int]] = []
    pending = 0
    for prediction in predictions:
        outcome = _outcome(prediction, visit_entries)
        if outcome is None:
            pending += 1
            continue
        scored.append(
            (
                float(prediction["probability_12h"]),
                float(prediction["base_rate"]),
                outcome,
            )
        )
    if not scored:
        return {
            "status": "insufficient_data",
            "scored": 0,
            "pending": len(predictions),
            "min_samples": min_samples,
            "brier_weather": None,
            "brier_baseline": None,
            "beats_baseline": None,
            "generated_at": iso_z(datetime.now(timezone.utc)),
            "note": "No settled prediction outcomes yet; logging predictions and outcomes.",
        }
    weather = sum((p - outcome) ** 2 for p, _, outcome in scored) / len(scored)
    baseline = sum((base - outcome) ** 2 for _, base, outcome in scored) / len(scored)
    beats = len(scored) >= min_samples and weather < baseline
    return {
        "status": "validated" if beats else "experimental",
        "scored": len(scored),
        "pending": pending,
        "min_samples": min_samples,
        "brier_weather": round(weather, 6),
        "brier_baseline": round(baseline, 6),
        "beats_baseline": beats,
        "generated_at": iso_z(datetime.now(timezone.utc)),
        "note": (
            "Weather model beats the constant-rate baseline."
            if beats
            else "Weather model has not beaten the constant-rate baseline yet."
        ),
    }


def write_scores(scores: Mapping[str, Any]) -> None:
    SCORES.parent.mkdir(parents=True, exist_ok=True)
    SCORES.write_text(json.dumps(scores, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> int:
    scores = compute_scores(read_jsonl(PREDICTIONS_LOG), read_jsonl(VISITS_LOG))
    write_scores(scores)
    print(json.dumps(scores, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())