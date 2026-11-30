# Location YouTube Intelligence System

**Question:** what does YouTube say about a place, who is saying it, and how do viewers respond, tracked over time for a set of micro-markets?

**Result:** run on Coorg, Chikmagalur and Sakleshpur, it produced 29,769 videos, about 1,700 channels and 202,794 scored comments. The aggregated findings are in the [live dashboard](https://atharvakanthi.github.io/dashboards/hill-markets.html).

**Run it:**

```bash
pip install -r requirements.txt
python run_pipeline.py --help       # see config/locations.yaml and the Setup section below
```

It is built for recurring, unattended runs and follows three rules: a false positive is worse than a false negative, archive rather than delete, and thin or uncertain data must look thin instead of being smoothed over.

## Architecture at a glance

```
config/locations.yaml  ──▶  run_pipeline.py  ──▶  LangGraph pipeline (sync)
                                                         │
        discover ──▶ enumerate ──▶ snapshot_stats ──▶ fetch_comments
                                                              │
                                                     detect_language
                                                              │
                                                        sentiment ──▶ theme ──▶ package_output
                                                              │
                                     data/social_intel.sqlite3
                                    (si_channels, si_entities, si_stat_snapshots,
                                     si_comments, si_analysis, si_runs)
```

### Why it's built this way

**Search is expensive and unreliable; used only to seed, never to enumerate.**
YouTube's `search.list` costs 100 units/call and, as of June 1, 2026, sits in
its own ~100-calls/day quota bucket separate from the general 10,000-unit
pool. A 2025 study (Efstratiou, IMC '25) also found search results are
non-deterministic; identical queries share only ~46% of results after 3
months. So search is used once to discover which YouTube *channels* cover a
location, written into `si_channels` with full provenance, and never
relied on again. Everything after that walks known channels via
`channels.list` + `playlistItems.list` + `videos.list`; 1 unit/call,
stable, and complete for a known channel. This is the delta/incremental
pattern: each run only fetches videos newer than the last-seen watermark
(`si_channels.last_enumerated_video_id`), so quota spend doesn't grow
with history, only with new uploads.

**Stats are snapshots, not history; so we snapshot repeatedly.**
A view count fetched today reflects the video's entire life, not its
trajectory. `si_stat_snapshots` is append-only: every run writes a new
snapshot rather than overwriting the last one. Run this repeatedly over
months and you get a
genuine growth curve. Upload frequency (`si_entities.published_at`
bucketed by month) is available immediately and answers a different
question, "is coverage of this place accelerating", the report
`social_intelligence_schema_design.md` covers why these are tracked
as two distinct signals.

**Sentiment/theme: tiered, multi-account, never silently confident.**
`analysis/sentiment.py` batches comments (25/call) to Sarvam (primary)
first, escalates anything low-confidence to the next live tier in a
4-tier cascade (Sarvam → Groq → Gemini → NVIDIA), and only
accepts a label when both agree or one is confidently available.
`analysis/categorize.py` runs a separate cascade for relevance/category
classification (Groq → Gemini → NVIDIA → Ollama Cloud, Groq
primary). Anything unresolved gets `thin_flag: true` in `si_analysis`
and is excluded from confident aggregates; the same discipline throughout. See **LLM providers** below for why the two
cascades differ and how the N-account pooling works.

**Language composition is measured, not assumed.**
`analysis/language_id.py` runs before any LLM sentiment call, using a
cheap local classifier (no API cost). This is what decides; with real
per-location data; whether a future fine-tuned code-mixed classifier
project is actually justified for a given market, instead of guessing.

**Quota governance is a first-class citizen.**
`social_intel/quota.py` tracks the search and general buckets
*separately* against `si_runs` documents, checked before every API call
that would spend quota. If the search bucket is exhausted mid-run, the
pipeline degrades to enumerating already-known channels rather than
failing outright.

## Repo layout

```
config/locations.yaml       Tracked markets - add a location here, no code change needed
run_pipeline.py              Entrypoint - what a scheduled task calls
social_intel/
  models.py                  Pydantic V2 schema - source of truth for every collection shape
  db.py                       Local SQLite connection (data/social_intel.sqlite3)
  sqlite_store.py              Storage engine -- pymongo-compatible surface, no service
  quota.py                    Generic per-platform, per-bucket quota ledger
  collectors/
    base.py                   Abstract PlatformCollector - implement this for a new platform
    registry.py                 Platform name -> collector class (the ONE place to register a new platform)
    youtube.py                   ID-based enumeration spine, free
  analysis/
    language_id.py             Cheap local language detection (runs first)
    llm_accounts.py             Generic per-(provider, account) dead/cooldown state
    llm_clients.py               Groq/Gemini/NVIDIA wrappers + cascade builder
    sarvam_client.py              Sarvam chat-completions wrapper (pay-per-use, cost-tracked)
    ollama_cloud_client.py         Ollama Cloud client (categorize's last resort)
    sentiment.py                 Tiered classification with thin-flagging
    categorize.py                 Relevance + category classification
    theme.py                      Theme/keyword extraction per video
  pipeline/
    state.py                    LangGraph state schema
    graph.py                     The 8-node sync pipeline
scripts/create_indexes.py    Run once to set up the database
```

## Platform

This project is **YouTube-only**. Collection goes through the
`PlatformCollector` interface (`collectors/base.py`) and one registry
(`collectors/registry.py`), so the pipeline itself is not tied to
YouTube's API shape, but no other platform is implemented.

```bash
python run_pipeline.py --location sakleshpur --platform youtube
```

YouTube access is genuinely free: ~100 search calls/day plus 10,000
general units/day, working out of the box with just `YOUTUBE_API_KEY_1`
(see `.env.example`). Search is used only to seed channel discovery;
everything after that walks known channels incrementally.

## LLM providers

Every provider is pooled across up to 3 accounts via numbered env vars
(`GROQ_API_KEY_1/2/3`, etc.; see `.env.example`). `llm_accounts.py`
tracks dead/cooldown state per `(provider, account_index)`; a provider
with fewer accounts configured (e.g. 2 instead of 3) just gets a
smaller pool automatically, no code change needed. Within a provider,
accounts are tried in order before falling through to the next
provider in the cascade; see `llm_clients.build_cascade()`.

**Two separate cascades**, because sentiment and categorize have
different volume/quality tradeoffs:

- **Sentiment** (comment classification, high volume): Sarvam → Groq →
  Gemini → NVIDIA. Sarvam is pay-per-use, so it's used where
  each call is cheap and batched (25 comments/call) rather than as
  categorize's last resort.
- **Categorize** (relevance + theme extraction, one call/entity): Groq
  → Gemini → NVIDIA → Ollama Cloud. Ollama Cloud has no SLA
  and session/weekly (not daily) quota resets, so it's deliberately
  last; only reached once every free-tier-forever provider has failed
  for that entity.

| Provider | Tier | Pinned model | Notes |
|---|---|---|---|
| Groq | Free | `openai/gpt-oss-120b`, `reasoning_effort="low"` | `llama-3.3-70b-versatile` was decommissioned 2026-08-16; this is Groq's documented free-tier replacement (the other option they list, `qwen/qwen3.6-27b`, is paid-only; ruled out by this project's free-tier-only constraint). Confirmed live on all 3 accounts against both the sentiment and categorize prompt shapes |
| Gemini | Free | `gemini-3.5-flash-lite` | Pinned explicitly; this project's own smoke test found `gemini-2.5-flash-lite` 404ing "no longer available to new users" on all 3 configured accounts despite still appearing in `models.list()`; a `-latest` alias has also been observed to silently repoint to a different model/quota |
| NVIDIA NIM | Free | `meta/llama-3.1-8b-instruct` | Only NVIDIA model confirmed working in this project's own smoke test (70B timed out, Nemotron 404'd) |
| Sarvam | **Pay-per-use** after ~₹100 free credit/account | `sarvam-105b` | Cost tracked into `si_runs.quota_cost_usd` |
| Ollama Cloud | Free, **no SLA** | `gemma4:31b-cloud` | Session(5h)/weekly(7d) quota resets, not a daily cap; any 429 gets a short 30-min cooldown, not a permanent dead-flag |

