# Airport Investment Intelligence Agent — Design

## 1. Purpose

Help a firm that invests in U.S. airport **terminal expansion / modernization** find airports where **operational demand signals** make a project attractive. The system answers natural-language questions, supports follow-ups, and — critically — keeps **all investment judgment in deterministic code**, using the LLM only for language.

**Note on Scoping:** The system gauges *investment attractiveness* through operational **demand** signals, not profitability directly. True project economics — construction costs, concession revenues, financing — are project-specific and private (not in public datasets), so they are out of scope; the engine treats strong, unmet operational demand as the public-data proxy for a fundable expansion case.

## 2. Core principle: separate judgment from language

```
User → Agent (LLM) → Data Tools → Deterministic Decision Engine → LLM Explanation
```

- The **LLM** understands intent, selects tools, and explains.
- The **Data Tools** fetch and normalize live public data.
- The **Decision Engine** (pure Python + YAML rules) produces the recommendation.
- The **Explanation Layer** is the same LLM, handed the engine's structured result and forbidden (by system prompt and by construction) from changing any number.

Why: investment recommendations must be **reproducible, auditable, and testable**. A given `AirportMetrics` snapshot always yields the same `DecisionResult`. The LLM cannot hallucinate a score because it never produces one — it only narrates the JSON the engine emits.

## 3. Component architecture

| Layer | Module | Responsibility |
|---|---|---|
| UI | `app.py` | Streamlit chat, transcript, tool-call status, key detection |
| Agent | `agent/orchestrator.py` | Anthropic tool-calling loop; intent→tools→explanation |
| Agent | `agent/tools_schema.py` | Tool definitions + deterministic dispatch + region ranking |
| Agent | `agent/memory.py` | Conversation transcript + recent-airport/region focus |
| Data | `data_tools/base.py` | HTTP+retry, TTL cache, haversine, US region map |
| Data | `data_tools/airport_metadata.py` | OurAirports: resolution, region, runway count |
| Data | `data_tools/live_ops.py` | OpenSky: states snapshot + flight lists |
| Data | `data_tools/traffic.py` | Daily ops, long-haul share, YoY ops-growth proxy |
| Data | `data_tools/performance.py` | Congestion, capacity proxy; delay/load-factor gaps |
| Data | `data_tools/forecast.py` | Demand-vs-capacity gap (reads pinned FAA TAF snapshot; gap if unpinned) |
| Data | `data_tools/taf_snapshot.py` | Runtime read-only loader for versioned FAA TAF snapshots (§5) |
| Ingestion | `ingestion/taf_ingest.py` | Offline FAA TAF batch job → immutable versioned snapshot (§5) |
| Engine | `engine/dimensions.py` | Piecewise-linear subscoring + banding |
| Engine | `engine/rules.py` | Gates (cap/promote) + classification |
| Engine | `engine/decision_engine.py` | Orchestrates dims→composite→gates→result |
| Engine | `engine/config.yaml` | All weights, bands, gates, cutoffs, derivation knobs |
| Models | `models/schemas.py` | `Metric`, `AirportMetrics`, `DimensionScore`, `DecisionResult` |

## 4. Data sources (live, free, U.S.-focused)

| Source | Provides | Dimensions | Live API? |
|---|---|---|---|
| **OurAirports** (CSV) | metadata, IATA↔ICAO, coords, state/region, runway count | resolution, region filter, capacity proxy | ✅ fetched live (no key) |
| **OpenSky Network** | real-time states; historical flight lists | flight ops, congestion, long-haul share, growth proxy | ⚠️ states live anon; `/flights` needs free OAuth2 |
| **BTS T-100** | passengers/seats | capacity utilization (load factor) | ❌ bulk only → data gap |
| **BTS On-Time** | scheduled vs actual | delay rate | ❌ bulk only → data gap |
| **FAA TAF** | multi-year demand forecast | demand-vs-capacity gap | ❌ bulk/portal → data gap |

