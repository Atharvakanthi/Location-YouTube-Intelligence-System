"""
PART F: batch construction, full/partial-batch parsing, and per-batch
fallback cascade tests for categorize.py's batched refactor. Synthetic/
mocked only -- no live LLM calls.
"""

from unittest.mock import MagicMock, patch

from social_intel.analysis.categorize import classify_entity_batch, run_categorize_pass, _index_results


def make_entity(pid, title="Title", description="Desc"):
    return {"platform_id": pid, "title": title, "description": description}


def make_fake_db(comments_by_pid=None):
    comments_by_pid = comments_by_pid or {}
    db = MagicMock()

    def find(query):
        pid = query.get("platform_id")
        cursor = MagicMock()
        cursor.limit.return_value = [{"text_original": t} for t in comments_by_pid.get(pid, [])]
        return cursor

    db.__getitem__.return_value.find.side_effect = find
    return db


# ---------------------------------------------------------------------
# Batch construction
# ---------------------------------------------------------------------

def test_fetches_at_most_three_sample_comments_per_entity_in_batched_mode():
    entities = [make_entity("v1")]
    db = make_fake_db({"v1": ["c1", "c2", "c3", "c4", "c5"]})
    with patch("social_intel.analysis.categorize.get_db", return_value=db), \
         patch("social_intel.analysis.categorize.classify_category_batch",
               return_value=[{"index": 0, "is_relevant": False, "category": "off_topic",
                              "themes": [], "keywords": []}]) as mock_batch:
        classify_entity_batch(entities, ["off_topic", "trekking_outdoor"], "run1")
    call_entities = mock_batch.call_args.args[0]
    assert len(call_entities[0][2]) == 3  # (title, description, comments) -- comments capped at 3


# ---------------------------------------------------------------------
# _index_results defensive parsing -- a provider returning a JSON OBJECT
# instead of a JSON ARRAY (plausible for a single-item tail batch) must
# not crash the whole run_categorize_pass.
# ---------------------------------------------------------------------

def test_index_results_handles_non_list_response_without_crashing():
    assert _index_results(None) == {}
    # A dict iterates its string keys, and str.get(...) would raise
    # AttributeError if this weren't guarded -- treat as "nothing usable",
    # same as the empty/None case.
    assert _index_results({"index": 0, "is_relevant": True, "category": "off_topic"}) == {}


# ---------------------------------------------------------------------
# Full-batch success
# ---------------------------------------------------------------------

def test_full_batch_success_groq_and_gemini_agree():
    entities = [make_entity("v1"), make_entity("v2")]
    db = make_fake_db()
    groq_result = [
        {"index": 0, "is_relevant": True, "category": "trekking_outdoor", "themes": ["t"], "keywords": ["k"]},
        {"index": 1, "is_relevant": False, "category": "off_topic", "themes": [], "keywords": []},
    ]
    gemini_result = [
        {"index": 0, "is_relevant": True, "category": "trekking_outdoor", "themes": ["t"], "keywords": ["k"]},
    ]
    with patch("social_intel.analysis.categorize.get_db", return_value=db), \
         patch("social_intel.analysis.categorize.groq_daily_limit_exhausted", return_value=False), \
         patch("social_intel.analysis.categorize.llm_accounts.is_dead", return_value=False), \
         patch("social_intel.analysis.categorize.CONFIRMATION_ACCOUNTS", ["gemini_1"]), \
         patch("social_intel.analysis.categorize.classify_category_batch",
               side_effect=[groq_result, gemini_result]):
        docs = classify_entity_batch(entities, ["off_topic", "trekking_outdoor"], "run1")

    assert len(docs) == 2
    v1_doc = next(d for d in docs if d["target_id"] == "v1")
    v2_doc = next(d for d in docs if d["target_id"] == "v2")
    assert v1_doc["category"] == "trekking_outdoor"
    assert v1_doc["category_confirmed"] is True
    assert v1_doc["thin_flag"] is False
    assert v2_doc["category"] == "off_topic"
    assert v2_doc["category_confirmed"] is False
    assert v2_doc["thin_flag"] is True


# ---------------------------------------------------------------------
# Confirmation-path local<->global index remapping (non-identity mapping)
# ---------------------------------------------------------------------

