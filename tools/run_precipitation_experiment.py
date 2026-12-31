#!/usr/bin/env python3
"""Run the offline precipitation-feature experiment and write a report.

Reads the append-only prediction/visit/plow logs and the optional precipitation
log, computes the 6 h / 12 h / since-last-plow snowfall features strictly as of
each prediction window, and scores settled winter windows against the current
model and the constant base rate.

This tool is read-only with respect to the live data: it never writes
``data/scores.json``, predictions, visits or the precipitation log, and it does
not post anywhere.  It writes only the JSON/Markdown report under ``--report-dir``.

Usage:
    python tools/run_precipitation_experiment.py
    python tools/run_precipitation_experiment.py --report-dir /tmp/report
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import precipitation_features as pf  # noqa: E402


def sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_plow_events(path: Path) -> list[pf.PlowEvent]:
    if not path.exists():
        return []
    try:
        history = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    events: list[pf.PlowEvent] = []
    for event in history.get("events", []):
        try:
            events.append(
                pf.PlowEvent(
                    time=pf.parse_iso(str(event["timestamp"])),
                    segment_ids=tuple(str(segment) for segment in event.get("segment_ids", [])),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return events


def observed_updates_in_open_window(
    prediction: Mapping[str, Any],
    visit_entries: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Last-visit updates observed inside an open window (reporting only).

    This deliberately does not score the window: the window must still be
    settled before it can contribute a Brier score.  The list is used only to
    explain why a pending window is not zero.
    """
    start = pf.parse_iso(str(prediction["window_start"]))
    end = pf.parse_iso(str(prediction["window_end"]))
    ordered = sorted(visit_entries, key=lambda entry: pf.parse_iso(str(entry["timestamp"])))
    baseline_entry = None
    for entry in ordered:
        if pf.parse_iso(str(entry["timestamp"])) <= start:
            baseline_entry = entry
    if baseline_entry is None:
        return []
    baseline = pf._snapshot_last_visits(baseline_entry)
    observed: set[str] = set()
    for entry in ordered:
        timestamp = pf.parse_iso(str(entry["timestamp"]))
        if timestamp <= start:
            continue
        for segment_id, visited in pf._snapshot_last_visits(entry).items():
            old = baseline.get(segment_id)
            if old is None:
                continue
            if start < visited <= end and visited > old:
                observed.add(visited.isoformat().replace("+00:00", "Z"))
    return sorted(observed)


def build_report(args: argparse.Namespace) -> dict[str, Any]:
    data_dir = Path(args.data_dir)
    predictions = pf.read_jsonl(data_dir / "predictions.jsonl")
    visits = pf.read_jsonl(data_dir / "visits.jsonl")
    plow_events = load_plow_events(data_dir / "plow_history.json")
    observations = pf.load_observations(
        data_dir / "precipitation_log.jsonl",
        timezone_name=args.timezone,
    )
    report = pf.evaluate_experiment(
        predictions=predictions,
        visit_entries=visits,
        observations=observations,
        plow_events=plow_events,
        min_samples=args.min_samples,
        bootstrap_iterations=args.bootstrap_iterations,
        seed=args.seed,
        generated_at=args.now,
    )

    files = {
        "predictions": data_dir / "predictions.jsonl",
        "visits": data_dir / "visits.jsonl",
        "plow_history": data_dir / "plow_history.json",
        "precipitation_log": data_dir / "precipitation_log.jsonl",
    }
    report["data_snapshot"] = {}
    for name, path in files.items():
        if name == "plow_history" and path.exists():
            try:
                entries = len(json.loads(path.read_text(encoding="utf-8")).get("events", []))
            except (json.JSONDecodeError, OSError, AttributeError):
                entries = 0
        elif path.suffix == ".jsonl" and path.exists():
            entries = len(pf.read_jsonl(path))
        elif path.exists():
            entries = 1
        else:
            entries = 0
        report["data_snapshot"][name] = {
            "path": str(path.relative_to(REPO)) if path.is_relative_to(REPO) else str(path),
            "exists": path.exists(),
            "sha256": sha256(path),
            "entries": entries,
        }

    pending_details = []
    for prediction in predictions:
        start = pf.parse_iso(str(prediction["window_start"]))
        if start.month not in pf.WINTER_MONTHS:
            continue
        if pf.outcome_for_window(prediction, visits) is not None:
            continue
        pending_details.append(
            {
                "window_start": start.isoformat().replace("+00:00", "Z"),
                "window_end": pf.parse_iso(str(prediction["window_end"])).isoformat().replace(
                    "+00:00", "Z"
                ),
                "observed_last_visit_updates_in_window": observed_updates_in_open_window(
                    prediction, visits
                ),
                "note": (
                    "Open window: no visit snapshot at/after window_end, so it is "
                    "pending and not scored. Last-visit updates shown inside the "
                    "window are observed, not a settled outcome."
                ),
            }
        )
    report["pending_windows"] = pending_details
    report["rules"] = {
        "features": [
            "snowfall past 6 h",
            "snowfall past 12 h",
            "snowfall since the last plow before the window",
        ],
        "availability": "An observation is used only if its hour started before the window, its revision was fetched/logged before the window, and the hour started before that fetch.",
        "missing_data": "Missing observations are null/unknown, never zero.",
        "min_samples": args.min_samples,
        "winter_months": sorted(pf.WINTER_MONTHS),
        "pending_policy": "Pending windows are excluded from Brier and never scored as zero.",
        "leakage_policy": "Later archive revisions fetched after the window start are excluded; the latest revision known at the window start is used.",
    }
    return report


