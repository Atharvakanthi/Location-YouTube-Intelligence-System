"""
Unit tests for the N-account cascade/fallback mechanism in
llm_clients.py, categorize.py, and sentiment.py. No real API calls --
provider clients are mocked at the lowest practical level so the real
_call_llm_json()/run_categorize_pass()/run_sentiment_pass() logic
actually executes (including the real TPD/RPH/RPD dead-flag state
machine), without any network traffic.
"""

from unittest.mock import MagicMock, patch

import pytest

import social_intel.analysis.llm_clients as llm_clients
from social_intel.analysis import llm_accounts
from social_intel.analysis.llm_clients import (
    _is_tpd_exhausted_message,
    _is_gemini_daily_quota_message, _is_ollama_cloud_rate_limited_message,
    _is_sarvam_insufficient_credit_message, _is_groq_model_not_found_message,
    assert_cascade_configured,
)
import social_intel.analysis.categorize as categorize_mod
import social_intel.analysis.sentiment as sentiment_mod
from social_intel.models import SiAnalysis


@pytest.fixture(autouse=True)
def _reset_account_state():
    """llm_accounts' dead/cooldown dict is module-level mutable state --
    reset around every test so one test's simulated failure can't leak
    into another's."""
    llm_accounts.reset_all()
    yield
    llm_accounts.reset_all()


def make_tpd_exception():
    return Exception(
        "Error code: 429 - {'error': {'message': 'Rate limit reached for model "
        "`llama-3.3-70b-versatile` ... on tokens per day (TPD): Limit 100000, "
        "Used 99978, Requested 411. Please try again in 5m36s.', 'type': 'tokens', "
        "'code': 'rate_limit_exceeded'}}"
    )


def make_rpm_exception():
    return Exception(
        "Error code: 429 - {'error': {'message': 'Rate limit reached, please slow "
        "down.', 'type': 'requests', 'code': 'rate_limit_exceeded'}}"
    )


def make_gemini_daily_exception():
    return Exception(
        "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You "
        "exceeded your current quota...', 'status': 'RESOURCE_EXHAUSTED', "
        "'details': [{'@type': 'type.googleapis.com/google.rpc.QuotaFailure', "
        "'violations': [{'quotaId': "
        "'GenerateRequestsPerDayPerProjectPerModel-FreeTier', 'quotaValue': "
        "'500'}]}]}}"
    )


def make_sarvam_402_exception():
    # Real message shape from requests' raise_for_status(), confirmed
    # live via scripts/diagnose_sarvam_latency.py against a drained
    # account.
    return Exception(
        "402 Client Error: Payment Required for url: "
        "https://api.sarvam.ai/v1/chat/completions"
    )


def make_sarvam_timeout_exception():
    return Exception("HTTPSConnectionPool: Read timed out. (read timeout=60.0)")


def make_groq_model_not_found_exception():
    # Real message shape confirmed live via scripts/smoke_test_accounts.py
    # against llama-3.3-70b-versatile after its 2026-08-16 decommission.
    return Exception(
        "Error code: 404 - {'error': {'message': 'The model "
        "`llama-3.3-70b-versatile` does not exist or you do not have access "
        "to it.', 'type': 'invalid_request_error', 'code': 'model_not_found'}}"
    )


# ---------------------------------------------------------------------
# Exception-message detection (unchanged pure functions) + dead/cooldown
# state now going through llm_accounts instead of named globals.
# ---------------------------------------------------------------------

def test_is_tpd_exhausted_message_true_for_real_tpd_phrasing():
    assert _is_tpd_exhausted_message(str(make_tpd_exception())) is True


def test_is_tpd_exhausted_message_false_for_transient_rpm_limit():
    assert _is_tpd_exhausted_message(str(make_rpm_exception())) is False


def test_call_llm_json_sets_dead_flag_on_real_tpd_failure():
    assert llm_accounts.is_dead("groq", 0) is False
    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = make_tpd_exception()
    with patch.object(llm_clients, "_groq_client_for", return_value=mock_client), \
         patch.dict(llm_clients.ACCOUNTS, {"groq": ["fake-key"]}):
        result = llm_clients._call_llm_json("some prompt", "groq")
    assert result is None
    assert llm_accounts.is_dead("groq", 0) is True


