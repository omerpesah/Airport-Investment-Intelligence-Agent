# 🛫 Airport Investment Intelligence Agent

An agent that helps a firm investing in **U.S. airport terminal expansion /
modernization** identify attractive airports from **operational demand signals**.

It answers natural-language questions and follow-ups, but **all investment
judgment is deterministic code** — the LLM only understands intent, picks tools,
and explains results. It never scores, ranks, or recommends.

```
User → Agent (LLM) → Data Tools → Deterministic Decision Engine → LLM Explanation
```

## Why this split

Investment recommendations must be reproducible and auditable. The same data
snapshot always yields the same recommendation because the engine is pure Python
driven by `engine/config.yaml`. The LLM is handed the engine's structured result
and is forbidden (by system prompt and by construction) from changing any number.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env          # add your OPENAI_API_KEY
streamlit run app.py
```

The chat layer needs `OPENAI_API_KEY`. The **data tools + engine run without a
key**:

```bash
python -c "from data_tools import build_airport_metrics; \
from engine.decision_engine import evaluate; \
print(evaluate(build_airport_metrics('ANC')).model_dump_json(indent=2))"

pytest -q                     # engine unit + golden tests (no key, no network)
```

## Example questions

- Which airports in New England are strong candidates for terminal expansion?
- Compare LAX and SNA congestion levels.
- What percentage of flights from ANC are long-haul?
- What is the unmet flight demand at SFO and why?

## Decision engine

Six dimensions → 0–100 subscores → weighted composite → hard gates →
category (**Invest / Consider / Monitor / Low Priority / Insufficient Data**).
Every weight, band, gate, and cutoff is in [`engine/config.yaml`](engine/config.yaml).
See [`design.md`](design.md) for methodology and [`evaluation.md`](evaluation.md)
for how correctness is judged.

## Data sources (live, free)

- **OurAirports** — metadata, IATA↔ICAO, region, runway count. No key.
- **OpenSky Network** — live states snapshot (no key) + flight lists (free
  OAuth2 account) → ops, congestion, long-haul share, growth proxy.

### About OpenSky credentials
OpenSky deprecated anonymous access to its `/flights` endpoints; they now require
**free OAuth2 client credentials**. Register at
[opensky-network.org](https://opensky-network.org), create an API client, and set
`OPENSKY_CLIENT_ID` / `OPENSKY_CLIENT_SECRET` in `.env`. **Without them**, the
flight-derived metrics show as *data gaps* and the engine reports lower
coverage (often *Insufficient Data*) — it never fabricates values. The live
"aircraft currently in the area" snapshot still works without credentials.

### Honest limitation (by design)
**Delay rate, capacity utilization, and FAA demand forecast have no live public
API.** They are always reported as *data gaps*, never guessed.
`data_tools/forecast.py` and `performance.py` are the single wiring points for
later bulk-data (BTS / FAA TAF) integration.

### Corporate TLS
On networks that intercept TLS, set `AIA_CA_BUNDLE` to your root CA (recommended)
or `AIA_INSECURE_TLS=1` as a last resort. The tool layer reports a clear TLS
data-gap message rather than crashing.

## Project layout

```
app.py                  Streamlit chat UI
agent/                  LLM orchestration, tool schemas, conversation memory
data_tools/             Live data fetch + normalization (never raises)
engine/                 Deterministic scoring, rules, config.yaml
models/                 Pydantic schemas (the data/judgment contract)
tests/                  Engine unit + golden tests
design.md system_prompt.md evaluation.md
```
