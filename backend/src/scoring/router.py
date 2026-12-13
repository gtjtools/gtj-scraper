# src/scoring/router.py
import os
import json
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import UUID4
from datetime import datetime, timedelta
from decimal import Decimal
from src.scoring.schemas import NTSBQueryRequest, ScoreCalculationResponse
from src.scoring.service import ScoringService
from src.scoring.ucc_service import UCCVerificationService
from src.scoring.faa_enforcement_service import FAAEnforcementService
from src.scoring.dot_enforcement_service import DOTEnforcementService
from src.trustscore import adapter_v5, narrative_v5
from src.trustscore.calculator_v5 import calculate_trust_score as calculate_trust_score_v5

# Algorithm v3 — superseded by v5.0. TrustScoreCalculator is still imported for
# its get_score_tier helper; FleetScoreData/TailScoreData are no longer
# constructed. Re-enable together with the commented v3 block below to roll back.
from src.trustscore.calculator import (
    TrustScoreCalculator,
    # FleetScoreData,
    # TailScoreData,
)
from src.trustscore.llm_client import LLMClient, LLMProvider
from src.common.dependencies import get_db
from src.auth.service import authentication
from src.common.error import HTTPError
from src.common.models import Operator, TrustScore
from src.common.constants import UCC_READY_STATES
from src.hatchet_client import hatchet
from src.workflows.batch_verify_workflow import batch_verify_workflow

# Directory for storing verification results
VERIFICATION_RESULTS_DIR = os.path.join(os.path.dirname(__file__), "../../data/temp")
os.makedirs(VERIFICATION_RESULTS_DIR, exist_ok=True)

scoring_router = APIRouter()

# Special operator state mappings (for testing specific flows)
OPERATOR_STATE_OVERRIDES = {
    "Aero Air LLC": "Oregon",
}

# Test filter for batch verification - only process these operators
# Set to None or empty list to process all operators matching state filter
# Example: ["GO FLY LLC.", "Another Operator"]
# BATCH_TEST_OPERATORS = ["GO FLY LLC."]  # Set to None to disable filter
BATCH_TEST_OPERATORS = None


def save_trust_score_to_supabase(
    operator_name: str,
    trust_score_result: dict,
    ntsb_result: dict,
    ucc_result: dict,
    argus_rating: str = None,
    wyvern_rating: str = None,
    document_analyses: list = None,
) -> bool:
    """
    Save trust score results to Supabase database.
    Updates gtj.operators and creates record in gtj.trust_scores.

    Args:
        operator_name: Name of the operator
        trust_score_result: TrustScore calculation result
        ntsb_result: NTSB query result
        ucc_result: UCC verification result
        argus_rating: ARGUS certification rating
        wyvern_rating: Wyvern certification rating
        document_analyses: AI-generated document summaries (NTSB PDFs, etc.)

    Returns:
        True if saved successfully, False otherwise
    """
    from src.common.config import SessionLocal

    db = SessionLocal()
    try:
        # Find the operator
        operator = db.query(Operator).filter(Operator.name == operator_name).first()

        # Same DBA fallback as the scoring flow: a score computed under a
        # historical or newer trade name must still attach to its certificate's
        # operator row. Without this the score is computed, returned to the
        # caller, and then silently discarded.
        if not operator:
            from src.common.entity_resolution import resolve_certificate

            resolved = resolve_certificate(operator_name)
            if resolved:
                operator = (
                    db.query(Operator)
                    .filter(Operator.faa_dsgn_code == resolved)
                    .first()
                )
                if operator:
                    print(
                        f"  ✓ '{operator_name}' resolved via certificate "
                        f"{resolved} to '{operator.name}'"
                    )

        if not operator:
            print(f"  ⚠️  Operator '{operator_name}' not found in gtj.operators table")
            return False

        # Extract scores from trust_score_result
        overall_score = trust_score_result.get("trust_score", 0)
        fleet_score = trust_score_result.get("fleet_score", overall_score)
        tail_score = trust_score_result.get("tail_score", 100)
        operator_score = trust_score_result.get("operator_score", 100)
        confidence_score = trust_score_result.get("confidence_score", 0.8)

        # Extract financial score from fleet_breakdown final_score
        fleet_breakdown = trust_score_result.get("fleet_breakdown", {})
        financial_score = fleet_breakdown.get("final_score", 100)

        # Update operator's trust_score
        operator.trust_score = Decimal(str(overall_score))
        operator.trust_score_updated_at = datetime.utcnow()

        # Update rating_tiers with overall tier string (e.g. "Pinnacle", "Benchmark")
        score_tier = trust_score_result.get(
            "score_tier", TrustScoreCalculator.get_score_tier(overall_score)
        )
        operator.rating_tiers = score_tier

        # Build comprehensive factors JSON
        factors = {
            "ntsb": {
                "score": ntsb_result.get("score", 100),
                "total_incidents": ntsb_result.get("total_incidents", 0),
                "incidents": ntsb_result.get("incidents", []),
            },
            "ucc": {
                "status": ucc_result.get("status", "unknown"),
                "states_processed": ucc_result.get("states_processed", 0),
                "visited_states": ucc_result.get("visited_states", []),
            },
            "scores": {
                "fleet_score": fleet_score,
                "tail_score": tail_score,
                "operator_score": operator_score,
                "raw_combined_score": trust_score_result.get("raw_combined_score", 0),
                "score_tier": trust_score_result.get("score_tier", "Unknown"),
            },
            "fleet_breakdown": fleet_breakdown,
            "tail_breakdown": trust_score_result.get("tail_breakdown", {}),
            "certifications": {
                "argus_rating": argus_rating,
                "wyvern_rating": wyvern_rating,
            },
            "ai_insights": trust_score_result.get("ai_insights", None),
            # v5.0 §9 Risk Audit: the executive narrative plus the six
            # traffic-light category flags. Stored under its own key rather
            # than reusing `ai_insights`, which held v3's free-text insight and
            # has a different shape — a reader must be able to tell which
            # algorithm produced what.
            "risk_audit": trust_score_result.get("risk_audit", None),
            "document_analyses": document_analyses or [],
        }

        # `factors` is jsonb, so one non-serializable value anywhere in this
        # tree aborts the INSERT — and because the score is printed before it
        # is saved, the console reports success while the row never lands.
        # That cost three rescore runs: NTSB fallback events carried datetime
        # event_dates and every save raised
        # "Object of type datetime is not JSON serializable".
        #
        # Normalized through json here rather than trusting every upstream
        # producer: the pipelines feeding this dict are many and change often,
        # and a dropped score is far worse than a date rendered as a string.
        factors = json.loads(json.dumps(factors, default=str))

        # Create trust_scores record with enriched data
        trust_score_record = TrustScore(
            operator_id=operator.operator_id,
            overall_score=Decimal(str(overall_score)),
            safety_score=Decimal(str(fleet_score)),
            financial_score=Decimal(str(financial_score)),
            regulatory_score=Decimal(str(operator_score)),
            aog_score=Decimal(str(100)),  # Default, no AOG data yet
            factors=factors,
            # Read from the result rather than hardcoded, so the stored version
            # always matches the engine that produced the score.
            version=trust_score_result.get("algorithm_version", "3.0"),
            expires_at=datetime.utcnow() + timedelta(days=30),
            confidence_level=Decimal(str(confidence_score)),
        )

        db.add(trust_score_record)
        db.commit()

        print(
            f"  ✓ Saved trust score {overall_score} for {operator_name} to gtj.operators and gtj.trust_scores"
        )
        return True

    except Exception as e:
        # Full traceback, not just str(e). A StatementError renders as the
        # whole INSERT, which buried the one line that mattered
        # ("Object of type datetime is not JSON serializable") and left three
        # rescore runs looking successful while nothing persisted.
        import traceback

        print(f"  ❌ Error saving to Supabase for {operator_name}: "
              f"{type(e).__name__}: {str(e)[:200]}")
        traceback.print_exc()
        db.rollback()
        return False
    finally:
        db.close()


