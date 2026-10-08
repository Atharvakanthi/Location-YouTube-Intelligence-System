"""
LLM client wrappers for two DIFFERENT cascades (see sentiment.py /
categorize.py for the exact ordering each uses):

  SENTIMENT (Sarvam primary): sarvam -> groq -> gemini -> nvidia
  CATEGORIZE (Groq primary):  groq -> gemini -> nvidia -> ollama_cloud

Every provider is pooled across up to 3 accounts. Account state (which accounts are
currently dead/cooling down) lives in llm_accounts.py, generalized
across all providers instead of one hand-named global per provider.

Every other model is pinned to an exact string, deliberately never a
"-latest"/default alias: free-tier lite model names get retired or
silently repointed without notice (gemini-flash-lite-latest already
404s for new keys; a repointed alias with a different quota is exactly
the kind of failure a pin avoids). See MODEL_VERSION history / run
notes before ever changing one of these strings.
"""

import os
import json
import time

from groq import Groq
from google import genai
from openai import OpenAI

from social_intel.analysis import llm_accounts, sarvam_client, ollama_cloud_client

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"


def _load_accounts(prefix: str, max_accounts: int = 3) -> list[str]:
    """Reads {PREFIX}_1..{PREFIX}_{max_accounts} from the environment,
    skipping unset/blank entries -- so a provider with fewer keys
    configured (e.g. 2 not 3) naturally gets a smaller pool
    with no special-casing. .strip() guards against a stray trailing
    space in a copy-pasted key (seen once in a real .env)."""
    keys = []
    for i in range(1, max_accounts + 1):
        val = os.environ.get(f"{prefix}_{i}")
        if val and val.strip():
            keys.append(val.strip())
    return keys


ACCOUNTS: dict[str, list[str]] = {
    "groq": _load_accounts("GROQ_API_KEY"),
    "gemini": _load_accounts("GEMINI_API_KEY"),
    "nvidia": _load_accounts("NVIDIA_API_KEY"),
    "sarvam": _load_accounts("SARVAM_API_KEY", max_accounts=5),
    "ollama_cloud": _load_accounts("OLLAMA_CLOUD_API_KEY"),
}

# Pinned models -- see module docstring on why these are exact strings,
# never aliases. Same model used for every account of a given provider.
GROQ_MODEL = "openai/gpt-oss-120b"  # llama-3.3-70b-versatile was decommissioned
                                      # 2026-08-16 (Groq's own deprecation email +
                                      # console.groq.com/docs/deprecations) -- every
                                      # call 404'd "model_not_found" on all 3
                                      # accounts. gpt-oss-120b is Groq's documented
                                      # free-tier replacement (the other option they
                                      # list, qwen/qwen3.6-27b, has no published
                                      # free-tier limits -- paid-only, ruled out by
                                      # this project's free-tier-only constraint).
                                      # Confirmed live on all 3 accounts: no billing
                                      # error, valid structured JSON against both the
                                      # real sentiment and categorize batch prompts,
                                      # reasoning_effort="low" accepted (~7-9
                                      # reasoning tokens, sub-50ms) -- see
                                      # GROQ_REASONING_EFFORT below.
GROQ_REASONING_EFFORT = "low"  # gpt-oss models support variable reasoning depth;
                                 # classification tasks here don't need multi-step
                                 # reasoning. Confirmed live: accepted by the API,
                                 # correct JSON still comes back, minimal reasoning
                                 # token spend.
GEMINI_MODEL = "gemini-3.5-flash-lite"  # NOT gemini-2.5-flash-lite (the original
                                          # pin) -- confirmed via this project's own
                                          # Part F smoke test that 2.5-flash-lite
                                          # now 404s "no longer available to new
                                          # users" on all 3 configured accounts,
                                          # despite still appearing in models.list().
                                          # 3.5-flash-lite is the current stable
                                          # (non-preview) successor lite tier,
                                          # confirmed live-callable on account 1
                                          # and still free-tier (~1,000 RPD/15 RPM,
                                          # same shape GEMINI_SLEEP_SECONDS was
                                          # already paced for) as of this pass.
