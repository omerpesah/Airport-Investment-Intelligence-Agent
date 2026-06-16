"""Typed data contracts shared across the data tools, engine, and agent.

These models are the *only* way numbers flow through the system. The LLM never
constructs them and never mutates them; it only receives serialized copies to
narrate. Keeping everything in one place makes the data/judgment boundary auditable.
"""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class Metric(BaseModel):
    """A single measured quantity plus its provenance.

    `available=False` means the source could not be reached or does not expose a
    live API. We deliberately never invent a value in that case -- the engine
    treats it as a data gap rather than guessing.
    """

    value: Optional[float] = None
    available: bool = False
    source: Optional[str] = None
    as_of: Optional[str] = None  # ISO timestamp or window description
    unit: Optional[str] = None
    note: Optional[str] = None

    @classmethod
    def missing(cls, source: str, note: str) -> "Metric":
        return cls(available=False, source=source, note=note)

    @classmethod
    def ok(
        cls,
        value: float,
        source: str,
        as_of: str,
        unit: str = "",
        note: Optional[str] = None,
    ) -> "Metric":
        return cls(
            value=value,
            available=True,
            source=source,
            as_of=as_of,
            unit=unit,
            note=note,
        )


class AirportMetrics(BaseModel):
    """Normalized operational snapshot for one airport.

    Every decision dimension maps to one field here. Fields are `Metric`s so the
    engine can tell "measured 0" apart from "no data".
    """

    iata: str
    icao: Optional[str] = None
    name: Optional[str] = None
    municipality: Optional[str] = None
    state: Optional[str] = None
    region: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    runway_count: Optional[int] = None
    daily_capacity_ops: Optional[float] = None

    # --- decision dimensions -------------------------------------------------
    passenger_growth: Metric = Field(default_factory=lambda: Metric())
    flight_congestion: Metric = Field(default_factory=lambda: Metric())
    delay_rate: Metric = Field(default_factory=lambda: Metric())
    long_haul_share: Metric = Field(default_factory=lambda: Metric())
    capacity_utilization: Metric = Field(default_factory=lambda: Metric())
    demand_capacity_gap: Metric = Field(default_factory=lambda: Metric())

    # --- supporting context (not scored directly) ----------------------------
    daily_flight_ops: Metric = Field(default_factory=lambda: Metric())
    live_aircraft_in_area: Metric = Field(default_factory=lambda: Metric())

    def dimension(self, name: str) -> Metric:
        return getattr(self, name)


class DimensionScore(BaseModel):
    """Deterministic result of scoring one dimension."""

    name: str
    available: bool
    raw_value: Optional[float] = None
    unit: Optional[str] = None
    subscore: Optional[float] = None  # 0-100
    band: Optional[str] = None
    weight: float = 0.0
    contribution: Optional[float] = None  # weight-normalized * subscore
    reason: str = ""
    source: Optional[str] = None


class DecisionResult(BaseModel):
    """Full auditable output of the deterministic engine.

    The LLM explanation layer receives exactly this object (serialized) and is
    forbidden from altering `category` or `composite_score`.
    """

    iata: str
    name: Optional[str] = None
    category: str  # Invest | Consider | Monitor | Low Priority | Insufficient Data
    composite_score: Optional[float] = None
    coverage: float = 0.0  # share of decision weight backed by real data (0-1); NOT a statistical confidence
    dimensions: List[DimensionScore] = Field(default_factory=list)
    gates_fired: List[str] = Field(default_factory=list)
    reasons: List[str] = Field(default_factory=list)
    assumptions: List[str] = Field(default_factory=list)
    data_gaps: List[str] = Field(default_factory=list)
    as_of: Optional[str] = None
