"""
TrustScore Calculator — Algorithm v5.0

Implements "TrustScore Algorithm v5.0 — Algorithmic Architecture & Engineering
Specification" (backend/TrustScore Algorithm v5.0.docx), which is the source of
truth for this module. Section numbers in the docstrings below refer to it.

v5.0 replaces v3's additive penalty model with an Exponential Decay
Multiplicative Health Model. Every risk category yields a health multiplier in
(0, 1]; multipliers compose, so one critical failure drives the composite toward
zero and the score to the 50-point floor rather than being averaged away by
clean categories.

    TrustScore = 50 + 50 * ((0.35 + 0.65 * Hts) * Hsafety * Hconduct * Cs)
    FleetScore = 50 + 50 * (Hos * Cs)        where Hos = Hsafety * Hconduct

Three structural properties follow from the spec (§1.1) and are load-bearing:

  * The Slander Floor. Scores are clamped to [50, 100]. Because every
    multiplier is in (0, 1], the formulas cannot mathematically produce a value
    outside that range — the clamp is defence in depth, not the mechanism.

  * Non-compensatory safety AND conduct gates. Both Hsafety and Hconduct
    multiply the whole composite, so an insolvent, fraudulent or unsafe
    certificate cannot be rescued by a clean airframe. Safety was previously
    a 0.35-weighted additive term, which capped a total safety collapse at
    17.5 points — Hsafety = 0.0 still scored 82.50 (§2b).

  * Certificate anchoring. All inputs must be resolved against the immutable
    4-character FAA certificate designator, never a marketing DBA (§8). This
    module consumes already-resolved data; enforcing it is the ingestion
    pipeline's job.

This module is pure: no I/O, no database, no network. Callers assemble the
dataclasses from the pipelines in §7 and receive a breakdown dict.

v3 (calculator.py) is left untouched and still in service. The two produce
materially different numbers and must not be mixed in a single comparison.
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

# ── Shared constants ─────────────────────────────────────────────────────────

#: Decay constant k = ln(2)/5 — a 5-year half-life on every severity sum (§4.1).
DECAY_K = math.log(2) / 5  # 0.138629...

#: Exponential transform rate for health multipliers: H = e^(-0.025 * risk).
HEALTH_RATE = 0.025

#: The Slander Floor and ceiling (§1.1).
SCORE_FLOOR = 50.0
SCORE_CEILING = 100.0

#: Composite weights for TrustScore (§2). Tail risk dominates: the client is
#: booking a specific airframe, not the certificate in the abstract.
W_SAFETY = 0.35
W_TAIL = 0.65


# ── §6 Standardized Severity Schedule ────────────────────────────────────────

class Severity:
    """
    Standardized severity points (§6).

    Values are fixed by the specification. Pipelines classify raw events into
    these buckets; the calculator never invents a severity of its own.
    """

    # §6.1 Physical safety — Orfbase, Iht, Lrisk
    FATAL_ACCIDENT = 50.0          # fatal accident, total hull loss
    SUBSTANTIAL_DAMAGE = 25.0      # non-fatal accident, substantial structural damage
    SERIOUS_INCIDENT = 15.0        # runway incursion/excursion, gear-up landing
    MAJOR_INCIDENT = 10.0          # severe turbulence injury, depressurization
    MINOR_LATENT = 5.0             # blown tire, bird strike with precautionary return

    # §6.2 Maintenance & service difficulty — Sdrpenalty, Sdrfleet
    SDR_IFSD = 20.0                # in-flight shutdown, uncontained engine failure
    SDR_ABORTED_TAKEOFF = 15.0     # aborted takeoff, flight control malfunction, emergency descent
    SDR_CABIN_SMOKE = 10.0         # in-flight cabin smoke or toxic fumes
    SDR_UNSCHEDULED_LANDING = 5.0  # divert on secondary subsystem failure

    # §6.3 Commercial & legal — ELI taxonomy
    ELI_CRITICAL = 35.0            # fraud, funds withheld, illegal charter/retaliation
    ELI_MAJOR = 25.0               # vendor default/labor strike, DOT consent order
    ELI_ENCUMBRANCE = 20.0         # active mechanic's/tax lien, systemic dispatch failure
    ELI_DECEPTIVE = 15.0           # unauthorized DBA, deceptive marketing


#: §6.3 ELI taxonomy. The extraction pipeline must emit one of these exact
#: enum strings; unstructured text must never reach the calculator.
ELI_TAXONOMY: Dict[str, float] = {
    # 35 — Critical Commercial Violation
    "FRAUD_OR_PONZI_SCHEME": Severity.ELI_CRITICAL,
    "BREACH_OF_CONTRACT_FUNDS_WITHHELD": Severity.ELI_CRITICAL,
    "ILLEGAL_CHARTER_OR_SAFETY_RETALIATION": Severity.ELI_CRITICAL,
    # 25 — Major Operational Enforcement
    "VENDOR_DEFAULT_OR_LABOR_STRIKE": Severity.ELI_MAJOR,
    "DOT_OACP_CONSENT_ORDER": Severity.ELI_MAJOR,
    # 20 — Asset Encumbrance & Systemic Dispatch Failure
    # Retained: stored events and any caller written against the old name keep
    # scoring. New events use ACTIVE_ENCUMBRANCE — see the note there.
    "ACTIVE_MECHANICS_OR_TAX_LIEN": Severity.ELI_ENCUMBRANCE,
    #: What the sources actually support.
    #:
    #: The FAA document index files every security interest as `S/A`
    #: ("Security Conveyance/Lien") and does NOT distinguish a mechanic's lien
    #: from a tax lien from an ordinary aircraft loan. Labelling every filing
    #: ACTIVE_MECHANICS_OR_TAX_LIEN therefore asserted a fact the data cannot
    #: support, and because the label is passed verbatim into the narrative
    #: payload, the generated report repeated it — describing routine bank
    #: financing as "tax and mechanics liens".
    #:
    #: The severity is unchanged: an active encumbrance scores the same either
    #: way. Only the claim about its NATURE is withdrawn.
    "ACTIVE_ENCUMBRANCE": Severity.ELI_ENCUMBRANCE,
    "SYSTEMIC_DISPATCH_DROPS_OR_FLEET_GROUNDING": Severity.ELI_ENCUMBRANCE,
    # 15 — Deceptive Trade Practices
    "UNAUTHORIZED_DBA_OR_DECEPTIVE_MARKETING": Severity.ELI_DECEPTIVE,
}

#: §5.2 Ownership modifiers (Ost).
OWNERSHIP_MODIFIERS: Dict[str, float] = {
    "exclusive": 1.00,       # certificate-owned or verified holding entity
    "holding_entity": 1.00,
    "fractional": 0.95,      # fractional ownership program
    "leased": 0.90,          # leased or third-party managed
    "managed": 0.90,
    # ── Registry-observed bands, from MASTER.txt ──────────────────────────
    # The five above are caller-asserted. These are derived from what the FAA
    # register actually says, so an unobserved default can no longer read as
    # verified exclusive ownership.
    #: Single-purpose LLC or institutional owner trust. The operator flies it
    #: but does not hold title, so the owner can pull the aircraft, veto a
    #: trip, or refuse to fund a weekend AOG part.
    "single_purpose_entity": 0.88,
    #: TYPE REGISTRANT 4 or 9 — co-owned. Shared control, and any co-owner can
    #: object to a charter.
    "co_owned": 0.78,
    #: STATUS CODE other than 'V': temporary certificate, sale reported, or a
    #: registration near expiry. Title itself is in question, which is a
    #: dispatch risk before it is a safety one.
    "registration_at_risk": 0.65,
}

#: §2.1 Score tiers, as (inclusive lower bound, name), highest first.
SCORE_TIERS = (
    (90.0, "Pinnacle"),    # 90-100: exceptional operational and commercial stability
    (80.0, "Premier"),     # 80-89:  reliable, high-performing
    (70.0, "Benchmark"),   # 70-79:  cautionary; requires contractual protection
    (0.0, "Standard"),     # 50-69:  elevated risk; booking not recommended
)

#: §4.1 Lrisk is clamped before the exponential transform.
LRISK_CAP = 15.0
#: §5.3 Sdrpenalty is clamped per tail.
SDR_TAIL_CAP = 30.0
#: §5.3 Points per active tail-specific lien. Retained as the Tier 2 rate and
#: as the fallback for an untiered lien event, so behaviour is unchanged for any
#: caller that has not adopted tiering.
LIEN_TAIL_POINTS = 25.0

#: §2A Points per active lien, by severity tier.
#:
#: Row count is a poor risk proxy: a large operator accrues routine bank
#: financings and small vendor filings, while a distressed one may carry a
#: single six-figure engine claim. Flat scoring ranks the first worse because it
#: has more rows. These rates break that inversion.
#:
#: Tier 1 is deliberately small — a recorded bank loan or lease is what a
#: financed aircraft looks like, not a defect — and is additionally log-damped
#: and capped below, so volume alone cannot accumulate into a verdict.
LIEN_TIER_POINTS = {
    1: 3.0,    # routine financing / administrative
    2: 25.0,   # material mechanics', MRO or fuel claim
    3: 60.0,   # crippling: tax levy, judgment, engine-programme default
}

#: §2A Ceiling on the TOTAL Tier 1 contribution, before decay.
#:
#: "capped at a maximum total penalty of 0.08 (8 points) regardless of how many
#: minor liens exist" — expressed here in the calculator's point space, where
#: Htailhistory = e^(-0.025 * risk). 8 points costs ~18% of Htailhistory, which
#: is a real but survivable dent, and no number of Tier 1 filings can exceed it.
LIEN_TIER1_CAP = 8.0

#: §2A Logarithmic dampening coefficient for Tier 1 volume.
#:
#: penalty = LIEN_TIER1_LOG_COEFF * ln(1 + n) * LIEN_TIER_POINTS[1], capped.
#: ln keeps the first filing meaningful while flattening the tenth: a fleet with
#: twenty financed aircraft is not twenty times riskier than one with a single
#: loan.
LIEN_TIER1_LOG_COEFF = 1.0
#: Catastrophic-event circuit breaker (§4.1a).
#:
#: A fatal crash or hull loss is not a quantity to be averaged — it is a
#: disqualifying fact, and the ordinary arithmetic cannot express that.
#:
#: Three mechanisms in the formula each dilute a catastrophe, and they compound:
#:
#:   * exposure normalization divides by MAX(1, SQRT(Vf)), so a 36-aircraft
#:     operator carries a fatal accident at 1/6th weight;
#:   * Dscale damps a large, long-established operator further;
#:   * five-year exponential decay erodes it from the day it happens.
#:
#: A 50-point FATAL_ACCIDENT against a mid-size fleet therefore lands as a
#: single-digit Sro and leaves Hsafety near 0.9 — a Premier score weeks after a
#: hull loss with fatalities. Normalizing for exposure is right for routine
#: incident rates and wrong for a catastrophe: a broker booking a trip does not
#: care that the operator has other aircraft that did not crash.
#:
#: So a qualifying event bypasses the arithmetic entirely: Hsafety is forced to
#: 0.0, the composite falls to the SCORE_FLOOR of 50, and the flag layer forces
#: Primary Flight Safety to RED.
#:
#: 36 months, not the 5-year decay half-life. Long enough to cover an NTSB
#: investigation from preliminary to final report, short enough that an
#: operator is not defined forever by one event.
CATASTROPHIC_LOOKBACK_MONTHS = 36

#: Aircraft-damage strings that constitute a hull loss. Matched case-insensitively
#: as substrings, because sources spell it variously ("DESTROYED", "Destroyed",
#: "SUBSTANTIAL/DESTROYED").
CATASTROPHIC_DAMAGE_TERMS = ("DESTROY", "HULL LOSS", "WRITTEN OFF")

#: Hsafety when a catastrophe occurred on a SISTER SHIP, not on this airframe.
#:
#: Heavy, but deliberately not zero. The distinction the score has to carry:
#:
#:   this aircraft was destroyed        -> hard floor, 50.0, nothing offsets it
#:   a sister ship was destroyed        -> this operator is a serious concern,
#:                                         but it is not the same finding
#:
#: Collapsing both to 50.0 tells a broker nothing about which is which, and
#: 50.0 is the floor for an operator that has killed people on the airframe
#: being quoted — it should not also be the figure for every other tail in
#: the fleet.
#:
#: 0.05 rather than 0.0 keeps the term alive so a SECOND fleet catastrophe
#: still registers, via FLEET_CATASTROPHE_DECAY below.
FLEET_CATASTROPHE_HSAFETY = 0.05

#: Multiplier applied to the whole composite for a fleet-level catastrophe.
#:
#: Hsafety ALONE CANNOT CARRY THIS. It holds only the 0.35 weight, so even
#: Hsafety = 0.0 against a clean airframe (Hts ~0.97) still scores 81.5 —
#: Premier, for an operator that destroyed an aircraft last month. Measured,
#: not estimated: see the test suite.
#:
#: 0.45 puts a single-fatality sister-ship event near the bottom of Standard
#: (~72 becomes ~60) while leaving the floor itself reserved for the aircraft
#: that actually crashed. A broker sees a clear, large penalty and can still
#: tell the two situations apart.
FLEET_CATASTROPHE_COMPOSITE = 0.45

#: Additional multiplier per fleet catastrophe beyond the first.
#:
#: Two fatal crashes on one certificate in 36 months is a different claim from
#: one, and must not read the same. Compounding: 0.45, then 0.45*0.6, and so
#: on, floored so the result cannot go below the hard floor by this route —
#: reaching 50.0 requires a catastrophe on the airframe being quoted.
FLEET_CATASTROPHE_DECAY = 0.6

#: §3 Churn is capped so catastrophic churn cannot zero out Cs entirely.
CHURN_CAP = 0.65
#: §3 Organic fleet growth below this ratio is unpenalized.
ORGANIC_GROWTH_ALLOWANCE = 0.25
#: §3 Weight applied to expansion above the organic allowance.
EXPANSION_WEIGHT = 0.50


# ── Input contracts ──────────────────────────────────────────────────────────

@dataclass
class RiskEvent:
    """
    One decayable scored event.

    The calculator does not classify: `severity` must already be a §6 value,
    assigned by the ingesting pipeline. `event_date` drives time decay; an
    event with no parseable date is treated as undecayed (full weight), which
    is the conservative choice for a risk score.
    """

    severity: float
    event_date: Optional[Any] = None       # datetime | ISO string | None
    event_type: str = ""                   # free-text label, for the breakdown only
    source: str = ""                       # NTSB | AIDS | SDRS | ASN | DOCINDEX | OACP | WATCHDOG
    reference: str = ""                    # case/docket/control number, for audit
    #: §2 lien severity tier (1 nuisance / 2 material / 3 crippling), from
    #: `common.lien_classification.lien_tier`. Only meaningful on lien events;
    #: None elsewhere. Carried on the event so the tier assigned at ingestion
    #: survives into both the penalty arithmetic and the flag.
    severity_tier: Optional[int] = None

    #: Which certificate held the airframe when this happened —
    #: CURRENT_OPERATOR_VERIFIED, CURRENT_OPERATOR_ASSUMED or PRIOR_OPERATOR,
    #: from src.trustscore.attribution. Assigned at ingestion, where the NTSB
    #: operator fields are still in scope.
    #:
    #: Carried on the event rather than filtered at the source because the two
    #: scores legitimately disagree about it: a PRIOR_OPERATOR event is
    #: excluded from the certificate score but KEPT on the hull, since
    #: structural damage belongs to the airframe whoever was flying it. The
    #: narrative then needs the status to exonerate the current operator in
    #: the same paragraph that documents the damage.
    #:
    #: Empty string means not classified — events from sources with no
    #: operator fields at all (SDRS, DOCINDEX liens, FAA enforcement).
    attribution_status: str = ""
    attribution_basis: str = ""

    #: Which registers recorded this event — ["NTSB"], ["FAA_AIDS"], or both
    #: when Gate 2 merged them. A merged event is scored ONCE (on the NTSB
    #: severity) and must be CITED once, naming both identifiers.
    sources: Optional[List[str]] = None
    #: FAA AIDS case number, for the dual citation.
    aids_case_id: str = ""
    #: Gate 4 tier (0-3) on a net-new AIDS event; None on anything else,
    #: including a merged event, which is scored on NTSB severity instead.
    aids_tier: Optional[int] = None
    #: The FAA's plain-English narrative. Often the only prose available while
    #: an NTSB docket is still preliminary.
    aids_remarks: str = ""

    # ── Catastrophe facts (§4.1a circuit breaker) ────────────────────────────
    #
    # Carried as raw facts rather than folded into `severity`, because the
    # breaker must not be derivable from a severity score that exposure
    # normalization and decay have already diluted. A hull loss with fatalities
    # has to stay recognisable as such no matter what the arithmetic did to it.
    #
    # None means "not reported by the source", which is NOT the same as zero —
    # an open NTSB docket routinely has no injury tally for weeks. Only an
    # explicit 0 means nobody died.
    fatalities: Optional[int] = None
    #: Source-reported damage string, e.g. "DESTROYED", "SUBSTANTIAL".
    aircraft_damage: str = ""
    #: NTSB investigation status, e.g. "OPEN", "PRELIMINARY", "COMPLETED".
    #: An open docket is still a crash; see `is_catastrophic`.
    investigation_status: str = ""


@dataclass
class OperatorData:
    """Certificate-level inputs (§3, §4). Anchored to certificate_designator."""

    certificate_designator: str            # immutable 4-char FAA ID (§8)
    operator_name: str = ""
    certificate_age_years: float = 0.0     # Agecert — since ORIGINAL certificate issuance

    # Whether `certificate_age_years` came from a real date or a default.
    #
    # §3 defines Agecert as years since original certificate issuance. No
    # ingested source carries that date: callers currently supply either
    # `operators.business_started_date` (business registration — a different,
    # usually earlier date) or a hardcoded fallback. Both produce a plausible
    # number, so the score cannot tell them apart without being told.
    #
    # Agecert feeds Cs and the Dscale damping, so an invented value quietly
    # props up every score derived from it. Callers that know the figure is a
    # default must say so; the flag does not change the arithmetic, it makes
    # the uncertainty visible to `missing_input_keys` and the risk audit.
    certificate_age_is_estimated: bool = False

    # Whether the risk lookups were anchored to the certificate (§8) or ran
    # against a single trade name.
    #
    # §8 requires an event filed under *any* historical identity of a
    # certificate to attach to that certificate. `common.entity_resolution`
    # does this by expanding one name into every name recorded against the
    # designator in `gtj.certificate_dbas`, then matching all of them.
    #
    # True means that expansion ran and the sources were searched under the
    # certificate's full name array. False means the operator is not on the
    # ingested Part 135 roster, so only the supplied name was searched and a
    # clean result may simply mean the history is filed elsewhere. Like
    # `certificate_age_is_estimated`, this changes no arithmetic — it tells
    # `missing_input_keys` whether a clean finding is evidenced or unexamined.
    lookups_certificate_anchored: bool = False
    fleet_size: int = 0                    # Vf — active tails on OpSpecs D085

    # §3 Churn, from trailing 12-month D085 snapshot diffs
    tails_added_12m: int = 0
    tails_removed_12m: int = 0
    baseline_fleet_size: Optional[int] = None   # BaselineVf; defaults to fleet_size

    # ── Source observability ─────────────────────────────────────────────────
    #
    # Whether a source was CONSULTED, which is a different question from what it
    # returned. Both of these default False, i.e. "not consulted", so a caller
    # that does not set them gets the cautious reading.
    #
    # These exist because the flag layer previously inferred coverage from
    # emptiness, and the two are not the same thing. `tails_added_12m == 0` is
    # the *good* outcome for a stable operator, but it is also what an operator
    # with no D085 history looks like — and treating the first as the second
    # turned every well-run, stable fleet GREY. Likewise a DOT query that
    # returns nothing is affirmative evidence of a clean regulatory record,
    # not a coverage hole.
    #
    # The rule throughout: emptiness is evidence when the source was queried,
    # and absence of evidence only when it was not.
    churn_measured: bool = False
    #: True once the operator's name has actually been run against DOT OACP and
    #: the watchdog corpora. Zero returned events then means a clean record.
    conduct_sources_queried: bool = False
    #: True once NTSB/AIDS has been queried for the certificate. Zero accidents
    #: then means no accident history, not an unexamined one.
    safety_sources_queried: bool = False

    # §4.1 Safety
    fleet_accident_events: List[RiskEvent] = field(default_factory=list)  # NTSB + AIDS
    fleet_sdr_events: List[RiskEvent] = field(default_factory=list)       # SDRS, all tails
    latent_risk_events: List[RiskEvent] = field(default_factory=list)     # ASN wikibase

    # §4.2 Conduct — ELI only in the v5.0 build
    legal_events: List[RiskEvent] = field(default_factory=list)           # DOCINDEX + OACP + watchdogs

    # §4.2 Deferred first-party telemetry (Source 9). Hardcoded to 0 in v5.0;
    # exposed as fields so future ingestion needs no structural refactor.
    bes_penalty: float = 0.0
    ffr: float = 0.0


@dataclass
class TailData:
    """Airframe-level inputs (§5)."""

    tail_number: str
    aircraft_age_years: float = 0.0
    ownership_classification: str = "exclusive"   # key into OWNERSHIP_MODIFIERS
    same_type_fleet_count: int = 1                # Vtype — sister ships of this make/model
    certificate_tenure_months: float = 999.0      # months on active D085

    tail_accident_events: List[RiskEvent] = field(default_factory=list)  # NTSB/AIDS, this N-number
    tail_sdr_events: List[RiskEvent] = field(default_factory=list)       # SDRS, this N-number
    tail_lien_events: List[RiskEvent] = field(default_factory=list)      # DOCINDEX M/T, this N-number

    # ── Source observability ─────────────────────────────────────────────────
    #
    # True once gtj.tail_liens has been queried for this N-number. DOCINDEX
    # writes a row only when an encumbrance is filed, so for an indexed tail
    # zero rows means zero active liens — a finding, not a gap. This flag is
    # what separates "searched, nothing filed" from "never searched".
    #
    # Note this is a weaker claim than permanent title clearance: DOCINDEX is a
    # rolling suspense index, so a lien filed years ago and never released is
    # not in it. That residual limit is disclosed to the narrative as a scope
    # note rather than by withholding the flag, because refusing to ever call a
    # clean tail clean is the bug this replaces.
    liens_queried: bool = False
    #: True when `ownership_classification` came from the FAA Registration
    #: Master rather than the dataclass default. Ost anchors legal_title, so a
    #: defaulted "exclusive" must not be mistaken for an observed one.
    ownership_observed: bool = False


# ── Helpers ──────────────────────────────────────────────────────────────────

def _parse_date(value: Any) -> Optional[datetime]:
    """
    Coerce a date into an aware UTC datetime.

    Accepts a datetime or an ISO-8601 string. Naive datetimes are assumed UTC.
    Unparseable values yield None, which callers treat as "no decay".
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y", "%Y%m%d", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def decayed_sum(events: List[RiskEvent], now: Optional[datetime] = None) -> float:
    """
    Sum severities under exponential decay: SUM(Severity * e^(-k * delta_t)).

    delta_t is elapsed years. Events with no usable date contribute their full
    severity — undated risk is not discounted. Future-dated events are clamped
    to delta_t = 0 so a bad timestamp cannot inflate a score above its
    undecayed value.
    """
    if not events:
        return 0.0
    current = now or datetime.now(timezone.utc)
    total = 0.0
    for event in events:
        when = _parse_date(event.event_date)
        if when is None:
            total += event.severity
            continue
        delta_years = max(0.0, (current - when).days / 365.25)
        total += event.severity * math.exp(-DECAY_K * delta_years)
    return total