Model pins are deliberate, never default/`-latest` aliases; see each
provider's comment in `llm_clients.py`/`sarvam_client.py`/
`ollama_cloud_client.py` for why. Re-verify a pin (via
`scripts/smoke_test_accounts.py`) before changing it, rather than
guessing a "bigger sounding" replacement.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in numbered LLM provider keys + YOUTUBE_API_KEY_1/2/3
python scripts/create_indexes.py   # idempotent, safe to re-run
```

No database service to install or run -- storage is a local SQLite file
at `data/social_intel.sqlite3` (override with
`SOCIAL_INTEL_DB_PATH`), created automatically on first use.

## Running

```bash
python run_pipeline.py --location sakleshpur
```

Add a new market by adding an entry to `config/locations.yaml`; no
code changes required.

## Scheduling

Wire `run_pipeline.py --location <slug>` into the same Windows
Scheduled Task persistent worker pattern already running the scraper
platform. Not included in this repo since it's environment-specific to
that machine; this repo only needs a working Python invocation on a
schedule.

## What this deliberately does NOT do yet

- **No fine-tuned code-mixed sentiment classifier.** Deferred until the
  `detect_language` stage produces real data showing meaningful
  code-mixed volume for a given market. The `SentimentResult.method`
  field already reserves `"finetuned_classifier"` as a second value so
  adding it later is not a schema migration.
- **No dislike estimates.** YouTube removed public dislike counts in
  Dec 2021; `si_stat_snapshots.dislikes_estimate` exists in the schema
  for a future Return-YouTube-Dislike integration but is not
  implemented; every write currently sets it to `None`.
- **No persistent LangGraph checkpointer.** `si_runs.stages_completed`
  gives a lightweight "which stage did we reach" record, but a crash
  mid-node currently means re-running that node from scratch rather
  than resuming inside it. A `SqliteSaver`/similar checkpointer is a
  reasonable Stage 2 upgrade if this becomes a real problem in practice.
- **No automated Cloud Monitoring alerts.** `quota.py` prints
  warnings at 60%/85% thresholds to stdout; wiring these into an
  actual alert channel (Slack, email) is a follow-up, not yet built.
- **Confidence scores on sentiment are self-reported by the LLM**
  (low/medium/high, mapped to 0.4/0.7/0.9), not a calibrated
  probability from a trained model. This is a known approximation ,
  it's why the escalation/agreement logic between the sentiment
  cascade's primary tier and the next live tier exists as a check,
  rather than trusting any single provider's self-reported confidence
  alone.

## Verify before first real run

- Confirm current YouTube API quota figures in your own Cloud Console
  (Quotas tab); the ~100/day search cap and 10,000/day general pool
  are current as of this build but Google has changed quota policy
  before without much notice.
- Run `scripts/smoke_test_accounts.py` to confirm every configured
  account/model still resolves before a real run; free-tier model
  availability and Ollama Cloud's cloud-model
  catalog have both been observed to change without notice.
- Run `scripts/create_indexes.py` against a test database first if
  you want to sanity-check the time-series collection setup before
  touching the shared production cluster.
