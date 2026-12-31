# Plan: weather-driven snowplow-activity prediction (MET/Yr no)

**Status:** draft for review
**Date:** 2026-12-20
**Repo:** `turbolego/PlogNorgeBluesky`
**Scope:** an optional weather layer using MET Norway's Locationforecast 2.0 API
(via yr.no) to predict whether snowplow activity is likely at the configured
location in the next 4 and 12 hours.

## 1. Goal

Add a small, testable weather input to the existing PlogNorge bot. For the
configured location, fetch a forecast from MET Norway, estimate whether snow or
ice conditions are likely to require or prompt plowing in the next 4 and 12
hours, and include a short forecast line in the Bluesky post. A standalone
forecast post is a later, optional phase.

Success looks like:

- a dry-run command that produces a deterministic 4 h / 12 h prediction from a
  saved forecast fixture;
- a live fetch that works with a compliant User-Agent, caches responses, and
  degrades gracefully when MET is unavailable;
- an honest label (`expected` / `possible` / `not expected` / `unknown`) with
  reasons, not a false claim of knowing crew dispatch;
- tests for parsing, scoring, time zones, caching, and Bluesky text limits.

Non-goals:

- predicting exact crew dispatch, road-priority decisions, or plow timing;
  MET and PlogNorge data do not expose that;
- replacing the existing PlogNorge status/change detection;
- machine learning in v1; start with a transparent rule-based scorer and collect
  data;
- road-surface temperature, salt/gritting, or traffic data; these are not in the
  chosen sources.

## 2. What "active" means

PlogNorge publishes road-segment status based on when segments were last
visited/plowed. The configured Bærum group 80 uses 4 h and 12 h thresholds. The
existing bot detects colour changes, not continuous crew activity.

For this plan:

- **Plow need** — forecast snow or ice at or above a configurable intensity
  within the window.
- **Plow expected** — plow need, optionally discounted if nearby segments were
  already treated inside the same window (combined mode).
- **Activity label** — `expected`, `possible`, `not expected`, or `unknown`,
  based on the score and data completeness.
- **Validation proxy** — at least one nearby segment has a new PlogNorge visit
  or status change inside the window. This is a proxy, not proof that a crew was
  active.

The public data cannot distinguish "a crew is driving now" from "conditions
require plowing". Outputs should say "conditions support/expect plowing" unless
operational data is added later.

## 3. Data sources

### 3.1 Existing PlogNorge data

The bot already fetches the area's status groups and visits, parses WKT
geometries, and keeps segments within `radius_m` of the configured address.
Use the latest `LatestVisitTime` of nearby segments as a prior in combined mode.
Do not use PlogNorge as the weather source.

### 3.2 MET Norway Locationforecast 2.0

Documentation:

- <https://developer.yr.no/doc/GettingStarted/>
- <https://developer.yr.no/doc/License/>
- <https://developer.yr.no/doc/TermsOfService/>
- API/OpenAPI: <https://api.met.no/weatherapi/locationforecast/2.0/>

Endpoint:

```text
https://api.met.no/weatherapi/locationforecast/2.0/complete?lat=59.9637&lon=10.4679
```

Use `complete` for the richer fields (probabilities, min/max, dew point).
`compact` is smaller and is a valid fallback. There is no API key. Coordinates
must be rounded to at most 4 decimals; 5+ decimals can return 403 for new
products, and the guide says never use more than 4.

Example request:

```bash
curl -A 'PlogNorgeBluesky/1.1 (+https://github.com/turbolego/PlogNorgeBluesky)' \
  'https://api.met.no/weatherapi/locationforecast/2.0/complete?lat=59.9637&lon=10.4679'
```

The User-Agent must identify the application and provide contact information
(URL or email). A repo URL is sufficient for this template; if MET asks for a
contact address, add it via config rather than hardcoding a personal address.

Live check on 2026-12-20 at 08:20 UTC for Bærum returned HTTP 200, an `Expires`
about 30 minutes ahead, and `properties.timeseries` with 84 hourly steps from
`2026-12-20T08:00:00Z` to `2026-12-30T06:00:00Z`. Abridged first step:

| Field | Observed value |
|---|---|
| `data.instant.details.air_temperature` | `1.9` °C |
| `data.instant.details.wind_speed` | `2.0` m/s |
| `next_1_hours.details.precipitation_amount` | `0.6` mm |
| `next_1_hours.details.probability_of_precipitation` | `99.8` % |
| `next_1_hours.summary.symbol_code` | `rain` |
| `next_6_hours.details.precipitation_amount` | `3.8` mm |

