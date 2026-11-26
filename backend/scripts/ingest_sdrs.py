#!/usr/bin/env python3
"""
Ingest FAA Service Difficulty Reports into gtj.aircraft_sdrs.

WHY THIS EXISTS
---------------
SDRs are the only public record of mechanical defects found and fixed on an
airframe — cracks, corrosion, in-flight shutdowns, flight-control
malfunctions. Risk that never reaches NTSB because nothing was damaged and
nobody was hurt.

Before this there was no SDR table, so `tail_sdr_events` was always empty and
`Sdrpenalty` contributed 1.0 — NO PENALTY — for all 13,096 aircraft (§5.3):

    Htailhistory = e^(-0.025 * (Iht + Sdrpenalty + Lientail))
    Sdrpenalty   = MIN(30, SUM(severity * decay))

Measured coverage from the 2024-2026 extracts alone: 2,493 of our tails carry
SDR history, 2,226 match by serial, across 225 certificates — 7,094 reports
touching the fleet.

SEVERITY COMES FROM THE FAA'S CODES, NOT FROM NARRATIVE KEYWORDS
----------------------------------------------------------------
src/scoring/sdrs_service.py infers severity by keyword-matching the free-text
discrepancy, on the stated basis that "SDRS has no severity field". It has no
severity field, but it does carry structured codes for what actually happened,
and those are far stronger evidence. Measured on the 2025 extract (67,654
rows):

    exact agreement between the two schemes     3%
    tails pinned at the 30-point cap
        from FAA codes                         20%
        from narrative keywords                48%

The keyword scheme assigns a floor of 3.0 to every unmatched narrative, so an
SDR scores at least 3 even when the FAA recorded precaution code K (NONE) —
which is 80% of all reports, the agency explicitly stating no action was taken.
That inflates Sdrpenalty indiscriminately and pins half the fleet at the cap,
where a cap should mark genuinely troubled airframes.

So severity here is derived from PrecautionaryProcedureA-D and
NatureOfConditionA-C, and K (NONE) correctly scores 0. The narrative is still
stored for audit; it is just not what prices the risk.

The mapping, from the FAA's own code tables (SDRS Look-Up Tables.zip):

    20  SDR_IFSD                precaution E ENGINE SHUTDOWN, F FIRE EXT
                                nature X FLAMEOUT, Y ENGINE STOPPAGE,
                                       T CASE PENETRATION, A FLAME/FIRE
    15  SDR_ABORTED_TAKEOFF     precaution C ABORTED TAKEOFF, B EMER DESCENT,
                                           L ABORTED APPROACH, R AUTOROTATION
                                nature F FLT CONT AFFECTED, D INFLIGHT
                                       SEPARATION, G MULTIPLE FAILURE
    10  SDR_CABIN_SMOKE         precaution G O2 MASK, I CABIN DEPRESSURIZATION
                                nature B SMOKE/FUMES/ODORS/SPARKS
     5  SDR_UNSCHEDULED_LANDING precaution A UNSCHED LANDING, D RETURN TO BLOCK,
                                           J DUMP FUEL, H DEACTIVATE SYST
     0  no precautionary action recorded

Worst code wins: 23 rows in three years list K alongside a real code, which is
a data-entry artifact — the action still happened.

SOURCE
    https://www.faa.gov/av-info/download_SDR
      -> https://external.apic4e.faa.gov/sdrs/retrieve/SDR-{year}.csv

NOT sdrs.faa.gov. That host serves an ASP.NET form whose POST returns
Error.aspx for a programmatic request; only these per-year extracts are
machine-readable. Verified 2026-11-26.

USAGE
    python scripts/ingest_sdrs.py --years 2024 2025 2026 --dry-run
    python scripts/ingest_sdrs.py --years 2024 2025 2026
    python scripts/ingest_sdrs.py --years 2015-2026          # deeper history
    python scripts/ingest_sdrs.py --local /tmp/SDR-2025.csv  # already downloaded

Safe to re-run: keyed on OperatorControlNumber with ON CONFLICT DO UPDATE, so
re-ingesting a year refreshes rather than duplicates.

RUN MONTHLY. The current year's extract grows as reports are filed.
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402

from src.common.config import SessionLocal, engine  # noqa: E402

SDR_URL = "https://external.apic4e.faa.gov/sdrs/retrieve/SDR-{year}.csv"

#: Generous: the extracts are ~33 MB each.
_HTTP_TIMEOUT = 300.0

#: §6.2 severity, from the FAA's structured codes. See the module docstring for
#: why this replaces narrative keyword matching.
PRECAUTION_20 = frozenset({"E", "F"})
NATURE_20 = frozenset({"X", "Y", "T", "A"})
PRECAUTION_15 = frozenset({"C", "B", "L", "R"})
NATURE_15 = frozenset({"F", "D", "G"})
PRECAUTION_10 = frozenset({"G", "I"})
NATURE_10 = frozenset({"B"})
PRECAUTION_5 = frozenset({"A", "D", "J", "H"})

#: Column widths in gtj.aircraft_sdrs. Measured, not assumed — an earlier
#: ingest in this repo died on StringDataRightTruncation because varchar(10)
#: was guessed as 20.
WIDTHS = {
    "operator_control_number": 50, "tail_number": 10, "serial_number": 50,
    "aircraft_make": 60, "aircraft_model": 60, "operator_designator": 10,
    "submitter_type_code": 4, "jasc_code": 10, "nature_of_condition": 12,
    "precautionary_procedure": 12, "stage_of_operation": 8,
    "how_discovered": 8, "part_name": 80, "part_condition": 40,
}


def classify_severity(precautions: set, natures: set) -> float:
    """§6.2 points for one report. Worst recorded outcome wins."""
    if precautions & PRECAUTION_20 or natures & NATURE_20:
        return 20.0
    if precautions & PRECAUTION_15 or natures & NATURE_15:
        return 15.0
    if precautions & PRECAUTION_10 or natures & NATURE_10:
        return 10.0
    if precautions & PRECAUTION_5:
        return 5.0
    # Precaution K (NONE) and nothing else: the FAA recorded that no action was
    # taken. That is a finding of no operational consequence, not missing data,
    # and must score zero.
    return 0.0


def _clean(value: Optional[str], field: Optional[str] = None) -> Optional[str]:
    out = (value or "").strip()
    if not out:
        return None
    limit = WIDTHS.get(field or "")
    return out[:limit] if limit else out


def _date(value: Optional[str]) -> Optional[str]:
    """SDR dates arrive as MM/DD/YYYY or YYYY-MM-DD depending on the year."""
    raw = (value or "").strip()
    if not raw:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%d-%b-%y", "%m/%d/%y"):
        try:
            parsed = datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
        # SDRS carries a few impossible dates; a report cannot predate the
        # programme or be filed in the future.
        if 1960 <= parsed.year <= datetime.now().year + 1:
            return parsed.isoformat()
        return None
    return None


def fetch_year(year: int) -> Optional[str]:
    """Download one year's extract, returning None rather than raising."""
    url = SDR_URL.format(year=year)
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
            response = client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            response.raise_for_status()
            print(f"    SDR-{year}.csv  {len(response.content) / 1e6:.1f} MB")
            return response.content.decode("latin-1")
    except Exception as exc:
        print(f"    ⚠ SDR-{year}.csv failed: {str(exc)[:70]}")
        return None