def test_call_llm_json_does_not_set_dead_flag_on_transient_rpm_failure():
    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = make_rpm_exception()
    with patch.object(llm_clients, "_groq_client_for", return_value=mock_client), \
         patch.dict(llm_clients.ACCOUNTS, {"groq": ["fake-key"]}):
        result = llm_clients._call_llm_json("some prompt", "groq")
    assert result is None
    assert llm_accounts.is_dead("groq", 0) is False


def test_is_groq_model_not_found_message_true_for_real_404_phrasing():
    assert _is_groq_model_not_found_message(str(make_groq_model_not_found_exception())) is True


def test_is_groq_model_not_found_message_false_for_transient_rpm_limit():
    assert _is_groq_model_not_found_message(str(make_rpm_exception())) is False


def test_call_llm_json_sets_dead_flag_on_real_groq_model_not_found_failure():
    """PART B regression: a decommissioned/renamed model 404s on EVERY
    call for the rest of the process -- root cause of the 2026-08-16
    llama-3.3-70b-versatile decommission initially being suspected (and
    ruled out, see assert_cascade_configured) as the reason a real run
    went 100% thin-flagged. Confirms this specific failure shape now
    gets marked dead instead of being retried every batch forever."""
    assert llm_accounts.is_dead("groq", 0) is False
    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = make_groq_model_not_found_exception()
    with patch.object(llm_clients, "_groq_client_for", return_value=mock_client), \
         patch.dict(llm_clients.ACCOUNTS, {"groq": ["fake-key"]}):
        result = llm_clients._call_llm_json("some prompt", "groq")
    assert result is None
    assert llm_accounts.is_dead("groq", 0) is True


