"""
Generic per-account dead/cooldown state for multi-account LLM provider
pools. Replaces the old pattern of one named boolean/float per
provider (_GROQ_DAILY_LIMIT_DEAD, _GROQ_2_DAILY_LIMIT_DEAD, ...) with
a single dict keyed by (provider, account_index), so an N-account pool
needs no new module-level names as N grows.

Two distinct failure shapes, both expressed as "dead until a
timestamp" -- same distinction llm_clients.py already drew per-provider
before this refactor, just unified into one mechanism:
  - Permanent-for-this-process (Groq TPD, Gemini RPD): dead until the
    process exits -- mark_dead(..., cooldown_seconds=None).
  - Time-boxed cooldown (Ollama Cloud 429): dead until
    now + cooldown_seconds, then retried for real (the window may have
    partially refilled).

client_name()/parse_client_name() encode account_index into the same
human-readable strings already used in model_version tags and test
mocks today: account 0 (the first configured key) has no suffix
("groq"), account 1+ get a 1-based numeric suffix ("groq_2", "groq_3"),
matching the pre-refactor "groq" / "groq_2" convention exactly so
existing model_version strings and log lines don't change shape.
"""

import time

_dead_until: dict[tuple[str, int], float] = {}


def mark_dead(provider: str, account_index: int, cooldown_seconds: float | None = None) -> None:
    until = (time.time() + cooldown_seconds) if cooldown_seconds is not None else float("inf")
    _dead_until[(provider, account_index)] = until


def is_dead(provider: str, account_index: int) -> bool:
    return time.time() < _dead_until.get((provider, account_index), 0.0)


def reset_all() -> None:
    """Test-only: clear all dead/cooldown state between tests."""
    _dead_until.clear()


def client_name(provider: str, account_index: int) -> str:
    return provider if account_index == 0 else f"{provider}_{account_index + 1}"


def parse_client_name(name: str) -> tuple[str, int]:
    if "_" in name:
        provider, suffix = name.rsplit("_", 1)
        if suffix.isdigit():
            return provider, int(suffix) - 1
    return name, 0
