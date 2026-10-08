"""
Ollama Cloud wrapper -- OpenAI-compatible endpoint, used ONLY as
categorize.py's last-resort tier (never in the sentiment cascade --
that routing is deliberate, see llm_clients.py).

Model: gemma4:31b-cloud, NOT gemma3:12b-cloud (the original ask). Live
catalog check on ollama.com (this pass) shows the entire gemma3:*-cloud
line has been retired -- only two Gemma-family cloud tags exist now:
"gemma4:cloud" (an unpinned default alias -- excluded, this project
pins every model explicitly) and "gemma4:31b-cloud" (the only
concretely-sized one; there is no 12b-size cloud tag anymore).

No documented SLA for this provider, and quota resets are session (5h)
/ weekly (7d) rather than a clean daily cap -- modeling that precisely
isn't worth it, so any 429 here just triggers a short (30 min)
cooldown (see OLLAMA_CLOUD_COOLDOWN_SECONDS) before this account is
retried for real. Treat failures here as routine/expected, not
alarming -- this tier only fires once every provider ahead of it in
the categorize cascade has already failed for an entity.
"""

from openai import OpenAI

OLLAMA_CLOUD_BASE_URL = "https://ollama.com/v1"
OLLAMA_CLOUD_MODEL = "gemma4:31b-cloud"
OLLAMA_CLOUD_COOLDOWN_SECONDS = 1800

_client_cache: dict[int, OpenAI] = {}


def client_for(account_index: int, api_key: str) -> OpenAI:
    if account_index not in _client_cache:
        _client_cache[account_index] = OpenAI(
            base_url=OLLAMA_CLOUD_BASE_URL, api_key=api_key, timeout=30.0, max_retries=0,
        )
    return _client_cache[account_index]