@scoring_router.post(
    "/scoring/run-score/{operator_id}",
    response_model=ScoreCalculationResponse,
    summary="Run score calculation for an operator",
    description="Calculate operator score based on NTSB incident data and other factors.",
    response_description="Calculated score with incident details",
    tags=["scoring"],
)
async def run_score_calculation(
    operator_id: UUID4, db: Session = Depends(get_db), auth=Depends(authentication)
):
    """
    Run complete score calculation for an operator.

    This endpoint:
    1. Retrieves operator information from the database
    2. Queries NTSB database for incident history
    3. Calculates a score based on incident data
    4. Returns the score along with incident details

    Args:
        operator_id: UUID of the operator to score

    Returns:
        ScoreCalculationResponse: Calculated score and incident data

    Raises:
        HTTPException: If operator not found or NTSB API fails
    """
    try:
        scoring_service = ScoringService(db)
        result = await scoring_service.run_score_calculation(operator_id)
        return result
    except HTTPError as e:
        raise HTTPException(status_code=400, detail=str(e.detail))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@scoring_router.get(
    "/scoring/health",
    summary="Health check for scoring service",
    description="Check if the scoring service is operational",
    tags=["scoring"],
)
async def scoring_health_check():
    """
    Health check endpoint for scoring service.

    Returns:
        dict: Service status
    """
    return {
        "status": "healthy",
        "service": "scoring",
        "ntsb_api_url": "https://data.ntsb.gov/carol-main-public/api/Query/Main",
    }


@scoring_router.post(
    "/scoring/query-ntsb",
    summary="Query NTSB database by operator name",
    description="Directly query NTSB database for incidents by operator name without authentication",
    response_description="NTSB incidents and calculated score",
    tags=["scoring"],
)
async def query_ntsb_by_name(operator_name: str):
    """
    Query NTSB database directly by operator name.

    This is a simplified endpoint that doesn't require authentication
    or database operator creation. It directly queries the NTSB API.

    Args:
        operator_name: Name of the operator to search for

    Returns:
        ScoreCalculationResponse: Score and incident details

    Raises:
        HTTPException: If NTSB API query fails
    """
    try:
        from src.scoring.service import NTSBService

        # Query NTSB directly
        print(f"\n{'='*80}")
        print(f"QUERYING NTSB FOR OPERATOR: {operator_name}")
        print(f"{'='*80}")

        ntsb_data = await NTSBService.query_ntsb_incidents(operator_name)

        print(f"\nNTSB Response Type: {type(ntsb_data)}")
        print(
            f"NTSB Response Keys: {ntsb_data.keys() if isinstance(ntsb_data, dict) else 'Not a dict'}"
        )
        print(f"\n{'='*80}")
        print(f"FULL NTSB RESPONSE DATA:")
        print(f"{'='*80}")

        import json

        print(json.dumps(ntsb_data, indent=2, default=str))

        print(f"\n{'='*80}")

        # Parse incidents
        incidents = NTSBService.parse_ntsb_response(ntsb_data)
        print(f"\nParsed {len(incidents)} incidents")

        print(f"\n{'='*80}")
        print(f"PARSED INCIDENTS:")
        print(f"{'='*80}")
        import json

        for i, incident in enumerate(incidents, 1):
            print(f"\nIncident {i}:")
            print(json.dumps(incident.dict(), indent=2, default=str))

        # Calculate simple score based on incidents
        total_incidents = len(incidents)

        # Simple scoring: 100 - (incidents * 5), minimum 0
        ntsb_score = max(0, 100 - (total_incidents * 5))

        print(f"\n{'='*80}")
        print(f"FINAL CALCULATION:")
        print(f"{'='*80}")
        print(f"Total Incidents: {total_incidents}")
        print(f"NTSB Score: {ntsb_score}")
        print(f"{'='*80}\n")

        return ScoreCalculationResponse(
            operator_id=None,  # No operator in database
            operator_name=operator_name,
            ntsb_score=ntsb_score,
            total_incidents=total_incidents,
            incidents=incidents,
            calculated_at=datetime.now().isoformat(),
        )

    except HTTPError as e:
        print(f"HTTPError: {e.detail}")
        raise HTTPException(status_code=400, detail=str(e.detail))
    except Exception as e:
        print(f"Exception: {type(e).__name__}: {str(e)}")
        import traceback

        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@scoring_router.post(
    "/scoring/start-session",
    summary="Start a Browserbase session for live viewing",
    description="Create a Browserbase session and return the live view URL immediately",
    tags=["scoring"],
)
async def start_browserbase_session(operator_name: str):
    """
    Start a Browserbase session for live viewing.
    Returns the session URL immediately so user can watch live.
    """
    try:
        from browserbase import Browserbase
        import os

        browserbase_api_key = os.getenv("BROWSERBASE_API_KEY")
        browserbase_project_id = os.getenv("BROWSERBASE_PROJECT_ID")

        if not browserbase_api_key or not browserbase_project_id:
            raise HTTPException(
                status_code=500, detail="Browserbase credentials not configured"
            )

        # Create session
        bb = Browserbase(api_key=browserbase_api_key)
        session = bb.sessions.create(project_id=browserbase_project_id, proxies=False)

        session_id = session.id

        # Get the debugger fullscreen URL for iframe embedding
        live_view_links = bb.sessions.debug(session_id)
        debugger_fullscreen_url = live_view_links.debugger_fullscreen_url

        print(f"✓ Browserbase session created: {session_id}")
        print(f"✓ Live view URL: {debugger_fullscreen_url}")

        return {
            "session_id": session_id,
            "live_view_url": debugger_fullscreen_url,
            "connect_url": session.connect_url,
            "operator_name": operator_name,
        }

    except Exception as e:
        print(f"❌ Error creating session: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Failed to create session: {str(e)}"
        )


