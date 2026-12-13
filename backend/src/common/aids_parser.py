"""
Parser for FAA AIDS exports from https://asip.faa.gov/explore/aids/info

AIDS records events below the NTSB's accident threshold — blown tires, ramp
strikes, precautionary returns, gear collapses. Most never appear in the NTSB
register at all, so this is net-new flight-safety evidence.

THE FILES LIE ABOUT THEIR FORMAT
--------------------------------
Every export is served GZIP-COMPRESSED UNDER THE WRONG EXTENSION. A file named
`.xlsx` or `.csv` begins with the gzip magic `\\x1f\\x8b`, not `PK\\x03\\x04`.
openpyxl and pandas both fail on it with an opaque error, so decompression is
checked by magic bytes rather than by filename. CSV exports additionally carry
a UTF-8 BOM, which silently corrupts the first column name into
`\\ufeffCase ID` unless decoded as utf-8-sig.

TWO EXPORT SHAPES, DIFFERENT FIELDS
-----------------------------------
The portal caps a request at ~10,000 rows per part and slices newest-first.
Measured on the two exports in hand:

    .xlsx   1978-04-01 .. 2009-12-18   12,954 cases   14 tabs, Part 135 only
    .csv    2009-12-31 .. 2026-09-30   41,305 cases   `cases` tab ONLY

They abut at the turn of 2010, so together they are continuous.

The CSV has no `Aircraft` tab, which means NO REGISTRATION NUMBER. Those rows
can be attributed to an operator (Operator Code is 98.1% populated on Part 135)
but never to an airframe. The parser reports which shape it read so the caller
can tell "the FAA recorded no damage" from "this export omits the column".

COVERAGE, MEASURED ON WHAT IS LOADED (55,278 rows)
-------------------------------------------------
                         1978-2009      2010-2026
    Registration Number     100.0%          98.5%
    Aircraft Damage          66.2%          96.2%
    Remarks                  99.9%          98.6%
    Serial Number             0.1%          98.2%
    Operator Code            80.1%          19.7%   (98.1% of Part 135)
    NTSB ID                   0.0%          51.1%   (87.2% of Part 135)

Two of these invert between the windows, and both drive a gate:

  * NTSB ID — the FAA did not record it before ~2010. Gate 2 therefore prefers
    it where present and falls back to tail + a 2-day window for the archive.
  * SERIAL NUMBER — 0.1% in the archive, 98.2% in the modern export. An
    earlier revision of this file stated AIDS serials were simply unavailable
    and that Gate 1 must always fall back to make/model. That was true of the
    first export received and is no longer true: the expanded-row export
    carries them, so Gate 1 verifies an AIDS event on its strongest check.
    Measured on the loaded data, 264 of 1,927 comparable AIDS events have a
    serial that DISAGREES with the registry — recycled N-numbers that
    make/model alone would not have caught.

Operator Code looks worse in the modern window only because that export is not
Part-135-filtered: 80% of it is Part 91 private flying, which has no
certificate. On the Part 135 subset it is 98.1%.
"""

from __future__ import annotations

import csv
import gzip
import io
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: Magic bytes. 1f8b is gzip; 504b0304 is a real zip/xlsx.
_GZIP_MAGIC = b"\x1f\x8b"

#: Tabs the specs require. Everything else in the workbook — Factors, Pilot,
#: Runway, JASC ATA Codes, Corrective Actions and the four UAS tabs — is
#: deliberately ignored: none feeds a score, and Pilot carries personal data
#: (birth year, training history) we have no reason to hold.
CORE_TABS = ("cases", "Aircraft", "Remarks", "Casualties")
OPTIONAL_TABS = ("Location",)

#: Injury Status codes from the Casualties tab.
#:
#: CODE 1 IS TOTAL ABOARD, NOT FATALITIES. Reading it as deaths would turn
#: every full aeroplane into a mass-casualty event — the spec calls this out
#: explicitly, and the distribution confirms it: 36,193 rows carry status 1
#: against 58,832 carrying status 3.
INJURY_FATAL = 3
INJURY_SERIOUS = 2
INJURY_UNINJURED = 5
INJURY_TOTAL_ABOARD = 1

