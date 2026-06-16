"""Airport metadata via OurAirports (live CSV fetch).

OurAirports publishes free, public CSVs of every airport plus runways. We fetch
them at runtime and cache for the session. This provides:
  * IATA <-> ICAO <-> coordinates  (entity resolution for the LLM)
  * state / region                 (for "airports in New England" queries)
  * runway count                   (capacity proxy used by performance.py)

Source: https://ourairports.com/data/  (public domain)
"""
from __future__ import annotations

import csv
import io
import logging
from typing import Dict, List, Optional

from .base import (
    cache_get,
    cache_set,
    disk_cache_read,
    disk_cache_write,
    http_get,
    region_for_state,
    states_in_region,
)

AIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
RUNWAYS_URL = "https://davidmegginson.github.io/ourairports-data/runways.csv"
CACHE_TTL = 24 * 3600  # metadata is static; cache for a day
AIRPORTS_DISK = "ourairports_airports.csv"
RUNWAYS_DISK = "ourairports_runways.csv"

logger = logging.getLogger("aia.data")


def _load_static_csv(url: str, disk_name: str, *, critical: bool) -> Optional[str]:
    """Fetch a static OurAirports CSV with an on-disk last-known-good fallback.

    On a successful fetch the body is persisted to the disk cache. If the live
    fetch fails, the last good on-disk copy is served instead (this data is
    static/public-domain, so a stale copy is correct, not fabricated). Returns
    CSV text, or None only when both the live source and the disk cache are
    unavailable.
    """
    text, err = http_get(url, expect="text")
    if text is not None:
        disk_cache_write(disk_name, text)
        return text

    fallback = disk_cache_read(disk_name)
    if fallback is not None:
        cached_text, age = fallback
        logger.warning(
            "OurAirports fetch failed (%s); serving on-disk last-known-good "
            "%s (%.0fh old). url=%s", err, disk_name, age / 3600, url,
        )
        return cached_text

    log = logger.error if critical else logger.warning
    log(
        "OurAirports fetch failed (%s) and no on-disk fallback for %s; "
        "%s. url=%s", err, disk_name,
        "entity resolution will fail until this recovers" if critical
        else "capacity proxies will be missing", url,
    )
    return None


def _load_airports() -> Optional[Dict[str, dict]]:
    """Return dict keyed by IATA code for US airports with an IATA code."""
    cached = cache_get("ourairports:airports", CACHE_TTL)
    if cached is not None:
        return cached

    text = _load_static_csv(AIRPORTS_URL, AIRPORTS_DISK, critical=True)
    if text is None:
        return None

    reader = csv.DictReader(io.StringIO(text))
    by_iata: Dict[str, dict] = {}
    by_icao: Dict[str, dict] = {}
    for row in reader:
        if row.get("iso_country") != "US":
            continue
        iata = (row.get("iata_code") or "").strip().upper()
        icao = (row.get("ident") or "").strip().upper()
        # iso_region looks like "US-CA"; take the state part.
        iso_region = (row.get("iso_region") or "")
        state = iso_region.split("-")[-1] if "-" in iso_region else None
        try:
            lat = float(row["latitude_deg"]) if row.get("latitude_deg") else None
            lon = float(row["longitude_deg"]) if row.get("longitude_deg") else None
        except ValueError:
            lat = lon = None
        record = {
            "iata": iata or None,
            "icao": icao or None,
            "name": row.get("name"),
            "municipality": row.get("municipality"),
            "state": state,
            "region": region_for_state(state),
            "latitude": lat,
            "longitude": lon,
            "type": row.get("type"),
        }
        if icao:
            by_icao[icao] = record
        if iata:
            by_iata[iata] = record

    payload = {"by_iata": by_iata, "by_icao": by_icao}
    cache_set("ourairports:airports", payload)
    return payload


def _load_runway_counts() -> Dict[str, int]:
    """Return {airport_ident(ICAO): runway_count}."""
    cached = cache_get("ourairports:runways", CACHE_TTL)
    if cached is not None:
        return cached
    text = _load_static_csv(RUNWAYS_URL, RUNWAYS_DISK, critical=False)
    counts: Dict[str, int] = {}
    if text is not None:
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            ident = (row.get("airport_ident") or "").strip().upper()
            if ident:
                counts[ident] = counts.get(ident, 0) + 1
    cache_set("ourairports:runways", counts)
    return counts


def resolve_airport(query: str) -> Optional[dict]:
    """Resolve an IATA/ICAO code or name fragment to a metadata record.

    Returns None if metadata can't be loaded or no match is found.
    """
    data = _load_airports()
    if data is None:
        return None
    q = query.strip().upper()

    # Exact IATA, then ICAO.
    if q in data["by_iata"]:
        return _augment(data["by_iata"][q])
    if q in data["by_icao"]:
        return _augment(data["by_icao"][q])

    # Name / municipality fragment fallback (first IATA-coded match).
    ql = query.strip().lower()
    for rec in data["by_iata"].values():
        hay = f"{rec.get('name','')} {rec.get('municipality','')}".lower()
        if ql in hay:
            return _augment(rec)
    return None


def _augment(record: dict) -> dict:
    """Attach runway count to a metadata record."""
    record = dict(record)
    runways = _load_runway_counts()
    icao = record.get("icao")
    record["runway_count"] = runways.get(icao) if icao else None
    return record


def list_region_airports(
    region_name: str, *, limit: int = 25, types: Optional[List[str]] = None
) -> List[dict]:
    """List candidate US airports in a named region.

    Filters to scheduled-service-capable airports by default (large/medium).
    """
    data = _load_airports()
    if data is None:
        return []
    states = states_in_region(region_name)
    if states is None:
        return []
    allowed_types = types or ["large_airport", "medium_airport"]
    out = []
    for rec in data["by_iata"].values():
        if rec.get("state") in states and rec.get("type") in allowed_types:
            out.append(_augment(rec))
    # Sort larger airports first for relevance.
    type_rank = {"large_airport": 0, "medium_airport": 1, "small_airport": 2}
    out.sort(key=lambda r: type_rank.get(r.get("type"), 9))
    return out[:limit]