Relevant response shape:

- `properties.timeseries[]` is an hourly array; `time` is UTC (ISO 8601 with
  `Z`).
- `data.instant.details` includes `air_temperature`, `wind_speed`,
  `wind_from_direction`, and (in `complete`) `dew_point_temperature`,
  `wind_speed_of_gust`, and percentile values.
- `next_1_hours.details` includes `precipitation_amount`,
  `precipitation_amount_max`, `precipitation_amount_min`,
  `probability_of_precipitation`, and `probability_of_thunder`;
  `next_1_hours.summary.symbol_code` is the weather symbol (for example
  `rain`, `lightrain`, `snow`, `sleet`).
- `next_6_hours` and `next_12_hours` carry summaries and, depending on product,
  details. In the observed `complete` response, `next_12_hours.details` had
  `probability_of_precipitation` but no precipitation amount. For a 12 h
  accumulation, sum the hourly `next_1_hours` amounts rather than assuming the
  12 h object contains an amount.
- `next_1_hours` can be missing for later steps (the observed response had 84
  steps but 1 h data for fewer). Treat a missing horizon as `unknown`, never as
  zero.

Semantics to verify before production: treat `next_1_hours.details.precipitation_amount`
as the accumulation for the hour beginning at that step's `time`. Confirm this
against a known precipitation event. MET precipitation is in mm of water
equivalent, not snow depth; a 1 mm/h snowfall is not the same as 1 cm/h of
snow depth.

#### Caching and traffic

- Respect `Expires`; do not refetch before it.
- After `Expires`, send `If-Modified-Since` with the stored `Last-Modified`;
  handle `304 Not Modified` by reusing the cached body.
- Keep a small disk cache with `request_url`, `fetched_at`, `expires_at`,
  `last_modified`, and `payload`. Cache TTL should be no longer than `Expires`
  and no shorter than the bot's useful forecast update interval.
- Add a small random jitter before requests and avoid scheduling every run on
  the hour. The ToS asks for spread, flat traffic and no unnecessary repeats.
- `203 Non-Authoritative Information` means beta/deprecated/non-authoritative:
  log a warning. `429` means throttled: stop/back off, honor `Retry-After` if
  present, and do not hammer. `403` usually means identification or coordinates
  are rejected; `400` means bad parameters.
- The ToS allows up to 20 requests/second per application without special
  agreement, but that is a ceiling, not a target. A practical target for this
  bot is at most one request per location per 10–15 minutes, with caching.

### 3.3 Verified data availability (2026-12-20)

Checked the public PlogNorge map/API (Mobiwin/BM RS QA instance) for Bærum
group 80 and Trondheim groups 77/59, plus Bergen group 55:

- The map exposes past status/visits only. `GetVisits` returns
  `MaintenanceObjectVisits` with `LatestVisitTime`; observed maximum values were
  2026-12-19 17:59 (Bærum) and 2026-12-20 00:06 (Trondheim 59). No future
  timestamps were present.
- The time slider is past/current only: Bærum group 80 is enabled with 24 hours
  back and 1-hour steps; Trondheim 77 and Bergen 55 are disabled; Trondheim 59
  is enabled with 0 hours back (current only).
- Passing future dates (+7 d/+30 d) to `GetVisits` returns the same historical
  segment list and the same latest past timestamp; it does not return planned
  work.
- `GetStatusGroups` contains only colours, past thresholds (minutes/hours/days),
  and display flags (`ShowVisitDetails`, `ShowVehicleList`); there are no
  planned/work-order fields.
- The client calls only `GetStatusGroupsPollIntervalMinutes`,
  `StatusGroupsLegend`, `GetTimeSliderSettings`, `GetVisits`,
  `GetVisitDetails`, `GetActiveVehiclesPositions`, and `GetVehicleList`; there
  is no planned/forecast/work-order endpoint. The JavaScript contains no
  "planlagt"/"kommende"/"framtidig" strings.
- `GetActiveVehiclesPositions` returned `[]` for Bærum 80 and Trondheim 59; if
  populated, it would be live vehicle positions, not planned work.

Conclusion: the public PlogNorge web map/API is past-work only. BM's broader
Road Service System product includes planning from planning to invoicing, but
that data is not exposed in PlogNorge. For planned road work, use the
municipality/BM internal system or a separate data feed.

