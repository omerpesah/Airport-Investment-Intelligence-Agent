# Architecture & Design — Airport Investment Intelligence Agent

A short companion to [`design.md`](design.md), focused on three questions:
**how scoring works**, **what we traded off**, and **where AI is (and isn't) used**.

The whole system rests on one principle:

```
User → Agent (LLM) → Data Tools → Deterministic Decision Engine → LLM Explanation
```

**The LLM handles language; pure code handles judgment.** A given data snapshot
always produces the same recommendation, because the recommendation is computed
by deterministic Python driven by [`engine/config.yaml`](engine/config.yaml) — not
by the model.

---

## 1. Scoring methodology

Each airport is scored on **six dimensions**, combined into a 0–100 composite,
adjusted by **hard gates**, then mapped to a category. Every number below lives in
`engine/config.yaml` — there are no magic numbers in engine code.

The composite measures **investment attractiveness from operational demand**, not
profitability: construction costs, concession revenue, and financing are
project-specific, private, and out of scope (see `design.md` §1).

### Dimensions (raw signal → direction)

| Dimension | Raw signal | Direction | Weight |
|---|---|---|---|
| Passenger growth | YoY flight-ops change (OpenSky proxy) | ↑ better | 0.20 |
| Flight congestion | daily ops ÷ est. daily capacity | ↑ better (demand pressure) | 0.20 |
| Delay rate | % delayed >15 min | ↑ better (strain → need) | 0.10 |
| Long-haul share | % departures ≥2,400 km or intl | ↑ better (premium terminal value) | 0.10 |
| Capacity utilization | seat load / gate utilization | ↑ better | 0.15 |
| Demand-vs-capacity gap | (forecast − capacity) / capacity | ↑ better | 0.25 |

### The four steps

1. **Subscore.** Each raw value maps to a 0–100 subscore through a
   **piecewise-linear curve** (`dimensions[*].points`), clamped at both ends.
   The curve encodes the "good/bad" shape directly, so analysts retune by editing
   points rather than touching code.
2. **Composite.** `composite = Σ (normalized_weightᵢ × subscoreᵢ)` over the
   **available** dimensions. Weights renormalize to whatever data is present, so a
   missing dimension doesn't silently count as zero.
3. **Hard gates** (applied after the composite, override it):
   - `no_demand_thesis` — gap ≤ 0 **and** utilization < 60% → **cap at Low Priority**
     (a busy airport isn't investable without unmet demand).
   - `shrinking_traffic` — growth < 0 → **cap at Monitor**.
   - `acute_strain` — congestion ≥ 90 **and** delay ≥ 70 **and** gap > 0 →
     **promote to Invest** (fundable, acute strain).
   - A gate is **skipped** if its required dimensions are unavailable.
4. **Classify.** `Invest ≥ 75`, `Consider ≥ 60`, `Monitor ≥ 40`, else `Low Priority`.

### Data sufficiency
`coverage` = share of total decision weight backed by real data. If available
weight < `min_coverage_for_decision` (0.30), the engine refuses to classify and
returns **Insufficient Data** rather than guessing. Region ranking is also pure
code: `evaluate_region` sorts by (category priority, composite) — the LLM never
reorders.

The full result (`DecisionResult`) carries the category, composite, coverage,
every subscore, which gates fired, plain-fact reasons, assumptions, and data gaps.

---

## 2. Key tradeoffs

| Tradeoff | Choice & why | Cost / mitigation |
|---|---|---|
| **Live APIs vs. authoritative bulk data** | Use free *live* sources (per requirement). | Delay rate, load factor, and FAA forecast have no live API → reported as **data gaps**, never fabricated. Clean wiring points (`forecast.py`, `performance.py`) for later bulk integration. |
| **Transparency vs. sophistication** | Rules + weights in YAML, not ML. | Cruder than a learned model, but **auditable, testable, and tunable** by analysts. Golden tests pin behavior so edits are visible. |
| **Flight-ops proxy vs. true passenger counts** | OpenSky gives aircraft movements, not enplanements. | Growth is a **labelled proxy**; the system says so in assumptions. |
| **Coverage vs. forced answer** | Refuse below 30% coverage. | Small/sparse airports return *Insufficient Data* instead of a misleading score. |
| **Short live windows vs. annual stability** | OpenSky lookback is days, not years. | Noisier than annual BTS data; disclosed in assumptions. |
| **Determinism vs. live freshness (FAA TAF)** | Offline ingestion → immutable **versioned snapshots**, pinned in config. | No runtime FAA dependency; reproducible decisions tied to an explicit dataset version (last-known-good on ingestion failure). |

---

## 3. Where & how AI is used

The LLM (Anthropic Claude, `agent/orchestrator.py`) is a **language and
orchestration layer only**. It does exactly four things:

1. **Understand intent** — parse the analyst's natural-language question.
2. **Select & call tools** — choose which deterministic tools to run and with what
   arguments, over a tool-calling loop (up to 8 rounds per turn).
3. **Explain results** — narrate the engine's structured JSON into clear, sober
   prose: answer, why, assumptions, coverage/data limits.
4. **Handle follow-ups** — resolve "compare it to SFO" / "why so low?" against the
   running transcript and recent-airport/region focus.

### What the AI must never do
Enforced by **both** the system prompt and by construction (it has no tool that
returns a score it didn't get from the engine):

- Invent, estimate, or alter any number, score, percentage, ranking, or category.
- Decide an airport's category — only `evaluate_airport` / `compare_airports` /
  `evaluate_region` produce categories, reported verbatim.
- Rank airports — ranking happens in code.
- Fill in a metric the tools reported as a data gap.

### Why this boundary matters
Investment recommendations must be **reproducible, auditable, and testable**.
Because the model never produces a score — it only narrates JSON the engine
emits — it **cannot hallucinate a recommendation**. The data tools and decision
engine run with **no API key at all**; only the explanation layer needs the model.

---

*See [`design.md`](design.md) for full component architecture, data sources, and
the FAA TAF ingestion strategy, and [`evaluation.md`](evaluation.md) for how
correctness is judged.*
