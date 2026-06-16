"""Hard business rules: gates and classification.

This module encodes the firm's investment policy as deterministic code. The LLM
cannot reach any of it. Gates can CAP a category (lower it) or PROMOTE it
(raise it to a floor), and always evaluate against measured data only -- a gate
whose required dimensions are missing is skipped and recorded as such.
"""
from __future__ import annotations

from typing import Dict, List, Optional

# Category ordering for cap/promote comparisons (worst -> best).
CATEGORY_ORDER = ["Low Priority", "Monitor", "Consider", "Invest"]
INSUFFICIENT = "Insufficient Data"


def classify(composite: float, cutoffs: Dict[str, float]) -> str:
    if composite >= cutoffs["invest"]:
        return "Invest"
    if composite >= cutoffs["consider"]:
        return "Consider"
    if composite >= cutoffs["monitor"]:
        return "Monitor"
    return "Low Priority"


def _rank(category: str) -> int:
    return CATEGORY_ORDER.index(category)


def _cap(category: str, ceiling: str) -> str:
    return category if _rank(category) <= _rank(ceiling) else ceiling


def _promote(category: str, floor: str) -> str:
    return category if _rank(category) >= _rank(floor) else floor


def _condition_met(
    when: Dict,
    raw: Dict[str, Optional[float]],
    subscores: Dict[str, Optional[float]],
) -> bool:
    """Evaluate a gate's `when` block. All conditions must hold (AND).

    Supported suffixes on keys:
      *_lt / *_lte / *_gt / *_gte against raw values, and the same with
      `_subscore_` infix against subscores.
    """
    for key, threshold in when.items():
        if "_subscore_" in key:
            dim, _, op = key.partition("_subscore_")
            current = subscores.get(dim)
        else:
            # split trailing operator
            for op_suffix in ("_lte", "_gte", "_lt", "_gt"):
                if key.endswith(op_suffix):
                    dim = key[: -len(op_suffix)]
                    op = op_suffix.lstrip("_")
                    break
            else:
                raise ValueError(f"Unrecognized gate condition key: {key}")
            current = raw.get(dim)

        if current is None:
            return False  # cannot satisfy a condition on missing data

        if op == "lt" and not (current < threshold):
            return False
        if op == "lte" and not (current <= threshold):
            return False
        if op == "gt" and not (current > threshold):
            return False
        if op == "gte" and not (current >= threshold):
            return False
    return True


def apply_gates(
    category: str,
    gates_config: Dict,
    available: Dict[str, bool],
    raw: Dict[str, Optional[float]],
    subscores: Dict[str, Optional[float]],
) -> tuple[str, List[str]]:
    """Apply all gates in config order. Returns (new_category, fired_descriptions)."""
    fired: List[str] = []
    for gate_name, gate in gates_config.items():
        requires = gate.get("requires", [])
        if not all(available.get(dim, False) for dim in requires):
            continue  # skip gates we lack data to evaluate
        if not _condition_met(gate.get("when", {}), raw, subscores):
            continue
        action = gate["action"]
        if action == "cap":
            ceiling = gate["cap_at"]
            before = category
            category = _cap(category, ceiling)
            if category != before:
                fired.append(f"{gate_name}: capped to '{ceiling}'")
        elif action == "promote":
            floor = gate["promote_to"]
            before = category
            category = _promote(category, floor)
            if category != before:
                fired.append(f"{gate_name}: promoted to '{floor}'")
    return category, fired
