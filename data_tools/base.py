"""Shared plumbing for the data tools: HTTP with retry, a TTL cache, geo math,
and US region definitions.

Design note: all sources are called LIVE at runtime (per project decision).
Responses are cached in-process with a TTL to stay within free-tier rate limits
and keep follow-up questions fast. Network failures NEVER raise out of the tool
layer -- callers get `None`/`Metric.missing(...)` and the engine records a data
gap. This is the "degrade gracefully, never fabricate" contract.

Reliability contract for the HTTP helpers:
  * Retry only transient failures (timeouts, connection errors, HTTP 429/5xx).
  * Fail fast -- never retry -- on non-transient failures (4xx client errors,
    TLS verification errors, malformed bodies): retrying cannot change them.
  * Honor a server-provided ``Retry-After`` header on 429; otherwise back off
    linearly with jitter to avoid synchronized retry storms.
  * Every failure is logged (error type, source URL, input params, attempt) via
    the ``aia.http`` logger. Secrets (POST bodies) are never logged.
"""
from __future__ import annotations

import logging
import math
import os
import random
import time
import warnings
from typing import Any, Dict, Optional, Tuple

import requests

DEFAULT_TIMEOUT = 20
USER_AGENT = "AirportInvestmentAgent/1.0 (research; contact omerp@hms.co.il)"

logger = logging.getLogger("aia.http")

# HTTP statuses worth retrying. Everything else 4xx is a client error we fail
# fast on -- retrying a 400/401/403/404 just wastes time and rate limit.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def _tls_verify():
    """Resolve TLS verification for corporate networks.

    Order of precedence:
      * AIA_CA_BUNDLE  -> path to a corporate root CA bundle (recommended on
        networks that do TLS interception).
      * AIA_INSECURE_TLS=1 -> disable verification (escape hatch only; warns).
      * otherwise default certificate verification.
    requests also natively honors REQUESTS_CA_BUNDLE if set.
    """
    ca = os.getenv("AIA_CA_BUNDLE")
    if ca:
        return ca
    if os.getenv("AIA_INSECURE_TLS") == "1":
        warnings.filterwarnings("ignore", message="Unverified HTTPS request")
        return False
    return True

# ----------------------------------------------------------------------------
# Simple in-process TTL cache (keyed by an arbitrary hashable key).
#
# Expired entries are kept (NOT evicted) so they remain available as a
# last-known-good fallback via cache_get_stale() when a live fetch fails. This
# is the in-process half of the "degrade gracefully" contract; disk_cache_*
# below is the cross-restart half.
# ----------------------------------------------------------------------------
_CACHE: Dict[Any, Tuple[float, Any]] = {}


def cache_get(key: Any, ttl_seconds: float) -> Optional[Any]:
    """Return the cached value if present and within ``ttl_seconds``, else None."""
    hit = _CACHE.get(key)
    if hit is None:
        return None
    stored_at, value = hit
    if time.time() - stored_at > ttl_seconds:
        return None  # stale for freshness purposes, but retained for fallback
    return value


def cache_get_stale(key: Any) -> Optional[Tuple[Any, float]]:
    """Last-known-good fallback: return (value, age_seconds) ignoring TTL, or None.

    Callers use this only when a live fetch fails, to serve the last value that
    was successfully cached rather than dropping to a hard data gap.
    """
    hit = _CACHE.get(key)
    if hit is None:
        return None
    stored_at, value = hit
    return value, max(0.0, time.time() - stored_at)


def cache_set(key: Any, value: Any) -> None:
    _CACHE[key] = (time.time(), value)


def clear_cache() -> None:
    _CACHE.clear()


# ----------------------------------------------------------------------------
# On-disk last-known-good cache (survives process restarts). Used for the static
# OurAirports CSVs: a fresh process with a cold in-process cache can still resolve
# airports from the last good copy if the live source is unreachable.
# ----------------------------------------------------------------------------
_DISK_CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "cache"
)


def disk_cache_path(name: str) -> str:
    return os.path.join(_DISK_CACHE_DIR, name)