#: Column widths, from gtj.aids_incidents (P109). Values are truncated to these
#: rather than trusted: a single long value would otherwise abort a batch with
#: StringDataRightTruncation partway through a load.
LIMITS = {
    "case_id": 20, "report_number": 30, "phase_of_flight": 60, "far_part": 60,
    "operator_name": 120, "operator_code": 10, "ntsb_id": 30,
    "tail_number": 10, "aircraft_make": 40, "aircraft_model": 40,
    "aircraft_type": 20, "serial_number": 40, "aircraft_damage": 5,
    "location_city": 60, "location_state": 2, "airport_id": 10,
}


def _clean(value: Any) -> Optional[str]:
    """Trim to a non-empty string, or None. Mirrors the NTSB ingest's helper."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in ("none", "null", "nan", "n/a", "na"):
        return None
    return text


def _trunc(value: Optional[str], key: str) -> Optional[str]:
    """Cap at the column width, preserving None."""
    if value is None:
        return None
    limit = LIMITS.get(key)
    return value[:limit] if limit else value


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def normalize_tail(value: Any) -> Optional[str]:
    """
    AIDS registration -> an N-number that matches gtj.aircraft.

    TWO TRAPS, BOTH MEASURED IN THE REAL EXPORT:

    1. AIDS omits the leading N on 100% of U.S. tails. '190MG' is N190MG.
    2. Excel parses a purely numeric tail as a NUMBER. '5119' arrives as the
       int 5119, and a float round-trip can make it '5119.0'. Casting to str
       without stripping that suffix produces 'N5119.0', which matches nothing.

    Returns None for a blank or placeholder, so a missing registration is
    never turned into a matchable pseudo-tail.
    """
    text = _clean(value)
    if text is None:
        return None
    text = text.upper().replace(" ", "")
    # Excel's float round-trip: 5119.0 -> 5119
    if text.endswith(".0"):
        text = text[:-2]
    if not text:
        return None
    # A foreign registration already carries its own prefix; only bare US
    # tails need the N restored.
    if not text.startswith("N"):
        text = "N" + text
    return text


def normalize_event_type(value: Any) -> Optional[str]:
    """
    'A' or 'I', from either export's spelling.

    The xlsx writes a bare letter; the CSV writes 'A (Accident)' /
    'I (Incident)'. Both reduce to the first character, which is what the
    Catastrophic Circuit Breaker guard tests against — an 'I' must never be
    able to trip it.
    """
    text = _clean(value)
    if text is None:
        return None
    first = text.strip()[:1].upper()
    return first if first in ("A", "I") else None


def parse_event_date(value: Any) -> Optional[date]:
    """
    AIDS dates, in the several shapes the two exports use.

    Observed: '1978 Apr 01' (xlsx and CSV), plus datetime objects where
    openpyxl has already coerced the cell. ISO is accepted so a future export
    format does not silently yield None for every row.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y %b %d", "%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # Last resort: ISO prefix of a timestamp.
    try:
        return datetime.fromisoformat(text[:10]).date()
    except ValueError:
        return None


def read_bytes(path: Path) -> bytes:
    """Decompress if gzipped, judged by magic bytes rather than extension."""
    raw = path.read_bytes()
    if raw[:2] == _GZIP_MAGIC:
        return gzip.decompress(raw)
    return raw


