#!/usr/bin/env python3
"""
Snow Plow Bot (template)

Monitors PlogNorge (Mobiwin) winter-maintenance data for a configurable area
and reports the plow status of road segments near a configurable address to
Bluesky. Everything location-specific lives in config.toml.

Run modes:
  - With BSKY_HANDLE + BSKY_PASSWORD set: posts to Bluesky via atproto.
  - Without credentials (or with --dry-run): prints the would-be post.
  - --list-groups: prints the status groups available for the area.
"""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from config import Config, load_config
from prediction_model import iso_z

load_dotenv()

BSKY_HANDLE = os.getenv("BSKY_HANDLE")
BSKY_PASSWORD = os.getenv("BSKY_PASSWORD")

# HTTP codes that can be transient on PlogNorge's shared QA farm: a 404
# during an app rebuild, 429/5xx under load. Retried with linear backoff;
# anything else (400/401/403) is returned immediately.
RETRYABLE_HTTP = {404, 408, 429, 500, 502, 503, 504}
MAX_REQUEST_ATTEMPTS = 6
REQUEST_RETRY_DELAY_S = 2


def retry_request(
    s: requests.Session,
    method: str,
    url: str,
    max_attempts: int = MAX_REQUEST_ATTEMPTS,
    base_delay: float = REQUEST_RETRY_DELAY_S,
    **kwargs,
) -> requests.Response:
    """Run one request, retrying connection errors and transient HTTP codes.

    The last attempt's failure is raised as a RuntimeError so callers get a
    single clear error after the whole backoff window.
    """
    last: object = None
    for attempt in range(1, max_attempts + 1):
        try:
            r = s.request(method, url, **kwargs)
        except requests.RequestException as e:
            r = None
            last = f"connection error: {e}"
        else:
            if r.status_code not in RETRYABLE_HTTP:
                return r
            last = f"HTTP {r.status_code}"
        if attempt < max_attempts:
            delay = base_delay * attempt
            logging.warning(
                "Transient PlogNorge failure (%s: %s); retry %d/%d in %ds",
                url, last, attempt, max_attempts - 1, delay,
            )
            time.sleep(delay)
    raise RuntimeError(
        f"PlogNorge request {method} {url} failed after {max_attempts} attempts: {last}"
    )

# Used when the status group can't be fetched (PlogNorge's usual defaults).
DEFAULT_STATUS_GROUP = {
    "Id": None,
    "Name": "",
    "ColorHexNotVisited": "#ff0000",
    "ColorHexVisisted": "#3333ff",
    "ColorHexRecentlyVisited": "#33ff00",
    "MinutesBackRecentlyVisited": 240,
    "MinutesBackVisited": 720,
}