def disk_cache_write(name: str, text: str) -> None:
    """Persist text to the on-disk cache; best-effort (never raises to callers)."""
    try:
        os.makedirs(_DISK_CACHE_DIR, exist_ok=True)
        with open(disk_cache_path(name), "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError as exc:
        logger.warning("could not write disk cache %s: %s", name, exc)


def disk_cache_read(name: str) -> Optional[Tuple[str, float]]:
    """Return (text, age_seconds) for the on-disk copy, or None if absent."""
    path = disk_cache_path(name)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        return text, max(0.0, time.time() - os.path.getmtime(path))
    except OSError:
        return None


# ----------------------------------------------------------------------------
# HTTP helpers. Return None on any failure (logged via the returned reason).
# ----------------------------------------------------------------------------
class FetchError(Exception):
    pass


def _parse_retry_after(resp) -> Optional[float]:
    """Seconds to wait from a 429/503 ``Retry-After`` header, if it's numeric.

    The header may also be an HTTP-date; we don't parse that form and fall back
    to normal backoff (returning None).
    """
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _retry_sleep(attempt: int, base: float, retry_after: Optional[float]) -> None:
    """Sleep before the next attempt: honor Retry-After, else jittered backoff."""
    if retry_after is not None:
        time.sleep(min(retry_after, 60.0))  # cap so a hostile header can't hang us
        return
    # Linear backoff with jitter to avoid synchronized retry storms.
    time.sleep(base * (attempt + 1) + random.uniform(0.0, base))


def http_get(
    url: str,
    params: Optional[Dict] = None,
    *,
    headers: Optional[Dict] = None,
    retries: int = 2,
    timeout: int = DEFAULT_TIMEOUT,
    expect: str = "json",
) -> Tuple[Optional[Any], Optional[str]]:
    """GET with retry/backoff and explicit no-retry rules. Returns (payload, error).

    Retries transient failures (timeout, connection error, HTTP 429/5xx) up to
    ``retries`` times with jittered backoff (honoring ``Retry-After`` on 429).
    Fails fast -- no retry -- on 4xx client errors, TLS verification errors, and
    malformed bodies. On success error is None; on failure payload is None and
    error is a short human string suitable for a data-gap note. Never raises.
    """
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    verify = _tls_verify()
    last_err = "unknown error"
    for attempt in range(retries + 1):
        retry_after: Optional[float] = None
        try:
            resp = requests.get(
                url, params=params, headers=req_headers, timeout=timeout, verify=verify
            )
            status = resp.status_code
            if status < 400:
                try:
                    return (resp.json() if expect == "json" else resp.text), None
                except ValueError:
                    last_err = "invalid JSON in response"
                    logger.warning(
                        "http_get non-retryable (%s) url=%s params=%s",
                        last_err, url, params,
                    )
                    return None, last_err  # a bad body won't fix on retry
            if status == 429:
                last_err = "rate limited (HTTP 429)"
                retry_after = _parse_retry_after(resp)
            else:
                last_err = f"HTTP {status}"
            if status not in RETRYABLE_STATUS:
                # 4xx client error -> fail fast.
                logger.warning(
                    "http_get non-retryable (%s) url=%s params=%s",
                    last_err, url, params,
                )
                return None, last_err
        except requests.exceptions.SSLError:
            last_err = (
                "TLS certificate verification failed (corporate interception?). "
                "Set AIA_CA_BUNDLE to your root CA, or AIA_INSECURE_TLS=1 to bypass."
            )
            logger.warning("http_get non-retryable (TLS error) url=%s", url)
            return None, last_err  # cert config won't change between attempts
        except requests.exceptions.Timeout:
            last_err = f"timeout after {timeout}s"
        except requests.exceptions.RequestException as exc:
            last_err = f"network error: {type(exc).__name__}"

        # Reached only on a retryable failure (429/5xx, timeout, connection).
        if attempt < retries:
            logger.warning(
                "http_get retry %d/%d (%s) url=%s params=%s",
                attempt + 1, retries, last_err, url, params,
            )
            _retry_sleep(attempt, 1.5, retry_after)
        else:
            logger.warning(
                "http_get failed after %d attempts (%s) url=%s params=%s",
                retries + 1, last_err, url, params,
            )
    return None, last_err


def http_post_form(
    url: str, data: Dict, *, timeout: int = DEFAULT_TIMEOUT, retries: int = 2
) -> Tuple[Optional[Any], Optional[str]]:
    """POST form-encoded data, expecting JSON back (used for OAuth2 tokens).

    Same retry/no-retry policy as ``http_get``. The form body is NEVER logged --
    it carries the OAuth2 client secret.
    """
    last_err = "unknown error"
    for attempt in range(retries + 1):
        retry_after: Optional[float] = None
        try:
            resp = requests.post(
                url,
                data=data,
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
                verify=_tls_verify(),
            )
            status = resp.status_code
            if status < 400:
                try:
                    return resp.json(), None
                except ValueError:
                    last_err = "invalid JSON in token response"
                    logger.warning("http_post_form non-retryable (%s) url=%s", last_err, url)
                    return None, last_err
            if status == 429:
                last_err = "rate limited (HTTP 429)"
                retry_after = _parse_retry_after(resp)
            else:
                last_err = f"HTTP {status}"
            if status not in RETRYABLE_STATUS:
                logger.warning("http_post_form non-retryable (%s) url=%s", last_err, url)
                return None, last_err
        except requests.exceptions.SSLError:
            last_err = "TLS verification failed (set AIA_CA_BUNDLE / AIA_INSECURE_TLS=1)"
            logger.warning("http_post_form non-retryable (TLS error) url=%s", url)
            return None, last_err
        except requests.exceptions.Timeout:
            last_err = f"timeout after {timeout}s"
        except requests.exceptions.RequestException as exc:
            last_err = f"network error: {type(exc).__name__}"

        if attempt < retries:
            logger.warning(
                "http_post_form retry %d/%d (%s) url=%s",
                attempt + 1, retries, last_err, url,
            )
            _retry_sleep(attempt, 1.5, retry_after)
        else:
            logger.warning(
                "http_post_form failed after %d attempts (%s) url=%s",
                retries + 1, last_err, url,
            )
    return None, last_err


# ----------------------------------------------------------------------------
# Geography
# ----------------------------------------------------------------------------
def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlam / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def bbox_around(lat: float, lon: float, radius_km: float) -> Tuple[float, float, float, float]:
    """Return (lamin, lomin, lamax, lomax) for a square-ish bbox."""
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.01))
    return (lat - dlat, lon - dlon, lat + dlat, lon + dlon)


