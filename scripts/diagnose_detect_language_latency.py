"""
Standalone diagnostic for whether detect_language's unbatched
update_one()-per-comment write pattern (social_intel/analysis/
language_id.py) is a plausible multi-hour bottleneck at Chikmagalur's
comment volume (21,614 comments in run 2), following the ~6h48m
unexplained gap found between fetch_comments going quiet and sentiment
starting.

Measures language-detection compute time and the DB write time
SEPARATELY per comment, against ~200 real comments already in the DB.
Writes are idempotent ($set on lang_detected) so safe to re-run.
Read-only otherwise -- does not touch pipeline state or si_runs.

Usage:
    PYTHONPATH=. .venv/Scripts/python.exe scripts/diagnose_detect_language_latency.py
"""

import sys
import io
import time
import json

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv(r"c:\python\location-youtube-intelligence-system\.env")

from social_intel.db import get_db
from social_intel.analysis.language_id import detect_language

SAMPLE_SIZE = 200


def percentile(sorted_vals, pct):
    if not sorted_vals:
        return None
    idx = int(len(sorted_vals) * pct)
    idx = min(idx, len(sorted_vals) - 1)
    return sorted_vals[idx]


def main():
    db = get_db()
    coll = db["si_comments"]

    # si_comments has no location_tags field (that's on si_entities) --
    # scope by the two known Chikmagalur run_ids instead.
    chikmagalur_run_ids = [
        "si_chikmagalur_youtube_20260813T140350Z",
        "si_chikmagalur_youtube_20260813T164404Z",
    ]
    docs = list(coll.find({"run_id": {"$in": chikmagalur_run_ids}}))[:SAMPLE_SIZE]
    if len(docs) < SAMPLE_SIZE:
        docs = list(coll.find({}))[:SAMPLE_SIZE]
    print(f"testing against {len(docs)} real comments")
    print()

    compute_times = []
    write_times = []

    for doc in docs:
        text = doc.get("text_original", "")

        t0 = time.monotonic()
        lang = detect_language(text)
        t1 = time.monotonic()
        coll.update_one({"_id": doc["_id"]}, {"$set": {"lang_detected": lang}})
        t2 = time.monotonic()

        compute_times.append(t1 - t0)
        write_times.append(t2 - t1)

    compute_sorted = sorted(compute_times)
    write_sorted = sorted(write_times)

    def summarize(name, vals_sorted):
        n = len(vals_sorted)
        total = sum(vals_sorted)
        print(f"--- {name} ---")
        print(f"  n={n} total={total:.3f}s mean={total/n*1000:.2f}ms")
        print(f"  min={vals_sorted[0]*1000:.2f}ms max={vals_sorted[-1]*1000:.2f}ms")
        print(f"  p50={percentile(vals_sorted, 0.50)*1000:.2f}ms")
        print(f"  p90={percentile(vals_sorted, 0.90)*1000:.2f}ms")
        print(f"  p99={percentile(vals_sorted, 0.99)*1000:.2f}ms")
        slow = [v for v in vals_sorted if v > 0.1]
        print(f"  count > 100ms: {len(slow)} ({100*len(slow)/n:.1f}%)")
        slow1s = [v for v in vals_sorted if v > 1.0]
        print(f"  count > 1s: {len(slow1s)} ({100*len(slow1s)/n:.1f}%)")
        print()

    summarize("langid compute time (per comment)", compute_sorted)
    summarize("sqlite update_one write time (per comment)", write_sorted)

    n = len(docs)
    total_compute = sum(compute_times)
    total_write = sum(write_times)
    print("=== extrapolation to 21,614 comments (Chikmagalur run 2 volume) ===")
    print(f"  projected total compute time: {total_compute/n*21614:.1f}s "
          f"({total_compute/n*21614/60:.1f} min)")
    print(f"  projected total write time:   {total_write/n*21614:.1f}s "
          f"({total_write/n*21614/60:.1f} min)")
    print(f"  projected total (compute+write, serial): "
          f"{(total_compute+total_write)/n*21614/60:.1f} min "
          f"({(total_compute+total_write)/n*21614/3600:.2f} h)")

    print()
    print("=== raw per-comment write times (ms), in original order ===")
    print(json.dumps([round(t * 1000, 2) for t in write_times]))


if __name__ == "__main__":
    main()