def aggregate_casualties(rows: Iterable[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    """
    Sum the Casualties tab by Injury Status for one case.

    Status 1 (Total Aboard) is captured SEPARATELY as `total_aboard`, never
    added to a casualty figure. The spec's worked example is AIDS case 189990:
    status 1 -> 9, status 2 -> 1, status 3 -> 8. The correct reading is 8
    fatalities and 9 aboard; reading status 1 as deaths gives 9 and overstates
    the event.

    Returns None rather than 0 for a status with no rows, because "the FAA
    recorded no casualty rows" is not the same as "nobody was hurt".
    """
    totals: Dict[int, int] = {}
    for row in rows:
        status = _as_int(row.get("Injury Status"))
        count = _as_int(row.get("Count"))
        if status is None or count is None or count <= 0:
            continue
        totals[status] = totals.get(status, 0) + count
    return {
        "fatalities_count": totals.get(INJURY_FATAL),
        "injuries_count": totals.get(INJURY_SERIOUS),
        "uninjured_count": totals.get(INJURY_UNINJURED),
        "total_aboard": totals.get(INJURY_TOTAL_ABOARD),
    }


def _case_record(case: Dict[str, Any]) -> Dict[str, Any]:
    """The fields every export carries, from the `cases` tab."""
    return {
        "case_id": _trunc(_clean(case.get("Case ID")), "case_id"),
        "report_number": _trunc(_clean(case.get("Report Number")), "report_number"),
        "event_type": normalize_event_type(case.get("Event Type")),
        "event_date": parse_event_date(case.get("Event Date")),
        "phase_of_flight": _trunc(_clean(case.get("Phase Of Flight")),
                                  "phase_of_flight"),
        "far_part": _trunc(_clean(case.get("FAR Part")), "far_part"),
        "operator_name": _trunc(_clean(case.get("Operator Name")), "operator_name"),
        "operator_code": _trunc(_clean(case.get("Operator Code")), "operator_code"),
        "ntsb_id": _trunc(_clean(case.get("NTSB ID")), "ntsb_id"),
    }


def parse_csv(path: Path) -> List[Dict[str, Any]]:
    """
    A cases-only CSV export.

    Decoded utf-8-sig: the BOM would otherwise make the first column
    '\\ufeffCase ID' and every Case ID read as None.

    Rows carry no airframe fields at all, so tail_number and aircraft_damage
    stay None. That is recorded in data_source as FAA_AIDS_CSV so a reader can
    tell a thin row from a full one without inferring it from NULLs.
    """
    text = read_bytes(path).decode("utf-8-sig")
    records: List[Dict[str, Any]] = []
    for case in csv.DictReader(io.StringIO(text)):
        record = _case_record(case)
        if not record["case_id"] or not record["event_date"]:
            continue
        record.update({
            "aircraft_sequence": 1,
            "tail_number": None,
            "aircraft_make": None,
            "aircraft_model": None,
            "aircraft_type": None,
            "serial_number": None,
            "aircraft_damage": None,
            "fatalities_count": None,
            "injuries_count": None,
            "uninjured_count": None,
            "total_aboard": None,
            "remarks": None,
            "location_city": None,
            "location_state": None,
            "airport_id": None,
            "data_source": "FAA_AIDS_CSV",
        })
        records.append(record)
    return records


def _sheet_rows(workbook, name: str) -> List[Dict[str, Any]]:
    """One worksheet as row dicts, or [] when the tab is absent."""
    if name not in workbook.sheetnames:
        return []
    worksheet = workbook[name]
    iterator = worksheet.iter_rows(values_only=True)
    try:
        header = list(next(iterator))
    except StopIteration:
        return []
    return [
        dict(zip(header, row))
        for row in iterator
        if any(value is not None for value in row)
    ]


def parse_xlsx(path: Path) -> List[Dict[str, Any]]:
    """
    A full multi-tab xlsx export.

    One record per AIRCRAFT, not per case: a multi-aircraft event repeats its
    Case ID across Aircraft rows, and each airframe is separately scoreable.
    `aircraft_sequence` keeps them distinct under the (case_id, sequence)
    unique constraint — the same per-airframe keying the NTSB ingest uses.

    A case with no Aircraft row still yields one record, because an event the
    FAA logged without an airframe is still evidence about the operator.
    """
    import openpyxl

    workbook = openpyxl.load_workbook(
        io.BytesIO(read_bytes(path)), read_only=True, data_only=True,
    )
    try:
        cases = {
            str(_clean(c.get("Case ID"))): c
            for c in _sheet_rows(workbook, "cases")
            if _clean(c.get("Case ID"))
        }
        aircraft_rows = _sheet_rows(workbook, "Aircraft")
        remarks_rows = _sheet_rows(workbook, "Remarks")
        casualty_rows = _sheet_rows(workbook, "Casualties")
        location_rows = _sheet_rows(workbook, "Location")
    finally:
        workbook.close()

    # Supporting tabs join on `Case Id` (note the different casing from the
    # `cases` tab's `Case ID` — they are not the same string).
    remarks: Dict[str, str] = {}
    for row in remarks_rows:
        key = _clean(row.get("Case Id"))
        body = _clean(row.get("Remarks"))
        if key and body:
            remarks[str(key)] = body

    casualties: Dict[str, List[Dict[str, Any]]] = {}
    for row in casualty_rows:
        key = _clean(row.get("Case Id"))
        if key:
            casualties.setdefault(str(key), []).append(row)

    locations: Dict[str, Dict[str, Any]] = {}
    for row in location_rows:
        key = _clean(row.get("Case Id"))
        if key:
            locations.setdefault(str(key), row)

    by_case: Dict[str, List[Dict[str, Any]]] = {}
    for row in aircraft_rows:
        key = _clean(row.get("Case Id"))
        if key:
            by_case.setdefault(str(key), []).append(row)

    records: List[Dict[str, Any]] = []
    for case_id, case in cases.items():
        base = _case_record(case)
        if not base["case_id"] or not base["event_date"]:
            continue

        casualty = aggregate_casualties(casualties.get(case_id, []))
        location = locations.get(case_id, {})
        shared = {
            **casualty,
            "remarks": remarks.get(case_id),
            "location_city": _trunc(_clean(location.get("City")), "location_city"),
            "location_state": _trunc(_clean(location.get("State")), "location_state"),
            "airport_id": _trunc(_clean(location.get("Airport ID")), "airport_id"),
            "data_source": "FAA_AIDS_XLSX",
        }

        planes = by_case.get(case_id) or [{}]
        for index, plane in enumerate(planes, start=1):
            sequence = _as_int(plane.get("Aircraft Sequence")) or index
            records.append({
                **base,
                **shared,
                "aircraft_sequence": sequence,
                "tail_number": _trunc(
                    normalize_tail(plane.get("Registration Number")), "tail_number"),
                "aircraft_make": _trunc(
                    _clean(plane.get("Aircraft Make")), "aircraft_make"),
                "aircraft_model": _trunc(
                    _clean(plane.get("Aircraft Model")), "aircraft_model"),
                "aircraft_type": _trunc(
                    _clean(plane.get("Aircraft Type")), "aircraft_type"),
                "serial_number": _trunc(
                    _clean(plane.get("Serial Number")), "serial_number"),
                "aircraft_damage": _trunc(
                    _clean(plane.get("Aircraft Damage")), "aircraft_damage"),
            })
    return records


def parse(path: Path) -> List[Dict[str, Any]]:
    """Parse one export, choosing the reader by payload rather than extension."""
    data = read_bytes(path)
    # A real xlsx is a zip. Judge by content: the extension lies about
    # compression already, so it is not evidence of anything.
    if data[:4] == b"PK\x03\x04":
        return parse_xlsx(path)
    return parse_csv(path)


def parse_many(paths: Iterable[Path]) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    Parse several export parts, de-duplicating on (case_id, aircraft_sequence).

    The parts of one export overlap at their boundaries, and the xlsx and CSV
    exports abut around 2010, so the same case can legitimately appear twice.
    The richer row wins: an xlsx record carries an airframe and casualties that
    a CSV record cannot, so it must not be overwritten by the thin version.
    """
    merged: Dict[Tuple[str, int], Dict[str, Any]] = {}
    stats = {"files": 0, "parsed": 0, "duplicates": 0, "csv": 0, "xlsx": 0}
    for path in paths:
        records = parse(Path(path))
        stats["files"] += 1
        stats["parsed"] += len(records)
        for record in records:
            stats["csv" if record["data_source"] == "FAA_AIDS_CSV" else "xlsx"] += 1
            key = (record["case_id"], record["aircraft_sequence"])
            existing = merged.get(key)
            if existing is None:
                merged[key] = record
                continue
            stats["duplicates"] += 1
            # Prefer the row that actually knows which aeroplane it was.
            if existing.get("tail_number") is None and record.get("tail_number"):
                merged[key] = record
    return list(merged.values()), stats