@scoring_router.post(
    "/scoring/full-scoring-flow",
    summary="Run full scoring flow (NTSB + UCC) for an operator",
    description="Execute complete scoring workflow: Query NTSB incident database and verify UCC filings",
    tags=["scoring"],
)
async def full_scoring_flow(
    operator_name: str, faa_state: str, state: str = None, session_id: str = None
):
    """
    Run full scoring flow including NTSB and UCC checks.

    This endpoint:
    1. Queries NTSB database for incident history
    2. Verifies UCC filings using Browserbase (with optional existing session)
    3. Uses faa_state as fallback if no filings found in NTSB-based states
    4. Returns combined scoring results

    Args:
        operator_name: Name of the operator to verify
        faa_state: FAA state code (2-letter abbreviation) from database - used as fallback
        state: Optional state code for UCC search override
        session_id: Optional existing Browserbase session ID

    Returns:
        Combined scoring results with NTSB and UCC data
    """
    try:
        from src.scoring.service import NTSBService

        # Check for operator-specific state overrides
        if state is None and operator_name in OPERATOR_STATE_OVERRIDES:
            state = OPERATOR_STATE_OVERRIDES[operator_name]
            print(f"📍 Using operator-specific state override: {state}")

        print(f"\n{'='*80}")
        print(f"FULL SCORING FLOW FOR: {operator_name}")
        if state:
            print(f"State: {state}")
        else:
            print("State: Will be determined from NTSB results")
        if session_id:
            print(f"Using existing session: {session_id}")
        print(f"{'='*80}\n")

        # The operator's fleet, resolved once and used by both the NTSB and
        # SDRS lookups below. Neither is reliable keyed to a company name
        # alone: NTSB files an accident against the operator name of the day,
        # so a rebranded operator reads clean, and SDRS reports are routinely
        # filed with a blank or mistyped N-number (§11.2, §11.4).
        fleet_tails = adapter_v5.fetch_fleet_tails(operator_name)
        fleet_tail_numbers = [entry["tail_number"] for entry in fleet_tails]
        if fleet_tail_numbers:
            print(f"  fleet: {len(fleet_tail_numbers)} tail(s) on the certificate")

        # Step 1: Query NTSB
        print("Step 1: Querying NTSB database...")
        ntsb_error = None
        ntsb_fallback_used = False
        cached_accidents = []
        document_analyses = []
        try:
            ntsb_data = await NTSBService.query_ntsb_incidents(operator_name)
            incidents = NTSBService.parse_ntsb_response(ntsb_data)

            # Also search by registration number. The name query above can
            # miss an accident entirely — it is an exact match against a
            # free-text field recorded at filing time — so this is the
            # reliable path, not a supplement. Deduplicated by event id.
            if fleet_tail_numbers:
                tail_rows = await NTSBService.query_ntsb_by_tail_numbers(
                    fleet_tail_numbers
                )
                if tail_rows:
                    tail_incidents = NTSBService.parse_ntsb_response(
                        {"Results": tail_rows}
                    )
                    seen = {
                        inc.event_id for inc in incidents if inc.event_id
                    }
                    added = [
                        inc for inc in tail_incidents
                        if inc.event_id and inc.event_id not in seen
                    ]
                    if added:
                        print(
                            f"  + {len(added)} incident(s) found by tail number "
                            f"that the operator-name search missed"
                        )
                    incidents = incidents + added

            total_incidents = len(incidents)
            ntsb_score = max(0, 100 - (total_incidents * 5))
            print(
                f"✓ NTSB check complete: {total_incidents} incidents found, score: {ntsb_score}"
            )

            # Analyze downloaded NTSB PDFs with AI
            pdf_folder = ntsb_data.get("_pdf_folder", "")
            if pdf_folder:
                print("Step 1b: Analyzing NTSB report PDFs with AI...")
                try:
                    document_analyses = await NTSBService.analyze_downloaded_pdfs(
                        pdf_folder, operator_name
                    )
                    successful = sum(
                        1 for d in document_analyses if d.get("status") == "success"
                    )
                    print(
                        f"✓ Document analysis complete: {successful}/{len(document_analyses)} analyzed"
                    )
                except Exception as e:
                    print(f"⚠️  Document analysis failed: {e}")

        except Exception as e:
            ntsb_error = str(e)
            print(f"⚠️  NTSB check failed: {ntsb_error}")
            # NOT a perfect score.
            #
            # This block used to set ntsb_score = 100.0 and carry on, which
            # turned an outage into a clean safety record. Measured during the
            # 2026-11-20 CAROL outage (HTTP 500 on every query): operators
            # scored while NTSB was unreachable came out Pinnacle, including
            # one carrying a fatal accident with 7 aboard.
            #
            # 100 is now reserved for "queried, nothing found". An
            # unreachable source yields None, and `safety_sources_queried`
            # below makes the v5.0 flag read GREY (not assessed) rather than
            # GREEN. The absence of evidence must not read as evidence of
            # absence.
            ntsb_data = {"Results": []}
            incidents = []
            total_incidents = 0
            ntsb_score = None

            # FALL BACK TO THE BULK EXPORT before giving up.
            #
            # NTSB publishes the whole dataset as an Access database at
            # data.ntsb.gov/avdata, loaded into gtj.ntsb_incidents by
            # scripts/ingest_ntsb_bulk.py. It stayed up throughout the
            # 2026-11-20 CAROL outage, which is exactly when it is wanted.
            #
            # If the cache answers, safety IS assessed — just from a snapshot
            # rather than live, so `safety_sources_queried` stays True below.
            # If it does not, the GREY flag and the confidence penalty stand.
            # Matched by tail AND by operator. Tail alone was hiding 219 of
            # the 237 accidents already attributed to an operator in this
            # table — those with no registration, or whose tail has since left
            # the fleet. Westwind Helicopters scored 100.00 while holding a
            # 2017 fatal accident for exactly this reason.
            cached_operator_id = adapter_v5.resolve_operator_id(operator_name)
            cached_accidents = adapter_v5.fetch_cached_accidents(
                fleet_tail_numbers,
                operator_id=cached_operator_id,
            ) if (fleet_tail_numbers or cached_operator_id) else []
            # THE FALLBACK ANSWERED vs THE FALLBACK FOUND SOMETHING.
            #
            # These are different facts and conflating them is a bug in both
            # directions. This used to set ntsb_fallback_used only when rows
            # came back, so an operator with a GENUINELY clean record was
            # indistinguishable from one we could not assess: 1KHomes, 24/7
            # Jet, 26 North, 3d Jets and 3DI all have small clean fleets, all
            # returned 0 rows, and all reported "ntsb: 500" and went to the
            # retry queue forever.
            #
            # The honest test is whether the SNAPSHOT WAS QUERYABLE. It is a
            # local table — 32,119 rows through 2026-11-30 — so if the query
            # ran, safety was assessed, and zero rows is the real answer.
            #
            # snapshot_queried is therefore True whenever we had something to
            # query BY (a tail or an operator id) and the read did not raise.
            # An operator with neither is genuinely unassessable and keeps its
            # GREY flag — which is the §3a protection, preserved.
            # A FLEET is what makes the snapshot a real answer.
            #
            # An operator_id alone is NOT enough. gtj.ntsb_incidents.operator_id
            # is populated on a minority of rows, so for an operator with no
            # aircraft the "query" can only ever return nothing — there is no
            # tail to match and almost certainly no operator link either. That
            # is not a clean record, it is an absence of data.
            #
            # Measured: 1KHomes, LLC has 0 aircraft and no certificate. Treating
            # its empty result as assessed moved it from 84.21 to 98.87 —
            # straight into Pinnacle on no evidence whatsoever. 103 of 1,955
            # operators have no tails, so this would have minted Pinnacle scores
            # across all of them.
            #
            # Requiring a tail keeps the §3a contract: evidence we could have
            # found and did not is a finding; evidence we could never have
            # found is a gap.
            snapshot_queried = bool(fleet_tail_numbers)
            if cached_accidents:
                print(f"  → Falling back to the NTSB bulk snapshot: "
                      f"{len(cached_accidents)} accident record(s)")
                ntsb_fallback_used = True
                total_incidents = len(cached_accidents)
            elif snapshot_queried:
                print("  → NTSB bulk snapshot queried: no accident records "
                      "for this certificate or its fleet")
                ntsb_fallback_used = True
                total_incidents = 0
            else:
                print("  → Safety cannot be assessed; flagging as NOT ASSESSED")

        # Step 2: Verify UCC filings
        print("\nStep 2: Verifying UCC filings with Browserbase...")
        ucc_error = None
        try:
            ucc_service = UCCVerificationService()
            # Pass raw NTSB results (Results array) to UCC service, not parsed incidents
            ntsb_results = ntsb_data.get("Results", [])
            ucc_data = await ucc_service.verify_ucc_filings_with_session(
                operator_name,
                ntsb_results,
                faa_state,
                state,
                session_id,
                UCC_READY_STATES,
            )
            print(f"✓ UCC check complete: {ucc_data.get('status')}")
        except Exception as e:
            ucc_error = str(e)
            print(f"⚠️  UCC check failed: {ucc_error}")
            print("  → Continuing with default values (no UCC data)")
            ucc_data = {
                "status": "failed",
                "error": ucc_error,
                "visited_states": [],
                "states_processed": 0,
            }

        # Step 3: Calculate TrustScore using gathered data
        print("\nStep 3: Calculating TrustScore...")
        trust_score_error = None

        try:
            # Extract UCC filings from the verification result
            ucc_filings = []
            visited_states = ucc_data.get("visited_states", [])
            for state_result in visited_states:
                if state_result.get("flow_used") and state_result.get("flow_result"):
                    flow_result = state_result["flow_result"]
                    # Use normalized_filings instead of raw filings
                    normalized_filings = flow_result.get("normalized_filings", [])
                    for filing in normalized_filings:
                        ucc_filings.append(
                            {
                                "file_number": filing.get("file_number", "Unknown"),
                                "status": filing.get("status", "Unknown"),
                                "filing_date": filing.get("filing_date", "Unknown"),
                                "lapse_date": filing.get("lapse_date", "Unknown"),
                                "lien_type": filing.get("lien_type", "Unknown"),
                                "debtor": filing.get("debtor", "Unknown"),
                                "secured_party": filing.get("secured_party", None),
                                "collateral": filing.get("collateral", None),
                                "state": state_result.get("state", "Unknown"),
                            }
                        )

            # Convert NTSB incidents to dict format for TrustScore calculator (Algorithm v3)
            fleet_events = [incident.dict() for incident in incidents]

            # The bulk-snapshot fallback, when CAROL was unreachable. Already
            # in the shape split_fleet_events expects, so no mapping needed.
            if cached_accidents:
                fleet_events = fleet_events + cached_accidents
            ntsb_incidents_dict = fleet_events  # Keep reference for result output

            # Query FAA enforcement actions and append to fleet events
            print("Step 3a: Querying FAA enforcement actions...")
            faa_events = FAAEnforcementService.query_actions_as_fleet_events(operator_name)
            if faa_events:
                fleet_events = fleet_events + faa_events
                print(f"  ✓ Found {len(faa_events)} FAA enforcement action(s)")
            else:
                print("  ✓ No FAA enforcement actions found")

            # Query FAA SDRS and append to fleet events.
            #
            # This endpoint has never scored SDRs — fleet_events carried only
            # NTSB and FAA enforcement — so Sdrfleet was always zero here,
            # even though the term is implemented and the batch workflow feeds
            # it. Maintenance deterioration is §4.1's second safety input and
            # the one that catches risk never reaching NTSB.
            #
            # Tails AND serials are passed: a report filed with a blank or
            # mistyped N-number is matched on its serial instead, qualified by
            # aircraft type (§11.4).
            print("Step 3b: Querying FAA SDRS...")
            try:
                from src.scoring.sdrs_service import SDRSService

                sdr_events = await SDRSService.query_as_fleet_events(
                    operator_name,
                    tail_numbers=fleet_tail_numbers or None,
                    fleet_serials=fleet_tails or None,
                )
                if sdr_events:
                    fleet_events = fleet_events + sdr_events
                    by_serial = sum(
                        1 for event in sdr_events
                        if event.get("sdr_matched_by") == "serial"
                    )
                    note = f" ({by_serial} matched by serial)" if by_serial else ""
                    print(f"  ✓ Found {len(sdr_events)} SDR(s){note}")
                else:
                    print("  ✓ No SDRs found")
            except Exception as exc:
                # Additive source: its absence must leave the score exactly as
                # it would have been, never fail the run.
                print(f"  ⚠ SDRS unavailable: {exc}")

            # Fetch operator data from database to get business_started_date
            from src.common.models import Operator
            from src.common.config import SessionLocal

            operator_age_years = 10.0  # Default fallback
            # True until a real date is read below. §3 wants years since
            # certificate issuance; business_started_date is the nearest
            # thing we hold, and 47% of operators lack even that.
            certificate_age_is_estimated = True
            fleet_size = 1  # Default fallback
            argus_rating = None  # Default fallback
            certificate_designator = None  # Resolved from gtj.operators below
            wyvern_rating = None  # Default fallback

            # `db` is bound before the try so the finally can always close it:
            # if SessionLocal() itself raises, there is nothing to close, and if
            # the query raises, the session must still be returned to the pool.
            db = None
            try:
                db = SessionLocal()
                operator = (
                    db.query(Operator).filter(Operator.name == operator_name).first()
                )

                # The caller may have used a name the operator no longer trades
                # under — or a newer one than gtj.operators records. An exact
                # match then misses, and everything downstream silently
                # degrades: certificate_designator falls back to the raw string,
                # fleet_size stays 0, and the result is not saved at all.
                #
                # Resolve through the DBA array instead: find the certificate
                # this name belongs to (§8), then the operator row holding that
                # designator. Costs one extra query only when the direct match
                # has already failed.
                if not operator:
                    from src.common.entity_resolution import resolve_certificate

                    resolved = resolve_certificate(operator_name)
                    if resolved:
                        operator = (
                            db.query(Operator)
                            .filter(Operator.faa_dsgn_code == resolved)
                            .first()
                        )
                        if operator:
                            print(
                                f"✓ '{operator_name}' resolved via certificate "
                                f"{resolved} to '{operator.name}'"
                            )
                        else:
                            print(
                                f"⚠️  '{operator_name}' maps to certificate {resolved}, "
                                f"but no gtj.operators row carries that designator"
                            )

                if operator:
                    # PRECEDENCE: observed certificate issuance, THEN business
                    # registration, THEN the 10.0 default.
                    #
                    # §3 asks for years since the CERTIFICATE was issued.
                    # business_started_date is when the company was founded —
                    # the nearest thing we used to hold, but not the same
                    # thing, and absent for 838 of 1,767 certificated
                    # operators. Every one of those scored on the hardcoded
                    # 10.0 below, and Agecert drives Cs, which multiplies the
                    # entire composite.
                    #
                    # The FAA 14 CFR Search export supplies a real issuance
                    # date for 1,823 certificates, so it is preferred over
                    # both. Measured on the 804 date-less operators it covers:
                    # 636 are older than the assumption and gain at most ~1
                    # point (maturity saturates), while 168 are younger and
                    # fall — up to ~27 points at 1.4 years. That fall is the
                    # correction, not a regression: a young certificate was
                    # being scored as a mature one.
                    from src.common.entity_resolution import (
                        resolve_certificate_age_years,
                    )

                    observed_age, _ = resolve_certificate_age_years(
                        operator_name, certificate_designator or ""
                    )
                    if observed_age is not None:
                        operator_age_years = observed_age
                        certificate_age_is_estimated = False
                        print(
                            f"✓ Certificate age from FAA issuance date: "
                            f"{operator_age_years} years"
                        )
                    elif operator.business_started_date:
                        years_diff = (
                            datetime.now() - operator.business_started_date
                        ).days / 365.25
                        operator_age_years = round(years_diff, 1)
                        # Still business registration rather than certificate issuance,
                        # but it is an observed date rather than an invented one.
                        certificate_age_is_estimated = False
                        print(
                            f"✓ Operator age calculated: {operator_age_years} years (started: {operator.business_started_date})"
                        )
                    else:
                        print(
                            f"⚠️  No business_started_date found for operator, using default: {operator_age_years} years"
                        )

                    # Fetch ARGUS and Wyvern ratings
                    argus_rating = operator.argus_rating
                    wyvern_rating = operator.wyvern_rating
                    # §8: anchor to the immutable 4-char FAA certificate ID.
                    certificate_designator = operator.faa_dsgn_code
                    print(
                        f"✓ ARGUS rating: {argus_rating or 'None'}, Wyvern rating: {wyvern_rating or 'None'}"
                    )
                else:
                    print(f"⚠️  Operator not found in database, using default values")

            except Exception as e:
                print(f"⚠️  Error fetching operator data: {e}, using default values")
            finally:
                # Previously `db.close()` was the last statement inside the try,
                # so any exception above it leaked the connection for the life of
                # the process. With pool_size=5 + max_overflow=10, fifteen such
                # failures exhausted the pool and every later save timed out
                # ("QueuePool limit of size 5 overflow 10 reached").
                if db is not None:
                    db.close()

            # ─── Algorithm v3 (superseded by v5.0) ───────────────────────────
            # fleet_data = FleetScoreData(
            #     operator_name=operator_name,
            #     operator_age_years=operator_age_years,
            #     fleet_size=fleet_size,
            #     fleet_events=fleet_events,
            #     ucc_filings=ucc_filings,
            #     argus_rating=argus_rating,
            #     wyvern_rating=wyvern_rating,
            #     bankruptcy_history=None,
            # )
            #
            # tail_data = TailScoreData(
            #     aircraft_age_years=5.0,
            #     operator_name=operator_name,
            #     registered_owner=operator_name,
            #     fractional_owner=False,
            #     tail_events=fleet_events,   # BUG: fleet-wide list as tail events
            # )
            #
            # try:
            #     llm_client = LLMClient(provider=LLMProvider.OPENROUTER)
            #     calculator = TrustScoreCalculator(llm_client=llm_client)
            # except Exception as e:
            #     calculator = TrustScoreCalculator(llm_client=None)
            #
            # trust_score_result = await calculator.calculate_trust_score(
            #     fleet_data, tail_data
            # )
            # ─────────────────────────────────────────────────────────────────

            # ─── FAA AIDS (§2-4 of the Operator Score Bot spec) ──────────────
            #
            # AIDS records events BELOW the NTSB accident threshold — blown
            # tyres, ramp strikes, gear collapses — so most of this is net-new
            # evidence rather than a second copy of the CAROL result.
            #
            # Placed HERE, not beside the CAROL assembly above, because Gate 3
            # needs `certificate_designator`, which is only resolved from
            # gtj.operators at the ARGUS/Wyvern lookup a few lines up.
            #
            # Gate 2 runs FIRST and is not optional: an accident serious enough
            # for the NTSB is also logged by the FAA, and 21,632 of our 55,278
            # AIDS rows carry an NTSB cross-reference. Scoring both copies
            # would charge the operator twice for one event.
            #
            # NOTE ON GATE 1: it is deliberately NOT applied to this path. The
            # recycled-N-number failure comes from joining an accident to a
            # fleet BY TAIL; the CAROL query here matches on
            # AviationOperation.OperatorName, and AIDS rows are reached by the
            # operator's own certificate designator. Neither can pick up
            # another operator's airframe, so there is no identity to verify —
            # and CAROL's case-list response carries no serial, make or
            # category to verify against in any case.
            aids_merged = aids_scored = aids_tier0 = aids_prior = 0
            try:
                from src.trustscore import aids_gates, attribution

                # Resolve the operator id here rather than reusing
                # `cached_operator_id`: that name is assigned INSIDE the
                # CAROL-failure except block, so on the normal path — the one
                # this code mostly runs on — it does not exist at all and
                # referencing it raises NameError. resolve_operator_id is a
                # single indexed lookup and returns None on an ambiguous name.
                aids_operator_id = adapter_v5.resolve_operator_id(operator_name)
                aids_rows = (
                    aids_gates.load_aids_for_operators([str(aids_operator_id)])
                    if aids_operator_id else {}
                )
                aids_events = next(iter(aids_rows.values()), [])

                if aids_events:
                    fleet_events, net_new, aids_merged = (
                        aids_gates.reconcile_with_ntsb(aids_events, fleet_events)
                    )

                    for aids_event in net_new:
                        status, basis = attribution.gate_operator_attribution(
                            {"oper_cert_num": None,
                             "oper_code": aids_event.get("aids_operator_code"),
                             "event_date": aids_event.get("event_date")},
                            {"certificate_number": certificate_designator,
                             "certificate_issue_date": None},
                        )
                        # A proven prior-operator event contributes 0.0 to the
                        # certificate and is stripped from the payload. The
                        # airframe still carries it — see the tail pass.
                        if status not in attribution.OPERATOR_SCOREABLE:
                            aids_prior += 1
                            continue

                        points, tier, reason = aids_gates.aids_event_points(
                            aids_event, for_hull=False, attribution_status=status,
                        )
                        # Tier 0 is normal operations or an act of God. It
                        # contributes nothing AND is omitted entirely, so it can
                        # never degrade Primary Flight Safety from GREEN.
                        if tier == 0 or points <= 0.0:
                            aids_tier0 += 1
                            continue

                        aids_scored += 1
                        fleet_events.append({
                            **aids_event,
                            "severity": points,
                            "aids_tier": tier,
                            "aids_tier_reason": reason,
                            "attribution_status": status,
                            "attribution_basis": basis,
                        })

                    print(f"  ✓ FAA AIDS: {aids_merged} merged with a CAROL "
                          f"record, {aids_scored} net-new scored, "
                          f"{aids_tier0} Tier 0 exempt, {aids_prior} prior-operator")
            except Exception as exc:
                # A missing AIDS table or a bad row must not fail the score.
                # The register is supplementary; CAROL and FAA enforcement
                # remain the primary safety inputs.
                print(f"  ⚠️  FAA AIDS lookup failed, continuing without it: {exc}")

            # Algorithm v5.0 (TrustScore Algorithm v5.0.docx).
            operator_v5 = adapter_v5.build_operator_data(
                operator_name=operator_name,
                certificate_designator=certificate_designator,
                certificate_age_years=operator_age_years,
                certificate_age_is_estimated=certificate_age_is_estimated,
                # fleet_size omitted: the adapter counts active tails from
                # gtj.aircraft. The local `fleet_size = 1` above is a v3
                # leftover and must not be passed through.
                fleet_events=fleet_events,
                ucc_filings=ucc_filings,
                # An NTSB outage must read NOT ASSESSED, never clean. Without
                # this the flag layer is told the source answered and an empty
                # result becomes affirmative evidence of a clean record — see
                # the except block above.
                safety_sources_queried=(ntsb_error is None or ntsb_fallback_used),
            )

            # This endpoint scores an operator, not a specific airframe, so no
            # tail events are supplied. Iht carries a 5x multiplier (§5.3);
            # passing the fleet-wide list here was the v3 bug.
            tail_v5 = adapter_v5.build_tail_data(tail_number="")

            trust_score_result = calculate_trust_score_v5(operator_v5, tail_v5)

            gaps = adapter_v5.missing_inputs(operator_v5, tail_v5)
            if gaps:
                print(f"ⓘ v5.0 inputs defaulted ({len(gaps)}):")
                for gap in gaps:
                    print(f"    - {gap}")

            print(
                f"✓ TrustScore calculated (v5.0): {trust_score_result['trust_score']} "
                f"({trust_score_result['tier']})"
            )

            # §9 Risk Audit narrative. Strictly read-only: it consumes the
            # score above and cannot alter it, and returns None on any failure.
            try:
                llm_client = LLMClient(provider=LLMProvider.OPENROUTER)
            except Exception as e:
                print(f"⚠️  LLM unavailable, skipping narrative: {e}")
                llm_client = None

            narrative = await narrative_v5.generate_narrative(
                operator_v5, tail_v5, trust_score_result,
                llm_client=llm_client, missing_inputs=gaps,
            )
            if narrative:
                trust_score_result["risk_audit"] = {
                    "narrative": narrative["narrative"],
                    "flags": narrative["flags"],
                }
                print(f"✓ Risk audit narrative generated ({len(narrative['narrative'])} chars)")

        except Exception as e:
            trust_score_error = str(e)
            print(f"⚠️  TrustScore calculation failed: {trust_score_error}")
            print(f"  → Using fallback calculation based on NTSB score: {ntsb_score}")
            # Set default values
            ntsb_incidents_dict = (
                [incident.dict() for incident in incidents] if incidents else []
            )
            argus_rating = None
            wyvern_rating = None
            # Use NTSB score as fallback trust score if available
            fallback_score = ntsb_score if ntsb_score is not None else 50.0
            trust_score_result = {
                "trust_score": fallback_score,
                "fleet_score": fallback_score,
                "tail_score": fallback_score,
                "error": trust_score_error,
                "fallback": True,
            }

        # Determine overall status
        # Same fallback allowance as the `errors` dict below: a CAROL outage
        # that the bulk snapshot covered is not an incomplete run. Without this
        # every operator reports "completed_with_errors" for the duration of an
        # outage, which is indistinguishable from a real failure.
        unresolved_ntsb_error = None if ntsb_fallback_used else ntsb_error
        has_errors = any([unresolved_ntsb_error, ucc_error, trust_score_error])
        overall_status = "completed_with_errors" if has_errors else "completed"

        # Combine results
        result = {
            "operator_name": operator_name,
            "verification_date": datetime.now().isoformat(),
            # NTSB Results
            "ntsb": {
                "score": ntsb_score,
                "total_incidents": total_incidents,
                "incidents": ntsb_incidents_dict,
                "raw_response": ntsb_data,
                # Kept RAW on purpose, unlike the `errors` dict below: this
                # block is the NTSB audit record, and "CAROL was down and we
                # used the snapshot" is exactly what an auditor needs to see.
                # `fallback_used` says whether it mattered.
                "error": ntsb_error,
                "fallback_used": ntsb_fallback_used,
            },
            # AI Document Analyses (NTSB reports, UCC filings, etc.)
            "document_analyses": document_analyses,
            # UCC Results
            "ucc": ucc_data,
            # TrustScore Results
            "trust_score": trust_score_result,
            # Combined score (now using TrustScore)
            "combined_score": trust_score_result["trust_score"],
            # Certification ratings
            "argus_rating": argus_rating,
            "wyvern_rating": wyvern_rating,
            # Status and errors
            "status": overall_status,
            "errors": {
                # Cleared when the bulk snapshot answered.
                #
                # ntsb_error is set the moment the CAROL request raises and was
                # never cleared, so a score computed successfully from
                # gtj.ntsb_incidents still advertised "ntsb: 500". That is the
                # same condition line 952 already treats as assessed via
                # `ntsb_error is None or ntsb_fallback_used`, and the two
                # disagreeing is the bug: rescore_all_operators reads this dict,
                # sees a degraded source, demotes the result to ok=false and
                # queues it for retry. During a full CAROL outage that is every
                # operator — 1,955 retries of work that had already succeeded.
                #
                # When the fallback finds nothing, ntsb_fallback_used stays
                # False and the error IS still reported. That case is genuinely
                # unassessed and must keep its GREY flag and confidence
                # penalty — an outage must never read as a clean record.
                "ntsb": None if ntsb_fallback_used else ntsb_error,
                "ucc": ucc_error,
                "trust_score": trust_score_error,
            },
        }

        # Save combined verification result to single JSON file
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_operator_name = "".join(c if c.isalnum() else "_" for c in operator_name)

        # Create operator-specific folder: YYYYMMDD/operator_name
        date_only = datetime.now().strftime("%Y%m%d")
        folder_name = f"{date_only}/{safe_operator_name}"
        operator_folder = os.path.join(VERIFICATION_RESULTS_DIR, folder_name)
        os.makedirs(operator_folder, exist_ok=True)

        # Save verification result in the operator folder
        filename = f"verification_result_{safe_operator_name}_{timestamp}.json"
        filepath = os.path.join(operator_folder, filename)

        with open(filepath, "w") as f:
            json.dump(result, f, indent=2, default=str)
        print(f"✓ Verification result saved to: {filepath}")

        # Add filename to result
        result["saved_file"] = filename

        # Save to Supabase database (gtj.operators and gtj.trust_scores)
        saved_to_db = save_trust_score_to_supabase(
            operator_name=operator_name,
            trust_score_result=trust_score_result,
            ntsb_result={
                "score": ntsb_score,
                "total_incidents": total_incidents,
                "incidents": ntsb_incidents_dict,
            },
            ucc_result=ucc_data,
            argus_rating=argus_rating,
            wyvern_rating=wyvern_rating,
            document_analyses=document_analyses,
        )
        result["saved_to_supabase"] = saved_to_db

        print(f"\n{'='*80}")
        print(f"FULL SCORING FLOW COMPLETED - Status: {overall_status.upper()}")
        if has_errors:
            print(f"⚠️  Some steps encountered errors but flow completed:")
            if ntsb_error:
                print(f"  - NTSB: {ntsb_error}")
            if ucc_error:
                print(f"  - UCC: {ucc_error}")
            if trust_score_error:
                print(f"  - TrustScore: {trust_score_error}")
        print(f"NTSB Score: {ntsb_score}, UCC Status: {ucc_data.get('status')}")
        print(
            f"TrustScore: {trust_score_result['trust_score']} (Fleet: {trust_score_result['fleet_score']}, Tail: {trust_score_result['tail_score']})"
        )
        print(f"Saved to: {filename}")
        print(f"{'='*80}\n")

        return result

    except Exception as e:
        print(f"❌ Full scoring flow error: {type(e).__name__}: {str(e)}")
        import traceback

        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Scoring flow failed: {str(e)}")


