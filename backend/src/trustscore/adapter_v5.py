"""
Adapter: existing pipeline output -> TrustScore v5.0 inputs.

The ingestion pipelines emit loosely-typed event dicts shaped for the v3
calculator. v5.0 expects typed `RiskEvent` objects carrying a severity drawn
from the §6 schedule. This module translates between the two so call sites stay
small and the calculator stays pure.

Keeping the mapping here — rather than in the workflow or the router — means
there is one place to change when a pipeline's output shape moves, and one
place to read when asking "where did this severity come from?".

IMPORTANT — v5.0 is not yet fully fed. Several inputs the specification
requires have no pipeline behind them today:

    Churneffective  needs monthly OpSpecs D085 snapshots (none are captured)
    Vtype           needs same-type fleet depth from D085
    Ttenure         needs per-tail D085 onboarding dates
    Lientail        needs FAA DOCINDEX.txt conveyance parsing
    Ost             needs MASTER.txt registrant cross-referencing

Where data is absent this adapter applies the *neutral* value (no penalty), so
missing pipelines never invent risk. That is deliberate but it is not
free: an operator with real churn or a real lien will currently score better
than it should. See `missing_inputs()` for a machine-readable list of what was
defaulted on any given call.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from src.common.lien_classification import lien_tier
from src.trustscore.calculator_v5 import (
    ELI_TAXONOMY,
    OperatorData,
    RiskEvent,
    Severity,
    TailData,
    eli_event,
)

logger = logging.getLogger(__name__)

# Business suffixes stripped when matching operator names. Mirrors
# faa_enforcement_service.normalize_operator_name, which the DOT ingestion
# pipeline uses to populate operator_name_normalized — the two must agree or
# score-time lookups will miss. Duplicated rather than imported to keep this
# module free of that module's openpyxl and database dependencies.
_STRIP_SUFFIXES = re.compile(
    r"\b(LLC\.?|INC\.?|CORP\.?|CO\.?|LTD\.?|L\.?L\.?C\.?|"
    r"INCORPORATED|CORPORATION|COMPANY|LIMITED|DBA)\b",
    re.IGNORECASE,
)


def normalize_operator_name(raw_name: str) -> str:
    """
    Normalize an operator name for matching.

    Must stay byte-for-byte equivalent to
    `faa_enforcement_service.normalize_operator_name`: that function populates
    `dot_enforcement_orders.operator_name_normalized`, and this one queries it.

    Args:
        raw_name: The original operator name string.

    Returns:
        Cleaned, uppercase operator name suitable for comparison.
    """
    if not raw_name:
        return ""
    name = _STRIP_SUFFIXES.sub("", raw_name)
    name = re.sub(r"[.,]+", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name.upper()

# ── Severity mapping for legacy event dicts ──────────────────────────────────

#: NTSB/AIDS injury levels that denote a fatal accident (§6.1 — 50 points).
_FATAL_MARKERS = ("fatal", "fatality", "fatalities")

#: Phrases marking substantial structural damage (§6.1 — 25 points).
_SUBSTANTIAL_MARKERS = ("substantial", "destroyed", "hull loss", "total loss")

#: Phrases marking a serious incident (§6.1 — 15 points).
_SERIOUS_MARKERS = ("serious", "excursion", "incursion", "gear-up", "gear up")

#: Phrases marking a major operational incident (§6.1 — 10 points).
_MAJOR_MARKERS = ("turbulence", "depressuriz", "major")


def classify_ownership(
    *,
    registered_owner: Optional[str] = None,
    operator_name: Optional[str] = None,
    faa_type_registrant: Optional[str] = None,
    faa_status_code: Optional[str] = None,
    fractional_owner: bool = False,
) -> Tuple[str, bool]:
    """
    Ost band for a tail, from what the FAA register says (§5.2).

    Returns (classification, observed). `observed` is False when the registry
    told us nothing, and the caller must then leave Ost at its neutral default
    rather than treat the guess as evidence — `ownership_classification`
    defaults to "exclusive", the most FAVOURABLE value, so an unobserved
    default silently reads as verified operator ownership.

    THIS IS THE POLICY LAYER, DELIBERATELY NOT IN THE INGEST
    --------------------------------------------------------
    ingest_aircraft_registry_detail.py records TYPE REGISTRANT, STATUS CODE and
    FRACT OWNER without interpreting them, because the mapping below is a
    judgement that needs recalibrating as it is tested — and burying it in an
    ingest would mean re-reading a 196 MB archive to change a threshold.

    ORDER MATTERS: worst finding wins.
      1. registration at risk   STATUS CODE <> 'V'     title is in question
      2. co-owned               TYPE REGISTRANT 4 / 9  shared control
      3. fractional             FRACT OWNER = 'Y'      programme aircraft
      4. exclusive              owner name matches the operator
      5. single-purpose entity  everything else observed

    Step 4 is a name comparison, which is weaker evidence than the registry
    fields above it — hence its position. It uses the same punctuation and
    corporate-suffix stripping as the ownership report, because 'Flexjet, Llc'
    and 'FLEXJET LLC' are the same company and a naive compare called 288 tails
    third-party managed.
    """
    status = (faa_status_code or "").strip().upper()
    registrant = (faa_type_registrant or "").strip()

    if status and status != "V":
        return "registration_at_risk", True
    if registrant in {"4", "9"}:
        return "co_owned", True
    if fractional_owner:
        return "fractional", True

    owner = _normalize_company(registered_owner)
    operator = _normalize_company(operator_name)
    if owner and operator and (operator in owner or owner in operator):
        return "exclusive", True

    if owner or registrant:
        # Registry answered, and it is not the operator holding title.
        return "single_purpose_entity", True

    return "exclusive", False


def _normalize_company(name: Optional[str]) -> str:
    """Upper-case, strip punctuation and a trailing corporate suffix."""
    if not name:
        return ""
    cleaned = re.sub(r"[^A-Z0-9 ]", "", str(name).upper())
    cleaned = re.sub(
        r"\s+(LLC|INC|LTD|CORP|CO|LP|LLP|SA|SRL|COMPANY|TRUST|TRUSTEE)\s*$",
        "",
        cleaned,
    )
    return cleaned.strip()


def classify_accident_severity(event: Dict[str, Any]) -> float:
    """
    Map an NTSB/AIDS event dict onto the §6.1 physical safety schedule.

    The pipelines record free-text `event_type`, `injury_level` and `severity`
    fields rather than a schedule value, so the bucket is inferred from those.
    An event that matches nothing falls to the lowest bucket (5) rather than
    zero: it reached a federal accident database, so it is not nothing.

    Args:
        event: Legacy event dict from the NTSB or AIDS pipeline.

    Returns:
        One of the §6.1 severity values.
    """
    blob = " ".join(
        str(event.get(key) or "")
        for key in ("event_type", "injury_level", "severity", "aircraft_damage", "summary")
    ).lower()

    if any(marker in blob for marker in _FATAL_MARKERS):
        return Severity.FATAL_ACCIDENT
    if any(marker in blob for marker in _SUBSTANTIAL_MARKERS):
        return Severity.SUBSTANTIAL_DAMAGE
    if any(marker in blob for marker in _SERIOUS_MARKERS):
        return Severity.SERIOUS_INCIDENT
    if any(marker in blob for marker in _MAJOR_MARKERS):
        return Severity.MAJOR_INCIDENT
    if "accident" in blob:
        return Severity.SUBSTANTIAL_DAMAGE
    return Severity.MINOR_LATENT


def _event_date(event: Dict[str, Any]) -> Any:
    """Pull whichever date key a pipeline happened to use."""
    for key in ("event_date", "date", "filing_date", "date_known", "report_date"):
        value = event.get(key)
        if value:
            return value
    return None


def _reference(event: Dict[str, Any]) -> str:
    """Pull whichever identifier a pipeline happened to use, for audit trails."""
    for key in ("event_id", "faa_case_number", "case_number", "file_number", "control_number"):
        value = event.get(key)
        if value:
            return str(value)
    return ""


def split_fleet_events(
    fleet_events: List[Dict[str, Any]],
) -> Tuple[List[RiskEvent], List[RiskEvent], List[RiskEvent]]:
    """
    Split a mixed legacy event list into the three v5.0 buckets.

    v3 pooled NTSB accidents, FAA enforcement actions and SDRs into one list.
    v5.0 routes them to different terms — accidents to `Orfbase`, SDRs to
    `Sdrfleet`, enforcement to `ELI` — because they decay into different health
    multipliers.

    Args:
        fleet_events: Mixed event dicts from the pipelines.

    Returns:
        (accident_events, sdr_events, legal_events)
    """
    accidents: List[RiskEvent] = []
    sdrs: List[RiskEvent] = []
    legal: List[RiskEvent] = []

    for event in fleet_events or []:
        event_type = str(event.get("event_type") or "").lower()
        date = _event_date(event)
        ref = _reference(event)

        if event_type == "faa_sdr":
            # Pre-classified against the §6.2 schedule by the producer —
            # ingest_sdrs.py from the FAA's own precaution/nature codes, or
            # sdrs_service from the narrative.
            #
            # `is None` rather than `or`: 0.0 is falsy, and it is a REAL
            # severity meaning the FAA recorded precaution code K (NONE) — no
            # operational consequence. That is 88% of all reports. Collapsing
            # it to SDR_UNSCHEDULED_LANDING would charge 5 points for every
            # routine finding and pin half the fleet at the 30-point cap,
            # which is the inflation the coded mapping exists to avoid.
            raw_severity = event.get("sdr_severity")
            sdrs.append(RiskEvent(
                severity=float(
                    Severity.SDR_UNSCHEDULED_LANDING
                    if raw_severity is None else raw_severity
                ),
                event_date=date,
                event_type="faa_sdr",
                source="SDRS",
                reference=ref,
            ))
        elif event_type == "faa_enforcement":
            # FAA enforcement is regulatory conduct, so it feeds ELI. The AGC
            # report set has no §6.3 taxonomy code, so it is mapped to the
            # enforcement bucket rather than guessed into a more severe one.
            legal.append(RiskEvent(
                severity=Severity.ELI_MAJOR,
                event_date=date,
                event_type="FAA_ENFORCEMENT",
                source="FAA_AGC",
                reference=ref,
            ))
        else:
            accidents.append(RiskEvent(
                severity=classify_accident_severity(event),
                event_date=date,
                event_type=str(event.get("event_type") or "accident"),
                source="NTSB",
                reference=ref,
                # §4.1a. Carried as raw facts so the circuit breaker does not
                # have to re-derive a catastrophe from a severity value that
                # exposure normalization and decay will already have diluted.
                fatalities=_fatality_count(event),
                aircraft_damage=str(event.get("aircraft_damage") or ""),
                # Set by the attribution gate at load time. Survives onto the
                # event so the narrative can exonerate a current operator for
                # a PRIOR_OPERATOR event it is still required to document.
                attribution_status=str(event.get("attribution_status") or ""),
                attribution_basis=str(event.get("attribution_basis") or ""),
                investigation_status=str(
                    event.get("investigation_status")
                    or event.get("report_type")
                    or event.get("investigation_type")
                    or ""
                ),
            ))

    return accidents, sdrs, legal


#: FAA DOC-TYPE codes mapped to what they actually mean, verbatim from
#: ardata.pdf. See `common.faa_registry` for the full table.
#:
#: The FAA does NOT record whether a security interest is a mechanic's lien, a
#: tax lien or an aircraft loan — all three are filed as `S/A`. Any label more
#: specific than "security interest" is an invention, and because event_type
#: reaches the narrative payload verbatim, an invented label is repeated to the
#: client as fact.
_LIEN_DOC_TYPE_LABELS = {
    "S/A": "ACTIVE_SECURITY_INTEREST",
    "CSC": "OWNERSHIP_WITH_SECURITY_INTEREST",
    "CRT": "COURT_DOCUMENT",
}


def _lien_event_type(record: Dict[str, Any]) -> str:
    """
    An event label the filing can actually support.

    Three distinct cases, kept distinct. An absent `doc_type` key and a
    recognised code are different facts, and a code we do not recognise is a
    third — collapsing them would repeat the error this function exists to
    fix, just one level down.

        recognised code        -> its specific meaning (S/A, CSC, CRT)
        key absent entirely    -> ACTIVE_ENCUMBRANCE, the generic claim
        present but unknown    -> ACTIVE_ENCUMBRANCE, and LOGGED, because an
                                  unmapped code means the FAA vocabulary moved
                                  and the table above needs updating

    `fetch_tail_liens` always supplies `doc_type` (verified against live data),
    so the absent case means a caller constructed the record by hand.
    """
    if "doc_type" not in record:
        return "ACTIVE_ENCUMBRANCE"

    doc_type = str(record.get("doc_type") or "").strip().upper()
    if not doc_type:
        return "ACTIVE_ENCUMBRANCE"

    label = _LIEN_DOC_TYPE_LABELS.get(doc_type)
    if label is None:
        logger.warning(
            "Unmapped FAA lien doc_type %r — scoring it as a generic "
            "encumbrance. Add it to _LIEN_DOC_TYPE_LABELS if it is a real "
            "code; see common.faa_registry for the ardata.pdf table.",
            doc_type,
        )
        return "ACTIVE_ENCUMBRANCE"
    return label


#: Injury-level strings that mean somebody died.
_FATAL_INJURY_MARKERS = ("fatal", "death", "deceased")


def _fatality_count(event: Dict[str, Any]) -> Optional[int]:
    """
    Fatalities on an event, or None when no source reported any.

    None and 0 are deliberately different. An open NTSB docket carries no
    injury tally for weeks, and `HighestInjuryLevel` was observed empty even
    on a *final* report — so a missing value cannot be read as "nobody died".
    Only an explicitly reported 0 means that.

    Checked in order of reliability:
      1. an explicit numeric count (total_fatalities, fatalities, ...)
      2. an injury-level string containing "fatal"
      3. otherwise None — unknown, not zero
    """
    for key in ("total_fatalities", "fatalities", "fatality_count",
                "injury_onboard_count"):
        value = event.get(key)
        if value in (None, ""):
            continue
        try:
            return int(float(value))
        except (TypeError, ValueError):
            continue

    level = " ".join(
        str(event.get(key) or "")
        for key in ("injury_level", "highest_injury", "highest_injury_level")
    ).lower()
    if any(marker in level for marker in _FATAL_INJURY_MARKERS):
        # Fatal confirmed, exact count not given. 1 is the minimum consistent
        # with the report and is enough to trip the breaker.
        return 1
    if level.strip() in ("none", "no injuries", "uninjured"):
        return 0

    return None


def ucc_filings_to_legal_events(ucc_filings: List[Dict[str, Any]]) -> List[RiskEvent]:
    """
    Map UCC filings onto the §6.3 encumbrance bucket.

    v5.0 has no `FSF` term; liens feed `ELI` instead. Only *unresolved* filings
    are scored — a lapsed or terminated lien is not an active encumbrance.

    Note this is a near-neighbour of, not a substitute for, the specification's
    intent: §7 Pipeline 3 calls for FAA DOCINDEX.txt conveyance codes (M/T),
    which capture aviation mechanic's liens specifically. State UCC filings are
    broader and noisier. When DOCINDEX parsing lands, prefer it.

    Args:
        ucc_filings: Legacy UCC filing dicts.

    Returns:
        RiskEvents for filings that appear active.
    """
    # §6.3a A UCC-1 IS NOT A DEFAULT, SO IT NO LONGER SCORES.
    #
    # A UCC-1 financing statement records that a secured party has an interest
    # in collateral. For an aircraft operator that is, overwhelmingly, the bank
    # or lessor that financed the aeroplane — the paperwork of owning equipment,
    # not evidence of distress. Every financed hull in the fleet generates one.
    #
    # Charging it ELI_ENCUMBRANCE (20 points) therefore penalised operators for
    # having bought aircraft, and because ELI gates Hconduct it also pushed
    # legal_title to Flagged on routine bank filings. An operator that leases
    # its fleet outright would score better than one that financed it.
    #
    # What SHOULD enter ELI is a creditor acting because they were not paid:
    # a mechanic's lien (DOCINDEX conveyance code M), a tax claim (T), or a
    # verified trade-creditor default. State UCC data carries no such
    # distinction — it does not say whether the secured party is a bank or an
    # unpaid MRO — so none of it qualifies.
    #
    # The filings are still RETURNED to the caller for the audit trail; they
    # simply carry no severity. `missing_input_keys` continues to raise the
    # lien gap, so "no penalty" is not reported as "title verified clear".
    events: List[RiskEvent] = []
    for filing in ucc_filings or []:
        status = str(filing.get("status") or "").lower()
        if any(word in status for word in ("lapsed", "terminated", "released", "resolved", "expired")):
            continue
        if not _is_scoreable_lien(filing):
            continue
        events.append(RiskEvent(
            severity=Severity.ELI_ENCUMBRANCE,
            event_date=filing.get("filing_date"),
            event_type="ACTIVE_MECHANICS_OR_TAX_LIEN",
            source="UCC",
            reference=str(filing.get("file_number") or ""),
        ))
    return events


#: §6.3a FAA DOCINDEX conveyance codes that represent a creditor acting on
#: non-payment, as opposed to recording a financing interest.
#:
#:   M  mechanic's lien — an MRO or shop filing because an invoice went unpaid
#:   T  tax lien / claim — a revenue authority asserting a debt
#:
#: Deliberately NOT included:
#:   S/A  security conveyance. The FAA files a bank loan, a lessor's interest
#:        and a mechanic's lien under this one code, so it cannot distinguish
#:        them — and the common case by far is ordinary financing.
#:   CSC  ownership with a security interest. Same reasoning.
#:   CRT  court document. May or may not be adverse; needs reading, not scoring.
DISTRESS_LIEN_CODES = frozenset({"M", "T"})

#: Phrases in a filing's own fields that evidence non-payment rather than
#: financing. Used only when an explicit conveyance code is absent.
_DISTRESS_PHRASES = (
    "mechanic", "mechanics lien", "materialman", "artisan",
    "tax lien", "tax claim", "irs", "state tax", "levy",
    "judgment", "writ", "garnish", "default",
)

#: Phrases that positively identify routine financing, which must never score
#: even if a noisy field also trips a distress phrase.
_FINANCING_PHRASES = (
    "security agreement", "security interest", "financing statement",
    "ucc-1", "ucc1", "chattel mortgage", "aircraft loan", "lease",
)


def _is_scoreable_lien(filing: Dict[str, Any]) -> bool:
    """
    True only when a filing evidences non-payment, not financing (§6.3a).

    Order matters: an explicit FAA conveyance code is authoritative, so it is
    checked first and alone. Only when no code is present does this fall back
    to reading the filing's text, and there a financing phrase WINS over a
    distress phrase — "security agreement" alongside the word "default" in a
    boilerplate clause is a loan, and the expensive mistake is scoring a loan
    as distress rather than missing a lien that DOCINDEX will catch properly.
    """
    code = str(
        filing.get("conveyance_code")
        or filing.get("doc_type")
        or filing.get("lien_type")
        or ""
    ).strip().upper()
    if code:
        return code in DISTRESS_LIEN_CODES

    blob = " ".join(
        str(filing.get(key) or "")
        for key in ("type", "description", "collateral", "secured_party",
                    "filing_type", "notes")
    ).lower()
    if not blob:
        # Nothing to judge on. Not scored: a filing we cannot classify is not
        # evidence of distress, and the lien gap flag already reports that
        # title was not verified.
        return False
    if any(phrase in blob for phrase in _FINANCING_PHRASES):
        return False
    return any(phrase in blob for phrase in _DISTRESS_PHRASES)


#: DOT order types that represent an adverse finding against the operator.
#: `dismissal` is deliberately excluded — a dismissed complaint is not a
#: violation, and scoring it would penalize operators who were cleared.
#: `unknown` is also excluded: the LLM extractor emits it when it could not
#: classify the order, and an unclassified row is not evidence of wrongdoing.
_DOT_SCORED_ORDER_TYPES = frozenset({"consent_order", "settlement", "enforcement_action"})

#: §6.3 mapping for DOT order types. A formal consent order is the taxonomy's
#: named DOT case (25 points); settlements and other enforcement actions carry
#: the same weight, being equally formal federal outcomes.
_DOT_TYPE_TO_VIOLATION = {
    "consent_order": "DOT_OACP_CONSENT_ORDER",
    "settlement": "DOT_OACP_CONSENT_ORDER",
    "enforcement_action": "DOT_OACP_CONSENT_ORDER",
}


def dot_orders_to_legal_events(orders: List[Any]) -> List[RiskEvent]:
    """
    Map DOT OACP enforcement orders onto the §6.3 taxonomy.

    Implements Pipeline 8. Accepts either `DOTEnforcementOrder` ORM rows or
    plain dicts with the same field names, so callers can pass query results
    directly.

    Dismissals and unclassified rows are skipped — see `_DOT_SCORED_ORDER_TYPES`.
    An order with no `effective_date` still scores, undecayed, because an
    undated federal enforcement action is not less real for lacking a date.

    Args:
        orders: DOTEnforcementOrder rows or equivalent dicts.

    Returns:
        RiskEvents for orders that represent an adverse finding.
    """
    events: List[RiskEvent] = []
    for order in orders or []:
        get = order.get if isinstance(order, dict) else lambda k, o=order: getattr(o, k, None)

        order_type = str(get("order_type") or "unknown").strip().lower()
        if order_type not in _DOT_SCORED_ORDER_TYPES:
            continue

        event = eli_event(
            _DOT_TYPE_TO_VIOLATION[order_type],
            event_date=get("effective_date"),
            source="DOT_OACP",
            reference=str(get("order_number") or ""),
        )
        if event is not None:
            events.append(event)
    return events


def fetch_dot_orders_for_operator(operator_name: str, db_session_factory: Any = None) -> List[Any]:
    """
    Look up DOT enforcement orders for an operator by normalized name.

    The ingestion pipeline stores no operator_id foreign key, so matching is by
    `operator_name_normalized` — the same normalization this module and
    `faa_enforcement_service` apply, so the two sides agree.

    Name matching is weaker than §8 would like: it cannot follow a certificate
    through a rebrand the way a certificate-designator anchor would. Until the
    historical-DBA array exists, an operator that renamed itself after an order
    was filed will not match.

    Returns an empty list on any failure — a database or schema problem must
    never fail a scoring run.

    Args:
        operator_name: Operator trade name.
        db_session_factory: Callable returning a SQLAlchemy session. Defaults to
            the application's SessionLocal.

    Returns:
        Matching DOTEnforcementOrder rows, or [] if none or on error.
    """
    if not operator_name:
        return []

    session = None
    try:
        if db_session_factory is None:
            from src.common.config import SessionLocal
            db_session_factory = SessionLocal

        from src.common.models import DOTEnforcementOrder

        normalized = normalize_operator_name(operator_name)
        if not normalized:
            return []

        # Match every name on this certificate (§8). A DOT order names the
        # respondent as filed, so an operator that has since rebranded would
        # otherwise appear to have no enforcement history.
        from src.common.entity_resolution import resolve_operator_names

        names = resolve_operator_names(
            operator_name, db_session_factory=db_session_factory
        ) or [normalized]

        session = db_session_factory()
        return (
            session.query(DOTEnforcementOrder)
            .filter(DOTEnforcementOrder.operator_name_normalized.in_(names))
            .all()
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("DOT enforcement lookup failed for %s: %s", operator_name, exc)
        return []
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def fetch_fleet_size(operator_name: str, db_session_factory: Any = None) -> int:
    """
    Count active tails on an operator's certificate — `Vf` in §4.1.

    Counts `gtj.aircraft` rows joined to the operator by name. The
    specification sources `Vf` from OpSpecs D085 via JETNET (Pipeline 2); this
    is a stand-in until that pipeline exists, and it is a close one — the
    aircraft table is populated from the same registry data.

    `Vf` normalizes accident risk by `MAX(1, SQRT(Vf))`, so getting this wrong
    is not cosmetic. A 671-aircraft operator scored as `Vf=1` carries roughly
    26x the per-incident penalty it should.

    Returns 0 on any failure, which the calculator treats as "unknown" and
    normalizes by 1 — the same conservative behaviour as before this lookup
    existed.

    Args:
        operator_name: Operator name as it appears in gtj.operators.
        db_session_factory: Callable returning a SQLAlchemy session. Defaults
            to the application's SessionLocal.

    Returns:
        Number of aircraft on the certificate, or 0 if unknown.
    """
    if not operator_name:
        return 0

    session = None
    try:
        if db_session_factory is None:
            from src.common.config import SessionLocal
            db_session_factory = SessionLocal

        from sqlalchemy import text

        session = db_session_factory()
        count = session.execute(
            text("""
                SELECT COUNT(a.aircraft_id)
                FROM gtj.aircraft a
                JOIN gtj.operators o ON o.operator_id = a.operator_id
                WHERE o.name = :name
            """),
            {"name": operator_name},
        ).scalar()
        return int(count or 0)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Fleet size lookup failed for %s: %s", operator_name, exc)
        return 0
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


#: Snapshot source holding the FAA Part 135 D085 authorization table — the
#: legally authorized fleet, which is what §3 means by Vf. Written weekly by
#: scripts/ingest_d085.py. Distinct from 'gtj.aircraft', JETNET's view of what
#: an operator holds.
D085_SOURCE = "opspecs_d085"

def fetch_fleet_tails(
    operator_name: str,
    db_session_factory: Any = None,
) -> List[Dict[str, Any]]:
    """
    Every tail on an operator's certificate, with serial and type.

    Needed by two lookups that are only reliable when keyed to an airframe
    rather than to a company name:

      * NTSB CAROL by `Aircraft.RegistrationNumber` — NTSB files an accident
        against the operator name *of the day*, so a rebranded operator reads
        clean when searched by name (§11.2);
      * FAA SDRS by serial, for reports filed with a blank or mistyped
        N-number (§11.4).

    Prefers the D085 roster — the *legally authorized* fleet, which is what §3
    means by Vf — and falls back to `gtj.aircraft` when an operator is absent
    from the ingested roster. The fallback matters: D085 covers 1,664 operators
    against 1,845 in `gtj.operators`, so keying only on D085 would silently
    skip the remainder.

    D085 carries no serial number, so serials always come from `gtj.aircraft`
    and are joined on tail number.

    Returns [] on any failure. The callers degrade to name-only matching, which
    is what they did before this existed.

    Args:
        operator_name: Operator name as it appears in gtj.operators.
        db_session_factory: Callable returning a session; defaults to
            SessionLocal.

    Returns:
        Dicts of {tail_number, serial_number, make_model}, deduplicated by
        tail number.
    """
    if not operator_name:
        return []

    session = None
    try:
        if db_session_factory is None:
            from src.common.config import SessionLocal
            db_session_factory = SessionLocal

        from sqlalchemy import text

        session = db_session_factory()

        # gtj.aircraft first: it is the only source carrying serial and
        # make_model, both of which the SDRS serial fallback needs.
        rows = session.execute(
            text("""
                SELECT a.tail_number, a.serial_number, a.make_model
                FROM gtj.aircraft a
                JOIN gtj.operators o ON o.operator_id = a.operator_id
                WHERE o.name = :name AND a.tail_number IS NOT NULL
            """),
            {"name": operator_name},
        ).mappings().all()

        fleet: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            tail = str(row["tail_number"]).strip().upper()
            if tail:
                fleet[tail] = {
                    "tail_number": tail,
                    "serial_number": row["serial_number"],
                    "make_model": row["make_model"],
                }

        # D085 adds tails the operator is AUTHORIZED to fly that JETNET may not
        # list. Serial and type stay empty for these — D085 does not publish
        # them — which the SDRS matcher handles by skipping the serial path for
        # that tail rather than guessing.
        authorized = session.execute(
            text("""
                SELECT DISTINCT tail_number
                FROM gtj.fleet_snapshots
                WHERE operator_name = :name AND source = :source
                  AND tail_number IS NOT NULL
            """),
            {"name": operator_name, "source": D085_SOURCE},
        ).all()
        for (tail_raw,) in authorized:
            tail = str(tail_raw).strip().upper()
            if tail and tail not in fleet:
                fleet[tail] = {
                    "tail_number": tail,
                    "serial_number": None,
                    "make_model": None,
                }

        return list(fleet.values())
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Fleet tail lookup failed for %s: %s", operator_name, exc)
        return []
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


#: Shortest snapshot span that may be reported as churn.
#:
#: §3 asks for 12 months. Half of that is the point below which the figure
#: stops approximating the metric and starts misrepresenting it — a fleet with
#: real annual turnover is indistinguishable from a stable one over a few
#: weeks. Below this, fetch_churn returns None so GAP_CHURN keeps firing.
#:
#: Not set to the full 12 months because a 6-to-12-month window understates
#: churn without inventing it, and `window_days` is returned so a caller can
#: see how much history actually backed the number.
_MIN_CHURN_WINDOW_DAYS = 180


def resolve_operator_id(
    operator_name: str,
    db_session_factory: Any = None,
) -> Optional[str]:
    """
    `gtj.operators.operator_id` for an operator name, or None.

    Exists so fetch_cached_accidents can match accidents attributed to the
    operator rather than only to a current tail. Matched on exact name, the
    same convention fetch_fleet_tails uses, so an operator resolvable for its
    fleet is resolvable here too.

    Returns None when the name is absent or matches more than one row — an
    ambiguous match would attribute one company's accidents to another, which
    is worse than the tail-only behaviour it replaces.
    """
    if not operator_name:
        return None

    session = None
    try:
        if db_session_factory is None:
            from src.common.config import SessionLocal
            db_session_factory = SessionLocal

        from sqlalchemy import text

        session = db_session_factory()
        rows = session.execute(
            text("""
                SELECT operator_id FROM gtj.operators
                WHERE name = :name LIMIT 2
            """),
            {"name": operator_name},
        ).all()
        if len(rows) != 1:
            return None
        return str(rows[0][0])
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Operator id lookup failed for %r: %s", operator_name, exc)
        return None
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def fetch_cached_accidents(
    tail_numbers: List[str],
    db_session_factory: Any = None,
    operator_id: Any = None,
) -> List[Dict[str, Any]]:
    """
    Accident records for a fleet from `gtj.ntsb_incidents` — the CAROL fallback.

    Used when the live CAROL query fails. On 2026-11-20 CAROL returned HTTP 500
    to every request for over a day; without a fallback the scorer had no
    accident evidence at all, and an empty result is arithmetically identical
    to a clean record. §3a now flags that case GREY and damps confidence, but a
    flag is not evidence — this supplies the evidence.

    TWO MATCH PATHS, BECAUSE A TAIL ALONE MISSES MOST OF THEM
    ---------------------------------------------------------
    Matching on registration only was hiding 219 of the 237 accidents already
    attributed to an operator in this table (92%), across 104 operators:

      * 141 rows carry no registration at all. An accident can predate our
        fleet records or name only the operator; NTSB_JSON_IMPORT rows are
        entirely of this kind (141 of 149 are operator-linked, none has a
        tail), so a tail filter can never reach them.
      * 77 name a tail that is not in `gtj.aircraft` — sold, re-registered,
        or destroyed in the accident being described.

    Westwind Helicopters (IAVA) was the clearest case: TrustScore 100.00 while
    holding CEN17FA112, a 2017 fatal accident on N1371. The row was ingested
    correctly and linked to the operator correctly; N1371 simply is not among
    the 23 tails on its certificate today, so the lookup never saw it. A
    perfect score on an operator with a fatality on record is the same failure
    the §3a damping was added to prevent — absent evidence reading as good
    news.

    So rows are now matched by tail OR by `operator_id`. Deduplicated on
    `ntsb_incident_id`, because an accident on a current tail satisfies both
    arms and must be counted once; `Orfbase` sums events, so a duplicate is a
    double penalty.

    ON data_source
    --------------
    The tail arm stays restricted to NTSB_BULK_AVALL, whose rows carry a
    registration on effectively every row. The operator arm accepts any
    source: NTSB_JSON_IMPORT exists precisely to hold older operator-attributed
    accidents, and excluding it was the reason 141 of them were invisible. The
    original exclusion was written when 245 of 247 cached rows had no tail —
    correct for a tail-keyed query, wrong once operator_id is a key too.

    Returns event dicts in the same shape `split_fleet_events` expects, so the
    caller substitutes them for the live result with no further mapping.

    Returns [] on any failure — a fallback that raises is worse than no
    fallback.

    Args:
        tail_numbers: N-numbers to match, with or without the leading N.
        db_session_factory: Callable returning a session; defaults to
            SessionLocal.
        operator_id: Operator whose attributed accidents should also be
            returned. Optional — omitting it reproduces the old tail-only
            behaviour exactly.
    """
    normalized = sorted({
        (t or "").strip().upper() for t in (tail_numbers or []) if (t or "").strip()
    })
    if not normalized and operator_id is None:
        return []

    session = None
    try:
        if db_session_factory is None:
            from src.common.config import SessionLocal
            db_session_factory = SessionLocal

        from sqlalchemy import text

        session = db_session_factory()
        rows = session.execute(
            text("""
                SELECT DISTINCT ON (i.ntsb_incident_id)
                       i.ntsb_incident_id,
                       i.ntsb_number, i.public_docket, i.event_date,
                       i.tail_number,
                       i.event_type::text AS event_type,
                       i.highest_injury::text AS highest_injury,
                       i.aircraft_damage::text AS aircraft_damage,
                       i.total_fatalities,
                       i.data_source,
                       -- P108 attribution fields, plus the registry side of
                       -- the comparison. The airframe gate needs both serials
                       -- in one row; fetching our own per event would be a
                       -- query per accident.
                       i.serial_number     AS ntsb_serial,
                       i.aircraft_category AS ntsb_category,
                       i.oper_cert_num,
                       i.oper_code,
                       a.serial_number     AS registry_serial,
                       a.make_model        AS registry_make_model,
                       a.mfr_year          AS registry_mfr_year
                FROM gtj.ntsb_incidents i
                -- LEFT: an operator-attributed row with no tail still has to
                -- come through. It simply has no registry side to compare,
                -- and the gate treats that as "not comparable", not "fails".
                LEFT JOIN gtj.aircraft a
                       ON a.tail_number IS NOT NULL
                      AND UPPER(TRIM(a.tail_number)) = UPPER(TRIM(i.tail_number))
                WHERE (
                        i.data_source = 'NTSB_BULK_AVALL'
                        AND :has_tails
                        AND UPPER(i.tail_number) = ANY(:tails)
                      )
                   OR (
                        :operator_id IS NOT NULL
                        AND i.operator_id = CAST(:operator_id AS uuid)
                      )
                ORDER BY i.ntsb_incident_id, i.event_date DESC
            """),
            {
                "tails": normalized or [""],
                "has_tails": bool(normalized),
                "operator_id": str(operator_id) if operator_id else None,
            },
        ).mappings().all()
        # DISTINCT ON needs ntsb_incident_id leading its ORDER BY, so the
        # newest-first ordering the caller expects is restored here.
        rows = sorted(
            rows,
            key=lambda r: (r["event_date"] is not None, r["event_date"]),
            reverse=True,
        )

        # GATE 1 — airframe identity. A tail number is not an identity: 146 of
        # 758 comparable fleet matches are a different hull wearing a recycled
        # N-number, 28 of them fatal. Discarding here rather than at the
        # caller means no scoring path can consume one by forgetting to ask.
        #
        # Rows with no registry side (operator-attributed, no tail) pass
        # through: there is nothing to compare, which is not the same as a
        # conflict. Those are the 141 NTSB_JSON_IMPORT rows the operator arm
        # exists to reach.
        from src.trustscore.attribution import gate_airframe_identity

        kept = []
        for row in rows:
            ok, reason = gate_airframe_identity(
                {
                    "serial_number": row["ntsb_serial"],
                    "aircraft_category": row["ntsb_category"],
                    "event_date": row["event_date"],
                },
                {
                    "serial_number": row["registry_serial"],
                    "make_model": row["registry_make_model"],
                    "mfr_year": row["registry_mfr_year"],
                },
            )
            if ok:
                kept.append(row)
            else:
                logger.info(
                    "Airframe gate discarded %s on %s: %s",
                    row["public_docket"] or row["ntsb_number"],
                    row["tail_number"], reason,
                )
        rows = kept

        return [
            {
                "event_id": row["public_docket"] or row["ntsb_number"],
                # ISO STRING, NOT A datetime. These events are stored verbatim
                # in gtj.trust_scores.factors, which is jsonb — a datetime
                # raises "Object of type datetime is not JSON serializable" on
                # INSERT, save_trust_score_to_supabase catches it and returns
                # False, and the score is computed, returned to the caller and
                # then silently discarded.
                #
                # That failure was invisible for three rescore runs: the API
                # prints the score before saving, so the console showed correct
                # numbers for operators whose stored score never moved. It only
                # bites on this path — live CAROL already returns ISO strings —
                # so it breaks exactly when CAROL is down and this fallback is
                # the only source of safety evidence.
                #
                # _parse_date accepts both, so decay maths is unaffected.
                "event_date": (
                    row["event_date"].isoformat()
                    if hasattr(row["event_date"], "isoformat")
                    else row["event_date"]
                ),
                # Title-cased so classify_accident_severity's substring match
                # behaves identically to the live CAROL path.
                "event_type": (row["event_type"] or "Accident").title(),
                "injury_level": (row["highest_injury"] or "").title(),
                "aircraft_damage": (row["aircraft_damage"] or "").title(),
                "total_fatalities": row["total_fatalities"],
                "tail_number": row["tail_number"],
                # Which snapshot the row came from, rather than a constant:
                # an operator-attributed NTSB_JSON_IMPORT row with no tail is
                # weaker evidence than a registration-matched bulk row, and a
                # reader of the audit trail should be able to tell them apart.
                "source": row["data_source"] or "NTSB_BULK",
            }
            for row in rows
        ]
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Cached accident lookup failed: %s", exc)
        return []
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def fetch_churn(
    operator_name: str,
    months_back: int = 12,
    db_session_factory: Any = None,
) -> Optional[Dict[str, int]]:
    """
    Trailing D085 fleet churn — TailsAdded, TailsRemoved and BaselineVf (§3).

    Churn is a *differential*, so it cannot be derived from current state: it is
    the set difference of authorized N-numbers between the newest D085 snapshot
    and one about `months_back` earlier. gtj.aircraft is updated in place and
    keeps no history, which is why gtj.fleet_snapshots exists.

    Returns None — not zeroes — when churn cannot be computed, so the caller can
    distinguish "no movement" from "no history yet". Reporting 0 for both would
    make an operator with a single snapshot look stable rather than unmeasured,
    and `Churneffective` of 0 is a full confidence score under §3.

    Baseline selection: the oldest snapshot at or before the `months_back` mark,
    or the oldest held if history is shorter. A shorter window understates churn
    rather than inventing it, and `window_days` is returned so the caller can
    see how much history actually backed the figure.

    Args:
        operator_name: Operator name as it appears in gtj.operators.
        months_back: Target window. §3 specifies 12 months.
        db_session_factory: Callable returning a session; defaults to
            SessionLocal.

    Returns:
        {"tails_added", "tails_removed", "baseline_fleet_size", "window_days"},
        or None when fewer than two D085 snapshots exist for this operator.
    """
    if not operator_name:
        return None

    session = None
    try:
        if db_session_factory is None:
            from src.common.config import SessionLocal
            db_session_factory = SessionLocal

        from sqlalchemy import text

        session = db_session_factory()

        # Resolve through the certificate's full name array (§8), so an
        # operator that rebranded still matches its own snapshot history.
        try:
            from src.common.entity_resolution import resolve_operator_names
            names = resolve_operator_names(
                operator_name, db_session_factory=db_session_factory
            ) or [normalize_operator_name(operator_name)]
        except Exception:
            names = [normalize_operator_name(operator_name)]

        # Resolve to operator_ids in Python rather than matching names in SQL.
        # `names` are *normalized* ("TRITON AIR"), while gtj.operators holds the
        # raw name ("Triton Air Llc") and has no normalized column to join on —
        # unlike dot_enforcement_orders, where the ingestion pipeline stores
        # one. Comparing the two directly never matches.
        wanted = set(names)
        operator_ids = [
            str(r[0]) for r in session.execute(
                text("SELECT operator_id, name FROM gtj.operators WHERE name IS NOT NULL")
            )
            if normalize_operator_name(r[1]) in wanted
        ]
        if not operator_ids:
            return None

        months = [
            r[0] for r in session.execute(
                text("""
                    SELECT DISTINCT snapshot_month
                    FROM gtj.fleet_snapshots
                    WHERE source = :source
                      AND operator_id = ANY(CAST(:ids AS uuid[]))
                    ORDER BY snapshot_month DESC
                """),
                {"source": D085_SOURCE, "ids": operator_ids},
            )
        ]

        if len(months) < 2:
            return None

        current = months[0]
        baseline = next(
            (m for m in months if (current - m).days >= months_back * 28),
            months[-1],
        )

        # Refuse a window too short to mean anything.
        #
        # §3 defines churn over 12 months. A three-week diff is not a weak
        # version of that metric — it is a different and far noisier one: a
        # fleet that turns over twice a year looks identical to a stable one
        # when sampled three weeks apart.
        #
        # Returning a number here would be actively worse than returning
        # nothing, because Churneffective = 0 is a FULL confidence score under
        # §3. Every operator would clear GAP_CHURN and read as evidenced-stable
        # on evidence that cannot support it.
        #
        # This fires today and will keep firing: web.archive.org holds exactly
        # one usable capture of the D085 file (2026-10-18), so the trailing
        # window cannot be backfilled and has to accrue month by month.
        window_days = (current - baseline).days
        if window_days < _MIN_CHURN_WINDOW_DAYS:
            logger.info(
                "Churn window for %s is only %d days (need %d); reporting "
                "unmeasured rather than a figure §3 cannot support",
                operator_name, window_days, _MIN_CHURN_WINDOW_DAYS,
            )
            return None

        def tails_at(month) -> set:
            return {
                r[0] for r in session.execute(
                    text("""
                        SELECT tail_number
                        FROM gtj.fleet_snapshots
                        WHERE source = :source
                          AND snapshot_month = :month
                          AND operator_id = ANY(CAST(:ids AS uuid[]))
                    """),
                    {"source": D085_SOURCE, "month": month, "ids": operator_ids},
                )
            }

        now_set, then_set = tails_at(current), tails_at(baseline)
        if not then_set:
            return None

        return {
            "tails_added": len(now_set - then_set),
            "tails_removed": len(then_set - now_set),
            # §3 divides by the baseline, not the current fleet: an operator
            # that halved its fleet must be measured against what it had.
            "baseline_fleet_size": len(then_set),
            "window_days": (current - baseline).days,
        }
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Churn lookup failed for %s: %s", operator_name, exc)
        return None
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def fetch_tail_liens(
    tail_number: str,
    db_session_factory: Any = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    Active lien filings against one N-number — `Lientail` in §4.2.

    Reads gtj.tail_liens, written weekly by scripts/ingest_tail_liens.py from
    the FAA DOCINDEX index. Only unreleased filings are returned: §4.2 charges
    unresolved encumbrances, and a lien discharged by a later REL/REP is not
    one.

    ONE ENCUMBRANCE PER FINANCING, NOT PER DOCUMENT
    -----------------------------------------------
    Rows are grouped by (doc_type, doc_date, party). Aircraft financing is
    routinely recorded as one document per collateral item — airframe, each
    engine, avionics — so a single secured loan arrives as a run of
    sequentially numbered filings:

        N402XT  S/A  2025-01-08  ARE016566074  GUNTRACK AVIATION LLC
        N402XT  S/A  2025-01-08  ARE016566076  GUNTRACK AVIATION LLC
        …16 documents, DOC-IDs stepping by 2, one party, one day

    That is one encumbrance. Charged per document it cost N402XT 18 §4.2
    penalties and drove the tail to 67.45 against 95.92 unencumbered — a normal
    secured loan scored as catastrophic distress.

    Note this is deliberately the INVERSE of the storage key (migration 082
    keys rows on DOC-ID *including* party-duplicates). The two serve different
    purposes and both are correct: the table is the factual record of what was
    filed, one row per document; this function answers "how many distinct
    encumbrances exist", which is what §4.2 charges. `reference` carries the
    document count so a risk audit can still say 16 documents were recorded.

    Returns None when the table has never been populated, and [] when it has
    been populated but holds nothing for this tail. The caller needs that
    distinction: [] is "looked, found nothing in the window", None is "never
    looked", and only the first is evidence of anything.

    Note that neither answer clears title. DOCINDEX is a ~180-day rolling
    window, so a lien recorded years ago and never released is absent from it
    entirely. GAP_TAIL_LIENS therefore stays raised regardless — see
    missing_input_keys.

    Args:
        tail_number: N-number, with or without the leading N.
        db_session_factory: Callable returning a session; defaults to
            SessionLocal.

    Returns:
        Records shaped for `build_tail_data(tail_lien_records=…)`, or None.
    """
    if not tail_number:
        return None

    normalized = str(tail_number).strip().upper()
    if normalized and not normalized.startswith("N"):
        normalized = f"N{normalized}"

    session = None
    try:
        if db_session_factory is None:
            from src.common.config import SessionLocal
            db_session_factory = SessionLocal

        from sqlalchemy import text

        session = db_session_factory()

        # An empty table means the ingest has never run; that is "unknown", not
        # "no liens", and must not be reported as a clean result.
        populated = session.execute(
            text("SELECT EXISTS (SELECT 1 FROM gtj.tail_liens)")
        ).scalar()
        if not populated:
            return None

        rows = session.execute(
            text("""
                SELECT doc_type, doc_date, party, COUNT(*) AS documents
                FROM gtj.tail_liens
                WHERE tail_number = :tail
                  AND superseded_by_release = false
                  -- The table also stores REL/REP rows, so that a release can
                  -- be matched against a lien recorded in a different 180-day
                  -- window. A release is not an encumbrance and must never be
                  -- charged as one.
                  AND doc_type IN ('S/A', 'CSC')
                GROUP BY doc_type, doc_date, party
                ORDER BY doc_date DESC NULLS LAST
            """),
            {"tail": normalized},
        ).mappings().all()

        # Who filed matters: a bank recording a loan is routine, while a
        # maintenance shop or fuel supplier files with the Registry only when
        # unpaid. This now MOVES A NUMBER as well as annotating: `party` and
        # `doc_type` are carried through so build_tail_data can assign a §2
        # severity tier, instead of every encumbrance being charged alike.
        from src.common.lien_classification import classify_party, UNKNOWN

        out = []
        for row in rows:
            kind = classify_party(row["party"])
            reference = f"DOCINDEX {row['doc_type']} {normalized}"
            if row["party"]:
                reference += f" {row['party']}"
            if row["documents"] > 1:
                reference += f" ({row['documents']} documents)"
            if kind != UNKNOWN:
                reference += f" [{kind.lower()}]"
            out.append({
                "date": row["doc_date"].isoformat() if row["doc_date"] else None,
                "reference": reference,
                # Required by lien_tier. DOCINDEX publishes no claim amount, so
                # claim_amount is absent and the tier falls to party/doc_type.
                "party": row["party"],
                "doc_type": row["doc_type"],
            })
        return out
    except Exception as exc:  # pragma: no cover - defensive
        # A missing table or an unreachable database must narrow the score,
        # never fail it.
        logger.warning("Tail lien lookup failed for %s: %s", tail_number, exc)
        return None
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def watchdog_to_legal_events(records: List[Dict[str, Any]]) -> List[RiskEvent]:
    """
    Map micro-LLM watchdog/OACP extractions onto §6.3.

    Expects the extraction contract from §7 Pipeline 7:
    `{"operator_name", "violation_type", "date"}`. A `violation_type` outside
    the taxonomy is dropped and reported, never guessed — §6.3 requires strict
    enumeration so extraction failures stay visible.

    Args:
        records: Extracted violation records.

    Returns:
        RiskEvents for records whose violation_type is in the taxonomy.
    """
    events: List[RiskEvent] = []
    for record in records or []:
        event = eli_event(
            record.get("violation_type", ""),
            event_date=record.get("date"),
            source=str(record.get("source") or "WATCHDOG"),
            reference=str(record.get("reference") or ""),
        )
        if event is not None:
            events.append(event)
    return events


