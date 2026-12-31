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
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from prediction_model import WINTER_MONTHS, iso_z, parse_iso

REPO = Path(__file__).resolve().parent
DATA = REPO / "data"
VISITS_LOG = DATA / "visits.jsonl"
FORECAST_LOG = DATA / "forecast_log.jsonl"
PREDICTIONS_LOG = DATA / "predictions.jsonl"
SCORES = DATA / "scores.json"
MIN_SAMPLES = 20
MIN_VALIDATION_DAYS = 150  # approximate full Nov-Mar season
MIN_WINDOWS_PER_MONTH = 5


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
    """Return 1/0 for a settled window, or None when no later snapshot exists.

    Uses the latest snapshot at/before the window start as the baseline and
    scans every later snapshot (not just the first one after the window) for a
    last-visit increase inside the window. A plow after the window is ignored.
    """
    start = parse_iso(prediction["window_start"])
    end = parse_iso(prediction["window_end"])
    ordered = sorted(visit_entries, key=lambda entry: parse_iso(entry["timestamp"]))
    before = None
    for entry in ordered:
        if parse_iso(entry["timestamp"]) <= start:
            before = entry
    if before is None:
        return None
    if not any(parse_iso(entry["timestamp"]) >= end for entry in ordered):
        return None
    baseline = _snapshot_last_visits(before)
    for entry in ordered:
        if parse_iso(entry["timestamp"]) <= start:
            continue
        observed = _snapshot_last_visits(entry)
        for seg_id, visited in observed.items():
            old = baseline.get(seg_id)
            if old is None:
                continue
            if start < visited <= end and visited > old:
                return 1
    return 0


def _bootstrap_difference(
    scored: Sequence[tuple[float, float, int]],
    iterations: int,
    seed: int,
) -> tuple[float, float]:
    """Percentile bootstrap CI for (weather Brier - baseline Brier)."""
    rng = random.Random(seed)
    count = len(scored)
    differences: list[float] = []
    for _ in range(iterations):
        weather = 0.0
        baseline = 0.0
        for _ in range(count):
            probability, base_rate, outcome = scored[rng.randrange(count)]
            weather += (probability - outcome) ** 2
            baseline += (base_rate - outcome) ** 2
        differences.append(weather / count - baseline / count)
    differences.sort()
    low = differences[max(0, int(0.025 * iterations))]
    high = differences[min(iterations - 1, int(0.975 * iterations))]
    return low, high


def collect_scored(
    predictions: Sequence[Mapping[str, Any]],
    visit_entries: Sequence[Mapping[str, Any]],
) -> tuple[list[tuple[float, float, int, Mapping[str, Any]]], int, int]:
    """Return (scored, pending, off_season) with each prediction attached.

    Each scored item is ``(probability_12h, base_rate, outcome, prediction)``.
    Only settled winter windows are scored; pending and off-season windows are
    counted but never scored.
    """
    scored: list[tuple[float, float, int, Mapping[str, Any]]] = []
    pending = 0
    off_season = 0
    for prediction in predictions:
        window_month = parse_iso(prediction["window_start"]).month
        if window_month not in WINTER_MONTHS:
            off_season += 1
            continue
        outcome = _outcome(prediction, visit_entries)
        if outcome is None:
            pending += 1
            continue
        scored.append(
            (
                float(prediction["probability_12h"]),
                float(prediction["base_rate"]),
                outcome,
                prediction,
            )
        )
    return scored, pending, off_season


def _brier_components(
    scored: Sequence[tuple[float, float, int]],
) -> tuple[float, float, float]:
    """Brier for the model, the constant base rate, and their difference."""
    weather = (
        sum((probability - outcome) ** 2 for probability, _, outcome in scored)
        / len(scored)
    )
    baseline = (
        sum((base_rate - outcome) ** 2 for _, base_rate, outcome in scored)
        / len(scored)
    )
    return weather, baseline, weather - baseline