## 4. Proposed prediction logic

### 4.1 Per-hour features

For each hourly step in the 4 h and 12 h windows:

| Feature | Source | Use |
|---|---|---|
| `precip_mm_h` | `next_1_hours.details.precipitation_amount` | intensity |
| `p_precip` | `next_1_hours.details.probability_of_precipitation` | confidence/weight |
| `temp_c` | `data.instant.details.air_temperature` | snow/rain/ice split |
| `symbol` | `next_1_hours.summary.symbol_code` | precipitation type |
| `wind_ms` | `data.instant.details.wind_speed` | hazard/constraint note |
| `dew_c` | `data.instant.details.dew_point_temperature` (complete) | optional ice context |

Proposed classification (starting values, to be tuned):

- `snow_like`: symbol contains `snow` or `sleet`, or precipitation is present
  and `temp_c <= snow_temp_max_c` (2.0 °C).
- `rain_only`: symbol contains `rain` and `temp_c > mixed_temp_max_c` (4.0 °C).
- `mixed`: precipitation present, not `snow_like`, and `temp_c <=
  mixed_temp_max_c`. This includes freezing rain/ice risk.
- `rainandsnow`/mixed symbols: treat as `mixed` unless the symbol clearly says
  snow.

Snow water equivalent:

```text
snow_mm_h = precip_mm_h                 if snow_like
          = 0.5 * precip_mm_h           if mixed
          = 0                            otherwise
```

Ice factor:

```text
ice = 1.0   if temp_c <= 0.0 and precip_mm_h >= 0.2
    = 0.5   if temp_c <= 1.0 and precip_mm_h >= 0.5
    = 0.0   otherwise
```

Hourly need score:

```text
snow_score = min(1.0, snow_mm_h / 1.0)
raw = 0.7 * snow_score + 0.5 * ice
if precip_mm_h > 0 and temp_c > mixed_temp_max_c:
    raw *= 0.2          # rain alone is not a plow trigger
if wind_ms >= 15:
    raw = min(1.0, raw + 0.1)   # hazard note, not extra plow need
score = clamp(raw, 0.0, 1.0)
```

These constants are deliberately simple and inspectable. They are priors, not
validated probabilities. The output should call the result a need score, not a
probability that a crew will drive.

### 4.2 Window aggregation

For each window (`4h`, `12h`), use hourly steps from `now` to `now + N`:

- `max_score`: highest hourly score; best for an acute event.
- `snow_mm_total`: sum of `snow_mm_h`; best for accumulation.
- `min_temp_c`, `max_wind_ms`, `peak_symbol`: context/reasons.
- `unknown_hours`: count of steps with missing 1 h precipitation; if the window
  is mostly unknown, return `unknown` rather than guessing.

Proposed labels:

- 4 h: `high` if `max_score >= 0.7` or `snow_mm_total >= 2.0`;
  `medium` if `max_score >= 0.4` or `snow_mm_total >= 1.0`; otherwise `low`.
- 12 h: `high` if `max_score >= 0.7` or `snow_mm_total >= 5.0` or
  (`max_score >= 0.4` and `snow_mm_total >= 2.0`);
  `medium` if `max_score >= 0.4` or `snow_mm_total >= 1.0`; otherwise `low`.
- If more than half the window is unknown, label `unknown`.

Combined-mode prior: if nearby PlogNorge segments were last visited inside the
same window and the window score is below `high`, downgrade one level
(`expected` -> `possible`, `possible` -> `not expected`). Do not downgrade a
`high` window just because a plow passed earlier; new snow/ice can still require
another visit. Weather-only mode ignores PlogNorge entirely.

### 4.3 Output shape

```json
{
  "generated_at": "2026-12-20T08:25:00Z",
  "location": {"name": "Bjerkehaugen 6, Lommedalen (Bærum)", "lat": 59.9637, "lon": 10.4679},
  "source": {
    "name": "MET Norway Locationforecast 2.0",
    "url": "https://api.met.no/weatherapi/locationforecast/2.0/complete",
    "license": "CC BY 4.0",
    "fetched_at": "2026-12-20T08:20:39Z"
  },
  "windows": {
    "4h": {
      "start": "2026-12-20T08:25:00Z",
      "end": "2026-12-20T12:25:00Z",
      "level": "high",
      "score": 0.82,
      "max_hourly_score": 0.82,
      "snow_mm_total": 1.4,
      "min_temp_c": -1.0,
      "max_wind_ms": 8.0,
      "peak_symbol": "snow",
      "reasons": ["snow 0.8 mm/h at 10:00Z", "temp -1 C"]
    },
    "12h": {"level": "low", "score": 0.15, "snow_mm_total": 0.4}
  },
  "plow_expected": {"4h": true, "12h": false},
  "data_completeness": "ok"
}
```

