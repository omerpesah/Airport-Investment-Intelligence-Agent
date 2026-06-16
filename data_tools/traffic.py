"""Traffic-derived metrics: flight volume, long-haul share, and YoY growth.

These are computed deterministically from OpenSky flight lists + OurAirports
coordinates. NOTE the honest limits:
  * OpenSky has no passenger or seat data, so true *passenger* growth and load
    factor are not live-available -- see forecast.py / performance.py for how
    those become data gaps.
  * We use flight-operations growth as a live proxy for demand growth, clearly
    labelled as such so the engine/LLM can disclose the substitution.
"""
from __future__ import annotations

from typing import Dict, Optional

from models.schemas import Metric

from . import airport_metadata, live_ops
from .base import haversine_km

SRC = "OpenSky Network (live)"


def _coords_for_icao(icao: str) -> Optional[tuple]:
    """Look up (lat, lon) for an arbitrary ICAO from cached OurAirports data."""
    data = airport_metadata._load_airports()  # noqa: SLF001 (intentional reuse)
    if data is None:
        return None
    rec = data["by_icao"].get((icao or "").upper())
    if rec and rec.get("latitude") is not None and rec.get("longitude") is not None:
        return rec["latitude"], rec["longitude"]
    return None


def daily_flight_ops(meta: dict, derivation: Dict) -> Metric:
    """Average daily flight operations (arrivals + departures) over the window."""
    icao = meta.get("icao")
    if not icao:
        return Metric.missing(SRC, "no ICAO code for airport")
    days = derivation["flight_window_days"]
    begin, end = live_ops.aligned_window(days)

    deps, e1 = live_ops.departures(icao, begin, end)
    arrs, e2 = live_ops.arrivals(icao, begin, end)
    if deps is None and arrs is None:
        return Metric.missing(SRC, f"flights fetch failed ({e1 or e2})")
    total = len(deps or []) + len(arrs or [])
    per_day = total / days
    window = f"last {days}d ending {end}"
    return Metric.ok(per_day, SRC, window, unit="ops/day",
                     note=f"{total} movements over {days}d window")


def long_haul_share(meta: dict, derivation: Dict) -> Metric:
    """Fraction of departures whose destination is long-haul or international.

    Long-haul := great-circle distance >= configured threshold, OR destination
    in a different country (inferred via ICAO prefix differing from origin's 'K').
    """
    icao = meta.get("icao")
    lat, lon = meta.get("latitude"), meta.get("longitude")
    if not icao or lat is None or lon is None:
        return Metric.missing(SRC, "missing ICAO/coordinates")
    days = derivation["flight_window_days"]
    threshold = derivation["long_haul_distance_km"]
    begin, end = live_ops.aligned_window(days)

    deps, err = live_ops.departures(icao, begin, end)
    if deps is None:
        return Metric.missing(SRC, f"departures fetch failed ({err})")
    if not deps:
        return Metric.missing(SRC, "no departures in window (insufficient sample)")

    classified = 0
    long_haul = 0
    for f in deps:
        dest = (f.get("estArrivalAirport") or "").upper()
        if not dest:
            continue  # OpenSky couldn't resolve destination
        classified += 1
        # International heuristic: US ICAO idents start with 'K' (CONUS) / 'P' (AK/HI/Pacific).
        is_intl = not (dest.startswith("K") or dest.startswith("P"))
        coords = _coords_for_icao(dest)
        is_far = False
        if coords:
            is_far = haversine_km(lat, lon, coords[0], coords[1]) >= threshold
        if is_intl or is_far:
            long_haul += 1

    if classified == 0:
        return Metric.missing(SRC, "no departures had resolvable destinations")
    share = long_haul / classified
    window = f"last {days}d ending {end}"
    return Metric.ok(share, SRC, window, unit="fraction",
                     note=f"{long_haul}/{classified} departures long-haul/intl")


def flight_ops_growth_yoy(meta: dict, derivation: Dict) -> Metric:
    """Year-over-year change in flight operations (live proxy for demand growth).

    Compares an equal-length window now vs ~365 days ago. Returns a data gap if
    either window can't be fetched (OpenSky historical retention/limits vary).
    """
    icao = meta.get("icao")
    if not icao:
        return Metric.missing(SRC, "no ICAO code for airport")
    days = derivation["growth_window_days"]
    begin, end = live_ops.aligned_window(days)
    # Same aligned window shifted back ~1 year for the YoY comparison.
    begin_prev, end_prev = live_ops.aligned_window(days, end=end - 365 * live_ops.DAY)

    deps_now, e1 = live_ops.departures(icao, begin, end)
    deps_prev, e2 = live_ops.departures(icao, begin_prev, end_prev)
    if deps_now is None or deps_prev is None:
        return Metric.missing(
            SRC, f"YoY window fetch failed ({e1 or e2}); proxy unavailable"
        )
    n_now, n_prev = len(deps_now), len(deps_prev)
    if n_prev == 0:
        return Metric.missing(SRC, "no prior-year departures to compare")
    growth = (n_now - n_prev) / n_prev
    return Metric.ok(
        growth, SRC, f"{days}d windows, YoY", unit="YoY fraction",
        note=f"{n_now} vs {n_prev} departures (flight-ops proxy for demand growth)",
    )