@scoring_router.post(
    "/scoring/batch-verify-by-states",
    summary="Batch verify operators by FAA states (NTSB + UCC)",
    description="Trigger batch verification workflow for all operators from database. Returns immediately with workflow run ID.",
    tags=["scoring"],
)
async def batch_verify_by_states(
    session_id: str = None, null_trust_score_only: bool = False, operator_id: str = None
):
    """
    Trigger batch verification workflow for all operators.

    This endpoint:
    1. Triggers a Hatchet workflow for batch verification
    2. Returns immediately with a workflow_run_id
    3. The workflow processes operators asynchronously in the background

    Args:
        session_id: Optional existing Browserbase session ID
        null_trust_score_only: If True, only process operators with NULL trust_score
        operator_id: Optional specific operator ID (UUID) to process only that operator

    Returns:
        Workflow run ID for tracking progress
    """
    try:
        # Trigger the Hatchet workflow (fire and forget - returns immediately)
        workflow_ref = batch_verify_workflow.run_no_wait(
            input={
                "session_id": session_id,
                "null_trust_score_only": null_trust_score_only,
                "operator_id": operator_id,
            }
        )

        # Save Hatchet workflow run ID for tracking/cancellation via ./run_production.sh cancel-all logs/workflows.txt
        workflow_file = os.path.join(
            os.path.dirname(__file__), "../../logs/workflows.txt"
        )
        os.makedirs(os.path.dirname(workflow_file), exist_ok=True)
        with open(workflow_file, "a") as f:
            f.write(f"{workflow_ref.workflow_run_id}\n")

        return {
            "status": "queued",
            "message": "Batch verification workflow started",
            "workflow_run_id": workflow_ref.workflow_run_id,
        }

    except Exception as e:
        print(
            f"❌ Failed to start batch verification workflow: {type(e).__name__}: {str(e)}"
        )
        import traceback

        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=f"Failed to start batch verification workflow: {str(e)}",
        )