def parse(blob: str) -> Tuple[List[Tuple], Counter]:
    """Reduce one extract to insertable rows plus a severity histogram."""
    rows: List[Tuple] = []
    stats: Counter = Counter()

    for record in csv.DictReader(io.StringIO(blob)):
        control = _clean(record.get("OperatorControlNumber"),
                         "operator_control_number")
        if not control:
            # Without the FAA's own key the row cannot be deduplicated on
            # re-ingest, so it is skipped rather than inserted blind.
            stats["no_control_number"] += 1
            continue

        precautions = {
            (record.get(f"PrecautionaryProcedure{c}") or "").strip().upper()
            for c in "ABCD"
        } - {""}
        natures = {
            (record.get(f"NatureOfCondition{c}") or "").strip().upper()
            for c in "ABC"
        } - {""}

        severity = classify_severity(precautions, natures)
        stats[f"sev_{severity:.0f}"] += 1

        tail = (record.get("RegistryNNumber") or "").strip().upper()
        if tail and not tail.startswith("N"):
            # The extract omits the leading N: N427QS appears as 427QS.
            tail = f"N{tail}"
        if tail and len(tail) > WIDTHS["tail_number"]:
            stats["tail_too_long"] += 1
            tail = ""

        rows.append((
            control,
            tail or None,
            _clean(record.get("AircraftSerialNumber"), "serial_number"),
            _clean(record.get("AircraftMake"), "aircraft_make"),
            _clean(record.get("AircraftModel"), "aircraft_model"),
            _clean(record.get("OperatorDesignator"), "operator_designator"),
            _clean(record.get("SubmitterTypeCode"), "submitter_type_code"),
            _date(record.get("DifficultyDate")),
            _date(record.get("SubmissionDate")),
            _clean(record.get("JASCCode"), "jasc_code"),
            "".join(sorted(natures))[:WIDTHS["nature_of_condition"]] or None,
            "".join(sorted(precautions))[:WIDTHS["precautionary_procedure"]] or None,
            _clean(record.get("StageOfOperationCode"), "stage_of_operation"),
            _clean(record.get("HowDiscoveredCode"), "how_discovered"),
            _clean(record.get("PartName"), "part_name"),
            _clean(record.get("PartCondition"), "part_condition"),
            _clean(record.get("Discrepancy")),
            severity,
        ))

    return rows, stats