# ── Assembly ─────────────────────────────────────────────────────────────────

def build_operator_data(
    *,
    operator_name: str,
    certificate_designator: Optional[str] = None,
    certificate_age_years: float = 0.0,
    certificate_age_is_estimated: bool = False,
    fleet_size: Optional[int] = None,
    fleet_events: Optional[List[Dict[str, Any]]] = None,
    ucc_filings: Optional[List[Dict[str, Any]]] = None,
    watchdog_records: Optional[List[Dict[str, Any]]] = None,
    latent_risk_events: Optional[List[Dict[str, Any]]] = None,
    dot_orders: Optional[List[Any]] = None,
    include_dot_orders: bool = True,
    lookup_fleet_size: bool = True,
    tails_added_12m: Optional[int] = None,
    tails_removed_12m: Optional[int] = None,
    lookup_churn: bool = True,
    safety_sources_queried: bool = True,
) -> OperatorData:
    """
    Assemble `OperatorData` from whatever the pipelines produced.

    `certificate_designator` falls back to the operator name when the Part 135
    certificate ID has not been resolved. That is a known gap, not a design
    choice: §8 requires anchoring to the immutable 4-character designator, and
    name-anchored data is exactly what the DBA shell game defeats.

    Args:
        operator_name: Operator trade name.
        certificate_designator: 4-char FAA certificate ID, when known.
        certificate_age_years: Agecert. See caveat in module docstring.
        fleet_size: Vf — active tails.
        fleet_events: Mixed legacy event dicts.
        ucc_filings: Legacy UCC filing dicts.
        watchdog_records: Micro-LLM extractions (§6.3 taxonomy).
        latent_risk_events: ASN wikibase events.
        dot_orders: Pre-fetched DOTEnforcementOrder rows. When omitted and
            `include_dot_orders` is true, they are looked up by normalized
            operator name.
        include_dot_orders: Set False to skip the DOT lookup entirely — useful
            in tests, or wherever a database is not available.
        tails_added_12m / tails_removed_12m: D085 churn. Leave as None to look
            it up from gtj.fleet_snapshots; pass explicit values (including 0)
            to skip the lookup.
        lookup_churn: Set False to skip the churn lookup entirely — useful in
            tests, or wherever a database is not available.
        safety_sources_queried: PASS FALSE WHEN THE NTSB QUERY FAILED.
            Defaults True so existing callers are unaffected, but a caller
            that swallowed an NTSB exception MUST pass False — otherwise the
            operator reads "queried, nothing found" and earns a clean safety
            flag on evidence that never arrived. During the 2026-11-20 CAROL
            outage that produced Pinnacle scores for operators with fatal
            accidents on record. `fleet_events=[]` is NOT enough to infer
            this: an operator with genuinely no accidents looks identical.

    Returns:
        OperatorData ready for the v5.0 calculator.
    """
    # Vf — count active tails when the caller did not supply a figure. Passing
    # an explicit fleet_size (including 0) skips the lookup.
    if fleet_size is None:
        fleet_size = fetch_fleet_size(operator_name) if lookup_fleet_size else 0

    accidents, sdrs, enforcement = split_fleet_events(fleet_events or [])

    legal = enforcement
    legal += ucc_filings_to_legal_events(ucc_filings or [])
    legal += watchdog_to_legal_events(watchdog_records or [])

    # Pipeline 8 — DOT OACP. Fetched here rather than at the call sites so
    # every caller gets it without repeating the lookup.
    #
    # The conduct corpus counts as consulted either way: because we fetched it,
    # or because the caller supplied orders it had already fetched. Deriving
    # this from `include_dot_orders` alone reported a caller-supplied docket as
    # unqueried, which then greyed out commercial_integrity on evidence that
    # was right there in the argument list.
    conduct_queried = dot_orders is not None or bool(include_dot_orders)
    if dot_orders is None and include_dot_orders:
        dot_orders = fetch_dot_orders_for_operator(operator_name)
    legal += dot_orders_to_legal_events(dot_orders or [])

    latent = [
        RiskEvent(
            severity=classify_accident_severity(event),
            event_date=_event_date(event),
            event_type=str(event.get("event_type") or "latent"),
            source="ASN",
            reference=_reference(event),
        )
        for event in (latent_risk_events or [])
    ]

    # §8 — did the risk lookups run against the certificate's full name array,
    # or just the one name the caller supplied? True only when this operator is
    # in gtj.certificate_dbas, since that table is what resolution expands
    # through. Checked here rather than inferred from the designator: a
    # designator can arrive from the operators row while the DBA array is
    # absent, and that combination is still a name-anchored search.
    lookups_anchored = False
    if include_dot_orders:  # proxy for "a database is available"
        try:
            from src.common.entity_resolution import resolve_certificate

            lookups_anchored = resolve_certificate(operator_name) is not None
        except Exception as exc:  # pragma: no cover - defensive
            # Unknown coverage must read as "not anchored", never crash a score.
            logger.warning(
                "Could not determine §8 anchoring for %s: %s", operator_name, exc
            )

    # §3 Churn, from D085 snapshot diffs. Looked up only when the caller did not
    # supply figures, so an explicit 0 still means "measured, no movement".
    #
    # baseline_fleet_size is taken from the churn window rather than the current
    # fleet: §3 divides by what the operator had at the start, so using today's
    # count would understate an operator that has shed aircraft.
    churn_baseline: Optional[int] = None
    # Did anyone actually measure churn? True when the caller supplied figures,
    # or when fetch_churn found enough D085 history to compute them. False means
    # no measurement exists — distinct from a measurement of zero, which is what
    # a stable operator looks like and must read as GREEN.
    churn_measured = tails_added_12m is not None or tails_removed_12m is not None
    if lookup_churn and tails_added_12m is None and tails_removed_12m is None:
        churn = fetch_churn(operator_name)
        if churn:
            tails_added_12m = churn["tails_added"]
            tails_removed_12m = churn["tails_removed"]
            churn_baseline = churn["baseline_fleet_size"]
            churn_measured = True

    return OperatorData(
        certificate_designator=certificate_designator or operator_name,
        operator_name=operator_name,
        # Coerced at this boundary because OperatorData declares a float and
        # §3's arithmetic cannot take None: calculate_d_scale does
        # `max(0.0, certificate_age_years)`, which raises TypeError on None
        # rather than degrading.
        #
        # resolve_certificate_age_years returns None when no issuance date is
        # held OR when its lookup fails — a DB timeout looks exactly like an
        # unknown certificate. Both router.py and batch_verify_workflow.py
        # guard with `if observed_age is not None`, but nothing stops a future
        # caller passing it straight through, and a crash mid-rescore is worse
        # than a conservative 0.0. Zero is the honest value here: Cs collapses
        # toward 0 and `certificate_age_years is 0` already fires a documented
        # coverage gap, so an unknown age reads as unknown rather than mature.
        certificate_age_years=(
            0.0 if certificate_age_years is None else float(certificate_age_years)
        ),
        certificate_age_is_estimated=certificate_age_is_estimated,
        lookups_certificate_anchored=lookups_anchored,
        fleet_size=fleet_size,
        # Still coerced to 0 for the arithmetic — §3 needs an int and an
        # unmeasured operator must not be penalised. The difference is that
        # `churn_measured` now carries the "was this observed?" question
        # separately, instead of it being inferred from a zero that cannot
        # distinguish a stable fleet from an unseen one.
        tails_added_12m=tails_added_12m or 0,
        tails_removed_12m=tails_removed_12m or 0,
        churn_measured=churn_measured,
        baseline_fleet_size=churn_baseline,
        fleet_accident_events=accidents,
        fleet_sdr_events=sdrs,
        latent_risk_events=latent,
        legal_events=legal,
        # Whether NTSB/AIDS actually ANSWERED — not whether we tried.
        #
        # This was hardcoded True, on the reasoning that the fetch helpers run
        # unconditionally so the source must have been consulted. That holds
        # only while NTSB is up. Measured during the 2026-11-20 CAROL outage
        # (HTTP 500 on every query, registration and operator name alike):
        # every operator scored during it reported "safety sources queried,
        # nothing found" and earned a clean flag on zero evidence. Triton Air
        # rescored 99.86 Pinnacle while carrying a fatal accident with 7
        # aboard.
        #
        # An unreachable source must read NOT ASSESSED. The caller knows
        # whether its query raised, so it has to tell us — defaulting to True
        # here is what made an outage indistinguishable from a clean record.
        safety_sources_queried=safety_sources_queried,
        conduct_sources_queried=conduct_queried,
    )