NVIDIA_MODEL = "meta/llama-3.1-8b-instruct"  # the ONLY NVIDIA model confirmed
                                               # working in this project's smoke
                                               # test -- 70b timed out, Nemotron
                                               # 404'd. Do not substitute a
                                               # "bigger sounding" model without
                                               # a fresh smoke test.
BATCH_SIZE = 25

SLEEP_SECONDS = {
    "groq": 2.5,
    "gemini": 4.5,          # Gemini free tier for flash-lite is 15 RPM -- 4s is
                              # the hard floor, 4.5s leaves headroom.
    "nvidia": 1.7,           # ~40 RPM community-observed ceiling, shared across
                              # all models on the key.
    "sarvam": 2.0,           # no published RPM found for the pay-per-use tier --
                              # conservative default, tighten from real 429s.
    "ollama_cloud": 2.0,     # same reasoning as sarvam.
}
DEFAULT_SLEEP_SECONDS = 2.0


def build_cascade(provider_order: list[str]) -> list[str]:
    """Expands each provider in order into ALL of its currently-
    configured accounts' client-names (account order preserved), so a
    provider's whole pool is exhausted before the cascade moves to the
    next provider -- see Part A.2 of the rotation spec. Providers with
    zero configured accounts (e.g. a key never set) contribute nothing
    and are silently skipped, same as any other empty pool."""
    names = []
    for provider in provider_order:
        for idx in range(len(ACCOUNTS.get(provider, []))):
            names.append(llm_accounts.client_name(provider, idx))
    return names


def next_live_tier(cascade: list[str], start_index: int = 0) -> tuple[str, int] | None:
    """Returns (client_name, position_in_cascade) for the first tier at
    or after start_index whose account isn't currently dead/cooling
    down, or None if the cascade is exhausted from that point."""
    for i in range(start_index, len(cascade)):
        provider, account_idx = llm_accounts.parse_client_name(cascade[i])
        if not llm_accounts.is_dead(provider, account_idx):
            return cascade[i], i
    return None


def assert_cascade_configured(cascade: list[str], cascade_name: str) -> None:
    """Fails loudly if a cascade has ZERO tiers -- i.e. every provider it
    was built from had an empty account pool at import time. This is
    distinct from "every account is currently dead/cooling down" (a
    legitimate runtime state that should just thin-flag the affected
    items and move on): an empty cascade means the calling process never
    had any provider credentials loaded in the first place, which is a
    silent no-op, not a thin-flag-worthy outcome.

    Root cause this guards against (Coorg run si_coorg_youtube_
    20260819T074614Z, 2026-08-19): the run was interrupted mid-sentiment
    by a disk I/O error, then completed manually via a direct
    run_sentiment_pass()/run_categorize_pass() call in a process that
    never loaded the .env provider keys (ACCOUNTS built empty for every
    provider at that process's import time, since ACCOUNTS/the cascades
    are computed once, at import). With no live tiers, every remaining
    item silently thin-flagged with NO error printed anywhere -- 50,020
    sentiment + 4,101 categorize records lost with zero diagnostic
    trail, only reconstructable after the fact from model_version ==
    '..._no_primary_available' / thin_reasons ==
    'all_cascade_tiers_failed_or_unavailable' on every affected doc.
    Call this once, before doing any work, so that scenario raises
    immediately instead of writing garbage."""
    if not cascade:
        raise RuntimeError(
            f"{cascade_name} is empty -- no LLM provider accounts are configured in "
            f"this process's environment. This almost always means load_dotenv() "
            f"either wasn't called, was called AFTER importing "
            f"social_intel.analysis.llm_clients (ACCOUNTS/cascades are built once, "
            f"at import time), or couldn't find the repo's .env from this process's "
            f"working directory. Fix the environment, don't catch this -- a silently "
            f"empty cascade thin-flags every item it touches with no error trail."
        )


SENTIMENT_CASCADE = build_cascade(["sarvam", "groq", "gemini", "nvidia"])
# categorize.py already tries groq account 0 as an explicit "primary"
# step before consulting this cascade (mirrors the pre-refactor shape,
# where "groq" and "groq_2" were separate named tiers) -- so this
# cascade covers groq's REMAINING accounts, then the rest of the
# providers in order.
CATEGORIZE_FALLBACK_CASCADE = build_cascade(["groq"])[1:] + \
    build_cascade(["gemini", "nvidia", "ollama_cloud"])
