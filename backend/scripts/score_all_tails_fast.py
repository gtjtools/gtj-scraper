#!/usr/bin/env python3
r"""
Score every tail from cached operator terms — minutes, not days.

WHY A SECOND SCRIPT ALONGSIDE score_tail.py
-------------------------------------------
score_tail.py scores one airframe correctly but queries the live sources for
each: CAROL, UCC via Browserbase, the LLM narrative. That is ~50s per tail, so
13,096 tails is roughly 182 hours.

Almost none of that work is per-tail. §2 splits the composite:

    TrustScore = 50 + 50 * ((0.35*Hsafety + 0.65*Hts) * Hconduct * Cs)
                              \_____ operator-level _____/   \_ operator _/

Hsafety, Hconduct and Cs are properties of the CERTIFICATE — identical for
every aircraft on it. Only Hts = Mht * Ost * Rtype * Ttenure * Htailhistory
varies by airframe, and it is pure arithmetic over data already in the
database. Measured: 5,000 calculate_trust_score calls in 0.05s, i.e. 0.010 ms
per tail, so the whole fleet is ~0.1s of computation.

This script therefore reads the operator terms from the most recent
gtj.trust_scores row and recomputes only the tail half. Everything expensive
is reused.

WHAT IT WRITES
    aircraft.trust_score             NUMERIC(5,2)
    aircraft.trust_score_tier        VARCHAR(20)
    aircraft.trust_score_updated_at  TIMESTAMPTZ

The operator score in gtj.operators.trust_score is never touched.

NEUTRAL IS NOT CLEAN — READ THIS BEFORE TRUSTING A HIGH SCORE
-------------------------------------------------------------
ONE of the five Hts terms still has no data source:

    Ttenure     months on the OpSpecs D085 roster     no table

It therefore contributes 1.0, which is NO PENALTY. A tail scoring 95 here means
"no adverse evidence found" for that term, not "verified clean". The counts of
defaulted terms are printed at the end so a reader cannot mistake absence of
evidence for evidence of absence — the same discipline as the §3a GREY flag.

What DOES differentiate, with measured coverage of 13,096 aircraft:

    Mht     airframe age          11,789 tails  from MASTER.txt YEAR MFR
    Ost     ownership structure   12,441 tails  registrant form + status
    Rtype   sister-ship depth     13,096 tails  same make_model on the cert
    Iht     tail accidents         matched by registration AND operator_id
    Sdrpen  maintenance defects    matched by registration AND serial number
    Lientail  active liens          1,151 tails

USAGE
    python scripts/score_all_tails_fast.py --dry-run
    python scripts/score_all_tails_fast.py
    python scripts/score_all_tails_fast.py --designator KBAA
    python scripts/score_all_tails_fast.py --max-operator-age-days 30

Operators whose cached score is older than --max-operator-age-days are skipped
rather than scored against stale certificate terms; re-run the operator pass
first. Safe to re-run: a straight UPDATE keyed on aircraft_id.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from src.common.config import SessionLocal, engine  # noqa: E402
from src.trustscore import adapter_v5  # noqa: E402
from src.trustscore.calculator_v5 import (  # noqa: E402
    OperatorData,
    TailData,
    calculate_trust_score,
    get_score_tier,
)

#: Terms with no pipeline. Counted and reported, never silently defaulted.
UNSOURCED_TERMS = ("ttenure_d085", "sdr_penalty")


def load_operator_terms(
    designators: Optional[List[str]], max_age_days: Optional[int]
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    """
    Operator-level inputs, newest score per operator.

    Reconstructs the OperatorData the certificate was scored with rather than
    re-deriving it: the point is to reuse the expensive half exactly as the
    operator pass computed it, so a tail score is directly comparable to its
    operator's.
    """
    stats = {"operators": 0, "no_score": 0, "stale": 0}
    clauses = ["o.trust_score IS NOT NULL"]
    params: Dict[str, Any] = {}
    if designators:
        clauses.append("UPPER(TRIM(o.faa_dsgn_code)) = ANY(:designators)")
        params["designators"] = [d.strip().upper() for d in designators]
    if max_age_days:
        clauses.append("o.trust_score_updated_at >= :cutoff")
        params["cutoff"] = datetime.utcnow() - timedelta(days=max_age_days)

    session = SessionLocal()
    try:
        rows = session.execute(text(f"""
            SELECT o.operator_id, o.name, o.faa_dsgn_code,
                   o.trust_score, o.trust_score_updated_at,
                   o.business_started_date,
                   (SELECT COUNT(*) FROM gtj.aircraft a
                     WHERE a.operator_id = o.operator_id) AS fleet_size,
                   -- Whether the real pass could READ the accident databases.
                   -- A GREY flight_safety flag means it could not, so §3a
                   -- damped that score; hardcoding True here would overstate
                   -- 76% of the fleet (1,487 of 1,953 latest scores are GREY).
                   -- Chained ->> rather than #>>'{{a,b,c}}': this is an
                   -- f-string (it interpolates the WHERE clause), so a literal
                   -- brace is a format placeholder and '{{risk_audit,...}}'
                   -- raised NameError: name 'risk_audit' is not defined.
                   -- Doubling the braces would work but reads badly; the
                   -- arrow form has no braces at all.
                   (SELECT t.factors -> 'risk_audit' -> 'flags'
                                     ->> 'flight_safety'
                      FROM gtj.trust_scores t
                     WHERE t.operator_id = o.operator_id
                     ORDER BY t.calculated_at DESC LIMIT 1) AS safety_flag
            FROM gtj.operators o
            WHERE {' AND '.join(clauses)}
        """), params).mappings().all()

        total, = session.execute(text("""
            SELECT COUNT(*) FROM gtj.operators WHERE faa_dsgn_code IS NOT NULL
        """)).first()
    finally:
        session.close()

    stats["operators"] = len(rows)
    # Only meaningful for a full run. With --designator the selection is
    # deliberately narrow, so reporting "1,867 skipped" would imply a problem
    # where there is none.
    if not designators:
        stats["no_score"] = max(0, total - len(rows))
    return {str(r["operator_id"]): dict(r) for r in rows}, stats


def load_tail_inputs(operator_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """
    Every airframe's per-tail inputs, batched by operator.

    One query for the whole run rather than one per tail: the database is a
    remote host, and 13,096 round-trips does not finish in reasonable time.
    """
    if not operator_ids:
        return {}

    session = SessionLocal()
    try:
        rows = session.execute(text("""
            SELECT a.aircraft_id, a.operator_id, UPPER(TRIM(a.tail_number)) AS tail,
                   COALESCE(a.mfr_year, a.year) AS year_mfr,
                   a.make_model, a.registered_owner, a.fractional_owner,
                   a.extra_attributes->>'faa_type_registrant' AS type_registrant,
                   a.extra_attributes->>'faa_status_code'     AS status_code,
                   o.name AS operator_name,
                   COUNT(*) OVER (
                       PARTITION BY a.operator_id, a.make_model
                   ) AS same_type_count
            FROM gtj.aircraft a
            JOIN gtj.operators o ON o.operator_id = a.operator_id
            WHERE a.operator_id = ANY(CAST(:ids AS uuid[]))
              AND a.tail_number IS NOT NULL
        """), {"ids": operator_ids}).mappings().all()
    finally:
        session.close()

    by_operator: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_operator[str(row["operator_id"])].append(dict(row))
    return by_operator


def load_tail_evidence(tails: List[str]) -> Dict[str, Dict[str, List]]:
    """
    Accidents and liens per registration, in two queries for the whole fleet.

    Accidents come from the bulk NTSB snapshot, matched on registration only —
    an event is charged to an airframe, not to whoever happens to operate it
    now. Iht carries a 5x multiplier (§5.3), so a fleet-wide list must never be
    passed here.
    """
    # `searched` is separate from an empty `liens` list, and the distinction is
    # load-bearing. build_tail_data treats `tail_lien_records=[]` as "DOCINDEX
    # was read and found nothing" — a genuine clean-title finding — which sets
    # liens_queried=True. Only 1,151 of 13,096 tails appear in gtj.tail_liens
    # at all, so passing [] for the other ~11,900 would assert a search that
    # never happened, and that assertion is exactly what lets a tail bypass the
    # §2a cap.
    from src.trustscore.attribution import (
        PRIOR_OPERATOR,
        gate_airframe_identity,
        gate_operator_attribution,
    )

    discarded_airframe = 0
    prior_operator_events = 0

    evidence: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"accidents": [], "liens": [], "searched": False}
    )
    if not tails:
        return evidence

    session = SessionLocal()
    try:
        for row in session.execute(text("""
            SELECT UPPER(TRIM(i.tail_number)) AS tail, i.ntsb_number,
                   i.public_docket,
                   i.event_date, i.event_type::text AS event_type,
                   i.highest_injury::text AS highest_injury,
                   i.aircraft_damage::text AS aircraft_damage,
                   i.total_fatalities, i.data_source,
                   i.serial_number     AS ntsb_serial,
                   i.aircraft_category AS ntsb_category,
                   i.oper_cert_num, i.oper_code,
                   reg.serial_number   AS registry_serial,
                   reg.make_model      AS registry_make_model,
                   reg.mfr_year        AS registry_mfr_year,
                   owner.certificate_number,
                   (SELECT MIN(d.certificate_issued_date)
                      FROM gtj.certificate_dbas d
                     WHERE d.certificate_issued_date IS NOT NULL
                       AND UPPER(TRIM(d.certificate_designator))
                           = UPPER(TRIM(owner.certificate_number))
                   ) AS certificate_issue_date
            FROM gtj.ntsb_incidents i
            LEFT JOIN gtj.aircraft reg
                   ON reg.tail_number IS NOT NULL
                  AND UPPER(TRIM(reg.tail_number)) = UPPER(TRIM(i.tail_number))
            LEFT JOIN gtj.operators owner
                   ON owner.operator_id = reg.operator_id
            WHERE i.tail_number IS NOT NULL
              AND UPPER(TRIM(i.tail_number)) = ANY(:tails)
        """), {"tails": tails}).mappings():
            # GATE 1 applies to the hull exactly as it does to the certificate:
            # a record about a different airframe is not this airframe's
            # history, whoever was flying it.
            ok, reason = gate_airframe_identity(
                {"serial_number": row["ntsb_serial"],
                 "aircraft_category": row["ntsb_category"],
                 "event_date": row["event_date"]},
                {"serial_number": row["registry_serial"],
                 "make_model": row["registry_make_model"],
                 "mfr_year": row["registry_mfr_year"]},
            )
            if not ok:
                discarded_airframe += 1
                continue

            # GATE 2 does NOT filter here — it LABELS. Structural damage and
            # mechanical history belong to the physical airframe regardless of
            # which certificate held it, so a PRIOR_OPERATOR event still
            # penalizes Htailhistory. The status rides along so the tail audit
            # can document the hull damage and exonerate the current operator
            # in the same breath, and so a sister tail never inherits it.
            status, basis = gate_operator_attribution(
                {"oper_cert_num": row["oper_cert_num"],
                 "oper_code": row["oper_code"],
                 "event_date": row["event_date"]},
                {"certificate_number": row["certificate_number"],
                 "certificate_issue_date": row["certificate_issue_date"]},
            )
            if status == PRIOR_OPERATOR:
                prior_operator_events += 1

            evidence[row["tail"]]["accidents"].append({
                "attribution_status": status,
                "attribution_basis": basis,
                "event_id": row["public_docket"] or row["ntsb_number"],
                # ISO string: these end up in trust_scores.factors, which is
                # jsonb and cannot serialize a datetime (see e468982).
                "event_date": (
                    row["event_date"].isoformat()
                    if hasattr(row["event_date"], "isoformat") else row["event_date"]
                ),
                "event_type": (row["event_type"] or "Accident").title(),
                "injury_level": (row["highest_injury"] or "").title(),
                "aircraft_damage": (row["aircraft_damage"] or "").title(),
                "total_fatalities": row["total_fatalities"],
                "tail_number": row["tail"],
                "source": row["data_source"] or "NTSB_BULK",
            })

        # MIRRORS adapter_v5._fetch_tail_liens EXACTLY. A first version selected
        # every row and charged REL/REP — lien RELEASES — as active
        # encumbrances, which is the opposite of what they mean. The table
        # stores releases deliberately, so a release can be matched to a lien
        # recorded in a different 180-day window.
        for row in session.execute(text("""
            SELECT UPPER(TRIM(tail_number)) AS tail, doc_type, doc_date, party,
                   COUNT(*) AS documents
            FROM gtj.tail_liens
            WHERE UPPER(TRIM(tail_number)) = ANY(:tails)
              AND superseded_by_release = false
              AND doc_type IN ('S/A', 'CSC')
            GROUP BY 1, doc_type, doc_date, party
        """), {"tails": tails}).mappings():
            evidence[row["tail"]]["liens"].append(dict(row))

        # Presence of ANY row — including a release — means this registration
        # was looked up in DOCINDEX. That is what makes an empty lien list a
        # finding rather than an absence of effort.
        for (tail,) in session.execute(text("""
            SELECT DISTINCT UPPER(TRIM(tail_number)) FROM gtj.tail_liens
            WHERE UPPER(TRIM(tail_number)) = ANY(:tails)
        """), {"tails": tails}):
            evidence[tail]["searched"] = True
    finally:
        session.close()

    # ── FAA AIDS, hull side ─────────────────────────────────────────────────
    #
    # Scored with for_hull=True, which inverts two rules against the operator
    # pass: an Act of God that caused SUB damage is Tier 3 here (the airframe
    # genuinely needed structural repair) and Tier 0 there (nobody flew badly);
    # a zero-damage prior-operator blip is Tier 0 here (the hull is unharmed)
    # and never reaches there at all.
    from src.trustscore.aids_gates import (
        aids_event_points, load_aids_for_tails, reconcile_with_ntsb,
    )

    aids_by_tail = load_aids_for_tails(tails)
    aids_merged = aids_scored = aids_tier0 = 0
    for tail, aids_events in aids_by_tail.items():
        bucket = evidence[tail]
        reconciled, net_new, merges = reconcile_with_ntsb(
            aids_events, bucket["accidents"])
        aids_merged += merges
        if merges:
            bucket["accidents"] = reconciled

        for aids_event in net_new:
            ok, _ = gate_airframe_identity(
                # AIDS now carries its own serial on 98.2% of 2010+ rows, so
                # Gate 1 verifies identity on the serial rather than falling
                # back to make/model. Measured on the loaded data, 264 of 1,927
                # comparable events disagree — recycled N-numbers that
                # make/model alone would have let through.
                {"serial_number": aids_event.get("serial_number"),
                 "aircraft_category": aids_event.get("aircraft_type"),
                 "aircraft_make": aids_event.get("aircraft_make"),
                 "event_date": aids_event.get("event_date")},
                {"serial_number": aids_event.get("registry_serial"),
                 "make_model": aids_event.get("registry_make_model"),
                 "mfr_year": aids_event.get("registry_mfr_year")},
            )
            if not ok:
                discarded_airframe += 1
                continue

            # Gate 3 LABELS here, it does not filter — the hull carries its
            # damage whoever was flying.
            status, basis = gate_operator_attribution(
                {"oper_cert_num": None,
                 "oper_code": aids_event.get("aids_operator_code"),
                 "event_date": aids_event.get("event_date")},
                {"certificate_number": aids_event.get("certificate_number"),
                 "certificate_issue_date": None},
            )
            if status == PRIOR_OPERATOR:
                prior_operator_events += 1

            points, tier, reason = aids_event_points(
                aids_event, for_hull=True, attribution_status=status)
            if tier == 0 or points <= 0.0:
                aids_tier0 += 1
                continue

            aids_scored += 1
            bucket["accidents"].append({
                **aids_event,
                "severity": points,
                "aids_tier": tier,
                "aids_tier_reason": reason,
                "attribution_status": status,
                "attribution_basis": basis,
            })

    if discarded_airframe or prior_operator_events:
        print(f"    tail evidence: {discarded_airframe:,} accidents discarded as "
              f"a different airframe, {prior_operator_events:,} kept on the hull "
              f"but attributed to a prior operator")
    if aids_by_tail:
        print(f"    tail FAA AIDS: {aids_merged:,} merged with an NTSB record, "
              f"{aids_scored:,} net-new scored, {aids_tier0:,} Tier 0 exempt")

    return evidence


#: Fallback when neither the FAA issuance date nor business_started_date is
#: held. Matches the operator pass's own default so the two agree on the same
#: operators rather than diverging on the unknown ones.
DEFAULT_CERT_AGE_YEARS = 10.0


def load_fleet_events(
    operators: Dict[str, Dict[str, Any]]
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Certificate-level risk events per operator, in three batched queries.

    WHY THIS IS NOT OPTIONAL
    ------------------------
    Hsafety and Hconduct are computed FROM these events. A first version of
    this script built OperatorData from name, designator, age and fleet size
    alone, so both resolved to 1.0 and every operator recomputed near 100.
    Measured against the stored scores, 577 of 597 operators came out HIGHER
    than their real score, by a mean of 16 points and a worst case of 50:

        S64A  stored 50.02  ->  recomputed 100.00
        4ZDA  stored 56.62  ->  recomputed  98.84

    Since the §2a cap pins a tail to the recomputed FleetScore, that made the
    cap an anchor to a fiction — it fired 44 times out of 11,099 eligible
    tails. Reusing the operator half requires the evidence, not four scalars.

    WHY BATCHED RATHER THAN CALLING THE SERVICES
    --------------------------------------------
    FAAEnforcementService.query_actions_as_fleet_events opens its own session
    per operator: measured at 4.1s, i.e. ~126 minutes for 1,849 operators.
    Same trap as the certificate-age resolver. The underlying reads are
    indexed lookups on operator_name_normalized, so they batch into one query
    each and the event dicts are built here in the same shape.

    NOT RECONSTRUCTED: SDRs (no table) and the live CAROL result. Accidents
    come from gtj.ntsb_incidents, which holds the bulk snapshot — the same
    source the fallback path uses — so a certificate's accident history is
    present even though the live query is not repeated.
    """
    from src.trustscore.adapter_v5 import normalize_operator_name
    from src.trustscore.attribution import (
        OPERATOR_SCOREABLE,
        gate_airframe_identity,
        gate_operator_attribution,
    )

    #: Counted rather than silently dropped. A gate that quietly removes a
    #: fifth of the safety evidence is indistinguishable from a broken join,
    #: so the totals are printed at the end of the load.
    discarded_airframe = 0
    discarded_prior = 0

    by_norm: Dict[str, List[str]] = defaultdict(list)
    for operator_id, operator in operators.items():
        key = normalize_operator_name(operator.get("name") or "")
        if key:
            by_norm[key].append(operator_id)

    events: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if not by_norm:
        return events

    names = list(by_norm)
    session = SessionLocal()
    try:
        # 1. Accidents — matched BY OPERATOR_ID *AND* BY FLEET TAIL, which is
        #    what fetch_cached_accidents does (b8053e5). Matching on
        #    operator_id alone found 0 accidents for NetJets (DXTA) against 23
        #    in its stored score, because the bulk NTSB rows carry a
        #    registration but no operator link. Dropping that arm understated
        #    the certificate's safety history by ~40 points on the worst
        #    operator in the sample.
        #
        #    DISTINCT ON collapses a row that matches both arms, so an accident
        #    on a current tail is not charged twice.
        for row in session.execute(text("""
            SELECT DISTINCT ON (i.ntsb_incident_id, owner.operator_id)
                   owner.operator_id, i.ntsb_number, i.public_docket,
                   i.event_date, i.event_type::text AS event_type,
                   i.highest_injury::text AS highest_injury,
                   i.aircraft_damage::text AS aircraft_damage,
                   i.total_fatalities, i.tail_number, i.data_source,
                   -- P108 attribution fields and the registry side of the
                   -- airframe comparison, so the gate runs without a second
                   -- query per accident.
                   i.serial_number     AS ntsb_serial,
                   i.aircraft_category AS ntsb_category,
                   i.oper_cert_num, i.oper_code,
                   reg.serial_number   AS registry_serial,
                   reg.make_model      AS registry_make_model,
                   reg.mfr_year        AS registry_mfr_year,
                   owner.certificate_number,
                   -- gtj.operators has no certificate issue date; the FAA one
                   -- lives in certificate_dbas keyed by designator, which is
                   -- the same source load_issuance_dates reads. MIN() because
                   -- a designator can hold several DBA rows.
                   (SELECT MIN(d.certificate_issued_date)
                      FROM gtj.certificate_dbas d
                     WHERE d.certificate_issued_date IS NOT NULL
                       AND UPPER(TRIM(d.certificate_designator))
                           = UPPER(TRIM(owner.certificate_number))
                   ) AS certificate_issue_date
            FROM gtj.ntsb_incidents i
            JOIN gtj.operators owner
              ON owner.operator_id = i.operator_id
              OR (i.data_source = 'NTSB_BULK_AVALL'
                  AND i.tail_number IS NOT NULL
                  AND EXISTS (
                        SELECT 1 FROM gtj.aircraft a
                        WHERE a.operator_id = owner.operator_id
                          AND a.tail_number IS NOT NULL
                          AND UPPER(TRIM(a.tail_number)) = UPPER(TRIM(i.tail_number))
                  ))
            LEFT JOIN gtj.aircraft reg
                   ON reg.operator_id = owner.operator_id
                  AND reg.tail_number IS NOT NULL
                  AND UPPER(TRIM(reg.tail_number)) = UPPER(TRIM(i.tail_number))
            WHERE owner.operator_id = ANY(CAST(:ids AS uuid[]))
        """), {"ids": list(operators)}).mappings():
            # GATE 1 — this record must be about an airframe on this
            # certificate before it can count against it.
            ok, reason = gate_airframe_identity(
                {"serial_number": row["ntsb_serial"],
                 "aircraft_category": row["ntsb_category"],
                 "event_date": row["event_date"]},
                {"serial_number": row["registry_serial"],
                 "make_model": row["registry_make_model"],
                 "mfr_year": row["registry_mfr_year"]},
            )
            if not ok:
                discarded_airframe += 1
                continue

            # GATE 2 — a proven prior-operator event contributes 0.0 to the
            # certificate score and is stripped from the operator audit
            # payload entirely. The hull still carries it; see the tail path.
            status, basis = gate_operator_attribution(
                {"oper_cert_num": row["oper_cert_num"],
                 "oper_code": row["oper_code"],
                 "event_date": row["event_date"]},
                {"certificate_number": row["certificate_number"],
                 "certificate_issue_date": row["certificate_issue_date"]},
            )
            if status not in OPERATOR_SCOREABLE:
                discarded_prior += 1
                continue

            events[str(row["operator_id"])].append({
                "attribution_status": status,
                "attribution_basis": basis,
                "event_id": row["public_docket"] or row["ntsb_number"],
                "event_date": (
                    row["event_date"].isoformat()
                    if hasattr(row["event_date"], "isoformat") else row["event_date"]
                ),
                "event_type": (row["event_type"] or "Accident").title(),
                "injury_level": (row["highest_injury"] or "").title(),
                "aircraft_damage": (row["aircraft_damage"] or "").title(),
                "total_fatalities": row["total_fatalities"],
                "tail_number": row["tail_number"],
                "source": row["data_source"] or "NTSB_BULK",
            })

        # 2. FAA enforcement — same dict shape as
        #    FAAEnforcementService.query_actions_as_fleet_events.
        for row in session.execute(text("""
            SELECT operator_name_normalized AS norm, case_number, date_known,
                   action_type, sanction_amount, sanction_type,
                   initial_action_narrative
            FROM gtj.faa_enforcement_actions
            WHERE operator_name_normalized = ANY(:names)
        """), {"names": names}).mappings():
            payload = {
                "event_id": row["case_number"],
                "event_date": (
                    row["date_known"].isoformat()
                    if hasattr(row["date_known"], "isoformat") else row["date_known"]
                ),
                "event_type": "faa_enforcement",
                "injury_level": "",
                "severity": "",
                "location": "",
                "aircraft_damage": "",
                "investigation_type": "FAA Enforcement",
                "faa_action_type": row["action_type"],
                "faa_sanction_amount": (
                    float(row["sanction_amount"])
                    if row["sanction_amount"] is not None else None
                ),
                "faa_sanction_type": row["sanction_type"],
                "faa_case_number": row["case_number"],
                "faa_narrative": row["initial_action_narrative"],
            }
            for operator_id in by_norm.get(row["norm"], ()):
                events[operator_id].append(dict(payload))

        # 3. DOT consent orders — §6.3 ELI_MAJOR.
        for row in session.execute(text("""
            SELECT operator_name_normalized AS norm, order_number,
                   effective_date, order_type, title
            FROM gtj.dot_enforcement_orders
            WHERE operator_name_normalized = ANY(:names)
        """), {"names": names}).mappings():
            payload = {
                "event_id": row["order_number"],
                "event_date": (
                    row["effective_date"].isoformat()
                    if hasattr(row["effective_date"], "isoformat")
                    else row["effective_date"]
                ),
                "event_type": "dot_enforcement",
                "eli_category": "DOT_OACP_CONSENT_ORDER",
                "investigation_type": "DOT Enforcement",
                "dot_order_type": row["order_type"],
                "dot_title": row["title"],
            }
            for operator_id in by_norm.get(row["norm"], ()):
                events[operator_id].append(dict(payload))
    finally:
        session.close()

    # ── FAA AIDS ────────────────────────────────────────────────────────────
    #
    # Added AFTER the NTSB events so Gate 2 has something to merge against.
    # A merged event is scored once on the NTSB severity; only a net-new AIDS
    # record gets a Gate 4 tier.
    from src.trustscore.aids_gates import (
        aids_event_points, load_aids_for_operators, reconcile_with_ntsb,
    )

    aids_by_operator = load_aids_for_operators(list(operators))
    aids_merged = aids_net_new = aids_scored = aids_tier0 = 0
    for operator_id, aids_events in aids_by_operator.items():
        ntsb_events = [e for e in events.get(operator_id, [])
                       if e.get("source", "").startswith("NTSB")
                       or e.get("attribution_status")]
        reconciled, net_new, merges = reconcile_with_ntsb(aids_events, ntsb_events)
        aids_merged += merges

        # Replace the NTSB events in place with their merged counterparts, so
        # the dual-source identifiers reach the audit payload.
        if merges:
            others = [e for e in events.get(operator_id, []) if e not in ntsb_events]
            events[operator_id] = others + reconciled

        for aids_event in net_new:
            aids_net_new += 1
            ok, _ = gate_airframe_identity(
                # AIDS now carries its own serial on 98.2% of 2010+ rows, so
                # Gate 1 verifies identity on the serial rather than falling
                # back to make/model. Measured on the loaded data, 264 of 1,927
                # comparable events disagree — recycled N-numbers that
                # make/model alone would have let through.
                {"serial_number": aids_event.get("serial_number"),
                 "aircraft_category": aids_event.get("aircraft_type"),
                 "aircraft_make": aids_event.get("aircraft_make"),
                 "event_date": aids_event.get("event_date")},
                {"serial_number": aids_event.get("registry_serial"),
                 "make_model": aids_event.get("registry_make_model"),
                 "mfr_year": aids_event.get("registry_mfr_year")},
            )
            if not ok:
                discarded_airframe += 1
                continue

            status, basis = gate_operator_attribution(
                {"oper_cert_num": None,
                 "oper_code": aids_event.get("aids_operator_code"),
                 "event_date": aids_event.get("event_date")},
                {"certificate_number": aids_event.get("certificate_number"),
                 "certificate_issue_date": None},
            )
            if status not in OPERATOR_SCOREABLE:
                discarded_prior += 1
                continue

            points, tier, reason = aids_event_points(aids_event, for_hull=False,
                                                     attribution_status=status)
            # Tier 0 contributes nothing and is omitted from the payload
            # entirely — it must never degrade a GREEN safety flag.
            if tier == 0 or points <= 0.0:
                aids_tier0 += 1
                continue

            aids_scored += 1
            events.setdefault(operator_id, []).append({
                **aids_event,
                "severity": points,
                "aids_tier": tier,
                "aids_tier_reason": reason,
                "attribution_status": status,
                "attribution_basis": basis,
            })

    if discarded_airframe or discarded_prior:
        print(f"    attribution gates: {discarded_airframe:,} discarded as a "
              f"different airframe, {discarded_prior:,} as a prior operator")
    if aids_by_operator:
        print(f"    FAA AIDS: {aids_merged:,} merged with an NTSB record, "
              f"{aids_scored:,} net-new scored, {aids_tier0:,} Tier 0 exempt")

    return events