def build_tail_data(
    *,
    tail_number: str,
    aircraft_age_years: float = 0.0,
    ownership_classification: str = "exclusive",
    same_type_fleet_count: int = 1,
    certificate_tenure_months: float = 999.0,
    tail_events: Optional[List[Dict[str, Any]]] = None,
    tail_lien_records: Optional[List[Dict[str, Any]]] = None,
    lookup_liens: bool = True,
    ownership_observed: bool = False,
) -> TailData:
    """
    Assemble `TailData` for one airframe.

    `tail_events` must contain only events for THIS registration number. Do not
    pass the fleet-wide list: `Iht` carries a 5x multiplier (§5.3), so charging
    every fleet incident against every airframe inflates the tail penalty
    enormously. The v3 code made exactly that mistake.

    OPERATOR-LEVEL SCORING: pass `tail_number=""` and nothing else. The result
    is a *neutral* tail — every modifier 1.0 — so `Hts` contributes no penalty
    and the score reflects the certificate alone.

    This matters because the defaults are not neutral. An unspecified airframe
    would otherwise be scored as age 0 (Mht 0.9755, new-airframe teething) with
    no sister ships (Rtype 0.92, orphan fleet), producing Hts ≈ 0.90 — a 10%
    penalty for an aircraft that does not exist. Since Hts carries the 0.65
    weight in the composite, that phantom penalty would dominate every
    operator-level score.

    Args:
        tail_number: N-number. Empty string selects neutral operator-level mode.
        aircraft_age_years: Airframe age, for Mht.
        ownership_classification: Key into OWNERSHIP_MODIFIERS.
        same_type_fleet_count: Vtype — sister ships of this make/model.
        certificate_tenure_months: Months on the active D085.
        tail_events: Events for this tail only.
        tail_lien_records: DOCINDEX M/T records against this tail.
        ownership_observed: True when `ownership_classification` came from the
            FAA Registration Master. The parameter defaults to "exclusive",
            which is also the most favourable value, so an unobserved default
            must not be allowed to anchor a clean legal_title finding.

    Returns:
        TailData ready for the v5.0 calculator.
    """
    # Operator-level scoring: no airframe, therefore no airframe risk. Age 3.5
    # is Mht's peak (1.0) and Vtype 5 is the deep-recovery threshold (1.0), so
    # every tail modifier resolves to 1.0 and Hts reduces to Htailhistory,
    # which is 1.0 with no tail events.
    if not tail_number:
        return TailData(
            tail_number="",
            aircraft_age_years=3.5,
            ownership_classification="exclusive",
            same_type_fleet_count=5,
            certificate_tenure_months=999.0,
            tail_accident_events=[],
            tail_sdr_events=[],
            tail_lien_events=[],
        )

    accidents, sdrs, _ = split_fleet_events(tail_events or [])

    # §4.2 Lientail, from gtj.tail_liens. Looked up only when the caller did not
    # supply records, so an explicit [] still means "measured, none found".
    #
    # liens_queried records that the search happened. For an indexed tail an
    # empty result is the finding "no encumbrance on file", which is exactly
    # what a clean title looks like; previously that produced a GREY flag no
    # operator could ever clear.
    liens_queried = tail_lien_records is not None
    if lookup_liens and tail_lien_records is None:
        tail_lien_records = fetch_tail_liens(tail_number)
        liens_queried = True

    # §2 severity tier per filing. DOCINDEX carries no claim amount, so the
    # tier comes from who filed and what kind of document it is — a bank
    # recording a loan is not the same risk as a tax authority recording a levy,
    # and scoring them identically is what made a well-financed operator look
    # worse than a delinquent one.
    liens = [
        RiskEvent(
            severity=0.0,  # the calculator applies the per-tier charge
            event_date=_event_date(record),
            # NOT "mechanic's or tax lien". The FAA index files every security
            # interest as S/A and cannot tell a mechanic's lien from a tax lien
            # from an ordinary aircraft loan — a fact this module's own
            # faa_registry docstring already records. The old label was passed
            # verbatim into the narrative payload, so the report asserted
            # "tax and mechanics liens" over filings that were routine UCC-1
            # style debt financing. Observed on Skyway Aviation Services, whose
            # only two filings are released S/A records.
            event_type=_lien_event_type(record),
            source="DOCINDEX",
            reference=_reference(record),
            # A record carrying no party/doc_type keys at all did not come from
            # DOCINDEX — a caller handed us a bare encumbrance. Tier it material
            # rather than routine: the filing is asserted to exist, and only a
            # DOCINDEX row with an explicitly NULL party is "missing data".
            severity_tier=(
                lien_tier(
                    party=record.get("party"),
                    doc_type=record.get("doc_type"),
                    claim_amount=record.get("claim_amount"),
                    # §2A Proxy 2. Only promotes a NAMED non-financier filing
                    # left unreleased past the window; see lien_classification.
                    doc_date=record.get("doc_date") or record.get("date"),
                )
                if ("party" in record or "doc_type" in record
                    or "claim_amount" in record)
                else 2
            ),
        )
        for record in (tail_lien_records or [])
    ]

    return TailData(
        tail_number=tail_number,
        aircraft_age_years=aircraft_age_years,
        ownership_classification=ownership_classification,
        same_type_fleet_count=same_type_fleet_count,
        certificate_tenure_months=certificate_tenure_months,
        tail_accident_events=accidents,
        tail_sdr_events=sdrs,
        tail_lien_events=liens,
        liens_queried=liens_queried,
        ownership_observed=ownership_observed,
    )