The exact schema is a proposal; the important part is that the post and logs
can reconstruct the window, the score, the reasons, and the data source.

### 4.4 Post text

Keep it short enough for the existing Bluesky limit (~300 characters in this
codebase). Examples (Norwegian, matching the existing post tone):

```text
🌨 Snø/istøtte sannsynlig de neste 4 t (0.8 mm/h, -1 °C); 12 t: lav aktivitet. Data: MET Norway (CC BY 4.0)
❄️ Neste 4 t: lav aktivitet. Neste 12 t: snø mulig (2.4 mm, 0 °C). Data: MET Norway (CC BY 4.0)
🌫 Værdata ufullstendig for 4/12 t; aktivitet ukjent. Data: MET Norway (CC BY 4.0)
```

If the combined text would exceed the limit, shorten the status timestamp/counts
or skip the forecast line with a warning; do not silently truncate the forecast.
Reuse `build_richtext_facets` for links/hashtags. v1 appends the line to the
normal post; it does not bypass `post_on_changes_only`. A standalone forecast
post with its own dedupe is v2.

## 5. Integration with the bot

### 5.1 Code

The network/cache layer is implemented in `prediction.py` as
`fetch_forecast_cached` (v1); a separate `weather.py` module is not used.
Pure parsing/scoring stays in `prediction_model.py`. The function:

- `fetch_forecast_cached(lat, lon, ...)` — cached HTTP fetch, identifying UA,
  4-decimal coordinates, timeouts, retry/backoff and 304 reuse;
- `parse_forecast(payload)` / `forecast_hours(...)` — hourly series, UTC
  timestamps, missing-data flags (in `prediction_model.py`);
- `score_windows(hours, windows=(4, 12))` — pure scoring, no I/O (planned);
- `build_weather_text(result, cfg)` — post text (planned);
- `weather_signature(result)` — stable key for dedupe (planned).

Keep network code isolated so tests can use fixtures. No new dependencies:
stdlib `zoneinfo`, existing `requests`.

### 5.2 Proposed config

Reuse `[location] latitude`/`longitude`; do not duplicate coordinates.

```toml
[weather]
enabled = false
product = "complete"                  # complete | compact
windows_hours = [4, 12]
cache_file = ".cache/met_forecast.json"  # local, gitignored; not committed
cache_ttl_seconds = 1800
user_agent = "PlogNorgeBluesky/1.1 (+https://github.com/turbolego/PlogNorgeBluesky)"
snow_temp_max_c = 2.0
mixed_temp_max_c = 4.0
snow_amount_mm_h = 1.0
ice_temp_c = 0.0
ice_precip_mm_h = 0.2
high_score = 0.7
medium_score = 0.4
use_recent_status = true
```

Implemented in this PR: `[weather] cache_file` and `cache_ttl_seconds` are read
by `config.py`, and the cached conditional fetch lives in `prediction.py`.
The cache is local/gitignored and is persisted by the prediction workflow via
`actions/cache`. The remaining keys are for the later scoring/post phases.

`enabled = false` keeps the template behavior unchanged. If coordinates are
missing or invalid, weather should fail clearly in `--weather-json` and be
optional in the normal post.

### 5.3 CLI

- `--weather` — include the forecast line in the normal post.
- `--weather-only` — skip PlogNorge and produce a forecast-only post (dry-run
  unless Bluesky credentials are present).
- `--weather-json` — print the forecast/prediction JSON and exit (debug/tests).
- Existing `--dry-run`, `--no-post`, `--force-post`, and `--list-groups`
  behavior stays unchanged.

### 5.4 Failure behavior

- MET unavailable, 429, 403, or malformed data: log a warning and continue the
  normal PlogNorge post without a forecast line (fail open). In
  `--weather-only`, exit nonzero and do not post.
- Do not retry a 429 in a tight loop; back off and respect `Retry-After`.
- Cache write failures should not crash the run; log and proceed.

### 5.5 Workflow and tests

