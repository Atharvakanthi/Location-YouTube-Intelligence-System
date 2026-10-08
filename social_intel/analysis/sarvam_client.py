"""
Sarvam AI chat-completions wrapper -- pay-per-use after ~Rs 100 free
credit per account, unlike every other LLM provider in this project
(all free-tier-forever). Every call's cost is tracked into
si_runs.quota_cost_usd.

Model: sarvam-105b, NOT sarvam-30b. sarvam-30b (the original ask) is
marked deprecated on docs.sarvam.ai as of this pass -- the live
/v1/chat/completions endpoint serves only sarvam-105b and
sarvam-105b-conversations. sarvam-105b is the plain (non-conversation-
history) completion model, matching how this project calls it (one
independent prompt per call, no multi-turn state).

Pricing confirmed at docs.sarvam.ai/api/pricing: Rs 29.28/1M input
tokens, Rs 73.2/1M output tokens. USD_PER_INR is an approximate,
periodically-stale FX constant -- same caveat as any
COST_PER_READ_USD ("verify current rate before relying on this").
Precision here matters less than for X's real per-run spend cap, since
Sarvam's ceiling per account is the ~Rs 100 free credit, not a
configured USD budget.
"""

import requests

from social_intel import quota

SARVAM_MODEL = "sarvam-105b"
SARVAM_API_URL = "https://api.sarvam.ai/v1/chat/completions"
SARVAM_INR_PER_1M_INPUT = 29.28
SARVAM_INR_PER_1M_OUTPUT = 73.2
USD_PER_INR = 1 / 87.0

# sarvam-105b is a REASONING model -- it emits a full chain-of-thought
# (response.choices[0].message.reasoning_content) before writing the
# final answer into .content. Confirmed live: a real 25-comment batch
# with no max_tokens set hit "finish_reason": "length" after burning
# its whole budget on reasoning, leaving content=null. The starter
# subscription tier hard-caps max_tokens at 4096 (confirmed via a live
# 400: "max_tokens (8000) exceeds the maximum allowed ... (starter):
# 4096") -- higher values are rejected outright, not silently clamped.
# A real 25-item batch used 2888/4096 completion tokens (~70%) to
# finish reasoning + answer in one live test.
SARVAM_MAX_TOKENS = 4096
# A real 25-item batch took ~31s end-to-end (reasoning dominates the
# latency, not network) -- the previous 20.0s default was timing out
# on every real batch call, silently degrading every call to a fallback-
# tier resolution instead of a genuine Sarvam answer.
SARVAM_TIMEOUT_SECONDS = 60.0


def _cost_usd(prompt_tokens: int, completion_tokens: int) -> float:
    inr = (prompt_tokens / 1_000_000) * SARVAM_INR_PER_1M_INPUT \
        + (completion_tokens / 1_000_000) * SARVAM_INR_PER_1M_OUTPUT
    return inr * USD_PER_INR


def call_sarvam(api_key: str, prompt: str, run_id: str | None, account_label: str,
                 timeout: float = SARVAM_TIMEOUT_SECONDS, max_tokens: int = SARVAM_MAX_TOKENS) -> str:
    """Returns the raw text content. Raises requests.RequestException on
    any HTTP-level failure -- callers (llm_clients._call_llm_json)
    catch it the same way every other provider branch is caught.

    max_tokens is REQUIRED for real batch prompts -- see SARVAM_MAX_TOKENS'
    docstring above. Without it, a reasoning model like sarvam-105b can
    burn its whole default budget on reasoning_content and return
    content=null (finish_reason="length") on exactly the multi-item
    batch prompts this project actually sends, while trivial one-line
    prompts succeed -- easy to miss in a quick smoke test."""
    resp = requests.post(
        SARVAM_API_URL,
        headers={"api-subscription-key": api_key},
        json={
            "model": SARVAM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": max_tokens,
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()

    usage = data.get("usage", {})
    if run_id:
        cost = _cost_usd(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
        quota.record_usage(run_id, "sarvam", account_label, units=1, cost_usd=cost)

    return data["choices"][0]["message"]["content"]