# Stable identifiers for each coverage gap, so callers can branch on them
# without pattern-matching the prose in missing_inputs(). The narrative layer
# uses these to decide whether a category's GREEN is evidenced or merely
# unexamined.
GAP_CERTIFICATE_UNRESOLVED = "certificate_designator_unresolved"
#: Raised when evidence was gathered under a single trade name rather than
#: under every name on the certificate. §8 resolution removes this for any
#: operator present in `gtj.certificate_dbas`; it remains for one absent from
#: the ingested Part 135 roster, where there is no DBA array to expand.
#: Distinct from GAP_CERTIFICATE_UNRESOLVED: an operator can have a perfectly
#: good designator (Red Wing has R3WA) and still have every lookup run against
#: its marketing name, which is the failure the specification describes.
GAP_NAME_ANCHORED_LOOKUPS = "lookups_anchored_to_trade_name"
GAP_CERTIFICATE_AGE = "certificate_age_unknown"
GAP_FLEET_SIZE = "fleet_size_unknown"
GAP_CHURN = "churn_not_captured"
GAP_LATENT_RISK = "asn_latent_risk_not_ingested"
GAP_DOT_ORDERS = "dot_orders_unmatched"
GAP_TAIL_TENURE = "tail_tenure_unknown"
GAP_SAME_TYPE_FLEET = "same_type_fleet_unknown"
GAP_TAIL_LIENS = "docindex_liens_not_parsed"
#: The FAA Registration Master ownership classification (Ost) was not observed.
#: Anchors legal_title jointly with GAP_TAIL_LIENS: either one intact is enough
#: to assess the category (§1B).
GAP_OWNERSHIP = "ownership_classification_unknown"
#: NTSB/AIDS was never queried. The anchor for flight_safety (§1D) — with this
#: intact, zero accidents means a clean history, and un-ingested ASN latent risk
#: is explicitly not allowed to hold the category GREY.
GAP_SAFETY_SOURCES = "ntsb_aids_not_queried"


