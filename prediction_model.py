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
        raw = min(1.0, raw + 0.1)  # hazard/constraint note, not extra plow need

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
    return buckets[:window_hours]


def derive_events(snapshots: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Derive plow events from per-segment last-visit snapshots.

    A transition with any increased last-visit is one event (a batch of segments
    re-plowed together is still one "1 or more" event). New segment ids are
    ignored: entering the radius is not a plow.
    """
    ordered = sorted(snapshots, key=lambda snap: parse_iso(snap["timestamp"]))
    events: list[dict[str, Any]] = []
    previous: dict[str, datetime] | None = None
    for snap in ordered:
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


def historical_base_rate(snapshots: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Estimate the historical P(1+ plow in 12 h) from last-visit snapshots.

    Exposure runs from the oldest recorded last-visit (the baseline plow before
    the first snapshot) to the last snapshot, so dry periods count as no-event
    exposure. Events are per-transition increases in any segment's last visit.
    """
    ordered = sorted(snapshots, key=lambda snap: parse_iso(snap["timestamp"]))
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
        }

    events = derive_events(ordered)
    first_times = [
        parse_iso(v) for v in (ordered[0].get("last_visit") or {}).values() if v
    ]
    first_baseline = max(first_times) if first_times else parse_iso(ordered[0]["timestamp"])
    last_seen = parse_iso(ordered[-1]["timestamp"])
    exposure_hours = max(0.0, (last_seen - first_baseline).total_seconds() / 3600.0)
    rate = len(events) / exposure_hours if exposure_hours > 0 else 0.0
    prob_12h = 1.0 - math.exp(-rate * 12.0) if rate > 0 else 0.0

    # Poisson-style sensitivity: +/- 2 events around the observation.
    low_rate = max(0.0, len(events) - 2) / exposure_hours if exposure_hours > 0 else 0.0
    high_rate = (len(events) + 2) / exposure_hours if exposure_hours > 0 else 0.0
    low = 1.0 - math.exp(-low_rate * 12.0) if low_rate > 0 else 0.0
    high = 1.0 - math.exp(-high_rate * 12.0) if high_rate > 0 else 0.0

    return {
        "snapshots": len(ordered),
        "events": len(events),
        "event_times": [event["timestamp"] for event in events],
        "exposure_hours": round(exposure_hours, 1),
        "rate_per_hour": rate,
        "probability_12h": prob_12h,
        "probability_12h_range": [low, high],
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


def predict(
    snapshots: Sequence[Mapping[str, Any]],
    hours: Sequence[Mapping[str, Any]],
    now: datetime,
    beta: float = DEFAULT_BETA,
    hours_since_last_plow: float | None = None,
) -> dict[str, Any]:
    """Estimate P(1+ plow in the next 12 h) and the hourly cumulative curve.

    Hourly hazard: lambda_i = mu * exp(beta * score_i) * recent_factor, where
    mu is the historical event rate per hour. The cumulative probability is
    1 - exp(-sum(lambda)). beta is a prior, not a fitted coefficient.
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

    max_score = max(effective) if effective else 0.0
    factor = recent_status_factor(hours_since_last_plow, max_score)

    hazards: list[float] = []
    cumulative: list[dict[str, Any]] = []
    running = 0.0
    for index, (hour, score) in enumerate(zip(buckets, effective), start=1):
        hazard = rate * math.exp(beta * score) * factor
        hazards.append(hazard)
        running += hazard
        cumulative.append({"hour": index, "probability": 1.0 - math.exp(-running)})

    probability_12h = cumulative[-1]["probability"] if cumulative else 0.0
    weather_ratio = probability_12h / base_prob if base_prob > 0 else None

    reasons = [
        f"{base['events']} plow event(s) in {base['exposure_hours']:.0f} h of history "
        f"(base rate {base_prob:.1%} per 12 h)",
        f"peak weather score {max_score:.2f} with beta={beta:.1f}",
        f"recent-status factor {factor:.2f}",
        f"{len(buckets) - unknown_count}/{len(buckets)} hours with precipitation data",
    ]
    if unknown_count > MAX_UNKNOWN_FILL:
        reasons.append("more than 3 unknown hours: using the base rate for those hours")
    elif unknown_count:
        reasons.append(f"unknown hours filled with the mean known score ({fill:.2f})")

    return {
        "probability_12h": probability_12h,
        "cumulative": cumulative,
        "hazards": hazards,
        "base_rate": base,
        "history_note": history_note,
        "beta": beta,
        "recent_factor": factor,
        "weather_ratio": weather_ratio,
        "max_score": max_score,
        "unknown_hours": unknown_count,
        "data_completeness": completeness,
        "hours_since_last_plow": hours_since_last_plow,
        "reasons": reasons,
    }