def _health(risk: float) -> float:
    """Transform a non-negative risk sum into a health multiplier in (0, 1]."""
    return math.exp(-HEALTH_RATE * max(0.0, risk))


def get_score_tier(score: float) -> str:
    """Return the §2.1 tier name for a score."""
    for threshold, name in SCORE_TIERS:
        if score >= threshold:
            return name
    return "Standard"


# ── §3 Confidence Score ──────────────────────────────────────────────────────

def calculate_churn_effective(data: OperatorData) -> float:
    """
    Churneffective — asymmetric fleet-volatility penalty (§3).

        Churneffective = MIN(0.65, removed/baseline
                                   + 0.50 * MAX(0, added/baseline - 0.25))

    Contraction is weighted 1.0x: tails leaving a certificate signal owner
    defections. Expansion is free up to 25% a year, then weighted 0.50x — rapid
    onboarding strains conformity and maintenance bridging without being
    inherently adverse.
    """
    baseline = data.baseline_fleet_size if data.baseline_fleet_size is not None else data.fleet_size
    if not baseline or baseline <= 0:
        return 0.0

    contraction = data.tails_removed_12m / baseline
    expansion = data.tails_added_12m / baseline
    excess_expansion = max(0.0, expansion - ORGANIC_GROWTH_ALLOWANCE)
    return min(CHURN_CAP, contraction + EXPANSION_WEIGHT * excess_expansion)