def test_confirmation_remapping_with_non_identity_indices_across_two_gemini_accounts():
    # v0 is off_topic (not sent to confirmation at all); v1 and v2 are
    # both relevant and need confirmation, so the confirmation subset is
    # [1, 2] -- local index 0 -> global 1, local index 1 -> global 2. This
    # is deliberately NOT the identity mapping the other tests exercise
    # (where the single relevant entity sits at index 0).
    entities = [make_entity("v0"), make_entity("v1"), make_entity("v2")]
    db = make_fake_db()
    categories = ["off_topic", "trekking_outdoor", "homestay_hospitality"]

    groq_result = [
        {"index": 0, "is_relevant": False, "category": "off_topic", "themes": [], "keywords": []},
        {"index": 1, "is_relevant": True, "category": "trekking_outdoor", "themes": ["t1"], "keywords": ["k1"]},
        {"index": 2, "is_relevant": True, "category": "homestay_hospitality", "themes": ["t2"], "keywords": ["k2"]},
    ]
    # gemini_1's confirmation call covers the whole [1, 2] subset (local
    # indices 0, 1) but only resolves local index 0 (global 1) -- global 2
    # is left unresolved and must fall through to gemini_2.
    gemini_1_result = [
        {"index": 0, "is_relevant": True, "category": "trekking_outdoor", "themes": [], "keywords": []},
    ]
    # gemini_2's confirmation call now only covers the still-unresolved
    # subset [2] -- local index 0 must be RE-DERIVED to mean global 2, not
    # reused from gemini_1's mapping (where local 0 meant global 1).
    gemini_2_result = [
        {"index": 0, "is_relevant": True, "category": "homestay_hospitality", "themes": [], "keywords": []},
    ]

    with patch("social_intel.analysis.categorize.get_db", return_value=db), \
         patch("social_intel.analysis.categorize.groq_daily_limit_exhausted", return_value=False), \
         patch("social_intel.analysis.categorize.llm_accounts.is_dead", return_value=False), \
         patch("social_intel.analysis.categorize.CONFIRMATION_ACCOUNTS", ["gemini_1", "gemini_2"]), \
         patch("social_intel.analysis.categorize.classify_category_batch",
               side_effect=[groq_result, gemini_1_result, gemini_2_result]) as mock_batch:
        docs = classify_entity_batch(entities, categories, "run1")

    by_id = {d["target_id"]: d for d in docs}
    assert by_id["v0"]["category"] == "off_topic"
    assert by_id["v1"]["category"] == "trekking_outdoor"
    assert by_id["v1"]["category_confirmed"] is True
    assert by_id["v2"]["category"] == "homestay_hospitality"
    assert by_id["v2"]["category_confirmed"] is True
    # 3 calls: primary groq, gemini_1 confirmation subset [1,2],
    # gemini_2 confirmation subset [2] (only the still-unresolved one).
    assert mock_batch.call_count == 3
    gemini_2_call_inputs = mock_batch.call_args_list[2].args[0]
    assert len(gemini_2_call_inputs) == 1  # only global index 2 remained


# ---------------------------------------------------------------------
# Partial-batch failure -- salvage what parsed, fallback the rest
# ---------------------------------------------------------------------

def test_partial_batch_failure_salvages_valid_entities_and_falls_back_for_missing():
    entities = [make_entity("v1"), make_entity("v2"), make_entity("v3")]
    db = make_fake_db()
    # Groq's batch response is missing index 1 entirely (partial parse
    # failure) and gives a usable off_topic verdict for index 2.
    groq_result = [
        {"index": 0, "is_relevant": True, "category": "trekking_outdoor", "themes": [], "keywords": []},
        {"index": 2, "is_relevant": False, "category": "off_topic", "themes": [], "keywords": []},
    ]
    gemini_confirm_result = [
        {"index": 0, "is_relevant": True, "category": "trekking_outdoor", "themes": [], "keywords": []},
    ]
    fallback_result_for_v2 = [
        {"index": 0, "is_relevant": True, "category": "homestay_hospitality", "themes": [], "keywords": []},
    ]
    with patch("social_intel.analysis.categorize.get_db", return_value=db), \
         patch("social_intel.analysis.categorize.groq_daily_limit_exhausted", return_value=False), \
         patch("social_intel.analysis.categorize.llm_accounts.is_dead", return_value=False), \
         patch("social_intel.analysis.categorize.CONFIRMATION_ACCOUNTS", ["gemini_1"]), \
         patch("social_intel.analysis.categorize.CATEGORIZE_FALLBACK_CASCADE", ["gemini_1"]), \
         patch("social_intel.analysis.categorize.classify_category_batch",
               side_effect=[groq_result, gemini_confirm_result, fallback_result_for_v2]):
        docs = classify_entity_batch(
            entities, ["off_topic", "trekking_outdoor", "homestay_hospitality"], "run1",
        )

    by_id = {d["target_id"]: d for d in docs}
    assert by_id["v1"]["category"] == "trekking_outdoor"
    assert by_id["v1"]["category_confirmed"] is True
    assert by_id["v3"]["category"] == "off_topic"  # index 2 in the entities list -> v3
    assert by_id["v2"]["category"] == "homestay_hospitality"
    assert by_id["v2"]["method_version" if False else "model_version"].endswith("_fallback")
    assert by_id["v2"]["category_confirmed"] is False


