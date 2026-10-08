"""
Generates both the Excel workbook and HTML dashboard for a tracked
location/platform, reading directly from the current database state.
Read-only, idempotent, no API calls.

Usage:
    python scripts/generate_reports.py
    python scripts/generate_reports.py --location sakleshpur --platform youtube --output-dir reports/
    python scripts/generate_reports.py --format excel
    python scripts/generate_reports.py --location auroville --report-type timeseries
"""

import argparse
import sys
from pathlib import Path

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.pipeline.readiness import check_full_tier_backfill_gate
from social_intel.reports.excel_report import generate_excel_report
from social_intel.reports.html_report import generate_html_report
from social_intel.reports.time_series import DEFAULT_MONTHLY_FROM
from social_intel.reports.time_series_report import generate_timeseries_reports


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--location", default="sakleshpur")
    parser.add_argument("--platform", default="youtube")
    parser.add_argument("--output-dir", default="reports/")
    parser.add_argument("--format", choices=["both", "excel", "html"], default="both")
    parser.add_argument("--report-type", choices=["standard", "timeseries"], default="standard",
                         help="'timeseries' writes a separate <location>_<platform>_timeseries_* report with "
                              "every metric shown monthly AND yearly (no sentiment). Default 'standard' is the "
                              "existing report, unchanged.")
    parser.add_argument("--monthly-from", type=int, default=DEFAULT_MONTHLY_FROM,
                         help="First year of the monthly series for --report-type timeseries "
                              "(yearly always starts at the first upload).")
    parser.add_argument("--force", action="store_true",
                         help="Generate even if the full-tier backfill gate fails, and suppress the "
                              "provisional banner/Report Status sheet in the output -- use only when "
                              "the current backfill state has been deliberately accepted as final. "
                              "Default is to refuse.")
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    db = get_db()

    # Fail clearly, not with an unhelpful stack trace, if the DB has
    # nothing for this location/platform yet.
    n_entities = db["si_entities"].count_documents({"location_tags": args.location, "platform": args.platform})
    if n_entities == 0:
        print(f"No data found for location={args.location!r} platform={args.platform!r}. "
              "Nothing to report on -- run the pipeline for this location/platform first.")
        sys.exit(1)

    # Refuse (by default) to generate a report while any budget_tier="full"
    # channel is still mid-backfill -- every aggregate number in the
    # report would be a moving target, not "current state." --force
    # exists for deliberately-partial/diagnostic reports.
    gate = check_full_tier_backfill_gate(db, args.location, args.platform)
    if not gate["passed"]:
        n_incomplete = len(gate["incomplete_channels"])
        if not args.force:
            print(f"Full-tier backfill gate FAILED for location={args.location!r} platform={args.platform!r}: "
                  f"{n_incomplete} full-tier channel(s) not yet history_complete.")
            for c in gate["incomplete_channels"]:
                pct = f"{c['pct_complete']}% complete" if c["pct_complete"] is not None \
                    else "% complete unknown (channel_total_video_count not backfilled)"
                print(f"  - {c['channel_title']} ({c['channel_id']}): "
                      f"{c['videos_checked_lifetime']} videos checked, {pct}")
            print("Refusing to generate a report against incomplete full-tier backfill data. "
                  "Pass --force to override and generate anyway.")
            sys.exit(1)
        else:
            print(f"WARNING: full-tier backfill gate failed ({n_incomplete} channel(s) incomplete) "
                  "-- proceeding anyway because --force was passed.")

    if args.report_type == "timeseries":
        excel_path = output_dir / f"{args.location}_{args.platform}_timeseries_report.xlsx"
        html_path = output_dir / f"{args.location}_{args.platform}_timeseries_dashboard.html"
        result = generate_timeseries_reports(
            db, args.location, args.platform,
            str(excel_path) if args.format in ("both", "excel") else None,
            str(html_path) if args.format in ("both", "html") else None,
            monthly_from=args.monthly_from,
            partial_notice=(
                "PARTIAL DATA: generated with --force while "
                f"{len(gate['incomplete_channels'])} full-tier channel(s) were not fully backfilled "
                f"({', '.join(c['channel_title'].strip() for c in gate['incomplete_channels'][:8])}). "
                "Older uploads from these channels may be missing, so earlier years can be undercounted."
            ) if not gate["passed"] else None,
        )
        if args.format in ("both", "excel"):
            print(f"Excel time-series report: {excel_path}")
        if args.format in ("both", "html"):
            print(f"HTML time-series dashboard: {html_path}")
        print(f"  Yearly periods: {result['yearly_periods']}, monthly periods: {result['monthly_periods']}")
        print("\nData gaps:")
        print(f"  videos_without_stats_snapshot: {result['videos_without_stats_snapshot']}")
        print(f"  entities_without_category: {result['entities_without_category']}")
        return

    excel_path = output_dir / f"{args.location}_{args.platform}_report.xlsx"
    html_path = output_dir / f"{args.location}_{args.platform}_dashboard.html"

    excel_result = None
    html_result = None

    if args.format in ("both", "excel"):
        excel_result = generate_excel_report(db, args.location, args.platform, str(excel_path),
                                              suppress_provisional_banner=args.force)
        print(f"Excel report: {excel_path}")
        print(f"  Sheets: {len(excel_result['sheets_written'])}")
        for sheet, count in excel_result["row_counts"].items():
            print(f"    {sheet}: {count} rows")

    if args.format in ("both", "html"):
        html_result = generate_html_report(db, args.location, args.platform, str(html_path),
                                            suppress_provisional_banner=args.force)
        print(f"HTML dashboard: {html_path}")

    data_gaps = (excel_result or html_result or {}).get("data_gaps", {})
    if data_gaps:
        print("\nData gaps:")
        for key, value in data_gaps.items():
            print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
