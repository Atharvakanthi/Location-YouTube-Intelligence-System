"""
Language detection — deliberately the FIRST thing that happens to
comments, before any LLM call. Cheap, local, no API cost.

Purpose: this is what answers "how much of this is actually code-mixed
Kannada-English vs. plain English" with real data instead of an
assumption. The output of this stage is what decides whether the
fine-tuned-classifier project (deferred, see prior conversation) is
worth doing at all for a given location.

Uses py3langid — pure Python, no model download at runtime, fast enough
to run over thousands of short comments in seconds on any machine.
"""

import time

import py3langid as langid

from social_intel.db import get_db


def detect_language(text: str) -> str:
    """Returns an ISO 639-1-ish code, e.g. 'en', 'kn', 'hi'.
    Note: langid is trained on formal text: romanized/code-mixed
    comments will sometimes misclassify as 'en' even when they
    contain Kannada written in Latin script — this is a KNOWN
    limitation, not a silent one. See run_language_composition_report
    for how this is surfaced rather than hidden."""
    if not text or not text.strip():
        return "unknown"
    lang, _confidence = langid.classify(text)
    return lang


def run_language_id_pass(run_id: str) -> dict:
    """Runs over every si_comments doc from this run that doesn't yet
    have lang_detected set, writes the result back, and returns a
    composition summary."""
    db = get_db()
    coll = db["si_comments"]

    pending = list(coll.find({"run_id": run_id, "lang_detected": None}))
    counts: dict[str, int] = {}
    stage_start = time.monotonic()

    # Commit once per 100 comments instead of once per comment -- see
    # Collection.batch_write() in sqlite_store.py. This alone is a
    # minor win now that update_one() itself is an indexed point
    # lookup rather than a full-table scan (that scan, not commit()
    # cost, was the real driver of the multi-hour Chikmagalur run-2
    # stall -- see scripts/diagnose_detect_language_latency.py).
    COMMIT_BATCH_SIZE = 100
    for batch_start in range(0, len(pending), COMMIT_BATCH_SIZE):
        batch = pending[batch_start:batch_start + COMMIT_BATCH_SIZE]
        with coll.batch_write():
            for offset, doc in enumerate(batch):
                i = batch_start + offset
                lang = detect_language(doc["text_original"])
                coll.update_one({"_id": doc["_id"]}, {"$set": {"lang_detected": lang}})
                counts[lang] = counts.get(lang, 0) + 1
                if (i + 1) % 500 == 0:
                    elapsed = time.monotonic() - stage_start
                    print(f"[language_id] progress: {i + 1}/{len(pending)} comments "
                          f"classified, {elapsed:.0f}s elapsed", flush=True)

    total = sum(counts.values())
    composition = {
        lang: {"count": n, "pct": round(100 * n / total, 1) if total else 0}
        for lang, n in sorted(counts.items(), key=lambda kv: -kv[1])
    }

    print(f"[language_id] run {run_id}: {total} comments classified")
    for lang, stats in composition.items():
        print(f"  {lang}: {stats['count']} ({stats['pct']}%)")

    return {"total": total, "composition": composition}
