"""
Tiered sentiment: Sarvam primary (batched), then a cascade of
fallback/cross-check tiers (Groq -> Gemini -> NVIDIA).
thin_flag on anything still unresolved.

Two distinct escalation reasons feed the next tier in the cascade:
  - The primary tier succeeded but marked an item low-confidence ->
    the next LIVE tier in the cascade confirms/disputes it (single
    hop only -- same depth as the original two-tier Groq design, just
    resolved against whichever tier is next instead of a hardcoded
    name).
  - The primary tier gave NOTHING usable for an item (batch call
    failed, or the item was missing from its response) -> the
    remaining cascade is walked one tier at a time as a full fallback
    PRIMARY attempt, stopping at the first tier that answers. If it
    succeeds alone, that's a usable (non-thin) result, just not a
    confirmed one (only one provider actually answered) -- see
    "{tier}_fallback" in method_note.

This directly implements "false positive worse than false negative":
a comment that can't be confidently classified by EITHER provider gets
thin_flag=True and is EXCLUDED from confident aggregates — it is never
silently assigned a best-guess label. See si_analysis in models.py:
SentimentResult.method is "llm_direct" for this whole tier;
"finetuned_classifier" is reserved for the Stage 2 model once the
language-composition data justifies it.
"""

from datetime import datetime, timezone

from social_intel.db import get_db
from social_intel.analysis import llm_accounts
from social_intel.analysis.llm_clients import (
    classify_sentiment_batch, CONFIDENCE_MAP, BATCH_SIZE, SENTIMENT_CASCADE, next_live_tier,
    assert_cascade_configured,
)

MODEL_VERSION = "llm-direct-v1-sarvam-groq-gemini-nvidia"
LOW_CONFIDENCE_ESCALATION_THRESHOLD = "low"  # escalate anything the primary tier marks "low"


def _now():
    return datetime.now(timezone.utc)