NORWEGIAN_MONTHS = [
    "Januar", "Februar", "Mars", "April", "Mai", "Juni",
    "Juli", "August", "September", "Oktober", "November", "Desember",
]
NORWEGIAN_WEEKDAYS = [
    "Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)


# ---------------------------------------------------------------------------
# Change detection
#
# When [post].post_on_changes_only is true (the default), the bot only posts
# to Bluesky if at least one road segment in the selected area changes *colour*
# since the previous run. The last-seen colours are persisted to a small JSON
# file (committed back to the repo by the workflow) so they survive across runs.
#
# Colour is the right signal: the map draws each segment with PlogNorge's
# status colour, and a segment's colour changes when it is plowed or when it
# ages across the status group's thresholds. A new plow visit that refreshes
# LatestVisitTime but leaves the segment in the same colour bucket (e.g. it
# was already "plowed within 12 h") must not trigger a post, while a colour
# change caused by aging must.
# ---------------------------------------------------------------------------
STATE_VERSION = 2


def segment_signature(near: list[dict], group: dict) -> dict[str, str]:
    """Per-segment signature: {segment_id: rendered colour}.

    This is exactly the colour the map uses for each segment (falling back to
    the status group's "not visited" colour), so a change here means the
    published map changed. Segment ids are keys, so a segment entering or
    leaving the radius also counts as a change.
    """
    fallback = str(group.get("ColorHexNotVisited") or "#ff0000").strip().lower()
    sig: dict[str, str] = {}
    for s in near:
        ident = str(s.get("id"))
        color = s.get("color") or fallback
        sig[ident] = str(color).strip().lower()
    return sig


def colour_for_last_visit(last_visit: datetime | None, group: dict, now: datetime) -> str:
    """Render the colour a last-visit timestamp implies with this status group.

    Mirrors the bucket thresholds PlogNorge uses for the map colours (see
    status_label/group_hours) so a timestamp stored by the older v1 state file
    can be compared with the live API's colours.
    """
    not_visited = str(group.get("ColorHexNotVisited") or "#ff0000").strip().lower()
    if last_visit is None:
        return not_visited
    recent_h = float(group.get("MinutesBackRecentlyVisited", 240)) / 60
    visited_h = float(group.get("MinutesBackVisited", 720)) / 60
    hours = (now - last_visit).total_seconds() / 3600
    if hours <= recent_h:
        return str(group.get("ColorHexRecentlyVisited") or not_visited).strip().lower()
    if hours <= visited_h:
        return str(group.get("ColorHexVisisted") or not_visited).strip().lower()
    return not_visited


def legacy_colours_at(
    segments: dict[str, str], group: dict, at: datetime, tz: ZoneInfo
) -> dict[str, str] | None:
    """Colours a v1 timestamp state implied at `at` (timezone-aware).

    Returns None when a timestamp is missing or unparseable: without a reliable
    baseline the caller should post rather than silently skip.
    """
    result: dict[str, str] = {}
    for ident, raw in segments.items():
        last_visit = parse_visit_raw(raw, tz)
        if last_visit is None:
            return None
        result[str(ident)] = colour_for_last_visit(last_visit, group, at)
    return result


def _read_state(cfg: Config) -> tuple[dict[str, str] | None, bool, datetime | None]:
    """Return (stored colours, is_legacy, updated_at).

    `segments` is None when the state file is missing or unreadable. The
    boolean is True for the old timestamp-only format, whose values are
    LatestVisitTime strings rather than colours.
    """
    import os
    p = os.path.join(os.getcwd(), cfg.state_file)
    if not os.path.exists(p):
        return None, False, None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logging.warning("Could not read state file %s: %s", p, e)
        return None, False, None
    segments = data.get("segments") if isinstance(data, dict) else None
    if not isinstance(segments, dict):
        return None, False, None
    # v1 stored LatestVisitTime strings; v2 stores colours (#rrggbb).
    legacy = any(
        not (isinstance(v, str) and v.strip().startswith("#"))
        for v in segments.values()
    )
    updated_at = None
    raw_updated = data.get("updated_at") if isinstance(data, dict) else None
    if isinstance(raw_updated, str):
        try:
            updated_at = datetime.fromisoformat(raw_updated.replace("Z", "+00:00"))
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
        except ValueError:
            updated_at = None
    def normalize(value: object) -> str:
        text = str(value).strip()
        # v2 stores colours (normalise case for comparison); v1 stores
        # timestamps, whose "Z" UTC suffix must keep its case: fromisoformat
        # rejects a lowercase "z".
        return text.lower() if text.startswith("#") else text

    return {str(k): normalize(v) for k, v in segments.items()}, legacy, updated_at


def load_state(cfg: Config) -> dict[str, str] | None:
    """Return the previously stored colour signature, or None if absent/legacy."""
    segments, legacy, _ = _read_state(cfg)
    if segments is None or legacy:
        return None
    return segments


def save_state(cfg: Config, signature: dict[str, str]) -> None:
    """Persist the current colour signature for the next run's comparison.

    No-op when the stored signature is unchanged, so the state file (and any
    git commit of it) only churns when a segment's colour actually changed.
    """
    import os
    from datetime import datetime, timezone
    previous, legacy, _ = _read_state(cfg)
    if not legacy and previous == signature:
        return
    p = os.path.join(os.getcwd(), cfg.state_file)
    payload = {
        "version": STATE_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "segments": signature,
    }
    with open(p, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
    logging.info("Saved segment colour state to %s", p)


def has_segment_changes(cfg: Config, near: list[dict], group: dict) -> bool:
    """True when the current colours differ from the last ones we saw.

    With no stored state (first run), return True so the initial baseline
    snapshot is posted once. A v1 state stores raw LatestVisitTime strings;
    render those timestamps as colours at the state's updated_at and compare
    that with the current colours. Migrating without posting would silently
    drop a real colour change (the green-to-red transition that happened
    while the bot was idle), so a difference posts; only an identical
    baseline migrates quietly.
    """
    if not cfg.post_on_changes_only:
        return True
    current = segment_signature(near, group)
    previous, legacy, updated_at = _read_state(cfg)
    if previous is None:
        logging.info("No prior state found - posting initial baseline snapshot")
        return True
    if legacy:
        if updated_at is None:
            logging.warning(
                "Legacy timestamp-only state has no readable updated_at; "
                "posting to establish a colour baseline"
            )
            return True
        implied = legacy_colours_at(previous, group, updated_at, cfg.tz)
        if implied is None:
            logging.warning(
                "Legacy timestamp-only state has an unusable timestamp; "
                "posting to establish a colour baseline"
            )
            return True
        if implied == current:
            logging.info(
                "Legacy timestamp-only state matches current colours; "
                "migrating it to the colour baseline without posting"
            )
            return False
        changed = sorted(k for k in current if implied.get(k) != current[k])
        logging.info(
            "Colour change since last state (legacy timestamps): %s",
            ", ".join(changed),
        )
        return True
    if current != previous:
        changed = sorted(k for k in current if previous.get(k) != current[k])
        logging.info("Colour change on segment(s): %s", ", ".join(changed))
        return True
    return False


# ---------------------------------------------------------------------------
# PlogNorge data
# ---------------------------------------------------------------------------
def fetch_status_session(cfg: Config) -> requests.Session:
    """GET the area page, capture the ASP.NET anti-forgery token + cookies.

    The server remembers the area in the session, so later API calls
    (GetStatusGroups, GetVisits) apply to the configured area.
    """
    page = cfg.map_url()
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Referer": page,
        }
    )
    r = retry_request(s, "GET", page, allow_redirects=False, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(
            f"PlogNorge area '{cfg.area}' not found ({page} -> HTTP {r.status_code})"
        )
    m = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', r.text)
    if not m:
        raise RuntimeError("No __RequestVerificationToken found in page")
    s.headers["RequestVerificationToken"] = m.group(1)
    s.headers["X-Requested-With"] = "XMLHttpRequest"
    return s


def get_status_groups(cfg: Config, s: requests.Session | None = None) -> list[dict]:
    s = s or fetch_status_session(cfg)
    r = retry_request(s, "GET", f"{cfg.base_url}/Home/GetStatusGroups", timeout=30)
    r.raise_for_status()
    return r.json() or []


def resolve_status_group(cfg: Config, groups: list[dict]) -> dict:
    """Pick the configured status group (or the first one if none is set)."""
    if not groups:
        raise RuntimeError(f"Area '{cfg.area}' has no status groups")
    if cfg.status_group_id is None:
        return groups[0]
    for g in groups:
        if g.get("Id") == cfg.status_group_id:
            return g
    available = ", ".join(f"{g['Id']} ({g['Name']})" for g in groups)
    raise RuntimeError(
        f"status_group_id {cfg.status_group_id} not found for area "
        f"'{cfg.area}'. Available: {available}"
    )


def get_plognorge_data(cfg: Config) -> tuple[dict, list[dict]]:
    """Return (status_group, segments) for the configured area."""
    s = fetch_status_session(cfg)
    group = resolve_status_group(cfg, get_status_groups(cfg, s))
    pr = retry_request(
        s,
        "POST",
        f"{cfg.base_url}/Home/GetVisits",
        json={
            "Date": datetime.now(timezone.utc).isoformat(),
            "StatusGroupId": group["Id"],
        },
        headers={"Content-Type": "application/json; charset=utf-8"},
        timeout=120,
    )
    pr.raise_for_status()
    return group, pr.json().get("MaintenanceObjectVisits") or []


def parse_wkt(wkt: str) -> tuple[str, list[list[tuple[float, float]]]]:
    """Parse WKT into (kind, parts) where each part is [(lng, lat), ...].

    Supports (MULTI)POINT, (MULTI)LINESTRING and (MULTI)POLYGON.
    """
    m = re.match(r"\s*([A-Z]+)", wkt or "")
    kind = m.group(1) if m else ""
    parts = []
    for group in re.findall(r"\(([^()]+)\)", wkt or ""):
        pts = [
            (float(a), float(b))
            for a, b in re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", group)
        ]
        if pts:
            parts.append(pts)
    return kind, parts


def _to_local_m(lat0: float, lng0: float, lng: float, lat: float):
    """Equirectangular projection to metres around (lat0, lng0)."""
    R = 6371000.0
    x = math.radians(lng - lng0) * R * math.cos(math.radians(lat0))
    y = math.radians(lat - lat0) * R
    return x, y


def _point_in_ring(x: float, y: float, ring: list[tuple[float, float]]) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def distance_to_geometry_m(cfg: Config, kind: str, parts) -> float:
    """Min distance (m) from the configured location to a parsed geometry."""
    best = math.inf
    for part in parts:
        pts = [_to_local_m(cfg.latitude, cfg.longitude, lng, lat) for lng, lat in part]
        if kind.endswith("POLYGON") and len(pts) > 2 and _point_in_ring(0, 0, pts):
            return 0.0
        if len(pts) == 1:
            best = min(best, math.hypot(*pts[0]))
            continue
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            dx, dy = x2 - x1, y2 - y1
            seg_len2 = dx * dx + dy * dy
            t = 0.0 if seg_len2 == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / seg_len2))
            best = min(best, math.hypot(x1 + t * dx, y1 + t * dy))
    return best


