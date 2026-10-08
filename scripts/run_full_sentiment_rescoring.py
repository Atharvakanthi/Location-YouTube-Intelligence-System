"""
One-off re-scoring pass: runs the Sarvam-primary sentiment cascade
against ALL previously-collected si_comments, not scoped to one run_id.
The last real sentiment run (2026-08-10 17:10) predates the Sarvam-
primary refactor (2026-08-11 14:52), so the existing sentiment dataset
never actually exercised Sarvam -- every comment was scored under the
old Groq cascade. This re-scores everything so Sarvam's
actual performance on this comment style (majority English, ~5% Kannada,
noisy romanized/code-mixed tail) can be evaluated with real data.

Overwrites existing si_analysis comment docs in place (already
upsert-by-target_id, same pattern as run_full_recategorization.py).

Usage:
    python scripts/run_full_sentiment_rescoring.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.analysis.sentiment import run_sentiment_pass


def _now():
    return datetime.now(timezone.utc)


def main():
    db = get_db()
    comments = list(db["si_comments"].find({}))
    run_id = f"si_sakleshpur_youtube_sarvam_rescoring_{_now().strftime('%Y%m%dT%H%M%SZ')}"

    # quota.record_usage() (Sarvam's real $ cost tracking) does a plain
    # update_one against si_runs, no upsert -- silently no-ops if this
    # doc doesn't exist first. Without this, a prior run of this exact
    # script left zero cost visibility for real Sarvam spend.
    db["si_runs"].insert_one({
        "_id": run_id,
        "location": "sakleshpur",
        "platform": "youtube",
        "started_at": _now(),
        "completed_at": None,
        "status": "running",
        "stages_completed": [],
        "quota_used": {},
        "quota_cost_usd": 0.0,
        "failure_reason": None,
    })

    print(f"=== Sarvam re-scoring: {len(comments)} comments, run_id={run_id} ===")
    result = run_sentiment_pass(run_id, comments=comments)
    print(f"\n=== Done: {result} ===")

    db["si_runs"].update_one(
        {"_id": run_id}, {"$set": {"status": "completed", "completed_at": _now()}},
    )
    final_run = db["si_runs"].find_one({"_id": run_id})
    print(f"\nSarvam cost this run: ${final_run.get('quota_cost_usd', 0.0):.4f}")
    print(f"Quota used this run: {final_run.get('quota_used', {})}")

    counts = {}
    for doc in db["si_analysis"].find({"run_id": run_id, "analysis_target": "comment"}):
        mv = doc.get("model_version", "")
        counts[mv] = counts.get(mv, 0) + 1
    print("\nResolution method breakdown:")
    for mv, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {mv}: {n}")


if __name__ == "__main__":
    main()
