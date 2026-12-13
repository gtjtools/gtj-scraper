#!/usr/bin/env python3
r"""
Ingest FAA AIDS exports into `gtj.aids_incidents`.

AIDS holds events below the NTSB's accident threshold — blown tires, ramp
strikes, precautionary returns, gear collapses. Most never reach the NTSB
register, so this is net-new flight-safety evidence rather than a duplicate of
what we already score.

WHERE THE FILES COME FROM
-------------------------
https://asip.faa.gov/explore/aids/info — an interactive portal, so exports are
downloaded by hand and fed to this script with --source. The portal caps a
request at ~10,000 rows per part and slices newest-first, which is why a full
range arrives as several numbered parts.

Both export shapes are handled, and both are GZIPPED UNDER THE WRONG EXTENSION:

    .xlsx   14 tabs. Carries registration, damage, casualties and remarks.
    .csv    `cases` tab only. No airframe fields at all.

See src/common/aids_parser.py for the format traps (gzip magic, UTF-8 BOM,
missing N prefix, Excel's integer tails, and Injury Status 1 = Total Aboard).

USAGE
-----
    python scripts/ingest_aids.py --source ~/Downloads/'FAA AIDS Database (Uploaded 08Dec2026)'
    python scripts/ingest_aids.py --source <dir-or-file> --dry-run
    python scripts/ingest_aids.py --source <dir> --part-135     # Part 135 only

Safe to re-run: rows upsert on (case_id, aircraft_sequence), so a second pass
updates rather than duplicates. Nothing is deleted. Re-running after a wider
export enriches thin CSV rows with the airframe fields an xlsx carries.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.common.aids_parser import parse_many  # noqa: E402

#: Columns written, in the order the VALUES template binds them.
COLUMNS = (
    "case_id", "aircraft_sequence", "report_number", "event_type", "event_date",
    "phase_of_flight", "far_part", "operator_name", "operator_code", "ntsb_id",
    "tail_number", "aircraft_make", "aircraft_model", "aircraft_type",
    "serial_number", "aircraft_damage", "fatalities_count", "injuries_count",
    "uninjured_count", "total_aboard", "remarks", "location_city",
    "location_state", "airport_id", "data_source",
)


def discover(source: Path) -> List[Path]:
    """Every AIDS export under `source`, or the single file given."""
    if source.is_file():
        return [source]
    found = sorted(
        p for p in source.rglob("aids-*")
        if p.is_file() and p.suffix.lower() in (".xlsx", ".csv")
    )
    return found


def load(records: List[Dict[str, Any]], batch: int = 1000) -> int:
    """
    Upsert into gtj.aids_incidents, batched.

    execute_values rather than one statement per row, for the same reason the
    NTSB loader uses it: 54,000 individual INSERTs is hours, batched
    multi-row VALUES is under a minute.

    One transaction per batch, so an interruption leaves completed batches
    committed and the rest absent — safe to re-run.
    """
    from psycopg2.extras import execute_values

    from src.common.config import engine

    placeholders = ", ".join(f"%({column})s" for column in COLUMNS)
    template = f"({placeholders}, %(raw_data)s::jsonb)"

    sql = f"""
        INSERT INTO gtj.aids_incidents ({", ".join(COLUMNS)}, raw_data)
        VALUES %s
        ON CONFLICT (case_id, aircraft_sequence) DO UPDATE SET
            report_number    = EXCLUDED.report_number,
            event_type       = EXCLUDED.event_type,
            event_date       = EXCLUDED.event_date,
            phase_of_flight  = EXCLUDED.phase_of_flight,
            far_part         = EXCLUDED.far_part,
            operator_name    = EXCLUDED.operator_name,
            operator_code    = EXCLUDED.operator_code,
            ntsb_id          = EXCLUDED.ntsb_id,

            -- COALESCE, not plain assignment, on every airframe field.
            --
            -- The CSV export carries NO airframe columns, so re-running it
            -- over rows an xlsx already enriched would wipe the registration,
            -- damage and casualty figures back to NULL and blind both the
            -- identity gate and the tier classifier. The two exports overlap
            -- around 2010, so this is not hypothetical.
            --
            -- Opposite choice from the NTSB loader, where the source is the
            -- sole authority for its own fields and a blanked value should
            -- clear. Here two exports of differing richness describe the same
            -- event, and the richer one must win regardless of load order.
            tail_number      = COALESCE(EXCLUDED.tail_number,
                                        gtj.aids_incidents.tail_number),
            aircraft_make    = COALESCE(EXCLUDED.aircraft_make,
                                        gtj.aids_incidents.aircraft_make),
            aircraft_model   = COALESCE(EXCLUDED.aircraft_model,
                                        gtj.aids_incidents.aircraft_model),
            aircraft_type    = COALESCE(EXCLUDED.aircraft_type,
                                        gtj.aids_incidents.aircraft_type),
            serial_number    = COALESCE(EXCLUDED.serial_number,
                                        gtj.aids_incidents.serial_number),
            aircraft_damage  = COALESCE(EXCLUDED.aircraft_damage,
                                        gtj.aids_incidents.aircraft_damage),
            fatalities_count = COALESCE(EXCLUDED.fatalities_count,
                                        gtj.aids_incidents.fatalities_count),
            injuries_count   = COALESCE(EXCLUDED.injuries_count,
                                        gtj.aids_incidents.injuries_count),
            uninjured_count  = COALESCE(EXCLUDED.uninjured_count,
                                        gtj.aids_incidents.uninjured_count),
            total_aboard     = COALESCE(EXCLUDED.total_aboard,
                                        gtj.aids_incidents.total_aboard),
            remarks          = COALESCE(EXCLUDED.remarks,
                                        gtj.aids_incidents.remarks),
            location_city    = COALESCE(EXCLUDED.location_city,
                                        gtj.aids_incidents.location_city),
            location_state   = COALESCE(EXCLUDED.location_state,
                                        gtj.aids_incidents.location_state),
            airport_id       = COALESCE(EXCLUDED.airport_id,
                                        gtj.aids_incidents.airport_id),

            -- The richer source wins the label too, so a row enriched by an
            -- xlsx does not keep advertising itself as CSV-thin.
            data_source      = CASE
                WHEN EXCLUDED.data_source = 'FAA_AIDS_XLSX' THEN EXCLUDED.data_source
                ELSE gtj.aids_incidents.data_source
            END,
            raw_data         = COALESCE(EXCLUDED.raw_data,
                                        gtj.aids_incidents.raw_data),
            updated_at       = NOW()
    """

    written = 0
    raw = engine.raw_connection()
    try:
        for start in range(0, len(records), batch):
            chunk = records[start:start + batch]
            payload = []
            for record in chunk:
                row = {column: record.get(column) for column in COLUMNS}
                # event_date is a date; json.dumps needs default=str.
                row["raw_data"] = json.dumps(record, default=str)
                payload.append(row)
            with raw.cursor() as cursor:
                execute_values(cursor, sql, payload, template=template,
                               page_size=batch)
            raw.commit()
            written += len(chunk)
            print(f"\r    loaded {written:,}/{len(records):,}", end="", flush=True)
        print()
    finally:
        raw.close()
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True,
                        help="directory of AIDS export parts, or one file")
    parser.add_argument("--dry-run", action="store_true",
                        help="parse and report, write nothing")
    parser.add_argument("--part-135", action="store_true",
                        help="import only FAR Part 135 rows")
    args = parser.parse_args()

    print(f"\n{'=' * 70}")
    print("  FAA AIDS ingest")
    print(f"{'=' * 70}")

    source = Path(args.source).expanduser()
    if not source.exists():
        print(f"  {source} does not exist")
        return 1

    paths = discover(source)
    if not paths:
        print(f"  no aids-* exports found under {source}")
        return 1
    print(f"  {len(paths)} export part(s)")

    records, stats = parse_many(paths)
    print(f"    parsed {stats['parsed']:,} rows "
          f"({stats['xlsx']:,} xlsx, {stats['csv']:,} csv), "
          f"{stats['duplicates']:,} overlapping")

    if args.part_135:
        before = len(records)
        records = [r for r in records if (r.get("far_part") or "").startswith("135")]
        print(f"    Part 135 filter: {len(records):,} of {before:,}")

    if not records:
        print("  nothing parsed — aborting rather than writing an empty set")
        return 1

    dated = [r for r in records if r["event_date"]]
    tailed = [r for r in records if r["tail_number"]]
    coded = [r for r in records if r["operator_code"]]
    linked = [r for r in records if r["ntsb_id"]]
    accidents = [r for r in records if r["event_type"] == "A"]
    print()
    print(f"  unique (case, aircraft):  {len(records):,}")
    print(f"  with a tail number:       {len(tailed):,} "
          f"({100 * len(tailed) / len(records):.0f}%)")
    print(f"  with an operator code:    {len(coded):,} "
          f"({100 * len(coded) / len(records):.0f}%)")
    print(f"  with an NTSB cross-ref:   {len(linked):,} "
          f"({100 * len(linked) / len(records):.0f}%)")
    print(f"  accidents / incidents:    {len(accidents):,} / "
          f"{len(records) - len(accidents):,}")
    if dated:
        print(f"  date range:               "
              f"{min(r['event_date'] for r in dated)} .. "
              f"{max(r['event_date'] for r in dated)}")

    if args.dry_run:
        print("\n  --dry-run: nothing written")
        return 0

    print()
    written = load(records)
    print(f"\n  upserted {written:,} rows into gtj.aids_incidents")
    return 0


if __name__ == "__main__":
    sys.exit(main())
