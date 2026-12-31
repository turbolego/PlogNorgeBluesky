"""Offline precipitation features for the snowplow prediction experiment.

The features are strictly as-of a prediction window start:

* snowfall in the 6 hours and 12 hours before the window,
* snowfall since the last plow event before the window.

An observation is usable only if its hour started before the window start, its
revision was fetched/logged before the window start, and the hour started before
that fetch.  Later archive revisions are therefore never mixed into an earlier
window, and a missing observation is ``None`` (unknown), never ``0`` (dry).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

HOUR = timedelta(hours=1)
RECENT_WINDOWS = (6, 12)
MIN_SAMPLES = 20
MIN_VALIDATION_DAYS = 150
MIN_WINDOWS_PER_MONTH = 5
WINTER_MONTHS = {11, 12, 1, 2, 3}


@dataclass(frozen=True)
class Observation:
    """One hourly weather observation (or one revision of it)."""

    time: datetime  # UTC hour start
    snowfall_cm: float | None
    precipitation_mm: float | None
    snow_depth_m: float | None
    source: str
    available_at: datetime  # UTC fetch/log time that made this revision known


@dataclass(frozen=True)
class PlowEvent:
    time: datetime
    segment_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class WindowFeatures:
    window_start: datetime
    snowfall_6h_cm: float | None
    snowfall_12h_cm: float | None
    snowfall_since_last_plow_cm: float | None
    last_plow_at: datetime | None
    hours_6h: int
    hours_12h: int
    hours_since_last_plow: int | None
    complete: bool
    missing_reasons: tuple[str, ...]


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and return an aware UTC datetime."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_log_time(value: str, timezone_name: str) -> datetime:
    """Parse a log time; naive values are local time in ``timezone_name``."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
    return parsed.astimezone(timezone.utc)


def observations_from_archive(
    payload: Mapping[str, Any],
    fetched_at: str | datetime,
    tz: str | None = None,
    source: str = "open-meteo",
) -> list[Observation]:
    """Convert an Open-Meteo hourly archive payload to observations.

    Naive timestamps in the payload are interpreted in ``tz`` (the payload's
    timezone by default); the returned observations are UTC.  Every row gets
    the same ``available_at`` because a raw archive response is fetched as a
    whole.  The caller must pass the real fetch time; the payload itself does
    not carry one.
    """
    if isinstance(fetched_at, str):
        fetched = parse_iso(fetched_at)
    else:
        fetched = fetched_at.astimezone(timezone.utc)
    timezone_name = tz or str(payload.get("timezone") or "UTC")
    zone = ZoneInfo(timezone_name)
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    observations: list[Observation] = []
    for index, timestamp in enumerate(times):
        local = datetime.fromisoformat(str(timestamp))
        if local.tzinfo is None:
            local = local.replace(tzinfo=zone)
        else:
            local = local.astimezone(zone)

        def value(name: str) -> float | None:
            values = hourly.get(name) or []
            if index >= len(values) or values[index] is None:
                return None
            return float(values[index])

        snowfall = value("snowfall")
        precipitation = value("precipitation")
        snow_depth = value("snow_depth")
        if snowfall is None and precipitation is None and snow_depth is None:
            continue
        observations.append(
            Observation(
                time=local.astimezone(timezone.utc),
                snowfall_cm=snowfall,
                precipitation_mm=precipitation,
                snow_depth_m=snow_depth,
                source=source,
                available_at=fetched,
            )
        )
    return observations


