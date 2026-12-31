# Offline precipitation-feature experiment

Generated: `2026-12-31T19:53:42.229255Z`  
Status: **insufficient_data**  
Minimum sample: 20 settled winter windows

**Stop reason:** No settled winter (Nov-Mar) prediction outcomes yet; logging predictions and outcomes.

## Scaffold status

No model uses the precipitation features; this harness is a scaffold, not a validation of the features.
The Brier score covers only the current model against the constant base rate; no augmented model was scored.

## Result

| Metric | Value |
| --- | --- |
| Predictions | 3 |
| Scored windows | 0 |
| Pending windows | 3 |
| Off-season windows | 0 |
| Brier — current model | — |
| Brier — base rate | — |
| Brier difference (current − base) | — |
| Bootstrap 95% CI | — to — |
| CI excludes zero | — |
| Beats baseline (pre-set sample) | — |

Features complete: 2 of 3 winter window(s); incomplete: 1.

## Time splits

### half

No settled windows to split (0 scored).

### month

No settled windows to split (0 scored).

## Features by window

| Window start | Last plow | 6 h snowfall | 12 h snowfall | Since last plow | Complete | Missing reasons |
| --- | --- | ---: | ---: | ---: | :---: | --- |
| 2026-12-31T11:49:22.185404Z | 2026-12-19T12:06:09.717000Z | — | — | — | no | no_observations |
| 2026-12-31T18:33:29.237028Z | 2026-12-19T12:06:09.717000Z | 0.000000 | 0.840000 | 5.250000 | yes | — |
| 2026-12-31T19:50:10.459082Z | 2026-12-19T12:06:09.717000Z | 0.000000 | 0.700000 | 5.250000 | yes | — |

## Pending window detail

These windows are not scored. Last-visit updates inside an open window are observed, but the window has no snapshot at/after its end, so it is pending and is never scored as zero.

- `2026-12-31T11:49:22.185404Z` → `2026-12-31T23:49:22.185404Z`: 7 observed last-visit update(s) inside the open window; `2026-12-31T12:20:17.400000Z`, `2026-12-31T12:28:33.410000Z`, `2026-12-31T12:30:15.413000Z`, `2026-12-31T12:32:26.390000Z`, `2026-12-31T12:37:22.420000Z`, `2026-12-31T12:39:50.393000Z`, `2026-12-31T12:41:38.390000Z`
- `2026-12-31T18:33:29.237028Z` → `2027-01-01T06:33:29.237028Z`: 0 observed last-visit update(s) inside the open window
- `2026-12-31T19:50:10.459082Z` → `2027-01-01T07:50:10.459082Z`: 0 observed last-visit update(s) inside the open window

## Data snapshot

| File | Exists | Entries | SHA-256 |
| --- | :---: | ---: | --- |
| `predictions` | yes | 3 | `5db641595f1a60fcb93152af9998aaf6bf9c97c5fece2f866bb877e5f122a619` |
| `visits` | yes | 8 | `c8f7e8ee056b1c2c5375f264ea5c9702342539260ad0c328fcc90af4b4ff4915` |
| `plow_history` | yes | 8 | `824cf399c71e9a465962ced88b292e355427f314c7fc8f4b753f76628b378751` |
| `precipitation_log` | yes | 339 | `da6b05c84b0e1e1a461fa02250bed3d277f2d7557f0b1a67bde993d8e8a9b10c` |

## Rules applied

- Features: snowfall past 6 h, snowfall past 12 h, snowfall since the last plow before the window.
- Availability: An observation is used only if its hour started before the window, its revision was fetched/logged before the window, and the hour started before that fetch.
- Missing data: Missing observations are null/unknown, never zero.
- Winter months: 1, 2, 3, 11, 12; pending policy: Pending windows are excluded from Brier and never scored as zero.
- Leakage policy: Later archive revisions fetched after the window start are excluded; the latest revision known at the window start is used.

## What this run did not do

- It did not tune a model or claim a win.
- It did not use the precipitation features in any model; this is a scaffold, not a validation of the features.
- Its Brier score covers only the current model vs the constant base rate; no augmented model was scored.
- It did not fit an augmented model; there are no labelled windows to fit one.
- It did not modify `data/scores.json`, predictions, visits or the precipitation log.
- It did not post to Bluesky or change the live probability.
- It did not merge or push `main`.

## To continue

Collect at least 20 settled winter windows with precipitation observations available at prediction time, then re-run this harness. The current daily Open-Meteo archive backfill has a lag, so recent 6 h/12 h snowfall is not available at prediction time; an hourly capture or a no-lag source is needed before this feature can be tested on live windows. Keep later revisions out of earlier windows.