def test_groq_404_cascade_proceeds_to_and_succeeds_on_later_healthy_tier():
    """PART B.4 regression: primary tier (groq) returns 404 (model
    deprecated/not found, not 402/429) -> the cascade must still walk
    forward and succeed on a later healthy tier (gemini here), exactly
    like the already-covered 429/402 dead-flag cases, and the dead groq
    account must not be retried on a second batch."""
    comments = [make_comment("c1"), make_comment("c2")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq", "gemini"])
        groq_call_count = {"n": 0}

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            if client_name == "groq":
                groq_call_count["n"] += 1
                return None  # simulates the real 404 -> _call_llm_json returns None
            return [{"index": i, "label": "positive", "confidence": "high"} for i in range(len(texts))]

        # Simulate: 404 already confirmed dead from an earlier real call this run.
        llm_accounts.mark_dead("groq", 0)

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")

    assert groq_call_count["n"] == 0  # dead account never retried
    assert result["written"] == 2
    assert result["thin_count"] == 0
    for doc in fake_db["si_analysis"].set_docs:
        assert doc["thin_flag"] is False
        assert doc["sentiment"]["label"] == "positive"
        # groq is dead from a prior batch, so gemini is picked as this
        # batch's PRIMARY tier (not a fallback hop) -- method_note has no
        # "_fallback" suffix in that case, same as any other live primary.
        assert doc["model_version"].endswith("-gemini")


def test_is_gemini_daily_quota_message_true_for_real_phrasing():
    assert _is_gemini_daily_quota_message(str(make_gemini_daily_exception())) is True


def test_call_llm_json_sets_dead_flag_on_real_gemini_daily_quota_failure():
    assert llm_accounts.is_dead("gemini", 0) is False
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = make_gemini_daily_exception()
    with patch.object(llm_clients, "_gemini_client_for", return_value=mock_client), \
         patch.dict(llm_clients.ACCOUNTS, {"gemini": ["fake-key"]}):
        result = llm_clients._call_llm_json("some prompt", "gemini")
    assert result is None
    assert llm_accounts.is_dead("gemini", 0) is True


def test_is_ollama_cloud_rate_limited_message_true_for_429():
    assert _is_ollama_cloud_rate_limited_message("Error code: 429 - rate limit exceeded") is True


def test_call_llm_json_sets_cooldown_on_ollama_cloud_429():
    from social_intel.analysis import ollama_cloud_client
    assert llm_accounts.is_dead("ollama_cloud", 0) is False
    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = Exception("Error code: 429 - too many requests")
    with patch.object(ollama_cloud_client, "client_for", return_value=mock_client), \
         patch.dict(llm_clients.ACCOUNTS, {"ollama_cloud": ["fake-key"]}):
        result = llm_clients._call_llm_json("some prompt", "ollama_cloud")
    assert result is None
    assert llm_accounts.is_dead("ollama_cloud", 0) is True


def test_is_sarvam_insufficient_credit_message_true_for_real_402_phrasing():
    assert _is_sarvam_insufficient_credit_message(str(make_sarvam_402_exception())) is True


def test_is_sarvam_insufficient_credit_message_false_for_transient_timeout():
    assert _is_sarvam_insufficient_credit_message(str(make_sarvam_timeout_exception())) is False


def test_call_llm_json_sets_dead_flag_on_real_sarvam_402_failure():
    from social_intel.analysis import sarvam_client
    assert llm_accounts.is_dead("sarvam", 0) is False
    with patch.object(sarvam_client, "call_sarvam", side_effect=make_sarvam_402_exception()), \
         patch.dict(llm_clients.ACCOUNTS, {"sarvam": ["fake-key"]}):
        result = llm_clients._call_llm_json("some prompt", "sarvam")
    assert result is None
    assert llm_accounts.is_dead("sarvam", 0) is True


def test_call_llm_json_does_not_set_dead_flag_on_transient_sarvam_timeout():
    from social_intel.analysis import sarvam_client
    with patch.object(sarvam_client, "call_sarvam", side_effect=make_sarvam_timeout_exception()), \
         patch.dict(llm_clients.ACCOUNTS, {"sarvam": ["fake-key"]}):
        result = llm_clients._call_llm_json("some prompt", "sarvam")
    assert result is None
    assert llm_accounts.is_dead("sarvam", 0) is False


def test_sarvam_dead_account_is_skipped_by_next_live_tier():
    """The actual bug this fixes: before this, a drained account_1 was
    never marked dead, so next_live_tier(SENTIMENT_CASCADE, 0) kept
    returning it first on every single batch forever. Confirms the
    cascade now genuinely skips past it once it's marked dead."""
    from social_intel.analysis import sarvam_client
    with patch.object(sarvam_client, "call_sarvam", side_effect=make_sarvam_402_exception()), \
         patch.dict(llm_clients.ACCOUNTS, {"sarvam": ["fake-key-1", "fake-key-2"]}):
        llm_clients._call_llm_json("some prompt", "sarvam")  # account 0 dies here
        cascade = llm_clients.build_cascade(["sarvam"])
        next_tier = llm_clients.next_live_tier(cascade, start_index=0)
    assert next_tier == ("sarvam_2", 1)


# ---------------------------------------------------------------------
# resolve_nvidia_model(): primary unavailable -> falls through to a
# live-catalog candidate, skipping known-broken models entirely
# ---------------------------------------------------------------------

def test_resolve_nvidia_model_falls_through_to_catalog_candidate_when_primary_unavailable():
    llm_clients._nvidia_model_cache.clear()

    mock_client = MagicMock()
    mock_models_list = MagicMock()
    mock_models_list.data = [
        MagicMock(id="meta/llama-3.3-70b-instruct"),             # known-broken, must never be tried
        MagicMock(id="nvidia/llama-3.1-nemotron-70b-instruct"),  # known-broken, must never be tried
        MagicMock(id="mistralai/mixtral-8x7b-instruct-v0.1"),    # valid candidate
    ]
    mock_client.models.list.return_value = mock_models_list

    called_models = []

    def fake_create(model, **kwargs):
        called_models.append(model)
        if model == llm_clients.NVIDIA_MODEL:
            raise Exception("DEGRADED function cannot be invoked")
        if model == "mistralai/mixtral-8x7b-instruct-v0.1":
            return MagicMock()
        raise AssertionError(f"known-broken model {model} must never be tried")

    mock_client.chat.completions.create.side_effect = fake_create

    with patch.object(llm_clients, "_nvidia_client_for", return_value=mock_client):
        result = llm_clients.resolve_nvidia_model(0)

    assert result == "mistralai/mixtral-8x7b-instruct-v0.1"
    assert llm_clients.NVIDIA_MODEL in called_models  # primary WAS tried first
    assert "meta/llama-3.3-70b-instruct" not in called_models
    assert "nvidia/llama-3.1-nemotron-70b-instruct" not in called_models

    llm_clients._nvidia_model_cache.clear()


def test_resolve_nvidia_model_returns_primary_when_it_works():
    llm_clients._nvidia_model_cache.clear()

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = MagicMock()

    with patch.object(llm_clients, "_nvidia_client_for", return_value=mock_client):
        result = llm_clients.resolve_nvidia_model(0)

    assert result == llm_clients.NVIDIA_MODEL
    mock_client.models.list.assert_not_called()  # catalog never consulted -- primary worked first try

    llm_clients._nvidia_model_cache.clear()


# ---------------------------------------------------------------------
# Fake Mongo plumbing shared by categorize.py / sentiment.py tests
# ---------------------------------------------------------------------

class FakeCursor(list):
    def limit(self, n):
        return FakeCursor(self[:n])


class FakeCollection:
    def __init__(self, find_result=None):
        self._find_result = find_result or []
        self.set_docs = []

    def find(self, *args, **kwargs):
        return FakeCursor(self._find_result)

    def update_one(self, filt, update, upsert=False):
        self.set_docs.append(update["$set"])


class FakeDB(dict):
    def __missing__(self, key):
        self[key] = FakeCollection()
        return self[key]


def make_entity(platform_id, title="Some Video", description="A description"):
    return {
        "_id": f"youtube:{platform_id}",
        "platform_id": platform_id,
        "title": title,
        "description": description,
    }


CATEGORIES = ["homestay_hospitality", "trekking_outdoor", "off_topic"]


def groq_response(category):
    return {"is_relevant": category != "off_topic", "category": category,
            "themes": ["theme1"], "keywords": ["kw1"]}


def groq_batch_response(category, indices=(0,)):
    """categorize.py now calls classify_category_batch() (index-matched
    JSON array over a batch of entities) instead of the old per-entity
    classify_category() -- this wraps groq_response() into that shape
    for tests that only care about a single successful verdict repeated
    across every index in the batch being resolved."""
    return [{"index": i, **groq_response(category)} for i in indices]


def make_comment(comment_id, text="great homestay"):
    return {"comment_id": comment_id, "text_original": text}


# ---------------------------------------------------------------------
# Multi-account rotation (Part G.1): 3 accounts, first 2 dead, 3rd
# succeeds -- exercised at both the raw cascade level and through
# categorize.py's real fallback walk.
# ---------------------------------------------------------------------

def test_build_cascade_skips_dead_accounts_falls_through_to_third():
    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["k1", "k2", "k3"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])
        assert cascade == ["groq", "groq_2", "groq_3"]

        llm_accounts.mark_dead("groq", 0)
        llm_accounts.mark_dead("groq", 1)

        tier = llm_clients.next_live_tier(cascade, start_index=0)
        assert tier == ("groq_3", 2)