def load_observations(
    path: str | Path, timezone_name: str = "Europe/Oslo"
) -> list[Observation]:
    """Read append-only precipitation log entries.

    Entries without a usable ``time``/``fetched_at``/``snowfall`` are skipped:
    a missing availability time must not make an old revision look newly
    available.  A missing file yields no observations.
    """
    log_path = Path(path)
    if not log_path.exists():
        return []
    observations: list[Observation] = []
    with log_path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            try:
                observed_at = _parse_log_time(str(entry["time"]), timezone_name)
                available_at = parse_iso(str(entry["fetched_at"]))
                snowfall = entry.get("snowfall")
                snowfall_cm = None if snowfall is None else float(snowfall)
            except (KeyError, TypeError, ValueError):
                continue
            if snowfall_cm is None:
                continue
            observations.append(
                Observation(
                    time=observed_at,
                    snowfall_cm=snowfall_cm,
                    precipitation_mm=(
                        None
                        if entry.get("precipitation") is None
                        else float(entry["precipitation"])
                    ),
                    snow_depth_m=(
                        None
                        if entry.get("snow_depth") is None
                        else float(entry["snow_depth"])
                    ),
                    source=str(entry.get("source", "log")),
                    available_at=available_at,
                )
            )
    return observations


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Read a JSONL log, skipping blanks and malformed lines."""
    log_path = Path(path)
    if not log_path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with log_path.open(encoding="utf-8") as handle:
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


def _snapshot_last_visits(
    entry: Mapping[str, Any],
) -> dict[str, datetime]:
    """Return segment id -> last-visit time for a visits-log or state entry."""
    if entry.get("last_visit"):
        return {
            str(segment_id): parse_iso(str(visited))
            for segment_id, visited in (entry.get("last_visit") or {}).items()
            if visited
        }
    result: dict[str, datetime] = {}
    for segment_id, segment in (entry.get("segments") or {}).items():
        if not isinstance(segment, dict):
            continue
        last = segment.get("last_visit")
        if last:
            result[str(segment_id)] = parse_iso(str(last))
    return result


def outcome_for_window(
    prediction: Mapping[str, Any],
    visit_entries: Sequence[Mapping[str, Any]],
) -> int | None:
    """Return 1/0 for a settled window, or None while it is still pending.

    Mirrors ``validation._outcome``: the baseline is the latest snapshot at or
    before the window start, every later snapshot is scanned (not just the
    first one after the window), and a plow must have a last-visit increase
    strictly inside ``(window_start, window_end]``.  A window with no snapshot
    at/after its end is pending and is never scored as zero.
    """
    start = parse_iso(str(prediction["window_start"]))
    end = parse_iso(str(prediction["window_end"]))
    ordered = sorted(visit_entries, key=lambda entry: parse_iso(str(entry["timestamp"])))
    baseline_entry = None
    for entry in ordered:
        if parse_iso(str(entry["timestamp"])) <= start:
            baseline_entry = entry
    if baseline_entry is None:
        return None
    if not any(parse_iso(str(entry["timestamp"])) >= end for entry in ordered):
        return None
    baseline = _snapshot_last_visits(baseline_entry)
    for entry in ordered:
        if parse_iso(str(entry["timestamp"])) <= start:
            continue
        observed = _snapshot_last_visits(entry)
        for segment_id, visited in observed.items():
            old = baseline.get(segment_id)
            if old is None:
                continue
            if start < visited <= end and visited > old:
                return 1
    return 0


@dataclass(frozen=True)
class ScoredWindow:
    window_start: datetime
    window_end: datetime
    current_probability: float
    base_rate: float
    outcome: int


@dataclass(frozen=True)
class ScoreSet:
    predictions: int
    scored: tuple[ScoredWindow, ...]
    pending: int
    off_season: int


def score_predictions(
    predictions: Sequence[Mapping[str, Any]],
    visit_entries: Sequence[Mapping[str, Any]],
) -> ScoreSet:
    """Score settled winter predictions; pending/off-season windows are not scored."""
    scored: list[ScoredWindow] = []
    pending = 0
    off_season = 0
    for prediction in predictions:
        start = parse_iso(str(prediction["window_start"]))
        if start.month not in WINTER_MONTHS:
            off_season += 1
            continue
        outcome = outcome_for_window(prediction, visit_entries)
        if outcome is None:
            pending += 1
            continue
        scored.append(
            ScoredWindow(
                window_start=start,
                window_end=parse_iso(str(prediction["window_end"])),
                current_probability=float(prediction["probability_12h"]),
                base_rate=float(prediction["base_rate"]),
                outcome=outcome,
            )
        )
    return ScoreSet(
        predictions=len(predictions),
        scored=tuple(scored),
        pending=pending,
        off_season=off_season,
    )


def _bootstrap_difference(
    scored: Sequence[ScoredWindow],
    iterations: int,
    seed: int,
) -> tuple[float, float]:
    """Percentile bootstrap CI for (current Brier - base-rate Brier)."""
    import random

    rng = random.Random(seed)
    count = len(scored)
    differences: list[float] = []
    for _ in range(iterations):
        current = 0.0
        base = 0.0
        for _ in range(count):
            window = scored[rng.randrange(count)]
            current += (window.current_probability - window.outcome) ** 2
            base += (window.base_rate - window.outcome) ** 2
        differences.append(current / count - base / count)
    differences.sort()
    low = differences[max(0, int(0.025 * iterations))]
    high = differences[min(iterations - 1, int(0.975 * iterations))]
    return low, high


def brier_summary(
    scored: Sequence[ScoredWindow],
    min_samples: int = MIN_SAMPLES,
    bootstrap_iterations: int = 1000,
    seed: int = 0,
) -> dict[str, Any]:
    """Brier for the current model and the constant base rate, with a bootstrap CI."""
    if not scored:
        return {
            "n": 0,
            "brier_current": None,
            "brier_base": None,
            "brier_difference": None,
            "bootstrap_ci": None,
            "ci_excludes_zero": None,
            "beats_baseline": None,
        }
    current = sum(
        (window.current_probability - window.outcome) ** 2 for window in scored
    ) / len(scored)
    base = sum((window.base_rate - window.outcome) ** 2 for window in scored) / len(
        scored
    )
    difference = current - base
    ci_low, ci_high = _bootstrap_difference(
        scored, bootstrap_iterations, seed
    )
    return {
        "n": len(scored),
        "brier_current": round(current, 6),
        "brier_base": round(base, 6),
        "brier_difference": round(difference, 6),
        "bootstrap_ci": [round(ci_low, 6), round(ci_high, 6)],
        "ci_excludes_zero": ci_high < 0,
        "beats_baseline": (
            (len(scored) >= min_samples and difference < 0)
            if len(scored) >= min_samples
            else None
        ),
    }


def time_splits(
    scored: Sequence[ScoredWindow],
    mode: str = "half",
) -> list[dict[str, Any]]:
    """Brier by time: first/second half or by winter month."""
    if not scored:
        return []
    if mode == "half":
        ordered = sorted(scored, key=lambda window: window.window_start)
        midpoint = len(ordered) // 2
        groups = [
            ("first_half", ordered[:midpoint]),
            ("second_half", ordered[midpoint:]),
        ]
    elif mode == "month":
        grouped: dict[int, list[ScoredWindow]] = {}
        for window in scored:
            grouped.setdefault(window.window_start.month, []).append(window)
        groups = [
            (f"{month:02d}", grouped[month])
            for month in sorted(grouped)
        ]
    else:
        raise ValueError(f"unknown time split mode: {mode!r}")

    splits: list[dict[str, Any]] = []
    for label, group in groups:
        if not group:
            continue
        current = sum(
            (window.current_probability - window.outcome) ** 2 for window in group
        ) / len(group)
        base = sum((window.base_rate - window.outcome) ** 2 for window in group) / len(
            group
        )
        splits.append(
            {
                "label": label,
                "start": min(window.window_start for window in group).isoformat().replace(
                    "+00:00", "Z"
                ),
                "end": max(window.window_end for window in group).isoformat().replace(
                    "+00:00", "Z"
                ),
                "scored": len(group),
                "brier_current": round(current, 6),
                "brier_base": round(base, 6),
                "brier_difference": round(current - base, 6),
            }
        )
    return splits


def _status(
    score_set: ScoreSet,
    brier: Mapping[str, Any],
    min_samples: int,
) -> tuple[str, str | None]:
    """Apply the pre-set minimum sample and full-season gates."""
    count = len(score_set.scored)
    if count == 0:
        return (
            "insufficient_data",
            "No settled labelled winter windows (0). Brier is not computable; "
            "the window(s) are pending or outcomes have not been observed.",
        )
    if count < min_samples:
        return (
            "insufficient_data",
            f"Only {count} settled winter window(s) (< min_samples={min_samples}). "
            "Brier point estimates are diagnostics only; no win is claimed and "
            "no tuning was done.",
        )
    span_days = (
        max(window.window_end for window in score_set.scored)
        - min(window.window_start for window in score_set.scored)
    ).total_seconds() / 86400.0
    counts = {month: 0 for month in WINTER_MONTHS}
    for window in score_set.scored:
        counts[window.window_start.month] += 1
    missing_months = [
        month for month in WINTER_MONTHS if counts[month] < MIN_WINDOWS_PER_MONTH
    ]
    full_season = span_days >= MIN_VALIDATION_DAYS and not missing_months
    if full_season and brier["ci_excludes_zero"] and brier["brier_difference"] < 0:
        return "validated", None
    reasons = []
    if span_days < MIN_VALIDATION_DAYS:
        reasons.append(f"span {span_days:.0f} d < {MIN_VALIDATION_DAYS} d")
    if missing_months:
        reasons.append(
            "per-month minimum "
            f"{MIN_WINDOWS_PER_MONTH} not met for "
            + ", ".join(str(month) for month in sorted(missing_months))
        )
    if not brier["ci_excludes_zero"]:
        reasons.append("bootstrap CI includes zero")
    return (
        "experimental",
        "Full-season/per-month or CI gates not met ("
        + "; ".join(reasons)
        + "); experimental only, no win claimed.",
    )


def evaluate_experiment(
    predictions: Sequence[Mapping[str, Any]],
    visit_entries: Sequence[Mapping[str, Any]],
    observations: Sequence[Observation],
    plow_events: Sequence[PlowEvent],
    min_samples: int = MIN_SAMPLES,
    bootstrap_iterations: int = 1000,
    seed: int = 0,
    generated_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Run the offline precipitation-feature experiment on real or synthetic inputs."""
    score_set = score_predictions(predictions, visit_entries)
    feature_rows: list[dict[str, Any]] = []
    for prediction in predictions:
        start = parse_iso(str(prediction["window_start"]))
        if start.month not in WINTER_MONTHS:
            continue
        features = features_for_window(start, observations, plow_events)
        feature_rows.append(
            {
                "window_start": start.isoformat().replace("+00:00", "Z"),
                "window_end": parse_iso(str(prediction["window_end"])).isoformat().replace(
                    "+00:00", "Z"
                ),
                "last_plow_at": (
                    features.last_plow_at.isoformat().replace("+00:00", "Z")
                    if features.last_plow_at
                    else None
                ),
                "snowfall_6h_cm": features.snowfall_6h_cm,
                "snowfall_12h_cm": features.snowfall_12h_cm,
                "snowfall_since_last_plow_cm": (
                    features.snowfall_since_last_plow_cm
                ),
                "hours_6h": features.hours_6h,
                "hours_12h": features.hours_12h,
                "hours_since_last_plow": features.hours_since_last_plow,
                "complete": features.complete,
                "missing_reasons": list(features.missing_reasons),
            }
        )
    brier = brier_summary(
        score_set.scored,
        min_samples=min_samples,
        bootstrap_iterations=bootstrap_iterations,
        seed=seed,
    )
    status, stop_reason = _status(score_set, brier, min_samples)
    if generated_at is None:
        generated = datetime.now(timezone.utc)
    elif isinstance(generated_at, str):
        generated = parse_iso(generated_at)
    else:
        generated = generated_at.astimezone(timezone.utc)
    return {
        "generated_at": generated.isoformat().replace("+00:00", "Z"),
        "min_samples": min_samples,
        "score_set": {
            "predictions": score_set.predictions,
            "scored": len(score_set.scored),
            "pending": score_set.pending,
            "off_season": score_set.off_season,
        },
        "brier": brier,
        "time_splits": {
            "half": time_splits(score_set.scored, mode="half"),
            "month": time_splits(score_set.scored, mode="month"),
        },
        "features": {
            "windows": feature_rows,
            "complete": sum(1 for row in feature_rows if row["complete"]),
            "incomplete": sum(1 for row in feature_rows if not row["complete"]),
        },
        "status": status,
        "stop_reason": stop_reason,
        "data": {
            "predictions": len(predictions),
            "visits": len(visit_entries),
            "observations": len(observations),
            "plow_events": len(plow_events),
        },
        "note": (
            f"{len(score_set.scored)} scored, {score_set.pending} pending, "
            f"{score_set.off_season} off-season; features complete for "
            f"{sum(1 for row in feature_rows if row['complete'])} of "
            f"{len(feature_rows)} winter window(s)."
        ),
    }