# All configured Gemini accounts, for categorize.py's positive-
# relevance confirmation step (tries each until one answers).
CONFIRMATION_ACCOUNTS = build_cascade(["gemini"])


def _is_gemini_daily_quota_message(message: str) -> bool:
    lowered = message.lower()
    return "perday" in lowered.replace(" ", "") or "requests per day" in lowered


def _is_groq_model_not_found_message(message: str) -> bool:
    """A 404 for a decommissioned/renamed model is a dead end for the rest
    of this process -- the model name isn't coming back within one run,
    so retrying it every batch just wastes a call + the SLEEP_SECONDS
    pacing on an account that was never actually rate-limited. Confirmed
    live via scripts/smoke_test_accounts.py against llama-3.3-70b-versatile
    after its 2026-08-16 decommission: 'model_not_found' / 'does not
    exist'. Without this, next_live_tier() keeps returning this account as
    "live" forever (is_dead() never flips), exactly the silent-waste
    pattern _is_sarvam_insufficient_credit_message's docstring already
    warns about for a different provider."""
    lowered = message.lower()
    return "model_not_found" in lowered or "does not exist or you do not have access" in lowered


def _is_tpd_exhausted_message(message: str) -> bool:
    """Distinguishes a daily-token-budget 429 from a transient RPM-style
    rate limit -- both are 429s, but only the TPD one is a dead end for
    the rest of today. Matches the exact phrasing seen in real Groq
    responses ("tokens per day (TPD)")."""
    lowered = message.lower()
    return "tokens per day" in lowered or "tpd" in lowered


def _is_ollama_cloud_rate_limited_message(message: str) -> bool:
    lowered = message.lower()
    return "429" in lowered or "rate limit" in lowered or "too many requests" in lowered


def _is_sarvam_insufficient_credit_message(message: str) -> bool:
    """A 402 means the account's pay-per-use credit (the ~Rs 100 free
    balance -- see sarvam_client.py's module docstring) is exhausted --
    a dead end for the rest of this process the same way Groq's TPD or
    Gemini's RPD are, not a transient error worth retrying next batch.
    Without this, next_live_tier() keeps returning a drained account as
    "live" forever, so every subsequent batch wastes a call on it
    before falling through to the next cascade tier -- confirmed via a
    live diagnostic (scripts/diagnose_sarvam_latency.py) during the
    Chikmagalur run-2 investigation."""
    lowered = message.lower()
    return "402" in lowered or "payment required" in lowered or "insufficient" in lowered


# --- Thin back-compat wrappers -- categorize.py/sentiment.py/tests import
# these by name; keeping the names stable avoids unrelated churn there.
def groq_daily_limit_exhausted() -> bool:
    return llm_accounts.is_dead("groq", 0)


def groq_2_daily_limit_exhausted() -> bool:
    return llm_accounts.is_dead("groq", 1)


def gemini_daily_limit_exhausted() -> bool:
    return llm_accounts.is_dead("gemini", 0)


def gemini_2_daily_limit_exhausted() -> bool:
    return llm_accounts.is_dead("gemini", 1)


_client_cache: dict[tuple[str, int], object] = {}


def _groq_client_for(idx: int) -> Groq:
    key = ("groq", idx)
    if key not in _client_cache:
        _client_cache[key] = Groq(api_key=ACCOUNTS["groq"][idx])
    return _client_cache[key]


def _gemini_client_for(idx: int) -> genai.Client:
    key = ("gemini", idx)
    if key not in _client_cache:
        _client_cache[key] = genai.Client(api_key=ACCOUNTS["gemini"][idx])
    return _client_cache[key]


def _nvidia_client_for(idx: int) -> OpenAI:
    key = ("nvidia", idx)
    if key not in _client_cache:
        # Explicit timeout + no retries: an unresolvable model on this
        # endpoint has been observed to hang rather than fail fast.
        _client_cache[key] = OpenAI(
            base_url=NVIDIA_BASE_URL, api_key=ACCOUNTS["nvidia"][idx], timeout=20.0, max_retries=0,
        )
    return _client_cache[key]


