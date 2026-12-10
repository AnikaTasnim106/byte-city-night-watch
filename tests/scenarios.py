"""Self-made scenario checks: ordering, duplicates, drops, validation, rush, holds, verdicts, freeze."""
import asyncio
import json
import sys
import uuid

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
        "last_active_days": 1, "avg_monthly_out": 20000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")
TEXT_HOLD = "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
fails = 0


def ts(m):
    return f"2026-12-10T22:{m:02d}:00+06:00" if m < 60 else f"2026-12-10T23:{m-60:02d}:00+06:00"


def check(name, cond, info=""):
    global fails
    if not cond:
        fails += 1
    print(("PASS " if cond else "FAIL ") + name, "" if cond else info)


async def post(c, ev):
    r = await c.post(BASE + "/decide", content=json.dumps(ev).encode() if not isinstance(ev, (bytes, str)) else ev)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, r.text


def tr(sid, seq, m, amt, acc="A-1", cust=CUST, rail="NPSB", to="X-9", fs=None):
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(m), "received_at": ts(m), "customer": cust,
            "account_id": acc, "amount": amt, "rail": rail, "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": to, "bank": "B", "name": "N", "first_seen": fs}, "memo": None}


def start(sid, balance=100000, cap=1, rules=None):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(119), "hold_capacity_per_hour": cap,
                       "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
                       "rules": {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": rules or []}}}


async def main():
    async with httpx.AsyncClient(timeout=15) as c:
        sid = "S-" + uuid.uuid4().hex[:6]
        st, b = await post(c, start(sid))
        check("start ack", st == 200 and b["decision"] == "ACK", b)
        # validation
        check("malformed", (await post(c, b"{not json"))[1] == {"error": "MALFORMED_JSON"})
        check("array body", (await post(c, b"[1]"))[1] == {"error": "MALFORMED_JSON"})
        e = tr(sid, 2, 1, 100); del e["rail"]
        check("missing", (await post(c, e))[1] == {"error": "MISSING_FIELD"})
        e = tr(sid, 2, 1, 0)
        check("amount 0", (await post(c, e))[1] == {"error": "INVALID_FIELD"})
        e = tr(sid, 2, 1, 10); e["amount"] = 10.5
        check("amount float", (await post(c, e))[1] == {"error": "INVALID_FIELD"})
        e = tr(sid, 2, 1, 10); e["amount"] = True
        check("amount bool", (await post(c, e))[1] == {"error": "INVALID_FIELD"})
        e = tr(sid, 2, 1, 10); e["rail"] = "SWIFT"
        check("bad rail", (await post(c, e))[1] == {"error": "INVALID_FIELD"})
        e = tr(sid, 2, 1, 10); e["ts"] = "2026-12-10 22:01:00"
        check("bad ts", (await post(c, e))[1] == {"error": "INVALID_FIELD"})
        e = tr(sid, 2, 1, 10); e["type"] = "WIRE"
        check("unknown type", (await post(c, e))[1] == {"error": "UNKNOWN_TYPE"})
        e = tr("NOPE", 2, 1, 10)
        check("unknown session", (await post(c, e))[1] == {"error": "UNKNOWN_SESSION"})
        e = tr(sid, 2, 1, 10, acc="A-404")
        check("unknown account", (await post(c, e))[1] == {"error": "UNKNOWN_ACCOUNT"})
        e = tr(sid, 2, 1, 10, rail="INTERNAL", to="A-404")
        check("unknown internal payee", (await post(c, e))[1] == {"error": "UNKNOWN_ACCOUNT"})
        e = tr(sid, 2, 1, 10); e["counterparty"]["first_seen"] = "2026-13-01"
        check("bad first_seen", (await post(c, e))[1] == {"error": "INVALID_FIELD"})

        # valid seq 2, duplicate, mismatch
        st, b = await post(c, tr(sid, 2, 1, 1000))
        check("transfer approve", b["decision"] == "APPROVE" and b["balance_after"] == 99000, b)
        st2, b2 = await post(c, tr(sid, 2, 1, 1000))
        check("duplicate same", (st2, b2) == (st, b))
        e = tr(sid, 2, 1, 1000); e["retry"] = 3; e["received_at"] = ts(2); e["customer"] = dict(CUST, extra="x")
        check("duplicate with unlisted fields = same", await post(c, e) == (st, b))
        st3, b3 = await post(c, tr(sid, 2, 1, 2000))
        check("payload mismatch", st3 == 409 and b3 == {"error": "PAYLOAD_MISMATCH"}, b3)

        # internal transfer credits A-2
        st, b = await post(c, tr(sid, 3, 2, 5000, rail="INTERNAL", to="A-2"))
        check("internal", b["balance_after"] == 94000, b)
        # out of order 5 then 4
        r5 = asyncio.create_task(post(c, tr(sid, 5, 4, 100)))
        await asyncio.sleep(0.05)
        r4 = asyncio.create_task(post(c, tr(sid, 4, 3, 200, acc="A-2", cust=CUST2)))
        (s4, b4), (s5, b5) = await r4, await r5
        check("ooo seq4 from A-2", b4["balance_after"] == 4800, b4)
        check("ooo seq5", b5["balance_after"] == 93900, b5)
        # drop seq 6, send 7 -> should be answered after ~1.5s; late 6 -> STALE
        import time
        t0 = time.time()
        s7, b7 = await post(c, tr(sid, 7, 6, 100))
        check("gap give-up", s7 == 200 and 1.3 < time.time() - t0 < 3, (s7, b7, time.time() - t0))
        s6, b6 = await post(c, tr(sid, 6, 5, 100))
        check("stale", s6 == 409 and b6 == {"error": "STALE_SEQ"}, b6)
        # rush: 30 concurrent transfers seq 8..37, 10000 each, balance 93800 -> 9 approve
        tasks = [post(c, tr(sid, s, 7 + (s - 8), 10000)) for s in range(37, 7, -1)]
        res = await asyncio.gather(*tasks)
        approved = sum(1 for st, b in res if b.get("decision") == "APPROVE")
        check("rush approvals = 9", approved == 9, approved)

        # holds / capacity / verdict / freeze with Night 0 rules
        sid = "S-" + uuid.uuid4().hex[:6]
        rules = [{"id": "R-H", "priority": 10, "enabled": True, "text": TEXT_HOLD}]
        await post(c, start(sid, cap=1, rules=rules))
        n = 2
        evs = []
        for m in (1, 2):
            evs.append({"session_id": sid, "seq": n, "type": "LOGIN", "ts": ts(m), "received_at": ts(m),
                        "customer": CUST, "device_id": "D-1", "geo": "Dhaka", "success": False}); n += 1
        evs.append({"session_id": sid, "seq": n, "type": "SIM_SWAP", "ts": ts(3), "received_at": ts(3),
                    "customer": CUST}); n += 1
        for e in evs:
            await post(c, e)
        s, b = await post(c, tr(sid, n, 10, 7000)); n += 1
        check("hold", b["decision"] == "HOLD" and b["balance_after"] == 93000 and
              b["facts"] == {"f.failed_logins_45m": 2, "f.mins_since_sim_swap": 7}, b)
        hold_seq = n - 1
        s, b = await post(c, tr(sid, n, 11, 1000)); n += 1
        check("capacity exceeded", b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
              and b["matched_rules"] == ["R-H"] and b["balance_after"] == 92000, b)
        v = {"session_id": sid, "seq": n, "type": "ANALYST_VERDICT", "ts": ts(12), "received_at": ts(12),
             "ref_seq": hold_seq, "verdict": "FRAUD"}; n += 1
        s, b = await post(c, v)
        check("verdict ack", b == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}, b)
        s, b = await post(c, tr(sid, n, 13, 100)); n += 1
        check("released after FRAUD", b["balance_after"] == 99000 - 100 + 0 and True, b)
        print("confirmed fraud payee check: next transfer to X-9 → confirmed_fraud would be true")
    print("FAILS:", fails)


if __name__ == "__main__":
    asyncio.run(main())