def test_categorize_falls_through_three_dead_groq_accounts_to_gemini():
    entity = make_entity("vid_rot")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["k1", "k2", "k3"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + llm_clients.build_cascade(["gemini"])
        llm_accounts.mark_dead("groq", 0)  # account 1 dead (real TPD earlier)

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name == "groq":
                raise AssertionError("dead account 1 must not be called")
            if client_name in ("groq_2", "groq_3"):
                return None  # outright failure, not dead -- still tried, still fails
            return groq_batch_response("homestay_hospitality")  # gemini succeeds

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert result["written"] == 1
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] == "homestay_hospitality"
    assert "gemini_fallback" in doc["model_version"]


# ---------------------------------------------------------------------
# categorize.py: cascade-driven fallback (Groq -> Gemini -> Gemini ->
# NVIDIA -> Ollama Cloud)
# ---------------------------------------------------------------------

def test_categorize_groq_none_falls_back_to_gemini_success():
    entity = make_entity("vid1")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1", "g2"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + llm_clients.build_cascade(["gemini"])

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name in ("groq", "groq_2"):
                return None  # outright failure
            return groq_batch_response("homestay_hospitality")

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert result["written"] == 1
    assert result["thin_count"] == 0
    assert result["confirmed_count"] == 0  # not confirmed -- only one provider answered

    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] == "homestay_hospitality"
    assert doc["category_confirmed"] is False
    assert doc["thin_flag"] is False
    assert "gemini_fallback" in doc["model_version"]

    # Schema check: "gemini_fallback" must land only in the free-string
    # model_version field, never in a Literal-constrained field (e.g.
    # category is a plain str, not Literal, so this also guards against
    # someone tightening it later without checking this write path).
    validated = SiAnalysis(**doc)
    assert validated.model_version == doc["model_version"]
    assert "gemini_fallback" not in (validated.category or "")


