"""Exhaustive validation: for every event type, drop / null / mistype each required field (also nested ones).
Runs in-process against the FastAPI app (no server needed): python tests/validation_test.py"""
import copy
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fastapi.testclient import TestClient  # noqa: E402
import app as appmod  # noqa: E402

c = TestClient(appmod.app)
fails = 0
checks = 0


def post(ev):
    r = c.post("/decide", content=json.dumps(ev) if not isinstance(ev, (bytes, str)) else ev)
    return r.status_code, r.json()


def expect(name, ev, status, code):
    global fails, checks
    checks += 1
    st, body = post(ev)
    ok = st == status and body == {"error": code}
    if not ok:
        fails += 1
        print(f"FAIL {name}: got {st} {body}, expected {status} {code}")


SID = "V-1"
TS = "2026-12-10T22:30:00+06:00"
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 10, "last_active_days": 1,
        "avg_monthly_out": 100, "home_geo": "Dhaka"}
start = {"session_id": SID, "seq": 1, "type": "SESSION_START", "ts": TS, "received_at": TS,
         "config": {"night_start": TS, "night_end": TS, "hold_capacity_per_hour": 1, "gap_timeout_ms": 1500,
                    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10},
                                 {"account_id": "A-2", "customer_id": "C-2", "balance": 10}],
                    "rules": {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}}
assert post(start)[0] == 200

