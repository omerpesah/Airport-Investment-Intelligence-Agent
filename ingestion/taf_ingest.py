"""FAA TAF offline ingestion pipeline (design.md §5).

Turns a raw FAA Terminal Area Forecast extract into an immutable, versioned
snapshot the runtime reads through ``data_tools/taf_snapshot.py``. Run as a
scheduled batch job (e.g. monthly), NOT at request time:

    python -m ingestion.taf_ingest --input raw_taf.csv --period 2026_06

Pipeline (each step is a pure function below, so it is unit-testable):

    raw extract -> normalize -> map FAA ids to IATA/ICAO -> compute derived
    metrics (demand_capacity_gap) -> validate -> write versioned snapshot

Integrity guarantees:
  * Immutable: refuses to overwrite an existing ``taf_<period>.parquet``
    (use --force only to intentionally rebuild).
  * Last-known-good: any failure raises before writing, leaving prior snapshots
    untouched.
  * No partial publish: if the id-mapping failure rate exceeds the threshold,
    the job fails and writes nothing.

Raw input contract (CSV, case-insensitive headers). Defaults match the FAA TAF
"Detailed Report" export; override with the --col-* flags if your extract differs:
  * locid        -> FAA location identifier (e.g. "ANC", "LAX")
  * year         -> forecast year
  * total_ops    -> total annual operations forecast
  * enplanements -> annual enplanements forecast (carried for context)
A ``capacity_ops`` column is used if present; otherwise an annualized
runway-throughput proxy (from OurAirports + engine/config.yaml) is derived,
matching the capacity proxy used elsewhere in the system.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import tempfile
import time
import zipfile
from typing import Dict, List, Optional, Tuple

# data_tools/.. -> project root -> data/taf
TAF_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "taf")
DEFAULT_MAX_MAPPING_FAILURE_RATE = 0.20

# Official FAA TAF bulk database (complete national XLSX set, zipped). This is
# the "Download <year> Data" file from https://www.faa.gov/data_research/aviation/taf.
OFFICIAL_TAF_URL = "https://taf.faa.gov/Downloads/APO100_TAF_Final_2025.zip"
# Operations forecast = sum of these movement components (no single total column).
TAF_OPS_COLS = ["itn_Ac", "itn_at", "itn_ga", "itn_mil", "loc_ga", "loc_mil"]
TAF_ENP_COLS = ["aac", "aat", "commuter", "us_flag", "frgn_flag"]
# Restrict the national file to the scheduled-service universe the agent scores.
SCHEDULED_TYPES = ("large_airport", "medium_airport")

# Default raw-column names -> internal field names.
DEFAULT_COLUMNS = {
    "locid": "locid",
    "year": "year",
    "total_ops": "total_ops",
    "enplanements": "enplanements",
    "capacity_ops": "capacity_ops",  # optional
}


class IngestionError(RuntimeError):
    """Raised when the job must abort before publishing a snapshot."""


# ---------------------------------------------------------------------------
# 1. Read raw extract
# ---------------------------------------------------------------------------
def read_raw(path: str) -> List[dict]:
    if not os.path.exists(path):
        raise IngestionError(f"raw TAF input not found: {path}")
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise IngestionError(f"raw TAF input is empty: {path}")
    return rows


# ---------------------------------------------------------------------------
# 2. Normalize: select the target forecast year and extract typed fields
# ---------------------------------------------------------------------------
def _lower_keys(row: dict) -> dict:
    return {(k or "").strip().lower(): v for k, v in row.items()}


def _to_float(val) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize(rows: List[dict], forecast_year: int, columns: Dict[str, str]) -> List[dict]:
    """Keep one row per airport for ``forecast_year`` with typed numeric fields."""
    out: List[dict] = []
    for raw in rows:
        row = _lower_keys(raw)
        year = _to_float(row.get(columns["year"].lower()))
        if year is None or int(year) != forecast_year:
            continue
        locid = (row.get(columns["locid"].lower()) or "").strip().upper()
        if not locid:
            continue
        out.append(
            {
                "locid": locid,
                "forecast_year": forecast_year,
                "forecast_annual_ops": _to_float(row.get(columns["total_ops"].lower())),
                "forecast_enplanements": _to_float(row.get(columns["enplanements"].lower())),
                "capacity_ops": _to_float(row.get(columns["capacity_ops"].lower())),
            }
        )
    if not out:
        raise IngestionError(f"no rows for forecast year {forecast_year} in input")
    return out


# ---------------------------------------------------------------------------
# 2b. Native FAA TAF front-end: download the official bulk file and parse the
#     real XLSX schema into the same normalized rows `normalize()` produces.
# ---------------------------------------------------------------------------
def _safe_extractall(zf: "zipfile.ZipFile", dest_dir: str) -> None:
    """Extract a zip, refusing any member that would escape ``dest_dir``.

    Guards against Zip Slip (CWE-22): a crafted archive with ``../`` or absolute
    member paths could otherwise overwrite files outside the extraction dir. We
    resolve each target against the real destination root and reject anything
    that lands outside it before writing a single byte.
    """
    dest_root = os.path.realpath(dest_dir)
    for member in zf.namelist():
        target = os.path.realpath(os.path.join(dest_root, member))
        if target != dest_root and not target.startswith(dest_root + os.sep):
            raise IngestionError(f"unsafe path in TAF archive (zip slip): {member!r}")
    zf.extractall(dest_root)


def download_taf(dest_dir: str, url: str = OFFICIAL_TAF_URL) -> str:
    """Download + extract the official FAA TAF zip into ``dest_dir``.

    Uses the project's corporate-TLS resolution (AIA_CA_BUNDLE / AIA_INSECURE_TLS)
    and retries transient drops. This is the ingestion-time fetch -- the runtime
    never touches FAA.
    """
    import requests

    from data_tools.base import _tls_verify

    os.makedirs(dest_dir, exist_ok=True)
    zip_path = os.path.join(dest_dir, "taf_download.zip")
    headers = {"User-Agent": "AirportInvestmentAgent/1.0 (research; TAF ingestion)"}
    last_err: Optional[Exception] = None
    for attempt in range(4):
        try:
            with requests.get(url, headers=headers, verify=_tls_verify(),
                              timeout=300, stream=True) as resp:
                resp.raise_for_status()
                with open(zip_path, "wb") as fh:
                    for chunk in resp.iter_content(65536):
                        fh.write(chunk)
            with zipfile.ZipFile(zip_path) as zf:
                _safe_extractall(zf, dest_dir)
            return dest_dir
        except IngestionError:
            raise  # malicious/invalid archive is deterministic -- fail fast, don't retry or mask it
        except Exception as exc:  # transient network / TLS hiccup -> retry
            last_err = exc
            time.sleep(3 * (attempt + 1))
    raise IngestionError(f"FAA TAF download failed after retries ({url}): {last_err}")


def _scheduled_service_iatas() -> set:
    """IATA codes OurAirports classes as large/medium (the agent's universe)."""
    from data_tools.airport_metadata import _load_airports

    data = _load_airports()
    if data is None:
        raise IngestionError("could not load OurAirports metadata to scope the TAF file")
    return {
        iata for iata, rec in data["by_iata"].items()
        if rec.get("type") in SCHEDULED_TYPES
    }


def load_faa_taf(extract_dir: str, forecast_year: int) -> List[dict]:
    """Parse the real FAA TAF XLSX extract into normalized rows.

    Reads ``AirportsOperations.xlsx`` (operations) and ``Enplanements.xlsx``,
    sums their component columns into annual totals for ``forecast_year``, and
    restricts to scheduled-service airports (the universe the engine scores).
    FAA location ids carry trailing whitespace and mix historical (scenario 0)
    with forecast (scenario 1) years -- both are handled here.
    """
    import pandas as pd

    ops_path = os.path.join(extract_dir, "AirportsOperations.xlsx")
    if not os.path.exists(ops_path):
        raise IngestionError(f"expected FAA TAF extract not found: {ops_path}")

    def _year_slice(path: str, value_cols: List[str]) -> Dict[str, float]:
        df = pd.read_excel(path)
        df["locid"] = df["locid"].astype(str).str.strip().str.upper()
        df = df[df["ayear"] == forecast_year]
        if df.empty:
            return {}
        # One row per airport: forecast (higher scenario) wins if a year overlaps.
        df = df.sort_values("scenario").drop_duplicates("locid", keep="last")
        totals = df[value_cols].sum(axis=1)
        return dict(zip(df["locid"], totals.astype(float)))

    ops_totals = _year_slice(ops_path, TAF_OPS_COLS)
    if not ops_totals:
        raise IngestionError(f"no FAA TAF operations rows for forecast year {forecast_year}")

    enp_path = os.path.join(extract_dir, "Enplanements.xlsx")
    enp_totals = _year_slice(enp_path, TAF_ENP_COLS) if os.path.exists(enp_path) else {}

    in_scope = _scheduled_service_iatas()
    rows: List[dict] = []
    for locid, total_ops in ops_totals.items():
        if locid not in in_scope:  # drop the GA long tail outside the agent's scope
            continue
        rows.append({
            "locid": locid,
            "forecast_year": int(forecast_year),
            "forecast_annual_ops": total_ops,
            "forecast_enplanements": enp_totals.get(locid),
            "capacity_ops": None,  # derived from the runway proxy in compute_derived
        })
    if not rows:
        raise IngestionError(
            f"no scheduled-service airports found in TAF for year {forecast_year}"
        )
    return rows


# ---------------------------------------------------------------------------
# 3. Map FAA location identifiers to internal IATA/ICAO ids
# ---------------------------------------------------------------------------
def map_identifiers(rows: List[dict]) -> Tuple[List[dict], float]:
    """Attach (airport_id=IATA, icao) to each row; return (mapped, failure_rate).

    Resolution order against OurAirports: IATA match, then 'K'+locid (CONUS
    ICAO), then ICAO match. Unmappable rows are dropped from the mapped set but
    counted toward the failure rate so the caller can gate on data quality.
    """
    from data_tools.airport_metadata import _load_airports  # offline-time dep

    data = _load_airports()
    if data is None:
        raise IngestionError("could not load OurAirports metadata for id mapping")
    by_iata, by_icao = data["by_iata"], data["by_icao"]

    mapped: List[dict] = []
    failures = 0
    for row in rows:
        locid = row["locid"]
        rec = by_iata.get(locid) or by_icao.get("K" + locid) or by_icao.get(locid)
        if rec is None:
            failures += 1
            continue
        mapped.append(
            {**row, "airport_id": rec.get("iata") or locid, "icao": rec.get("icao")}
        )
    failure_rate = failures / len(rows) if rows else 1.0
    return mapped, failure_rate


# ---------------------------------------------------------------------------
# 4. Compute derived metrics (demand_capacity_gap)
# ---------------------------------------------------------------------------
def _annualized_capacity_proxy(icao: Optional[str], runway_counts: Dict[str, int],
                               derivation: dict) -> Optional[float]:
    """Annualized runway-throughput capacity proxy (matches performance.py)."""
    if not icao:
        return None
    runways = runway_counts.get(icao.upper())
    if not runways:
        return None
    return (
        runways
        * derivation["ops_per_runway_per_hour"]
        * derivation["operating_hours_per_day"]
        * 365
    )


def compute_derived(rows: List[dict]) -> List[dict]:
    """Add ``demand_capacity_gap`` = (forecast ops - capacity)/capacity per row.

    Rows lacking a usable forecast or capacity figure get a ``None`` gap and are
    kept (the runtime simply treats them as a data gap for that airport).
    """
    from data_tools.airport_metadata import _load_runway_counts
    from engine.decision_engine import load_config

    derivation = load_config()["derivation"]
    runway_counts = _load_runway_counts()

    out: List[dict] = []
    for row in rows:
        capacity = row.get("capacity_ops") or _annualized_capacity_proxy(
            row.get("icao"), runway_counts, derivation
        )
        demand = row.get("forecast_annual_ops")
        gap = None
        if demand is not None and capacity:
            gap = (demand - capacity) / capacity
        out.append({**row, "capacity_annual_ops": capacity, "demand_capacity_gap": gap})
    return out


# ---------------------------------------------------------------------------
# 5. Write immutable, versioned snapshot
# ---------------------------------------------------------------------------
SNAPSHOT_COLUMNS = [
    "airport_id", "icao", "locid", "forecast_year",
    "forecast_annual_ops", "forecast_enplanements",
    "capacity_annual_ops", "demand_capacity_gap", "snapshot_period",
]


def write_snapshot(rows: List[dict], period: str, taf_dir: str = TAF_DIR,
                   force: bool = False) -> str:
    """Write ``taf_<period>.parquet``; refuse to overwrite unless ``force``."""
    import pandas as pd

    os.makedirs(taf_dir, exist_ok=True)
    path = os.path.join(taf_dir, f"taf_{period}.parquet")
    if os.path.exists(path) and not force:
        raise IngestionError(
            f"snapshot already exists (snapshots are immutable): {path}. "
            "Use --force only to deliberately rebuild."
        )
    stamped = [{**r, "snapshot_period": period} for r in rows]
    df = pd.DataFrame(stamped, columns=SNAPSHOT_COLUMNS)
    df.to_parquet(path, index=False)
    return path


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def _publish(normalized: List[dict], period: str, forecast_year: int, *,
             rows_in: int, max_failure_rate: float, taf_dir: str, force: bool) -> dict:
    """Shared back-end: map -> gate -> derive -> write. Returns a summary dict."""
    mapped, failure_rate = map_identifiers(normalized)
    if failure_rate > max_failure_rate:
        raise IngestionError(
            f"id-mapping failure rate {failure_rate:.1%} exceeds threshold "
            f"{max_failure_rate:.1%}; refusing to publish a partial snapshot"
        )
    if not mapped:
        raise IngestionError("no airports mapped; nothing to publish")

    derived = compute_derived(mapped)
    path = write_snapshot(derived, period, taf_dir=taf_dir, force=force)
    return {
        "snapshot": path,
        "period": period,
        "forecast_year": forecast_year,
        "rows_in": rows_in,
        "rows_published": len(derived),
        "mapping_failure_rate": round(failure_rate, 4),
        "with_gap": sum(1 for r in derived if r.get("demand_capacity_gap") is not None),
    }


def ingest(input_path: str, period: str, forecast_year: int, *,
           columns: Optional[Dict[str, str]] = None,
           max_failure_rate: float = DEFAULT_MAX_MAPPING_FAILURE_RATE,
           taf_dir: str = TAF_DIR, force: bool = False) -> dict:
    """Generic path: ingest a custom raw CSV extract into a versioned snapshot."""
    columns = {**DEFAULT_COLUMNS, **(columns or {})}
    raw = read_raw(input_path)
    normalized = normalize(raw, forecast_year, columns)
    return _publish(normalized, period, forecast_year, rows_in=len(raw),
                    max_failure_rate=max_failure_rate, taf_dir=taf_dir, force=force)


def ingest_faa(period: str, forecast_year: int, *,
               url: str = OFFICIAL_TAF_URL, work_dir: Optional[str] = None,
               download: bool = True,
               max_failure_rate: float = DEFAULT_MAX_MAPPING_FAILURE_RATE,
               taf_dir: str = TAF_DIR, force: bool = False) -> dict:
    """Official path: download + parse the real FAA TAF bulk file, then publish.

    Set ``download=False`` to reuse an already-extracted file set in ``work_dir``.
    """
    work_dir = work_dir or os.path.join(tempfile.gettempdir(), "faa_taf_ingest")
    if download:
        download_taf(work_dir, url=url)
    normalized = load_faa_taf(work_dir, forecast_year)
    return _publish(normalized, period, forecast_year, rows_in=len(normalized),
                    max_failure_rate=max_failure_rate, taf_dir=taf_dir, force=force)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ingest an FAA TAF dataset into a versioned snapshot.")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--faa-download", action="store_true",
                     help="Download + parse the official FAA TAF bulk file (no --input needed).")
    src.add_argument("--input", help="Path to a custom raw FAA TAF CSV extract.")
    p.add_argument("--faa-url", default=OFFICIAL_TAF_URL,
                   help=f"FAA TAF bulk zip URL (default: {OFFICIAL_TAF_URL}).")
    p.add_argument("--work-dir", help="Where to download/extract the FAA bulk file.")
    p.add_argument("--period", required=True, help="Snapshot period, e.g. 2025 or 2026_06.")
    p.add_argument("--forecast-year", type=int, required=True,
                   help="TAF forecast horizon year to extract (e.g. 2030).")
    p.add_argument("--max-failure-rate", type=float, default=DEFAULT_MAX_MAPPING_FAILURE_RATE,
                   help=f"Abort if id-mapping failure rate exceeds this (default {DEFAULT_MAX_MAPPING_FAILURE_RATE}).")
    p.add_argument("--taf-dir", default=TAF_DIR, help="Output directory for snapshots.")
    p.add_argument("--force", action="store_true", help="Overwrite an existing snapshot (rebuild).")
    # Optional raw-column overrides.
    for field in ("locid", "year", "total_ops", "enplanements", "capacity_ops"):
        p.add_argument(f"--col-{field}", help=f"Raw column name for '{field}'.")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    columns = {
        f: getattr(args, f"col_{f}")
        for f in ("locid", "year", "total_ops", "enplanements", "capacity_ops")
        if getattr(args, f"col_{f}")
    }
    try:
        if args.faa_download:
            summary = ingest_faa(
                args.period, args.forecast_year,
                url=args.faa_url, work_dir=args.work_dir,
                max_failure_rate=args.max_failure_rate,
                taf_dir=args.taf_dir, force=args.force,
            )
        else:
            summary = ingest(
                args.input, args.period, args.forecast_year,
                columns=columns, max_failure_rate=args.max_failure_rate,
                taf_dir=args.taf_dir, force=args.force,
            )
    except IngestionError as exc:
        print(f"TAF ingestion failed: {exc}", file=sys.stderr)
        return 1
    print("TAF ingestion succeeded:")
    for k, v in summary.items():
        print(f"  {k}: {v}")
    print(f'\nPin it in engine/config.yaml:\n  data_version:\n    taf_snapshot: "{args.period}"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
