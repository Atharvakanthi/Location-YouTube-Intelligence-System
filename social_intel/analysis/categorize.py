"""
Relevance-confirm + categorize + theme/keyword extraction — one LLM
call per entity (Groq primary), with two DIFFERENT reasons Gemini
gets involved:

  1. CONFIRMATION: whenever Groq claims the entity IS relevant
     (category != "off_topic"), Gemini double-checks. This mirrors
     sentiment.py's tiering pattern, but the escalation trigger is
     different: sentiment escalates on LOW CONFIDENCE, this escalates
     on a POSITIVE relevance claim. Deliberate -- for a sales-dashboard
     category rollup, a false claim of relevance is the costly error
     (it pollutes the "this location has X homestays talked about"
     number), so positive claims get double-checked, not negative
     ones. A confident "this is off-topic" from Groq alone is trusted
     without spending a second call on it. Agreement here sets
     category_confirmed=True.

  2. FALLBACK: whenever Groq fails OUTRIGHT (429, timeout, unparseable
     -- nothing usable at all), the fallback cascade is tried
     PRIMARY attempt, not a confirmation -- there's nothing from Groq
     to confirm. If a fallback tier succeeds alone, that's a usable result
     (thin_flag=False) but NOT a confirmed one (category_confirmed
     stays False, since only one provider actually answered) --
     tagged "<tier>_fallback" in model_version so it's queryable.
     If every tier also fails, thin_flag fires as the final fallback.

category is constrained to the location's configured vocabulary
(config/locations.yaml `categories`, passed in via state — never
hardcoded here) plus the reserved "off_topic" value. themes/keywords
stay free-form as before — useful nuance beyond the fixed category.
"""

from datetime import datetime, timezone

from social_intel.db import get_db
from social_intel.analysis import llm_accounts
from social_intel.analysis.llm_clients import (
    classify_category_batch, groq_daily_limit_exhausted,
    CATEGORIZE_FALLBACK_CASCADE, CONFIRMATION_ACCOUNTS,
    CATEGORIZE_BATCH_SIZE, BATCHED_SAMPLE_COMMENTS, ACCOUNTS,
)

MODEL_VERSION = "llm-direct-v1-groq-gemini-categorize"


def _now():
    return datetime.now(timezone.utc)


def _valid_category(result: dict | None, categories: list[str]) -> str | None:
    """Returns the parsed category if it's exactly one of the allowed
    values, else None (treated as a failed parse, per spec — the model
    returning something outside the controlled vocabulary is not a
    value we can trust for a category rollup)."""
    if not result:
        return None
    category = result.get("category")
    if not isinstance(category, str) or category not in categories:
        return None
    return category


def _fetch_entity_inputs(db, entities: list[dict]) -> list[tuple[str, str, list[str]]]:
    inputs = []
    for e in entities:
        found = db["si_comments"].find({"platform_id": e["platform_id"]})
        # Real Cursor.limit() (sqlite_store.py) genuinely caps server-side;
        # this extra slice is a no-op there but guards any duck-typed find()
        # result that doesn't chain .limit() the same way.
        limit = getattr(found, "limit", None)
        comments = list(limit(BATCHED_SAMPLE_COMMENTS)) if callable(limit) else list(found)
        comment_texts = [c.get("text_original", "") for c in comments][:BATCHED_SAMPLE_COMMENTS]
        inputs.append((e["title"], e["description"], comment_texts))
    return inputs


