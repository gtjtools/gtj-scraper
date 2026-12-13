"""
Airframe-identity and operator-attribution gates for NTSB/FAA tail-linked records.

A tail number does not identify an airframe. The FAA recycles N-numbers, so
joining `gtj.ntsb_incidents` to `gtj.aircraft` on registration alone matches
accidents that happened to a completely different hull. Measured against the
live table on 2026-12-10, after the P108 re-ingest put serials in the database:

    773  NTSB incidents match a tail in gtj.aircraft
    758  have a serial number on BOTH sides
    612  agree
    146  DISAGREE — 19.3% of every comparable match, 28 of them fatal

Worked examples, all live today:

    N11WB   NTSB: Piper PA-31P     ours: CE-525 Citation    11 fatalities
    N135CC  NTSB: Piper PA-46      ours: CE-208 Caravan      2 fatalities
    N154RM  NTSB: Munson RV-6A     ours: EC135               2 fatalities
    N21EH   NTSB: Robinson R44     ours: Gulfstream G-V
    N16HA   NTSB: Bell 206B        ours: Falcon 7X

Since v5.0 made Hsafety a gate rather than one term in an additive bucket, a
phantom fatality multiplies through the entire composite instead of diluting
across 35% of it. These are not rounding errors.

TWO GATES, RUN IN ORDER
-----------------------
GATE 1 — airframe identity. Is this record about THIS hull? A failure is a hard
discard: the event is not evidence about anything we are scoring.

GATE 2 — operator attribution. Did this happen on the CURRENT operator's
certificate? A `PRIOR_OPERATOR` verdict does not discard the event; it routes
it. The hull keeps the damage, the current certificate does not wear the blame.

KNOWN GAPS, BOTH BLOCKED ON DATA WE CANNOT FETCH
------------------------------------------------
Two parts of the specification are deliberately NOT implemented. Recording
them here so the next reader does not assume they are covered:

  * §3.1 multi-aircraft `Vehicles[]` isolation. CAROL's case-list response
    carries no Vehicles[] array at all — the live query returns only
    event_id, date, injury counts and tail numbers — and the bulk avall.mdb
    path already keys one row per AIRCRAFT rather than per event, so a
    collision yields separate rows natively. This would matter only if we
    switched to CAROL's per-case detail fetch.

  * §3.2.6 shell-LLC transfer guard. Needs the prior registered owner from
    DEREG.txt plus the operator's corporate addresses, to catch an operator
    that crashes a tail and then transfers title to a related holding company
    at the same HQ. registry.faa.gov returns HTTP 403, so DEREG.txt is not
    fetchable. Current behaviour is the conservative direction — no false
    exoneration — but a genuine same-address transfer is not detected.

  * §3.2.5 D085 longitudinal history. gtj.fleet_snapshots exists but is not
    consulted for a tail's onboarding date, so attribution falls back to the
    certificate issue date. Implementable without new sources; simply not done.

WHY SERIAL DECIDES AND CATEGORY ONLY BREAKS TIES
------------------------------------------------
The specification lists the serial check and the aircraft-category check as
peers. They are not, because we hold no authoritative aircraft category:

  * gtj.aircraft.aircraft_type is 0.4% populated (47 of 13,120 rows)
  * mfr_mdl_code, which would resolve a type via ACFTREF, is not persisted
  * registry.faa.gov returns HTTP 403, so ACFTREF.txt cannot be fetched

That leaves inferring category from our own `make_model` strings, which was
measured and found to produce false discards. A regex over make_model rejected:

    N1174U  NTSB "MESSERSCHMITT-BOLKOW-BLOHM BK"  ours "BK-117-B2"
    N129AL  NTSB "AGUSTA A109"                    ours "AGUSTA-A109-A109K2"

Both are genuine matches — helicopters correctly matched inside helicopter
fleets — and both are confirmed by identical serial numbers. Discarding a real
fatal accident is a worse failure than keeping a false one, so category runs
only where a serial is missing on one side (15 of 773 incidents) and the
comparison is otherwise unavailable.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, Optional, Tuple

# ─── Attribution statuses ─────────────────────────────────────────────────────

#: The record belongs to a different airframe. Not evidence about anything.
DISCARDED = "DISCARDED"

#: Proven to have occurred under the current operator's certificate.
CURRENT_OPERATOR_VERIFIED = "CURRENT_OPERATOR_VERIFIED"

#: No attribution fields present, and nothing proves an earlier custody.
#: The conservative default — the current operator is presumed responsible.
CURRENT_OPERATOR_ASSUMED = "CURRENT_OPERATOR_ASSUMED"

#: Proven to predate the current operator's custody of this airframe.
PRIOR_OPERATOR = "PRIOR_OPERATOR"

#: Statuses that a certificate-level score may consume.
OPERATOR_SCOREABLE = frozenset({
    CURRENT_OPERATOR_VERIFIED,
    CURRENT_OPERATOR_ASSUMED,
})

# ─── Aircraft categories ──────────────────────────────────────────────────────

#: NTSB `acft_category` values, with observed frequency in the 32,111-row
#: source: AIR 27,098 · HELI 3,378 · GLI 456 · BALL 207 · WSFT 189 ·
#: GYRO 177 · PPAR 107 · ULTR 32 · UNK 22 · PLFT 10 · RCKT 1 · BLIM 1.
ROTORCRAFT_CATEGORIES = frozenset({"HELI", "GYRO"})
FIXED_WING_CATEGORIES = frozenset({"AIR"})

#: Categories no charter aircraft in our fleet can be. A balloon or an
#: ultralight wearing a matching N-number is always a recycled registration.
#: UNK is deliberately absent: "unknown" is not a conflict.
IMPOSSIBLE_CATEGORIES = frozenset({
    "GLI", "BALL", "WSFT", "PPAR", "ULTR", "PLFT", "RCKT", "BLIM",
})

#: Tokens that mark OUR make_model as a rotorcraft. Used only in the
#: serial-unavailable fallback, and only to detect a CONFLICT — never to
#: confirm a match. Derived from the models actually present in gtj.aircraft.
_ROTOR_TOKENS = re.compile(
    r"(BHT|BELL|ROBINSON|AGUSTA|AW-?\d|SIKORSK|\bSK-?\d|EC-?1[0-9]{2}|"
    r"\bAS-?3[0-9]{2}|MBB|BK-?117|HU-?369|MD-?5\d|\bS-?76|\bR-?(22|44|66)\b|"
    r"\bH-?1[234]\d|\bUH-)",
    re.I,
)

# ─── Operator code handling ───────────────────────────────────────────────────

#: Placeholders the NTSB writes into operator fields. 181 rows carry 'N/A' or
#: 'NA' in oper_code; oper_cert_num additionally holds operator NAMES
#: ('Air France', 'Air Agency', 'Air Carrier') and even an SSN-shaped value.
#: Treating any of these as a designator would manufacture a mismatch and
#: wrongly exonerate an operator.
_CODE_PLACEHOLDERS = frozenset({"NA", "N/A", "NONE", "UNK", "UNKNOWN", "", "0"})

#: An FAA air-carrier certificate designator is exactly 4 alphanumerics.
_DESIGNATOR_LENGTH = 4


def _alnum_upper(value: Any) -> str:
    """Strip to A-Z0-9 and uppercase, the normalization both gates share."""
    if value is None:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", str(value)).upper()


def normalize_serial(value: Any) -> str:
    """
    Serial numbers to a comparable form.

    Uppercased, punctuation removed, leading zeros stripped. The FAA, the NTSB
    and our own records disagree on formatting for the same physical airframe:
    '60-271' / '60271' / '271', 'A-AWI-121702-127-R50' / 'AAWI121702127R50'.

    Leading zeros are stripped rather than padded because neither side pads
    consistently: '0271' and '271' are the same Learjet.
    """
    cleaned = _alnum_upper(value)
    return cleaned.lstrip("0") or cleaned


def serials_match(ntsb_serial: Any, our_serial: Any) -> Optional[bool]:
    """
    Compare two serials. True/False when comparable, None when not.

    None is NOT a failure — it means one side has no serial, and the caller
    must fall back to the category check. Conflating "no serial" with
    "mismatched serial" would discard 15 real incidents.

    A suffix match counts as a match. OEMs prefix the model onto the serial
    inconsistently: Learjet 60-271 is recorded as both '60-271' and '271' for
    the same hull, so an exact-only comparison would reject 11 of the 612
    genuine matches in the live data.
    """
    left, right = normalize_serial(ntsb_serial), normalize_serial(our_serial)
    if not left or not right:
        return None
    if left == right:
        return True
    # Suffix either way — the prefix is the OEM's model code, not identity.
    # Guarded on length so a 2-character serial does not match everything.
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) >= 3 and longer.endswith(shorter):
        return True
    return False


def categories_conflict(ntsb_category: Any, our_make_model: Any) -> bool:
    """
    True only when the NTSB category is IMPOSSIBLE for our aircraft.

    Deliberately asymmetric: this answers "is this provably a different kind of
    machine", never "is this the same aircraft". Agreement proves nothing —
    27,098 of 32,111 NTSB rows are category AIR, so "both are fixed-wing" is
    almost no evidence at all.

    Only reached when serials cannot be compared.
    """
    category = _alnum_upper(ntsb_category)
    if not category or category == "UNK":
        return False

    # A balloon, glider or ultralight is never a charter aircraft.
    if category in IMPOSSIBLE_CATEGORIES:
        return True

    ours_is_rotor = bool(_ROTOR_TOKENS.search(str(our_make_model or "")))
    if category in ROTORCRAFT_CATEGORIES and not ours_is_rotor:
        return True
    if category in FIXED_WING_CATEGORIES and ours_is_rotor:
        return True
    return False


#: FAA AIDS manufacturer codes -> the token families our make_model uses.
#:
#: Built from the AIDS make vocabulary actually present on our fleet's events
#: (389 distinct make/model/our-model combinations), NOT from the illustrative
#: pairs in the specification. Two things make a naive map useless:
#:
#:   * AIDS TRUNCATES THE MAKE TO SIX CHARACTERS. 'SWRNGN' is Swearingen,
#:     'GULSTM' Gulfstream, 'UROCOP' Eurocopter, 'BOLKMS' Bolkow-Messerschmitt,
#:     'CNDAIR' Canadair, 'SKRSKY' Sikorsky. None of these is a word.
#:   * OUR side stores a TYPE CODE, not a maker: 'CE-402-C', 'BE-1900-C',
#:     'SA-227-AC', 'BHT-407-407'. So the comparison is maker-code against
#:     type-code, and the shared token is the type prefix.
#:
#: Each entry maps an AIDS make to the prefixes our make_model may legitimately
#: start with. Corporate successors are folded together deliberately, which is
#: what the spec's CESSNA<->TEXTRON and HAWKER<->BEECHCRAFT<->RAYTHEON pairs
#: are about: a 1979 Cessna and a 2015 Textron Aviation aircraft are the same
#: lineage and must not read as a conflict.
_OEM_ALIASES: Dict[str, Tuple[str, ...]] = {
    "CESSNA": ("CE", "CESSNA", "TEXTRON", "C"),
    "BEECH":  ("BE", "BEECH", "RAYTHEON", "HAWKER", "TEXTRON", "B"),
    "RAYTHN": ("BE", "BEECH", "RAYTHEON", "HAWKER"),
    "HAWKER": ("BE", "BEECH", "RAYTHEON", "HAWKER", "HS", "DH"),
    "PIPER":  ("PA", "PIPER"),
    "LEAR":   ("LR", "LJ", "LEAR", "BD", "BOMBARDIER", "CL"),
    "CNDAIR": ("CL", "CANADAIR", "BD", "BOMBARDIER", "CRJ"),
    "GULSTM": ("G", "GV", "GIV", "GULFSTREAM", "GRUMMAN", "GA"),
    "GRUMAV": ("G", "GULFSTREAM", "GRUMMAN"),
    "SWRNGN": ("SA", "SW", "SWEARINGEN", "FAIRCHILD", "METRO"),
    "FRCHLD": ("SA", "SW", "SWEARINGEN", "FAIRCHILD"),
    "DHAV":   ("DHC", "DH", "DEHAVILLAND", "DE"),
    "EMB":    ("EMB", "E", "ERJ", "EMBRAER"),
    "BAG":    ("CE", "CESSNA", "BAG"),
    "BELL":   ("BHT", "BELL", "B"),
    "SNIAS":  ("AS", "SA", "SE", "AEROSPATIALE", "EUROCOPTER", "H"),
    "UROCOP": ("EC", "AS", "EUROCOPTER", "AIRBUS", "H"),
    "BOLKMS": ("BK", "BO", "MBB", "ECD"),
    "SKRSKY": ("S", "SK", "SIKORSKY", "UH"),
    "HUGHES": ("HU", "MD", "HUGHES", "369"),
    "SAAB":   ("SAAB", "SF", "340"),
    "CASA":   ("CASA", "C", "CN"),
    "MTSBSI": ("MU", "MITSUBISHI", "MU2"),
    "DOUG":   ("DC", "MD", "DOUGLAS"),
    "BNORM":  ("BN", "PILATUS", "BRITTEN"),
    "DORNER": ("DO", "DORNIER", "228", "328"),
    "AMD":    ("DASSAULT", "FALCON", "DA", "MYSTERE"),
    "ISRAEL": ("IAI", "WESTWIND", "ASTRA", "1124"),
    "RKWELL": ("ROCKWELL", "NA", "SABRE", "690"),
    "STBROS": ("STINSON", "SR"),
    "BRAERO": ("BAE", "BA", "JETSTREAM", "HS"),
    # Makes seen on our fleet's events but absent from the first pass. Each
    # was returning False (kept) by the unknown-make rule, which is safe but
    # leaves a real conflict undetected.
    "PILATS": ("PC", "PILATUS"),
    "AGUSTA": ("A1", "AW", "AGUSTA", "ASB"),
    "ROBSIN": ("R22", "R44", "R66", "R-22", "R-44", "R-66", "ROBINSON"),
    "STNSON": ("STINSON", "SR"),
    "LKHEED": ("L", "LOCKHEED", "188", "382"),
    "CVAC":   ("CV", "CONVAIR", "240", "340", "440"),
    "AEROSP": ("AS", "SA", "ATR", "AEROSPATIALE"),
    "JETAIR": ("JETSTREAM", "BAE", "HS"),
}


def makes_conflict(aids_make: Any, our_make_model: Any) -> bool:
    """
    True only when an AIDS make is IMPOSSIBLE for our aircraft.

    The spec's §3.4 fallback, used when no serial is available on either side
    — 1,329 of the 3,261 AIDS events on our fleet. Like categories_conflict,
    this is deliberately ASYMMETRIC: it answers "is this provably a different
    manufacturer", never "is this the same aircraft". Agreement is weak
    evidence (421 of these events are Cessnas), a conflict is strong.

    Unknown makes return False. The vocabulary was measured, not guessed, but
    a make we have not seen must not discard a real accident — the same
    reasoning that keeps category UNK from being a conflict.
    """
    make = _alnum_upper(aids_make)
    ours = _alnum_upper(our_make_model)
    if not make or not ours:
        return False

    allowed = _OEM_ALIASES.get(make)
    if allowed is None:
        return False

    # A match is any allowed prefix appearing at the start of our type code,
    # or anywhere in it for the spelled-out maker names ('AGUSTA-A109').
    for token in allowed:
        if ours.startswith(token) or token in ours:
            return False
    return True


def _as_date(value: Any) -> Optional[date]:
    """Accept date, datetime or ISO string — the three shapes in play here."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:19]).date()
    except (TypeError, ValueError):
        return None