- The existing winter cron runs several times per day. With a 30-minute cache
  TTL, weather API calls stay sparse. Add a small random sleep/jitter before the
  request rather than aligning all runs to the hour.
- If standalone weather posts are added later, use a separate cron/flag and a
  separate state file (`weather_state.json`) keyed by window/level/signature;
  do not reuse the PlogNorge colour state.
- CI tests must not call the live MET API. Use a fixture and mocked responses.
  Add a manual/nightly live smoke test if desired. The cache tests serve the
  saved live fixture from a local stub and compare cached vs fresh payloads; the
  scheduled workflow persists `.cache/met_forecast.json` with `actions/cache`.
  The existing `python -m unittest discover -s tests -v` command should still pass.
- Commit only map/state as the workflow already does. Keep `.cache/met_forecast.json`
  and logs local/gitignored unless artifacts are deliberately needed.

## 6. Validation and rollout

### 6.1 Tests

- `tests/fixtures/yr_locationforecast_complete.json` from a live response
  (redact nothing public; the data is public). It was fetched on 2026-12-31
  with the identifying User-Agent and `lat=59.9637&lon=10.4679` (4 decimals);
  the response had 84 hourly steps. The cache tests serve this file from a
  local stub and compare cached vs fresh payloads end to end.
- Unit tests: parsing, 4-decimal rounding, missing `next_1_hours`, scoring
  boundaries, window aggregation, time-zone/DST conversion, cache 304/429/Expires,
  post-text length/attribution, and weather dedupe.
- Cache tests: first fetch writes `request_url`/`fetched_at`/`expires_at`/
  `last_modified`/`payload`; hit before Expires makes no request; expired cache
  sends `If-Modified-Since` and reuses the body on 304; 429 respects
  `Retry-After` and backs off; `Expires` from MET is authoritative and the TTL
  is only the fallback when it is missing; cache write
  failure and corrupt cache degrade gracefully; cached vs fresh probability is
  identical using the live fixture.
- Mocked integration test for the fetch/parse path; optional live smoke test
  skipped by default.
- Run the existing test command locally and in CI.

### 6.2 Observation and backtest

Log each run: forecast snapshot/hash, per-hour features, 4 h/12 h scores,
`plow_expected`, and nearby PlogNorge latest visits/colors. Ground truth is the
validation proxy from section 2: a new nearby visit/status change inside the
window. Acknowledge that map updates can lag, may be absent, and do not prove
continuous crew activity.

Metrics: precision, recall, F1, false-alarm rate, and miss rate, separately for
4 h and 12 h. Stratify by snow amount and temperature; report confidence
intervals because winter event counts will be small. Compare rule thresholds on
a holdout period (for example, the last two weeks) and do not tune and accept
on the same data.

Proposed starting targets for review, not guarantees: high-risk precision
>= 0.7, recall >= 0.6, false-alarm rate < 0.3. Adjust after the pilot.

### 6.3 Phases

| Phase | Work | Deliverable | Exit criteria |
|---|---|---|---|
| 0 | This plan; API spike; fixture | Plan + fixture + live check | Document reviewed; endpoint/fields confirmed |
| 1 | `weather.py` fetch/parse/cache; `--weather-json`; no posting | PR with parser tests | Fixture and mocked tests pass; live dry-run works |
| 2 | Scoring and `--weather` line; no standalone posts | PR with scorer/CLI tests | Dry-run shows 4 h/12 h labels; tests pass |
| 3 | Pilot logging for 2–4 weeks; review; tune only with holdout | Log summary + threshold note | False positives/negatives understood; thresholds approved |
| 4 | Optional standalone posts / weather-driven alerts if justified | PR + docs | Validation acceptable; attribution/dedupe verified |
| 5 | Optional ML, only if rule-based plateaus and data suffice | Separate PR | Beats baseline on holdout; complexity justified |

## 7. Risks and limitations

- Forecast grid is roughly 1 km; an address can sit in a microclimate. Use the
  nearest grid point, not a false precision claim.
- 2 m air temperature is not road-surface temperature. Snow/rain/ice and
  freezing rain are ambiguous; temperature inversions and wet-road cooling are
  not modeled.
- MET precipitation is water equivalent, not snow depth; snow-to-water ratio
  varies.
- PlogNorge updates can lag or be absent; colour buckets are not continuous
  activity, and there is no crew-dispatch data.
- Forecasts update; a 4/12 h window can straddle model updates. Label output
  as a forecast, not a guarantee.
