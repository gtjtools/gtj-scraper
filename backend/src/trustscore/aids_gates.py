"""
FAA AIDS Gate 2 (canonical dedup + attribution backfill) and Gate 4 (tier).

Gate 1 (airframe identity) and Gate 3 (operator attribution) are shared with the
NTSB pipeline and live in src/trustscore/attribution.py. This module adds only
what is specific to AIDS.

WHY DEDUP IS MANDATORY RATHER THAN DEFENSIVE
--------------------------------------------
An accident serious enough for the NTSB is also logged by the FAA, so the same
physical event sits in both registers. Scoring both would charge it twice:
21,063 of our 54,255 AIDS rows carry an NTSB cross-reference, so this is the
common case, not an edge case.

The merge key inverts across the two export windows, which is why both paths
exist:

    NTSB ID populated   0.0% on 1978-2009   87.2% on 2010-2026 Part 135

The FAA simply did not record it before ~2010. Since the NTSB table's own
overlap with AIDS is almost entirely modern, the ID path covers the cases that
matter and the tail + 2-day window carries the historical remainder.

WHAT THE BACKFILL IS FOR
------------------------
Our gtj.ntsb_incidents.oper_code is 7.3% populated. AIDS Operator Code is 98.1%
on Part 135. Where the two describe the same event, AIDS can prove which
certificate held the aircraft on an NTSB accident that is otherwise
unattributable — which is exactly where Gate 3 is blind today. That is the
single most valuable thing this source does, and it is independent of the tier
scoring below.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ─── Gate 2: canonical deduplication ──────────────────────────────────────────

#: How far apart two records of the same event may be dated.
#:
#: The registers disagree by a day or two routinely: they log in different time
#: zones and the FAA sometimes dates an event to when it was reported rather
#: than when it happened. Two days is the spec's window. Widening it would start
#: merging genuinely separate events on a busy tail, which is worse — a merge
#: silently halves a penalty.
MERGE_WINDOW_DAYS = 2


def _as_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except (TypeError, ValueError):
        return None


def _norm_id(value: Any) -> str:
    """NTSB docket numbers, comparably. 'WPR22LA104' / 'wpr22la104  ' agree."""
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()


def _norm_tail(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()


def match_aids_to_ntsb(
    aids_event: Dict[str, Any],
    ntsb_events: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Find the NTSB record describing the same physical event, or None.

    Two passes, strongest evidence first:

      1. NTSB ID equality. The FAA wrote down which NTSB docket this is, so
         there is nothing to infer.
      2. Same tail, dates within MERGE_WINDOW_DAYS. Only used when no ID is
         available, and only when BOTH sides carry a tail — matching on date
         alone across a 13,000-tail fleet would merge unrelated events.

    Returns the NTSB event dict so the caller can merge rather than a boolean,
    because the merge needs its damage and severity.
    """
    aids_id = _norm_id(aids_event.get("ntsb_id"))
    if aids_id:
        for candidate in ntsb_events:
            for key in ("event_id", "ntsb_number", "public_docket"):
                if _norm_id(candidate.get(key)) and _norm_id(candidate.get(key)) == aids_id:
                    return candidate

    aids_tail = _norm_tail(aids_event.get("tail_number"))
    aids_date = _as_date(aids_event.get("event_date"))
    if not aids_tail or aids_date is None:
        return None

    window = timedelta(days=MERGE_WINDOW_DAYS)
    for candidate in ntsb_events:
        if _norm_tail(candidate.get("tail_number")) != aids_tail:
            continue
        other = _as_date(candidate.get("event_date"))
        if other is None:
            continue
        if abs(other - aids_date) <= window:
            return candidate
    return None


