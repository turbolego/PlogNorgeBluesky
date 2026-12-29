#!/usr/bin/env python3
"""Read-only PlogNorge live-vehicle check for GitHub Actions.

Calls Home/GetActiveVehiclesPositions for the configured status group and logs
the HTTP status, count/keys, and optional raw body. It does not post or modify
data.

By default the raw body is omitted so live vehicle coordinates are not written
to public Actions logs. `--full` prints the raw response (may include live
vehicle locations), but it is gated behind PLOG_ALLOW_RAW_BODY=1 so it cannot
be switched on by accident in a workflow run.

No credentials are read from Actions secrets for this endpoint: the
anti-forgery token is fetched from the area page at runtime and request headers
are never logged.

The endpoint may be empty or return 403 when the group has live/vehicle data
disabled; that is a diagnostic result, not a bot failure. Requests carry a
timeout (default 60s, PLOG_REQUEST_TIMEOUT) so a hung API cannot stall CI.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import Any

import requests

from config import Config, load_config
from plowbot import fetch_status_session, get_status_groups, resolve_status_group

LOGGER = logging.getLogger("check_active_vehicles")
MAX_BODY_CHARS = 12000
DEFAULT_REQUEST_TIMEOUT = 60.0
RAW_BODY_ENV = "PLOG_ALLOW_RAW_BODY"
TIMEOUT_ENV = "PLOG_REQUEST_TIMEOUT"


def _request_timeout() -> float:
    """HTTP timeout in seconds (connect and read), configurable."""
    raw = os.environ.get(TIMEOUT_ENV, str(DEFAULT_REQUEST_TIMEOUT))
    try:
        timeout = float(raw)
    except ValueError:
        raise RuntimeError(f"{TIMEOUT_ENV} must be a number, got {raw!r}") from None
    if timeout <= 0:
        raise RuntimeError(f"{TIMEOUT_ENV} must be > 0, got {raw!r}")
    return timeout


def _raw_body_allowed(full: bool) -> bool:
    """Only log raw bodies when explicitly allowed by env, not just a flag."""
    if not full:
        return False
    if os.environ.get(RAW_BODY_ENV) != "1":
        print(
            f"WARNING: --full was given but {RAW_BODY_ENV}=1 is not set; "
            "omitting the raw body so live vehicle locations stay out of logs."
        )
        return False
    print(
        f"WARNING: raw body logging enabled via {RAW_BODY_ENV}=1; "
        "the response may include live vehicle locations."
    )
    return True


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


def run_check(
    session: requests.Session,
    cfg: Config,
    group: dict,
    full: bool,
) -> int:
    """Run the diagnostic. Returns a process exit code; never raises on HTTP errors."""
    group_id = group["Id"]
    print(f"area={cfg.area} group_id={group_id} group_name={group.get('Name')}")

    timeout = _request_timeout()
    try:
        r = session.post(
            f"{cfg.base_url}/Home/GetTimeSliderSettings",
            json=group_id,
            timeout=timeout,
        )
        print(f"GetTimeSliderSettings HTTP {r.status_code}: {r.text[:1000]}")
    except requests.Timeout:
        print(f"GetTimeSliderSettings request timed out after {timeout:g}s")
    except requests.RequestException as exc:
        print(f"GetTimeSliderSettings request failed: {exc}")

    try:
        r = session.get(
            f"{cfg.base_url}/Home/GetActiveVehiclesPositions",
            params={"statusGroupId": group_id},
            timeout=timeout,
        )
    except requests.Timeout:
        print(f"GetActiveVehiclesPositions request timed out after {timeout:g}s")
        return 1
    except requests.RequestException as exc:
        print(f"GetActiveVehiclesPositions request failed: {exc}")
        return 1

    ok, lines = summarize_active_vehicles(r, full=full)
    print("\n".join(lines))
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Log PlogNorge GetActiveVehiclesPositions for the configured area/group."
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "Log the raw response body (may include live vehicle locations). "
            f"Requires {RAW_BODY_ENV}=1."
        ),
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    full = _raw_body_allowed(args.full)

    try:
        cfg = load_config()
        session = fetch_status_session(cfg)
        groups = get_status_groups(cfg, session)
        group = resolve_status_group(cfg, groups)
    except Exception as exc:
        LOGGER.error("Could not prepare PlogNorge session: %s", exc)
        return 2

    try:
        return run_check(session, cfg, group, full)
    except Exception as exc:  # keep CI logs readable; no traceback on failures
        LOGGER.error("PlogNorge check failed unexpectedly: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())