#: Confidence multiplier applied when the PRIMARY safety source was
#: unreachable (§3a).
#:
#: Cs is the term that expresses "how much do we trust this score", so an
#: unqueryable accident database belongs here — not in Hsafety, which must
#: keep meaning "what the evidence says".
#:
#: WHY THIS IS NEEDED ON TOP OF THE GREY FLAG. During the 2026-11-20 CAROL
#: outage, marking flight_safety GREY was not sufficient: the SCORE stayed at
#: 99.86 Pinnacle because an empty accident list is arithmetically identical
#: to a clean one. A broker reading "Pinnacle" is not rescued by a grey flag
#: further down the report. The number itself has to move.
#:
#: 0.70 is calibrated to drop a would-be Pinnacle into Benchmark — visibly
#: not top-tier, without implying an adverse finding that was never made.
#: NTSB is the single most important safety input; losing it should cost
#: roughly a tier.
SAFETY_BLIND_CONFIDENCE = 0.70


def calculate_confidence_score(data: OperatorData) -> float:
    """
    Cs — macro dampener in [0, 1] (§3).

        Cs = MAX(0, (1 - e^(-0.384 * Agecert)) * (1 - Churneffective))

    Penalizes unseasoned certificates and asymmetric fleet distress. A brand-new
    certificate approaches 0 regardless of a clean record, so no operator can
    score near 100 without tenure.

    §3a: additionally damped when the accident database could not be queried.
    An operator whose safety record we could not read must not be able to
    score as well as one we verified — see SAFETY_BLIND_CONFIDENCE.
    """
    maturity = 1.0 - math.exp(-0.384 * max(0.0, data.certificate_age_years))
    churn = calculate_churn_effective(data)
    confidence = max(0.0, maturity * (1.0 - churn))

    if not data.safety_sources_queried:
        confidence *= SAFETY_BLIND_CONFIDENCE

    return confidence


