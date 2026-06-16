# FAA TAF snapshots

Immutable, versioned snapshots of the FAA Terminal Area Forecast (TAF), consumed
**read-only** at runtime by `data_tools/taf_snapshot.py`. See design.md §5.

- **Filename:** `taf_<period>.parquet` (e.g. `taf_2026_06.parquet`).
- **Produced by:** the offline ingestion job, not at request time. The official
  FAA bulk file is downloaded and parsed directly:

  ```
  # Official FAA TAF bulk database (downloads APO100_TAF_Final_<year>.zip):
  python -m ingestion.taf_ingest --faa-download --period 2025 --forecast-year 2030

  # Or a custom raw CSV extract:
  python -m ingestion.taf_ingest --input raw_taf.csv --period 2026_06 --forecast-year 2030
  ```

- **Pinned by:** `data_version.taf_snapshot` in `engine/config.yaml`. Production
  pins an explicit period; `"latest"` is a dev-only alias; `null` means no
  snapshot (the demand-vs-capacity dimension stays a data gap).

`taf_2025.parquet` (FAA 2025 TAF, forecast year 2030) is generated from the
official FAA file — real forecast figures, not fabricated. With no snapshot
pinned the system honestly reports the data gap instead.
