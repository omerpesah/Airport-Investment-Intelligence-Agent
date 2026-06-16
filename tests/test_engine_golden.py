"""Golden tests: fixed AirportMetrics fixtures -> exact DecisionResult.

These pin the END-TO-END behavior of evaluate() against the real
engine/config.yaml. If a config edit changes a category here, that's an
intentional policy change and should be reviewed as a golden diff.

No network: fixtures are built directly so the engine is tested in isolation.
"""
from engine.decision_engine import evaluate, load_config
from models.schemas import AirportMetrics, Metric


def _m(value):
    return Metric.ok(value, "test", "2026-06-16", unit="test")


def _missing():
    return Metric.missing("test", "not available")


def make_metrics(**dims) -> AirportMetrics:
    """Build a fixture; any dimension not passed is marked unavailable."""
    fields = {
        "passenger_growth",
        "flight_congestion",
        "delay_rate",
        "long_haul_share",
        "capacity_utilization",
        "demand_capacity_gap",
    }
    kwargs = {name: (_m(dims[name]) if name in dims else _missing()) for name in fields}
    return AirportMetrics(iata="TST", name="Test Field", **kwargs)


def test_config_weights_sum_to_one():
    cfg = load_config()
    assert abs(sum(cfg["weights"].values()) - 1.0) < 1e-9


def test_insufficient_data_when_below_floor():
    # Only congestion available -> 0.20 weight < 0.30 floor.
    m = make_metrics(flight_congestion=0.9)
    r = evaluate(m)
    assert r.category == "Insufficient Data"
    assert r.composite_score is None
    assert round(r.coverage, 4) == 0.20
    # 5 dimensions are gaps.
    assert len(r.data_gaps) == 5


def test_full_strong_profile_is_invest():
    m = make_metrics(
        passenger_growth=0.06,      # -> 90
        flight_congestion=0.9,      # -> 90
        delay_rate=0.22,            # -> 70
        long_haul_share=0.45,       # -> 100
        capacity_utilization=0.92,  # -> 100
        demand_capacity_gap=0.25,   # -> 100
    )
    r = evaluate(m)
    assert r.coverage == 1.0
    assert r.composite_score == 93.0
    assert r.category == "Invest"
    assert r.gates_fired == []          # already Invest; acute_strain promote is a no-op
    assert r.data_gaps == []


def test_no_demand_thesis_caps_to_low_priority():
    m = make_metrics(
        passenger_growth=0.06,      # -> 90
        flight_congestion=0.9,      # -> 90
        delay_rate=0.22,            # -> 70
        long_haul_share=0.45,       # -> 100
        capacity_utilization=0.55,  # -> 10  (< 0.60)
        demand_capacity_gap=-0.05,  # -> 15  (<= 0)
    )
    r = evaluate(m)
    assert r.composite_score == 58.25
    assert r.category == "Low Priority"
    assert any("no_demand_thesis" in g for g in r.gates_fired)


def test_shrinking_traffic_caps_to_monitor():
    m = make_metrics(
        passenger_growth=-0.02,     # -> 15  (< 0 triggers cap)
        flight_congestion=0.9,      # -> 90
        delay_rate=0.15,            # -> 35  (keeps acute_strain from firing)
        long_haul_share=0.45,       # -> 100
        capacity_utilization=0.92,  # -> 100
        demand_capacity_gap=0.25,   # -> 100
    )
    r = evaluate(m)
    assert r.composite_score == 74.5      # would be 'Consider' on its own
    assert r.category == "Monitor"
    assert any("shrinking_traffic" in g for g in r.gates_fired)


def test_partial_data_still_classifies_with_coverage():
    # growth + congestion + long_haul available -> weight 0.20+0.20+0.10 = 0.50 >= 0.30
    m = make_metrics(passenger_growth=0.06, flight_congestion=0.9, long_haul_share=0.45)
    r = evaluate(m)
    assert round(r.coverage, 4) == 0.50
    assert r.category != "Insufficient Data"
    assert r.composite_score is not None
    # composite renormalizes over the 3 available dims:
    # weights .20/.20/.10 -> renorm .40/.40/.20 ; subscores 90/90/100
    expected = round(0.4 * 90 + 0.4 * 90 + 0.2 * 100, 2)
    assert r.composite_score == expected


def test_unavailable_dimension_never_contributes():
    m = make_metrics(passenger_growth=0.06, flight_congestion=0.9, long_haul_share=0.45)
    r = evaluate(m)
    for ds in r.dimensions:
        if not ds.available:
            assert ds.subscore is None
            assert ds.contribution is None
