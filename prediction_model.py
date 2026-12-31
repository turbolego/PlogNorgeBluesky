"""Pure logic for the 12-hour snowplow prediction (no I/O, no third-party deps).

The model combines:

* a historical base rate estimated from PlogNorge last-visit snapshots
  (how often 1+ of the monitored segments was plowed in a 12 h window), and
* a weather "need" score from MET Norway's Locationforecast 2.0 data (the data
  service behind yr.no), which modulates a Poisson hazard per hour.

It deliberately avoids machine learning: the constants are inspectable priors
and should be re-fitted once more observations exist (see
docs/weather-prediction-plan.md, section 6).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_BETA = 2.0
DEFAULT_WINDOW_HOURS = 12
DEFAULT_BASE_RATE_12H = 0.15  # used only when no usable history exists
RECENT_WINDOW_H = 6.0
RECENT_FACTOR_COLD = 0.25
RECENT_FACTOR_MILD = 0.5
RECENT_SCORE_COLD = 0.2
RECENT_SCORE_MILD = 0.4
MAX_UNKNOWN_FILL = 3  # hours above this fall back to the base rate
MIN_NORMALIZATION_ENTRIES = 42  # ~3 weeks at the 12-hour prediction cadence
MIN_NORMALIZATION_DAYS = 21
WINTER_MONTHS = (11, 12, 1, 2, 3)


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and return an aware UTC datetime."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def hourly_score(step: Mapping[str, Any]) -> dict[str, Any]:
    """Score one hourly MET forecast step (0 = no plow need, 1 = strong need)."""
    data = step.get("data") or {}
    instant = (data.get("instant") or {}).get("details") or {}
    hour = data.get("next_1_hours") or {}
    details = hour.get("details") or {}
    summary = hour.get("summary") or {}

    precip = _number(details.get("precipitation_amount"))
    probability = _number(details.get("probability_of_precipitation"))
    temp = _number(instant.get("air_temperature"))
    wind = _number(instant.get("wind_speed"))
    symbol = str((summary.get("symbol_code") or "")).lower()

    time = step.get("time")
    if precip is None or temp is None:
        return {
            "time": time,
            "unknown": True,
            "score": None,
            "precip_mm_h": precip,
            "probability_of_precipitation": probability,
            "temp_c": temp,
            "wind_ms": wind,
            "symbol": symbol,
            "snow_mm_h": None,
            "ice": None,
            "condition": "unknown",
        }

    snow_like = ("snow" in symbol or "sleet" in symbol) or (precip > 0 and temp <= 2.0)
    mixed = precip > 0 and not snow_like and temp <= 4.0
    snow_mm = precip if snow_like else (0.5 * precip if mixed else 0.0)
    ice = 1.0 if (temp <= 0.0 and precip >= 0.2) else (0.5 if (temp <= 1.0 and precip >= 0.5) else 0.0)
    raw = 0.7 * min(1.0, snow_mm / 1.0) + 0.5 * ice
    if precip > 0 and temp > 4.0:
        raw *= 0.2  # rain above ~4 C is not a plow trigger by itself
    if (wind or 0.0) >= 15.0:
        raw = min(1.0, raw + 0.1)  # small wind hazard term added to the score

    if snow_like:
        condition = "snow" if not mixed else "mixed"
    elif precip > 0:
        condition = "mixed" if temp <= 4.0 else "rain"
    else:
        condition = "dry"

    return {
        "time": time,
        "unknown": False,
        "score": _clamp(raw),
        "precip_mm_h": precip,
        "probability_of_precipitation": probability,
        "temp_c": temp,
        "wind_ms": wind,
        "symbol": symbol,
        "snow_mm_h": snow_mm,
        "ice": ice,
        "condition": condition,
    }


def forecast_hours(
    timeseries: Sequence[Mapping[str, Any]],
    now: datetime,
    window_hours: int = DEFAULT_WINDOW_HOURS,
) -> list[dict[str, Any]]:
    """Return up to `window_hours` hourly buckets covering [now, now + window].

    The bucket starting at or before `now` represents the current (possibly
    partial) hour; the remaining buckets are the following full hours.
    """
    if not timeseries:
        return []
    ordered = sorted(timeseries, key=lambda step: parse_iso(step["time"]))
    # Start with the forecast hour that contains `now` (the current, possibly
    # partial hour), then the following hours, so the window starts now.
    start = 0
    while start + 1 < len(ordered) and parse_iso(ordered[start + 1]["time"]) <= now:
        start += 1
    buckets = [hourly_score(step) for step in ordered[start:start + window_hours]]
    # Pad with explicit unknown hours if the response is short.
    while len(buckets) < window_hours:
        last = buckets[-1]["time"] if buckets else None
        if last is None:
            break
        nxt = parse_iso(last) + timedelta(hours=1)
        buckets.append(
            {
                "time": nxt.isoformat().replace("+00:00", "Z"),
                "unknown": True,
                "score": None,
                "precip_mm_h": None,
                "probability_of_precipitation": None,
                "temp_c": None,
                "wind_ms": None,
                "symbol": "",
                "snow_mm_h": None,
                "ice": None,
                "condition": "unknown",
            }
        )
    # Weight the bucket that contains `now` by the part of the hour still
    # remaining; later buckets are full hours. This avoids counting the
    # already-elapsed part of the current hour as full exposure.
    now_utc = parse_iso(now.isoformat()) if isinstance(now, str) else now.astimezone(timezone.utc)
    for index, bucket in enumerate(buckets):
        if index != 0:
            bucket["weight"] = 1.0
            continue
        start = parse_iso(bucket["time"])
        end = start + timedelta(hours=1)
        if start <= now_utc < end:
            bucket["weight"] = round((end - now_utc).total_seconds() / 3600.0, 6)
        else:
            bucket["weight"] = 1.0
    return buckets[:window_hours]


def _event_season_bounds(timestamp: datetime) -> tuple[datetime, datetime]:
    """Season bounds for event derivation: Nov-Mar winters, Apr-Oct summers."""
    if timestamp.month in (11, 12, 1, 2, 3):
        bounds = _winter_season_bounds(timestamp)
        if bounds is None:  # pragma: no cover - guarded by the month check
            raise ValueError("winter month outside season bounds")
        return bounds
    return (
        datetime(timestamp.year, 4, 1, tzinfo=timezone.utc),
        datetime(timestamp.year, 10, 1, tzinfo=timezone.utc),
    )


def derive_events(snapshots: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Derive plow events from per-segment last-visit snapshots.

    A transition with any increased last-visit is one event (a batch of segments
    re-plowed together is still one "1 or more" event). New segment ids are
    ignored: entering the radius is not a plow. Events are derived within each
    season (Nov-Mar winters, Apr-Oct summers); the first snapshot of a season is
    its baseline, so a plow from the previous season is not counted as a new one.
    """
    ordered = sorted(snapshots, key=lambda snap: parse_iso(snap["timestamp"]))
    seasons: dict[tuple[datetime, datetime], list[Mapping[str, Any]]] = {}
    for snap in ordered:
        seasons.setdefault(_event_season_bounds(parse_iso(snap["timestamp"])), []).append(snap)
    events: list[dict[str, Any]] = []
    for bounds in sorted(seasons):
        previous: dict[str, datetime] | None = None
        for snap in sorted(seasons[bounds], key=lambda snap: parse_iso(snap["timestamp"])):
            current = {
                str(seg_id): parse_iso(visited)
                for seg_id, visited in (snap.get("last_visit") or {}).items()
                if visited
            }
            if previous is not None and current:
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
    return events


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _gammainc_lower(a: float, x: float) -> float:
    """Regularized lower incomplete gamma P(a, x) (Numerical Recipes style)."""
    if x <= 0.0:
        return 0.0
    log_gln = math.lgamma(a)
    if x < a + 1.0:
        # Series expansion.
        ap = a
        term = 1.0 / a
        total = term
        for _ in range(1000):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        return total * math.exp(-x + a * math.log(x) - log_gln)
    # Continued fraction for Q = 1 - P.
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for index in range(1, 1000):
        an = -index * (index - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    q = math.exp(-x + a * math.log(x) - log_gln) * h
    return 1.0 - q


def _gamma_quantile(p: float, shape: float) -> float:
    """Quantile of Gamma(shape, scale=1) by bisection on the regularized gamma."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be between 0 and 1")
    if shape <= 0:
        raise ValueError("shape must be positive")
    low, high = 0.0, max(1.0, shape)
    while _gammainc_lower(shape, high) < p:
        high *= 2.0
        if high > 1e12:
            break
    for _ in range(200):
        middle = (low + high) / 2.0
        if _gammainc_lower(shape, middle) < p:
            low = middle
        else:
            high = middle
    return (low + high) / 2.0


def poisson_rate_ci(
    events: int, exposure_hours: float, confidence: float = 0.95
) -> tuple[float, float]:
    """Exact Poisson confidence interval for an event rate (Garwood/chi-square).

    Returns (low, high) events per hour. For 0 events the lower bound is 0.
    """
    if exposure_hours <= 0:
        raise ValueError("exposure_hours must be positive")
    if events < 0:
        raise ValueError("events must be non-negative")
    alpha = 1.0 - confidence
    low = 0.0 if events == 0 else _gamma_quantile(alpha / 2.0, events) / exposure_hours
    high = _gamma_quantile(1.0 - alpha / 2.0, events + 1) / exposure_hours
    return low, high


def _winter_season_bounds(timestamp: datetime) -> tuple[datetime, datetime] | None:
    """Return (Nov 1, Apr 1) bounds for a Nov-Mar timestamp, else None."""
    if timestamp.month not in (11, 12, 1, 2, 3):
        return None
    season_year = timestamp.year if timestamp.month >= 11 else timestamp.year - 1
    return (
        datetime(season_year, 11, 1, tzinfo=timezone.utc),
        datetime(season_year + 1, 4, 1, tzinfo=timezone.utc),
    )


def _global_exposure(snapshots: Sequence[Mapping[str, Any]]) -> float:
    first_times = [
        parse_iso(v) for v in (snapshots[0].get("last_visit") or {}).values() if v
    ]
    first_baseline = max(first_times) if first_times else parse_iso(snapshots[0]["timestamp"])
    last_seen = parse_iso(snapshots[-1]["timestamp"])
    return max(0.0, (last_seen - first_baseline).total_seconds() / 3600.0)


def _seasonal_winter_exposure(snapshots: Sequence[Mapping[str, Any]]) -> float:
    """Sum exposure within each Nov-Mar season, excluding Apr-Oct between seasons."""
    seasons: dict[tuple[datetime, datetime], list[Mapping[str, Any]]] = {}
    for snap in snapshots:
        bounds = _winter_season_bounds(parse_iso(snap["timestamp"]))
        if bounds is not None:
            seasons.setdefault(bounds, []).append(snap)
    total = 0.0
    for bounds in sorted(seasons):
        season_snaps = sorted(seasons[bounds], key=lambda snap: parse_iso(snap["timestamp"]))
        first_times = [
            parse_iso(v) for v in (season_snaps[0].get("last_visit") or {}).values() if v
        ]
        first_baseline = (
            max(first_times) if first_times else parse_iso(season_snaps[0]["timestamp"])
        )
        # Clip the baseline to the season start so the previous summer/autumn
        # cannot contribute exposure to the new winter.
        baseline = max(first_baseline, bounds[0])
        last_seen = parse_iso(season_snaps[-1]["timestamp"])
        total += max(0.0, (last_seen - baseline).total_seconds() / 3600.0)
    return total


def historical_base_rate(
    snapshots: Sequence[Mapping[str, Any]],
    winter_only: bool = True,
) -> dict[str, Any]:
    """Estimate the historical P(1+ plow in 12 h) from last-visit snapshots.

    Exposure runs from the oldest recorded last-visit (the baseline plow before
    the first snapshot) to the last snapshot, so dry periods count as no-event
    exposure. By default only Nov-Mar snapshots enter the rate and exposure is
    summed per winter season, so the Apr-Oct gap between seasons is excluded.
    Events are per-transition increases in any segment's last visit. Set
    winter_only=False to include every snapshot with a single exposure span.
    """
    ordered_all = sorted(snapshots, key=lambda snap: parse_iso(snap["timestamp"]))
    use_winter = False
    if winter_only:
        winter = [
            snap
            for snap in ordered_all
            if parse_iso(snap["timestamp"]).month in (11, 12, 1, 2, 3)
        ]
        use_winter = len(winter) >= 2
        ordered = winter if use_winter else ordered_all
    else:
        ordered = ordered_all
    if not ordered:
        return {
            "snapshots": 0,
            "events": 0,
            "exposure_hours": 0.0,
            "rate_per_hour": 0.0,
            "probability_12h": 0.0,
            "probability_12h_range": [0.0, 0.0],
            "usable": False,
            "note": "no history",
            "ci_method": "not available",
        }
    exposure_hours = (
        _seasonal_winter_exposure(ordered) if use_winter else _global_exposure(ordered)
    )
    events = derive_events(ordered)
    rate = len(events) / exposure_hours if exposure_hours > 0 else 0.0
    prob_12h = 1.0 - math.exp(-rate * 12.0) if rate > 0 else 0.0

    # Exact Poisson (Garwood) 95% CI for the rate; transform to 12 h.
    if exposure_hours > 0:
        low_rate, high_rate = poisson_rate_ci(len(events), exposure_hours)
        low = 1.0 - math.exp(-low_rate * 12.0)
        high = 1.0 - math.exp(-high_rate * 12.0)
        ci_method = "exact Poisson 95%"
    else:
        low = high = 0.0
        ci_method = "not available"

    return {
        "snapshots": len(ordered),
        "events": len(events),
        "event_times": [event["timestamp"] for event in events],
        "exposure_hours": round(exposure_hours, 1),
        "rate_per_hour": rate,
        "probability_12h": prob_12h,
        "probability_12h_range": [low, high],
        "ci_method": ci_method,
        "usable": exposure_hours > 0 and len(ordered) > 1,
        "note": (
            f"{len(events)} plow event(s) in {exposure_hours:.0f} h; "
            f"baseline {prob_12h:.1%} per 12 h"
            if exposure_hours > 0
            else "history too short"
        ),
    }


def recent_status_factor(hours_since_last_plow: float | None, max_score: float) -> float:
    """Downgrade slightly when a plow was very recent and the weather is mild."""
    if hours_since_last_plow is None:
        return 1.0
    if hours_since_last_plow < 3.0 and max_score < RECENT_SCORE_COLD:
        return RECENT_FACTOR_COLD
    if hours_since_last_plow < RECENT_WINDOW_H and max_score < RECENT_SCORE_MILD:
        return RECENT_FACTOR_MILD
    return 1.0


def _normalization_from_entries(
    entries: Sequence[Mapping[str, Any]],
    beta: float,
) -> tuple[float, str, bool]:
    """Mean exp(beta*score) from winter forecast-log entries, held back until enough history.

    Only Nov-Mar entries are used: the base rate is winter-only, so summer
    forecasts must not lower the divisor and inflate next winter's predictions.

    Returns (multiplier, note, held_back). One stormy run must not cancel a
    current storm; the divisor needs a couple of weeks of forecasts (or a
    historical-weather backfill) before it is trusted.
    """
    if not entries:
        return 1.0, "no forecast history", False
    entries = [
        entry
        for entry in entries
        if entry.get("generated_at")
        and parse_iso(entry["generated_at"]).month in WINTER_MONTHS
    ]
    if not entries:
        return 1.0, "held back: no winter forecast history", True
    times: list[datetime] = []
    scores: list[float] = []
    for entry in entries:
        generated = entry.get("generated_at")
        if generated:
            times.append(parse_iso(generated))
        for hour in entry.get("hours", []):
            if hour.get("unknown"):
                continue
            score = hour.get("score")
            if score is not None:
                scores.append(float(score))
    if not scores:
        return 1.0, "held back: forecast history has no scored hours", True
    span_days = (
        (max(times) - min(times)).total_seconds() / 86400.0 if times else 0.0
    )
    if len(entries) < MIN_NORMALIZATION_ENTRIES or span_days < MIN_NORMALIZATION_DAYS:
        return 1.0, (
            f"held back: {len(entries)} forecasts/{span_days:.1f} d "
            f"(min {MIN_NORMALIZATION_ENTRIES}/{MIN_NORMALIZATION_DAYS} d); "
            "backfill historical weather recommended"
        ), True
    mean_multiplier = sum(math.exp(beta * score) for score in scores) / len(scores)
    if not math.isfinite(mean_multiplier) or mean_multiplier <= 0:
        return 1.0, "held back: normalization history invalid; using 1.00", True
    return mean_multiplier, f"applied over {len(entries)} forecasts/{span_days:.1f} d", False


def predict(
    snapshots: Sequence[Mapping[str, Any]],
    hours: Sequence[Mapping[str, Any]],
    now: datetime,
    beta: float = DEFAULT_BETA,
    hours_since_last_plow: float | None = None,
    weather_history_entries: Sequence[Mapping[str, Any]] | None = None,
    snow_since_last_plow_mm: float | None = None,
) -> dict[str, Any]:
    """Estimate P(1+ plow in the next 12 h) and the hourly cumulative curve.

    Hourly hazard: lambda_i = mu * exp(beta * score_i) * recent_factor *
    weather_normalization * hour_weight, where mu is the historical event rate
    per hour and weather_normalization is the historical mean of
    exp(beta*score). Dividing by it makes dry hours fall below the all-weather
    base rate instead of only raising the forecast. The normalization is held
    back until the forecast log has MIN_NORMALIZATION_ENTRIES entries spanning
    MIN_NORMALIZATION_DAYS (or a historical-weather backfill); a single stormy
    run must not cancel a current storm. The cumulative probability is
    1 - exp(-sum(lambda)). beta is a prior, not a fitted coefficient.
    An empty forecast raises ValueError.
    """
    now = parse_iso(now.isoformat()) if isinstance(now, str) else now.astimezone(timezone.utc)
    base = historical_base_rate(snapshots)
    if base["usable"]:
        rate = base["rate_per_hour"]
        base_prob = base["probability_12h"]
        history_note = base["note"]
    else:
        rate = -math.log(1.0 - DEFAULT_BASE_RATE_12H) / 12.0
        base_prob = DEFAULT_BASE_RATE_12H
        history_note = f"no usable history; using prior {DEFAULT_BASE_RATE_12H:.0%} per 12 h"

    buckets = list(hours)[:DEFAULT_WINDOW_HOURS]
    if not buckets:
        raise ValueError("forecast contains no hours")
    weights = [max(0.0, min(1.0, float(hour.get("weight", 1.0)))) for hour in buckets]
    known = [float(h["score"]) for h in buckets if not h.get("unknown") and h.get("score") is not None]
    fill = sum(known) / len(known) if known else 0.0
    unknown_count = sum(1 for h in buckets if h.get("unknown"))
    if unknown_count > MAX_UNKNOWN_FILL:
        completeness = "low"
        effective = [0.0 if h.get("unknown") else float(h["score"]) for h in buckets]
    elif unknown_count:
        completeness = "partial"
        effective = [fill if h.get("unknown") else float(h["score"]) for h in buckets]
    else:
        completeness = "ok"
        effective = [float(h["score"]) for h in buckets]

    if weather_history_entries:
        mean_multiplier, normalization_note, normalization_held = (
            _normalization_from_entries(weather_history_entries, beta)
        )
    else:
        mean_multiplier, normalization_note, normalization_held = (
            1.0,
            "no forecast history",
            False,
        )

    max_score = max(effective) if effective else 0.0
    factor = recent_status_factor(hours_since_last_plow, max_score)

    hazards: list[float] = []
    cumulative: list[dict[str, Any]] = []
    running = 0.0
    for index, (hour, score, weight) in enumerate(zip(buckets, effective, weights), start=1):
        hazard = rate * math.exp(beta * score) * factor / mean_multiplier * weight
        hazards.append(hazard)
        running += hazard
        cumulative.append(
            {"hour": index, "probability": 1.0 - math.exp(-running), "weight": weight}
        )

    probability_12h = cumulative[-1]["probability"] if cumulative else 0.0
    weather_ratio = probability_12h / base_prob if base_prob > 0 else None

    reasons = [
        f"{base['events']} plow event(s) in {base['exposure_hours']:.0f} h of history "
        f"(base rate {base_prob:.1%} per 12 h; {base.get('ci_method', 'exact Poisson 95%')})",
        f"peak weather score {max_score:.2f} with beta={beta:.1f}",
        f"recent-status factor {factor:.2f}",
        f"{len(buckets) - unknown_count}/{len(buckets)} hours with precipitation data",
    ]
    if normalization_held:
        reasons.append(f"weather normalization {normalization_note}")
    elif abs(mean_multiplier - 1.0) > 1e-12:
        reasons.append(
            f"weather normalization x{mean_multiplier:.2f} ({normalization_note})"
        )
    else:
        reasons.append("weather normalization 1.00 (no forecast history)")
    if weights and weights[0] < 1.0 - 1e-9:
        reasons.append(f"current hour weighted {weights[0]:.2f} (partially elapsed)")
    if unknown_count > MAX_UNKNOWN_FILL:
        reasons.append("more than 3 unknown hours: using the base rate for those hours")
    elif unknown_count:
        reasons.append(f"unknown hours filled with the mean known score ({fill:.2f})")
    if snow_since_last_plow_mm is not None:
        reasons.append(
            "forecast snow since last plow "
            f"{snow_since_last_plow_mm:.1f} mm "
            "(observed snow depth/past precipitation is not in the current data sources)"
        )

    return {
        "probability_12h": probability_12h,
        "cumulative": cumulative,
        "hazards": hazards,
        "base_rate": base,
        "history_note": history_note,
        "beta": beta,
        "recent_factor": factor,
        "weather_normalization": mean_multiplier,
        "weather_normalization_held_back": normalization_held,
        "weather_ratio": weather_ratio,
        "max_score": max_score,
        "unknown_hours": unknown_count,
        "data_completeness": completeness,
        "hours_since_last_plow": hours_since_last_plow,
        "snow_since_last_plow_mm": snow_since_last_plow_mm,
        "reasons": reasons,
    }