env = {"session_id": SID, "seq": 2, "ts": TS, "received_at": TS}
SAMPLES = {
    "ANALYST_VERDICT": {"ref_seq": 1, "verdict": "FRAUD"},
    "BENEFICIARY_ADD": {"customer": CUST, "beneficiary": {"account_id": "X-1", "bank": "B", "name": "N"}},
    "BILL_PAY": {"customer": CUST, "account_id": "A-1", "amount": 5, "biller_category": "ELECTRICITY"},
    "CARD_TXN": {"customer": CUST, "account_id": "A-1", "amount": 5, "card_id": "K",
                 "merchant": {"id": "M", "category": "G", "country": "BD"}, "entry_mode": "POS"},
    "DEVICE_CHANGE": {"customer": CUST, "old_device_id": "D1", "new_device_id": "D2"},
    "LOGIN": {"customer": CUST, "device_id": "D", "geo": "Dhaka", "success": True},
    "MFS_CASHOUT": {"customer": CUST, "account_id": "A-1", "amount": 5, "agent_id": "AG", "geo": "Dhaka", "memo": "x"},
    "PASSWORD_RESET": {"customer": CUST, "device_id": "D", "method": "SMS_OTP"},
    "REMITTANCE_IN": {"customer": CUST, "account_id": "A-1", "amount": 5, "source_country": "AE"},
    "SALARY_CREDIT": {"customer": CUST, "account_id": "A-1", "amount": 5, "source": "ACME"},
    "SIM_SWAP": {"customer": CUST},
    "TRANSFER": {"customer": CUST, "account_id": "A-1", "amount": 5, "rail": "NPSB", "device_id": "D", "geo": "Dhaka",
                 "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}, "memo": None},
    "RULES_UPDATE": {"rules": {"version": "R2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}},
    "SESSION_END": {},
}
BAD_TYPE = {  # a wrong-typed value for each field kind
    "str": 5, "int": "5", "bool": "true", "obj": "x",
}
INT_FIELDS = {"amount", "ref_seq", "account_age_days", "last_active_days", "avg_monthly_out"}
BOOL_FIELDS = {"success"}
OBJ_FIELDS = {"customer", "counterparty", "merchant", "beneficiary", "rules"}


def bad_value(field):
    if field in INT_FIELDS:
        return "5"
    if field in BOOL_FIELDS:
        return 1
    if field in OBJ_FIELDS:
        return "x"
    return 5


for typ, fields in SAMPLES.items():
    base = {**env, "type": typ, **copy.deepcopy(fields)}
    # the sample itself must be valid: check by sending it to a fresh session that stays isolated
    for k in list(fields):
        if k == "memo":
            continue
        e = copy.deepcopy(base); del e[k]
        expect(f"{typ} missing {k}", e, 400, "MISSING_FIELD")
        e = copy.deepcopy(base); e[k] = None
        if not (k == "first_seen"):
            expect(f"{typ} null {k}", e, 400, "MISSING_FIELD")
        e = copy.deepcopy(base); e[k] = bad_value(k)
        expect(f"{typ} bad {k}", e, 400, "INVALID_FIELD")
        if isinstance(fields[k], dict) and k != "rules":
            for sk in fields[k]:
                e = copy.deepcopy(base); del e[k][sk]
                expect(f"{typ} missing {k}.{sk}", e, 400, "MISSING_FIELD")
                if sk != "first_seen":
                    e = copy.deepcopy(base); e[k][sk] = None
                    expect(f"{typ} null {k}.{sk}", e, 400, "MISSING_FIELD")
                e = copy.deepcopy(base); e[k][sk] = bad_value(sk) if sk != "first_seen" else "yesterday"
                expect(f"{typ} bad {k}.{sk}", e, 400, "INVALID_FIELD")
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        e = copy.deepcopy(base); del e[k]
        expect(f"{typ} missing envelope {k}", e, 400, "MISSING_FIELD")
        e = copy.deepcopy(base); e[k] = None
        expect(f"{typ} null envelope {k}", e, 400, "MISSING_FIELD")

# specific invalid values
b = {**env, "type": "TRANSFER", **copy.deepcopy(SAMPLES["TRANSFER"])}
for name, mut, code in [
    ("amount 0", lambda e: e.update(amount=0), "INVALID_FIELD"),
    ("amount -5", lambda e: e.update(amount=-5), "INVALID_FIELD"),
    ("amount 5.5", lambda e: e.update(amount=5.5), "INVALID_FIELD"),
    ("amount true", lambda e: e.update(amount=True), "INVALID_FIELD"),
    ("rail swift", lambda e: e.update(rail="SWIFT"), "INVALID_FIELD"),
    ("rail lower", lambda e: e.update(rail="npsb"), "INVALID_FIELD"),
    ("segment bad", lambda e: e["customer"].update(segment="VIP"), "INVALID_FIELD"),
    ("age_band bad", lambda e: e["customer"].update(age_band="60"), "INVALID_FIELD"),
    ("ts no offset", lambda e: e.update(ts="2026-12-10T22:30:00"), "INVALID_FIELD"),
    ("ts Z", lambda e: e.update(ts="2026-12-10T22:30:00Z"), "INVALID_FIELD"),
    ("ts millis", lambda e: e.update(ts="2026-12-10T22:30:00.000+06:00"), "INVALID_FIELD"),
    ("ts feb 30", lambda e: e.update(ts="2026-02-30T22:30:00+06:00", received_at="2026-02-30T22:30:00+06:00"), "INVALID_FIELD"),
    ("ts as number", lambda e: e.update(ts=1765384200), "INVALID_FIELD"),
    ("received before ts", lambda e: e.update(received_at="2026-12-10T22:29:59+06:00"), "INVALID_FIELD"),
    ("seq 0", lambda e: e.update(seq=0), "INVALID_FIELD"),
    ("seq string", lambda e: e.update(seq="2"), "INVALID_FIELD"),
    ("memo number", lambda e: e.update(memo=5), "INVALID_FIELD"),
    ("first_seen bad date", lambda e: e["counterparty"].update(first_seen="2026-13-01"), "INVALID_FIELD"),
    ("first_seen missing key", lambda e: e["counterparty"].pop("first_seen"), "MISSING_FIELD"),
    ("unknown type", lambda e: e.update(type="REFUND"), "UNKNOWN_TYPE"),
    ("lowercase type", lambda e: e.update(type="transfer"), "UNKNOWN_TYPE"),
    ("unknown session", lambda e: e.update(session_id="NOPE"), "UNKNOWN_SESSION"),
    ("unknown account", lambda e: e.update(account_id="A-9"), "UNKNOWN_ACCOUNT"),
    ("internal to X", lambda e: (e.update(rail="INTERNAL"), e["counterparty"].update(account_id="X-1")), "UNKNOWN_ACCOUNT"),
]:
    e = copy.deepcopy(b); mut(e)
    expect(name, e, 400, code)
for name, raw in [("not json", "{bad"), ("array", "[1,2]"), ("string", '"hi"'), ("empty", ""), ("number", "5"),
                  ("null", "null")]:
    checks += 1
    st, body = post(raw)
    if (st, body) != (400, {"error": "MALFORMED_JSON"}):
        fails += 1
        print(f"FAIL {name}: {st} {body}")

# valid events of every type must pass (in order) and not be refused
seq = 2
for typ, fields in SAMPLES.items():
    if typ == "SESSION_END":
        continue
    e = {**env, "seq": seq, "type": typ, **copy.deepcopy(fields)}
    st, body = post(e)
    checks += 1
    if st != 200:
        fails += 1
        print(f"FAIL valid {typ}: {st} {body}")
    seq += 1
# optional memo absent on MFS / transfer
for typ in ("TRANSFER", "MFS_CASHOUT"):
    e = {**env, "seq": seq, "type": typ, **copy.deepcopy(SAMPLES[typ])}
    e.pop("memo", None)
    st, body = post(e)
    checks += 1
    if st != 200:
        fails += 1
        print(f"FAIL valid {typ} without memo: {st} {body}")
    seq += 1
# invalid event does not take the seq's turn: same seq valid afterwards is accepted
e = {**env, "seq": seq, "type": "LOGIN", **copy.deepcopy(SAMPLES["LOGIN"])}
bad = copy.deepcopy(e); bad["success"] = "yes"
expect("invalid before valid", bad, 400, "INVALID_FIELD")
st, body = post(e)
checks += 1
if st != 200:
    fails += 1
    print("FAIL valid after invalid same seq", st, body)
print(f"{checks} checks, {fails} failed")