@scoring_router.delete(
    "/scoring/batch-verify-cancel/{workflow_run_id}",
    summary="Cancel a batch verification workflow",
    description="Cancel a running or queued batch verification workflow",
    tags=["scoring"],
)
async def cancel_batch_verify(workflow_run_id: str):
    """
    Cancel a batch verification workflow run.

    Args:
        workflow_run_id: The workflow run ID to cancel

    Returns:
        Cancellation confirmation
    """
    try:
        await hatchet.runs.aio_cancel(workflow_run_id)
        return {
            "workflow_run_id": workflow_run_id,
            "status": "cancelled",
            "message": "Workflow run cancelled successfully",
        }
    except Exception as e:
        print(f"❌ Failed to cancel workflow: {type(e).__name__}: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Failed to cancel workflow: {str(e)}"
        )


@scoring_router.post(
    "/scoring/faa-ingest",
    summary="Ingest FAA enforcement reports",
    description="Download and ingest all quarterly FAA enforcement reports. Idempotent — skips already-ingested case numbers.",
    tags=["scoring"],
)
async def faa_ingest():
    """
    Trigger full ingestion of FAA enforcement quarterly reports.

    Downloads all discovered .xlsx reports from the FAA website,
    parses enforcement actions for aircraft/commercial operators,
    and stores them in gtj.faa_enforcement_actions.

    Returns:
        Summary dict with reports_found, records_inserted, records_skipped
    """
    try:
        print("\n" + "=" * 80)
        print("FAA ENFORCEMENT INGESTION STARTED")
        print("=" * 80 + "\n")

        result = await FAAEnforcementService.run_full_ingestion()

        print(f"\n✓ FAA ingestion complete: {result.get('records_inserted', 0)} inserted, "
              f"{result.get('records_skipped', 0)} skipped")
        return result

    except Exception as e:
        print(f"❌ FAA ingestion failed: {type(e).__name__}: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=f"FAA enforcement ingestion failed: {str(e)}",
        )