def missing_input_keys(operator: OperatorData, tail: TailData) -> List[str]:
    """
    The same findings as `missing_inputs`, as stable keys rather than prose.

    Prose is for humans and changes freely; these identifiers are what code
    should branch on.

    Returns:
        GAP_* identifiers for every input left at its neutral default.
    """
    keys: List[str] = []
    if operator.certificate_designator == operator.operator_name:
        keys.append(GAP_CERTIFICATE_UNRESOLVED)
    # §8 entity resolution now expands an operator into every name on its
    # certificate before querying NTSB, FAA enforcement and DOT, so this is no
    # longer unconditional. It still fires for an operator missing from the
    # ingested Part 135 roster: there, resolution finds no DBA array and falls
    # back to the single supplied name, which is the failure §8 describes.
    if not operator.lookups_certificate_anchored:
        keys.append(GAP_NAME_ANCHORED_LOOKUPS)
    # Fires for a missing age *or* an estimated one. A fallback of 10.0 is not
    # an observation, and treating it as one let Cs look fully evidenced on
    # operators whose certificate date nobody knows.
    if not operator.certificate_age_years or operator.certificate_age_is_estimated:
        keys.append(GAP_CERTIFICATE_AGE)
    if not operator.fleet_size:
        keys.append(GAP_FLEET_SIZE)
    # Measured-zero is a FINDING, not a gap.
    #
    # This previously tested `not tails_added and not tails_removed`, which is
    # true both for an operator whose fleet has been perfectly stable all year
    # and for one with no D085 history at all. Those are opposite facts, and
    # conflating them turned the best-behaved operators GREY. The question is
    # whether anyone measured, which is what `churn_measured` records.
    if not operator.churn_measured:
        keys.append(GAP_CHURN)
    # ASN is not ingested, so this is genuinely never observed. It is retained
    # as a disclosure but is SUPPLEMENTARY (see _CATEGORY_ANCHORS in
    # narrative_v5) — it cannot by itself hold flight_safety GREY when NTSB and
    # AIDS have both been queried.
    if not operator.latent_risk_events:
        keys.append(GAP_LATENT_RISK)
    # Fires only when the DOT/watchdog corpus was never consulted. Finding no
    # enforcement order against an operator that WAS searched is affirmative
    # evidence of clean conduct — the outcome a reputable operator earns — and
    # reporting it as a coverage gap inverted its meaning.
    if not operator.conduct_sources_queried:
        keys.append(GAP_DOT_ORDERS)
    if tail.certificate_tenure_months >= 999.0:
        keys.append(GAP_TAIL_TENURE)
    # A single-aircraft fleet is an observed fact, not missing data, whenever
    # the fleet was actually counted. Only an uncounted fleet is unknown.
    if tail.same_type_fleet_count <= 1 and not operator.fleet_size:
        keys.append(GAP_SAME_TYPE_FLEET)
    # No longer unconditional.
    #
    # DOCINDEX is a ~180-day rolling suspense index, so a lien filed years ago
    # and never released is absent from it; that residual limit is real and is
    # disclosed to the narrative as a scope note. But raising this gap even on
    # tails that WERE searched meant legal_title could never be GREEN for
    # anybody, no matter how clean the title — which made the flag carry no
    # information at all. DOCINDEX writes a row only when an encumbrance is
    # filed, so for a searched tail zero rows is the finding "nothing on file".
    if not tail.liens_queried:
        keys.append(GAP_TAIL_LIENS)
    # Ost anchors legal_title alongside the lien lookup. The dataclass default
    # is "exclusive" — the most favourable value — so an unobserved default must
    # not be mistaken for an observed one. Operator-level scoring (no tail) has
    # no ownership question to answer, so the gap does not apply there.
    if tail.tail_number and not tail.ownership_observed:
        keys.append(GAP_OWNERSHIP)
    if not operator.safety_sources_queried:
        keys.append(GAP_SAFETY_SOURCES)
    return keys


