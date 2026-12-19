"""
One-off backfill: import human confirm/dismiss decisions from the legacy
data/flag_status.json into flags.review_status.

Matches on flag_key, which is reconcile.py's stable sha1(type|fields)[:10] - the
same key the JSON file used, which is exactly why those decisions are portable
at all.

Safe to run repeatedly: a decision already matching the DB is reported as
"unchanged" rather than rewritten, so a second run applies nothing. Flag keys
absent from the DB are skipped and listed, never invented - a flag row has to
exist first, because review_status hangs off it.

Does NOT delete or modify the JSON file.

    python backfill_flag_status.py            # apply
    python backfill_flag_status.py --dry-run  # report only, change nothing
"""
import argparse
import json
import os
import sys

from sqlalchemy import func, select

import config
import db
from models import Flag, REVIEW_STATUSES


def load_legacy_decisions(path):
    if not os.path.exists(path):
        print(f"No legacy status file at {path} - nothing to backfill.")
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def current_status_counts(session):
    rows = session.execute(
        select(Flag.review_status, func.count()).group_by(Flag.review_status)
    ).all()
    counts = {status: 0 for status in REVIEW_STATUSES}
    for status, count in rows:
        counts[status] = int(count)
    return counts


def print_counts(label, counts):
    total = sum(counts.values())
    rendered = "  ".join(f"{status}={counts[status]}" for status in REVIEW_STATUSES)
    print(f"{label:<8} {rendered}   (total flags: {total})")


def backfill(dry_run=False):
    decisions = load_legacy_decisions(config.FLAG_STATUS_FILE)
    if not decisions:
        return 0

    print(f"Read {len(decisions)} decision(s) from {config.FLAG_STATUS_FILE}\n")

    applied, unchanged, skipped, invalid = [], [], [], []

    with db.session_scope() as session:
        before = current_status_counts(session)
        print_counts("BEFORE", before)

        for flag_key, status in decisions.items():
            if status not in REVIEW_STATUSES:
                invalid.append((flag_key, status))
                continue

            flag = session.scalars(
                select(Flag).where(Flag.flag_key == flag_key)
            ).first()

            if flag is None:
                skipped.append((flag_key, status))
                continue

            if flag.review_status == status:
                unchanged.append((flag_key, status))
                continue

            # Capture the old value BEFORE mutating, or the report just prints
            # "confirmed -> confirmed" for every row.
            previous_status = flag.review_status
            if not dry_run:
                flag.review_status = status
            applied.append((flag_key, previous_status, status))

        if dry_run:
            session.rollback()
            after = before
        else:
            session.flush()
            after = current_status_counts(session)

        print_counts("AFTER", after)

    print()
    if applied:
        print(f"Applied ({len(applied)}):")
        for flag_key, was, now in applied:
            arrow = f"{was} -> {now}" if not dry_run else f"{was} -> {now} (dry run)"
            print(f"   {flag_key}  {arrow}")
    if unchanged:
        print(f"Already correct, left alone ({len(unchanged)}):")
        for flag_key, status in unchanged:
            print(f"   {flag_key}  already {status}")
    if skipped:
        print(f"Skipped - flag_key not present in the database ({len(skipped)}):")
        for flag_key, status in skipped:
            print(f"   {flag_key}  (wanted {status})")
    if invalid:
        print(f"Skipped - not a valid status ({len(invalid)}):")
        for flag_key, status in invalid:
            print(f"   {flag_key}  (found {status!r})")

    print(
        f"\nSummary: {len(applied)} applied, {len(unchanged)} already correct, "
        f"{len(skipped)} skipped (missing), {len(invalid)} skipped (invalid)."
    )
    print(f"{config.FLAG_STATUS_FILE} left untouched.")
    return len(applied)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would change without writing anything.")
    args = parser.parse_args()

    if args.dry_run:
        print("DRY RUN - no changes will be written.\n")
    backfill(dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
