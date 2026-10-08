from social_intel.analysis import ollama_cloud_client


def test_client_for_uses_ollama_cloud_base_url():
    client = ollama_cloud_client.client_for(0, "fake-key")
    assert str(client.base_url).rstrip("/") == ollama_cloud_client.OLLAMA_CLOUD_BASE_URL


def test_client_for_caches_by_account_index():
    a = ollama_cloud_client.client_for(0, "fake-key")
    b = ollama_cloud_client.client_for(0, "fake-key")
    assert a is b


def test_client_for_different_accounts_are_different_clients():
    a = ollama_cloud_client.client_for(0, "key-a")
    b = ollama_cloud_client.client_for(1, "key-b")
    assert a is not b


if __name__ == "__main__":
    import pytest
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
