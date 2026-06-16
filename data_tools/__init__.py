"""Public surface of the data tool layer.

`build_airport_metrics()` is the single entry point the agent uses: it resolves
an airport, fans out to the live sources, and returns a normalized
`AirportMetrics` snapshot ready for the deterministic engine. It NEVER raises --
unreachable sources become unavailable Metrics (data gaps).
"""
from __future__ import annotations

from typing import List, Optional

from engine.decision_engine import load_config
from models.schemas import AirportMetrics

from . import airport_metadata, forecast, performance, taf_snapshot, traffic
from .airport_metadata import list_region_airports, resolve_airport


def build_airport_metrics(query: str) -> Optional[AirportMetrics]:
    """Resolve `query` (IATA/ICAO/name) and assemble a live metrics snapshot.

    Returns None only if the airport itself cannot be resolved (e.g. metadata
    source down or unknown code). Individual metric failures are captured as
    unavailable Metrics inside the returned object.
    """
    meta = resolve_airport(query)
    if meta is None:
        return None

    derivation = load_config()["derivation"]

    # Fetch flight ops once and reuse for congestion (avoids duplicate API calls).
    ops = traffic.daily_flight_ops(meta, derivation)

    metrics = AirportMetrics(
        iata=meta.get("iata") or query.upper(),
        icao=meta.get("icao"),
        name=meta.get("name"),
        municipality=meta.get("municipality"),
        state=meta.get("state"),
        region=meta.get("region"),
        latitude=meta.get("latitude"),
        longitude=meta.get("longitude"),
        runway_count=meta.get("runway_count"),
        daily_capacity_ops=performance.estimated_daily_capacity(meta, derivation),
        daily_flight_ops=ops,
        live_aircraft_in_area=performance.instantaneous_congestion(meta, derivation),
        passenger_growth=traffic.flight_ops_growth_yoy(meta, derivation),
        flight_congestion=performance.flight_congestion(meta, derivation, ops),
        delay_rate=performance.delay_rate(meta, derivation),
        long_haul_share=traffic.long_haul_share(meta, derivation),
        capacity_utilization=performance.capacity_utilization(meta, derivation),
        demand_capacity_gap=forecast.demand_capacity_gap(meta, derivation, ops),
    )
    return metrics


__all__ = [
    "build_airport_metrics",
    "resolve_airport",
    "list_region_airports",
    "airport_metadata",
    "traffic",
    "performance",
    "forecast",
    "taf_snapshot",
]