def confidence_recovery_cap(
    data: OperatorData, now: Optional[datetime] = None
) -> float:
    """
    Ceiling on Cs when safety was previously unreadable and is now readable
    WITH adverse findings (§3a ratchet).

    THE DEFECT THIS CLOSES
    ----------------------
    §3a damping and accident evidence were both multiplied into the same
    composite, so they netted against each other — and the damping dominated
    by an order of magnitude. Measured on Analar Co when operator-matched
    accidents first became visible (b8053e5):

        Hos          0.9997 -> 0.9766   (a fatal accident: -2.3%)
        Cs           0.70   -> 1.00     (damping lifted:   +43%)
        TrustScore   84.99  -> 98.83    (+13.84)

    Surfacing a fatality RAISED the score by nearly 14 points, because
    "we can now read your safety record" outweighed "your safety record
    contains a death" by roughly 19x. Billings Flying Service moved
    84.66 -> 97.99 the same way.

    That is not a calibration error, it is the wrong shape: an operator should
    never profit from the discovery of its own accident. A broker reading
    "Pinnacle, up 14 points" on the day a fatal crash became visible is being
    actively misinformed.

    THE RATCHET
    -----------
    Damping is a penalty for ignorance, not a credit held in escrow. So
    lifting it may restore confidence only up to the point where the newly
    readable evidence is itself neutral. When the record that becomes readable
    is adverse, Cs stays capped at the blind level: the operator keeps the
    uncertainty discount it already had, and the accident is then priced
    through Hsafety on top, where it belongs.

    Returns 1.0 (no cap) when there is nothing adverse to price — a genuinely
    clean record that becomes readable SHOULD recover its confidence in full,
    which is the entire point of querying the source.
    """
    if not data.safety_sources_queried:
        # Still blind. calculate_confidence_score already applied the damping.
        return 1.0

    # Adverse means accident risk the safety term actually prices right now.
    # decayed_sum is the same primitive Hsafety uses, so a decades-old event
    # that has decayed to nothing does not cap confidence forever — it is no
    # longer costing the operator anything in Hsafety either.
    if decayed_sum(data.fleet_accident_events, now) <= 0.0:
        return 1.0

    return SAFETY_BLIND_CONFIDENCE


# ── §4.1 Safety Health ───────────────────────────────────────────────────────

def calculate_d_scale(data: OperatorData) -> float:
    """
    Dscale — logarithmic operator damping (§4.1).

        Dscale = MAX(0.5, 1 - 0.035 * ln(Vf + 1) * ln(Agecert + 1))

    A continuous replacement for step-function fleet-size discounts. Large,
    mature certificates absorb incidents more gracefully, but the discount is
    floored at 50% so scale alone can never erase a safety record.
    """
    fleet_term = math.log(max(0, data.fleet_size) + 1)
    age_term = math.log(max(0.0, data.certificate_age_years) + 1)
    return max(0.5, 1.0 - 0.035 * fleet_term * age_term)


