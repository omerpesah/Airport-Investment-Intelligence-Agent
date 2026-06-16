"""Runtime read-only loader for versioned FAA TAF snapshots.

FAA Terminal Area Forecast (TAF) is a slow-moving bulk dataset with no live API.
Per design.md §5, it is ingested OFFLINE into immutable, versioned parquet
snapshots; this module is the *runtime* half: it loads a single pinned snapshot
once into memory and answers per-airport lookups. No FAA endpoint is ever called
here, and -- consistent with the project's "degrade gracefully, never fabricate"
contract -- every failure path returns ``None`` instead of raising.

Pinning lives in ``engine/config.yaml``::

    data_version:
      taf_snapshot: "2026_06"     # production: an explicit period
      # taf_snapshot: "latest"    # dev only: newest snapshot on disk
      # taf_snapshot: null        # no snapshot -> demand gap stays a data gap

Snapshots are produced by ``ingestion/taf_ingest.py`` and stored as
``data/taf/taf_<period>.parquet``.
"""
from __future__ import annotations

import glob
import logging
import os
import warnings
from typing import Dict, Optional

logger = logging.getLogger("aia.data")

# data_tools/taf_snapshot.py -> <project>/data/taf
TAF_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "taf"
)
SNAPSHOT_GLOB = "taf_*.parquet"

# Columns every snapshot row must carry (written by the ingestion pipeline).
REQUIRED_COLUMNS = ("airport_id", "demand_capacity_gap", "snapshot_period")

# Loaded snapshots are immutable, so an in-process index is cached forever,
# keyed by (resolved_version, taf_dir). Value is {UPPER(id) -> row dict} or None.
_INDEX_CACHE: Dict[tuple, Optional[Dict[str, dict]]] = {}


def configured_version() -> Optional[str]:
    """Return the pinned ``data_version.taf_snapshot`` from config, or None."""
    # Lazy import keeps this module importable without the engine on the path.
    from engine.decision_engine import load_config

    return (load_config().get("data_version") or {}).get("taf_snapshot")


def resolve_version(version: Optional[str], taf_dir: Optional[str] = None) -> Optional[str]:
    """Resolve a requested version to a concrete period string.

    ``None`` means "no snapshot pinned" and yields ``None``. ``"latest"`` is a
    development-only alias that selects the newest snapshot on disk (with a
    warning); production pins an explicit period like ``"2026_06"``.
    """
    taf_dir = taf_dir or TAF_DIR
    if version is None:
        return None
    if version != "latest":
        return version
    warnings.warn(
        "taf_snapshot: 'latest' is a development-only alias; pin an explicit "
        "version (e.g. '2026_06') in production for reproducibility.",
        stacklevel=2,
    )
    periods = []
    for path in glob.glob(os.path.join(taf_dir, SNAPSHOT_GLOB)):
        base = os.path.basename(path)
        periods.append(base[len("taf_"):-len(".parquet")])
    return max(periods) if periods else None


def snapshot_path(version: str, taf_dir: Optional[str] = None) -> str:
    """Path to the snapshot file for a concrete period."""
    return os.path.join(taf_dir or TAF_DIR, f"taf_{version}.parquet")


def _build_index(version: str, taf_dir: Optional[str] = None) -> Optional[Dict[str, dict]]:
    """Load one snapshot into an {UPPER(id) -> row} index, or None on any problem."""
    taf_dir = taf_dir or TAF_DIR
    path = snapshot_path(version, taf_dir)
    if not os.path.exists(path):
        return None
    try:
        import pandas as pd

        df = pd.read_parquet(path)
    except Exception:  # missing engine, corrupt file, etc. -> degrade, never raise
        logger.warning(
            "could not read TAF snapshot %s; treating as no snapshot (demand "
            "gap stays a data gap)", path, exc_info=True,
        )
        return None
    if not all(col in df.columns for col in REQUIRED_COLUMNS):
        logger.warning(
            "TAF snapshot %s missing required columns %s; ignoring it",
            path, REQUIRED_COLUMNS,
        )
        return None

    index: Dict[str, dict] = {}
    for row in df.to_dict("records"):
        for key in (row.get("airport_id"), row.get("icao")):
            if key:
                index[str(key).strip().upper()] = row
    return index


def _index(version: Optional[str] = None, taf_dir: Optional[str] = None) -> Optional[Dict[str, dict]]:
    """Return the cached lookup index for the (resolved) pinned snapshot."""
    taf_dir = taf_dir or TAF_DIR
    resolved = resolve_version(version if version is not None else configured_version(), taf_dir)
    if resolved is None:
        return None
    cache_key = (resolved, taf_dir)
    if cache_key not in _INDEX_CACHE:
        _INDEX_CACHE[cache_key] = _build_index(resolved, taf_dir)
    return _INDEX_CACHE[cache_key]


def lookup(
    iata: Optional[str],
    icao: Optional[str] = None,
    *,
    version: Optional[str] = None,
    taf_dir: Optional[str] = None,
) -> Optional[dict]:
    """Return the snapshot row for an airport (by IATA then ICAO), or None.

    ``None`` is returned when no snapshot is pinned, the snapshot is missing or
    unreadable, or the airport is absent from it -- callers then report a data
    gap exactly as before any snapshot existed.
    """
    index = _index(version, taf_dir)
    if index is None:
        return None
    for key in (iata, icao):
        if key and str(key).strip().upper() in index:
            return index[str(key).strip().upper()]
    return None


def clear_cache() -> None:
    """Drop the in-process snapshot cache (used by tests)."""
    _INDEX_CACHE.clear()
