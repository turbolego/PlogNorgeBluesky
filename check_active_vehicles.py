#!/usr/bin/env python3
"""Read-only PlogNorge live-vehicle check for GitHub Actions.

Calls Home/GetActiveVehiclesPositions for the configured status group and logs
the HTTP status, count/keys, and optional raw body. It does not post or modify
data.

By default the raw body is omitted so live vehicle coordinates are not written
to public Actions logs. Use --full for the raw response (may include live
vehicle locations).

The endpoint may be empty or return 403 when the group has live/vehicle data
disabled; that is a diagnostic result, not a bot failure.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

import requests

from config import load_config
from plowbot import fetch_status_session, get_status_groups, resolve_status_group

LOGGER = logging.getLogger("check_active_vehicles")
MAX_BODY_CHARS = 12000


def _preview(value: Any, limit: int = MAX_BODY_CHARS) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if len(text) > limit:
        return text[:limit] + f"\n... truncated ({len(text)} chars total)"
    return text


def summarize_active_vehicles(
    response: Any,
    full: bool = False,
) -> tuple[bool, list[str]]:
    """Return (ok, lines) for a GetActiveVehiclesPositions response."""
    lines = [
        f"HTTP {response.status_code} "
        f"{response.headers.get('content-type', '')}"
    ]
    if response.status_code != 200:
        lines.append("ERROR: endpoint did not return 200")
        lines.append(response.text[:1000])
        return False, lines

    try:
        payload = response.json()
    except ValueError:
        lines.append("Non-JSON response:")
        lines.append(response.text[:1000])
        return False, lines

    if isinstance(payload, list):
        lines.append(f"count={len(payload)}")
        if full:
            lines.append(_preview(payload))
        else:
            lines.append(
                "body omitted; use --full for the raw payload "
                "(may include live vehicle locations)"
            )
    elif isinstance(payload, dict):
        lines.append(f"keys={list(payload.keys())}")
        for key, value in payload.items():
            if isinstance(value, list):
                lines.append(f"{key}_count={len(value)}")
        if full:
            lines.append(_preview(payload))
        else:
            lines.append(
                "body omitted; use --full for the raw payload "
                "(may include live vehicle locations)"
            )
    else:
        lines.append(f"type={type(payload).__name__}")
        if full:
            lines.append(_preview(payload))

    return True, lines


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Log PlogNorge GetActiveVehiclesPositions for the configured area/group."
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Log the raw response body (may include live vehicle locations).",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        cfg = load_config()
        session = fetch_status_session(cfg)
        groups = get_status_groups(cfg, session)
        group = resolve_status_group(cfg, groups)
    except Exception as exc:
        LOGGER.error("Could not prepare PlogNorge session: %s", exc)
        return 2

    group_id = group["Id"]
    print(f"area={cfg.area} group_id={group_id} group_name={group.get('Name')}")

    # Context for interpreting a live-vehicle result: the public map's own
    # time slider is past/current only, so a live position would be a separate
    # data class.
    try:
        r = session.post(
            f"{cfg.base_url}/Home/GetTimeSliderSettings",
            json=group_id,
            timeout=60,
        )
        print(f"GetTimeSliderSettings HTTP {r.status_code}: {r.text[:1000]}")
    except requests.RequestException as exc:
        print(f"GetTimeSliderSettings request failed: {exc}")

    try:
        r = session.get(
            f"{cfg.base_url}/Home/GetActiveVehiclesPositions"
            f"?statusGroupId={group_id}",
            timeout=60,
        )
    except requests.RequestException as exc:
        print(f"GetActiveVehiclesPositions request failed: {exc}")
        return 1

    ok, lines = summarize_active_vehicles(r, full=args.full)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())