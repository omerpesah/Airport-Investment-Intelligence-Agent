"""Congestion, capacity utilization, and delay metrics.

  * flight_congestion: daily ops / estimated daily capacity. Derivable live
    from OpenSky ops + an OurAirports runway-count capacity proxy.
  * capacity_utilization: seat/gate load factor -> requires BTS T-100 seat data,
    which has NO live REST API. Returned as a data gap (honest limitation).
  * delay_rate: fraction of flights delayed >15 min -> requires scheduled times
    (BTS On-Time), also no live API. Returned as a data gap.

We compute capacity here so both this module and the engine share one definition.
"""
from __future__ import annotations

from typing import Dict, Optional

from models.schemas import Metric

from . import live_ops, traffic
from .base import cache_get, cache_set

CONGEST_SRC = "OpenSky + OurAirports (derived)"
BTS_SRC = "BTS T-100 / On-Time (no live API)"


def estimated_daily_capacity(meta: dict, derivation: Dict) -> Optional[float]:
    """Coarse declared-capacity proxy from runway count.

    capacity/day = runways * ops_per_runway_per_hour * operating_hours_per_day.
    This is a documented assumption, NOT an FAA capacity benchmark.
    """
    runways = meta.get("runway_count")
    if not runways:
        return None
    return (
        runways
        * derivation["ops_per_runway_per_hour"]
        * derivation["operating_hours_per_day"]
    )


def flight_congestion(meta: dict, derivation: Dict, ops_metric: Metric) -> Metric:
    """daily ops / estimated daily capacity. Reuses an already-fetched ops Metric."""
    capacity = estimated_daily_capacity(meta, derivation)
    if capacity is None:
        return Metric.missing(CONGEST_SRC, "no runway data for capacity estimate")
    if not ops_metric.available or ops_metric.value is None:
        return Metric.missing(CONGEST_SRC, f"flight ops unavailable ({ops_metric.note})")
    ratio = ops_metric.value / capacity
    return Metric.ok(
        ratio, CONGEST_SRC, ops_metric.as_of, unit="ops/capacity",
        note=f"{ops_metric.value:.0f} ops/day vs ~{capacity:.0f} capacity/day",
    )


def instantaneous_congestion(meta: dict, derivation: Dict) -> Metric:
    """Live aircraft-in-area snapshot. Supporting context, not a scored dimension."""
    lat, lon = meta.get("latitude"), meta.get("longitude")
    if lat is None or lon is None:
        return Metric.missing("OpenSky (live)", "missing coordinates")
    count, err = live_ops.states_in_bbox(lat, lon, derivation["congestion_bbox_radius_km"])
    if count is None:
        return Metric.missing("OpenSky (live)", f"states fetch failed ({err})")
    return Metric.ok(float(count), "OpenSky (live)", f"snapshot @ {live_ops.now_unix()}",
                     unit="aircraft in area")


def capacity_utilization(meta: dict, derivation: Dict) -> Metric:
    """Seat load factor / gate utilization -- no live public API.

    BTS T-100 carries seats vs passengers but is a bulk dataset, not a live REST
    endpoint. We attempt nothing fake here and report the gap.
    """
    return Metric.missing(
        BTS_SRC,
        "load factor needs BTS T-100 seat data (bulk only, no live API)",
    )


def delay_rate(meta: dict, derivation: Dict) -> Metric:
    """Fraction of flights delayed >15 min -- no live public API.

    Requires scheduled-vs-actual times (BTS On-Time Performance, bulk only).
    OpenSky carries actual movement times but no schedule, so delay can't be
    derived live.
    """
    return Metric.missing(
        BTS_SRC,
        "delay rate needs BTS On-Time scheduled times (bulk only, no live API)",
    )
