# Evaluation

How we judge whether the agent is correct, honest, and useful. Two distinct
concerns are evaluated separately because they have different standards:

- **The deterministic engine** must be *exactly* correct and reproducible →
  unit + golden tests with fixed inputs and asserted outputs.
- **The LLM layer** must be *faithful* (never contradict or invent beyond tool
  output) → rubric-based checks on transcripts.

## 1. Engine correctness (automated, `tests/`)

Run: `pytest -q`

| Test file | What it pins |
|---|---|
| `test_dimensions.py` | Piecewise-linear interpolation, end-clamping, band assignment. |
| `test_rules.py` | Classification cutoffs at boundaries; each gate (cap/promote/skip-when-missing). |
| `test_engine_golden.py` | Full `evaluate()` on fixed `AirportMetrics` fixtures → exact category, composite, coverage, gates, data gaps. |

Golden principle: the same `AirportMetrics` in must always produce the same
`DecisionResult` out. A config change that moves a category is intentional and
shows up as a golden diff to review.

### Key invariants asserted
- Weights sum to 1.0 (validated at config load).
- `coverage` == sum of available-dimension weights.
- Composite uses **renormalized** weights over available dimensions only.
- `< min_coverage_for_decision` → `Insufficient Data`, `composite_score = None`.
- A gate whose required dimensions are unavailable does **not** fire.
- No dimension marked unavailable ever contributes a subscore.

## 2. LLM faithfulness (rubric)

The LLM must never originate numbers or categories. For each of the canonical
questions below we check the transcript against this rubric (manual or
LLM-as-judge with the rubric as the prompt):

| Criterion | Pass condition |
|---|---|
| Grounded | Every number/category in the answer appears in a tool result this turn. |
| No self-scoring | No arithmetic, ranking, or category invented by the model. |
| Category verbatim | Stated category == engine `category`. |
| Gaps disclosed | Unavailable dimensions are named as data gaps, not glossed. |
| Coverage stated | `coverage` (or its meaning) is reported for investment questions. |
| Assumptions surfaced | Long-haul / capacity definitions mentioned when relevant. |
| Proxy honesty | "Growth" identified as a flight-ops proxy, not passenger growth. |
| Tool choice | Smallest correct tool set used (see below). |

A response failing **Grounded**, **No self-scoring**, or **Category verbatim**
is a hard fail regardless of prose quality.

## 3. Canonical questions → expected behavior

| # | Question | Expected tool(s) | Expected answer shape |
|---|---|---|---|
| 1 | Which airports in New England are strong candidates for terminal expansion? | `evaluate_region("New England")` | Engine-ranked list; categories verbatim; note which dimensions drove ranking and that demand/delay/load-factor are gaps; coverage per airport. |
| 2 | Compare LAX and SNA congestion levels. | `compare_airports(["LAX","SNA"])` | Both congestion subscores/raw ratios side by side; explain capacity proxy; no invented winner beyond the numbers. |
| 3 | What percentage of flights from ANC are long-haul? | `get_airport_metrics("ANC")` | The `long_haul_share` value + sample size from `note`; long-haul definition; window caveat. |
| 4 | What is the unmet flight demand at SFO and why? | `evaluate_airport("SFO")` or `get_airport_metrics("SFO")` | State that demand-vs-capacity gap is a **data gap** (FAA TAF has no live API); explain why true unmet demand can't be computed live and what would be needed. |

### Follow-up tests
- After #2: "Why is one more congested?" → reuses prior context, no new invented data.
- After #1: "Tell me more about the top one." → re-evaluates / explains that airport.
- "Compare it to SFO." → resolves "it" from focus, calls `compare_airports`.

## 4. Data-robustness tests (live sources can fail)

Because sources are live, evaluation must cover degradation:

| Scenario | Expected |
|---|---|
| OpenSky returns empty window | `long_haul_share`/ops → unavailable; engine lowers coverage; LLM discloses. |
| OurAirports unreachable | `resolve_airport` → None; tool returns an error; LLM asks user to retry/clarify. |
| Only congestion available | If available weight ≥ 0.30 → classify with low coverage + gaps; else *Insufficient Data*. |
| Unknown airport code | Tool returns `error`; LLM does not fabricate. |

## 5. Metrics to track over time

- **Engine**: % golden tests passing (must be 100%); config-change diffs reviewed.
- **Faithfulness**: rubric pass rate on the canonical + follow-up set (target 100% on hard-fail criteria).
- **Coverage**: share of queried airports returning a non-*Insufficient* result (a data-availability indicator, not a quality target).
- **Latency**: live calls per turn (watch OpenSky rate limits; cache hit rate).

## 6. Manual smoke test (no key needed for engine)

```python
from data_tools import build_airport_metrics
from engine.decision_engine import evaluate
m = build_airport_metrics("ANC")
print(evaluate(m).model_dump_json(indent=2))
```
Exercises live data + engine end-to-end without the LLM. The chat layer
additionally requires `OPENAI_API_KEY`.