def parse_visit_raw(raw, tz: ZoneInfo) -> datetime | None:
    """Parse a PlogNorge timestamp, treating naive values as local time."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def parse_visit_time(cfg: Config, raw):
    """PlogNorge LatestVisitTime is naive local time, e.g. '2026-11-13T21:53:41.14'."""
    return parse_visit_raw(raw, cfg.tz)


def segments_near_target(cfg: Config, all_segments: list[dict]) -> list[dict]:
    """Return segments whose geometry passes within radius_m of the location."""
    out = []
    for seg in all_segments:
        kind, parts = parse_wkt(seg.get("Wkt") or "")
        if not parts:
            continue
        dm = distance_to_geometry_m(cfg, kind, parts)
        if cfg.min_distance_m <= dm <= cfg.radius_m:
            out.append(
                {
                    "id": seg.get("Id"),
                    "color": seg.get("Color"),
                    "last_visit_raw": seg.get("LatestVisitTime"),
                    "last_visit": parse_visit_time(cfg, seg.get("LatestVisitTime")),
                    "distance_m": round(dm, 1),
                    "kind": kind,
                    "parts": parts,
                }
            )
    out.sort(key=lambda x: x["distance_m"])
    return out


def get_latest_event_time(cfg: Config, segments: list[dict]) -> str:
    """'Fredag 13 November 2026 kl. 07:37' (local time)."""
    visits = [s["last_visit"] for s in segments if s.get("last_visit")]
    if not visits:
        return "Ingen data"
    t = max(visits).astimezone(cfg.tz)
    return (
        f"{NORWEGIAN_WEEKDAYS[t.weekday()]} {t.day} "
        f"{NORWEGIAN_MONTHS[t.month - 1]} {t.year} kl. {t.hour:02d}:{t.minute:02d}"
    )


# ---------------------------------------------------------------------------
# Post composition
# ---------------------------------------------------------------------------
def group_hours(group: dict) -> tuple[float, float]:
    """(recently_visited_hours, visited_hours) thresholds of a status group."""
    return (
        group.get("MinutesBackRecentlyVisited", 240) / 60,
        group.get("MinutesBackVisited", 720) / 60,
    )


def status_label(seg: dict, group: dict) -> str:
    lv = seg["last_visit"]
    if lv is None:
        return "no recorded plow visit"
    hours = (datetime.now(timezone.utc) - lv).total_seconds() / 3600
    recent_h, visited_h = group_hours(group)
    if hours <= recent_h:
        return f"plowed (visited < {recent_h:g}h)"
    if hours <= visited_h:
        return f"plowed (visited < {visited_h:g}h)"
    return f"NOT plowed recently (last plow {int(hours)}h ago)"


def build_post_text(cfg: Config, near: list[dict], group: dict) -> str:
    """Compose the Bluesky post for the current plow status (max ~300 chars)."""
    now_local = datetime.now(cfg.tz)
    lines = [
        f"🚜 Plog-status {cfg.name} ({now_local:%Y-%m-%d %H:%M}):",
        f"• {len(near)} segmenter < {cfg.radius_m:g} m",
    ]
    visits = [s["last_visit"].astimezone(cfg.tz) for s in near if s["last_visit"]]
    if visits:
        lines += [
            f"• Sist pløyd: {max(visits):%d.%m.%Y kl %H.%M}",
            f"• Eldste: {min(visits):%d.%m.%Y kl %H.%M}",
        ]
    else:
        lines.append("• Ingen pløyebesøk registrert")

    lines.append(f"Kart: {cfg.map_url(group.get('Id'))}")
    if cfg.hashtags:
        lines.append(" ".join(f"#{h}" for h in cfg.hashtags))
    return "\n".join(lines)


def build_alt_text(cfg: Config, near: list[dict], group: dict) -> str:
    recent_h, visited_h = group_hours(group)
    return (
        f"Snow-plow status map around {cfg.name}, showing {len(near)} road "
        f"segments within {cfg.radius_m:g} m coloured by PlogNorge status "
        f"(plowed within {recent_h:g} h, within {visited_h:g} h, or not "
        f"plowed recently)."
    )


def dry_run(text: str) -> bool:
    print("\n" + "=" * 60)
    print("DRY RUN - would post to Bluesky:")
    print("=" * 60)
    print(text)
    print("=" * 60)
    return True


def encode_image_for_bluesky(image_path: str) -> bytes:
    """Re-encode a map image as JPEG under Bluesky's practical size limit."""
    from PIL import Image

    im = Image.open(image_path).convert("RGB")
    if max(im.size) > 2048:
        im.thumbnail((2048, 2048))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def build_richtext_facets(text: str) -> list:
    """Build AT Protocol richtext facets so #hashtags and URLs are clickable.

    Bluesky does *not* auto-detect hashtags or links in post text - the client
    must annotate each span with an ``app.bsky.richtext.facet`` whose
    ``ByteSlice`` index points at the span in **UTF-8 bytes** (not characters).
    Without this, hashtags and URLs render as plain, non-clickable text.

    Hashtags become ``Tag`` facets; http(s) URLs become ``Link`` facets.
    """
    from atproto import models
    R = models.AppBskyRichtextFacet

    entries: list[tuple[int, int, object]] = []

    def span(ch_start: int, ch_end: int) -> tuple[int, int]:
        return (len(text[:ch_start].encode("utf-8")),
                len(text[:ch_end].encode("utf-8")))

    # Hashtags -> Tag facets
    for m in re.finditer(r"#\w+", text):
        bs, be = span(m.start(), m.end())
        tag = text[m.start() + 1:m.end()]  # without the leading '#'
        entries.append((bs, be, R.Main(
            features=[R.Tag(tag=tag)],
            index=R.ByteSlice(byte_start=bs, byte_end=be),
        )))
    # URLs -> Link facets
    for m in re.finditer(r"https?://\S+", text):
        bs, be = span(m.start(), m.end())
        entries.append((bs, be, R.Main(
            features=[R.Link(uri=text[m.start():m.end()])],
            index=R.ByteSlice(byte_start=bs, byte_end=be),
        )))

    # Facets must be ordered and non-overlapping (the AT Protocol rejects
    # overlapping ranges).
    entries.sort(key=lambda e: (e[0], e[1]))
    facets, last_end = [], -1
    for bs, be, facet in entries:
        if bs < last_end:
            continue
        facets.append(facet)
        last_end = be
    return facets


