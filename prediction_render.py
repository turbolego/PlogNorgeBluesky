"""Render the self-contained 12-hour prediction page (inline CSS/SVG)."""

from __future__ import annotations

import html
import math
from datetime import datetime, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo

CHART_W, CHART_H = 880, 400
CHART_LEFT, CHART_RIGHT, CHART_TOP, CHART_BOTTOM = 72, 28, 38, 64
BARS_W, BARS_H = 880, 230
BARS_LEFT, BARS_RIGHT, BARS_TOP, BARS_BOTTOM = 72, 28, 34, 58


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _parse(iso: str) -> datetime:
    dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _tz(payload: Mapping[str, Any]) -> ZoneInfo:
    return ZoneInfo(payload["location"].get("timezone", "Europe/Oslo"))


def _local(iso: str, tz: ZoneInfo) -> datetime:
    return _parse(iso).astimezone(tz)


def _clock(iso: str, tz: ZoneInfo) -> str:
    return _local(iso, tz).strftime("%H:%M")


def _day_time(iso: str, tz: ZoneInfo) -> str:
    local = _local(iso, tz)
    return f"{local.day}. {local:%B %Y}, {local:%H:%M}"


def _pct(value: float, decimals: int = 0) -> str:
    return f"{value * 100:.{decimals}f}%"


def _num(value: float | None, decimals: int = 1, suffix: str = "") -> str:
    return "—" if value is None else f"{value:.{decimals}f}{suffix}"


def _hex_name(color: str) -> str:
    return {
        "#ff0000": "red",
        "#3333ff": "blue",
        "#33ff00": "green",
    }.get(str(color).lower(), str(color))


def _line_path(points: list[tuple[float, float]], sx, sy) -> str:
    return "M " + " L ".join(f"{sx(h):.2f} {sy(p):.2f}" for h, p in points)


def _probability_chart(
    prediction: Mapping[str, Any],
    base_rate: Mapping[str, Any],
    tz: ZoneInfo,
) -> str:
    rate = float(base_rate.get("rate_per_hour") or 0.0)
    probability = float(prediction["probability_12h"])
    cumulative = prediction.get("cumulative") or []
    points = [(0.0, 0.0)] + [
        (float(point["hour"]), float(point["probability"])) for point in cumulative
    ]
    base_points = [(0.0, 0.0)] + [
        (float(hour), 1.0 - math.exp(-rate * hour)) for hour in range(1, 13)
    ]

    width, height = CHART_W, CHART_H
    left, right, top, bottom = CHART_LEFT, CHART_RIGHT, CHART_TOP, CHART_BOTTOM
    plot_w = width - left - right
    plot_h = height - top - bottom

    def sx(hour: float) -> float:
        return left + (hour / 12.0) * plot_w

    def sy(prob: float) -> float:
        return top + (1.0 - max(0.0, min(1.0, prob))) * plot_h

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Cumulative probability of at least one plow over the next 12 hours: '
        f'{_pct(probability)} at 12 hours.">'
    ]

    # Horizontal grid + y-axis labels.
    for pct in range(0, 101, 20):
        prob = pct / 100.0
        y = sy(prob)
        parts.append(
            f'<line class="grid" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"/>'
        )
        parts.append(
            f'<text class="axis-label" x="{left - 12}" y="{y + 4:.1f}" text-anchor="end">{pct}%</text>'
        )

    # Vertical grid + x-axis labels.
    for hour in (0, 3, 6, 9, 12):
        x = sx(hour)
        parts.append(
            f'<line class="grid" x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{top + plot_h}"/>'
        )
        parts.append(
            f'<text class="axis-label" x="{x:.1f}" y="{top + plot_h + 24}" text-anchor="middle">{hour}h</text>'
        )

    parts.append(
        f'<text class="axis-title" x="{left + plot_w / 2:.1f}" y="{height - 18}" text-anchor="middle">Hours ahead</text>'
    )
    parts.append(
        f'<text class="axis-title" transform="translate(18 {top + plot_h / 2:.1f}) rotate(-90)" text-anchor="middle">'
        f'Cumulative chance of 1+ plow</text>'
    )

    # Historical base-rate-only curve (dashed).
    base_d = _line_path(base_points, sx, sy)
    parts.append(
        f'<path class="base-line" d="{base_d}"/>'
    )
    if rate > 0:
        label_y = sy(1.0 - math.exp(-rate * 12)) - 8
        parts.append(
            f'<text class="series-label" x="{left + 8}" y="{label_y:.1f}">'
            f'Historical base rate: {_pct(1.0 - math.exp(-rate * 12), 1)}</text>'
        )

    # Area + line for the forecast-adjusted curve.
    area_d = _line_path(points, sx, sy)
    area_d += (
        f" L {sx(12):.2f} {sy(0):.2f} L {sx(0):.2f} {sy(0):.2f} Z"
    )
    parts.append(f'<path class="area" d="{area_d}"/>')
    parts.append(f'<path class="data-line" d="{_line_path(points, sx, sy)}"/>')

    # 12 h marker.
    x12, y12 = sx(12), sy(probability)
    parts.append(f'<circle class="marker" cx="{x12:.1f}" cy="{y12:.1f}" r="4.5"/>')
    label_x = min(max(x12 - 10, left + 4), width - right - 120)
    parts.append(
        f'<text class="marker-label" x="{label_x:.1f}" y="{y12 - 12:.1f}" '
        f'text-anchor="{"end" if label_x > left + 120 else "start"}">'
        f'{_pct(probability)} at 12 h</text>'
    )

    parts.append("</svg>")
    return "".join(parts)