# ─── GATE 1: airframe identity ────────────────────────────────────────────────

def gate_airframe_identity(
    event: Dict[str, Any],
    aircraft: Dict[str, Any],
) -> Tuple[bool, Optional[str]]:
    """
    Is this record about this physical airframe?

    Returns (passed, reason_if_discarded).

    Checks run in order of evidential strength, strongest first:

      1. SERIAL — decisive when both sides have one (758 of 773 incidents).
      2. CATEGORY — only when the serial comparison is unavailable.
      3. MANUFACTURE DATE — an event cannot predate the airframe.

    The date check runs LAST and only as a backstop. It is the weakest signal
    of the three: mfr_year is 53.7% populated in the NTSB source, our own
    column disagrees with the registry on rebuilt airframes, and a serial match
    already settles identity. Running it before the serial check would discard
    confirmed-identical hulls over a one-year bookkeeping difference.

    Args:
        event: NTSB row — serial_number, aircraft_category, event_date.
        aircraft: our row — serial_number, make_model, mfr_year.
    """
    serial_verdict = serials_match(
        event.get("serial_number"), aircraft.get("serial_number")
    )

    if serial_verdict is False:
        return False, (
            f"serial mismatch: NTSB {event.get('serial_number')!r} "
            f"vs registry {aircraft.get('serial_number')!r}"
        )

    if serial_verdict is None:
        # No serial to compare. Fall back to category, which can only veto.
        if categories_conflict(
            event.get("aircraft_category"), aircraft.get("make_model")
        ):
            return False, (
                f"aircraft category conflict: NTSB "
                f"{event.get('aircraft_category')!r} vs registry "
                f"{aircraft.get('make_model')!r}"
            )
        # Then the manufacturer, per §3.4. This is the only identity check
        # available for the 1,329 AIDS events that carry no serial on either
        # side, and it catches cases category cannot — AIDS 'SWRNGN'
        # (Swearingen) recorded against a Bell 407 are both 'aircraft'.
        if makes_conflict(event.get("aircraft_make"), aircraft.get("make_model")):
            return False, (
                f"manufacturer conflict: source "
                f"{event.get('aircraft_make')!r} vs registry "
                f"{aircraft.get('make_model')!r}"
            )

    # Backstop. Only reached when the serial AGREES or is unavailable, so a
    # year discrepancy here is genuinely suspicious rather than a formatting
    # artefact — but a confirmed serial match still wins, because two records
    # of the same serial are the same hull whatever the years say.
    if serial_verdict is not True:
        event_date = _as_date(event.get("event_date"))
        mfr_year = aircraft.get("mfr_year")
        if event_date and mfr_year:
            try:
                # One year of slack: airframes are commonly delivered and
                # occasionally flown before their nominal model year.
                if event_date.year < int(mfr_year) - 1:
                    return False, (
                        f"event {event_date.isoformat()} predates manufacture "
                        f"year {mfr_year}"
                    )
            except (TypeError, ValueError):
                pass

    return True, None