def test_categorize_all_cascade_tiers_fail_thin_flags():
    entity = make_entity("vid2")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["ge1"],
                                             "nvidia": ["n1"], "ollama_cloud": ["o1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + \
            llm_clients.build_cascade(["gemini", "nvidia", "ollama_cloud"])

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", return_value=None):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert result["thin_count"] == 1
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] is None
    assert doc["category_confirmed"] is False
    assert doc["thin_flag"] is True
    assert "llm_call_failed_or_unparseable" in doc["thin_reasons"]
    assert "all_failed" in doc["model_version"]


def test_categorize_all_groq_accounts_fail_falls_back_to_gemini_success():
    entity = make_entity("vid5")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1", "g2"], "gemini": ["ge1", "ge2"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + \
            llm_clients.build_cascade(["gemini"])

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name in ("groq", "groq_2"):
                return None  # all outright failures
            return groq_batch_response("homestay_hospitality")  # gemini succeeds

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert result["written"] == 1
    assert result["thin_count"] == 0
    assert result["confirmed_count"] == 0  # not confirmed -- only one provider answered

    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] == "homestay_hospitality"
    assert doc["category_confirmed"] is False
    assert doc["thin_flag"] is False
    assert "gemini_fallback" in doc["model_version"]

    validated = SiAnalysis(**doc)
    assert validated.model_version == doc["model_version"]


def test_categorize_first_three_fail_falls_back_to_nvidia_success():
    entity = make_entity("vid6")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1", "g2"], "gemini": ["ge1", "ge2"], "nvidia": ["n1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + \
            llm_clients.build_cascade(["gemini", "nvidia"])

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name in ("groq", "groq_2", "gemini", "gemini_2"):
                return None  # everything but nvidia fails
            return groq_batch_response("trekking_outdoor")  # nvidia succeeds

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert result["written"] == 1
    assert result["thin_count"] == 0
    assert result["confirmed_count"] == 0

    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] == "trekking_outdoor"
    assert doc["category_confirmed"] is False
    assert doc["thin_flag"] is False
    assert "nvidia_fallback" in doc["model_version"]

    validated = SiAnalysis(**doc)
    assert validated.model_version == doc["model_version"]


def test_categorize_falls_through_to_ollama_cloud_last_resort():
    entity = make_entity("vid_ollama")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {
        "groq": ["g1"], "gemini": ["ge1"], "nvidia": ["n1"], "ollama_cloud": ["o1"],
    }, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + \
            llm_clients.build_cascade(["gemini", "nvidia", "ollama_cloud"])

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name == "ollama_cloud":
                return groq_batch_response("trekking_outdoor")
            return None

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert result["written"] == 1
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] == "trekking_outdoor"
    assert "ollama_cloud_fallback" in doc["model_version"]

    validated = SiAnalysis(**doc)
    assert validated.model_version == doc["model_version"]


def test_categorize_tpd_dead_flag_skips_groq_for_subsequent_entities():
    entity1 = make_entity("vid1")
    entity2 = make_entity("vid2")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity1, entity2])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1", "g2"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + llm_clients.build_cascade(["gemini"])
        groq_call_count = {"n": 0}

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name == "groq":
                groq_call_count["n"] += 1
                raise AssertionError("Groq must not be called once the daily limit is confirmed dead")
            if client_name == "groq_2":
                return None  # account 2 also fails outright, so gemini is reached
            return groq_batch_response("trekking_outdoor", range(len(entities)))

        # Simulate: TPD already confirmed dead from an earlier call this run.
        llm_accounts.mark_dead("groq", 0)

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert groq_call_count["n"] == 0
    assert result["written"] == 2
    for doc in fake_db["si_analysis"].set_docs:
        assert doc["category"] == "trekking_outdoor"
        assert "gemini_fallback" in doc["model_version"]


