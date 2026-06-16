"""Demand forecast & demand-vs-capacity gap.

The cleanest source for *unmet demand* is the FAA Terminal Area Forecast (TAF):
multi-year enplanement & operations forecasts per airport. The TAF is published
as bulk downloads / a reporting portal -- there is no low-latency REST API, so it
is NOT queried at runtime.

Per design.md §5, TAF data is ingested offline into immutable, versioned
snapshots (``ingestion/taf_ingest.py``) and read here through a pinned,
read-only snapshot loader (``data_tools/taf_snapshot.py``). When no snapshot is
pinned or the airport is absent from it, this returns a data gap rather than
inventing a number -- the engine then leans on remaining signals or returns
"Insufficient Data".
"""
from __future__ import annotations

from typing import Dict

from models.schemas import Metric

from . import taf_snapshot

TAF_SRC = "FAA Terminal Area Forecast (offline snapshot)"


def demand_capacity_gap(meta: dict, derivation: Dict, ops_metric) -> Metric:
    """(forecast demand - capacity) / capacity. Positive => unmet demand.

    The gap is precomputed at ingestion time and frozen in the pinned TAF
    snapshot (forecast operations vs. capacity benchmark). At runtime we only
    read it back -- no FAA endpoint is called. If no snapshot is pinned/available
    or the airport isn't in it, we report the gap explicitly as missing. (We
    intentionally never substitute current ops for forecast demand -- that would
    silently turn a forecast into a nowcast and mislead the investment thesis.)
    """
    row = taf_snapshot.lookup(meta.get("iata"), meta.get("icao"))
    if row is not None and row.get("demand_capacity_gap") is not None:
        period = row.get("snapshot_period")
        year = row.get("forecast_year")
        return Metric.ok(
            float(row["demand_capacity_gap"]),
            f"FAA TAF snapshot {period}",
            f"TAF forecast year {year}" if year else f"TAF snapshot {period}",
            unit="fraction",
            note=(
                "(forecast ops - capacity)/capacity from pinned FAA TAF snapshot "
                f"{period}; offline-ingested, not a live feed"
            ),
        )
    return Metric.missing(
        TAF_SRC,
        "forecast demand needs an FAA TAF snapshot (none pinned/available for this airport)",
    )