def _coerce_index(raw) -> int | None:
    """See sentiment.py's _coerce_index -- same fix, same root cause:
    an LLM response occasionally returns "index" as a numeric string
    instead of an int (valid JSON, wrong type), which -- left uncoerced
    -- lands in a dict/set alongside real int indices from
    range(len(batch)) without colliding, eventually crashing sorted()
    on a mixed str/int collection. Returns None for anything that isn't
    cleanly an int or digit-only string."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        return int(raw)
    return None


def _index_results(raw: list[dict] | None) -> dict[int, dict]:
    if not raw:
        return {}
    if not isinstance(raw, list):
        return {}
    out = {}
    for r in raw:
        idx = _coerce_index(r.get("index"))
        if idx is not None:
            out[idx] = r
    return out


def _make_doc(entity: dict, category: str | None, themes: list, keywords: list,
              category_confirmed: bool, thin: bool, reasons: list[str],
              method_note: str, run_id: str) -> dict:
    return {
        "_id": f"{entity['platform_id']}:themes",
        "analysis_target": "entity",
        "target_id": entity["platform_id"],
        "sentiment": None,
        "themes": themes,
        "keywords": keywords,
        "category": category,
        "category_confirmed": category_confirmed,
        "model_version": f"{MODEL_VERSION}-{method_note}",
        "analyzed_at": _now(),
        "run_id": run_id,
        "thin_flag": thin,
        "thin_reasons": reasons,
    }


def classify_entity_batch(entities: list[dict], categories: list[str], run_id: str) -> list[dict]:
    """Batched replacement for the old per-entity classify_entity(): one
    si_analysis doc per entity, same order as `entities`. Preserves both
    escalation reasons from the original per-entity design, generalized
    to batch level with partial-batch salvage (PART F.3):

      1. CONFIRMATION -- entities Groq claims relevant get a Gemini
         confirmation call, batched over just that subset, walking
         CONFIRMATION_ACCOUNTS until each entity is resolved.
      2. FALLBACK -- entities Groq gave NOTHING usable for (batch call
         failed outright, or the entity's index is missing from the
         response) walk CATEGORIZE_FALLBACK_CASCADE one tier at a time,
         batched over the still-unresolved subset, salvaging whatever
         DOES parse at each tier instead of discarding the whole batch."""
    db = get_db()
    entity_inputs = _fetch_entity_inputs(db, entities)
    n = len(entities)
    docs: dict[int, dict] = {}

    # 1. Primary: Groq account 0, one batched call for the whole chunk.
    if groq_daily_limit_exhausted():
        primary_by_index = {}
    else:
        primary_raw = classify_category_batch(entity_inputs, categories, client_name="groq", run_id=run_id)
        primary_by_index = _index_results(primary_raw)

    off_topic_idx, relevant_idx, missing_idx = set(), set(), set()
    primary_category_by_index: dict[int, str] = {}
    for i in range(n):
        r = primary_by_index.get(i)
        cat = _valid_category(r, categories)
        if r is None or cat is None:
            missing_idx.add(i)
        elif cat == "off_topic":
            off_topic_idx.add(i)
        else:
            relevant_idx.add(i)
            primary_category_by_index[i] = cat

    for i in off_topic_idx:
        r = primary_by_index[i]
        docs[i] = _make_doc(
            entities[i], "off_topic", r.get("themes", []), r.get("keywords", []),
            category_confirmed=False, thin=True, reasons=["llm_relevance_check_failed"],
            method_note="groq", run_id=run_id,
        )

    # 2. Confirmation hop -- only entities Groq claimed relevant, batched
    # over just that subset, walking Gemini's accounts until each is
    # resolved (mirrors the original "try each Gemini account until
    # one confirms/disputes" loop, now per-entity-within-a-batch).
    still_needs_confirmation = set(relevant_idx)
    for cb_client in CONFIRMATION_ACCOUNTS:
        if not still_needs_confirmation:
            break
        cb_provider, cb_idx = llm_accounts.parse_client_name(cb_client)
        if llm_accounts.is_dead(cb_provider, cb_idx):
            continue
        ordered = sorted(still_needs_confirmation)
        sub_inputs = [entity_inputs[i] for i in ordered]
        cb_raw = classify_category_batch(sub_inputs, categories, client_name=cb_client, run_id=run_id)
        cb_by_local = _index_results(cb_raw)
        for local_i, global_i in enumerate(ordered):
            cb_r = cb_by_local.get(local_i)
            cb_cat = _valid_category(cb_r, categories)
            if cb_r is None or cb_cat is None:
                continue  # unresolved by this account -- try the next Gemini account
            groq_r = primary_by_index[global_i]
            groq_cat = primary_category_by_index[global_i]
            if cb_cat == "off_topic":
                docs[global_i] = _make_doc(
                    entities[global_i], groq_cat, groq_r.get("themes", []), groq_r.get("keywords", []),
                    category_confirmed=False, thin=True, reasons=["category_disagreement"],
                    method_note="groq+gemini_disagree", run_id=run_id,
                )
            else:
                docs[global_i] = _make_doc(
                    entities[global_i], groq_cat, groq_r.get("themes", []), groq_r.get("keywords", []),
                    category_confirmed=True, thin=False, reasons=[],
                    method_note="groq+gemini_agree", run_id=run_id,
                )
            still_needs_confirmation.discard(global_i)

    for global_i in still_needs_confirmation:
        docs[global_i] = _make_doc(
            entities[global_i], None, [], [],
            category_confirmed=False, thin=True, reasons=["llm_call_failed_or_unparseable"],
            method_note="groq_ok_gemini_failed", run_id=run_id,
        )

    # 3. Full fallback cascade -- only entities Groq gave NOTHING usable
    # for. Batched, one tier at a time, salvaging whatever parses at
    # each tier instead of discarding the whole batch on one bad item.
    still_missing = set(missing_idx)
    for tier_client in CATEGORIZE_FALLBACK_CASCADE:
        if not still_missing:
            break
        tier_provider, tier_idx = llm_accounts.parse_client_name(tier_client)
        if llm_accounts.is_dead(tier_provider, tier_idx):
            continue
        ordered = sorted(still_missing)
        sub_inputs = [entity_inputs[i] for i in ordered]
        tier_raw = classify_category_batch(sub_inputs, categories, client_name=tier_client, run_id=run_id)
        tier_by_local = _index_results(tier_raw)
        for local_i, global_i in enumerate(ordered):
            tier_r = tier_by_local.get(local_i)
            tier_cat = _valid_category(tier_r, categories)
            if tier_r is None or tier_cat is None:
                continue  # still unresolved -- the next tier gets a chance
            if tier_cat == "off_topic":
                docs[global_i] = _make_doc(
                    entities[global_i], "off_topic", tier_r.get("themes", []), tier_r.get("keywords", []),
                    category_confirmed=False, thin=True, reasons=["llm_relevance_check_failed"],
                    method_note=f"{tier_client}_fallback", run_id=run_id,
                )
            else:
                docs[global_i] = _make_doc(
                    entities[global_i], tier_cat, tier_r.get("themes", []), tier_r.get("keywords", []),
                    category_confirmed=False, thin=False, reasons=[],
                    method_note=f"{tier_client}_fallback", run_id=run_id,
                )
            still_missing.discard(global_i)

    for global_i in still_missing:
        docs[global_i] = _make_doc(
            entities[global_i], None, [], [],
            category_confirmed=False, thin=True, reasons=["llm_call_failed_or_unparseable"],
            method_note="all_failed", run_id=run_id,
        )

    return [docs[i] for i in range(n)]


def run_categorize_pass(run_id: str, categories: list[str], entities: list[dict] | None = None) -> dict:
    """entities defaults to this run's newly-discovered entities
    (discovered_by.run_id == run_id) -- the normal pipeline path via
    theme_node. Pass an explicit list to re-categorize a broader set
    without needing a matching run_id -- see PART G's full
    re-categorization pass, which overwrites every entity's si_analysis
    doc in place (already upsert-by-target_id) regardless of which run
    originally discovered it."""
    if not ACCOUNTS.get("groq") and not CATEGORIZE_FALLBACK_CASCADE:
        # See sentiment.py's assert_cascade_configured() docstring for the
        # incident this guards against -- same failure shape, categorize's
        # primary just isn't itself a cascade position (it's ACCOUNTS["groq"]
        # directly), so the check is spelled slightly differently here.
        raise RuntimeError(
            "No Groq account AND an empty CATEGORIZE_FALLBACK_CASCADE -- no LLM "
            "provider accounts are configured in this process's environment. "
            "This almost always means load_dotenv() either wasn't called, was "
            "called AFTER importing social_intel.analysis.llm_clients (ACCOUNTS/"
            "cascades are built once, at import time), or couldn't find the "
            "repo's .env from this process's working directory. Fix the "
            "environment, don't catch this -- a silently empty cascade "
            "thin-flags every item it touches with no error trail."
        )
    db = get_db()
    if entities is None:
        entities = list(db["si_entities"].find({"discovered_by.run_id": run_id}))

    written = thin_count = confirmed_count = 0
    for i in range(0, len(entities), CATEGORIZE_BATCH_SIZE):
        batch = entities[i:i + CATEGORIZE_BATCH_SIZE]
        docs = classify_entity_batch(batch, categories, run_id)
        for doc in docs:
            db["si_analysis"].update_one({"_id": doc["_id"]}, {"$set": doc}, upsert=True)
            written += 1
            if doc["thin_flag"]:
                thin_count += 1
            if doc["category_confirmed"]:
                confirmed_count += 1

    print(f"[categorize] run {run_id}: {written} entities analyzed, "
          f"{confirmed_count} category_confirmed, {thin_count} thin-flagged")
    return {"written": written, "thin_count": thin_count, "confirmed_count": confirmed_count}