def post_to_bluesky(text: str, image_path: str | None = None,
                    alt_text: str = "") -> bool:
    if not BSKY_HANDLE or not BSKY_PASSWORD:
        logging.warning("BSKY_HANDLE/BSKY_PASSWORD not set - skipping Bluesky post")
        return False
    from atproto import Client, models  # lazy: keep dry runs dependency-free

    client = Client()
    client.login(BSKY_HANDLE.strip(), BSKY_PASSWORD.strip())
    facets = build_richtext_facets(text)

    if not image_path:
        client.send_post(text, facets=facets)
        logging.info("Posted text to Bluesky as %s", BSKY_HANDLE)
        return True

    blob = client.upload_blob(encode_image_for_bluesky(image_path)).blob
    client.app.bsky.feed.post.create(
        repo=client.me.did,
        record=models.AppBskyFeedPost.Record(
            text=text,
            created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            facets=facets,
            embed=models.AppBskyEmbedImages.Main(
                images=[models.AppBskyEmbedImages.Image(image=blob, alt=alt_text)]
            ),
        ),
    )
    logging.info("Posted to Bluesky (with map image) as %s", BSKY_HANDLE)
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def list_groups(cfg: Config) -> int:
    groups = get_status_groups(cfg)
    print(f"Status groups for PlogNorge area '{cfg.area}':")
    for g in groups:
        recent_h, visited_h = group_hours(g)
        print(
            f"  {g['Id']:>5}  {g['Name']}  "
            f"(recent < {recent_h:g} h, visited < {visited_h:g} h)  "
            f"{cfg.map_url(g['Id'])}"
        )
    return 0


