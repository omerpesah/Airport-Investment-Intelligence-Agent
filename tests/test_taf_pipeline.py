"""End-to-end test of the offline FAA TAF ingestion + runtime snapshot loader.

Hermetic: OurAirports id/runway lookups are monkeypatched to tiny in-memory
fixtures, and snapshots are written to a temp dir -- no network, no touching the
committed data/taf/ directory. The fixture forecast numbers are synthetic and
live only in this test; the system never ships fabricated TAF data.
"""
import pytest

from data_tools import forecast, taf_snapshot
from ingestion import taf_ingest

# Synthetic OurAirports fixtures (LAX real-ish, FAKE is unmappable on purpose).
_AIRPORTS = {
    "by_iata": {
        "LAX": {"iata": "LAX", "icao": "KLAX"},
        "ANC": {"iata": "ANC", "icao": "PANC"},
    },
    "by_icao": {
        "KLAX": {"iata": "LAX", "icao": "KLAX"},
        "PANC": {"iata": "ANC", "icao": "PANC"},
    },
}
_RUNWAYS = {"KLAX": 4, "PANC": 3}

_RAW_CSV = (
    "LOCID,YEAR,TOTAL_OPS,ENPLANEMENTS\n"
    "LAX,2030,900000,45000000\n"      # mappable, high demand
    "ANC,2030,300000,3000000\n"       # mappable
    "LAX,2025,800000,40000000\n"      # wrong forecast year -> filtered out
    "ZZZ,2030,1000,500\n"             # unmappable -> counts toward failure rate
)


@pytest.fixture(autouse=True)
def _patch_metadata(monkeypatch):
    monkeypatch.setattr("data_tools.airport_metadata._load_airports", lambda: _AIRPORTS)
    monkeypatch.setattr("data_tools.airport_metadata._load_runway_counts", lambda: _RUNWAYS)
    taf_snapshot.clear_cache()
    yield
    taf_snapshot.clear_cache()


def _write_raw(tmp_path):
    p = tmp_path / "raw_taf.csv"
    p.write_text(_RAW_CSV, encoding="utf-8")
    return str(p)


def test_full_ingest_then_runtime_lookup(tmp_path, monkeypatch):
    raw = _write_raw(tmp_path)
    summary = taf_ingest.ingest(
        raw, period="2026_06", forecast_year=2030, taf_dir=str(tmp_path), max_failure_rate=0.5
    )

    # 4 raw rows, 1 filtered by year, 1 unmappable -> 2 published.
    assert summary["rows_published"] == 2
    assert summary["with_gap"] == 2
    assert 0.0 < summary["mapping_failure_rate"] <= 0.34  # ZZZ failed (1/3 of year-2030 rows)

    # Runtime loader sees the snapshot (pinned version + temp dir).
    row = taf_snapshot.lookup("LAX", "KLAX", version="2026_06", taf_dir=str(tmp_path))
    assert row is not None
    # capacity = 4 runways * 30 ops/hr * 18 hr * 365 = 788,400; demand 900,000.
    assert row["demand_capacity_gap"] == pytest.approx((900000 - 788400) / 788400, rel=1e-6)

    # ICAO lookup resolves to the same row.
    assert taf_snapshot.lookup(None, "PANC", version="2026_06", taf_dir=str(tmp_path))["airport_id"] == "ANC"


def test_forecast_metric_wires_through(tmp_path, monkeypatch):
    raw = _write_raw(tmp_path)
    taf_ingest.ingest(raw, period="2026_06", forecast_year=2030, taf_dir=str(tmp_path), max_failure_rate=0.5)

    # Point the runtime loader at the temp snapshot + pin the version.
    monkeypatch.setattr(taf_snapshot, "TAF_DIR", str(tmp_path))
    monkeypatch.setattr(taf_snapshot, "configured_version", lambda: "2026_06")
    taf_snapshot.clear_cache()

    metric = forecast.demand_capacity_gap({"iata": "LAX", "icao": "KLAX"}, {}, None)
    assert metric.available is True
    assert metric.value == pytest.approx((900000 - 788400) / 788400, rel=1e-6)
    assert "2026_06" in metric.source


def test_missing_airport_is_a_data_gap(tmp_path, monkeypatch):
    raw = _write_raw(tmp_path)
    taf_ingest.ingest(raw, period="2026_06", forecast_year=2030, taf_dir=str(tmp_path), max_failure_rate=0.5)
    monkeypatch.setattr(taf_snapshot, "TAF_DIR", str(tmp_path))
    monkeypatch.setattr(taf_snapshot, "configured_version", lambda: "2026_06")
    taf_snapshot.clear_cache()

    metric = forecast.demand_capacity_gap({"iata": "SFO", "icao": "KSFO"}, {}, None)
    assert metric.available is False
    assert "FAA" in (metric.source or "")


def test_no_pinned_snapshot_is_a_data_gap(monkeypatch):
    monkeypatch.setattr(taf_snapshot, "configured_version", lambda: None)
    taf_snapshot.clear_cache()
    metric = forecast.demand_capacity_gap({"iata": "LAX", "icao": "KLAX"}, {}, None)
    assert metric.available is False


def test_mapping_failure_rate_gate_blocks_publish(tmp_path):
    # Every row unmappable -> 100% failure -> must abort without writing.
    bad = tmp_path / "bad.csv"
    bad.write_text("LOCID,YEAR,TOTAL_OPS,ENPLANEMENTS\nZZZ,2030,1000,500\n", encoding="utf-8")
    with pytest.raises(taf_ingest.IngestionError, match="failure rate"):
        taf_ingest.ingest(str(bad), period="2026_06", forecast_year=2030, taf_dir=str(tmp_path), max_failure_rate=0.5)
    assert not (tmp_path / "taf_2026_06.parquet").exists()  # nothing published


def test_snapshots_are_immutable(tmp_path):
    raw = _write_raw(tmp_path)
    taf_ingest.ingest(raw, period="2026_06", forecast_year=2030, taf_dir=str(tmp_path), max_failure_rate=0.5)
    with pytest.raises(taf_ingest.IngestionError, match="immutable"):
        taf_ingest.ingest(raw, period="2026_06", forecast_year=2030, taf_dir=str(tmp_path), max_failure_rate=0.5)
    # --force allows a deliberate rebuild.
    taf_ingest.ingest(raw, period="2026_06", forecast_year=2030, taf_dir=str(tmp_path), force=True, max_failure_rate=0.5)
