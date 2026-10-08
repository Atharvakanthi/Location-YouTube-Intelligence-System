"""
Unattended driver: repeat run_backfill_without_comments.py passes for a
location until the full-tier backfill gate passes, then generate the
monthly+yearly timeseries report.

- A pass that makes no progress (no new videos AND no channel advanced --
  typically daily YouTube quota exhausted) sleeps and retries, so it rides
  through the Pacific-midnight quota reset instead of burning attempts.
- Hard caps keep it from running forever: MAX_PASSES total, and
  MAX_STALLS consecutive no-progress passes. If a cap is hit the report is
  still generated, with --force and an explicit PARTIAL DATA notice
  (generate_reports.py adds it), and the exit message says so.

Usage:
    python scripts/autopilot_backfill_and_report.py --location auroville
"""
import argparse
import os
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))

from social_intel.db import get_db
from social_intel.pipeline.readiness import check_full_tier_backfill_gate

MAX_PASSES = 15
MAX_STALLS = 8
STALL_SLEEP_S = 3600


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def snapshot(location, platform):
    db = get_db()
    gate = check_full_tier_backfill_gate(db, location, platform)
    entities = db["si_entities"].count_documents({"location_tags": location, "platform": platform})
    checked = sum(c["videos_checked_lifetime"] for c in gate["incomplete_channels"])
    return {"gate": gate, "entities": entities, "checked": checked,
            "incomplete": len(gate["incomplete_channels"])}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--location", required=True)
    ap.add_argument("--platform", default="youtube")
    args = ap.parse_args()
    py = sys.executable

    state = snapshot(args.location, args.platform)
    log(f"start: {state['entities']} videos, {state['incomplete']} incomplete channel(s)")
    passes = stalls = 0
    while not state["gate"]["passed"] and passes < MAX_PASSES and stalls < MAX_STALLS:
        passes += 1
        log(f"pass {passes}: running backfill (no comments/sentiment)")
        rc = subprocess.run([py, "-u", "scripts/run_backfill_without_comments.py",
                             "--location", args.location, "--platform", args.platform],
                            cwd=ROOT, stdout=open(os.path.join(ROOT, "logs", f"{args.location}_autopilot_pass{passes}.log"), "w"),
                            stderr=subprocess.STDOUT).returncode
        new = snapshot(args.location, args.platform)
        progressed = new["entities"] > state["entities"] or new["checked"] > state["checked"] \
            or new["incomplete"] < state["incomplete"]
        log(f"pass {passes} exit={rc}: {new['entities']} videos (+{new['entities'] - state['entities']}), "
            f"{new['incomplete']} incomplete channel(s), gate={'PASSED' if new['gate']['passed'] else 'not yet'}")
        stalls = 0 if progressed else stalls + 1
        state = new
        if not state["gate"]["passed"] and not progressed:
            log(f"no progress (stall {stalls}/{MAX_STALLS}) -- likely quota exhausted; sleeping {STALL_SLEEP_S}s")
            time.sleep(STALL_SLEEP_S)

    passed = state["gate"]["passed"]
    cmd = [py, "scripts/generate_reports.py", "--location", args.location, "--platform", args.platform,
           "--report-type", "timeseries"]
    if not passed:
        log(f"CAP REACHED with {state['incomplete']} channel(s) incomplete -- generating with --force + PARTIAL notice")
        cmd.append("--force")
    log("generating timeseries report")
    env = {**os.environ, "PYTHONPATH": ROOT, "PYTHONIOENCODING": "utf-8"}
    out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
    print(out.stdout[-1500:], flush=True)
    log(("DONE: report generated from COMPLETE data" if passed else "DONE: PARTIAL report generated")
        + f" (generate_reports exit={out.returncode})")


if __name__ == "__main__":
    main()
