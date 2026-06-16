"""Unit tests for classification cutoffs and gates."""
from engine.rules import apply_gates, classify

CUTOFFS = {"invest": 75, "consider": 60, "monitor": 40}


def test_classification_boundaries():
    assert classify(75, CUTOFFS) == "Invest"
    assert classify(74.99, CUTOFFS) == "Consider"
    assert classify(60, CUTOFFS) == "Consider"
    assert classify(59.99, CUTOFFS) == "Monitor"
    assert classify(40, CUTOFFS) == "Monitor"
    assert classify(39.99, CUTOFFS) == "Low Priority"
    assert classify(0, CUTOFFS) == "Low Priority"


# --- Gate fixtures ----------------------------------------------------------
GATES = {
    "no_demand_thesis": {
        "requires": ["demand_capacity_gap", "capacity_utilization"],
        "when": {"demand_capacity_gap_lte": 0.0, "capacity_utilization_lt": 0.60},
        "action": "cap",
        "cap_at": "Low Priority",
    },
    "shrinking_traffic": {
        "requires": ["passenger_growth"],
        "when": {"passenger_growth_lt": 0.0},
        "action": "cap",
        "cap_at": "Monitor",
    },
    "acute_strain": {
        "requires": ["flight_congestion", "delay_rate", "demand_capacity_gap"],
        "when": {
            "flight_congestion_subscore_gte": 90,
            "delay_rate_subscore_gte": 70,
            "demand_capacity_gap_gt": 0.0,
        },
        "action": "promote",
        "promote_to": "Invest",
    },
}


def _all_available(*dims):
    return {d: True for d in dims}


def test_no_demand_thesis_caps():
    avail = _all_available("demand_capacity_gap", "capacity_utilization")
    raw = {"demand_capacity_gap": -0.05, "capacity_utilization": 0.5}
    cat, fired = apply_gates("Consider", GATES, avail, raw, {})
    assert cat == "Low Priority"
    assert any("no_demand_thesis" in f for f in fired)


def test_no_demand_thesis_does_not_promote():
    # capping never raises a category that's already lower
    avail = _all_available("demand_capacity_gap", "capacity_utilization")
    raw = {"demand_capacity_gap": -0.05, "capacity_utilization": 0.5}
    cat, _ = apply_gates("Low Priority", GATES, avail, raw, {})
    assert cat == "Low Priority"


def test_gate_skipped_when_data_missing():
    # required dims not all available -> gate cannot fire
    avail = {"demand_capacity_gap": True, "capacity_utilization": False}
    raw = {"demand_capacity_gap": -0.05, "capacity_utilization": None}
    cat, fired = apply_gates("Consider", GATES, avail, raw, {})
    assert cat == "Consider"
    assert fired == []


def test_shrinking_traffic_caps_at_monitor():
    avail = _all_available("passenger_growth")
    raw = {"passenger_growth": -0.02}
    cat, fired = apply_gates("Invest", GATES, avail, raw, {})
    assert cat == "Monitor"
    assert any("shrinking_traffic" in f for f in fired)


def test_acute_strain_promotes_to_invest():
    avail = _all_available("flight_congestion", "delay_rate", "demand_capacity_gap")
    raw = {"demand_capacity_gap": 0.1}
    subs = {"flight_congestion": 95, "delay_rate": 80}
    cat, fired = apply_gates("Monitor", GATES, avail, raw, subs)
    assert cat == "Invest"
    assert any("acute_strain" in f for f in fired)


def test_acute_strain_not_triggered_without_gap():
    avail = _all_available("flight_congestion", "delay_rate", "demand_capacity_gap")
    raw = {"demand_capacity_gap": -0.1}  # negative gap blocks promotion
    subs = {"flight_congestion": 95, "delay_rate": 80}
    cat, fired = apply_gates("Monitor", GATES, avail, raw, subs)
    assert cat == "Monitor"
    assert fired == []