**Honest limitation, by design:** with only free *live* APIs, three of six dimensions (delay rate, capacity utilization, demand-vs-capacity gap) have no runtime feed. The system **never fabricates** them — it records data gaps and the engine reports reduced `coverage` (and may return *Insufficient Data*). `data_tools/forecast.py` and `performance.py` are the single wiring points if the firm later licenses a forecast feed or drops a cached BTS/TAF extract into `data/cache`.

**OpenSky access note:** OpenSky deprecated anonymous access to its `/flights` endpoints; they now require free OAuth2 client credentials (`OPENSKY_CLIENT_ID/SECRET`). `data_tools/live_ops.py` performs the client-credentials token flow and caches the token. Without credentials, the flight-derived dimensions (ops, congestion, long-haul, growth) become data gaps; the live states snapshot ("aircraft in area") still works anonymously.

## 5. FAA TAF data strategy (offline ingestion + versioned snapshots)

FAA Terminal Area Forecast (TAF) is an external, slow-moving dataset with **no live API** (see §4). Rather than query it at runtime, all TAF data is handled by an **offline ingestion pipeline** that produces immutable, versioned snapshots — preserving the system's determinism and reproducibility guarantees. This is the concrete design for the `data_tools/forecast.py` wiring point.

### 5.1 Ingestion flow

```
FAA TAF source → scheduled batch job → normalize & validate → versioned local snapshot → runtime read-only load
```

### 5.2 Ingestion policy

A scheduled batch job runs periodically (e.g., monthly) and:
- Downloads the latest FAA TAF dataset.
- Normalizes airport-level demand and capacity fields.
- Maps FAA identifiers to internal airport IDs (IATA/ICAO).
- Computes derived metrics (e.g., `demand_capacity_gap`).
- Writes the output as an immutable snapshot.

### 5.3 Versioning

Each ingestion produces a new immutable snapshot, regardless of whether upstream data changed:

```
taf_YYYY_MM.parquet      # e.g. taf_2026_06.parquet, taf_2026_07.parquet
```

Production systems **must pin an explicit version**; the `latest` alias is allowed only in development:

```yaml
data_version:
  taf_snapshot: "2026_06"
```

### 5.4 Runtime behavior

- A single pinned snapshot is loaded **once** into memory as a read-only DataFrame.
- All computations use this in-memory dataset.
- **No FAA APIs are called during inference.**

### 5.5 Failure & integrity guarantees

- If ingestion fails, the system retains the last valid snapshot (last-known-good fallback).
- If the identifier-mapping failure rate exceeds a defined threshold, the job **fails and does not publish** output.
- No partial or unvalidated dataset is ever exposed to runtime.

### 5.6 Guarantees

| Property | How it's achieved |
|---|---|
| Deterministic outputs | same snapshot → same decisions |
| Reproducibility | decisions tied to an explicit dataset version |
| No runtime external dependencies | TAF read from a local pinned snapshot |
| Safe failure behavior | last-known-good fallback; never publish partial data |

### 5.7 Implementation

| Piece | Where |
|---|---|
| Offline batch job (official FAA bulk file) | `ingestion/taf_ingest.py` — `python -m ingestion.taf_ingest --faa-download --period 2025 --forecast-year 2030` (downloads `APO100_TAF_Final_<year>.zip`, parses the real XLSX schema, scopes to scheduled-service airports) |
| Offline batch job (custom CSV extract) | `python -m ingestion.taf_ingest --input <raw.csv> --period 2026_06 --forecast-year <YYYY>` |
| Runtime read-only loader | `data_tools/taf_snapshot.py` (load-once, in-memory, never raises) |
| Dimension wiring | `data_tools/forecast.py` → `demand_capacity_gap` (snapshot value, else data gap) |
| Version pin | `data_version.taf_snapshot` in `engine/config.yaml` (`null` = no snapshot → data gap) |
| Snapshot store | `data/taf/taf_<period>.parquet` (generated, not committed) |

No snapshot is committed: with `taf_snapshot: null` the demand-vs-capacity dimension honestly reports a data gap (consistent with §4), and a real snapshot is produced per deployment from a licensed FAA TAF extract.

## 6. Deterministic recommendation methodology