def _coerce_index(raw) -> int | None:
    """LLM JSON responses occasionally return "index" as a numeric
    string (e.g. "3") instead of an int -- valid JSON, wrong type. Left
    uncoerced, that string index lands in the same set as the int
    indices from range(len(batch)) (they don't collide as dict/set
    keys), producing a set with MIXED str/int members that crashes
    sorted() the first time escalate_indices is walked -- confirmed via
    a real TypeError crash on Chikmagalur's larger sentiment-batch
    volume. Returns None (treated as unusable/missing, same as an
    absent index) for anything that isn't cleanly an int or a
    digit-only string."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        return int(raw)
    return None


def run_sentiment_pass(run_id: str, comments: list[dict] | None = None) -> dict:
    """comments defaults to this run's own comments (run_id-scoped) --
    the normal pipeline path via sentiment_node. Pass an explicit list
    to score a broader/different set (e.g. re-scoring all previously-
    collected comments against a newer provider cascade) without
    needing a matching comment run_id; mirrors categorize.py's
    run_categorize_pass(..., entities=...) override."""
    assert_cascade_configured(SENTIMENT_CASCADE, "SENTIMENT_CASCADE")
    db = get_db()
    if comments is None:
        comments = list(db["si_comments"].find({"run_id": run_id}))

    written = 0
    thin_count = 0

    for i in range(0, len(comments), BATCH_SIZE):
        batch = comments[i:i + BATCH_SIZE]
        texts = [c["text_original"] for c in batch]

        primary_tier = next_live_tier(SENTIMENT_CASCADE, start_index=0)
        if primary_tier is None:
            primary_results = None
            primary_name = None
            primary_pos = -1
        else:
            primary_name, primary_pos = primary_tier
            primary_results = classify_sentiment_batch(texts, client_name=primary_name, run_id=run_id)

        results_by_index = {}
        low_confidence_indices = set()   # outcome 2: single cross-check hop
        missing_indices = set()          # outcome 3: full fallback walk

        if primary_results is None:
            missing_indices = set(range(len(batch)))
        else:
            for r in primary_results:
                idx = _coerce_index(r.get("index"))
                # Bounds check, not just type coercion: an LLM occasionally
                # hallucinates an index outside 0..len(batch)-1 (valid int,
                # wrong value). Left unchecked, that index later gets used
                # to subscript `texts` directly (escalate_texts/texts_to_try
                # below) and crashes with a real IndexError -- unlike
                # categorize.py's _index_results(), which only ever uses the
                # LLM's index as a dict key and is safe by construction. An
                # out-of-range index here is equivalent to the item being
                # missing from the response -- same fallback path handles it.
                if idx is None or idx < 0 or idx >= len(batch):
                    continue
                results_by_index[idx] = r
                if r.get("confidence") == LOW_CONFIDENCE_ESCALATION_THRESHOLD:
                    low_confidence_indices.add(idx)
            for idx in range(len(batch)):
                if idx not in results_by_index:
                    missing_indices.add(idx)

        # --- Single cross-check hop for low-confidence items, PLUS the
        # first fallback attempt for missing items -- one batched call
        # to the next live tier, same efficiency as the original design.
        escalate_indices = low_confidence_indices | missing_indices
        next_tier_results = {}
        next_tier_name = None
        walk_start = primary_pos + 1
        if escalate_indices:
            next_tier = next_live_tier(SENTIMENT_CASCADE, start_index=walk_start)
            if next_tier is not None:
                next_tier_name, next_tier_pos = next_tier
                escalate_texts = [texts[idx] for idx in sorted(escalate_indices)]
                next_raw = classify_sentiment_batch(escalate_texts, client_name=next_tier_name, run_id=run_id)
                if next_raw:
                    sorted_indices = sorted(escalate_indices)
                    for r in next_raw:
                        local_idx = _coerce_index(r.get("index"))
                        # Lower bound too, not just upper: Python allows negative
                        # list indexing, so an unbounded-below local_idx (e.g. a
                        # hallucinated -1000 on a short sorted_indices) would
                        # still raise IndexError past this point -- same failure
                        # class as the global-index gap fixed above, different
                        # site (see si_karjat_youtube_20260828T175023Z's second
                        # crash, which hit this exact gap after the first fix).
                        if local_idx is not None and 0 <= local_idx < len(sorted_indices):
                            next_tier_results[sorted_indices[local_idx]] = r
                walk_start = next_tier_pos + 1

        # --- Items still missing after that one hop keep walking the
        # rest of the cascade, one tier at a time, until resolved or
        # the cascade is exhausted. Low-confidence items never reach
        # here -- they're fully resolved (confirmed/disagree/thin)
        # after the single hop above, matching the original design.
        still_missing = {idx for idx in missing_indices if idx not in next_tier_results}
        fallback_results = {}
        fallback_tier_used = {}
        cursor = walk_start
        while still_missing:
            tier = next_live_tier(SENTIMENT_CASCADE, start_index=cursor)
            if tier is None:
                break
            tier_name, tier_pos = tier
            texts_to_try = [texts[idx] for idx in sorted(still_missing)]
            raw = classify_sentiment_batch(texts_to_try, client_name=tier_name, run_id=run_id)
            if raw:
                sorted_indices = sorted(still_missing)
                for r in raw:
                    local_idx = _coerce_index(r.get("index"))
                    # Same lower-bound gap as the escalation hop above.
                    if local_idx is not None and 0 <= local_idx < len(sorted_indices):
                        original_idx = sorted_indices[local_idx]
                        fallback_results[original_idx] = r
                        fallback_tier_used[original_idx] = tier_name
                        still_missing.discard(original_idx)
            cursor = tier_pos + 1

        # Resolve final label per comment in this batch
        for idx, comment in enumerate(batch):
            final = None
            method_note = primary_name or "no_primary_available"
            thin = False
            reasons = []

            primary_r = results_by_index.get(idx)

            if idx in low_confidence_indices:
                cross_r = next_tier_results.get(idx)
                if cross_r and primary_r:
                    if cross_r.get("label") == primary_r.get("label"):
                        final = primary_r
                        method_note = f"{primary_name}+{next_tier_name}_agree"
                    else:
                        thin = True
                        reasons.append("providers_disagree")
                else:
                    thin = True
                    reasons.append("both_providers_low_confidence_or_unavailable")

            elif idx in missing_indices:
                if idx in next_tier_results:
                    final = next_tier_results[idx]
                    method_note = f"{next_tier_name}_fallback"
                elif idx in fallback_results:
                    final = fallback_results[idx]
                    method_note = f"{fallback_tier_used[idx]}_fallback"
                else:
                    thin = True
                    reasons.append("all_cascade_tiers_failed_or_unavailable")

            else:
                final = primary_r
                method_note = primary_name

            sentiment = None
            if final and not thin:
                sentiment = {
                    "label": final.get("label", "neutral"),
                    "confidence": CONFIDENCE_MAP.get(final.get("confidence", "low"), 0.4),
                    "method": "llm_direct",
                }

            doc = {
                "_id": comment["comment_id"],
                "analysis_target": "comment",
                "target_id": comment["comment_id"],
                "sentiment": sentiment,
                "themes": [],
                "keywords": [],
                "model_version": f"{MODEL_VERSION}-{method_note}",
                "analyzed_at": _now(),
                "run_id": run_id,
                "thin_flag": thin,
                "thin_reasons": reasons,
            }
            db["si_analysis"].update_one(
                {"_id": doc["_id"]}, {"$set": doc}, upsert=True,
            )
            written += 1
            if thin:
                thin_count += 1

    print(f"[sentiment] run {run_id}: {written} comments analyzed, {thin_count} thin-flagged "
          f"({round(100*thin_count/written, 1) if written else 0}%)")
    return {"written": written, "thin_count": thin_count}
