"""
Verification tests for the airframe-identity and operator-attribution gates.

Covers every case the Operator Score Bot and Tail Score Bot specs list as
required, plus the regressions and dirty-data hazards found by measuring the
live table — a 3-letter ICAO code must not read as a mismatching 4-character
designator, and a confirmed serial match must survive a disagreeing
manufacture year.

Standalone, no database:

    venv/bin/python3 test_attribution_gates.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from src.trustscore.attribution import (
    classify_event, gate_airframe_identity, gate_operator_attribution,
    DISCARDED, PRIOR_OPERATOR, CURRENT_OPERATOR_VERIFIED, CURRENT_OPERATOR_ASSUMED,
    serials_match, categories_conflict,
)
passed = failed = 0
def check(name, got, want):
    global passed, failed
    ok = got == want
    passed, failed = passed + ok, failed + (not ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok: print(f"          got {got!r}\n          want {want!r}")

print("OPERATOR SPEC — required tests")
# 1. Recycled N-number / helicopter discard
s,_ = classify_event({"serial_number":"881","aircraft_category":"HELI",
                      "event_date":"2015-06-01"},
                     {"serial_number":"5141","make_model":"G-V-SP","mfr_year":2022})
check("1. recycled N-number, 2015 heli vs 2022 jet -> DISCARDED", s, DISCARDED)

# 3. Confirmed prior operator via oper_code mismatch
s,b = classify_event({"serial_number":"271","oper_code":"ABCD","event_date":"2023-01-01"},
                     {"serial_number":"60-271","make_model":"LJ-60"},
                     {"certificate_number":"WXYZ"})
check("3. mismatched 4-char oper_code -> PRIOR_OPERATOR", s, PRIOR_OPERATOR)

# 4. Both fields null -> conservative default
s,_ = classify_event({"serial_number":"271","oper_code":None,"oper_cert_num":None,
                      "event_date":"2023-01-01"},
                     {"serial_number":"271","make_model":"LJ-60"},
                     {"certificate_number":"WXYZ","certificate_issue_date":"2020-01-01"})
check("4. both attribution fields null -> ASSUMED", s, CURRENT_OPERATOR_ASSUMED)

print("\nSAFEGUARDS the data demands")
# 3-letter ICAO must NOT be read as a mismatching designator
s,_ = gate_operator_attribution({"oper_code":"DAL","event_date":"2023-01-01"},
                                {"certificate_number":"DALA"})
check("3-letter ICAO 'DAL' vs 'DALA' -> ASSUMED not PRIOR", s, CURRENT_OPERATOR_ASSUMED)
for ph in ("N/A","NA","NONE","UNK"):
    s,_ = gate_operator_attribution({"oper_code":ph,"event_date":"2023-01-01"},
                                    {"certificate_number":"DALA"})
    check(f"placeholder oper_code {ph!r} -> ASSUMED", s, CURRENT_OPERATOR_ASSUMED)
s,_ = gate_operator_attribution({"oper_cert_num":"Air France","event_date":"2023-01-01"},
                                {"certificate_number":"DALA"})
check("prose in oper_cert_num ('Air France') -> ASSUMED", s, CURRENT_OPERATOR_ASSUMED)
s,_ = gate_operator_attribution({"oper_cert_num":"DALA105A","event_date":"2023-01-01"},
                                {"certificate_number":"DALA"})
check("real cert 'DALA105A' vs 'DALA' -> VERIFIED", s, CURRENT_OPERATOR_VERIFIED)

print("\nGATE 1 — no false discards (the regression I measured)")
ok,_ = gate_airframe_identity({"serial_number":"7146","aircraft_category":"HELI"},
                              {"serial_number":"7146","make_model":"BK-117-B2"})
check("N1174U MBB BK-117, serials agree -> KEEP", ok, True)
ok,_ = gate_airframe_identity({"serial_number":"10029","aircraft_category":"HELI"},
                              {"serial_number":"10029","make_model":"AGUSTA-A109-A109K2"})
check("N129AL Agusta A109, serials agree -> KEEP", ok, True)
ok,_ = gate_airframe_identity({"serial_number":"60-271","aircraft_category":"AIR"},
                              {"serial_number":"271","make_model":"LJ-60"})
check("OEM prefix 60-271 vs 271 -> KEEP", ok, True)
ok,_ = gate_airframe_identity({"serial_number":"0271","aircraft_category":"AIR"},
                              {"serial_number":"271","make_model":"LJ-60"})
check("leading zeros 0271 vs 271 -> KEEP", ok, True)

print("\nGATE 1 — real false positives must go")
for tail,ns,os_,mm,cat in (("N11WB","31P7630005","5250616","CE-525-525","AIR"),
                           ("N154RM","25117","1042","EC135-T2+","AIR"),
                           ("N21EH","881","5141","G-V-SP","HELI"),
                           ("N16HA","3229","132","DASSAULT-FALCON-7X","HELI")):
    ok,_ = gate_airframe_identity({"serial_number":ns,"aircraft_category":cat},
                                  {"serial_number":os_,"make_model":mm})
    check(f"{tail} serial {ns} vs {os_} -> DISCARD", ok, False)

print("\nGATE 1 — serial absent, category breaks the tie")
ok,_ = gate_airframe_identity({"serial_number":None,"aircraft_category":"HELI"},
                              {"serial_number":"1234","make_model":"G-V-SP"})
check("no NTSB serial + HELI vs fixed-wing -> DISCARD", ok, False)
ok,_ = gate_airframe_identity({"serial_number":None,"aircraft_category":"BALL"},
                              {"serial_number":"1234","make_model":"CE-525"})
check("no serial + balloon -> DISCARD", ok, False)
ok,_ = gate_airframe_identity({"serial_number":None,"aircraft_category":"UNK"},
                              {"serial_number":"1234","make_model":"CE-525"})
check("no serial + category UNK -> KEEP (unknown is not conflict)", ok, True)
ok,_ = gate_airframe_identity({"serial_number":None,"aircraft_category":"AIR"},
                              {"serial_number":"1234","make_model":"CE-525"})
check("no serial + both fixed-wing -> KEEP", ok, True)

print("\nEdge cases")
check("serials_match(None, '271') is None (not False)",
      serials_match(None,"271"), None)
check("2-char serial does not suffix-match everything",
      serials_match("71","1234571"), False)
s,_ = classify_event({"serial_number":"271","event_date":"2015-01-01"},
                     {"serial_number":"271","make_model":"LJ-60"},
                     {"certificate_number":"WXYZ","certificate_issue_date":"2020-01-01"})
check("event predates certificate issue -> PRIOR_OPERATOR", s, PRIOR_OPERATOR)
ok,_ = gate_airframe_identity({"serial_number":"271","event_date":"2009-01-01"},
                              {"serial_number":"271","make_model":"LJ","mfr_year":2016})
check("serial AGREES but year differs -> KEEP (serial wins)", ok, True)

print("\nREGRESSION — our certificate_number is the FULL certificate")
# gtj.operators stores 'QMLA253U'; NTSB and AIDS store the 4-char designator
# 'QMLA'. Comparing those directly made `target` empty, which skipped every
# comparison and returned ASSUMED for everything — Gate 3 was inert for every
# operator in the database.
FULL = "QMLA253U"
for code, want in (("QMLA", CURRENT_OPERATOR_VERIFIED),
                   ("AMWA", PRIOR_OPERATOR),
                   ("ZZZZ", PRIOR_OPERATOR),
                   (None, CURRENT_OPERATOR_ASSUMED),
                   ("AMW", CURRENT_OPERATOR_ASSUMED)):
    status, _ = gate_operator_attribution(
        {"oper_cert_num": None, "oper_code": code, "event_date": "2015-01-01"},
        {"certificate_number": FULL, "certificate_issue_date": None})
    check(f"full cert {FULL} vs oper_code {code!r}", status, want)
status, _ = gate_operator_attribution(
    {"oper_cert_num": "AMWA304A", "oper_code": None, "event_date": "2015-01-01"},
    {"certificate_number": FULL, "certificate_issue_date": None})
check("full cert vs a different full oper_cert_num -> PRIOR", status, PRIOR_OPERATOR)

print("\nPayload plumbing — status must reach the narrative")
from src.trustscore.calculator_v5 import RiskEvent
from src.trustscore.narrative_v5 import _describe_events
ntsb = RiskEvent(severity=10.0, event_date="2019-04-02", event_type="Accident",
                 source="NTSB", reference="WPR19LA104",
                 attribution_status=PRIOR_OPERATOR,
                 attribution_basis="belongs to a different certificate")
sdr = RiskEvent(severity=4.0, event_date="2023-02-02", event_type="sdr",
                source="SDRS", reference="CA123456")
e_ntsb, e_sdr = _describe_events([ntsb]), _describe_events([sdr])
check("NTSB event exposes attribution_status to the model",
      e_ntsb[0].get("attribution_status"), PRIOR_OPERATOR)
check("NTSB event exposes attribution_basis",
      "attribution_basis" in e_ntsb[0], True)
check("SDR emits NO attribution keys (no operator evidence exists)",
      any("attribution" in k for k in e_sdr[0]), False)

print(f"\n  {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