def _visit_utc(cfg, raw: str | None) -> str | None:
    if not raw:
        return None
    visited = parse_visit_time(cfg, raw)
    return iso_z(visited.astimezone(timezone.utc)) if visited else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    ap.add_argument("--config", help="Path to config file (default: config.toml)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print the post instead of sending it")
    ap.add_argument("--no-post", action="store_true",
                    help="Fetch + print, never send (alias of --dry-run)")
    ap.add_argument("--list-groups", action="store_true",
                    help="List the status groups for the configured area and exit")
    ap.add_argument("--force-post", action="store_true",
                    help="Post to Bluesky even if no road segment changed "
                         "(overrides [post].post_on_changes_only; for debugging)")
    ap.add_argument("--log-visits", action="store_true",
                    help="Append this fetch's near segments to data/visits.jsonl")
    args = ap.parse_args()

    try:
        cfg = load_config(args.config)
    except (OSError, ValueError, KeyError) as e:
        logging.error("Invalid configuration: %s", e)
        return 2

    if args.force_post:
        cfg = dataclasses.replace(cfg, post_on_changes_only=False)
        logging.info("--force-post: ignoring post_on_changes_only; "
                     "will post even if nothing changed")

    if args.list_groups:
        return list_groups(cfg)

    logging.info("Fetching PlogNorge data for area '%s' ...", cfg.area)
    try:
        group, all_segments = get_plognorge_data(cfg)
    except Exception as e:
        logging.error("Failed to fetch PlogNorge data: %s", e)
        return 1

    logging.info("Got %d segments total (status group %s: %s)",
                 len(all_segments), group.get("Id"), group.get("Name"))
    near = segments_near_target(cfg, all_segments)
    if not near:
        logging.warning("No segments found within %g m of %s", cfg.radius_m, cfg.name)
    for s in near:
        logging.info("  seg %s  %6.1f m  %s", s["id"], s["distance_m"], status_label(s, group))

    if args.log_visits and near:
        from validation import VISITS_LOG, append_jsonl

        append_jsonl(VISITS_LOG, {
            "timestamp": iso_z(datetime.now(timezone.utc)),
            "source": "plowbot",
            "group_id": cfg.status_group_id,
            "segments": {
                str(s["id"]): {
                    "last_visit": _visit_utc(cfg, s.get("last_visit_raw")),
                    "color": s.get("color"),
                    "distance_m": s.get("distance_m"),
                }
                for s in near
            },
        })

    text = build_post_text(cfg, near, group)

    # Best-effort map image: falls back to a vector schematic without tiles.
    image_path = None
    try:
        from render_map import render_map
        image_path = render_map(cfg, near, group)
    except Exception as e:
        logging.warning("Map image render failed, posting text only: %s", e)

    # Change detection: when post_on_changes_only is set (default), skip the
    # Bluesky post unless at least one in-area road segment's colour changed
    # since the previous run. The map is still (re)rendered and committed each
    # time.
    changed = has_segment_changes(cfg, near, group)
    if cfg.post_on_changes_only and not changed:
        # A matching v1 baseline is migrated here; a current v2 state is a
        # no-op. On the posting path the state is only saved after the post
        # lands, so a failed post is retried rather than marked as seen.
        if not (args.dry_run or args.no_post):
            save_state(cfg, segment_signature(near, group))
        logging.info(
            "No road-segment colours in '%s' changed since the last run - "
            "skipping Bluesky post (post_on_changes_only)",
            cfg.area,
        )
        if image_path:
            logging.info("Map image saved to %s (no post: no colour changes)", image_path)
        return 0

    if args.dry_run or args.no_post or not (BSKY_HANDLE and BSKY_PASSWORD):
        if not (args.dry_run or args.no_post):
            logging.warning(
                "BSKY_HANDLE/BSKY_PASSWORD not set - printing the would-be post"
            )
        dry_run(text)
        if image_path:
            logging.info("Map image saved to %s (dry run)", image_path)
        return 0

    alt_text = build_alt_text(cfg, near, group)
    if post_to_bluesky(text, image_path, alt_text):
        # Advance the state only after a post landed, so a failed post is
        # retried next run instead of being marked as seen.
        save_state(cfg, segment_signature(near, group))
        return 0
    logging.error("Bluesky post failed - leaving state unchanged so the next run retries")
    return 1


if __name__ == "__main__":
    sys.exit(main())
