"""
Standalone diagnostic for the Sarvam sentiment-scoring slowdown observed
during Chikmagalur run 2 (~194s/batch average vs. the ~31s/batch
baseline documented in sarvam_client.py's SARVAM_TIMEOUT_SECONDS
comment). Read-only: does not touch pipeline state, si_runs, or any
Chikmagalur data beyond reading a few real comment texts to build a
realistic batch shape.

Mirrors call_sarvam()'s exact request (same URL, model, max_tokens,
timeout) but keeps the raw `requests.Response` around so we can record
status code and headers on every call, not just failures -- call_sarvam()
itself only returns the parsed content string on success and raises on
failure, which isn't enough for this diagnostic.

Usage:
    PYTHONPATH=. .venv/Scripts/python.exe scripts/diagnose_sarvam_latency.py
"""

import sys
import io
import time
import json

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import requests
from dotenv import load_dotenv

load_dotenv(r"c:\python\location-youtube-intelligence-system\.env")

from social_intel.db import get_db
from social_intel.analysis.sarvam_client import (
    SARVAM_API_URL, SARVAM_MODEL, SARVAM_MAX_TOKENS, SARVAM_TIMEOUT_SECONDS,
)
from social_intel.analysis.llm_clients import ACCOUNTS, _build_sentiment_prompt, BATCH_SIZE

RATE_LIMIT_HEADER_KEYWORDS = ("ratelimit", "retry-after", "x-request-id", "x-ratelimit")


def load_sample_comments(n: int) -> list[str]:
    """Real Chikmagalur comment texts, for a realistic batch shape.
    Falls back to synthetic text if the DB has fewer than n available."""
    db = get_db()
    docs = list(db["si_comments"].find({}))
    texts = [d["text_original"] for d in docs if d.get("text_original")][:n]
    if len(texts) < n:
        texts += [f"synthetic filler comment #{i} about a nice trip to the hills"
                   for i in range(n - len(texts))]
    return texts[:n]


def raw_sarvam_call(api_key: str, prompt: str) -> dict:
    """Same request shape as sarvam_client.call_sarvam(), but returns
    timing + status + headers instead of just parsed content."""
    t0 = time.monotonic()
    result = {
        "start_ts": time.time(),
        "duration_s": None,
        "status_code": None,
        "outcome": None,   # "success" | "http_error" | "timeout" | "connection_error" | "other_error"
        "headers_of_interest": {},
        "error": None,
    }
    try:
        resp = requests.post(
            SARVAM_API_URL,
            headers={"api-subscription-key": api_key},
            json={
                "model": SARVAM_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "max_tokens": SARVAM_MAX_TOKENS,
            },
            timeout=SARVAM_TIMEOUT_SECONDS,
        )
        result["duration_s"] = round(time.monotonic() - t0, 2)
        result["status_code"] = resp.status_code
        result["headers_of_interest"] = {
            k: v for k, v in resp.headers.items()
            if any(kw in k.lower() for kw in RATE_LIMIT_HEADER_KEYWORDS)
        }
        result["all_headers"] = dict(resp.headers)
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage", {})
        result["outcome"] = "success"
        result["usage"] = usage
    except requests.exceptions.Timeout as e:
        result["duration_s"] = round(time.monotonic() - t0, 2)
        result["outcome"] = "timeout"
        result["error"] = str(e)
    except requests.exceptions.ConnectionError as e:
        result["duration_s"] = round(time.monotonic() - t0, 2)
        result["outcome"] = "connection_error"
        result["error"] = str(e)
    except requests.exceptions.HTTPError as e:
        result["duration_s"] = round(time.monotonic() - t0, 2)
        result["outcome"] = "http_error"
        result["error"] = str(e)
    except Exception as e:
        result["duration_s"] = round(time.monotonic() - t0, 2)
        result["outcome"] = "other_error"
        result["error"] = str(e)
    return result


def main():
    accounts = ACCOUNTS["sarvam"]
    print(f"configured sarvam accounts: {len(accounts)}")
    print(f"BATCH_SIZE (production): {BATCH_SIZE}, SARVAM_TIMEOUT_SECONDS: {SARVAM_TIMEOUT_SECONDS}")
    print()

    calls_per_account = 5
    all_results = []

    for acc_idx, api_key in enumerate(accounts):
        account_label = f"account_{acc_idx + 1}"
        print(f"=== {account_label} ===")
        for call_num in range(calls_per_account):
            comments = load_sample_comments(BATCH_SIZE)
            prompt = _build_sentiment_prompt(comments)
            r = raw_sarvam_call(api_key, prompt)
            r["account"] = account_label
            r["call_num"] = call_num
            all_results.append(r)
            print(
                f"  call {call_num + 1}/{calls_per_account}: "
                f"duration={r['duration_s']}s status={r['status_code']} "
                f"outcome={r['outcome']} "
                f"rate_limit_headers={r['headers_of_interest'] or 'none present'}"
                + (f" error={r['error']}" if r["error"] else "")
            )
        print()

    print("=== full raw results (JSON) ===")
    # all_headers omitted from the summary dump to keep it readable;
    # printed once per account above only when non-empty via headers_of_interest.
    slim = [{k: v for k, v in r.items() if k != "all_headers"} for r in all_results]
    print(json.dumps(slim, indent=2, default=str))

    durations = [r["duration_s"] for r in all_results if r["duration_s"] is not None]
    if durations:
        print()
        print(f"min={min(durations)}s max={max(durations)}s "
              f"mean={round(sum(durations)/len(durations), 2)}s "
              f"n={len(durations)}")


if __name__ == "__main__":
    main()