Six dimensions, each scored 0–100, then weighted, gated, and classified. **All knobs live in `engine/config.yaml`.**

### 6.1 Dimensions and direction
| Dimension | Raw signal (live source) | Direction |
|---|---|---|
| Passenger growth | YoY flight-ops change (OpenSky proxy) | ↑ better |
| Flight congestion | daily ops ÷ est. daily capacity | ↑ better (demand pressure) |
| Delay rate | % delayed >15 min (BTS — gap) | ↑ better (strain → need) |
| Long-haul share | % departures ≥2,400 km or intl | ↑ better (premium terminal value) |
| Capacity utilization | load factor (BTS — gap) | ↑ better |
| Demand-vs-capacity gap | (forecast − capacity)/capacity (FAA — gap) | ↑ better |

### 6.2 Scoring
- Each dimension maps raw value → subscore via a **piecewise-linear curve** (`dimensions[*].points`), clamped at the ends.
- `composite = Σ (normalized_weight_i × subscore_i)` over **available** dimensions; weights renormalize to the available set so a data gap doesn't silently zero a dimension.
- `coverage = Σ weight_i` over available dimensions (share of decision weight backed by real data — data coverage, not a statistical confidence).

### 6.3 Hard gates (override composite — pure code)
- **`no_demand_thesis`** — gap ≤ 0 AND utilization < 60% → **cap at Low Priority** (busy ≠ investable without unmet demand).
- **`shrinking_traffic`** — growth < 0 → **cap at Monitor**.
- **`acute_strain`** — congestion subscore ≥ 90 AND delay subscore ≥ 70 AND gap > 0 → **promote to Invest**.
- Gates whose required dimensions are unavailable are **skipped** and noted.

### 6.4 Classification
`Invest ≥ 75`, `Consider ≥ 60`, `Monitor ≥ 40`, else `Low Priority`. If available weight < `min_coverage_for_decision` (0.30) → **Insufficient Data** (refuse to classify).

### 6.5 Output
`DecisionResult` carries category, composite, coverage, every `DimensionScore`, `gates_fired`, plain-fact `reasons`, `assumptions`, `data_gaps`, `as_of`. This is the **only** thing the LLM sees for explanation.

### 6.6 Region ranking
`evaluate_region` evaluates each airport then sorts in code by (category priority, composite desc). The LLM never reorders.

## 7. Conversation / follow-ups

`Conversation` keeps the full transcript plus a small focus (recent airports/region). The Anthropic tool loop runs up to 8 tool rounds per turn, executing each tool deterministically and feeding results back as `tool_result` blocks, until the model produces a final narrated answer.

## 8. Main tradeoffs

1. **Live APIs vs authoritative bulk data** — we chose live (per requirement); the cost is that demand/delay/load-factor dimensions are gaps. Mitigated by explicit coverage + gap reporting and clean wiring points for later bulk integration.
2. **Transparency vs sophistication** — rules+weights are cruder than ML but auditable and tunable in YAML; mandated by "no LLM scoring."
3. **Flight-ops proxy vs true passenger metrics** — OpenSky gives movements, not passengers; growth is a labelled proxy, and the system says so.
4. **Coverage vs reliability** — small airports have sparse data → *Insufficient Data* rather than a guess.
5. **Short live windows vs annual stability** — OpenSky windows are noisier than annual BTS; disclosed in assumptions.

## 9. Failure handling

Network/source failures never raise out of the data layer — they become unavailable `Metric`s. The engine degrades to fewer dimensions or *Insufficient Data*. The Streamlit layer catches `LLMNotConfigured` (missing key) and unexpected errors and shows them instead of crashing.

## 10. Extensibility

- New dimension → add a `Metric` field, a derivation in data tools, a curve + weight in `config.yaml`, and a unit test.
- New data source → add a module returning `Metric`s; wire into `build_airport_metrics`.
- Swap LLM provider → `orchestrator.py` (client + tool loop) is the main touch point; `agent/tools_schema.py` (tool/`input_schema` shape) and `agent/memory.py` (system prompt + `tool_result` message shape) currently use Anthropic's formats and would also need adapting.