# NVIDIA NIM's hosted functions have been observed to go DEGRADED
# server-side (confirmed via a real "DEGRADED function cannot be
# invoked" response in this project's own Part F smoke test, alongside
# plain timeouts on other accounts hitting the same model) -- NVIDIA
# contributed the largest single share of categorize fallback
# resolutions in the last real run, so this tier is worth making
# resilient rather than just hoping a transient outage clears on its
# own before the next run.
NVIDIA_TEST_PROMPT = "Say OK"  # trivial, cheap probe -- used only to
                                 # confirm a candidate model is actually
                                 # callable right now, not just present
                                 # in the catalog listing. Catalog
                                 # presence is NOT proof of usability --
                                 # this project's Gemini incident this
                                 # same session (gemini-2.5-flash-lite
                                 # still listed via models.list() but
                                 # 404ing on every real call) is exactly
                                 # the failure mode this guards against.

# Confirmed broken on this account in an earlier probe (see module
# history) -- meta/llama-3.3-70b-instruct timed out, and
# nvidia/llama-3.1-nemotron-70b-instruct 404'd. Never retried as
# fallback candidates even if they reappear in the live catalog listing.
NVIDIA_KNOWN_BROKEN_MODELS = {
    "meta/llama-3.3-70b-instruct",
    "nvidia/llama-3.1-nemotron-70b-instruct",
}

_nvidia_model_cache: dict[int, str | None] = {}


def _nvidia_model_actually_works(client: OpenAI, model_id: str) -> bool:
    try:
        client.chat.completions.create(
            model=model_id, messages=[{"role": "user", "content": NVIDIA_TEST_PROMPT}], max_tokens=5,
        )
        return True
    except Exception:
        return False


def _resolve_nvidia_model_for(client: OpenAI, idx: int) -> str | None:
    # Primary: NVIDIA_MODEL, proven working across multiple prior smoke
    # tests -- tried first, before ever consulting the catalog.
    if _nvidia_model_actually_works(client, NVIDIA_MODEL):
        return NVIDIA_MODEL

    print(f"[llm_clients] NVIDIA primary model {NVIDIA_MODEL} unavailable on "
          f"account {idx + 1} -- querying live catalog for a fallback.")
    try:
        models = client.models.list()
        available_ids = [m.id for m in models.data]
    except Exception as e:
        print(f"[llm_clients] Could not fetch NVIDIA model catalog (account {idx + 1}): {e}")
        return None

    candidates = [
        model_id for model_id in available_ids
        if model_id != NVIDIA_MODEL
        and model_id not in NVIDIA_KNOWN_BROKEN_MODELS
        and ("llama" in model_id.lower() or "mistral" in model_id.lower())
    ]
    for candidate in candidates:
        if _nvidia_model_actually_works(client, candidate):
            print(f"[llm_clients] NVIDIA fallback model {candidate} confirmed working "
                  f"on account {idx + 1}.")
            return candidate

    print(f"[llm_clients] No working NVIDIA model found for account {idx + 1} "
          f"(primary + all catalog candidates unavailable).")
    return None


def resolve_nvidia_model(idx: int = 0) -> str | None:
    """Query the live catalog
    for the given account and pick a usable model, cached per-account
    for the life of the process. Differs in one deliberate way -- a
    candidate must actually respond to a real trivial call
    (NVIDIA_TEST_PROMPT), not just appear in the catalog listing,
    before it's trusted. Returns None if nothing usable is found,
    which callers must treat as 'NVIDIA unavailable this run' rather
    than crashing."""
    if idx not in _nvidia_model_cache:
        _nvidia_model_cache[idx] = _resolve_nvidia_model_for(_nvidia_client_for(idx), idx)
    return _nvidia_model_cache[idx]


def _build_sentiment_prompt(comments: list[str]) -> str:
    numbered = "\n".join(f"{i}. {c}" for i, c in enumerate(comments))
    return f"""You are classifying YouTube comments about a location in India for sentiment.
Comments may mix English with romanized Kannada or other Indian languages.

For each numbered comment, return its sentiment. Respond ONLY with a JSON array,
no other text, in this exact form:
[{{"index": 0, "label": "positive|negative|neutral|mixed", "confidence": "low|medium|high"}}, ...]

Comments:
{numbered}"""