def _score_bars(hours: list[Mapping[str, Any]], tz: ZoneInfo) -> str:
    width, height = BARS_W, BARS_H
    left, right, top, bottom = BARS_LEFT, BARS_RIGHT, BARS_TOP, BARS_BOTTOM
    plot_w = width - left - right
    plot_h = height - top - bottom
    count = max(1, len(hours))
    slot = plot_w / count
    bar_w = min(42.0, slot * 0.62)

    def sx(index: int) -> float:
        return left + slot * (index + 0.5)

    def sy(score: float) -> float:
        return top + (1.0 - max(0.0, min(1.0, score))) * plot_h

    parts = [
        f'<svg class="chart bars" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Forecast snow and ice need by hour, from 0 to 1.">'
    ]

    for pct in (0, 50, 100):
        prob = pct / 100.0
        y = sy(prob)
        parts.append(
            f'<line class="grid" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}"/>'
        )
        parts.append(
            f'<text class="axis-label" x="{left - 12}" y="{y + 4:.1f}" text-anchor="end">{pct}%</text>'
        )

    parts.append(
        f'<line class="reference" x1="{left}" y1="{sy(0.5):.1f}" x2="{width - right}" y2="{sy(0.5):.1f}"/>'
    )
    parts.append(
        f'<text class="series-label" x="{left + 4}" y="{sy(0.5) - 6:.1f}">0.5</text>'
    )

    for index, hour in enumerate(hours[:count]):
        score = hour.get("score")
        unknown = bool(hour.get("unknown"))
        value = 0.0 if score is None else float(score)
        x = left + slot * index + (slot - bar_w) / 2.0
        y = sy(value)
        if unknown:
            fill = "#e2e8f0"
            stroke = "#94a3b8"
        elif value >= 0.8:
            fill, stroke = "#1e3a8a", "#1e3a8a"
        elif value >= 0.5:
            fill, stroke = "#2563eb", "#2563eb"
        elif value >= 0.2:
            fill, stroke = "#60a5fa", "#2563eb"
        else:
            fill, stroke = "#bfdbfe", "#60a5fa"
        parts.append(
            f'<rect class="bar" x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" '
            f'height="{top + plot_h - y:.1f}" fill="{fill}" stroke="{stroke}"/>'
        )
        label = _clock(hour["time"], tz)
        parts.append(
            f'<text class="axis-label small" x="{sx(index):.1f}" y="{top + plot_h + 20}" '
            f'text-anchor="middle">{label}</text>'
        )

    parts.append(
        f'<text class="axis-title" x="{left + plot_w / 2:.1f}" y="{height - 16}" text-anchor="middle">'
        f'Hour (local time; 0 h = current hour)</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def _score_bar(score: float | None) -> str:
    if score is None:
        return '<span class="score unknown">—</span>'
    value = max(0.0, min(1.0, float(score)))
    return (
        '<span class="score"><span class="score-track">'
        f'<span class="score-fill" style="width:{value * 100:.1f}%"></span>'
        '</span>'
        f'<span class="score-value">{value:.2f}</span></span>'
    )


def render_html(payload: Mapping[str, Any]) -> str:
    """Return the complete prediction page as a string."""
    tz = _tz(payload)
    generated = _parse(payload["generated_at"])
    current = payload["current"]
    forecast = payload["forecast"]
    prediction = payload["prediction"]
    base_rate = prediction["base_rate"]
    history = payload.get("history", {})
    hours = list(forecast.get("hours") or [])

    last_plow = current.get("last_plow")
    last_plow_text = _day_time(last_plow, tz) if last_plow else "no recorded plow"
    age = current.get("hours_since_last_plow")
    age_text = f" ({age:.1f} hours ago)" if age is not None else ""
    oldest = current.get("oldest_plow")
    oldest_text = _day_time(oldest, tz) if oldest else "—"

    color_counts = current.get("color_counts") or {}
    color_text = ", ".join(
        f"{count} {_hex_name(hex_color)}" for hex_color, count in sorted(color_counts.items())
    ) or "—"

    peak_score = float(prediction.get("max_score") or 0.0)
    total_precip = sum(
        float(h["precip_mm_h"])
        for h in hours
        if h.get("precip_mm_h") is not None and not h.get("unknown")
    )
    temps = [
        float(h["temp_c"])
        for h in hours
        if h.get("temp_c") is not None and not h.get("unknown")
    ]
    min_temp = min(temps) if temps else None
    snow_total = sum(
        float(h["snow_mm_h"])
        for h in hours
        if h.get("snow_mm_h") is not None and not h.get("unknown")
    )

    base_prob = float(base_rate.get("probability_12h") or 0.0)
    base_low, base_high = (base_rate.get("probability_12h_range") or [base_prob, base_prob])
    weather_ratio = prediction.get("weather_ratio")
    ratio_text = f"×{weather_ratio:.1f}" if weather_ratio else "—"
    recent_factor = float(prediction.get("recent_factor") or 1.0)
    beta = float(prediction.get("beta") or 0.0)
    completeness = str(prediction.get("data_completeness") or "ok")
    unknown_hours = int(prediction.get("unknown_hours") or 0)

    validation = payload.get("validation") or {}
    validation_status = str(validation.get("status") or "insufficient_data")
    validation_label = {
        "validated": "Validated",
        "experimental": "Experimental",
        "insufficient_data": "Experimental",
    }.get(validation_status, "Experimental")
    validation_class = "good" if validation_status == "validated" else "warn"
    scored = int(validation.get("scored") or 0)
    pending = int(validation.get("pending") or 0)
    min_samples = int(validation.get("min_samples") or 20)
    brier_weather = validation.get("brier_weather")
    brier_baseline = validation.get("brier_baseline")
    beats = validation.get("beats_baseline")
    brier_weather_text = f"{float(brier_weather):.4f}" if brier_weather is not None else "—"
    brier_baseline_text = f"{float(brier_baseline):.4f}" if brier_baseline is not None else "—"
    beats_text = "Yes" if beats is True else "No" if beats is False else "—"
    span_days = float(validation.get("span_days") or 0.0)
    brier_difference = validation.get("brier_difference")
    bootstrap_ci = validation.get("bootstrap_ci") or [None, None]
    full_season = bool(validation.get("full_season"))
    ci_excludes_zero = validation.get("ci_excludes_zero")
    min_validation_days = int(validation.get("min_validation_days") or 150)
    windows_by_month = validation.get("windows_by_month") or {}
    min_windows_per_month = int(validation.get("min_windows_per_month") or 5)
    monthly_bits = []
    for month, name in ((11, "Nov"), (12, "Dec"), (1, "Jan"), (2, "Feb"), (3, "Mar")):
        count = windows_by_month.get(str(month), windows_by_month.get(month, 0))
        monthly_bits.append(f"{name} {count}")
    monthly_text = " · ".join(monthly_bits)
    diff_text = (
        f"{float(brier_difference):+.4f}" if brier_difference is not None else "—"
    )
    if (
        isinstance(bootstrap_ci, (list, tuple))
        and len(bootstrap_ci) == 2
        and bootstrap_ci[0] is not None
        and bootstrap_ci[1] is not None
    ):
        ci_text = f"[{float(bootstrap_ci[0]):.4f}, {float(bootstrap_ci[1]):.4f}]"
    else:
        ci_text = "—"
    full_text = "Yes" if full_season else "No"
    ci_zero_text = "Yes" if ci_excludes_zero is True else "No" if ci_excludes_zero is False else "—"
    requirements = (
        f"Validation requires a full season ({min_validation_days} d scored span across "
        f"Nov-Mar with at least {min_windows_per_month} windows in each month) and a "
        "bootstrap 95% CI for the Brier difference that excludes zero."
    )
    if validation_status == "validated":
        validation_note = (
            f"The weather model beats the constant-rate baseline on {scored} settled windows "
            f"(Brier {brier_weather_text} vs {brier_baseline_text}); {requirements}"
        )
    elif validation_status == "experimental":
        validation_note = (
            f"The weather model has not yet met the full-season/CI bar on {scored} "
            f"settled windows (Brier {brier_weather_text} vs {brier_baseline_text}). "
            f"{requirements}"
        )
    else:
        validation_note = (
            f"No settled prediction outcomes yet ({scored} scored, {pending} pending); "
            f"predictions are logged and scored when their window ends. {requirements}"
        )
    data_source = payload.get("data_source") or {}
    data_age = data_source.get("last_visit_age_hours")
    data_host = str(data_source.get("base_url", "")).split("://", 1)[-1].split("/", 1)[0]
    data_warning = ""
    if data_age is not None and float(data_age) > 24:
        data_warning += (
            " The last PlogNorge visit is more than 24 h old; if snow is forecast, "
            "confirm the feed is updating before trusting the base rate."
        )
    if "qa" in data_host.lower():
        data_warning += " The configured PlogNorge host contains 'qa' — verify it is the production feed."
    data_fetched = _day_time(str(data_source.get("fetched_at")), tz) if data_source.get("fetched_at") else "—"
    data_last = _day_time(str(data_source.get("last_visit")), tz) if data_source.get("last_visit") else "—"
    data_age_text = f"{float(data_age):.1f} h ago" if data_age is not None else "—"

    reasons = "".join(f"<li>{_esc(reason)}</li>" for reason in prediction.get("reasons") or [])

    rows = []
    for index, hour in enumerate(hours[:12]):
        local = _clock(hour["time"], tz)
        symbol = html.escape(str(hour.get("symbol") or "—"))
        condition = html.escape(str(hour.get("condition") or "unknown"))
        rows.append(
            "<tr>"
            f"<td>{local}</td>"
            f"<td><code>{symbol}</code></td>"
            f"<td>{condition}</td>"
            f"<td>{_num(hour.get('precip_mm_h'), 2, ' mm')}</td>"
            f"<td>{_num(hour.get('temp_c'), 1, ' °C')}</td>"
            f"<td>{_score_bar(hour.get('score'))}</td>"
            f"<td>{float(hour.get('weight', 1.0)):.2f}</td>"
            "</tr>"
        )

    segment_rows = []
    for segment in current.get("segments") or []:
        segment_rows.append(
            "<tr>"
            f"<td>{_esc(segment.get('id'))}</td>"
            f"<td><span class=\"swatch\" style=\"background:{_esc(segment.get('color'))}\"></span> "
            f"<code>{_esc(segment.get('color'))}</code></td>"
            f"<td>{_day_time(segment.get('last_visit'), tz) if segment.get('last_visit') else '—'}</td>"
            f"<td>{_num(segment.get('distance_m'), 1, ' m')}</td>"
            "</tr>"
        )

    map_url = current.get("map_url") or "#"
    generated_text = _day_time(payload["generated_at"], tz)
    window_start = _day_time(payload["window"]["start"], tz)
    window_end = _day_time(payload["window"]["end"], tz)

    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Snowplow prediction — next 12 h — {_esc(payload['location']['name'])}</title>
<style>
  :root {{
    --bg: #f1f5f9; --card: #ffffff; --ink: #0f172a; --muted: #475569;
    --line: #cbd5e1; --blue: #1d4ed8; --blue-light: #dbeafe; --accent: #0369a1;
    --warn: #b45309; --bad: #b91c1c; --good: #15803d;
    --shadow: 0 10px 30px rgba(15, 23, 42, .08);
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #0b1220; --card: #111a2e; --ink: #e2e8f0; --muted: #94a3b8;
      --line: #334155; --blue: #93c5fd; --blue-light: #1e3a8a; --accent: #7dd3fc;
      --warn: #fbbf24; --bad: #fca5a5; --good: #86efac;
      --shadow: 0 10px 30px rgba(0, 0, 0, .35);
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; background: var(--bg); color: var(--ink);
    font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  }}
  main {{ max-width: 980px; margin: 0 auto; padding: 28px 18px 48px; }}
  h1 {{ font-size: clamp(1.4rem, 2.4vw, 2rem); margin: 0 0 4px; }}
  h2 {{ font-size: 1.12rem; margin: 0 0 12px; }}
  h3 {{ font-size: 1rem; margin: 20px 0 8px; }}
  p {{ margin: 8px 0; }}
  .muted {{ color: var(--muted); }}
  .small {{ font-size: .86rem; }}
  .card {{
    background: var(--card); border: 1px solid var(--line); border-radius: 16px;
    padding: 20px; box-shadow: var(--shadow); margin: 16px 0;
  }}
  .hero {{
    background: linear-gradient(135deg, var(--blue-light), transparent 60%);
  }}
  .probability {{
    font-size: clamp(3rem, 9vw, 5.2rem); line-height: 1; font-weight: 800;
    letter-spacing: -.03em; color: var(--blue); margin: 4px 0;
  }}
  .probability-label {{ font-size: 1.1rem; font-weight: 600; }}
  .meta {{
    display: flex; flex-wrap: wrap; gap: 8px 18px; margin-top: 12px;
    color: var(--muted); font-size: .92rem;
  }}
  .meta strong {{ color: var(--ink); }}
  .legend {{
    display: flex; flex-wrap: wrap; gap: 16px; align-items: center;
    margin: 6px 0 2px; color: var(--muted); font-size: .88rem;
  }}
  .legend .swatch-inline {{
    display: inline-block; width: 26px; height: 0; border-top: 3px solid var(--blue);
    vertical-align: middle; margin-right: 6px;
  }}
  .legend .swatch-base {{
    display: inline-block; width: 26px; height: 0; border-top: 3px dashed #64748b;
    vertical-align: middle; margin-right: 6px;
  }}
  .chart {{ width: 100%; height: auto; display: block; margin: 8px 0 0; }}
  .grid {{ stroke: var(--line); stroke-width: 1; stroke-dasharray: 2 4; }}
  .axis-label {{ fill: var(--muted); font-size: 12px; }}
  .axis-label.small {{ font-size: 10px; }}
  .axis-title {{ fill: var(--muted); font-size: 13px; }}
  .series-label {{ fill: var(--muted); font-size: 12px; }}
  .marker-label {{
    fill: var(--ink); font-size: 14px; font-weight: 700;
    paint-order: stroke; stroke: var(--card); stroke-width: 4px;
  }}
  .data-line {{ fill: none; stroke: var(--blue); stroke-width: 2.6; stroke-linejoin: round; }}
  .base-line {{
    fill: none; stroke: #64748b; stroke-width: 1.6; stroke-dasharray: 6 5;
  }}
  .area {{ fill: var(--blue); opacity: .14; }}
  .marker {{ fill: var(--blue); stroke: var(--card); stroke-width: 2; }}
  .bar {{ stroke-width: 1; }}
  .reference {{ stroke: var(--muted); stroke-width: 1; stroke-dasharray: 3 4; }}
  .grid-wrap {{ overflow-x: auto; }}
  .grid-wrap .chart {{ min-width: 640px; }}
  .grid-two {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 16px;
  }}
  .kv {{ display: grid; grid-template-columns: auto 1fr; gap: 4px 14px; margin: 0; }}
  .kv dt {{ color: var(--muted); }}
  .kv dd {{ margin: 0; text-align: right; font-weight: 600; }}
  .swatch {{
    display: inline-block; width: 14px; height: 14px; border-radius: 4px;
    border: 1px solid rgba(15, 23, 42, .25); vertical-align: -2px; margin-right: 5px;
  }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 10px; font-size: .9rem; }}
  th, td {{ text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--line); }}
  th {{ color: var(--muted); font-weight: 600; }}
  tbody tr:last-child td {{ border-bottom: 0; }}
  td {{ vertical-align: middle; }}
  code {{ font-size: .88em; }}
  .score {{
    display: inline-flex; align-items: center; gap: 7px; vertical-align: middle;
  }}
  .score-track {{
    position: relative; display: inline-block; width: 74px; height: 14px;
    background: var(--bg); border: 1px solid var(--line); border-radius: 999px;
    overflow: hidden;
  }}
  .score-fill {{
    position: absolute; left: 0; top: 0; bottom: 0; background: var(--blue);
    opacity: .55;
  }}
  .score-value {{
    font-size: .78rem; min-width: 30px; text-align: right;
  }}
  .score.unknown {{ color: var(--muted); font-size: .9rem; }}
  details {{ margin: 10px 0 0; }}
  summary {{ cursor: pointer; font-weight: 600; }}
  .formula {{
    display: block; padding: 12px 14px; margin: 10px 0; border-left: 4px solid var(--blue);
    background: var(--blue-light); border-radius: 6px; font-size: .9rem;
  }}
  .warn {{ color: var(--warn); }}
  .banner {{
    padding: 12px 16px; border-radius: 12px; margin: 0 0 16px;
    border: 1px solid; font-size: .95rem;
  }}
  .banner.good {{ background: color-mix(in srgb, var(--good) 16%, transparent); border-color: var(--good); color: var(--ink); }}
  .banner.warn {{ background: color-mix(in srgb, var(--warn) 18%, transparent); border-color: var(--warn); color: var(--ink); }}
  .banner.info {{ background: color-mix(in srgb, var(--blue) 14%, transparent); border-color: var(--blue); color: var(--ink); }}
  .footer {{
    color: var(--muted); font-size: .82rem; margin-top: 24px;
    border-top: 1px solid var(--line); padding-top: 14px;
  }}
  a {{ color: var(--accent); }}
  @media (max-width: 620px) {{
    main {{ padding: 18px 12px 36px; }}
    .card {{ padding: 16px; }}
    .kv {{ grid-template-columns: 1fr; gap: 0; }}
    .kv dd {{ text-align: left; }}
  }}
