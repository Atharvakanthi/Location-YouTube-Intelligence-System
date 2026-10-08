import time
import pytest

from social_intel.analysis import llm_accounts


@pytest.fixture(autouse=True)
def _reset():
    llm_accounts.reset_all()
    yield
    llm_accounts.reset_all()


def test_account_starts_alive():
    assert llm_accounts.is_dead("groq", 0) is False


def test_permanent_dead_flag_stays_dead():
    llm_accounts.mark_dead("groq", 0)
    assert llm_accounts.is_dead("groq", 0) is True


def test_permanent_dead_flag_is_per_account_index():
    llm_accounts.mark_dead("groq", 0)
    assert llm_accounts.is_dead("groq", 1) is False


def test_permanent_dead_flag_is_per_provider():
    llm_accounts.mark_dead("groq", 0)
    assert llm_accounts.is_dead("gemini", 0) is False


def test_cooldown_expires():
    llm_accounts.mark_dead("ollama_cloud", 0, cooldown_seconds=0.05)
    assert llm_accounts.is_dead("ollama_cloud", 0) is True
    time.sleep(0.1)
    assert llm_accounts.is_dead("ollama_cloud", 0) is False


def test_client_name_account_zero_has_no_suffix():
    assert llm_accounts.client_name("groq", 0) == "groq"


def test_client_name_account_one_plus_has_numeric_suffix():
    assert llm_accounts.client_name("groq", 1) == "groq_2"
    assert llm_accounts.client_name("groq", 2) == "groq_3"


def test_parse_client_name_round_trips():
    assert llm_accounts.parse_client_name("groq") == ("groq", 0)
    assert llm_accounts.parse_client_name("groq_2") == ("groq", 1)
    assert llm_accounts.parse_client_name("ollama_cloud_3") == ("ollama_cloud", 2)
    assert llm_accounts.parse_client_name("ollama_cloud") == ("ollama_cloud", 0)


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