def _build_category_prompt(title: str, description: str, sample_comments: list[str],
                            categories: list[str]) -> str:
    comments_block = "\n".join(f"- {c}" for c in sample_comments[:10])
    categories_block = ", ".join(categories)  # includes "off_topic" -- see config/locations.yaml
    return f"""You are checking whether a YouTube video is genuinely about a specific \
location in India, and if so, what category of content it is.

Title: {title}
Description: {description[:500]}
Sample comments:
{comments_block}

Allowed categories (choose exactly one): {categories_block}

Respond ONLY with JSON, no other text, in this exact form:
{{"is_relevant": true|false, "category": "<one of the allowed categories above>", "themes": ["theme1", ...], "keywords": ["keyword1", ...]}}

Rules:
- If the post is NOT genuinely about the location, set is_relevant to false and category to "off_topic".
- If it IS about the location, set is_relevant to true and category to the single best-fitting
  category from the list (never "off_topic" in that case).
- category must be EXACTLY one of the allowed category strings above — no new categories, no variations.
- themes should be broad free-form descriptors (max 6). keywords should be specific terms/places/things
  mentioned (max 10)."""


CATEGORIZE_BATCH_SIZE = 15
BATCHED_SAMPLE_COMMENTS = 3  # reduced from 10 (per-entity) to control batch prompt size


def _build_category_batch_prompt(entities: list[tuple[str, str, list[str]]],
                                   categories: list[str]) -> str:
    categories_block = ", ".join(categories)
    blocks = []
    for i, (title, description, comments) in enumerate(entities):
        comments_block = "\n".join(f"    - {c}" for c in comments) or "    (none)"
        blocks.append(
            f"{i}. Title: {title}\n   Description: {description[:500]}\n   Sample comments:\n{comments_block}"
        )
    entities_block = "\n\n".join(blocks)
    return f"""You are checking whether each of the following YouTube videos is genuinely \
about a specific location in India, and if so, what category of content it is.

Allowed categories (choose exactly one per post): {categories_block}

Posts:
{entities_block}

Respond ONLY with a JSON array, no other text, one object per post, index-matched to the \
numbers above, in this exact form:
[{{"index": 0, "is_relevant": true|false, "category": "<one of the allowed categories above>", \
"themes": ["theme1", ...], "keywords": ["keyword1", ...]}}, ...]

Rules:
- If a post is NOT genuinely about the location, set is_relevant to false and category to "off_topic".
- If it IS about the location, set is_relevant to true and category to the single best-fitting \
category from the list (never "off_topic" in that case).
- category must be EXACTLY one of the allowed category strings above — no new categories, no variations.
- themes should be broad free-form descriptors (max 6). keywords should be specific terms/places/things \
mentioned (max 10)."""


def classify_category_batch(entities: list[tuple[str, str, list[str]]], categories: list[str],
                              client_name: str = "groq", run_id: str | None = None) -> list[dict] | None:
    """entities is a list of (title, description, sample_comments) tuples.
    Returns a list of {index, is_relevant, category, themes, keywords}
    dicts, or None if the call failed / response couldn't be parsed."""
    prompt = _build_category_batch_prompt(entities, categories)
    return _call_llm_json(prompt, client_name, run_id=run_id)