</style>
</head>
<body>
<main>
  <div class="banner {validation_class}">
    <strong>{validation_label}.</strong> {validation_note}
    Until the weather model beats the constant-rate baseline on a full season (Nov-Mar,
    at least {min_windows_per_month} windows in each month) with a 95% bootstrap CI
    excluding zero (minimum {min_samples} settled windows), treat this page as an
    indicator of conditions, not a forecast.
  </div>

  <header>
    <h1>🚜 Snowplow prediction — next 12 hours</h1>
    <p class="muted">
      {_esc(payload['location']['name'])} · generated {_esc(generated_text)} (local)
      · window {_esc(window_start)} → {_esc(window_end)}
    </p>
  </header>

  <section class="card hero">
    <div class="probability-label">Probability that a snowplow plows 1+ of the {int(current.get('count', 0))} segments within 12 hours</div>
    <div class="probability">{_pct(float(prediction['probability_12h']))}</div>
    <div class="meta">
      <span>Historical base rate (no weather): <strong>{_pct(base_prob, 1)}</strong>
        (range {_pct(float(base_low), 1)}–{_pct(float(base_high), 1)})</span>
      <span>Weather-adjusted: <strong>{ratio_text}</strong></span>
      <span>Last plow: <strong>{_esc(last_plow_text)}{_esc(age_text)}</strong></span>
      <span>Recent-status factor: <strong>{recent_factor:.2f}</strong></span>
    </div>
    <div class="legend">
      <span><span class="swatch-inline"></span>With forecast weather</span>
      <span><span class="swatch-base"></span>Historical base rate (no weather)</span>
    </div>
    <div class="grid-wrap">
      {_probability_chart(prediction, base_rate, tz)}
    </div>
    <p class="muted small" style="margin-top:10px">
      The solid curve is the cumulative chance of at least one plow by each hour;
      the dashed curve is what the historical base rate would give without weather.
      The chart shows 12 hourly buckets starting with the current hour. The current
      hour is weighted by the remaining fraction of that hour in the probability;
      full hours are weighted 1.00.
    </p>
  </section>

  <section class="card">
    <h2>Validation</h2>
    <dl class="kv">
      <dt>Status</dt><dd class="{validation_class}">{validation_label}</dd>
      <dt>Settled windows</dt><dd>{scored} scored / {pending} pending (minimum {min_samples})</dd>
      <dt>Brier — weather</dt><dd>{brier_weather_text}</dd>
      <dt>Brier — constant rate</dt><dd>{brier_baseline_text}</dd>
      <dt>Brier diff (weather − base)</dt><dd>{diff_text}</dd>
      <dt>95% bootstrap CI</dt><dd>{ci_text}</dd>
      <dt>Scored span</dt><dd>{span_days:.0f} d / {min_validation_days} d full season</dd>
      <dt>Windows per month (min {min_windows_per_month})</dt><dd>{monthly_text}</dd>
      <dt>Full season / CI excludes 0</dt><dd>{full_text} / {ci_zero_text}</dd>
      <dt>Point estimate beats baseline?</dt><dd>{beats_text}</dd>
    </dl>
    <p class="muted small">
      Brier is the mean squared error of the 12-hour probability against the observed
      outcome (0 is perfect, 0.25 is a constant 50%). The baseline is each prediction's
      historical base rate. A point-estimate improvement is not enough: the page stays
      experimental until the scored span is a full season and the bootstrap CI excludes
      zero (minimum {min_samples} settled windows).
    </p>
  </section>

  <section class="card">
    <h2>Forecast need by hour</h2>
    <div class="grid-wrap">{_score_bars(hours, tz)}</div>
    <p class="muted small">
      0 = no plow need, 1 = strong snow/ice need. The bars use the same hourly
      weather score as the probability model. Bars with no precipitation data are grey.
    </p>
  </section>

  <section class="card">
    <h2>Hourly forecast</h2>
    <table>
      <thead>
        <tr><th>Hour (local)</th><th>MET symbol</th><th>Condition</th><th>Precip</th><th>Temp</th><th>Score</th><th>Wt</th></tr>
      </thead>
      <tbody>{''.join(rows) or '<tr><td colspan="7">No forecast data.</td></tr>'}</tbody>
    </table>
    <p class="muted small">
      Precipitation is mm of water equivalent per hour; temperature is 2 m air
      temperature. The score is the model's 0–1 plow-need input, not a plow probability.
    </p>
  </section>

  <div class="grid-two">
    <section class="card">
      <h2>Current PlogNorge status</h2>
      <dl class="kv">
        <dt>Segments within range</dt><dd>{int(current.get('count', 0))}</dd>
        <dt>Colours</dt><dd>{_esc(color_text)}</dd>
        <dt>Last plow</dt><dd>{_esc(last_plow_text)}{_esc(age_text)}</dd>
        <dt>Oldest last visit</dt><dd>{_esc(oldest_text)}</dd>
        <dt>Map</dt><dd><a href="{_esc(map_url)}" rel="noopener">Open in PlogNorge</a></dd>
      </dl>
      <details>
        <summary>Segments ({len(current.get('segments') or [])})</summary>
        <table>
          <thead><tr><th>ID</th><th>Colour</th><th>Last visit (local)</th><th>Distance</th></tr></thead>
          <tbody>{''.join(segment_rows) or '<tr><td colspan="4">No segments returned.</td></tr>'}</tbody>
        </table>
      </details>
    </section>

    <section class="card">
      <h2>Forecast used</h2>
      <dl class="kv">
        <dt>Source</dt><dd>{_esc(forecast.get('source'))}</dd>
        <dt>Fetched (UTC)</dt><dd>{_esc(str(forecast.get('fetched_at', ''))[:19].replace('T', ' ') + 'Z')}</dd>
        <dt>Peak weather score</dt><dd><strong>{peak_score:.2f}</strong></dd>
        <dt>Snow water equivalent</dt><dd>{_num(snow_total, 1, ' mm')}</dd>
        <dt>Forecast snow since last plow</dt><dd>{_num(prediction.get('snow_since_last_plow_mm'), 1, ' mm forecast')}</dd>
        <dt>Precip (all hours)</dt><dd>{_num(total_precip, 1, ' mm')}</dd>
        <dt>Lowest air temp</dt><dd>{_num(min_temp, 1, ' °C')}</dd>
        <dt>Data completeness</dt><dd class="{ 'warn' if completeness != 'ok' else '' }">{_esc(completeness)} ({12 - unknown_hours}/12 h with precipitation data)</dd>
      </dl>
      <p class="muted small">
        <a href="{_esc(forecast.get('url', '#'))}" rel="noopener">MET Norway Locationforecast 2.0</a>
        (the data service behind yr.no), { _esc(forecast.get('license', '')) }.
      </p>
    </section>
  </div>

  <section class="card">
    <h2>Data freshness</h2>
    <dl class="kv">
      <dt>PlogNorge source</dt><dd>{_esc(data_host or 'unknown')}</dd>
      <dt>Fetched (UTC)</dt><dd>{_esc(data_fetched)}</dd>
      <dt>Last visit</dt><dd>{_esc(data_last)} ({_esc(data_age_text)})</dd>
      <dt>Visits returned</dt><dd>{int(data_source.get('visits_returned') or 0)}</dd>
    </dl>
    <p class="muted small">
      {data_warning or 'The feed returned a recent last visit. The source host and fetch time are shown so stale or QA data is visible.'}
    </p>
  </section>

  <section class="card">
    <h2>How the number is estimated</h2>
    <p>
      The model combines a historical base rate with a weather-driven hourly hazard.
      For each hour <em>i</em>:
    </p>
    <div class="formula">P(1+ plow within 12 h) = 1 − exp(−Σ λ<sub>i</sub>)