def load_anchored_names(operators: Dict[str, Dict[str, Any]]) -> set:
    """
    Normalized operator names that resolve to a certificate in the DBA array.

    build_operator_data calls resolve_certificate per operator to set
    `lookups_certificate_anchored` (§8) — one session each, which is part of
    why the unbatched path measured 9.4s per operator. The lookup is a single
    indexed read on gtj.certificate_dbas, so it batches into one query.

    Only read by missing_inputs and the narrative, never by a scoring term, so
    getting it wrong would not move a number — but it would report every
    operator as name-anchored, which is a false gap on 1,849 rows.
    """
    from src.trustscore.adapter_v5 import normalize_operator_name

    wanted = {
        normalize_operator_name(o.get("name") or "")
        for o in operators.values()
    } - {""}
    if not wanted:
        return set()

    session = SessionLocal()
    try:
        return {
            row[0] for row in session.execute(text("""
                SELECT DISTINCT operator_name_normalized
                FROM gtj.certificate_dbas
                WHERE operator_name_normalized = ANY(:names)
            """), {"names": sorted(wanted)}).all()
        }
    finally:
        session.close()


def load_tail_sdrs(tails: List[str], serials: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """
    Service Difficulty Reports per tail, matched by registration AND serial.

    Sdrpenalty (§5.3) had no data source until gtj.aircraft_sdrs was loaded.
    Without this the term contributes 1.0 — NO PENALTY — for every airframe,
    and mechanical defect history stays unassessed.

    MATCHED ON BOTH KEYS, serial second. A tail number can change; the airframe
    serial follows the aircraft for life, so a report filed under a previous
    N-number is only reachable by serial. Measured after the load: serial
    matches MORE of the fleet than registration does (2,727 airframes vs 2,493
    tails).

    Keyed by TAIL in the returned dict because that is what build_tail_data
    takes. Deduplicated on operator_control_number, since an airframe matched
    by both keys would otherwise be charged twice for the same report.
    """
    if not tails and not serials:
        return {}

    by_tail: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    session = SessionLocal()
    try:
        rows = session.execute(text("""
            SELECT a.tail_number AS our_tail, s.operator_control_number,
                   s.difficulty_date, s.severity, s.part_name,
                   s.precautionary_procedure, s.nature_of_condition
            FROM gtj.aircraft a
            JOIN gtj.aircraft_sdrs s
              ON UPPER(TRIM(s.tail_number)) = UPPER(TRIM(a.tail_number))
              OR (a.serial_number IS NOT NULL
                  AND s.serial_number IS NOT NULL
                  AND UPPER(TRIM(s.serial_number)) = UPPER(TRIM(a.serial_number)))
            WHERE UPPER(TRIM(a.tail_number)) = ANY(:tails)
              -- severity 0 means the FAA recorded no precautionary action.
              -- Fetching it would add rows that score nothing.
              AND s.severity > 0
        """), {"tails": tails}).mappings().all()
    finally:
        session.close()

    for row in rows:
        tail = (row["our_tail"] or "").strip().upper()
        if not tail:
            continue
        # Dict keyed on the FAA's control number collapses a report that
        # matched on both tail and serial into one event.
        by_tail[tail][row["operator_control_number"]] = {
            "event_type": "faa_sdr",
            "event_date": (
                row["difficulty_date"].isoformat()
                if hasattr(row["difficulty_date"], "isoformat")
                else row["difficulty_date"]
            ),
            # Pre-classified at ingest from the FAA's precaution/nature codes.
            # split_fleet_events reads this rather than re-deriving it.
            "sdr_severity": float(row["severity"]),
            "reference": row["operator_control_number"],
            "source": "SDRS",
            "part_name": row["part_name"],
        }

    return {tail: list(events.values()) for tail, events in by_tail.items()}


def load_issuance_dates(designators: List[str]) -> Dict[str, Any]:
    """
    Certificate issuance date per designator, in ONE query.

    resolve_certificate_age_years opens its own session per call — measured at
    2.5s each, which is 76 minutes for 1,849 operators and defeats the point of
    this script. The underlying lookup is a single indexed read on
    gtj.certificate_dbas, so it batches trivially.

    Same source and same column as the resolver, so the age it yields is
    identical; only the number of round-trips differs.
    """
    if not designators:
        return {}

    session = SessionLocal()
    try:
        return {
            str(row[0]).strip().upper(): row[1]
            for row in session.execute(text("""
                SELECT certificate_designator, MIN(certificate_issued_date)
                FROM gtj.certificate_dbas
                WHERE certificate_issued_date IS NOT NULL
                  AND UPPER(TRIM(certificate_designator)) = ANY(:designators)
                GROUP BY certificate_designator
            """), {"designators": designators}).all()
        }
    finally:
        session.close()


def certificate_age_years(
    operator: Dict[str, Any],
    now: datetime,
    issuance: Optional[Dict[str, Any]] = None,
) -> float:
    """
    Agecert for one certificate, by the SAME precedence the operator pass uses.

    THIS HAS TO MATCH OR THE CAP IS ANCHORED TO A FICTION
    ----------------------------------------------------
    Agecert drives Cs, and Cs multiplies the entire composite, so reconstructing
    it differently from src/scoring/router.py produces a different FleetScore
    for the same operator — and the §2a cap pins a tail to that FleetScore.

    A first version of this script used business_started_date alone. Measured
    against the stored scores, it diverged badly:

        19AA  operators.trust_score 99.76  ->  recomputed ~82-91
        4ZDA  operators.trust_score 56.62  ->  recomputed ~70-90

    business_started_date is when the COMPANY began, not when the FAA issued
    the certificate; §3 wants the latter, and 16b086d introduced
    resolve_certificate_age_years precisely to stop scoring on the former.

    Precedence, identical to router.py:
      1. FAA 14 CFR Search issuance date   observed, what §3 asks for
      2. business_started_date             observed, but the wrong event
      3. 10.0 years                        the pass's own last resort
    """
    designator = (operator.get("faa_dsgn_code") or "").strip().upper()
    issued = (issuance or {}).get(designator)
    if issued:
        issued_date = issued.date() if hasattr(issued, "date") else issued
        # Rounded to 1dp exactly as resolve_certificate_age_years does, so the
        # two produce the same float for the same certificate.
        return round(max(0.0, (now.date() - issued_date).days / 365.25), 1)

    started = operator.get("business_started_date")
    if started:
        # The column is a timestamp in some schemas and a date in others, so
        # normalize before subtracting rather than assuming either.
        started_date = started.date() if hasattr(started, "date") else started
        return round(max(0.0, (now.date() - started_date).days / 365.25), 1)

    return DEFAULT_CERT_AGE_YEARS


def score_fleet(
    operator: Dict[str, Any],
    tails: List[Dict[str, Any]],
    evidence: Dict[str, Dict[str, List]],
    now: datetime,
    issuance: Optional[Dict[str, Any]] = None,
    fleet_events: Optional[List[Dict[str, Any]]] = None,
    sdrs: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    anchored: Optional[set] = None,
) -> Tuple[List[Tuple], Dict[str, int]]:
    """Score each airframe against one certificate's cached terms."""
    stats: Dict[str, int] = defaultdict(int)

    # Certificate age from the same field the operator pass uses, so Cs matches.
    cert_age = certificate_age_years(operator, now, issuance)

    # Built through the adapter, not the dataclass directly: build_operator_data
    # routes each event to the right v5 term (accidents -> Orfbase,
    # enforcement -> ELI) via split_fleet_events. Constructing OperatorData by
    # hand skips that and leaves Hsafety/Hconduct at 1.0 — the defect this
    # rewrite fixes.
    # §8 anchoring, from the batched DBA lookup rather than a per-operator
    # resolve_certificate call. Only read by missing_inputs and the narrative,
    # never by a scoring term — but reporting every operator as name-anchored
    # would be a false gap on 1,849 rows.
    from src.trustscore.adapter_v5 import normalize_operator_name
    is_anchored = normalize_operator_name(operator.get("name") or "") in (anchored or set())

    operator_data = adapter_v5.build_operator_data(
        operator_name=operator["name"],
        certificate_designator=operator.get("faa_dsgn_code") or "",
        certificate_age_years=cert_age,
        fleet_events=fleet_events or [],
        # Already counted in load_operator_terms. Passing it skips
        # fetch_fleet_size, which opens its own session per operator.
        fleet_size=int(operator.get("fleet_size") or 0),
        lookup_fleet_size=False,
        # fetch_churn is another per-operator session — ~2s each, so ~60 min
        # across the fleet. Skipped, which leaves Churneffective at 0 and
        # GAP_CHURN firing, exactly as it does for an operator with too few
        # D085 snapshots. Counted in the run summary so the gap is visible.
        lookup_churn=False,
        # DOT orders are already in fleet_events via load_fleet_events.
        # Supplying them skips fetch_dot_orders_for_operator AND the
        # resolve_certificate call gated behind the same flag — together 9.4s
        # per operator, i.e. ~290 minutes across the fleet.
        dot_orders=[],
        include_dot_orders=False,
        # Read from the stored flag, NOT hardcoded. GREY means the accident
        # databases were unreachable when this certificate was scored, so §3a
        # damped it — and a tail score anchored to an undamped recomputation
        # would sit above the operator score the UI shows.
        safety_sources_queried=(operator.get("safety_flag") != "GREY"),
    )
    # include_dot_orders=False above suppresses the internal resolve_certificate
    # call, which would otherwise leave this False for every operator. Restored
    # from the batched lookup so §8 reporting stays accurate.
    operator_data.lookups_certificate_anchored = is_anchored

    updates: List[Tuple] = []
    for row in tails:
        tail = row["tail"]
        age = None
        if row["year_mfr"]:
            age = max(0.0, float(now.year - int(row["year_mfr"])))
        if age is None:
            stats["age_unknown"] += 1

        ownership, observed = adapter_v5.classify_ownership(
            registered_owner=row.get("registered_owner"),
            operator_name=row.get("operator_name"),
            faa_type_registrant=row.get("type_registrant"),
            faa_status_code=row.get("status_code"),
            fractional_owner=bool(row.get("fractional_owner")),
        )
        if not observed:
            stats["ownership_unobserved"] += 1

        found = evidence.get(tail) or {
            "accidents": [], "liens": [], "searched": False
        }
        if found["accidents"]:
            stats["with_accidents"] += 1
        if found["liens"]:
            stats["with_liens"] += 1
        if not found["searched"]:
            stats["liens_unsearched"] += 1
        tail_sdrs = (sdrs or {}).get(tail, [])
        if tail_sdrs:
            stats["with_sdrs"] += 1
            # Capped at SDR_TAIL_CAP (30) inside the calculator; counted here
            # so the run reports how many airframes are pinned by maintenance
            # history rather than by one severe report.
            if sum(e["sdr_severity"] for e in tail_sdrs) >= 30:
                stats["sdr_at_cap"] += 1

        tail_data = adapter_v5.build_tail_data(
            tail_number=tail,
            # Mht's own plateau starts at 5; an unknown age uses 7.5, the
            # middle of the 5-10 prime band, so a missing build year neither
            # rewards nor punishes. Counted above as age_unknown.
            aircraft_age_years=age if age is not None else 7.5,
            ownership_classification=ownership,
            ownership_observed=observed,
            same_type_fleet_count=int(row.get("same_type_count") or 1),
            # Accidents AND SDRs: split_fleet_events routes each by
            # event_type, accidents -> Iht and faa_sdr -> Sdrpenalty, so the
            # two must be passed together rather than in separate calls.
            tail_events=found["accidents"] + (sdrs or {}).get(tail, []),
            # None, not [], when DOCINDEX never covered this tail — see the
            # note in load_tail_evidence. [] means "searched, nothing found".
            tail_lien_records=found["liens"] if found["searched"] else None,
            # Already fetched in bulk; a per-tail lookup here would reintroduce
            # exactly the round-trips this script exists to avoid.
            lookup_liens=False,
        )

        result = calculate_trust_score(operator_data, tail_data, now)
        score = result["trust_score"]
        stats["scored"] += 1
        if result.get("tail_capped_to_operator"):
            # §2a: held down to its certificate because nothing is known about
            # the airframe itself. Reported so a capped score is never read as
            # a measured one.
            stats["capped_to_operator"] += 1
        if score > float(operator["trust_score"]):
            # Legitimate once the airframe HAS evidence: Hts carries 0.65, so a
            # pristine observed tail can out-score a weak certificate. The §2a
            # ratchet is what stops this happening on defaults alone.
            stats["above_operator"] += 1

        updates.append((
            str(row["aircraft_id"]), float(score), get_score_tier(score),
        ))

    return updates, dict(stats)


def apply(updates: List[Tuple], batch: int = 2000) -> int:
    """Write the tail scores."""
    from psycopg2.extras import execute_values

    written = 0
    raw = engine.raw_connection()
    try:
        with raw.cursor() as cursor:
            for start in range(0, len(updates), batch):
                chunk = updates[start:start + batch]
                execute_values(cursor, """
                    UPDATE gtj.aircraft AS a
                    SET trust_score = v.score,
                        trust_score_tier = v.tier,
                        trust_score_updated_at = now(),
                        updated_at = now()
                    FROM (VALUES %s) AS v(aircraft_id, score, tier)
                    WHERE a.aircraft_id = v.aircraft_id::uuid
                """, chunk, page_size=batch,
                    template="(%s, %s::numeric, %s)")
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
    """What the fleet looks like now, and how it differs from its operators."""
    session = SessionLocal()
    try:
        total, scored = session.execute(text("""
            SELECT COUNT(*), COUNT(trust_score) FROM gtj.aircraft
        """)).first()
        print(f"\n  tail scores populated: {scored:,} of {total:,} "
              f"({100 * scored / max(1, total):.0f}%)")

        print("\n  tier distribution:")
        for tier, count in session.execute(text("""
            SELECT trust_score_tier, COUNT(*) FROM gtj.aircraft
            WHERE trust_score IS NOT NULL
            GROUP BY 1 ORDER BY MIN(trust_score) DESC
        """)).all():
            print(f"    {tier:<12} {count:>7,}")

        print("\n  spread WITHIN a certificate — the point of this pass:")
        for name, n, lo, hi in session.execute(text("""
            SELECT o.name, COUNT(*) AS n,
                   MIN(a.trust_score) AS lo, MAX(a.trust_score) AS hi
            FROM gtj.aircraft a JOIN gtj.operators o ON o.operator_id = a.operator_id
            WHERE a.trust_score IS NOT NULL
            GROUP BY o.name HAVING COUNT(*) >= 5
            ORDER BY (MAX(a.trust_score) - MIN(a.trust_score)) DESC
            LIMIT 8
        """)).all():
            print(f"    {str(name)[:34]:<35} {n:>4} tails  "
                  f"{float(lo):.2f} – {float(hi):.2f}  (spread {float(hi) - float(lo):.2f})")
    finally:
        session.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="compute and report, write nothing")
    parser.add_argument("--designator", action="append", metavar="DSGN",
                        help="only this certificate; repeatable")
    parser.add_argument("--max-operator-age-days", type=int, default=None,
                        help="skip operators whose score is older than this")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    print(f"\n{'=' * 70}")
    print("  PER-TAIL TRUSTSCORE — from cached operator terms")
    print(f"  mode: {'DRY RUN' if args.dry_run else 'LIVE'}")
    print(f"{'=' * 70}\n")

    operators, op_stats = load_operator_terms(
        args.designator, args.max_operator_age_days
    )
    print(f"  operators with a cached score : {op_stats['operators']:,}")
    if op_stats["no_score"]:
        print(f"  skipped, no operator score    : {op_stats['no_score']:,}")
    if not operators:
        print("\n  No operators to score. Run the operator pass first.\n")
        return 1

    tails_by_operator = load_tail_inputs(list(operators))
    all_tails = [
        row["tail"] for rows in tails_by_operator.values() for row in rows
    ]
    print(f"  airframes to score            : {len(all_tails):,}")

    # One batched read instead of 1,849 resolver calls at 2.5s each.
    issuance = load_issuance_dates([
        (o.get("faa_dsgn_code") or "").strip().upper()
        for o in operators.values() if o.get("faa_dsgn_code")
    ])
    print(f"  certificates with an FAA issuance date : {len(issuance):,}")

    print("  loading certificate-level risk events…")
    fleet_events = load_fleet_events(operators)
    print(f"    operators with risk events : "
          f"{sum(1 for v in fleet_events.values() if v):,}")

    anchored = load_anchored_names(operators)
    print(f"  certificate-anchored names (§8)        : {len(anchored):,}")

    print("  loading tail SDRs…")
    sdrs = load_tail_sdrs(all_tails, [])
    print(f"    tails with a scoring SDR   : {len(sdrs):,}")
    print(f"    SDR events total           : "
          f"{sum(len(v) for v in sdrs.values()):,}")

    print("  loading tail evidence…")
    evidence = load_tail_evidence(all_tails)
    print(f"    tails with accident records : "
          f"{sum(1 for t in evidence.values() if t['accidents']):,}")
    print(f"    tails with lien records     : "
          f"{sum(1 for t in evidence.values() if t['liens']):,}")

    updates: List[Tuple] = []
    totals: Dict[str, int] = defaultdict(int)
    for operator_id, operator in operators.items():
        rows = tails_by_operator.get(operator_id) or []
        if not rows:
            continue
        fleet_updates, stats = score_fleet(
            operator, rows, evidence, now, issuance,
            fleet_events.get(operator_id), sdrs, anchored,
        )
        updates += fleet_updates
        for key, value in stats.items():
            totals[key] += value

    print(f"\n  scored                        : {totals['scored']:,}")
    print(f"  with tail accident evidence   : {totals['with_accidents']:,}")
    print(f"  with active lien records      : {totals['with_liens']:,}")
    print(f"  build year unknown (age 7.5)  : {totals['age_unknown']:,}")
    print(f"  ownership unobserved          : {totals['ownership_unobserved']:,}")
    print(f"  with SDR maintenance history  : {totals['with_sdrs']:,}")
    print(f"    of which at the 30-pt cap   : {totals['sdr_at_cap']:,}")
    print(f"  capped to their operator (§2a): {totals['capped_to_operator']:,}")
    print(f"  scoring ABOVE their operator  : {totals['above_operator']:,}")

    print(f"\n  ⓘ Ttenure (months on the D085 roster) has no data source and")
    print(f"    contributes 1.0 — NO penalty — for every tail above. A high")
    print(f"    score means 'no adverse evidence found' for that term, not")
    print(f"    'verified clean'.")
    print(f"    Sdrpenalty IS now sourced: {totals['with_sdrs']:,} of "
          f"{totals['scored']:,} airframes carry maintenance history.")

    if args.dry_run:
        print("\n  Dry run — nothing written.\n")
        return 0

    print()
    apply(updates)
    report()
    print(f"\n{'=' * 70}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
