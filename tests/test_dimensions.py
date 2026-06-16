"""Unit tests for piecewise-linear scoring and banding."""
from engine.dimensions import band_for, piecewise_linear, score_dimension


def test_clamps_below_first_point():
    points = [[0.0, 10], [1.0, 100]]
    assert piecewise_linear(-5, points) == 10


def test_clamps_above_last_point():
    points = [[0.0, 10], [1.0, 100]]
    assert piecewise_linear(99, points) == 100


def test_linear_midpoint():
    points = [[0.0, 0], [1.0, 100]]
    assert piecewise_linear(0.5, points) == 50


def test_multi_segment_interpolation():
    points = [[0.0, 0], [0.5, 30], [1.0, 100]]
    # halfway through the second segment: 30 + 0.5*(100-30) = 65
    assert piecewise_linear(0.75, points) == 65


def test_band_assignment():
    bands = {"weak": 25, "moderate": 60, "strong": 90}
    assert band_for(10, bands) == "very weak"
    assert band_for(25, bands) == "weak"
    assert band_for(59, bands) == "weak"
    assert band_for(60, bands) == "moderate"
    assert band_for(95, bands) == "strong"


def test_score_dimension_unavailable_returns_none():
    cfg = {"points": [[0, 0], [1, 100]], "bands": {"weak": 25}}
    assert score_dimension("x", None, False, cfg) == (None, None)
    assert score_dimension("x", 0.5, False, cfg) == (None, None)


def test_score_dimension_available():
    cfg = {"points": [[0, 0], [1, 100]], "bands": {"weak": 25, "strong": 90}}
    subscore, band = score_dimension("x", 0.95, True, cfg)
    assert subscore == 95
    assert band == "strong"
