#!/usr/bin/env python
"""
Part F connectivity smoke test -- ONE trivial, cheap, REAL call per
configured account across every provider, confirming the key is valid,
the pinned model resolves, and a real response comes back. Not part of
the pytest suite (it makes live network calls, and Sarvam calls spend
real money, if a negligible amount). Run manually:

    python scripts/smoke_test_accounts.py

Prints a clean table: provider | account | model | status. Does NOT
touch si_runs/si_channels/si_entities or any pipeline state -- this is
pure connectivity verification, no persistence.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv()

from social_intel.analysis import llm_clients, sarvam_client, ollama_cloud_client
from social_intel.collectors.youtube import _load_youtube_keys
from googleapiclient.discovery import build as build_youtube

# A stable, long-lived, well-known public video for the cheap
# videos.list smoke test (1 unit, general bucket).
KNOWN_PUBLIC_VIDEO_ID = "dQw4w9WgXcQ"

results = []  # (provider, account_label, model, status)


def _try(provider: str, account_idx: int, model: str, fn):
    label = f"account_{account_idx + 1}"
    try:
        fn()
        results.append((provider, label, model, "OK"))
        print(f"[smoke] {provider} {label} ({model}): OK")
    except Exception as e:
        err = str(e)[:300]
        results.append((provider, label, model, f"FAILED: {err}"))
        print(f"[smoke] {provider} {label} ({model}): FAILED: {err}")


def test_groq():
    for idx in range(len(llm_clients.ACCOUNTS["groq"])):
        def call(idx=idx):
            client = llm_clients._groq_client_for(idx)
            client.chat.completions.create(
                model=llm_clients.GROQ_MODEL,
                messages=[{"role": "user", "content": "Say OK"}], max_tokens=5,
            )
        _try("groq", idx, llm_clients.GROQ_MODEL, call)


def test_gemini():
    for idx in range(len(llm_clients.ACCOUNTS["gemini"])):
        def call(idx=idx):
            client = llm_clients._gemini_client_for(idx)
            client.models.generate_content(model=llm_clients.GEMINI_MODEL, contents="Say OK")
        _try("gemini", idx, llm_clients.GEMINI_MODEL, call)


def test_nvidia():
    for idx in range(len(llm_clients.ACCOUNTS["nvidia"])):
        def call(idx=idx):
            model_id = llm_clients.resolve_nvidia_model(idx)
            if not model_id:
                raise RuntimeError("resolve_nvidia_model returned None -- primary + all catalog candidates unavailable")
            client = llm_clients._nvidia_client_for(idx)
            client.chat.completions.create(
                model=model_id, messages=[{"role": "user", "content": "Say OK"}], max_tokens=5,
            )
        _try("nvidia", idx, "dynamic (resolve_nvidia_model)", call)


def test_sarvam():
    for idx in range(len(llm_clients.ACCOUNTS["sarvam"])):
        def call(idx=idx):
            sarvam_client.call_sarvam(
                llm_clients.ACCOUNTS["sarvam"][idx], "Say OK", run_id=None, account_label=f"account_{idx+1}",
            )
        _try("sarvam", idx, sarvam_client.SARVAM_MODEL, call)


def test_ollama_cloud():
    for idx in range(len(llm_clients.ACCOUNTS["ollama_cloud"])):
        def call(idx=idx):
            client = ollama_cloud_client.client_for(idx, llm_clients.ACCOUNTS["ollama_cloud"][idx])
            client.chat.completions.create(
                model=ollama_cloud_client.OLLAMA_CLOUD_MODEL,
                messages=[{"role": "user", "content": "Say OK"}], max_tokens=5,
            )
        _try("ollama_cloud", idx, ollama_cloud_client.OLLAMA_CLOUD_MODEL, call)


def test_youtube():
    keys = _load_youtube_keys()
    for idx, key in enumerate(keys):
        def call(key=key):
            svc = build_youtube("youtube", "v3", developerKey=key)
            resp = svc.videos().list(part="id", id=KNOWN_PUBLIC_VIDEO_ID).execute()
            if not resp.get("items"):
                raise RuntimeError("videos.list returned no items for a known public video ID")
        _try("youtube", idx, "videos.list (general bucket, 1 unit)", call)


if __name__ == "__main__":
    print("=== Part F connectivity smoke test -- real, live calls ===\n")
    test_groq()
    test_gemini()
    test_nvidia()
    test_sarvam()
    test_ollama_cloud()
    test_youtube()

    print("\n=== Summary ===")
    print(f"{'Provider':<14}{'Account':<12}{'Model':<40}{'Status'}")
    for provider, label, model, status in results:
        print(f"{provider:<14}{label:<12}{model:<40}{status}")

    failed = [r for r in results if not r[3].startswith("OK")]
    print(f"\n{len(results) - len(failed)}/{len(results)} accounts OK.")
    if failed:
        print(f"{len(failed)} FAILED -- see exact errors above/in the table.")
        sys.exit(1)