def _hour_buckets(start: datetime, end: datetime) -> list[datetime]:
    """Complete hourly buckets whose start is in ``[start, end)``."""
    first = start.replace(minute=0, second=0, microsecond=0)
    if first < start:
        first += HOUR
    last = end.replace(minute=0, second=0, microsecond=0)
    if last >= end:
        last -= HOUR
    if first > last:
        return []
    count = int((last - first).total_seconds() // 3600) + 1
    return [first + timedelta(hours=index) for index in range(count)]


def _sum_snowfall(
    observations: Sequence[Observation],
    start: datetime,
    end: datetime,
) -> tuple[float | None, int, int, str | None]:
    """Sum snowfall over complete hourly buckets in ``[start, end)``.

    Returns ``(total, hours_observed, hours_expected, reason)``.  The total is
    ``None`` unless every expected hour is present with a snowfall value, so a
    partial window is never reported as a number.
    """
    buckets = _hour_buckets(start, end)
    if not buckets:
        return None, 0, 0, "empty_window"
    by_time = {observation.time: observation for observation in observations}
    present = [bucket for bucket in buckets if bucket in by_time]
    if not present:
        return None, 0, len(buckets), "no_observations_in_range"
    if len(present) < len(buckets):
        return None, len(present), len(buckets), "partial_coverage"
    if any(by_time[bucket].snowfall_cm is None for bucket in buckets):
        return None, len(buckets), len(buckets), "missing_snowfall_value"
    total = sum(by_time[bucket].snowfall_cm or 0.0 for bucket in buckets)
    return round(total, 6), len(buckets), len(buckets), None


def select_observations(
    observations: Iterable[Observation], as_of: datetime
) -> list[Observation]:
    """Return the latest revision of each hour known at ``as_of``.

    Drops observations after the window and revisions fetched after the window.
    When several revisions of an hour exist, the latest one fetched at or
    before ``as_of`` wins; a later revision cannot leak backwards.
    """
    usable = [
        observation
        for observation in observations
        if observation.time < as_of
        and observation.available_at <= as_of
        and observation.time < observation.available_at
    ]
    latest: dict[tuple[str, datetime], Observation] = {}
    for observation in usable:
        key = (observation.source, observation.time)
        current = latest.get(key)
        if current is None or observation.available_at > current.available_at:
            latest[key] = observation
    return sorted(latest.values(), key=lambda observation: observation.time)


def features_for_window(
    window_start: str | datetime,
    observations: Sequence[Observation],
    plow_events: Sequence[PlowEvent],
) -> WindowFeatures:
    """Compute the three precipitation features for one prediction window."""
    as_of = parse_iso(window_start) if isinstance(window_start, str) else window_start
    usable = select_observations(observations, as_of)
    past_plows = [event for event in plow_events if event.time < as_of]
    last_plow = max(past_plows, key=lambda event: event.time) if past_plows else None
    if not usable:
        return WindowFeatures(
            window_start=as_of,
            snowfall_6h_cm=None,
            snowfall_12h_cm=None,
            snowfall_since_last_plow_cm=None,
            last_plow_at=last_plow.time if last_plow else None,
            hours_6h=0,
            hours_12h=0,
            hours_since_last_plow=None,
            complete=False,
            missing_reasons=("no_observations",),
        )

    snowfall_6h, hours_6h, _, reason_6h = _sum_snowfall(
        usable, as_of - timedelta(hours=6), as_of
    )
    snowfall_12h, hours_12h, _, reason_12h = _sum_snowfall(
        usable, as_of - timedelta(hours=12), as_of
    )
    if last_plow is None:
        snowfall_since = None
        hours_since = None
        reason_since = "no_last_plow"
    else:
        snowfall_since, hours_since, _, reason_since = _sum_snowfall(
            usable, last_plow.time, as_of
        )
        if reason_since == "no_observations_in_range":
            reason_since = "no_observations_since_last_plow"

    reasons = tuple(
        reason
        for reason in (reason_6h, reason_12h, reason_since)
        if reason is not None
    )
    return WindowFeatures(
        window_start=as_of,
        snowfall_6h_cm=snowfall_6h,
        snowfall_12h_cm=snowfall_12h,
        snowfall_since_last_plow_cm=snowfall_since,
        last_plow_at=last_plow.time if last_plow else None,
        hours_6h=hours_6h,
        hours_12h=hours_12h,
        hours_since_last_plow=hours_since,
        complete=not reasons,
        missing_reasons=reasons,
    )