def upsert(rows: List[Tuple], batch: int = 2000) -> int:
    """
    Write reports, refreshing any already held.

    execute_values batching: the database is a remote host and these extracts
    run to hundreds of thousands of rows, so per-row round-trips do not finish.
    """
    from psycopg2.extras import execute_values

    written = 0
    raw = engine.raw_connection()
    try:
        with raw.cursor() as cursor:
            for start in range(0, len(rows), batch):
                chunk = rows[start:start + batch]
                execute_values(cursor, """
                    INSERT INTO gtj.aircraft_sdrs
                        (operator_control_number, tail_number, serial_number,
                         aircraft_make, aircraft_model, operator_designator,
                         submitter_type_code, difficulty_date, submission_date,
                         jasc_code, nature_of_condition, precautionary_procedure,
                         stage_of_operation, how_discovered, part_name,
                         part_condition, discrepancy, severity)
                    VALUES %s
                    ON CONFLICT (operator_control_number) DO UPDATE SET
                        tail_number             = EXCLUDED.tail_number,
                        serial_number           = EXCLUDED.serial_number,
                        difficulty_date         = EXCLUDED.difficulty_date,
                        nature_of_condition     = EXCLUDED.nature_of_condition,
                        precautionary_procedure = EXCLUDED.precautionary_procedure,
                        severity                = EXCLUDED.severity,
                        updated_at              = now()
                """, chunk, page_size=batch,
                    template="(%s,%s,%s,%s,%s,%s,%s,%s::date,%s::date,"
                             "%s,%s,%s,%s,%s,%s,%s,%s,%s::numeric)")
                raw.commit()
                written += len(chunk)
                print(f"\r    {written:,}/{len(rows):,}", end="", flush=True)
        print()
        return written
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()