# ─── GATE 2: operator attribution ─────────────────────────────────────────────

def _designator(value: Any) -> str:
    """
    A comparable 4-character FAA certificate designator, or "".

    Returns "" for anything that is not exactly 4 alphanumerics after cleaning,
    which is what makes the 3-letter ICAO telephony codes in this data safe:
    DAL, SKW, SWA, UAL, ACA and VLG all appear in oper_code beside genuine
    4-character designators. Comparing 'DAL' against 'DALA' would read as a
    mismatch and wrongly exonerate the operator of its own accident.

    Placeholders ('N/A', 'NA', 'NONE') return "" for the same reason.
    """
    cleaned = _alnum_upper(value)
    if not cleaned or cleaned in _CODE_PLACEHOLDERS:
        return ""
    if len(cleaned) != _DESIGNATOR_LENGTH:
        return ""
    return cleaned


def _cert_prefix(value: Any) -> str:
    """
    First 4 alphanumerics of oper_cert_num, which embeds the designator.

    Real values look like 'R61A758X', 'USAA105A', 'SWAA304A' — designator then
    region and sequence. The field is also dirty: 'BETA AG INC', 'Air France',
    'Air Agency' and '373-98-2603' all appear, so a prefix is only trusted when
    the whole value looks like a certificate rather than prose.
    """
    raw = str(value or "").strip()
    if not raw or _alnum_upper(raw) in _CODE_PLACEHOLDERS:
        return ""
    # Prose contains spaces; certificate numbers do not.
    if " " in raw:
        return ""
    cleaned = _alnum_upper(raw)
    if len(cleaned) < _DESIGNATOR_LENGTH:
        return ""
    return cleaned[:_DESIGNATOR_LENGTH]