# ----------------------------------------------------------------------------
# US regions (state -> region). Used for "airports in New England" style queries.
# ----------------------------------------------------------------------------
REGIONS: Dict[str, list] = {
    "New England": ["ME", "NH", "VT", "MA", "RI", "CT"],
    "Mid-Atlantic": ["NY", "NJ", "PA", "DE", "MD", "DC"],
    "Southeast": ["VA", "WV", "NC", "SC", "GA", "FL", "AL", "MS", "TN", "KY"],
    "Midwest": ["OH", "MI", "IN", "IL", "WI", "MN", "IA", "MO", "ND", "SD", "NE", "KS"],
    "Southwest": ["TX", "OK", "NM", "AZ"],
    "Mountain West": ["CO", "UT", "NV", "ID", "MT", "WY"],
    "West Coast": ["CA", "OR", "WA"],
    "Pacific": ["AK", "HI"],
}

# Reverse lookup: state -> region name
STATE_TO_REGION: Dict[str, str] = {
    st: region for region, states in REGIONS.items() for st in states
}


def region_for_state(state_code: Optional[str]) -> Optional[str]:
    if not state_code:
        return None
    return STATE_TO_REGION.get(state_code.upper())


def states_in_region(region_name: str) -> Optional[list]:
    """Case-insensitive region lookup."""
    for region, states in REGIONS.items():
        if region.lower() == region_name.strip().lower():
            return states
    return None