def is_catastrophic(event: RiskEvent, now: Optional[datetime] = None) -> bool:
    """
    Does this event trip the §4.1a circuit breaker?

    True for a fatal accident or hull loss within CATASTROPHIC_LOOKBACK_MONTHS.

    OPEN DOCKETS COUNT. An NTSB investigation stays open for 12-24 months, and
    for the first weeks the injury and damage fields are often empty. Requiring
    populated final codes would mean the breaker could not fire during exactly
    the window a broker is most exposed — the month after a crash, while the
    aircraft type is still flying. So an event is catastrophic when ANY of:

        * fatalities > 0                        — explicit, from any source
        * damage indicates a hull loss          — DESTROYED etc.
        * severity >= FATAL_ACCIDENT            — the ingest already graded it

    Severity is read UNDECAYED here. The breaker asks "did a catastrophe
    happen", which decay must not be able to answer in the negative; recency is
    handled by the lookback window instead.

    An event with no usable date is treated as IN window. A crash we cannot
    date is not thereby old, and the conservative reading is the safe one for a
    safety breaker.
    """
    # Matches decayed_sum's convention (line ~403) so the breaker and the decay
    # arithmetic agree on "now". _parse_date already makes naive values UTC.
    reference = _parse_date(now) or datetime.now(timezone.utc)

    event_date = _parse_date(event.event_date)
    if event_date is not None:
        age_days = (reference - event_date).days
        # A future-dated event is a data error, not a reason to ignore a crash.
        if age_days > CATASTROPHIC_LOOKBACK_MONTHS * 30.44:
            return False

    if event.fatalities is not None and event.fatalities > 0:
        return True

    damage = (event.aircraft_damage or "").upper()
    if any(term in damage for term in CATASTROPHIC_DAMAGE_TERMS):
        return True

    # The ingesting pipeline already classified this as fatal/hull-loss under
    # §6.1, so trust that grading even when the raw fields are absent.
    return bool(event.severity) and event.severity >= Severity.FATAL_ACCIDENT


def catastrophic_events(
    data: OperatorData,
    tail: Optional["TailData"] = None,
    now: Optional[datetime] = None,
) -> List[RiskEvent]:
    """
    Every circuit-breaker event across the certificate and, if given, the tail.

    Used for FLAGGING and narrative disclosure, where both kinds of event
    matter equally — a broker should see a recent fatality on this certificate
    whichever airframe it happened to.

    For SCORING the two are not equivalent. See `tail_catastrophic_events` and
    `fleet_catastrophic_events`, which the composite treats differently.
    """
    events = list(data.fleet_accident_events)
    if tail is not None:
        events += list(tail.tail_accident_events)
    return [event for event in events if is_catastrophic(event, now)]


def tail_catastrophic_events(
    tail: Optional["TailData"],
    now: Optional[datetime] = None,
) -> List[RiskEvent]:
    """
    Circuit-breaker events on THIS airframe.

    These force the hard floor: the specific aircraft being quoted was
    destroyed or killed someone within the lookback window, and no amount of
    good news elsewhere is relevant to that.
    """
    if tail is None:
        return []
    return [
        event for event in tail.tail_accident_events
        if is_catastrophic(event, now)
    ]


def fleet_catastrophic_events(
    data: OperatorData,
    now: Optional[datetime] = None,
) -> List[RiskEvent]:
    """
    Circuit-breaker events on OTHER aircraft on the same certificate.

    Heavily penalised but NOT zeroed — see `FLEET_CATASTROPHE_HSAFETY`.

    A fatal crash on a sister ship is evidence about the operator, not about
    this airframe. The maintenance programme, crew training, dispatch culture
    and safety management system behind both aircraft are the same ones, so it
    must move the score hard. But it is not the same finding as "the aircraft
    you are being quoted crashed", and collapsing the two to an identical 50.0
    would tell a broker nothing about which is which.
    """
    return [
        event for event in data.fleet_accident_events
        if is_catastrophic(event, now)
    ]


def calculate_safety_health(
    data: OperatorData, now: Optional[datetime] = None
) -> Dict[str, float]:
    """
    Hsafety = e^(-0.025 * Sro), where (§4.1)

        Sro = ((Orfbase + Sdrfleet) * Dscale) + Lrisk

    Orfbase and Sdrfleet are each normalized by MAX(1, SQRT(Vf)) so a large
    fleet is not penalized simply for having more airframes to generate events.
    Note the square root: the spec deliberately rejects linear normalization,
    which would let scale dilute incidents away entirely.

    Lrisk is added *after* damping and capped at 15, so sub-regulatory noise
    cannot dominate, and large operators get no discount on it.
    """
    exposure = max(1.0, math.sqrt(max(0, data.fleet_size)))

    orf_base = decayed_sum(data.fleet_accident_events, now) / exposure
    sdr_fleet = decayed_sum(data.fleet_sdr_events, now) / exposure
    l_risk = min(LRISK_CAP, decayed_sum(data.latent_risk_events, now))
    d_scale = calculate_d_scale(data)

    sro = ((orf_base + sdr_fleet) * d_scale) + l_risk

    # §4.1a circuit breaker. Checked AFTER the ordinary terms so the breakdown
    # still shows what the arithmetic produced, and the override is visible as
    # an override rather than silently replacing the numbers.
    #
    # This function sees only operator data, so every catastrophe here is
    # fleet-level by definition — a crash on the airframe being quoted is
    # handled in calculate_trust_score, which has the tail.
    breaker = fleet_catastrophic_events(data, now)
    result = {
        "orf_base": orf_base,
        "sdr_fleet": sdr_fleet,
        "l_risk": l_risk,
        "d_scale": d_scale,
        "sro": sro,
        "h_safety": _health(sro),
        "catastrophic_event_count": len(breaker),
        "circuit_breaker_tripped": bool(breaker),
    }
    if breaker:
        # Exposure normalization and decay are what diluted this; neither is
        # allowed to apply.
        #
        # Not zeroed: a fatality on a sister ship is grave evidence about the
        # operator but is not the finding "this aircraft crashed", and the
        # floor is reserved for the latter. FleetScore — which has no tail and
        # is a judgement about the certificate alone — therefore lands very
        # low without being pinned to 50.
        result["h_safety_before_breaker"] = result["h_safety"]
        # Compounded per event, matching the composite-level penalty, so
        # FleetScore and TrustScore move in the same direction. A flat value
        # here made FleetScore identical for one catastrophe and for three.
        h_safety = FLEET_CATASTROPHE_HSAFETY
        for _ in range(len(breaker) - 1):
            h_safety *= FLEET_CATASTROPHE_DECAY
        result["h_safety"] = h_safety
        result["catastrophic_references"] = [
            event.reference or event.event_type or "unidentified"
            for event in breaker
        ]
    return result


# ── §4.2 Conduct Health ──────────────────────────────────────────────────────

def calculate_conduct_health(
    data: OperatorData, now: Optional[datetime] = None
) -> Dict[str, float]:
    """
    Hconduct = e^(-0.025 * Cro), where Cro = Bespenalty + FFR + ELI (§4.2).

    In the v5.0 build Bespenalty and FFR are 0 (Source 9 deferred), so Cro is
    driven entirely by ELI — mechanic's liens, DOT consent orders, and
    watchdog-documented commercial violations. They remain as fields so future
    first-party telemetry needs no structural change.

    Hconduct gates the entire composite (§1.2): it is non-compensatory, and a
    clean airframe cannot offset a legally encumbered certificate.
    """
    eli = decayed_sum(data.legal_events, now)
    cro = data.bes_penalty + data.ffr + eli
    return {
        "eli": eli,
        "bes_penalty": data.bes_penalty,
        "ffr": data.ffr,
        "cro": cro,
        "h_conduct": _health(cro),
    }