@scoring_router.post(
    "/scoring/dot-ingest",
    summary="Ingest DOT OACP enforcement orders",
    description=(
        "Scrape the full DOT aviation enforcement-orders list (all rows), "
        "LLM-format new rows in batches of 125 (record_id mapping), "
        "and store in gtj.dot_enforcement_orders (match by name at score time). "
        "Idempotent — skips already-ingested source URLs or titles. "
        "Pass dry_run=true to scrape/log only (no LLM, no DB)."
    ),
    tags=["scoring"],
)
async def dot_ingest(
    limit: Optional[int] = Query(
        None,
        ge=1,
        description="Max number of NEW rows to send to the LLM (omit for all)",
    ),
    dry_run: bool = Query(
        False,
        description="If true, scrape/log only — no LLM, no DB. If false, run LLM and insert.",
    ),
):
    """
    Trigger DOT OACP enforcement-order ingestion.

    Query params:
        limit: Max number of NEW rows to send to the LLM (omit for all).
        dry_run: If true, scrape/log only — no LLM, no DB. If false, run LLM and insert.

    Returns:
        Summary dict with rows_found, rows_logged, records_inserted,
        already_ingested, llm_failures.
    """
    try:
        print("\n" + "=" * 80)
        print("DOT ENFORCEMENT INGESTION STARTED")
        print("=" * 80 + "\n")

        result = await DOTEnforcementService.run_full_ingestion(
            limit=limit,
            dry_run=dry_run,
        )

        print(
            f"\n✓ DOT ingestion complete: "
            f"{result.get('rows_logged', 0)} rows logged, "
            f"{result.get('records_inserted', 0)} inserted, "
            f"{result.get('already_ingested', 0)} already ingested"
        )
        return result

    except Exception as e:
        print(f"❌ DOT ingestion failed: {type(e).__name__}: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=f"DOT enforcement ingestion failed: {str(e)}",
        )


@scoring_router.get(
    "/scoring/batch-verify-status/{workflow_run_id}",
    summary="Get batch verification workflow status",
    description="Check the status of a batch verification workflow run",
    tags=["scoring"],
)
async def get_batch_verify_status(workflow_run_id: str):
    """
    Get the status of a batch verification workflow run.

    Args:
        workflow_run_id: The workflow run ID returned from batch-verify-by-states

    Returns:
        Workflow status and result if completed
    """
    try:
        # Get workflow run status
        status = await hatchet.runs.aio_get_status(workflow_run_id)

        # Try to get result if completed
        result = None
        if status in ["SUCCEEDED", "COMPLETED"]:
            try:
                result = await hatchet.runs.aio_get_result(workflow_run_id)
            except Exception:
                pass

        return {"workflow_run_id": workflow_run_id, "status": status, "result": result}
    except Exception as e:
        print(f"❌ Failed to get workflow status: {type(e).__name__}: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get workflow status: {str(e)}"
        )
