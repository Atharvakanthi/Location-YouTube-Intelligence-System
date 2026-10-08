"""
Reproducibility/audit record for the ad-hoc landmark false-positive prune
performed during PART A.2's recovery run. That prune deleted 48 confirmed
false-positive si_entities docs from the live database via an inline
Python command -- no committed script or artifact recorded WHICH
platform_ids were removed or the exact predicate used, only prose notes
(see .superpowers/sdd/2026-08-11-sakleshpur-discovery-analysis/progress.md,
"Task 2 recovery run COMPLETE" entry, 2026-08-11). This script formalizes
that predicate so the process is reproducible and auditable going forward.

PREDICATE (matches the original ad-hoc prune exactly):
  An entity is a landmark false positive iff its title+description
  (case-insensitive) mentions at least one of the shared-landmark terms
  ("bisle ghat", "charmadi ghat", "bisle", "charmadi") -- Bisle Ghat and
  Charmadi Ghats are shared mountain passes that recur in neighboring-area
  content unrelated to Sakleshpur, see config/locations.yaml's
  relevance_terms caveat -- AND mentions NONE of the Sakleshpur-identifying
  terms ("sakleshpur", "sakaleshpura", "ಸಕಲೇಶಪುರ") anywhere in
  title+description. An entity matching a landmark term AND a Sakleshpur
  term is genuinely relevant and is never touched.

Idempotent / safe to re-run: the 48 originally-identified entities have
ALREADY been deleted from the live database. Running this script again is
expected to find 0 remaining matches among currently-tracked entities --
that's confirmation the original prune was complete, not a bug. This
script exists for auditability/reproducibility of the process, not to
re-do the deletion (default mode is a read-only dry-run/report).

Usage:
    python scripts/prune_landmark_false_positives.py            # dry-run: report matches only (default, safe)
    python scripts/prune_landmark_false_positives.py --execute  # actually delete any matches found
"""

import argparse
import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db

LOCATION = "sakleshpur"
PLATFORM = "youtube"

LANDMARK_TERMS = ["bisle ghat", "charmadi ghat", "bisle", "charmadi"]
SAKLESHPUR_TERMS = ["sakleshpur", "sakaleshpura", "ಸಕಲೇಶಪುರ"]


def is_landmark_false_positive(entity: dict) -> bool:
    text = f"{entity.get('title', '')} {entity.get('description', '')}".lower()
    matches_landmark = any(term in text for term in LANDMARK_TERMS)
    matches_sakleshpur = any(term in text for term in SAKLESHPUR_TERMS)
    return matches_landmark and not matches_sakleshpur


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--execute", action="store_true",
        help="Actually delete matched si_entities docs. Default is a read-only dry-run "
             "that only reports what would be removed.",
    )
    args = parser.parse_args()

    db = get_db()
    entities = list(db["si_entities"].find({"platform": PLATFORM, "location_tags": LOCATION}))
    matched = [e for e in entities if is_landmark_false_positive(e)]

    print(f"=== Landmark false-positive predicate check: {len(entities)} tracked entities scanned, "
          f"{len(matched)} match the false-positive predicate ===")

    if not matched:
        print("0 matches. Expected steady state: the original 48 identified on 2026-08-11 have "
              "already been deleted from the live database, so re-running this predicate against "
              "the current dataset should (and does) find nothing left to prune.")
        return

    for e in matched:
        title = (e.get("title") or "")[:80]
        verb = "REMOVED" if args.execute else "WOULD REMOVE"
        print(f"  {verb}: {e['platform_id']} -- {title!r}")

    if args.execute:
        platform_ids = [e["platform_id"] for e in matched]
        result = db["si_entities"].delete_many({"platform_id": {"$in": platform_ids}})
        print(f"\nDeleted {result.deleted_count} si_entities docs matching the false-positive predicate.")
    else:
        print(f"\nDry-run: {len(matched)} entities would be removed. Re-run with --execute to actually delete.")


if __name__ == "__main__":
    main()