# ── §5 Tail Health ───────────────────────────────────────────────────────────

#: §5.1 Mht plateau — the age band at which an airframe is at its best:
#: past teething faults, not yet accumulating fatigue or parts scarcity.
MHT_PRIME_START = 5.0
MHT_PRIME_END = 10.0

#: Teething penalty below the plateau. Small: a new airframe is low-risk, it
#: just has not finished shaking out early faults.
MHT_NEW_RATE = 0.0008

#: Decline above the plateau, per year. LINEAR, not quadratic — see below.
MHT_OLD_RATE = 0.0115

#: Floor for a very old airframe. 0.55, not the previous 0.20: a maintained
#: 30-year-old business jet on a Part 135 certificate is routine, and a floor
#: that low asserted it was a near-total risk.
MHT_FLOOR = 0.55


def calculate_maintenance_health(age_years: float) -> float:
    """
    Mht — airframe-age curve with a prime-age plateau (§5.1).

        age < 5      MAX(floor, 1 - 0.0008 * (5 - age)^2)   gentle teething
        5 <= age <=10            1.00                        prime
        age > 10     MAX(0.55, 1 - 0.0115 * (age - 10))      linear decline

    WHY THIS REPLACED THE OLD CURVE
    -------------------------------
    The previous form was MAX(0.20, 1 - 0.0020*(age-3.5)^2): a single quadratic
    peaking at 3.5 years and hitting a 0.20 floor at 23.5. Measured against the
    real fleet once MASTER.txt ages were loaded (c93d019), that put 6,284 of
    13,096 tails — 48% — at or near the floor, and because Mht carries the 0.65
    Hts weight it collapsed them wholesale:

        age 20  Mht 0.456  TrustScore 82.30 (Premier)
        age 25  Mht 0.200  TrustScore 74.00 (Benchmark)
        age 45  Mht 0.200  TrustScore 74.00 (Benchmark)

    A spotless 25-year-old airframe scored the same as a 45-year-old one, and
    about the same as one with a recent accident. For business aviation that is
    simply wrong: a well-maintained 1998 Citation is ordinary Part 135 equipment,
    not a near-total risk. Quadratic decay was the root of it — the penalty grew
    with the square of age and exhausted the range before the fleet's median.

    Three changes:
      * the peak became a PLATEAU over 5-10 years, so an airframe is not
        penalised for being 7 instead of 3.5;
      * decline above the plateau is LINEAR, so each additional year costs the
        same rather than compounding;
      * the floor rose 0.20 -> 0.55, reached at ~49 years instead of 23.5.

    Resulting shape: 0.98 at age 0, 1.00 at 5-10, 0.94 at 15, 0.89 at 20,
    0.77 at 30, 0.60 at 45. Still separates a 2024 hull from a 2008 one, still
    penalises genuinely ancient airframes, no longer floors half the fleet.

    Mht is a MAINTENANCE-FRESHNESS proxy, not an airworthiness finding. Real
    defects arrive through Sdrpenalty and Iht, which are evidence; this term
    only prices the prior that older airframes need more unscheduled work.
    """
    age = max(0.0, age_years)
    if age < MHT_PRIME_START:
        return max(MHT_FLOOR, 1.0 - MHT_NEW_RATE * (MHT_PRIME_START - age) ** 2)
    if age <= MHT_PRIME_END:
        return 1.0
    return max(MHT_FLOOR, 1.0 - MHT_OLD_RATE * (age - MHT_PRIME_END))


