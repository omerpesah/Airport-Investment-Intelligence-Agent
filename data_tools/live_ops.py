"""OpenSky Network client (live, anonymous, free).

Two endpoints we rely on:
  * /states/all?<bbox>          -> instantaneous aircraft positions (snapshot)
  * /flights/departure|arrival  -> historical flight list for a window

Anonymous access is rate-limited and windows are capped at a few days, so the
caller keeps windows small and everything is cached. All functions return
(data, error_reason) and never raise.

Docs: https://openskynetwork.github.io/opensky-api/rest.html
"""
from __future__ import annotations

import logging
import os
import time
from typing import List, Optional, Tuple

from .base import bbox_around, cache_get, cache_get_stale, cache_set, http_get, http_post_form

logger = logging.getLogger("aia.data")

STATES_URL = "https://opensky-network.org/api/states/all"
DEPARTURE_URL = "https://opensky-network.org/api/flights/departure"
ARRIVAL_URL = "https://opensky-network.org/api/flights/arrival"
TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network/"
    "protocol/openid-connect/token"
)

STATES_TTL = 120          # snapshot freshness
FLIGHTS_TTL = 3600        # historical window is stable; cache an hour

DAY = 86400
# OpenSky's /flights endpoints partition data by UTC calendar day and reject
# (HTTP 400: "You can only query across 2 partitions") any query spanning more
# than 2 partitions. A raw `now - 2d .. now` window straddles 3 UTC days, so it
# always 400s -- the window MUST be aligned to whole UTC days and capped at 2.
MAX_PARTITION_DAYS = 2


def now_unix() -> int:
    return int(time.time())


def aligned_window(days: int, end: Optional[int] = None) -> Tuple[int, int]:
    """Build a (begin, end) unix window aligned to whole UTC days for /flights.

    Snaps `end` down to the most recent UTC midnight at/under `end` (default:
    now) and requests `days` whole days before it. The span is clamped to
    MAX_PARTITION_DAYS so the query stays within OpenSky's 2-partition limit.

    Aligning to midnight also avoids the current, batch-incomplete UTC day (the
    /flights endpoints are updated overnight), and makes the window -- and thus
    the cache key -- stable across calls within the same day.
    """
    anchor = end if end is not None else now_unix()
    end_aligned = (anchor // DAY) * DAY          # most recent UTC midnight <= anchor
    span = min(max(int(days), 1), MAX_PARTITION_DAYS)
    return end_aligned - span * DAY, end_aligned


# ---------------------------------------------------------------------------
# OAuth2 (client credentials). OpenSky deprecated anonymous access to the
# /flights endpoints; a FREE account provides a client id/secret. The states
# endpoint still allows limited anonymous use. Without credentials, flight-based
# metrics degrade to data gaps -- the system never fabricates them.
# ---------------------------------------------------------------------------
def opensky_configured() -> bool:
    return bool(os.getenv("OPENSKY_CLIENT_ID") and os.getenv("OPENSKY_CLIENT_SECRET"))


def _auth_header() -> Tuple[Optional[dict], Optional[str]]:
    """Return ({Authorization: Bearer ...}, None) or (None, reason)."""
    if not opensky_configured():
        return None, (
            "no OpenSky credentials (set OPENSKY_CLIENT_ID/SECRET from a free "
            "opensky-network.org account to enable flight data)"
        )
    cached = cache_get("opensky:token", ttl_seconds=10**9)  # TTL handled manually
    if cached and cached["expires_at"] - 30 > now_unix():
        return {"Authorization": f"Bearer {cached['token']}"}, None

    payload, err = http_post_form(
        TOKEN_URL,
        {
            "grant_type": "client_credentials",
            "client_id": os.getenv("OPENSKY_CLIENT_ID"),
            "client_secret": os.getenv("OPENSKY_CLIENT_SECRET"),
        },
    )
    if payload is None or "access_token" not in payload:
        return None, f"OpenSky token request failed ({err or 'no access_token'})"
    token = payload["access_token"]
    expires_in = int(payload.get("expires_in", 1800))
    cache_set("opensky:token", {"token": token, "expires_at": now_unix() + expires_in})
    return {"Authorization": f"Bearer {token}"}, None


def states_in_bbox(
    lat: float, lon: float, radius_km: float
) -> Tuple[Optional[int], Optional[str]]:
    """Return (aircraft_count, error). A cheap instantaneous congestion proxy."""
    lamin, lomin, lamax, lomax = bbox_around(lat, lon, radius_km)
    key = ("opensky:states", round(lamin, 2), round(lomin, 2), round(lamax, 2), round(lomax, 2))
    cached = cache_get(key, STATES_TTL)
    if cached is not None:
        return cached, None
    # States works anonymously; attach auth when available (better rate limits).
    auth, _ = _auth_header()
    payload, err = http_get(
        STATES_URL,
        params={"lamin": lamin, "lomin": lomin, "lamax": lamax, "lomax": lomax},
        headers=auth,
    )
    if payload is None:
        stale = cache_get_stale(key)
        if stale is not None:
            value, age = stale
            logger.warning(
                "OpenSky states fetch failed (%s); serving last-known-good count "
                "%ss old for bbox %s", err, int(age), key[1:],
            )
            return value, None
        return None, err
    states = payload.get("states") or []
    count = len(states)
    cache_set(key, count)
    return count, None


def _flights(url: str, icao: str, begin: int, end: int) -> Tuple[Optional[List[dict]], Optional[str]]:
    key = (url, icao, begin, end)
    cached = cache_get(key, FLIGHTS_TTL)
    if cached is not None:
        return cached, None
    # Flight endpoints require OAuth2 since OpenSky deprecated anonymous access.
    auth, auth_err = _auth_header()
    if auth is None:
        return None, auth_err
    payload, err = http_get(
        url, params={"airport": icao, "begin": begin, "end": end}, headers=auth
    )
    if payload is None:
        # The cache key pins the exact (url, icao, begin, end) historical window,
        # so a stale hit is the SAME correct answer -- safe last-known-good.
        stale = cache_get_stale(key)
        if stale is not None:
            value, age = stale
            logger.warning(
                "OpenSky flights fetch failed (%s); serving cached window "
                "%ss old for %s [%s, %s]", err, int(age), icao, begin, end,
            )
            return value, None
        return None, err
    # OpenSky returns a list (possibly empty). Defensive: ensure list.
    flights = payload if isinstance(payload, list) else []
    cache_set(key, flights)
    return flights, None


def departures(icao: str, begin: int, end: int):
    """List of departure flights from `icao` in [begin, end] unix seconds."""
    return _flights(DEPARTURE_URL, icao, begin, end)


def arrivals(icao: str, begin: int, end: int):
    """List of arrival flights into `icao` in [begin, end] unix seconds."""
    return _flights(ARRIVAL_URL, icao, begin, end)