def _call_llm_json(prompt: str, client_name: str, run_id: str | None = None):
    """Shared low-level call: sends prompt to the given provider
    account, parses the JSON response, and paces itself afterward
    regardless of success or failure (a failed call still counts
    against the provider's rate-limit window). Returns the parsed JSON
    (list or dict depending on the prompt) or None if the call failed /
    didn't parse. run_id is only used by providers that track real
    spend (currently just Sarvam) -- every other provider ignores it."""
    provider, idx = llm_accounts.parse_client_name(client_name)
    try:
        if provider == "groq":
            client = _groq_client_for(idx)
            resp = client.chat.completions.create(
                model=GROQ_MODEL, messages=[{"role": "user", "content": prompt}], temperature=0,
                reasoning_effort=GROQ_REASONING_EFFORT,
            )
            raw = resp.choices[0].message.content

        elif provider == "gemini":
            client = _gemini_client_for(idx)
            resp = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
            raw = resp.text

        elif provider == "nvidia":
            model_id = resolve_nvidia_model(idx)
            if not model_id:
                return None
            client = _nvidia_client_for(idx)
            resp = client.chat.completions.create(
                model=model_id, messages=[{"role": "user", "content": prompt}], temperature=0,
            )
            raw = resp.choices[0].message.content

        elif provider == "sarvam":
            raw = sarvam_client.call_sarvam(
                ACCOUNTS["sarvam"][idx], prompt, run_id=run_id, account_label=f"account_{idx + 1}",
            )

        elif provider == "ollama_cloud":
            client = ollama_cloud_client.client_for(idx, ACCOUNTS["ollama_cloud"][idx])
            resp = client.chat.completions.create(
                model=ollama_cloud_client.OLLAMA_CLOUD_MODEL,
                messages=[{"role": "user", "content": prompt}], temperature=0,
            )
            raw = resp.choices[0].message.content

        else:
            raise ValueError(f"Unknown provider: {provider}")

        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.strip("`").lstrip("json").strip()
        return json.loads(raw)

    except Exception as e:
        msg = str(e)
        if provider == "groq" and _is_tpd_exhausted_message(msg):
            llm_accounts.mark_dead("groq", idx)
            print(f"[llm_clients] Groq (account {idx + 1}) daily token budget (TPD) confirmed "
                  f"exhausted via real API response — subsequent calls this run skip this account: {e}")
        elif provider == "groq" and _is_groq_model_not_found_message(msg):
            llm_accounts.mark_dead("groq", idx)
            print(f"[llm_clients] Groq (account {idx + 1}) model {GROQ_MODEL!r} confirmed "
                  f"not found/decommissioned via real API response — subsequent calls this run "
                  f"skip this account: {e}")
        elif provider == "gemini" and _is_gemini_daily_quota_message(msg):
            llm_accounts.mark_dead("gemini", idx)
            print(f"[llm_clients] Gemini (account {idx + 1}) daily free-tier request budget "
                  f"confirmed exhausted via real API response — subsequent calls this run skip "
                  f"this account: {e}")
        elif provider == "ollama_cloud" and _is_ollama_cloud_rate_limited_message(msg):
            llm_accounts.mark_dead(
                "ollama_cloud", idx, cooldown_seconds=ollama_cloud_client.OLLAMA_CLOUD_COOLDOWN_SECONDS,
            )
            # Routine/expected for this provider, per Part D -- not an alarm-level log.
            print(f"[llm_clients] Ollama Cloud (account {idx + 1}) rate-limited, cooling down "
                  f"for {ollama_cloud_client.OLLAMA_CLOUD_COOLDOWN_SECONDS}s (expected for this "
                  f"provider — no SLA, session/weekly quota resets): {e}")
        elif provider == "sarvam" and _is_sarvam_insufficient_credit_message(msg):
            llm_accounts.mark_dead("sarvam", idx)
            print(f"[llm_clients] Sarvam (account {idx + 1}) credit exhausted (402 Payment "
                  f"Required) confirmed via real API response — subsequent calls this run "
                  f"skip this account: {e}")
        else:
            print(f"[llm_clients] {client_name} call failed: {e}")
        return None

    finally:
        time.sleep(SLEEP_SECONDS.get(provider, DEFAULT_SLEEP_SECONDS))


def classify_sentiment_batch(comments: list[str], client_name: str = "sarvam",
                              run_id: str | None = None) -> list[dict] | None:
    """Returns a list of {index, label, confidence} dicts, or None if the
    call failed / response couldn't be parsed. Callers are responsible
    for thin-flagging on None — this function never guesses."""
    prompt = _build_sentiment_prompt(comments)
    return _call_llm_json(prompt, client_name, run_id=run_id)


def classify_category(title: str, description: str, sample_comments: list[str],
                       categories: list[str], client_name: str = "groq",
                       run_id: str | None = None) -> dict | None:
    """Returns {is_relevant, category, themes, keywords}, or None if the
    call failed / response couldn't be parsed. categories comes from the
    location's config (config/locations.yaml) — never hardcoded here."""
    prompt = _build_category_prompt(title, description, sample_comments, categories)
    return _call_llm_json(prompt, client_name, run_id=run_id)


CONFIDENCE_MAP = {"low": 0.4, "medium": 0.7, "high": 0.9}