def test_categorize_skips_all_dead_or_cooling_tiers_falls_back_to_nvidia():
    entity = make_entity("vid8")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1", "g2"], "gemini": ["ge1", "ge2"], "nvidia": ["n1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + \
            llm_clients.build_cascade(["gemini", "nvidia"])

        llm_accounts.mark_dead("groq", 0)
        llm_accounts.mark_dead("groq", 1)
        llm_accounts.mark_dead("gemini", 0, cooldown_seconds=600)
        llm_accounts.mark_dead("gemini", 1, cooldown_seconds=600)
        llm_accounts.mark_dead("gemini", 0)
        llm_accounts.mark_dead("gemini", 1)

        dead_tier_call_count = {"n": 0}
        dead_tiers = ("groq", "groq_2", "gemini", "gemini_2")

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name in dead_tiers:
                dead_tier_call_count["n"] += 1
                raise AssertionError(f"{client_name} must not be called (dead/cooling down)")
            return groq_batch_response("homestay_hospitality")  # nvidia succeeds

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert dead_tier_call_count["n"] == 0
    assert result["written"] == 1
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] == "homestay_hospitality"
    assert "nvidia_fallback" in doc["model_version"]


def test_categorize_skips_ollama_cloud_call_while_in_cooldown():
    entity = make_entity("vid7")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "ollama_cloud": ["o1"], "nvidia": ["n1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq"])[1:] + llm_clients.build_cascade(["ollama_cloud", "nvidia"])

        llm_accounts.mark_dead("groq", 0)  # groq skipped, same as a real dead-today run
        llm_accounts.mark_dead("ollama_cloud", 0, cooldown_seconds=600)

        ollama_call_count = {"n": 0}

        def fake_classify_category_batch(entities, categories, client_name="groq", run_id=None):
            if client_name == "ollama_cloud":
                ollama_call_count["n"] += 1
                raise AssertionError("Ollama Cloud must not be called while in cooldown")
            if client_name == "nvidia":
                return groq_batch_response("trekking_outdoor")
            return None

        with patch.object(categorize_mod, "get_db", return_value=fake_db), \
             patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", cascade), \
             patch.object(categorize_mod, "classify_category_batch", side_effect=fake_classify_category_batch):
            result = categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert ollama_call_count["n"] == 0
    assert result["written"] == 1
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["category"] == "trekking_outdoor"
    assert "nvidia_fallback" in doc["model_version"]


# ---------------------------------------------------------------------
# sentiment.py: Sarvam primary, cascade-driven cross-check + fallback
# ---------------------------------------------------------------------

def test_sentiment_sarvam_primary_success_no_escalation():
    comments = [make_comment("c1"), make_comment("c2")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"sarvam": ["s1"]}, clear=False):
        cascade = llm_clients.build_cascade(["sarvam"])

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            assert client_name == "sarvam"
            return [{"index": i, "label": "positive", "confidence": "high"} for i in range(len(texts))]

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")

    assert result["written"] == 2
    assert result["thin_count"] == 0
    for doc in fake_db["si_analysis"].set_docs:
        assert doc["sentiment"]["label"] == "positive"
        assert doc["model_version"] == "llm-direct-v1-sarvam-groq-gemini-nvidia-sarvam"


def test_sentiment_primary_response_out_of_range_index_is_discarded_not_indexed():
    """Regression: an out-of-range 'index' value from the primary tier
    (a valid int, but >= len(batch) -- an LLM hallucination, distinct
    from _coerce_index's str-vs-int type problem) must be discarded,
    not used to subscript `texts` directly. Before this fix, an
    out-of-range low-confidence index reached `texts[idx]` while
    building the escalation batch and raised a real IndexError,
    crashing run_sentiment_pass outright -- this took down the live
    si_karjat_youtube_20260828T175023Z run 81% of the way through its
    comments. categorize.py's _index_results() never had this problem:
    it only ever uses the LLM's index as a dict key, never as a list
    subscript."""
    comments = [make_comment("c1")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq", "gemini"])

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            if client_name == "groq":
                return [
                    {"index": 0, "label": "positive", "confidence": "high"},
                    {"index": 5, "label": "negative", "confidence": "low"},  # hallucinated -- batch has 1 item
                ]
            raise AssertionError(
                f"unexpected call to {client_name} -- index 0 was high-confidence and "
                f"shouldn't escalate once the bogus index-5 entry is correctly discarded"
            )

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")  # must not raise IndexError

    assert result["written"] == 1
    assert result["thin_count"] == 0
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["sentiment"]["label"] == "positive"


def test_sentiment_sarvam_fails_falls_back_through_cascade_to_gemini():
    comments = [make_comment("c1")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"sarvam": ["s1"], "groq": ["g1"], "gemini": [],
                                             "gemini": ["ge1"]}, clear=False):
        cascade = llm_clients.build_cascade(["sarvam", "groq", "gemini", "gemini"])

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            if client_name in ("sarvam", "groq"):
                return None
            if client_name == "gemini":
                return [{"index": i, "label": "neutral", "confidence": "high"} for i in range(len(texts))]
            raise AssertionError(f"unexpected tier {client_name}")

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")

    assert result["written"] == 1
    assert result["thin_count"] == 0
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["sentiment"]["label"] == "neutral"
    assert "gemini_fallback" in doc["model_version"]