def gate_operator_attribution(
    event: Dict[str, Any],
    operator: Dict[str, Any],
) -> Tuple[str, str]:
    """
    Did this Gate-1-verified event happen on the current operator's certificate?

    Returns (status, basis) where status is one of CURRENT_OPERATOR_VERIFIED,
    CURRENT_OPERATOR_ASSUMED or PRIOR_OPERATOR, and basis is a sentence naming
    the evidence — it reaches the audit payload, so it has to stand on its own.

    COVERAGE IS THIN, AND THAT IS A PROPERTY OF THE SOURCE
    ------------------------------------------------------
    oper_cert_num is filled on 4.5% of rows (27.2% of Part 135) and oper_code
    on 7.3% (54.2%). Of 2,363 oper_code values only 2,100 survive the
    designator filter. So most events return CURRENT_OPERATOR_ASSUMED, which
    is the status quo — this gate changes the minority of cases where the
    record actually proves prior custody, and leaves the rest conservative.

    Args:
        event: NTSB row — oper_cert_num, oper_code, event_date.
        operator: current operator — certificate_number, certificate_issue_date.
    """
    # OUR certificate_number is the FULL certificate, not the designator:
    # gtj.operators stores 'QMLA253U' / 'GLRA358E', while both the NTSB and
    # AIDS record only the leading 4-character designator ('QMLA', 'GLRA').
    #
    # This was _designator(), which requires exactly 4 characters and so
    # returned '' for every real operator we hold. With an empty target the
    # function skipped all four comparisons and fell through to
    # CURRENT_OPERATOR_ASSUMED — so Gate 3 never excluded anything. Measured on
    # Air Methods: 57 AIDS events under certificate AMWA and dozens more under
    # other certificates all scored as its own.
    #
    # _cert_prefix takes the leading 4 alphanumerics and rejects prose, which
    # is exactly the normalisation the specs' LEFT(...,4) describes.
    target = _cert_prefix(operator.get("certificate_number"))
    cert_prefix = _cert_prefix(event.get("oper_cert_num"))
    oper_code = _designator(event.get("oper_code"))

    # VERIFIED first: a positive match is stronger than any date inference,
    # and an operator that renewed its certificate still owns the accident.
    if target:
        if cert_prefix and cert_prefix == target:
            return CURRENT_OPERATOR_VERIFIED, (
                f"NTSB operator certificate {event.get('oper_cert_num')!r} "
                f"matches certificate {target}."
            )
        if oper_code and oper_code == target:
            return CURRENT_OPERATOR_VERIFIED, (
                f"NTSB operator code {oper_code} matches certificate {target}."
            )

        # A designator present on the record that is NOT ours is proof the
        # flight was someone else's.
        if cert_prefix and cert_prefix != target:
            return PRIOR_OPERATOR, (
                f"NTSB operator certificate {event.get('oper_cert_num')!r} "
                f"belongs to certificate {cert_prefix}, not {target}."
            )
        if oper_code and oper_code != target:
            return PRIOR_OPERATOR, (
                f"NTSB operator code {oper_code} belongs to a different "
                f"certificate, not {target}."
            )

    # No usable code either way. An event predating the certificate itself
    # cannot have been flown under it.
    event_date = _as_date(event.get("event_date"))
    issue_date = _as_date(operator.get("certificate_issue_date"))
    if event_date and issue_date and event_date < issue_date:
        return PRIOR_OPERATOR, (
            f"Event {event_date.isoformat()} predates the operator's "
            f"certificate issue date {issue_date.isoformat()}."
        )

    return CURRENT_OPERATOR_ASSUMED, (
        "No operator certificate or code on the NTSB record; attributed to the "
        "current operator as the conservative default."
    )


# ─── Combined entry point ─────────────────────────────────────────────────────

def classify_event(
    event: Dict[str, Any],
    aircraft: Dict[str, Any],
    operator: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """
    Run both gates. Returns (status, basis).

    DISCARDED means Gate 1 rejected the record: it is about a different
    airframe and must not appear in any score or any audit payload, on either
    the hull or the certificate side.

    Callers decide what the remaining statuses mean for them, because the two
    bots legitimately disagree:

      * Operator score — consume OPERATOR_SCOREABLE only. A PRIOR_OPERATOR
        event contributes 0.0 and is stripped from the audit payload entirely.
      * Tail score — consume ALL THREE. Structural damage and mechanical
        history belong to the hull regardless of who was holding it, and the
        audit narrative exonerates the current operator in the same paragraph.
    """
    passed, reason = gate_airframe_identity(event, aircraft)
    if not passed:
        return DISCARDED, reason or "failed airframe identity gate"

    if operator is None:
        return CURRENT_OPERATOR_ASSUMED, (
            "No operator context supplied; attributed to the current operator "
            "as the conservative default."
        )

    return gate_operator_attribution(event, operator)