def missing_inputs(operator: OperatorData, tail: TailData) -> List[str]:
    """
    Report which v5.0 inputs were left at their neutral default.

    Every entry means a real risk signal the score cannot currently see. Callers
    should log this alongside the score so a high number is never mistaken for a
    fully-evidenced one.

    See `missing_input_keys` for the same findings in a form code can branch on.

    Returns:
        Human-readable descriptions of defaulted inputs.
    """
    gaps: List[str] = []

    if operator.certificate_designator == operator.operator_name:
        gaps.append(
            "certificate_designator unresolved (anchored to trade name; §8 requires "
            "the immutable 4-char FAA ID to defeat DBA rebranding)"
        )
    # Conditional, matching missing_input_keys. This was appended
    # unconditionally, so an operator whose lookups WERE expanded across every
    # name on its certificate was still reported as searched by trade name —
    # and the narrative repeated that caveat against a finding it did not apply
    # to. §8 resolution either ran or it did not; say which.
    if not operator.lookups_certificate_anchored:
        gaps.append(
            "evidence gathered by trade name, not certificate designator (§8): an "
            "operator that has rebranded will not match its own history"
        )
    if not operator.certificate_age_years:
        gaps.append("certificate_age_years is 0 (Agecert unknown; Cs will be near 0)")
    elif operator.certificate_age_is_estimated:
        # The figure is deliberately NOT quoted here. This prose is passed to
        # the narrative model as `data_coverage_gaps`, and an estimated age
        # printed anywhere in the payload is quotable — which is exactly how
        # "the certificate has been active for 10.0 years" reached a client
        # report. §9.1 grounding means the model cannot cite what it never saw.
        gaps.append(
            "certificate age is an estimate, not an observed issuance date — "
            "§3 wants years since the certificate was issued, and no ingested "
            "source carries that date (the figure itself is withheld rather "
            "than published, so it cannot be quoted as fact)"
        )
    if not operator.fleet_size:
        gaps.append("fleet_size is 0 (Vf unknown; no exposure normalization)")
    # Keyed to whether the measurement exists, not to whether it came back
    # zero. Zero movement on a measured window is stable retention — a finding
    # worth commending, not a gap.
    if not operator.churn_measured:
        gaps.append(
            "D085 churn not measured — fewer than two fleet snapshots far "
            "enough apart to compute 12-month turnover, so fleet volatility is "
            "neither confirmed nor ruled out (Churneffective = 0)"
        )
    # The PRIMARY safety source. Listed first among the safety gaps because it
    # is the one that changes a verdict: without NTSB there is no accident
    # evidence at all, and an empty result must not read as a clean record.
    if not operator.safety_sources_queried:
        gaps.append(
            "NTSB/AIDS accident databases could not be queried — no accident "
            "evidence was obtained, so flight safety is NOT ASSESSED rather "
            "than clean (Orfbase and Iht are 0 by default, not by observation)"
        )
    if not operator.latent_risk_events:
        gaps.append("ASN latent risk not ingested (Lrisk = 0)")
    # Only when the corpus was never searched. A search that matched nothing is
    # a clean regulatory record, reported in verified_clean_searches instead.
    if not operator.conduct_sources_queried:
        gaps.append(
            "DOT OACP enforcement orders not queried — the operator entity "
            "could not be matched against the consumer-protection docket"
        )
    if tail.certificate_tenure_months >= 999.0:
        gaps.append("tail D085 tenure unknown (Ttenure assumed seasoned)")
    if tail.same_type_fleet_count <= 1 and not operator.fleet_size:
        gaps.append("same-type fleet depth unknown (Vtype treated as orphan)")
    # DOCINDEX is parsed and backfilled to ~2.2 years, but it remains a rolling
    # window: a lien filed before our earliest capture and never released is
    # invisible. That residual limit is worth stating — as a SCOPE NOTE on a
    # real finding, not as a denial of it.
    #
    # The previous wording ("this is NOT clear title") contradicted the flag it
    # accompanied: it told the narrative a searched, encumbrance-free tail could
    # not be called clean, which is what made legal_title permanently GREY. The
    # search did run, and for an indexed tail no rows means nothing is on file.
    if not tail.liens_queried:
        gaps.append(
            "FAA Document Index not searched for this airframe — lien status "
            "unknown (Lientail = 0 by default, not by observation)"
        )
    elif tail.tail_lien_events:
        gaps.append(
            f"DOCINDEX covers a rolling window only — {len(tail.tail_lien_events)} "
            "active lien(s) found, but filings older than our earliest capture "
            "are invisible (Lientail is a floor, not a total)"
        )
    else:
        gaps.append(
            "DOCINDEX scope note: the search returned no active filings for "
            "this airframe, which is the expected result for clear title. The "
            "index covers a rolling recent window, so a filing predating our "
            "earliest capture and never released would not appear"
        )

    return gaps
