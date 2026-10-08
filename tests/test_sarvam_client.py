from unittest.mock import MagicMock, patch

import pytest

from social_intel.analysis import sarvam_client


def _fake_response(content="OK", prompt_tokens=10, completion_tokens=2, status=200):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }
    resp.raise_for_status = MagicMock() if status == 200 else MagicMock(
        side_effect=Exception(f"{status} error")
    )
    return resp


def test_call_sarvam_returns_content_and_uses_subscription_key_header():
    with patch.object(sarvam_client.requests, "post", return_value=_fake_response()) as mock_post:
        result = sarvam_client.call_sarvam("fake-key", "say ok", run_id=None, account_label="account_1")

    assert result == "OK"
    _, kwargs = mock_post.call_args
    assert kwargs["headers"]["api-subscription-key"] == "fake-key"
    assert kwargs["json"]["model"] == sarvam_client.SARVAM_MODEL


def test_call_sarvam_sends_max_tokens_within_the_starter_tier_cap():
    """Confirmed live: sarvam-105b is a reasoning model that burns its
    whole default token budget on reasoning_content and returns
    content=null (finish_reason="length") on real multi-item batch
    prompts if max_tokens isn't set. The starter subscription tier
    hard-rejects any max_tokens above 4096 (live 400, not a silent
    clamp) -- this test guards against ever raising the default past
    that real ceiling as much as it guards against omitting it."""
    with patch.object(sarvam_client.requests, "post", return_value=_fake_response()) as mock_post:
        sarvam_client.call_sarvam("fake-key", "say ok", run_id=None, account_label="account_1")

    _, kwargs = mock_post.call_args
    assert kwargs["json"]["max_tokens"] == sarvam_client.SARVAM_MAX_TOKENS
    assert kwargs["json"]["max_tokens"] <= 4096


def test_call_sarvam_default_timeout_accommodates_real_batch_latency():
    """A real 25-comment batch took ~31s end-to-end (reasoning
    dominates, not network) -- the old 20.0s default was timing out on
    every real batch call before it ever got a response."""
    with patch.object(sarvam_client.requests, "post", return_value=_fake_response()) as mock_post:
        sarvam_client.call_sarvam("fake-key", "say ok", run_id=None, account_label="account_1")

    _, kwargs = mock_post.call_args
    assert kwargs["timeout"] == sarvam_client.SARVAM_TIMEOUT_SECONDS
    assert kwargs["timeout"] >= 30.0


def test_call_sarvam_records_cost_when_run_id_given():
    with patch.object(sarvam_client.requests, "post", return_value=_fake_response(
        prompt_tokens=1_000_000, completion_tokens=1_000_000,
    )), patch.object(sarvam_client.quota, "record_usage") as mock_record:
        sarvam_client.call_sarvam("fake-key", "say ok", run_id="run1", account_label="account_1")

    mock_record.assert_called_once()
    args, kwargs = mock_record.call_args
    assert args[0] == "run1"
    assert args[1] == "sarvam"
    expected_cost_usd = (
        sarvam_client.SARVAM_INR_PER_1M_INPUT + sarvam_client.SARVAM_INR_PER_1M_OUTPUT
    ) * sarvam_client.USD_PER_INR
    assert kwargs["cost_usd"] == pytest.approx(expected_cost_usd)


def test_call_sarvam_skips_cost_tracking_without_run_id():
    with patch.object(sarvam_client.requests, "post", return_value=_fake_response()), \
         patch.object(sarvam_client.quota, "record_usage") as mock_record:
        sarvam_client.call_sarvam("fake-key", "say ok", run_id=None, account_label="account_1")

    mock_record.assert_not_called()


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