- Bluesky has a character limit, duplicate-post risk, and rate limits; time
  zones/DST need explicit handling (`Europe/Oslo`).
- MET terms require identification, traffic restraint, caching, and attribution;
  there is no SLA. 429/403/400 are possible.
- Rule thresholds are heuristics and are season/region dependent. They need
  pilot review.
- Logs may contain public coordinates; avoid personal data. Bluesky credentials
  remain handled as existing secrets.

## 8. Licensing, attribution, compliance

- MET data/products are, unless specified otherwise, licensed under the
  Norwegian Licence for Open Government Data (NLOD) 2.0 and Creative Commons
  4.0 BY. Weather icons are © Yr/NRK under CC BY 4.0. See
  <https://developer.yr.no/doc/License/>.
- Credit "Data from MET Norway" and link to the source/license; indicate that
  changes were made (forecast processing/scoring). Do not suggest MET endorses
  the bot or the prediction.
- Include compact attribution in forecast posts when space allows, e.g.
  `Data: MET Norway (CC BY 4.0)`; keep full attribution in this plan/README.
  If the post is too short for it, use a reply or image alt text rather than
  dropping credit.
- Follow the ToS: identifying User-Agent, 4-decimal coordinates, caching per
  `Expires`, `If-Modified-Since`, jitter, no repeated requests, and immediate
  backoff on 429. The 20 requests/second ceiling is not a target.
- No API key is required for the public MET endpoint. Do not commit Bluesky
  credentials; the existing secret handling stays unchanged.

## 9. Open decisions

1. **Definition of "active":** conditions/need vs actual crew dispatch.
   Recommend conditions-based, explicitly labeled as a forecast.
2. **Default area/windows:** Bærum group 80 matches the requested 4/12 h
   windows. Other areas use 2/18 h or 2/24 h groups; decide whether 4/12 h is
   fixed or mapped to each group's thresholds. Recommend configurable, default
   4/12 h for this template.
3. **Delivery:** append to the normal post (v1) vs standalone forecast posts
   (v2). Recommend append first.
4. **Recent-status prior:** use PlogNorge last visits in combined mode?
   Recommend yes; weather-only mode no.
5. **Thresholds/weights and approval owner:** the proposed constants are
   starting values. Recommend a pilot review before enabling posts.
6. **Language:** Norwegian matches existing posts; bilingual is possible.
   Recommend Norwegian for the template, docs in English.
7. **Attribution placement:** compact post footer vs reply/alt text. Recommend
   compact footer plus full docs.

## 10. Acceptance criteria for this plan

- The document is committed on a branch/PR in `turbolego/PlogNorgeBluesky`
  (or otherwise landed in the repo).
- API/endpoint/field claims are checked against a live request; the example is
  labeled as an observation, not a guarantee.
- Scope, non-goals, limitations, and the difference between "need" and
  "dispatch" are explicit.
- Proposed config, CLI, tests, and workflow changes are implementable with
  existing dependencies and the current CI test command.
- No secrets or unapproved personal contact details are in the public document.
- Reviewers can approve or adjust scope without re-architecting the bot.

## Appendix A: minimal implementation sketch

```python
# weather.py (sketch; not implementation)
def score_windows(hours, windows=(4, 12)):
    out = {}
    for n in windows:
        step = [h for h in hours if h["time"] <= now + timedelta(hours=n)]
        scores = [hourly_score(h) for h in step]
        snow = sum(h["snow_mm_h"] for h in step)
        out[f"{n}h"] = summarize(scores, snow)
    return out
```

The real implementation should handle missing data, UTC/local conversion,
caching, and explicit reasons; the sketch is only to show the shape.

## Appendix B: observed live response (abridged)

```text
HTTP/1.1 200 OK
Expires: Sun, 20 Dec 2026 08:51:03 GMT
Last-Modified: Sun, 20 Dec 2026 08:20:39 GMT

properties.timeseries[0]:
  time: "2026-12-20T08:00:00Z"
  data.instant.details.air_temperature: 1.9
  data.instant.details.wind_speed: 2.0
  next_1_hours.details.precipitation_amount: 0.6
  next_1_hours.details.probability_of_precipitation: 99.8
  next_1_hours.summary.symbol_code: "rain"
  next_6_hours.details.precipitation_amount: 3.8
```

This was a real request for the configured Bærum coordinates on 2026-12-20.
Forecast values change; use the live API, not this example, in production.
