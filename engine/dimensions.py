"""Per-dimension deterministic scoring.

Pure functions only. Given a raw value and the dimension's config, produce a
0-100 subscore via piecewise-linear interpolation plus a human-readable band.
No LLM, no randomness, no I/O.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple


def piecewise_linear(value: float, points: List[List[float]]) -> float:
    """Interpolate `value` over ascending [x, y] control points.

    Values left of the first point clamp to its y; right of the last clamp too.
    """
    if not points:
        raise ValueError("points must be non-empty")
    # clamp ends
    if value <= points[0][0]:
        return float(points[0][1])
    if value >= points[-1][0]:
        return float(points[-1][1])
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= value <= x1:
            if x1 == x0:
                return float(y1)
            frac = (value - x0) / (x1 - x0)
            return float(y0 + frac * (y1 - y0))
    return float(points[-1][1])  # unreachable, defensive


def band_for(subscore: float, bands: Dict[str, float]) -> str:
    """Map a subscore to the highest band whose cutoff it meets.

    `bands` is e.g. {weak: 25, moderate: 60, strong: 90} -> cutoffs are the
    minimum subscore to *reach* that band. Below the lowest cutoff -> "very weak".
    """
    ordered: List[Tuple[str, float]] = sorted(bands.items(), key=lambda kv: kv[1])
    label = "very weak"
    for name, cutoff in ordered:
        if subscore >= cutoff:
            label = name
    return label


def score_dimension(
    name: str,
    raw_value: Optional[float],
    available: bool,
    dim_config: Dict,
) -> Tuple[Optional[float], Optional[str]]:
    """Return (subscore, band) for one dimension, or (None, None) if unavailable."""
    if not available or raw_value is None:
        return None, None
    subscore = piecewise_linear(raw_value, dim_config["points"])
    subscore = round(subscore, 2)
    band = band_for(subscore, dim_config.get("bands", {}))
    return subscore, band