def calculate_ownership_modifier(classification: str) -> float:
    """
    Ost — ownership structure modifier (§5.2).

    Operator-controlled airframes carry no penalty; fractional and
    leased/managed structures introduce availability risk outside the
    certificate's direct control. Unrecognized values fall back to the
    most conservative multiplier rather than silently scoring 1.00.
    """
    key = (classification or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in OWNERSHIP_MODIFIERS:
        return OWNERSHIP_MODIFIERS[key]
    for name, value in OWNERSHIP_MODIFIERS.items():
        if name in key:
            return value
    return 0.90


def calculate_recovery_modifier(same_type_fleet_count: int) -> float:
    """
    Rtype — in-fleet sister-ship recovery depth (§5.2).

    Measures whether an AOG failure can be recovered with the same make/model
    inside the certificate: >=5 tails 1.00, 2-4 tails 0.96, orphan 0.92.
    """
    count = max(0, same_type_fleet_count)
    if count >= 5:
        return 1.00
    if count >= 2:
        return 0.96
    return 0.92


def calculate_tenure_modifier(tenure_months: float) -> float:
    """
    Ttenure — certificate onboarding tenure (§5.2).

    Tails on the active D085 under 6 months carry conformity and maintenance
    bridging friction: 0.95. Seasoned tails: 1.00.
    """
    return 1.00 if tenure_months >= 6.0 else 0.95


def _lien_tail_penalty(
    lien_events: List[RiskEvent], now: Optional[datetime] = None
) -> float:
    """
    Lientail — severity-tiered, log-dampened lien penalty (§2A, §5.3).

    Tiers 2 and 3 are charged per filing at their own rate, each decayed by its
    recording date: a single crippling encumbrance must be able to dominate the
    category on its own, which is the whole point of the tier.

    Tier 1 is charged as a group instead. Routine bank and lessor filings are
    what a financed fleet looks like, so they are logarithmically dampened and
    then capped at LIEN_TIER1_CAP — no quantity of them can accumulate into a
    verdict. Decay is applied as the mean retained fraction across the Tier 1
    filings, so old financings fade like anything else without letting one
    recent filing re-inflate the group.

    An event with no `severity_tier` falls back to the flat LIEN_TAIL_POINTS,
    preserving prior behaviour for callers that have not adopted tiering.
    """
    if not lien_events:
        return 0.0

    tier1 = [event for event in lien_events if event.severity_tier == 1]
    charged = [event for event in lien_events if event.severity_tier != 1]

    total = 0.0

    # Tiers 2, 3 and untiered: per-filing, at the tier's rate.
    if charged:
        total += decayed_sum(
            [
                RiskEvent(
                    severity=LIEN_TIER_POINTS.get(
                        event.severity_tier, LIEN_TAIL_POINTS
                    ),
                    event_date=event.event_date,
                    event_type=event.event_type,
                    source=event.source,
                    reference=event.reference,
                )
                for event in charged
            ],
            now,
        )

    # Tier 1: log-dampened in count, capped, then decayed by the group mean.
    if tier1:
        undamped = LIEN_TIER_POINTS[1] * len(tier1)
        damped = min(
            LIEN_TIER1_CAP,
            LIEN_TIER1_LOG_COEFF * math.log(1 + len(tier1)) * LIEN_TIER_POINTS[1],
            undamped,
        )
        # Mean retained fraction, computed through decayed_sum so the decay
        # constant is never duplicated.
        probe = [
            RiskEvent(severity=1.0, event_date=event.event_date)
            for event in tier1
        ]
        retained = decayed_sum(probe, now) / float(len(tier1))
        total += damped * retained

    return total


def calculate_tail_history_health(
    tail: TailData, now: Optional[datetime] = None
) -> Dict[str, float]:
    """
    Htailhistory = e^(-0.025 * (Iht + Sdrpenalty + Lientail)) (§5.3).

      Iht       = 5 * SUM(severity * decay)   — 5x multiplier isolates localized
                                                physical risk to this airframe
      Sdrpenalty= MIN(30, SUM(severity * decay))
      Lientail  = SUM(25 * decay) per active mechanic's/tax lien on this N-number

    The lien penalty is deliberately charged twice: here against the airframe
    (immediate MRO grounding risk) and again in certificate-level ELI. That
    duplication is specified, not accidental.
    """
    iht = 5.0 * decayed_sum(tail.tail_accident_events, now)
    sdr_penalty = min(SDR_TAIL_CAP, decayed_sum(tail.tail_sdr_events, now))

    lien_tail = _lien_tail_penalty(tail.tail_lien_events, now)

    total = iht + sdr_penalty + lien_tail
    return {
        "iht": iht,
        "sdr_penalty": sdr_penalty,
        "lien_tail": lien_tail,
        "tail_history_risk": total,
        "h_tail_history": _health(total),
    }


def calculate_tail_health(
    tail: TailData, now: Optional[datetime] = None
) -> Dict[str, float]:
    """
    Hts = Mht * Ost * Rtype * Ttenure * Htailhistory (§5).

    Multiplicative throughout: deep sister-ship coverage cannot offset a
    damaged airframe, and a young airframe cannot offset an active lien.
    """
    mht = calculate_maintenance_health(tail.aircraft_age_years)
    ost = calculate_ownership_modifier(tail.ownership_classification)
    rtype = calculate_recovery_modifier(tail.same_type_fleet_count)
    ttenure = calculate_tenure_modifier(tail.certificate_tenure_months)
    history = calculate_tail_history_health(tail, now)

    h_ts = mht * ost * rtype * ttenure * history["h_tail_history"]
    return {
        "mht": mht,
        "ost": ost,
        "rtype": rtype,
        "ttenure": ttenure,
        **history,
        "h_ts": h_ts,
    }


# ── §2 Composite scores ──────────────────────────────────────────────────────

def _clamp_score(value: float) -> float:
    """Apply the Slander Floor and ceiling (§1.1)."""
    return max(SCORE_FLOOR, min(SCORE_CEILING, value))


def calculate_fleet_score(
    operator: OperatorData, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """
    FleetScore = 50 + 50 * (Hos * Cs), where Hos = Hsafety * Hconduct (§2).

    Certificate-level risk, evaluated before a specific tail is assigned.
    """
    safety = calculate_safety_health(operator, now)
    conduct = calculate_conduct_health(operator, now)
    # §3a ratchet: reading an adverse record must not pay more than the record
    # costs. See confidence_recovery_cap.
    recovery_cap = confidence_recovery_cap(operator, now)
    confidence = calculate_confidence_score(operator) * recovery_cap

    h_os = safety["h_safety"] * conduct["h_conduct"]
    score = _clamp_score(SCORE_FLOOR + 50.0 * (h_os * confidence))

    return {
        "fleet_score": round(score, 2),
        "tier": get_score_tier(score),
        "certificate_designator": operator.certificate_designator,
        "operator_name": operator.operator_name,
        "components": {
            **safety,
            **conduct,
            "h_os": h_os,
            "cs": confidence,
            # Reported so an audit can tell a confidence ceiling apart from
            # a low Cs: 0.70 here means "adverse record newly readable",
            # not "immature certificate".
            "cs_recovery_cap": recovery_cap,
            "churn_effective": calculate_churn_effective(operator),
        },
        "formula": "50 + 50 * (Hos * Cs); Hos = Hsafety * Hconduct",
        "algorithm_version": "5.0",
    }


def tail_evidence_observed(tail: TailData) -> bool:
    """
    True when this airframe has actually been looked at (§2a).

    Gates the ratchet in calculate_trust_score: a tail may exceed its
    certificate's score only on its own evidence, never on defaults.

    "Observed" deliberately does NOT mean "clean". An airframe with a recorded
    accident is observed; so is one whose liens were queried and came back
    empty. What fails this test is a tail nothing is known about, where Hts
    resolves to 1.0 because every term defaulted.

    TWO FIELDS ARE DELIBERATELY EXCLUDED, both for the same reason: they are
    known for nearly the whole fleet, so admitting either would let almost
    every tail through the gate on one registry lookup.

      * airframe AGE — known for 11,789 of 13,096 tails.
      * ownership_observed — True for 12,441, because the registry ingest gave
        almost every tail a TYPE REGISTRANT. A first version of this gate
        admitted it and the cap fired ZERO times across 12,893 tails while
        4,692 still out-scored their operators.

    Both still MOVE the score, through Mht and Ost. Neither can buy an
    exception to the cap, because neither says anything about how the airframe
    has been maintained, operated, or encumbered — which is what the missing
    65% of Hts is supposed to measure.

    What qualifies is evidence about the AIRFRAME'S OWN HISTORY: an accident or
    SDR against this registration, a DOCINDEX title search that actually ran,
    or a known tenure on the certificate.
    """
    return bool(
        tail.tail_accident_events
        or tail.tail_sdr_events
        or tail.tail_lien_events
        # [] from a real DOCINDEX search is a finding ("no encumbrance on
        # file"); None means never searched. build_tail_data draws that
        # distinction, so this can rely on it.
        or tail.liens_queried
        # 999.0 is the neutral default; any real figure means D085 was read.
        or (tail.certificate_tenure_months is not None
            and tail.certificate_tenure_months < 999.0)
    )


def calculate_trust_score(
    operator: OperatorData, tail: TailData, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """
    TrustScore = 50 + 50 * ((0.35*Hsafety + 0.65*Hts) * Hconduct * Cs) (§2).

    The client-facing score for a specific airframe on a specific certificate.
    Safety and tail health are blended additively — a weighted view of
    certificate-wide versus airframe-specific physical risk — then gated
    multiplicatively by conduct and confidence, so commercial or legal failure
    cannot be averaged away.

    Returns both scores plus a full component breakdown. Per §9 (the Black Box
    Rule), the `components` block must never be exposed to clients, exports, or
    external APIs — it is for internal audit and narrative generation only.
    """
    safety = calculate_safety_health(operator, now)
    conduct = calculate_conduct_health(operator, now)
    tail_health = calculate_tail_health(tail, now)
    # §3a ratchet: reading an adverse record must not pay more than the record
    # costs. See confidence_recovery_cap.
    recovery_cap = confidence_recovery_cap(operator, now)
    confidence = calculate_confidence_score(operator) * recovery_cap

    # §2b SAFETY IS A GATE, NOT A WEIGHTED TERM.
    #
    # The additive form was (0.35*Hsafety + 0.65*Hts) * Hconduct * Cs, which
    # capped a total safety collapse at 17.5 points: Hsafety = 0.0 against a
    # clean airframe still scored 82.50 — Premier — for an operator whose
    # accident record had driven its safety health to zero. A certificate that
    # cannot keep aircraft intact is not a Premier certificate with a caveat.
    #
    # Hsafety now multiplies the whole composite, the same way Hconduct does,
    # so neither can be averaged away by the other factors:
    #
    #     (0.35 + 0.65*Hts) * Hsafety * Hconduct * Cs
    #
    # The 0.35/0.65 split is RETAINED on the tail side rather than dropping to
    # a plain Hsafety*Hts product. Making the airframe a full multiplier would
    # let age alone outrank a safety record — a spotless certificate flying a
    # 50-year hull (Hts 0.55) would fall to 77.50, below an operator with a
    # fatal accident and a new jet. Tail risk stays weighted; safety becomes
    # non-compensatory.
    #
    # Effect at the extremes, clean airframe:
    #     Hsafety 1.00 -> 100.00   (unchanged)
    #     Hsafety 0.50 ->  75.00   (was 91.25)
    #     Hsafety 0.00 ->  50.00   (was 82.50, the floor is now reachable)
    tail_weighted = W_SAFETY + (W_TAIL * tail_health["h_ts"])
    composite = (
        tail_weighted * safety["h_safety"] * conduct["h_conduct"] * confidence
    )
    score = _clamp_score(SCORE_FLOOR + 50.0 * composite)
    # Kept for the audit block: callers and the narrative read `blended`, and
    # it remains the right description of how tail and certificate risk mix.
    blended = tail_weighted * safety["h_safety"]

    # §4.1a circuit breaker, at the composite level, in TWO TIERS.
    #
    # Still applied AFTER the composite, and still overriding it outright,
    # even though §2b now gates on Hsafety. Two reasons it is not redundant:
    #
    #   * Hsafety decays. A fatal crash drives it down but not to zero, and
    #     exponential decay lifts it back over months — so the gate alone
    #     would let a destroyed airframe creep upward with time. Tier 1 pins
    #     the score at the floor for as long as the event is in window.
    #   * The gate is multiplicative, so Cs and Hconduct still scale it. A
    #     catastrophe must not be scalable by anything.
    #
    # `score = SCORE_FLOOR` below is a direct assignment, not a factor, which
    # is what makes it override the entire composite rather than contribute
    # to it.
    #
    # TIER 1 — this airframe was destroyed or killed someone.
    #   Hard floor. Nothing offsets it, because nothing else is relevant to
    #   the aircraft the client would actually be flying on.
    #
    # TIER 2 — a SISTER SHIP on the same certificate was.
    #   Heavy but graduated. The maintenance programme, crew training,
    #   dispatch culture and safety management behind both aircraft are the
    #   same ones, so it must move the score hard. But it is not the same
    #   finding, and collapsing both to 50.0 would tell a broker nothing
    #   about which situation they are in.
    tail_breaker = tail_catastrophic_events(tail, now)
    fleet_breaker = fleet_catastrophic_events(operator, now)

    if tail_breaker:
        score = SCORE_FLOOR
        safety = {**safety,
                  "h_safety_before_breaker": safety.get(
                      "h_safety_before_breaker", safety["h_safety"]),
                  "h_safety": 0.0,
                  "circuit_breaker_tripped": True,
                  "circuit_breaker_scope": "this_airframe",
                  "catastrophic_event_count": len(tail_breaker) + len(fleet_breaker),
                  "catastrophic_references": [
                      event.reference or event.event_type or "unidentified"
                      for event in tail_breaker + fleet_breaker
                  ]}
        blended = W_TAIL * tail_health["h_ts"]
        composite = 0.0

    elif fleet_breaker:
        # Compounding per event: two fatal crashes in 36 months is a different
        # claim from one and must not read the same.
        penalty = FLEET_CATASTROPHE_COMPOSITE
        for _ in range(len(fleet_breaker) - 1):
            penalty *= FLEET_CATASTROPHE_DECAY
        composite *= penalty
        # Clamped ABOVE the floor: reaching 50.0 requires a catastrophe on the
        # airframe being quoted, which is what makes the two tiers legible.
        score = max(
            SCORE_FLOOR + 0.01,
            _clamp_score(SCORE_FLOOR + 50.0 * composite),
        )
        safety = {**safety,
                  "circuit_breaker_tripped": True,
                  "circuit_breaker_scope": "sister_ship",
                  "fleet_catastrophe_penalty": penalty}

    fleet = calculate_fleet_score(operator, now)

    # §2a RATCHET: an airframe may not out-score its certificate on ignorance.
    #
    # Hts carries the 0.65 weight, and two of its five terms have no data
    # source at all — Ttenure (months on OpSpecs D085) and Sdrpenalty (FAA
    # Service Difficulty Reports). Both contribute 1.0, which is NO penalty, so
    # Hts is structurally at or above its true value for nearly every tail.
    #
    # The effect is that a certificate's own adverse history gets diluted to
    # 35% weight while the unknown 65% scores perfect. Measured across the real
    # fleet: 4,692 of 12,893 tails (36%) scored ABOVE their operator, and 4,406
    # of those had no tail evidence whatsoever — they were lifted purely by
    # defaults. Worked example, a certificate carrying a 2023 fatal accident:
    #
    #     Hsafety 0.8489 x 0.35      the accident lives here
    #     Hts     1.0000 x 0.65      nothing known, so perfect
    #     operator FleetScore 79.71  ->  tail TrustScore 83.15   (+3.44)
    #
    # A broker reads that as "this specific aircraft is safer than the fleet",
    # which the data does not support. It is the §3a failure in another place:
    # absent evidence reading as good news.
    #
    # So a tail is capped at its certificate unless its OWN evidence earns the
    # excess. `tail_evidence_observed` is the test — an airframe with observed
    # ownership, its own accident/SDR/lien records, or a known tenure has been
    # looked at, and may legitimately exceed a weak certificate. One that has
    # not been looked at may not.
    #
    # Downward differentiation is untouched, which is the useful direction: a
    # 24-year-old co-owned tail on a Pinnacle certificate still scores below it.
    tail_cap_applied = False
    if not tail_evidence_observed(tail) and score > fleet["fleet_score"]:
        score = fleet["fleet_score"]
        tail_cap_applied = True

    return {
        "trust_score": round(score, 2),
        "tier": get_score_tier(score),
        # True when the tail was held down to its certificate for want of its
        # own evidence. Surfaced so "capped" is never mistaken for "measured".
        "tail_capped_to_operator": tail_cap_applied,
        "fleet_score": fleet["fleet_score"],
        "fleet_tier": fleet["tier"],
        "tail_number": tail.tail_number,
        "certificate_designator": operator.certificate_designator,
        "operator_name": operator.operator_name,
        "components": {
            **safety,
            **conduct,
            **tail_health,
            "cs": confidence,
            # Reported so an audit can tell a confidence ceiling apart from
            # a low Cs: 0.70 here means "adverse record newly readable",
            # not "immature certificate".
            "cs_recovery_cap": recovery_cap,
            "churn_effective": calculate_churn_effective(operator),
            "blended_health": blended,
            "composite": composite,
        },
        "formula": "50 + 50 * ((0.35 + 0.65*Hts) * Hsafety * Hconduct * Cs)",
        "algorithm_version": "5.0",

        # ── Backwards-compatible keys ────────────────────────────────────────
        # Persistence and reporting code written against v3 reads these names.
        # They are projections of v5.0 values, not v3 quantities: v3's
        # tail_score and operator_score were 0-100 additive sub-scores, whereas
        # these are the v5.0 health multipliers rendered on the same 50-100
        # scale as the composite. Do not compare them to stored v3 numbers.
        "score_tier": get_score_tier(score),
        "confidence_score": confidence,
        "tail_score": round(_clamp_score(SCORE_FLOOR + 50.0 * tail_health["h_ts"]), 2),
        "operator_score": round(
            _clamp_score(SCORE_FLOOR + 50.0 * safety["h_safety"] * conduct["h_conduct"]), 2
        ),
    }


# ── Convenience: build RiskEvents from pipeline output ───────────────────────

def eli_event(
    violation_type: str,
    event_date: Any = None,
    source: str = "",
    reference: str = "",
) -> Optional[RiskEvent]:
    """
    Build an ELI RiskEvent from a §6.3 taxonomy enum string.

    Returns None for an unrecognized violation type rather than guessing a
    severity — the spec requires strict enumeration so that extraction drops
    are visible rather than silently scored. Callers should log the miss.
    """
    severity = ELI_TAXONOMY.get((violation_type or "").strip().upper())
    if severity is None:
        return None
    return RiskEvent(
        severity=severity,
        event_date=event_date,
        event_type=violation_type.strip().upper(),
        source=source,
        reference=reference,
    )