λ<sub>i</sub> = μ · exp(β · S<sub>i</sub>) · f<sub>recent</sub> / mean(exp(β · S<sub>history</sub>)) · w<sub>i</sub></div>
    <ul>
      <li><strong>μ (base rate)</strong> = {int(base_rate.get('events', 0))} plow events /
        {float(base_rate.get('exposure_hours') or 0):.0f} h of PlogNorge history =
        {float(base_rate.get('rate_per_hour') or 0):.5f} events/h
        ({_pct(base_prob, 1)} per 12 h; exact Poisson 95% sensitivity range
        {_pct(float(base_low), 1)}–{_pct(float(base_high), 1)}; Nov–Mar winter exposure
        when available).</li>
      <li><strong>S<sub>i</sub></strong> = hourly 0–1 snow/ice score from MET:
        precipitation amount and probability, temperature (snow vs rain vs mixed),
        and a wind hazard term.</li>
      <li><strong>β = {beta:.1f}</strong> is a prior multiplier on the weather score,
        not a fitted coefficient; it will be re-fitted once more observations exist.</li>
      <li><strong>Weather normalization</strong> = mean(exp(β · S<sub>history</sub>)) over
        past forecast scores. Dividing by it makes dry hours fall below the all-weather
        base rate instead of only raising the forecast; with no score history yet the
        divisor is 1.00.</li>
      <li><strong>w<sub>i</sub></strong> = 1 for full hours; the current (partly elapsed)
        hour is weighted by its remaining fraction, so the elapsed part is not counted as
        full exposure.</li>
      <li><strong>f<sub>recent</sub></strong> = {recent_factor:.2f} (a mild downgrade after a very recent plow in dry/mild weather).</li>
      <li>Forecast data: {int(12 - unknown_hours)}/12 hours with precipitation data
        ({_esc(completeness)}). Unknown hours are filled with the mean known score
        (or excluded from the estimate when too many are missing).</li>
    </ul>
    <h3>Why this is not a crew-dispatch forecast</h3>
    <p class="muted">
      PlogNorge exposes past status/visits only, not planned work or crew dispatch;
      MET is a ~1 km forecast grid and 2 m air temperature is not road-surface
      temperature. Precipitation is water equivalent, not snow depth. The historical
      sample is small ({int(base_rate.get('events', 0))} events), so the base rate and
      β are priors. Treat this as an indicator of conditions supporting plowing, not a
      promise that a crew will run. The PlogNorge data can also lag or be absent.
    </p>
    <h3>Reasons</h3>
    <ul>{reasons}</ul>
  </section>

  <section class="card">
    <h2>Data and method notes</h2>
    <ul>
      <li>History: {int(history.get('snapshots', base_rate.get('snapshots', 0)))} PlogNorge snapshots
        (git backfill + visits log), {int(base_rate.get('events', 0))} derived events,
        {float(base_rate.get('exposure_hours') or 0):.0f} h exposure (Nov–Mar winter when available).
        Backfilled from the git history of <code>plowbot_state.json</code> (v1 timestamp states);
        bot/predictor fetches are appended to <code>data/visits.jsonl</code>.</li>
      <li>Logs/backtest: <code>data/visits.jsonl</code> (bot/predictor fetches),
        <code>data/forecast_log.jsonl</code> (hourly scores),
        <code>data/predictions.jsonl</code> (12 h predictions), and
        <code>data/scores.json</code> (Brier vs the constant-rate baseline). Each prediction
        is scored once its window ends; until the weather model beats it on at least
        {min_samples} settled windows the page is experimental.</li>
      <li>Current status: PlogNorge (Mobiwin/BM System) status group
        {_esc(str(payload['location'].get('status_group_id', '')))}.</li>
      <li>Weather: MET Norway Locationforecast 2.0 via api.met.no (yr.no data),
        CC BY 4.0. Request sent with a identifying User-Agent and caching/throttling
        respected by the scheduled cadence (one 12 h request).</li>
      <li>Limitations: observed snow depth and past precipitation are not in the current
        data sources, so the forecast-since-last-plow field covers only MET snow in the
        window; precipitation is water equivalent, not snow depth. Machine-readable output:
        <a href="data/prediction.json">data/prediction.json</a>; history:
        <a href="data/plow_history.json">data/plow_history.json</a> (git backfill).</li>
    </ul>
  </section>

  <footer class="footer">
    Generated {_esc(generated_text)} (local) by the scheduled GitHub Action
    (every 12 hours). This page is a probabilistic estimate, not a guarantee of
    plow activity. Source: { _esc(payload['location']['name']) }; weather:
    MET Norway / yr.no. <a href="https://github.com/turbolego/PlogNorgeBluesky">Repository</a> ·
    <a href="https://github.com/turbolego/PlogNorgeBluesky/actions/workflows/prediction.yml">prediction workflow</a>.
  </footer>
</main>
</body>
</html>
"""
    return document