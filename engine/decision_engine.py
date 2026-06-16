"""Deterministic Investment Decision Engine.

Takes a normalized `AirportMetrics` snapshot and produces a fully auditable
`DecisionResult`: category, composite score, per-dimension subscores, which
gates fired, plain-fact reasons, assumptions, and data gaps.

NO LLM. NO network. NO randomness. Same input -> same output, always.
"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Dict, Optional

import yaml

from models.schemas import AirportMetrics, DecisionResult, DimensionScore

from .dimensions import score_dimension
from .rules import INSUFFICIENT, apply_gates, classify

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.yaml")

# Dimensions the engine scores, in display order.
DIMENSIONS = [
    "passenger_growth",
    "flight_congestion",
    "delay_rate",
    "long_haul_share",
    "capacity_utilization",
    "demand_capacity_gap",
]


@lru_cache(maxsize=4)
def load_config(path: str = CONFIG_PATH) -> Dict:
    with open(path, "r", encoding="utf-8") as fh:
        config = yaml.safe_load(fh)
    _validate_config(config)
    return config


def _validate_config(config: Dict) -> None:
    total = sum(config["weights"][d] for d in DIMENSIONS)
    if abs(total - 1.0) > 1e-6:
        raise ValueError(f"Dimension weights must sum to 1.0, got {total:.4f}")
    for dim in DIMENSIONS:
        if dim not in config["dimensions"]:
            raise ValueError(f"Missing dimension curve for '{dim}' in config")


def evaluate(metrics: AirportMetrics, config: Optional[Dict] = None) -> DecisionResult:
    """Run the full deterministic pipeline for one airport."""
    config = config or load_config()
    weights = config["weights"]

    dim_scores = []
    available_flags: Dict[str, bool] = {}
    raw_values: Dict[str, Optional[float]] = {}
    subscores: Dict[str, Optional[float]] = {}
    data_gaps = []

    for dim in DIMENSIONS:
        metric = metrics.dimension(dim)
        dim_cfg = config["dimensions"][dim]
        subscore, band = score_dimension(dim, metric.value, metric.available, dim_cfg)

        available_flags[dim] = metric.available
        raw_values[dim] = metric.value if metric.available else None
        subscores[dim] = subscore

        if not metric.available:
            data_gaps.append(
                f"{dim}: no live data ({metric.note or 'unavailable'}; "
                f"source: {metric.source or 'n/a'})"
            )
            reason = f"{dim}: unavailable -> excluded from score"
        else:
            reason = (
                f"{dim}={_fmt(metric.value)} {dim_cfg.get('unit','')} "
                f"-> subscore {subscore} ({band})"
            )

        dim_scores.append(
            DimensionScore(
                name=dim,
                available=metric.available,
                raw_value=metric.value if metric.available else None,
                unit=dim_cfg.get("unit"),
                subscore=subscore,
                band=band,
                weight=weights[dim],
                reason=reason,
                source=metric.source,
            )
        )

    # --- coverage = share of total weight backed by real data ----------------
    # This is data COVERAGE, not a statistical confidence: it says how much of
    # the decision weight had live data, not how trustworthy that data was.
    available_weight = sum(weights[d] for d in DIMENSIONS if available_flags[d])
    coverage = round(available_weight, 4)

    assumptions = _standing_assumptions(config)

    # --- data-sufficiency floor ----------------------------------------------
    floor = config["data_sufficiency"]["min_coverage_for_decision"]
    if available_weight < floor:
        return DecisionResult(
            iata=metrics.iata,
            name=metrics.name,
            category=INSUFFICIENT,
            composite_score=None,
            coverage=coverage,
            dimensions=dim_scores,
            gates_fired=[],
            reasons=[
                f"Only {coverage:.0%} of decision weight is backed by live data "
                f"(floor is {floor:.0%}); refusing to classify."
            ],
            assumptions=assumptions,
            data_gaps=data_gaps,
            as_of=_as_of(metrics),
        )

    # --- composite over AVAILABLE dimensions, weights renormalized -----------
    composite = 0.0
    for ds in dim_scores:
        if ds.available and ds.subscore is not None:
            norm_w = ds.weight / available_weight
            ds.contribution = round(norm_w * ds.subscore, 2)
            composite += norm_w * ds.subscore
    composite = round(composite, 2)

    # --- classify, then apply hard gates -------------------------------------
    category = classify(composite, config["classification"])
    category, gates_fired = apply_gates(
        category,
        config.get("gates", {}),
        available_flags,
        raw_values,
        subscores,
    )

    reasons = _build_reasons(composite, category, dim_scores, gates_fired)

    # Flag missing critical dimensions explicitly.
    critical = config["data_sufficiency"].get("critical", [])
    for dim in critical:
        if not available_flags[dim]:
            reasons.append(
                f"NOTE: critical dimension '{dim}' was unavailable; "
                f"category rests on remaining signals."
            )

    return DecisionResult(
        iata=metrics.iata,
        name=metrics.name,
        category=category,
        composite_score=composite,
        coverage=coverage,
        dimensions=dim_scores,
        gates_fired=gates_fired,
        reasons=reasons,
        assumptions=assumptions,
        data_gaps=data_gaps,
        as_of=_as_of(metrics),
    )


def _build_reasons(composite, category, dim_scores, gates_fired):
    reasons = [f"Composite score {composite}/100 -> base category '{_base(composite)}'."]
    contributing = [d for d in dim_scores if d.available]
    contributing.sort(key=lambda d: (d.contribution or 0), reverse=True)
    for d in contributing[:3]:
        reasons.append(
            f"Top driver: {d.name} ({d.band}, contributed {d.contribution} pts)."
        )
    for g in gates_fired:
        reasons.append(f"Gate fired: {g}.")
    if category != _base(composite) and not gates_fired:
        reasons.append("Category adjusted by data-sufficiency policy.")
    return reasons


def _base(composite):
    # Mirror of classify() purely for messaging; real classify uses config.
    cfg = load_config()["classification"]
    return classify(composite, cfg)


def _standing_assumptions(config):
    d = config["derivation"]
    return [
        f"'Long-haul' = great-circle distance >= {d['long_haul_distance_km']} km "
        f"(~{round(d['long_haul_distance_km']/1.609)} mi) or international.",
        f"Declared capacity estimated as runways x {d['ops_per_runway_per_hour']} ops/hr "
        f"x {d['operating_hours_per_day']} hrs/day (a coarse proxy, not an FAA benchmark).",
        f"Live flight metrics derived from a {d['flight_window_days']}-day OpenSky window; "
        f"short windows are noisier than annual BTS figures.",
        "Scoring weights, bands, and gates are firm policy set in engine/config.yaml, "
        "not derived from the data.",
    ]


def _as_of(metrics: AirportMetrics) -> Optional[str]:
    stamps = [
        metrics.dimension(d).as_of
        for d in DIMENSIONS
        if metrics.dimension(d).available and metrics.dimension(d).as_of
    ]
    return max(stamps) if stamps else None


def _fmt(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"{value:.4f}".rstrip("0").rstrip(".")
