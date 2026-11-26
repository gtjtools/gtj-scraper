#!/usr/bin/env python3
"""
Fill the per-airframe fields that make sister ships score differently.

WHY THIS EXISTS
---------------
Every tail on one certificate was scoring the same, and the cause was not the
shape of any curve — it was that the per-tail inputs were empty:

    mfr_year (-> aircraft_age_years)   3,295 of 13,096   25%
    fractional_owner                           0         0%
    registration status / expiry           absent         —

Mht (§5.1) is already a continuous quadratic peaking at 3.5 years, and Ost
(§5.2) already grades exclusive / fractional / managed. Both were being fed
defaults, so a 2024 hull and a 1978 hull resolved to identical multipliers.
MASTER.txt carries all of it, for 11,448 of our 12,437 matched tails (92%).

WHAT IT WRITES
--------------
    mfr_year          YEAR MFR            -> aircraft_age_years, so Mht moves
    fractional_owner  FRACT OWNER = 'Y'   -> Ost fractional band
    extra_attributes.faa_type_registrant  -> Ost ownership spectrum
    extra_attributes.faa_status_code       -> Ost title-risk band
    extra_attributes.faa_expiration_date   -> Ost imminent-expiry band
    extra_attributes.faa_cert_issue_date   -> registration tenure

TYPE REGISTRANT and STATUS CODE go to extra_attributes rather than new columns
deliberately: the scoring band they feed is still being calibrated, and a jsonb
key can be reshaped without a migration. The two fields that already have a
typed home get one.

OWNERSHIP IS RECORDED, NOT CLASSIFIED
-------------------------------------
This script does not decide `ownership_classification`. It records what the
registry says — registrant form, status, expiry — and leaves the mapping to the
scorer, because that mapping is a policy choice:

    1 individual / 3 corporation   may still be the operator itself
    7 LLC                          usually single-purpose, sometimes not
    4 / 9 co-owned                 genuinely shared control
    STATUS != 'V'                  T-cert, sale reported, pending cancellation

Writing a classification here would bury that judgement in an ingest script and
make it impossible to recalibrate without re-reading a 196 MB file.

SAFE TO RE-RUN. Only fills; never clears a value it cannot source. A tail
absent from MASTER keeps whatever it already had.

USAGE
-----
    python scripts/ingest_aircraft_registry_detail.py /tmp/ReleasableAircraft.zip --dry-run
    python scripts/ingest_aircraft_registry_detail.py /tmp/ReleasableAircraft.zip
    python scripts/ingest_aircraft_registry_detail.py /tmp/ReleasableAircraft.zip --overwrite

Without --overwrite an existing mfr_year is left alone, so a curated value
beats the registry. With it, MASTER wins — use that when our own values are
suspect.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from src.common.config import SessionLocal, engine  # noqa: E402
from src.common.faa_registry import parse_master, read_member  # noqa: E402

MASTER_MEMBER = "MASTER.txt"

#: Registration that is anything other than 'V' (valid) is a title question.
#: Reported so the scorer can band it; not interpreted here.
STATUS_VALID = "V"


def load_master(archive: Path) -> Dict[str, Any]:
    """Tail number -> MasterRecord, for every currently-registered aircraft."""
    print(f"  reading {MASTER_MEMBER} from {archive.name}")
    blob = read_member(str(archive), MASTER_MEMBER)
    if not blob:
        raise SystemExit(f"  {MASTER_MEMBER} not found in {archive}")

    records: Dict[str, Any] = {}
    for record in parse_master(blob):
        tail = (record.tail_number or "").strip().upper()
        if tail:
            records[tail] = record
    print(f"    {len(records):,} registered aircraft")
    return records


def plan(
    master: Dict[str, Any], overwrite: bool
) -> Tuple[List[Tuple], Dict[str, int]]:
    """Pair our rows against MASTER and decide what each one needs."""
    stats = {
        "ours": 0, "matched": 0, "unmatched": 0,
        "year_filled": 0, "year_kept": 0, "year_absent": 0,
        "fractional": 0, "status_not_valid": 0, "registrant_recorded": 0,
    }

    session = SessionLocal()
    try:
        rows = session.execute(text("""
            SELECT aircraft_id, tail_number, mfr_year
            FROM gtj.aircraft
            WHERE tail_number IS NOT NULL
        """)).all()
    finally:
        session.close()

    updates: List[Tuple] = []
    for aircraft_id, tail, mfr_year in rows:
        stats["ours"] += 1
        record = master.get((tail or "").strip().upper())
        if record is None:
            stats["unmatched"] += 1
            continue
        stats["matched"] += 1

        # Year: fill a blank, or replace when explicitly asked to.
        new_year: Optional[int] = None
        if record.year_manufactured is None:
            stats["year_absent"] += 1
        elif mfr_year is None or overwrite:
            new_year = record.year_manufactured
            stats["year_filled"] += 1
        else:
            stats["year_kept"] += 1

        if record.fractional_owner:
            stats["fractional"] += 1
        if record.status_code and record.status_code != STATUS_VALID:
            stats["status_not_valid"] += 1
        if record.type_registrant:
            stats["registrant_recorded"] += 1

        updates.append((
            str(aircraft_id),
            new_year,
            record.fractional_owner,
            record.type_registrant or None,
            record.status_code or None,
            record.expiration_date.isoformat() if record.expiration_date else None,
            record.cert_issue_date.isoformat() if record.cert_issue_date else None,
        ))

    return updates, stats


def apply(updates: List[Tuple], batch: int = 2000) -> int:
    """
    Write the registry detail.

    extra_attributes is merged with `||` rather than replaced: ingest_part135
    already stores `source` and `faa_chdo` there, and a wholesale assignment
    would silently drop them.
    """
    from psycopg2.extras import execute_values

    written = 0
    raw = engine.raw_connection()
    try:
        with raw.cursor() as cursor:
            for start in range(0, len(updates), batch):
                chunk = updates[start:start + batch]
                execute_values(cursor, """
                    UPDATE gtj.aircraft AS a
                    SET mfr_year = COALESCE(v.mfr_year, a.mfr_year),
                        fractional_owner = v.fractional_owner,
                        extra_attributes = a.extra_attributes || jsonb_strip_nulls(
                            jsonb_build_object(
                                'faa_type_registrant', v.type_registrant,
                                'faa_status_code',     v.status_code,
                                'faa_expiration_date', v.expiration_date,
                                'faa_cert_issue_date', v.cert_issue_date
                            )),
                        updated_at = now()
                    FROM (VALUES %s) AS v(aircraft_id, mfr_year, fractional_owner,
                                          type_registrant, status_code,
                                          expiration_date, cert_issue_date)
                    WHERE a.aircraft_id = v.aircraft_id::uuid
                """, chunk, page_size=batch,
                    template="(%s, %s::int, %s::boolean, %s, %s, %s, %s)")
                raw.commit()
                written += len(chunk)
                print(f"\r    {written:,}/{len(updates):,}", end="", flush=True)
        print()
        return written
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()


def report() -> None:
    """Show the spread Mht and Ost can now see."""
    session = SessionLocal()
    try:
        total, with_year, frac = session.execute(text("""
            SELECT COUNT(*), COUNT(mfr_year),
                   COUNT(*) FILTER (WHERE fractional_owner)
            FROM gtj.aircraft
        """)).first()
        print(f"\n  mfr_year populated : {with_year:,} of {total:,} "
              f"({100 * with_year / max(1, total):.0f}%)")
        print(f"  fractional         : {frac:,}")

        print("\n  airframe age distribution — what Mht now separates:")
        for band, count in session.execute(text("""
            SELECT CASE
                     WHEN mfr_year IS NULL THEN 'unknown'
                     WHEN EXTRACT(YEAR FROM now()) - mfr_year < 5  THEN '0-4 yrs'
                     WHEN EXTRACT(YEAR FROM now()) - mfr_year < 10 THEN '5-9 yrs'
                     WHEN EXTRACT(YEAR FROM now()) - mfr_year < 20 THEN '10-19 yrs'
                     WHEN EXTRACT(YEAR FROM now()) - mfr_year < 35 THEN '20-34 yrs'
                     ELSE '35+ yrs'
                   END AS band,
                   COUNT(*)
            FROM gtj.aircraft GROUP BY 1
            ORDER BY MIN(COALESCE(EXTRACT(YEAR FROM now()) - mfr_year, 9999))
        """)).all():
            print(f"    {band:<12} {count:>7,}")

        print("\n  registrant form — what Ost can now grade:")
        for code, count in session.execute(text("""
            SELECT extra_attributes->>'faa_type_registrant', COUNT(*)
            FROM gtj.aircraft
            WHERE extra_attributes->>'faa_type_registrant' IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC
        """)).all():
            label = {
                "1": "individual", "2": "partnership", "3": "corporation",
                "4": "co-owned", "5": "government", "7": "LLC",
                "8": "non-citizen corp", "9": "non-citizen co-owned",
            }.get(code, "unspecified")
            print(f"    {code or '-':<3} {label:<22} {count:>7,}")

        not_valid, = session.execute(text("""
            SELECT COUNT(*) FROM gtj.aircraft
            WHERE extra_attributes->>'faa_status_code' IS NOT NULL
              AND extra_attributes->>'faa_status_code' <> 'V'
        """)).first()
        print(f"\n  registration NOT valid ('V'): {not_valid:,} "
              f"— title risk Ost should band")
    finally:
        session.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("archive", help="path to ReleasableAircraft.zip")
    parser.add_argument("--dry-run", action="store_true",
                        help="report the plan, write nothing")
    parser.add_argument("--overwrite", action="store_true",
                        help="let MASTER replace an existing mfr_year")
    args = parser.parse_args()

    archive = Path(args.archive).expanduser()
    if not archive.exists():
        print(f"  not found: {archive}")
        return 1

    print(f"\n{'=' * 70}")
    print("  FAA MASTER -> per-airframe registry detail (Mht, Ost)")
    print(f"  mode: {'DRY RUN' if args.dry_run else 'LIVE'}"
          f"{'  (overwriting mfr_year)' if args.overwrite else ''}")
    print(f"{'=' * 70}")

    master = load_master(archive)
    updates, stats = plan(master, args.overwrite)

    print()
    print(f"  our aircraft rows      {stats['ours']:>7,}")
    print(f"  matched in MASTER      {stats['matched']:>7,}")
    print(f"  not in MASTER          {stats['unmatched']:>7,}")
    print(f"  year to fill           {stats['year_filled']:>7,}")
    print(f"  year kept (ours wins)  {stats['year_kept']:>7,}")
    print(f"  year absent in MASTER  {stats['year_absent']:>7,}")
    print(f"  fractional             {stats['fractional']:>7,}")
    print(f"  registration not 'V'   {stats['status_not_valid']:>7,}")
    print(f"  registrant form known  {stats['registrant_recorded']:>7,}")

    if not updates:
        print("\n  nothing matched — aborting rather than writing nothing")
        return 1

    if args.dry_run:
        print("\n  --dry-run: nothing written\n")
        return 0

    print()
    apply(updates)
    report()
    print(f"\n{'=' * 70}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