def test_sentiment_groq_batch_none_falls_back_to_gemini_success():
    comments = [make_comment("c1"), make_comment("c2")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq", "gemini"])

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            if client_name == "groq":
                return None  # whole batch failed outright
            return [
                {"index": i, "label": "positive", "confidence": "high"}
                for i in range(len(texts))
            ]

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")

    assert result["written"] == 2
    assert result["thin_count"] == 0
    for doc in fake_db["si_analysis"].set_docs:
        assert doc["thin_flag"] is False
        assert doc["sentiment"]["label"] == "positive"
        assert "gemini_fallback" in doc["model_version"]

        # Schema check: SentimentResult.method is Literal["llm_direct",
        # "finetuned_classifier"] -- "gemini_fallback" must NOT have
        # been written there. It belongs only in the free-string
        # model_version field. Constructing the real Pydantic model is
        # what would actually catch a regression here (a raw-dict
        # assertion on doc["sentiment"]["method"] would not catch a
        # widened Literal that happens to still accept the string).
        validated = SiAnalysis(**doc)
        assert validated.sentiment.method == "llm_direct"
        assert validated.model_version == doc["model_version"]


def test_sentiment_all_cascade_tiers_fail_outright_thin_flags():
    comments = [make_comment("c1")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq", "gemini"])

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", return_value=None):
            result = sentiment_mod.run_sentiment_pass("run1")

    assert result["thin_count"] == 1
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["sentiment"] is None
    assert doc["thin_flag"] is True
    assert "all_cascade_tiers_failed_or_unavailable" in doc["thin_reasons"]


def test_sentiment_low_confidence_cross_check_tier_unavailable_thin_flags():
    """Distinct from the outright-failure case above: the PRIMARY tier
    succeeds but marks low confidence, and the single cross-check hop
    (the next live tier) gives nothing usable -- per the design kept
    from the original 2-tier behavior, this does NOT continue walking
    further tiers; it's thin immediately."""
    comments = [make_comment("c1")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq", "gemini"])

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            if client_name == "groq":
                return [{"index": 0, "label": "positive", "confidence": "low"}]
            return None  # gemini cross-check unavailable

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")

    assert result["thin_count"] == 1
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["sentiment"] is None
    assert doc["thin_flag"] is True
    assert "both_providers_low_confidence_or_unavailable" in doc["thin_reasons"]


def test_sentiment_escalation_hop_negative_local_index_is_discarded_not_indexed():
    """Regression: the escalation/fallback hop's local_idx (an offset
    into `sorted_indices`, distinct from the global batch index) was
    only upper-bound-checked (`local_idx < len(sorted_indices)`).
    Python allows negative list indexing, so a hallucinated local_idx
    like -1000 on a short sorted_indices list still raised a real
    IndexError -- this is the SECOND, distinct crash that took down
    si_karjat_youtube_20260828T175023Z's resume attempt (150 comments
    after the first out-of-range-index fix was deployed), at
    `sorted_indices[local_idx]` rather than `texts[idx]`."""
    comments = [make_comment("c1")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq", "gemini"])

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            if client_name == "groq":
                return [{"index": 0, "label": "positive", "confidence": "low"}]
            if client_name == "gemini":
                return [
                    {"index": -1000, "label": "negative", "confidence": "high"},  # hallucinated, out of range
                    {"index": 0, "label": "positive", "confidence": "high"},
                ]
            raise AssertionError(f"unexpected tier {client_name}")

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")  # must not raise IndexError

    assert result["written"] == 1
    assert result["thin_count"] == 0
    doc = fake_db["si_analysis"].set_docs[0]
    assert doc["sentiment"]["label"] == "positive"
    assert "groq+gemini_agree" in doc["model_version"]


def test_sentiment_tpd_dead_flag_skips_groq_for_subsequent_batches():
    # BATCH_SIZE is 25, so use enough comments to span two batches.
    comments = [make_comment(f"c{i}") for i in range(30)]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.dict(llm_clients.ACCOUNTS, {"groq": ["g1"], "gemini": ["c1"]}, clear=False):
        cascade = llm_clients.build_cascade(["groq", "gemini"])
        groq_call_count = {"n": 0}

        def fake_classify_sentiment_batch(texts, client_name="sarvam", run_id=None):
            if client_name == "groq":
                groq_call_count["n"] += 1
                raise AssertionError("Groq must not be called once the daily limit is confirmed dead")
            return [{"index": i, "label": "neutral", "confidence": "high"} for i in range(len(texts))]

        llm_accounts.mark_dead("groq", 0)

        with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
             patch.object(sentiment_mod, "SENTIMENT_CASCADE", cascade), \
             patch.object(sentiment_mod, "classify_sentiment_batch", side_effect=fake_classify_sentiment_batch):
            result = sentiment_mod.run_sentiment_pass("run1")

    assert groq_call_count["n"] == 0
    assert result["written"] == 30
    assert result["thin_count"] == 0


# ---------------------------------------------------------------------
# assert_cascade_configured(): the actual root cause of the Coorg run
# (si_coorg_youtube_20260819T074614Z) going 100% thin-flagged on its
# remaining 50,020 sentiment + 4,101 categorize records -- NOT a 404-
# handling bug in the cascade walk (that already fell through to the
# next tier correctly). The manual completion process that scored the
# run's remaining items never had provider keys loaded (ACCOUNTS/the
# cascades are built once, at import time), so every tier was silently
# absent rather than "tried and failed" -- zero error trail, thin_flag
# fired for literally everything. See docstring on
# assert_cascade_configured() itself for the full incident writeup.
# ---------------------------------------------------------------------

def test_assert_cascade_configured_raises_on_empty_cascade():
    with pytest.raises(RuntimeError, match="no LLM provider accounts are configured"):
        assert_cascade_configured([], "SOME_CASCADE")


def test_assert_cascade_configured_passes_on_nonempty_cascade():
    assert_cascade_configured(["groq"], "SOME_CASCADE") is None  # must not raise


def test_run_sentiment_pass_raises_loudly_instead_of_silently_thin_flagging_everything():
    """Reproduces the actual incident: SENTIMENT_CASCADE built with zero
    tiers (as if load_dotenv() never ran before llm_clients was
    imported) must raise immediately, not write a thin-flagged doc per
    comment with no diagnostic trail."""
    comments = [make_comment("c1")]
    fake_db = FakeDB()
    fake_db["si_comments"] = FakeCollection(find_result=comments)

    with patch.object(sentiment_mod, "get_db", return_value=fake_db), \
         patch.object(sentiment_mod, "SENTIMENT_CASCADE", []):
        with pytest.raises(RuntimeError, match="no LLM provider accounts are configured"):
            sentiment_mod.run_sentiment_pass("run1")

    assert fake_db["si_analysis"].set_docs == []  # nothing silently written


def test_run_categorize_pass_raises_loudly_instead_of_silently_thin_flagging_everything():
    entity = make_entity("vid_empty_env")
    fake_db = FakeDB()
    fake_db["si_entities"] = FakeCollection(find_result=[entity])

    with patch.dict(llm_clients.ACCOUNTS, {"groq": []}, clear=False), \
         patch.object(categorize_mod, "get_db", return_value=fake_db), \
         patch.object(categorize_mod, "CATEGORIZE_FALLBACK_CASCADE", []):
        with pytest.raises(RuntimeError, match="no LLM provider accounts are configured"):
            categorize_mod.run_categorize_pass("run1", CATEGORIES)

    assert fake_db["si_analysis"].set_docs == []  # nothing silently written


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
