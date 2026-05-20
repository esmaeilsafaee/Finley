# Finley

Subject-property identity engine for the Mevlo platform.

Two-engine pipeline: **Calla** fetches raw evidence from Zillow and Redfin in parallel using OpenAI's `web_search` tool; **Koa** reconciles the per-source evidence into a single canonical `ResolvedSubject` with per-field confidence levels and a conflict audit trail.

```
address
  └─▶ Calla ──┬── zillow record ──▶ Koa ──▶ ResolvedSubject
              └── redfin record ──▶
```

---

## Requirements

- Python 3.10+
- An OpenAI API key with access to `gpt-5.4` and the `web_search` tool

---

## Installation

```bash
# From the repo root — editable install (recommended for monorepo use)
pip install -e .

# Dependencies only (no install)
pip install -r requirements.txt
```

---

## Configuration

Copy the example env file and fill in your values:

```bash
cp Env/.env.example Env/.env
```

| Variable | Required | Default | Description |
|---|---|---|---|
| `OPENAI_API_KEY` | Yes | — | OpenAI key with `web_search` access |
| `S3_TRACES_BUCKET` | No | — | S3 bucket name for trace persistence |
| `AWS_REGION` | No | `us-west-1` | AWS region for S3 traces |
| `ENVIRONMENT_NAME` | No | `dev` | Propagated into trace metadata |
| `LOG_LEVEL` | No | `INFO` | `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` |
| `LOG_FORMAT` | No | `console` | `console` \| `json` |

Finley auto-loads `Env/.env` on import if the file exists. Callers that manage environment variables themselves can skip the `.env` file entirely.

---

## Usage

### One-shot (recommended)

```python
from finley import fetch_subject_specs_sync

result = fetch_subject_specs_sync("123 Main St, Nashville, TN 37201")
print(result["sqft"], result["sqft_confidence"])  # 1816  HIGH
```

### Async

```python
import asyncio
from finley import fetch_subject_specs

async def main():
    result = await fetch_subject_specs("123 Main St, Nashville, TN 37201")
    print(result["sqft"], result["sqft_confidence"])

asyncio.run(main())
```

### With caller-supplied fallback data

`caller_data` fills fields that neither Zillow nor Redfin returned. It does **not** override live source data.

```python
result = await fetch_subject_specs(
    "123 Main St, Nashville, TN 37201",
    caller_data={"sqft": 1800, "beds": 3},
)
```

### Low-level pipeline (Calla + Koa directly)

```python
import asyncio
from finley import Calla, Koa

async def main():
    async with Calla() as calla:
        calla_result = await calla.fetch("123 Main St, Nashville, TN 37201")

    subject = Koa().resolve(calla_result)
    print(subject)

asyncio.run(main())
```

### Address canonicalization only

Resolves sloppy address suffixes (`Oak Circle Dr` → `Oak Cir`) without doing the full per-source spec fetch. ~5–15s vs ~30–120s for a full fetch.

```python
from finley import canonicalize_address_sync

canonical, found = canonicalize_address_sync("247 Oak Circle Dr, Nashville, TN 37201")
# → ("247 Oak Cir, Nashville, TN 37201", True)
```

---

## ResolvedSubject fields

`fetch_subject_specs` / `fetch_subject_specs_sync` return a flat dict:

| Field | Type | Notes |
|---|---|---|
| `address` | `str` | Input address |
| `address_canonical` | `str` | Canonicalized form |
| `city`, `state`, `zip_code` | `str \| None` | Parsed from source records |
| `sqft` | `float \| None` | Above-grade living area |
| `sqft_source` | `str` | e.g. `redfin+zillow`, `zillow_only`, `redfin_disputed` |
| `sqft_confidence` | `str` | `HIGH` \| `MEDIUM` \| `LOW` \| `NONE` |
| `beds`, `baths`, `year_built` | `int/float \| None` | Same source/confidence pattern |
| `garage_spaces` | `int \| None` | `0` = confirmed no garage; `null` = not found |
| `lot_sqft` | `float \| None` | Lot area in sq ft |
| `property_subtype` | `str \| None` | `single_family` \| `manufactured` \| `condo` \| `townhouse` \| `multi_family` \| `other` |
| `subdivision` | `str \| None` | Neighborhood / community name |
| `last_sale_price` | `float \| None` | Most recent closed sale price |
| `last_sale_date` | `str \| None` | ISO `YYYY-MM-DD` |
| `last_sale_source` | `str` | Source that provided the most recent date |
| `zestimate` | `float \| None` | Zillow estimate only |
| `subject_specs_confidence` | `str` | Rollup: minimum confidence across all spec fields |
| `spec_conflicts` | `list` | One entry per LOW-confidence field |
| `resolution_meta` | `dict` | Timestamps, tolerances, Calla fetch metadata |

### Confidence levels

| Level | Meaning |
|---|---|
| `HIGH` | ≥2 sources agreed within tolerance |
| `MEDIUM` | Only 1 source returned a value |
| `LOW` | ≥2 sources disagreed beyond tolerance; winner = highest-priority source (Redfin > Zillow) |
| `NONE` | No source returned a value |

---

## Running tests

```bash
pip install pytest pytest-asyncio
pytest
```

---

## Smoke tests (live API — requires `OPENAI_API_KEY`)

```bash
# Calla only (raw per-source fetch)
python -m src.Calla "102 Sunnymeade Dr, Mt. Juliet, TN 37122"

# Calla + Koa end-to-end
python -m src.Koa "102 Sunnymeade Dr, Mt. Juliet, TN 37122"
```

---

## Architecture notes

- **Domain isolation:** each Calla source call uses OpenAI's `allowed_domains` filter so the model reads only from the target site. Cross-source contamination is structurally impossible.
- **Fault tolerance:** Calla never raises. If both sources fail, all spec fields are `None` with `NONE` confidence. Downstream engines always get a valid `ResolvedSubject`.
- **Circuit breaker:** after 5 consecutive OpenAI failures the circuit opens for 60s, blocking further calls to avoid quota exhaustion.
- **Rate limiter:** token-bucket limiter (10 req/s, 500 req/min) with exponential backoff on 429 responses.
- **Tracing (optional):** `RequestTracer` logs per-span timing, token usage, and raw model output to S3 when `S3_TRACES_BUCKET` is set.