def report() -> None:
    """What the fleet's maintenance record looks like now."""
    session = SessionLocal()
    try:
        total, scored = session.execute(text("""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE severity > 0)
            FROM gtj.aircraft_sdrs
        """)).first()
        print(f"\n  reports held      : {total:,}")
        print(f"  with a severity>0 : {scored:,} "
              f"({100 * scored / max(1, total):.0f}%)")

        print("\n  our fleet's exposure:")
        by_tail, by_serial = session.execute(text("""
            SELECT
              (SELECT COUNT(DISTINCT a.aircraft_id) FROM gtj.aircraft a
                JOIN gtj.aircraft_sdrs s
                  ON UPPER(TRIM(s.tail_number)) = UPPER(TRIM(a.tail_number))),
              (SELECT COUNT(DISTINCT a.aircraft_id) FROM gtj.aircraft a
                JOIN gtj.aircraft_sdrs s
                  ON UPPER(TRIM(s.serial_number)) = UPPER(TRIM(a.serial_number))
               WHERE a.serial_number IS NOT NULL)
        """)).first()
        print(f"    tails matched by registration : {by_tail:,}")
        print(f"    airframes matched by serial   : {by_serial:,}")

        print("\n  Sdrpenalty (§5.3, capped at 30) across matched tails:")
        for band, count in session.execute(text("""
            WITH per_tail AS (
              SELECT a.aircraft_id,
                     LEAST(30, SUM(s.severity)) AS penalty
              FROM gtj.aircraft a
              JOIN gtj.aircraft_sdrs s
                ON UPPER(TRIM(s.tail_number)) = UPPER(TRIM(a.tail_number))
              GROUP BY a.aircraft_id
            )
            SELECT CASE
                     WHEN penalty = 0  THEN 'none (0)'
                     WHEN penalty < 10 THEN 'light (<10)'
                     WHEN penalty < 20 THEN 'moderate (10-19)'
                     WHEN penalty < 30 THEN 'heavy (20-29)'
                     ELSE 'at cap (30)'
                   END, COUNT(*)
            FROM per_tail GROUP BY 1 ORDER BY MIN(penalty)
        """)).all():
            print(f"    {band:<18} {count:>6,}")
    finally:
        session.close()


def expand_years(tokens: Iterable[str]) -> List[int]:
    """Accept '2025', '2015-2026' or any mix."""
    years: List[int] = []
    for token in tokens:
        if "-" in token:
            start, end = token.split("-", 1)
            years += list(range(int(start), int(end) + 1))
        else:
            years.append(int(token))
    return sorted(set(years))


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--years", nargs="+", default=["2024", "2025", "2026"],
                        help="years or ranges, e.g. 2015-2026")
    parser.add_argument("--local", action="append",
                        help="use an already-downloaded CSV; repeatable")
    parser.add_argument("--dry-run", action="store_true",
                        help="parse and report, write nothing")
    args = parser.parse_args()

    print(f"\n{'=' * 70}")
    print("  FAA SERVICE DIFFICULTY REPORTS -> gtj.aircraft_sdrs")
    print(f"  mode: {'DRY RUN' if args.dry_run else 'LIVE'}")
    print(f"{'=' * 70}\n")

    blobs: List[Tuple[str, str]] = []
    if args.local:
        for path in args.local:
            local = Path(path).expanduser()
            if not local.exists():
                print(f"  not found: {local}")
                return 1
            blobs.append((local.name, local.read_text("latin-1")))
            print(f"    {local.name} ({local.stat().st_size / 1e6:.1f} MB, local)")
    else:
        years = expand_years(args.years)
        print(f"  downloading {len(years)} year(s): {years[0]}-{years[-1]}")
        for year in years:
            blob = fetch_year(year)
            if blob:
                blobs.append((f"SDR-{year}.csv", blob))

    if not blobs:
        print("\n  nothing to ingest — aborting rather than writing nothing\n")
        return 1

    all_rows: List[Tuple] = []
    totals: Counter = Counter()
    for name, blob in blobs:
        rows, stats = parse(blob)
        all_rows += rows
        totals.update(stats)
        print(f"    {name}: {len(rows):,} report(s)")

    print(f"\n  parsed {len(all_rows):,} report(s)")
    print("  severity distribution (§6.2):")
    for points in (20, 15, 10, 5, 0):
        count = totals.get(f"sev_{points}", 0)
        print(f"    {points:>5} pts  {count:>8,}  "
              f"({100 * count / max(1, len(all_rows)):>4.1f}%)")
    if totals.get("no_control_number"):
        print(f"  skipped, no control number: {totals['no_control_number']:,}")
    if totals.get("tail_too_long"):
        print(f"  registration too long for varchar(10): "
              f"{totals['tail_too_long']:,}")

    if args.dry_run:
        print("\n  Dry run — nothing written.\n")
        return 0

    print()
    upsert(all_rows)
    report()
    print(f"\n{'=' * 70}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
