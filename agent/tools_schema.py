"""Tool definitions exposed to the LLM, plus their deterministic implementations.

The LLM may ONLY call these tools to obtain numbers. It never computes metrics,
scores, or recommendations itself. Every tool returns plain JSON-serializable
data sourced from the data layer or the deterministic engine.
"""
from __future__ import annotations

import json
from typing import Dict, List

from data_tools import (
    build_airport_metrics,
    list_region_airports,
    resolve_airport,
)
from engine.decision_engine import evaluate

# ---------------------------------------------------------------------------
# Anthropic tool schema. Each entry has name/description/input_schema.
# ---------------------------------------------------------------------------
TOOLS = [
    {
        "name": "resolve_airport",
        "description": (
            "Resolve an airport from an IATA code (e.g. LAX), ICAO code "
            "(e.g. KLAX), or name fragment. Use this first when the user "
            "mentions an airport you need to identify. Returns metadata only."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "IATA/ICAO code or name"}
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_airport_metrics",
        "description": (
            "Fetch the live operational metrics snapshot for one airport "
            "(flight ops, congestion, long-haul share, growth proxy, and "
            "which metrics are unavailable). Use for factual questions like "
            "'what % of flights from ANC are long-haul' or to inspect raw data."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "airport": {"type": "string", "description": "IATA/ICAO/name"}
            },
            "required": ["airport"],
        },
    },
    {
        "name": "evaluate_airport",
        "description": (
            "Run the DETERMINISTIC investment decision engine on one airport "
            "and return its category (Invest/Consider/Monitor/Low Priority/"
            "Insufficient Data), composite score, per-dimension subscores, "
            "gates fired, reasons, assumptions, and data gaps. Use this for "
            "any candidacy/recommendation/scoring question. You MUST NOT "
            "invent or alter the category or scores -- only explain them."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "airport": {"type": "string", "description": "IATA/ICAO/name"}
            },
            "required": ["airport"],
        },
    },
    {
        "name": "compare_airports",
        "description": (
            "Run the deterministic engine on several airports and return "
            "their decision results side by side. Use for comparison or "
            "congestion-comparison questions (e.g. 'compare LAX and SNA')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "airports": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of IATA/ICAO codes or names",
                }
            },
            "required": ["airports"],
        },
    },
    {
        "name": "list_region_airports",
        "description": (
            "List candidate scheduled-service airports in a US region "
            "(e.g. 'New England'). Use this to discover airports before "
            "evaluating them for region-wide candidacy questions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "region": {
                    "type": "string",
                    "description": "Region name, e.g. 'New England', 'West Coast'",
                },
                "limit": {"type": "integer", "description": "Max airports (default 8)"},
            },
            "required": ["region"],
        },
    },
    {
        "name": "evaluate_region",
        "description": (
            "Discover airports in a US region AND run the deterministic "
            "engine on each, returning ranked decision results. Use for "
            "'which airports in <region> are strong candidates for terminal "
            "expansion'. Ranking is done deterministically by the engine, "
            "not by you."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "region": {"type": "string", "description": "Region name"},
                "limit": {"type": "integer", "description": "Max airports (default 6)"},
            },
            "required": ["region"],
        },
    },
]


# ---------------------------------------------------------------------------
# Deterministic implementations / dispatch.
# ---------------------------------------------------------------------------
def _metrics_to_dict(m) -> Dict:
    return json.loads(m.model_dump_json())


def _decision_to_dict(d) -> Dict:
    return json.loads(d.model_dump_json())


def _not_found(name: str) -> Dict:
    return {"error": f"Could not resolve airport '{name}'. "
                     "Check the code or try a different name."}


def run_tool(name: str, arguments: Dict) -> Dict:
    """Execute a tool by name. Returns JSON-serializable output."""
    if name == "resolve_airport":
        rec = resolve_airport(arguments["query"])
        return rec or _not_found(arguments["query"])

    if name == "get_airport_metrics":
        m = build_airport_metrics(arguments["airport"])
        return _metrics_to_dict(m) if m else _not_found(arguments["airport"])

    if name == "evaluate_airport":
        m = build_airport_metrics(arguments["airport"])
        if m is None:
            return _not_found(arguments["airport"])
        return _decision_to_dict(evaluate(m))

    if name == "compare_airports":
        results = []
        for code in arguments["airports"]:
            m = build_airport_metrics(code)
            if m is None:
                results.append(_not_found(code))
            else:
                results.append(_decision_to_dict(evaluate(m)))
        return {"comparison": results}

    if name == "list_region_airports":
        limit = int(arguments.get("limit", 8))
        airports = list_region_airports(arguments["region"], limit=limit)
        if not airports:
            return {"error": f"No region match or no data for '{arguments['region']}'. "
                             "Known regions: New England, Mid-Atlantic, Southeast, "
                             "Midwest, Southwest, Mountain West, West Coast, Pacific."}
        return {"region": arguments["region"], "airports": airports}

    if name == "evaluate_region":
        limit = int(arguments.get("limit", 6))
        airports = list_region_airports(arguments["region"], limit=limit)
        if not airports:
            return {"error": f"No region match or no data for '{arguments['region']}'."}
        results = []
        for rec in airports:
            code = rec.get("iata") or rec.get("icao")
            m = build_airport_metrics(code)
            if m is not None:
                results.append(_decision_to_dict(evaluate(m)))
        # Deterministic ranking happens HERE (code), not in the LLM.
        results = _rank_results(results)
        return {"region": arguments["region"], "ranked_results": results}

    return {"error": f"Unknown tool '{name}'"}


# Category priority for deterministic region ranking.
_CATEGORY_PRIORITY = {
    "Invest": 0,
    "Consider": 1,
    "Monitor": 2,
    "Low Priority": 3,
    "Insufficient Data": 4,
}


def _rank_results(results: List[Dict]) -> List[Dict]:
    """Sort by category, then composite score desc. Pure code, not LLM."""
    def key(r):
        cat = _CATEGORY_PRIORITY.get(r.get("category"), 9)
        score = r.get("composite_score") if r.get("composite_score") is not None else -1
        return (cat, -score)

    return sorted(results, key=key)
