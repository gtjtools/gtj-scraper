"""
Verification tests for the FAA AIDS gates.

Covers every case the Operator Score Bot and Tail Score Bot specs list as
required (§6 of each), plus the bugs found by running the classifier over
12,944 real Part 135 remarks:

  * "hailstorm" and "birdstrike" missed a \\b-terminated regex, which sent an
    Act of God with substantial damage to Tier 3 on the OPERATOR side where
    the spec requires 0.0.
  * the structural-damage rule was gated on Event Type 'I', leaving 1,821 SUB
    and 909 DES rows scoring as Tier 1 minor blips.
  * an unmatched accident took the flat 25.0 accident weight regardless of
    damage, so Tier 1 events carried hull-loss points.

Standalone, no database:

    venv/bin/python3 test_aids_gates.py
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.common.aids_parser import (  # noqa: E402
    aggregate_casualties, normalize_event_type, normalize_tail, parse_event_date,
)
from src.trustscore.aids_gates import (  # noqa: E402
    DAMAGE_DESTROYED, apply_tier_1_cap, aids_event_points, as_canonical_aids_event,
    classify_aids_tier, match_aids_to_ntsb, merge_canonical, reconcile_with_ntsb,
    trips_circuit_breaker,
)

passed = failed = 0


def check(name, got, want):
    global passed, failed
    ok = got == want
    passed, failed = passed + ok, failed + (not ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"          got  {got!r}")
        print(f"          want {want!r}")


print("§2 PREPROCESSING — the format traps")
check("AIDS omits the leading N: '190MG' -> N190MG",
      normalize_tail("190MG"), "N190MG")
check("Excel int tail: 5119 -> N5119", normalize_tail(5119), "N5119")
check("Excel float round-trip: '5119.0' -> N5119",
      normalize_tail("5119.0"), "N5119")
check("already-prefixed tail is left alone", normalize_tail("N722BD"), "N722BD")
check("blank registration -> None (never a matchable pseudo-tail)",
      normalize_tail("   "), None)
check("xlsx event type 'I' -> I", normalize_event_type("I"), "I")
check("csv event type 'A (Accident)' -> A",
      normalize_event_type("A (Accident)"), "A")
check("AIDS date '1978 Apr 01' parses",
      parse_event_date("1978 Apr 01"), date(1978, 4, 1))

print("\nSPEC TEST 8 — Casualties mapping (Injury Status 1 is TOTAL ABOARD)")
casualties = aggregate_casualties([
    {"Injury Status": 1, "Count": 9},
    {"Injury Status": 2, "Count": 1},
    {"Injury Status": 3, "Count": 8},
])
check("status 3 -> 8 fatalities (NOT the 9 from status 1)",
      casualties["fatalities_count"], 8)
check("status 2 -> 1 serious injury", casualties["injuries_count"], 1)
check("status 1 -> total_aboard, kept out of the casualty counts",
      casualties["total_aboard"], 9)
check("a status with no rows is None, not 0 (absence != zero)",
      casualties["uninjured_count"], None)

print("\nSPEC TEST 7 — Tier 0 normal-ops exemption")
for remarks, label in (
    ("Aircraft struck a bird on departure. No damage.", "bird strike"),
    ("Struck a deer on the runway during landing roll.", "deer strike"),
    ("Aircraft was hit by lightning in cruise; no damage.", "lightning"),
    ("Crew made a precautionary return after a warning light.", "precautionary return"),
    ("Parked and unattended aircraft was struck by an FBO fuel truck.", "parked, struck"),
):
    tier, _ = classify_aids_tier(
        {"event_type": "I", "aircraft_damage": "NON", "aids_remarks": remarks})
    check(f"{label} -> Tier 0", tier, 0)

print("\nREGRESSION — compound words the first regex missed")
for remarks in ("Encountered a severe hailstorm.", "Birdstrike on climb-out.",
                "Hailstones damaged the radome."):
    tier, _ = classify_aids_tier(
        {"event_type": "I", "aircraft_damage": "NON", "aids_remarks": remarks})
    check(f"{remarks[:34]!r} -> Tier 0", tier, 0)

print("\nSPEC TEST 5 — Act of God WITH structural damage: the bots diverge")
hail = {"event_type": "I", "aircraft_damage": "SUB",
        "aids_remarks": "Severe hailstorm; substantial damage to radome and leading edges."}
check("operator tier 0 — nobody flew badly",
      classify_aids_tier(hail, for_hull=False)[0], 0)
check("HULL tier 3 — the airframe needed structural repair",
      classify_aids_tier(hail, for_hull=True)[0], 3)
check("operator points 0.0", aids_event_points(hail, for_hull=False)[0], 0.0)
check("hull points 8.0", aids_event_points(hail, for_hull=True)[0], 8.0)

print("\nSPEC TEST 4 — prior-operator zero-damage blip (hull side)")
check("PRIOR_OPERATOR + NON damage -> Tier 0 on the hull",
      classify_aids_tier({"event_type": "I", "aircraft_damage": "NON",
                          "aids_remarks": "Taxi deviation; no damage."},
                         for_hull=True, attribution_status="PRIOR_OPERATOR")[0], 0)
check("...but a current-operator blip still scores",
      classify_aids_tier({"event_type": "I", "aircraft_damage": "NON",
                          "aids_remarks": "Blown tire on rollout."},
                         for_hull=True,
                         attribution_status="CURRENT_OPERATOR_ASSUMED")[0], 1)

print("\nGATE 4 — tiers 1 to 3")
check("blown tire, MIN -> Tier 1",
      classify_aids_tier({"event_type": "I", "aircraft_damage": "MIN",
                          "aids_remarks": "Blown main tire on landing rollout."})[0], 1)
check("taxi wingtip clip, MIN -> Tier 2",
      classify_aids_tier({"event_type": "I", "aircraft_damage": "MIN",
                          "aids_remarks": "Wingtip clipped a hangar during taxi."})[0], 2)
check("runway edge light strike -> Tier 2",
      classify_aids_tier({"event_type": "I", "aircraft_damage": "MIN",
                          "aids_remarks": "Struck a runway edge light on departure."})[0], 2)
check("gear-up landing outranks its MIN damage code -> Tier 3",
      classify_aids_tier({"event_type": "I", "aircraft_damage": "MIN",
                          "aids_remarks": "Aircraft landed gear-up."})[0], 3)
check("fuel exhaustion -> Tier 3",
      classify_aids_tier({"event_type": "I", "aircraft_damage": "NON",
                          "aids_remarks": "Engine stopped due to fuel exhaustion."})[0], 3)

print("\nREGRESSION — structural damage is Tier 3 for EITHER event type")
check("ACCIDENT with SUB -> Tier 3 (was falling through to Tier 1)",
      classify_aids_tier({"event_type": "A", "aircraft_damage": "SUB",
                          "aids_remarks": "Hard landing."})[0], 3)
check("ACCIDENT with DES -> Tier 3",
      classify_aids_tier({"event_type": "A", "aircraft_damage": "DES",
                          "aids_remarks": "Destroyed by post-impact fire."})[0], 3)

print("\nREGRESSION — accident weight requires structural damage")
check("unmatched accident, SUB -> 25.0 (accident schedule)",
      aids_event_points({"event_type": "A", "aircraft_damage": "SUB",
                         "aids_remarks": "Hard landing."})[0], 25.0)
check("unmatched accident, MIN -> its tier, NOT 25.0",
      aids_event_points({"event_type": "A", "aircraft_damage": "MIN",
                         "aids_remarks": "Hard landing bent a gear door."})[0], 1.0)
check("unmatched accident, no damage code -> its tier",
      aids_event_points({"event_type": "A", "aircraft_damage": None,
                         "aids_remarks": "Damage not recorded."})[0], 1.0)

print("\n§4 CIRCUIT BREAKER PROTECTION")
check("Event Type 'I' with DES damage must NEVER trip the breaker",
      trips_circuit_breaker({"event_type": "I",
                             "aircraft_damage": DAMAGE_DESTROYED}), False)
check("Event Type 'I' with fatalities must NEVER trip it",
      trips_circuit_breaker({"event_type": "I", "fatalities_count": 2}), False)
check("Event Type 'A' with DES trips",
      trips_circuit_breaker({"event_type": "A",
                             "aircraft_damage": DAMAGE_DESTROYED}), True)
check("Event Type 'A' with a fatality trips",
      trips_circuit_breaker({"event_type": "A", "fatalities_count": 1}), True)
check("Event Type 'A', minor damage, nobody hurt does NOT trip",
      trips_circuit_breaker({"event_type": "A", "aircraft_damage": "MIN"}), False)

print("\n§4 TIER 1 FLEET CAP")
check("8 separate Tier 1 events (8.0 raw) cap at 2.0",
      apply_tier_1_cap({1: 8.0}), 2.0)
check("Tier 2 and 3 are uncapped", apply_tier_1_cap({2: 3.0, 3: 8.0}), 11.0)

print("\n§4.2 TIER 1 CLUSTER ESCALATION (3+ within 24 months)")
from datetime import date as _date  # noqa: E402
from src.trustscore.aids_gates import tier_1_cluster  # noqa: E402
_NOW = _date(2026, 12, 13)
check("3 Tier 1 inside the window escalates",
      tier_1_cluster([{"aids_tier": 1, "event_date": f"2026-0{m}-01"}
                      for m in (1, 2, 3)], _NOW)[0], True)
check("2 Tier 1 does NOT escalate — a lone blip is normal Part 135",
      tier_1_cluster([{"aids_tier": 1, "event_date": "2026-01-01"},
                      {"aids_tier": 1, "event_date": "2026-02-01"}], _NOW)[0], False)
check("3 Tier 1 from 2011 does NOT escalate (window runs from today)",
      tier_1_cluster([{"aids_tier": 1, "event_date": f"2011-0{m}-01"}
                      for m in (1, 2, 3)], _NOW)[0], False)
check("Tier 2 events do not count toward a Tier 1 cluster",
      tier_1_cluster([{"aids_tier": 2, "event_date": "2026-01-01"}] * 3, _NOW)[0], False)

print("\n§3.4 OEM ALIAS MAP — the serial-less fallback")
from src.trustscore.attribution import makes_conflict  # noqa: E402
for make, ours in (("CESSNA", "CE-402-C"), ("BEECH", "BE-1900-C"),
                   ("SWRNGN", "SA-227-AC"), ("UROCOP", "EC135-T2+"),
                   ("BOLKMS", "BK-117-B2"), ("GULSTM", "G-V-SP"),
                   ("CNDAIR", "CL-600-2B16"), ("MTSBSI", "MU-2-B60")):
    check(f"{make} vs {ours} is the same lineage — KEEP",
          makes_conflict(make, ours), False)
for make, ours in (("SWRNGN", "BHT-407-407"), ("CESSNA", "AGUSTA-A109-E"),
                   ("PIPER", "CE-560-560XLS+"), ("BELL", "C-212-CC"),
                   ("GULSTM", "BE-90-C90")):
    check(f"{make} vs {ours} is a real conflict — DISCARD",
          makes_conflict(make, ours), True)
check("an unmapped make is KEPT, never discarded on ignorance",
      makes_conflict("BOEING", "CE-402-C"), False)
check("a blank make cannot conflict", makes_conflict(None, "CE-402-C"), False)

print("\nSPEC TEST 3 — dedup by NTSB ID, with operator-code backfill")
ntsb = {"event_id": "WPR22LA104", "tail_number": "N123AB",
        "event_date": "2022-04-11", "oper_code": None, "oper_cert_num": None}
aids = {"case_id": "192640", "ntsb_id": "WPR22LA104", "operator_code": "XXXX",
        "operator_name": "Previous Charter LLC", "tail_number": "N123AB",
        "event_date": "2022-04-11", "remarks": "Gear collapsed on landing."}
match = match_aids_to_ntsb(aids, [ntsb])
check("AIDS NTSB ID finds the NTSB record", match is not None, True)
merged = merge_canonical(match, aids)
check("merged event names both registers",
      merged["sources"], ["NTSB", "FAA_AIDS"])
check("merged event keeps the NTSB id", merged["ntsb_id"], "WPR22LA104")
check("merged event keeps the AIDS case id", merged["aids_case_id"], "192640")
check("operator code BACKFILLED onto an NTSB record that had none",
      merged["aids_operator_code"], "XXXX")
check("backfill is flagged for the audit trail",
      merged.get("attribution_backfilled"), True)
check("a merged event carries no AIDS tier — scored on NTSB severity",
      merged["aids_tier"], None)

print("\n  backfill must NOT overwrite first-hand NTSB evidence")
ntsb_known = dict(ntsb, oper_code="ABCD")
merged_known = merge_canonical(ntsb_known, aids)
check("NTSB oper_code present -> no backfill",
      merged_known.get("aids_operator_code"), None)

print("\nGATE 2 — fallback merge on tail + a 2-day window")
no_id = {"case_id": "1", "ntsb_id": None, "tail_number": "N123AB",
         "event_date": "2022-04-13", "operator_code": "XXXX"}
check("2 days apart on the same tail merges",
      match_aids_to_ntsb(no_id, [ntsb]) is not None, True)
check("3 days apart does NOT merge",
      match_aids_to_ntsb(dict(no_id, event_date="2022-04-14"), [ntsb]) is not None,
      False)
check("same date, different tail does NOT merge",
      match_aids_to_ntsb(dict(no_id, tail_number="N999ZZ"), [ntsb]) is not None,
      False)

print("\nSPEC TEST 4 (operator) — reconcile scores a merged event ONCE")
reconciled, net_new, merges = reconcile_with_ntsb([aids], [ntsb])
check("one merge recorded", merges, 1)
check("NTSB event count unchanged — no second penalty", len(reconciled), 1)
check("no net-new AIDS event created", len(net_new), 0)
check("the surviving event is dual-sourced",
      reconciled[0]["sources"], ["NTSB", "FAA_AIDS"])

print("\n  an AIDS row may only merge once")
twin = {"event_id": "WPR22LA105", "tail_number": "N123AB",
        "event_date": "2022-04-12", "oper_code": None, "oper_cert_num": None}
reconciled2, net_new2, merges2 = reconcile_with_ntsb([aids], [ntsb, twin])
check("two same-week NTSB rows absorb the AIDS row once only", merges2, 1)

print("\nGATE 2 — an unmatched AIDS row becomes a net-new event")
orphan = {"case_id": "999999", "ntsb_id": None, "tail_number": "N777AA",
          "event_date": "2024-01-01", "operator_code": "QQQQ",
          "aircraft_damage": "MIN", "event_type": "I",
          "remarks": "Blown tire on rollout."}
reconciled3, net_new3, merges3 = reconcile_with_ntsb([orphan], [ntsb])
check("no merge against an unrelated tail", merges3, 0)
check("one net-new AIDS event", len(net_new3), 1)
canonical = as_canonical_aids_event(orphan)
check("net-new event is FAA_AIDS only", canonical["sources"], ["FAA_AIDS"])
check("net-new event has no NTSB id", canonical["ntsb_id"], None)

print(f"\n  {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