def compute_scores(
    predictions: Sequence[Mapping[str, Any]],
    visit_entries: Sequence[Mapping[str, Any]],
    min_samples: int = MIN_SAMPLES,
    bootstrap_iterations: int = 1000,
    seed: int = 0,
) -> dict[str, Any]:
    """Brier scores (weather vs constant historical rate) for settled winter predictions.

    Only Nov-Mar windows count. "validated" requires the pre-set minimum sample,
    a full-season scored span (MIN_VALIDATION_DAYS) with at least
    MIN_WINDOWS_PER_MONTH windows in every winter month, and a bootstrap 95% CI
    for the Brier difference that excludes zero. A tiny or short lucky
    improvement stays "experimental".
    """
    scored_with_predictions, pending, _ = collect_scored(
        predictions, visit_entries
    )
    scored = [
        (probability, base_rate, outcome)
        for probability, base_rate, outcome, _ in scored_with_predictions
    ]
    windows_by_month = {str(month): 0 for month in WINTER_MONTHS}
    for _, _, _, prediction in scored_with_predictions:
        windows_by_month[str(parse_iso(prediction["window_start"]).month)] += 1
    if not scored:
        return {
            "status": "insufficient_data",
            "scored": 0,
            "pending": pending,
            "min_samples": min_samples,
            "brier_weather": None,
            "brier_baseline": None,
            "brier_difference": None,
            "bootstrap_ci": None,
            "ci_excludes_zero": None,
            "span_days": 0.0,
            "full_season": False,
            "min_validation_days": MIN_VALIDATION_DAYS,
            "min_windows_per_month": MIN_WINDOWS_PER_MONTH,
            "windows_by_month": windows_by_month,
            "bootstrap_iterations": bootstrap_iterations,
            "beats_baseline": None,
            "generated_at": iso_z(datetime.now(timezone.utc)),
            "note": "No settled winter (Nov-Mar) prediction outcomes yet; logging predictions and outcomes.",
        }
    weather, baseline, difference = _brier_components(scored)
    ci_low, ci_high = _bootstrap_difference(scored, bootstrap_iterations, seed)
    span_start = min(
        parse_iso(item[3]["window_start"]) for item in scored_with_predictions
    )
    span_end = max(
        parse_iso(item[3]["window_end"]) for item in scored_with_predictions
    )
    span_days = (span_end - span_start).total_seconds() / 86400.0
    full_season = (
        span_days >= MIN_VALIDATION_DAYS
        and all(count >= MIN_WINDOWS_PER_MONTH for count in windows_by_month.values())
    )
    ci_excludes_zero = ci_high < 0
    beats = len(scored) >= min_samples and difference < 0
    validated = (
        len(scored) >= min_samples and full_season and ci_excludes_zero
    )
    status = "validated" if validated else (
        "experimental" if len(scored) >= min_samples else "insufficient_data"
    )
    if validated:
        note = (
            f"Full season ({span_days:.0f} d, >= {MIN_WINDOWS_PER_MONTH} windows in "
            f"each Nov-Mar month) and bootstrap 95% CI "
            f"[{ci_low:.4f}, {ci_high:.4f}] excludes zero; weather beats the "
            "constant-rate baseline."
        )
    elif len(scored) < min_samples:
        note = f"Only {len(scored)} settled winter predictions (min {min_samples})."
    elif not full_season:
        missing = [
            month for month, count in windows_by_month.items()
            if count < MIN_WINDOWS_PER_MONTH
        ]
        reasons = []
        if span_days < MIN_VALIDATION_DAYS:
            reasons.append(f"span {span_days:.0f} d < {MIN_VALIDATION_DAYS} d")
        if missing:
            reasons.append(
                "per-month minimum "
                f"{MIN_WINDOWS_PER_MONTH} not met for "
                + ", ".join(
                    f"{month} ({windows_by_month[month]})"
                    for month in sorted(missing, key=int)
                )
            )
        note = "Full-season requirements not met: " + "; ".join(reasons) + "; collecting more history."
    elif not ci_excludes_zero:
        note = (
            "Bootstrap 95% CI for the Brier difference includes zero; the weather "
            "model is not yet distinguishable from the baseline."
        )
    else:
        note = "Weather model has not beaten the constant-rate baseline yet."
    return {
        "status": status,
        "scored": len(scored),
        "pending": pending,
        "min_samples": min_samples,
        "brier_weather": round(weather, 6),
        "brier_baseline": round(baseline, 6),
        "brier_difference": round(difference, 6),
        "bootstrap_ci": [round(ci_low, 6), round(ci_high, 6)],
        "ci_excludes_zero": ci_excludes_zero,
        "span_days": round(span_days, 1),
        "full_season": full_season,
        "min_validation_days": MIN_VALIDATION_DAYS,
        "min_windows_per_month": MIN_WINDOWS_PER_MONTH,
        "windows_by_month": windows_by_month,
        "bootstrap_iterations": bootstrap_iterations,
        "beats_baseline": beats,
        "generated_at": iso_z(datetime.now(timezone.utc)),
        "note": note,
    }


def _iso_z(value: datetime) -> str:
    """Render an aware datetime as a UTC ISO string with a Z suffix."""
    return value.isoformat().replace("+00:00", "Z")


def time_splits(
    predictions: Sequence[Mapping[str, Any]],
    visit_entries: Sequence[Mapping[str, Any]],
    mode: str = "half",
) -> list[dict[str, Any]]:
    """Brier by time: first/second half or by winter month.

    Uses the same scored windows as :func:`compute_scores`; pending and
    off-season windows are never scored or split.
    """
    scored_with_predictions, _, _ = collect_scored(predictions, visit_entries)
    if not scored_with_predictions:
        return []
    if mode == "half":
        ordered = sorted(
            scored_with_predictions,
            key=lambda item: parse_iso(str(item[3]["window_start"])),
        )
        midpoint = len(ordered) // 2
        groups = [
            ("first_half", ordered[:midpoint]),
            ("second_half", ordered[midpoint:]),
        ]
    elif mode == "month":
        grouped: dict[int, list[tuple[float, float, int, Mapping[str, Any]]]] = {}
        for item in scored_with_predictions:
            grouped.setdefault(
                parse_iso(str(item[3]["window_start"])).month, []
            ).append(item)
        groups = [(f"{month:02d}", grouped[month]) for month in sorted(grouped)]
    else:
        raise ValueError(f"unknown time split mode: {mode!r}")

    splits: list[dict[str, Any]] = []
    for label, group in groups:
        if not group:
            continue
        current, base, difference = _brier_components(
            [
                (probability, base_rate, outcome)
                for probability, base_rate, outcome, _ in group
            ]
        )
        splits.append(
            {
                "label": label,
                "start": _iso_z(
                    min(parse_iso(str(item[3]["window_start"])) for item in group)
                ),
                "end": _iso_z(
                    max(parse_iso(str(item[3]["window_end"])) for item in group)
                ),
                "scored": len(group),
                "brier_current": round(current, 6),
                "brier_base": round(base, 6),
                "brier_difference": round(difference, 6),
            }
        )
    return splits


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