def _fmt(value: Any, digits: int = 6) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def render_markdown(report: Mapping[str, Any]) -> str:
    score_set = report["score_set"]
    brier = report["brier"]
    lines = [
        "# Offline precipitation-feature experiment",
        "",
        f"Generated: `{report['generated_at']}`  ",
        f"Status: **{report['status']}**  ",
        f"Minimum sample: {report['min_samples']} settled winter windows",
        "",
    ]
    if report.get("stop_reason"):
        lines += [f"**Stop reason:** {report['stop_reason']}", ""]

    lines += [
        "## Scaffold status",
        "",
        "No model uses the precipitation features; this harness is a scaffold, not a validation of the features.",
        "The Brier score covers only the current model against the constant base rate; no augmented model was scored.",
        "",
        "## Result",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Predictions | {score_set['predictions']} |",
        f"| Scored windows | {score_set['scored']} |",
        f"| Pending windows | {score_set['pending']} |",
        f"| Off-season windows | {score_set['off_season']} |",
        f"| Brier — current model | {_fmt(brier['brier_current'])} |",
        f"| Brier — base rate | {_fmt(brier['brier_base'])} |",
        f"| Brier difference (current − base) | {_fmt(brier['brier_difference'])} |",
        f"| Bootstrap 95% CI | {_fmt(brier['bootstrap_ci'][0]) if brier['bootstrap_ci'] else '—'} to {_fmt(brier['bootstrap_ci'][1]) if brier['bootstrap_ci'] else '—'} |",
        f"| CI excludes zero | {_fmt(brier['ci_excludes_zero'])} |",
        f"| Beats baseline (pre-set sample) | {_fmt(brier['beats_baseline'])} |",
        "",
        f"Features complete: {report['features']['complete']} of "
        f"{len(report['features']['windows'])} winter window(s); "
        f"incomplete: {report['features']['incomplete']}.",
        "",
        "## Time splits",
        "",
    ]
    for mode in ("half", "month"):
        splits = report["time_splits"][mode]
        lines.append(f"### {mode}")
        lines.append("")
        if not splits:
            lines.append("No settled windows to split (0 scored).")
            lines.append("")
            continue
        lines += [
            "| Split | Window start | Window end | n | Brier current | Brier base | Difference |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: |",
        ]
        for split in splits:
            lines.append(
                f"| {split['label']} | {split['start']} | {split['end']} | "
                f"{split['scored']} | {_fmt(split['brier_current'])} | "
                f"{_fmt(split['brier_base'])} | {_fmt(split['brier_difference'])} |"
            )
        lines.append("")

    lines += [
        "## Features by window",
        "",
        "| Window start | Last plow | 6 h snowfall | 12 h snowfall | Since last plow | Complete | Missing reasons |",
        "| --- | --- | ---: | ---: | ---: | :---: | --- |",
    ]
    if not report["features"]["windows"]:
        lines.append("| — | — | — | — | — | — | no winter windows |")
    for row in report["features"]["windows"]:
        lines.append(
            f"| {row['window_start']} | {row['last_plow_at'] or '—'} | "
            f"{_fmt(row['snowfall_6h_cm'])} | {_fmt(row['snowfall_12h_cm'])} | "
            f"{_fmt(row['snowfall_since_last_plow_cm'])} | "
            f"{'yes' if row['complete'] else 'no'} | "
            f"{', '.join(row['missing_reasons']) or '—'} |"
        )
    lines.append("")

    if report.get("pending_windows"):
        lines += [
            "## Pending window detail",
            "",
            "These windows are not scored. Last-visit updates inside an open window "
            "are observed, but the window has no snapshot at/after its end, so it "
            "is pending and is never scored as zero.",
            "",
        ]
        for pending in report["pending_windows"]:
            updates = pending.get("observed_last_visit_updates_in_window") or []
            lines.append(
                f"- `{pending['window_start']}` → `{pending['window_end']}`: "
                f"{len(updates)} observed last-visit update(s) inside the open "
                f"window{'; ' + ', '.join(f'`{u}`' for u in updates) if updates else ''}"
            )
        lines.append("")

    lines += [
        "## Data snapshot",
        "",
        "| File | Exists | Entries | SHA-256 |",
        "| --- | :---: | ---: | --- |",
    ]
    for name, info in report["data_snapshot"].items():
        lines.append(
            f"| `{name}` | {'yes' if info['exists'] else 'no'} | "
            f"{info['entries']} | `{info['sha256'] or '—'}` |"
        )
    lines += [
        "",
        "## Rules applied",
        "",
        f"- Features: {', '.join(report['rules']['features'])}.",
        f"- Availability: {report['rules']['availability']}",
        f"- Missing data: {report['rules']['missing_data']}",
        f"- Winter months: {', '.join(str(month) for month in report['rules']['winter_months'])}; "
        f"pending policy: {report['rules']['pending_policy']}",
        f"- Leakage policy: {report['rules']['leakage_policy']}",
        "",
        "## What this run did not do",
        "",
        "- It did not tune a model or claim a win.",
        "- It did not use the precipitation features in any model; this is a scaffold, not a validation of the features.",
        "- Its Brier score covers only the current model vs the constant base rate; no augmented model was scored.",
        "- It did not fit an augmented model; there are no labelled windows to fit one.",
        "- It did not modify `data/scores.json`, predictions, visits or the precipitation log.",
        "- It did not post to Bluesky or change the live probability.",
        "- It did not merge or push `main`.",
        "",
        "## To continue",
        "",
        f"Collect at least {report['min_samples']} settled winter windows with precipitation "
        "observations available at prediction time, then re-run this harness. The current "
        "daily Open-Meteo archive backfill has a lag, so recent 6 h/12 h snowfall is not "
        "available at prediction time; an hourly capture or a no-lag source is needed before "
        "this feature can be tested on live windows. Keep later revisions out of earlier "
        "windows.",
        "",
    ]
    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=str(REPO / "data"))
    parser.add_argument("--report-dir", default=str(REPO / "reports"))
    parser.add_argument("--timezone", default="Europe/Oslo")
    parser.add_argument("--min-samples", type=int, default=pf.MIN_SAMPLES)
    parser.add_argument("--bootstrap-iterations", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--now", default=None, help="Optional ISO timestamp for a deterministic report.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_report(args)
    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / "precipitation-feature-experiment.json"
    markdown_path = report_dir / "precipitation-feature-experiment.md"
    json_path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({
        "status": report["status"],
        "scored": report["score_set"]["scored"],
        "pending": report["score_set"]["pending"],
        "brier_current": report["brier"]["brier_current"],
        "brier_base": report["brier"]["brier_base"],
        "stop_reason": report["stop_reason"],
        "report": str(json_path),
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())