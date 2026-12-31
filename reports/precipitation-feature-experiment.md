# Offline precipitation-feature experiment

Generated: `2026-12-31T19:50:57.643432Z`  
Status: **insufficient_data**  
Minimum sample: 20 settled winter windows

**Stop reason:** No settled winter (Nov-Mar) prediction outcomes yet; logging predictions and outcomes.

## Scaffold status

No model uses the precipitation features; this harness is a scaffold, not a validation of the features.
The Brier score covers only the current model against the constant base rate; no augmented model was scored.

## Result

| Metric | Value |
| --- | --- |
| Predictions | 2 |
| Scored windows | 0 |
| Pending windows | 2 |
| Off-season windows | 0 |
| Brier — current model | — |
| Brier — base rate | — |
| Brier difference (current − base) | — |
| Bootstrap 95% CI | — to — |
| CI excludes zero | — |
| Beats baseline (pre-set sample) | — |

Features complete: 1 of 2 winter window(s); incomplete: 1.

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

## Pending window detail

These windows are not scored. Last-visit updates inside an open window are observed, but the window has no snapshot at/after its end, so it is pending and is never scored as zero.

- `2026-12-31T11:49:22.185404Z` → `2026-12-31T23:49:22.185404Z`: 7 observed last-visit update(s) inside the open window; `2026-12-31T12:20:17.400000Z`, `2026-12-31T12:28:33.410000Z`, `2026-12-31T12:30:15.413000Z`, `2026-12-31T12:32:26.390000Z`, `2026-12-31T12:37:22.420000Z`, `2026-12-31T12:39:50.393000Z`, `2026-12-31T12:41:38.390000Z`
- `2026-12-31T18:33:29.237028Z` → `2027-01-01T06:33:29.237028Z`: 0 observed last-visit update(s) inside the open window

## Data snapshot

| File | Exists | Entries | SHA-256 |
| --- | :---: | ---: | --- |
| `predictions` | yes | 2 | `3880e940451e095edfe60d546129d6d6488a9a58f062b4416a99564433b3787a` |
| `visits` | yes | 7 | `a128d1a0050633c39406e93a2023c80ff4b8563c188280f97fc226e69603855f` |
| `plow_history` | yes | 8 | `824cf399c71e9a465962ced88b292e355427f314c7fc8f4b753f76628b378751` |
| `precipitation_log` | yes | 331 | `c2488d5987ea7566240e72fa040542017b8d0358cbb0c5f3eda5f39d1e2fd3b5` |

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