def merge_canonical(
    ntsb_event: Dict[str, Any],
    aids_event: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Fold an AIDS record into its NTSB twin, producing ONE scoreable event.

    NTSB wins on severity and damage — it investigates, the FAA logs. AIDS
    contributes what the NTSB record lacks:

      * `operator_code`, for the Gate 3 backfill. This is the point of the
        exercise: it only fills when the NTSB side is actually empty, so a
        verified NTSB attribution is never overwritten by a weaker source.
      * `aids_remarks`, which is often the only prose available while an NTSB
        docket is still preliminary.
      * both identifiers, so the narrative can cite one event as
        "NTSB WPR25LA288 / FAA AIDS Case #192640" rather than inventing two.

    The returned dict is a copy; neither input is mutated, because the NTSB
    event is shared across the fleet-level and tail-level passes.
    """
    merged = dict(ntsb_event)
    merged["sources"] = ["NTSB", "FAA_AIDS"]
    merged["ntsb_id"] = (
        ntsb_event.get("event_id")
        or ntsb_event.get("ntsb_number")
        or aids_event.get("ntsb_id")
    )
    merged["aids_case_id"] = aids_event.get("case_id")
    if aids_event.get("remarks"):
        merged["aids_remarks"] = aids_event["remarks"]

    # THE BACKFILL. Only where the NTSB record has nothing — a populated
    # oper_code is first-hand evidence and outranks a cross-referenced one.
    if not (ntsb_event.get("oper_code") or ntsb_event.get("oper_cert_num")):
        if aids_event.get("operator_code"):
            merged["aids_operator_code"] = aids_event["operator_code"]
            merged["attribution_backfilled"] = True
    if aids_event.get("operator_name") and not ntsb_event.get("operator_name"):
        merged["operator_name"] = aids_event["operator_name"]

    # A merged event is scored once, on the NTSB severity. Recorded explicitly
    # so a reader of the audit trail can see the merge happened.
    merged["aids_tier"] = None
    return merged


def as_canonical_aids_event(aids_event: Dict[str, Any]) -> Dict[str, Any]:
    """Shape an unmatched AIDS record as a net-new canonical safety event."""
    return {
        "sources": ["FAA_AIDS"],
        "ntsb_id": None,
        "aids_case_id": aids_event.get("case_id"),
        "event_id": f"AIDS-{aids_event.get('case_id')}",
        "event_date": aids_event.get("event_date"),
        "event_type": aids_event.get("event_type"),
        "tail_number": aids_event.get("tail_number"),
        "aircraft_damage": aids_event.get("aircraft_damage"),
        "fatalities_count": aids_event.get("fatalities_count"),
        "injuries_count": aids_event.get("injuries_count"),
        "aids_remarks": aids_event.get("remarks"),
        "aids_operator_code": aids_event.get("operator_code"),
        "operator_name": aids_event.get("operator_name"),
        "phase_of_flight": aids_event.get("phase_of_flight"),
        "source": "FAA_AIDS",
    }


# ─── Gate 4: tier classification ──────────────────────────────────────────────

#: Damage codes, verbatim from the source.
DAMAGE_NONE = "NON"
DAMAGE_MINOR = "MIN"
DAMAGE_SUBSTANTIAL = "SUB"
DAMAGE_DESTROYED = "DES"

#: Raw penalty points per tier, before decay and fleet-scale normalization.
TIER_POINTS = {0: 0.0, 1: 1.0, 2: 3.0, 3: 8.0}

#: Points for an AIDS *accident* with no NTSB counterpart. Matches the §6.1
#: schedule for a substantial-damage accident rather than the incident tiers —
#: an unmatched 'A' is a real accident the NTSB register is missing.
UNMATCHED_ACCIDENT_POINTS = 25.0

#: Tier 1 contribution is capped fleet-wide. A busy operator accumulates minor
#: blips simply by flying; without a cap, volume alone would outweigh a single
#: serious event.
TIER_1_FLEET_CAP = 2.0

#: Acts of God and third-party events. The aircraft was struck; nobody flew it
#: badly. Matched against the remarks narrative.
#: NOTE the trailing \w* rather than \b on the compoundable stems. Real AIDS
#: remarks write "hailstorm", "hailstones" and "birdstrike" as single words, and
#: a closing \b missed every one of them — which sent a hail event with SUB
#: damage to Tier 3 on the operator side, where spec test 5 requires 0.0.
_EXTERNAL_CAUSE = re.compile(
    r"\b(BIRD\w*|DEER|WILDLIFE|GOOSE|GEESE|ANIMAL\w*|COYOTE|RABBIT|"
    r"LIGHTNING|HAIL\w*|TURBULENCE|LASER|WINDSHEAR|MICROBURST)",
    re.I,
)

#: Struck while parked and unoccupied — an FBO's tug or fuel truck, not the
#: operator's flying.
_PARKED_STRUCK = re.compile(
    r"\b(PARKED|UNATTENDED|TIED?\s*DOWN|IN\s+THE\s+HANGAR)\b.{0,60}"
    r"\b(STRUCK|HIT|COLLIDED|DAMAGED\s+BY)\b"
    r"|\b(TUG|TOW|FUEL\s*TRUCK|CATERING|BELT\s*LOADER|GROUND\s+VEHICLE)\b"
    r".{0,60}\b(STRUCK|HIT|COLLIDED)\b",
    re.I | re.S,
)

#: A textbook precautionary response — the crew did the right thing.
_PRECAUTIONARY = re.compile(
    r"\b(PRECAUTION\w*|AIR\s*TURN\s*BACK|TURNED?\s+BACK|RETURNED?\s+TO\s+"
    r"(?:FIELD|AIRPORT|DEPARTURE)|DIVERT\w*|ABORTED\s+TAKE\s*-?\s*OFF)\b",
    re.I,
)

#: Avoidable ground handling / procedural sloppiness.
_AVOIDABLE_GROUND = re.compile(
    r"\b(TAXI\w*|RAMP|WING\s*TIP|WINGTIP|PARKING\s+BRAKE|ROLLED?\s+BACK|"
    r"RUNWAY\s+(?:EDGE\s+)?LIGHT|CHOCK|JET\s*BRIDGE|GROUND\s+LOOP)\b",
    re.I,
)

#: Severe operational red flags, regardless of recorded damage.
_SEVERE_OPERATIONAL = re.compile(
    r"\b(GEAR[\s-]*UP|BELLY\s+LAND\w*|WHEELS[\s-]*UP|RUNWAY\s+(?:EXCURSION|"
    r"OVERRUN)|OVERRAN|DEPARTED\s+THE\s+RUNWAY|OFF\s+THE\s+RUNWAY|"
    r"FUEL\s+(?:EXHAUSTION|STARVATION)|RAN\s+OUT\s+OF\s+FUEL|"
    r"GEAR\s+COLLAPSE\w*)\b",
    re.I,
)

#: Routine mechanical — a thing broke, the crew handled it.
_ROUTINE_MECHANICAL = re.compile(
    r"\b(BLOWN?\s+TIRE|TIRE\s+(?:FAILURE|BURST)|FLAT\s+TIRE|BRAKE|"
    r"HYDRAULIC|WARNING\s+LIGHT|INDICATION|ENGINE\s+(?:SHUT\s*DOWN|"
    r"FLAME\s*OUT)|SMOKE\s+IN\s+THE\s+C(?:OCKPIT|ABIN))\b",
    re.I,
)


def classify_aids_tier(
    event: Dict[str, Any],
    *,
    for_hull: bool = False,
    attribution_status: str = "",
) -> Tuple[int, str]:
    """
    Assign a Gate 4 tier (0-3) to a net-new AIDS event. Returns (tier, reason).

    THE OPERATOR AND TAIL BOTS DISAGREE HERE, DELIBERATELY
    ------------------------------------------------------
    `for_hull=False` scores a CERTIFICATE: it asks "does this say anything
    about how this operator flies?" A hailstorm does not, so it is Tier 0.

    `for_hull=True` scores an AIRFRAME: it asks "has this aeroplane been
    damaged?" A hailstorm that caused substantial damage absolutely has, so it
    is Tier 3 — a broker quoting this jet wants to know it has had major
    structural repairs, whoever or whatever caused them.

    The two rules invert again on zero-damage prior-operator events: the hull
    does not care about an old procedural blip that bent nothing (Tier 0),
    while the certificate never sees it at all because Gate 3 excludes it.

    Args:
        event: canonical AIDS event (damage, event_type, remarks, ...).
        for_hull: True when scoring the airframe, False for the certificate.
        attribution_status: Gate 3 verdict, used for the prior-operator rule.
    """
    damage = str(event.get("aircraft_damage") or "").strip().upper()
    event_type = str(event.get("event_type") or "").strip().upper()[:1]
    remarks = str(event.get("aids_remarks") or event.get("remarks") or "")
    fatalities = event.get("fatalities_count") or 0
    injuries = event.get("injuries_count") or 0

    structural = damage in (DAMAGE_SUBSTANTIAL, DAMAGE_DESTROYED)

    # A zero-damage incident under a previous operator says nothing about this
    # airframe's physical condition today. Hull-side only; the certificate
    # never receives a PRIOR_OPERATOR event in the first place.
    if for_hull and attribution_status == "PRIOR_OPERATOR" and damage == DAMAGE_NONE:
        return 0, ("Zero-damage incident under a previous operator — no bearing "
                   "on the airframe's present condition.")

    # Structural damage is the hull's overriding concern, cause notwithstanding.
    # This sits ABOVE the external-cause check on purpose: that ordering is the
    # entire difference between the two bots.
    if for_hull and structural:
        return 3, (f"Aircraft damage recorded as {damage} — structural repair "
                   f"history relevant to the airframe regardless of cause.")

    # Acts of God and third-party strikes. Nobody flew badly, so the
    # CERTIFICATE is exempt however bad the damage — a hailstorm is not a
    # safety-management finding. Note the absence of a `not structural` guard:
    # the hull has already claimed any structural case as Tier 3 above, so
    # reaching here means we are scoring the operator, where damage severity
    # is irrelevant to culpability. Guarding on damage here was a real bug —
    # it sent hail with SUB damage to Tier 3 on the operator side, which
    # spec test 5 requires to be 0.0.
    if _EXTERNAL_CAUSE.search(remarks):
        return 0, "External cause (wildlife or weather) outside the operator's control."
    if _PARKED_STRUCK.search(remarks):
        return 0, "Aircraft struck by a third party while parked or unoccupied."

    # Severe operational red flags outrank the recorded damage code: a gear-up
    # landing is a major finding even where the FAA logged only MIN.
    if _SEVERE_OPERATIONAL.search(remarks):
        return 3, "Gear-up landing, runway excursion or fuel exhaustion on record."

    # Structural damage is Tier 3 for EITHER event type.
    #
    # This was originally gated on `event_type == "I"`, which let 1,821 SUB and
    # 909 DES rows fall through to the MIN/unrecorded branches and score as
    # minor blips — measured on the real Part 135 remarks. An accident is not
    # evidence of less damage than an incident; the tier reflects the airframe
    # harm, and `aids_event_points` separately promotes an unmatched 'A' to the
    # accident schedule.
    if structural:
        return 3, (f"{'Accident' if event_type == 'A' else 'Incident'} with "
                   f"{damage} damage — substantial structural repair.")

    if damage == DAMAGE_MINOR and _AVOIDABLE_GROUND.search(remarks):
        return 2, "Avoidable ground-handling or taxi damage."

    if damage == DAMAGE_MINOR:
        return 1, "Minor damage from routine operations."

    if damage == DAMAGE_NONE:
        if _PRECAUTIONARY.search(remarks) and not fatalities and not injuries:
            return 0, "Textbook precautionary return or diversion, no damage."
        if _ROUTINE_MECHANICAL.search(remarks):
            return 1, "Routine mechanical fault handled without damage."
        return 0, "No damage recorded and no adverse operational finding."

    # Damage unknown or unrecorded (4,381 rows carry no damage code, and the
    # CSV export carries none at all). Treated as Tier 1 rather than 0 so an
    # unlabelled event is not silently exempted, and not higher because we have
    # no evidence of severity.
    if _ROUTINE_MECHANICAL.search(remarks) or _PRECAUTIONARY.search(remarks):
        return 1, "Mechanical or precautionary event; damage not recorded."
    return 1, "Damage not recorded by the FAA; scored conservatively as minor."


def aids_event_points(
    event: Dict[str, Any],
    *,
    for_hull: bool = False,
    attribution_status: str = "",
) -> Tuple[float, int, str]:
    """
    Raw penalty points for one net-new AIDS event, pre-decay.

    Returns (points, tier, reason).

    An unmatched `Event Type = 'A'` is a genuine accident the NTSB register is
    missing, so it takes the accident weight rather than an incident tier.
    """
    event_type = str(event.get("event_type") or "").strip().upper()[:1]
    if event_type == "A":
        tier, reason = classify_aids_tier(
            event, for_hull=for_hull, attribution_status=attribution_status)
        # Tier 0 still exempts an accident whose cause was entirely external
        # and which bent nothing — the damage check above has already let any
        # structural case through to Tier 3.
        if tier == 0:
            return 0.0, 0, reason
        # The accident schedule applies to an accident that actually damaged
        # the aeroplane. The spec sets 25.0 against SUB damage; handing the
        # same 25.0 to an accident recorded as MIN or with no damage code at
        # all overstates it by an order of magnitude against the tier it was
        # just assigned. Observed live: Air Methods carried Tier 1 AIDS events
        # at sev=25.0, i.e. "routine minor" scored as a hull loss.
        #
        # So the accident weight is reserved for structural damage, and a
        # milder accident keeps its tier points. Either way the event is still
        # flagged as an accident for the narrative — only the arithmetic
        # differs.
        if tier >= 3:
            return UNMATCHED_ACCIDENT_POINTS, tier, (
                "Accident not present in the NTSB register, with structural "
                "damage; scored on the accident schedule. " + reason
            )
        return TIER_POINTS[tier], tier, (
            "Accident not present in the NTSB register; no structural damage "
            "recorded, so scored on its tier. " + reason
        )

    tier, reason = classify_aids_tier(
        event, for_hull=for_hull, attribution_status=attribution_status)
    return TIER_POINTS[tier], tier, reason


def trips_circuit_breaker(event: Dict[str, Any]) -> bool:
    """
    May this AIDS event trip the Catastrophic Circuit Breaker?

    An `Event Type = 'I'` NEVER may, whatever its damage code. The breaker
    exists for catastrophes, and 29,617 of our AIDS rows are incidents — a
    single mislabelled damage field would otherwise zero an operator's score.

    An unmatched accident may, but only on hard evidence: a recorded fatality
    (Injury Status 3, never status 1 which is Total Aboard) or a destroyed
    airframe.
    """
    if str(event.get("event_type") or "").strip().upper()[:1] != "A":
        return False
    if (event.get("fatalities_count") or 0) > 0:
        return True
    return str(event.get("aircraft_damage") or "").upper() == DAMAGE_DESTROYED


#: A Tier 1 cluster escalates the flag; a lone Tier 1 never does.
#:
#: §4.2: "Tier 1 events must NEVER trigger a YELLOW flag on a single isolated
#: event (escalate to YELLOW only on a tight cluster of 3+ Tier 1 events within
#: 24 months)." A blown tyre is normal in active Part 135 flying; three inside
#: two years is a pattern.
TIER_1_CLUSTER_COUNT = 3
TIER_1_CLUSTER_MONTHS = 24


def tier_1_cluster(
    events: Sequence[Dict[str, Any]],
    now: Optional[date] = None,
) -> Tuple[bool, int]:
    """
    Does a Tier 1 cluster exist? Returns (escalate, count_in_window).

    Counts Tier 1 events dated within TIER_1_CLUSTER_MONTHS of `now`, and
    escalates only at TIER_1_CLUSTER_COUNT or more.

    The window is measured from TODAY rather than from the newest event on
    record. Three blown tyres in 2011 are not a current pattern, and anchoring
    to the newest event would make any historical cluster escalate forever —
    the opposite of what time decay is for.

    Returns (False, n) when n is below the threshold, so a caller can report
    the count without escalating.
    """
    if now is None:
        now = datetime.now(timezone.utc).date()
    cutoff = now - timedelta(days=int(TIER_1_CLUSTER_MONTHS * 30.44))

    count = 0
    for event in events:
        if event.get("aids_tier") != 1:
            continue
        when = _as_date(event.get("event_date"))
        if when is not None and when >= cutoff:
            count += 1
    return count >= TIER_1_CLUSTER_COUNT, count


def apply_tier_1_cap(points_by_tier: Dict[int, float]) -> float:
    """
    Total AIDS points with the Tier 1 fleet cap applied.

    Tier 1 is capped at TIER_1_FLEET_CAP because minor blips scale with flight
    hours. An operator flying 40,000 legs a year will log more blown tires than
    one flying 400, and that is a measure of size rather than of safety.
    """
    total = 0.0
    for tier, points in points_by_tier.items():
        total += min(points, TIER_1_FLEET_CAP) if tier == 1 else points
    return total


# ─── Loaders: AIDS events for a fleet or a tail ───────────────────────────────

def load_aids_for_operators(
    operator_ids: Sequence[str],
    db_session_factory: Any = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    AIDS events per operator, in ONE query, as canonical event dicts.

    Matched two ways, mirroring how the NTSB loader reaches an operator:

      * by the 4-character certificate designator. Our certificate_number
        stores the FULL certificate ('GLRA358E'), while AIDS stores only the
        designator ('GLRA'), so the join is on LEFT(cert, 4). Comparing the
        whole string yields zero matches — a real bug caught by measurement,
        since 257 designators do in fact match.
      * by a tail on the operator's current fleet, which reaches events the
        FAA logged without an operator code.

    Returns {operator_id: [canonical event, ...]} with the Gate 4 tier and
    points NOT yet applied — the caller decides hull vs certificate.
    """
    if not operator_ids:
        return {}

    if db_session_factory is None:
        from src.common.config import SessionLocal
        db_session_factory = SessionLocal

    from sqlalchemy import text

    events: Dict[str, List[Dict[str, Any]]] = {}
    session = db_session_factory()
    try:
        rows = session.execute(text("""
            SELECT DISTINCT ON (a.aids_incident_id, o.operator_id)
                   o.operator_id, a.case_id, a.event_type, a.event_date,
                   a.aircraft_damage, a.tail_number, a.operator_code,
                   a.operator_name, a.ntsb_id, a.remarks, a.phase_of_flight,
                   a.fatalities_count, a.injuries_count,
                   reg.serial_number   AS registry_serial,
                   reg.make_model      AS registry_make_model,
                   reg.mfr_year        AS registry_mfr_year,
                   o.certificate_number
            FROM gtj.aids_incidents a
            JOIN gtj.operators o
              ON (a.operator_code IS NOT NULL
                  AND UPPER(TRIM(a.operator_code))
                      = UPPER(LEFT(TRIM(o.certificate_number), 4)))
              OR (a.tail_number IS NOT NULL
                  AND EXISTS (
                        SELECT 1 FROM gtj.aircraft f
                        WHERE f.operator_id = o.operator_id
                          AND f.tail_number IS NOT NULL
                          AND UPPER(TRIM(f.tail_number)) = UPPER(TRIM(a.tail_number))
                  ))
            LEFT JOIN gtj.aircraft reg
                   ON reg.operator_id = o.operator_id
                  AND reg.tail_number IS NOT NULL
                  AND UPPER(TRIM(reg.tail_number)) = UPPER(TRIM(a.tail_number))
            WHERE o.operator_id = ANY(CAST(:ids AS uuid[]))
        """), {"ids": list(operator_ids)}).mappings().all()

        for row in rows:
            event = as_canonical_aids_event(row)
            # Carried so Gate 1 can verify identity without a second query.
            event["registry_serial"] = row["registry_serial"]
            event["registry_make_model"] = row["registry_make_model"]
            event["registry_mfr_year"] = row["registry_mfr_year"]
            event["certificate_number"] = row["certificate_number"]
            events.setdefault(str(row["operator_id"]), []).append(event)
    finally:
        try:
            session.close()
        except Exception:
            pass
    return events


def load_aids_for_tails(
    tails: Sequence[str],
    db_session_factory: Any = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    AIDS events per registration, in ONE query.

    Keyed on the tail alone: an event belongs to the airframe it happened to,
    whoever was operating it. Gate 3 then labels custody without removing the
    event, because structural damage stays with the hull.
    """
    if not tails:
        return {}

    if db_session_factory is None:
        from src.common.config import SessionLocal
        db_session_factory = SessionLocal

    from sqlalchemy import text

    events: Dict[str, List[Dict[str, Any]]] = {}
    session = db_session_factory()
    try:
        rows = session.execute(text("""
            SELECT UPPER(TRIM(a.tail_number)) AS tail,
                   a.case_id, a.event_type, a.event_date, a.aircraft_damage,
                   a.tail_number, a.operator_code, a.operator_name, a.ntsb_id,
                   a.remarks, a.phase_of_flight, a.fatalities_count,
                   a.injuries_count,
                   reg.serial_number AS registry_serial,
                   reg.make_model    AS registry_make_model,
                   reg.mfr_year      AS registry_mfr_year,
                   owner.certificate_number
            FROM gtj.aids_incidents a
            LEFT JOIN gtj.aircraft reg
                   ON reg.tail_number IS NOT NULL
                  AND UPPER(TRIM(reg.tail_number)) = UPPER(TRIM(a.tail_number))
            LEFT JOIN gtj.operators owner ON owner.operator_id = reg.operator_id
            WHERE a.tail_number IS NOT NULL
              AND UPPER(TRIM(a.tail_number)) = ANY(:tails)
        """), {"tails": list(tails)}).mappings().all()

        for row in rows:
            event = as_canonical_aids_event(row)
            event["registry_serial"] = row["registry_serial"]
            event["registry_make_model"] = row["registry_make_model"]
            event["registry_mfr_year"] = row["registry_mfr_year"]
            event["certificate_number"] = row["certificate_number"]
            events.setdefault(row["tail"], []).append(event)
    finally:
        try:
            session.close()
        except Exception:
            pass
    return events


def reconcile_with_ntsb(
    aids_events: Sequence[Dict[str, Any]],
    ntsb_events: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    """
    Run Gate 2 over one entity's events.

    Returns (merged_ntsb_events, net_new_aids_events, merge_count):

      * merged_ntsb_events — every NTSB event, with its AIDS twin folded in
        where one was found. Same length as `ntsb_events`, so the caller's
        scoring is unchanged in count: a merged event is scored ONCE, on the
        NTSB severity.
      * net_new_aids_events — AIDS events with no NTSB counterpart. These are
        the ones Gate 4 tiers.

    An AIDS row may only merge once. Without that guard a tail with two
    same-week events could absorb one AIDS record into both NTSB rows and
    double-count the backfill.
    """
    by_id = {id(event): dict(event) for event in ntsb_events}
    order = [id(event) for event in ntsb_events]
    net_new: List[Dict[str, Any]] = []
    merges = 0

    for aids_event in aids_events:
        candidates = [by_id[key] for key in order if not by_id[key].get("aids_case_id")]
        match = match_aids_to_ntsb(aids_event, candidates)
        if match is None:
            net_new.append(aids_event)
            continue
        for key in order:
            if by_id[key] is match or by_id[key].get("event_id") == match.get("event_id"):
                by_id[key] = merge_canonical(by_id[key], aids_event)
                merges += 1
                break

    return [by_id[key] for key in order], net_new, merges