# ---------------------------------------------------------------------
# Fallback cascade still triggers correctly per-batch when dead accounts skipped
# ---------------------------------------------------------------------

def test_dead_cascade_tier_is_skipped_and_next_tier_tried():
    entities = [make_entity("v1")]
    db = make_fake_db()
    groq_result = None  # Groq gave nothing usable at all -> full fallback walk

    def fake_is_dead(provider, idx):
        return provider == "nvidia"  # nvidia tier dead, must skip straight to gemini

    fallback_result = [
        {"index": 0, "is_relevant": True, "category": "trekking_outdoor", "themes": [], "keywords": []},
    ]
    with patch("social_intel.analysis.categorize.get_db", return_value=db), \
         patch("social_intel.analysis.categorize.groq_daily_limit_exhausted", return_value=False), \
         patch("social_intel.analysis.categorize.llm_accounts.is_dead", side_effect=fake_is_dead), \
         patch("social_intel.analysis.categorize.llm_accounts.parse_client_name",
               side_effect=lambda name: (name.split("_")[0], 0)), \
         patch("social_intel.analysis.categorize.CATEGORIZE_FALLBACK_CASCADE", ["nvidia_1", "gemini_1"]), \
         patch("social_intel.analysis.categorize.classify_category_batch",
               side_effect=[groq_result, fallback_result]) as mock_batch:
        docs = classify_entity_batch(entities, ["off_topic", "trekking_outdoor"], "run1")

    assert docs[0]["category"] == "trekking_outdoor"
    assert docs[0]["model_version"].endswith("gemini_1_fallback")
    # Only 2 calls total: the primary groq call, then gemini_1 (nvidia_1 skipped as dead)
    assert mock_batch.call_count == 2


# ---------------------------------------------------------------------
# run_categorize_pass -- batching + explicit entities override for Part G
# ---------------------------------------------------------------------

def test_run_categorize_pass_batches_in_groups_of_fifteen():
    entities = [make_entity(f"v{i}") for i in range(32)]  # 32 -> batches of 15, 15, 2
    db = make_fake_db()
    off_topic_doc = {"index": 0, "is_relevant": False, "category": "off_topic", "themes": [], "keywords": []}
    with patch("social_intel.analysis.categorize.get_db", return_value=db), \
         patch("social_intel.analysis.categorize.groq_daily_limit_exhausted", return_value=False), \
         patch("social_intel.analysis.categorize.classify_category_batch") as mock_batch:
        mock_batch.side_effect = lambda batch, *a, **k: [
            {"index": i, "is_relevant": False, "category": "off_topic", "themes": [], "keywords": []}
            for i in range(len(batch))
        ]
        result = run_categorize_pass("run1", ["off_topic"], entities=entities)

    assert mock_batch.call_count == 3  # 15 + 15 + 2
    assert result["written"] == 32


def test_run_categorize_pass_defaults_to_this_runs_entities_when_none_passed():
    db = make_fake_db()
    db.__getitem__.return_value.find.side_effect = None
    db.__getitem__.return_value.find.return_value = [make_entity("v1")]
    with patch("social_intel.analysis.categorize.get_db", return_value=db), \
         patch("social_intel.analysis.categorize.groq_daily_limit_exhausted", return_value=False), \
         patch("social_intel.analysis.categorize.classify_category_batch",
               return_value=[{"index": 0, "is_relevant": False, "category": "off_topic",
                              "themes": [], "keywords": []}]):
        result = run_categorize_pass("run1", ["off_topic"])
    assert result["written"] == 1
    # assert_any_call, not assert_called_with -- find() is also called a
    # second time per-entity (by _fetch_entity_inputs, querying
    # si_comments) against this same shared mock, so the entities query
    # is not necessarily the LAST call recorded.
    db.__getitem__.return_value.find.assert_any_call({"discovered_by.run_id": "run1"})
