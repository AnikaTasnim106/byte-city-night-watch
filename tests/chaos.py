"""Chaos test: a random night sent in order vs. the same night sent out-of-order with duplicates.
Both must give identical answers (ordering, idempotency and concurrency must not change results).

Usage: python tests/chaos.py [base_url] [seed]
"""
import asyncio
import json
import random
import sys
import uuid

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SEED = int(sys.argv[2]) if len(sys.argv) > 2 else 1
TEXTS = [
    "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
    "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
]


def ts(m):
    return f"2026-12-10T{22 + m // 60:02d}:{m % 60:02d}:00+06:00"


def make_night(sid, rnd, n=60):
    custs = [f"C-{i}" for i in range(4)]
    evs = [{"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(119), "hold_capacity_per_hour": 2, "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": "A-" + c[2:], "customer_id": c, "balance": rnd.randint(20000, 120000)}
                                    for c in custs],
                       "rules": {"version": "R1", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": [{"id": "R-ATO-02", "priority": 10, "enabled": True, "text": TEXTS[0]},
                                           {"id": "R-ATO-03", "priority": 20, "enabled": True, "text": TEXTS[1]}]}}}]
    m = 1
    for seq in range(2, n):
        m += rnd.randint(1, 2)
        c = rnd.choice(custs)
        cust = {"id": c, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 500, "last_active_days": 1,
                "avg_monthly_out": 30000, "home_geo": "Dhaka"}
        base = {"session_id": sid, "seq": seq, "ts": ts(m), "received_at": ts(m), "customer": cust}
        k = rnd.random()
        if k < 0.2:
            e = {**base, "type": "LOGIN", "device_id": "D-1", "geo": "Dhaka", "success": rnd.random() < 0.4}
        elif k < 0.3:
            e = {**base, "type": "SIM_SWAP"}
        elif k < 0.4:
            e = {**base, "type": "SALARY_CREDIT", "account_id": "A-" + c[2:], "amount": rnd.randint(1000, 30000),
                 "source": "ACME"}
        elif k < 0.47 and seq > 5:
            e = {"session_id": sid, "seq": seq, "ts": ts(m), "received_at": ts(m), "type": "ANALYST_VERDICT",
                 "ref_seq": rnd.randint(2, seq - 1), "verdict": rnd.choice(["FRAUD", "LEGIT"])}
        else:
            internal = rnd.random() < 0.3
            to = "A-" + rnd.choice(custs)[2:] if internal else rnd.choice(["X-1", "X-2", "X-3"])
            e = {**base, "type": "TRANSFER", "account_id": "A-" + c[2:], "amount": rnd.choice([500, 5000, 20000, 60000]),
                 "rail": "INTERNAL" if internal else "NPSB", "device_id": "D-1", "geo": "Dhaka",
                 "counterparty": {"account_id": to, "bank": "B", "name": "N",
                                  "first_seen": None if rnd.random() < 0.6 else "2026-01-01"}}
        evs.append(e)
    evs.append({"session_id": sid, "seq": n, "type": "SESSION_END", "ts": ts(m + 1), "received_at": ts(m + 1)})
    return evs


async def post(c, e):
    r = await c.post(BASE + "/decide", json=e)
    b = r.json()
    if isinstance(b, dict):
        b.pop("explanation", None)
    return r.status_code, b


async def run(evs, chaos, rnd):
    out = {}
    async with httpx.AsyncClient(timeout=20) as c:
        out[1] = await post(c, evs[0])
        rest = evs[1:]
        if not chaos:
            for e in rest:
                out[e["seq"]] = await post(c, e)
            return out
        i = 0
        while i < len(rest):
            wave = rest[i:i + rnd.randint(1, 6)]
            i += len(wave)
            sends = wave + [e for e in wave if rnd.random() < 0.3]  # duplicates
            rnd.shuffle(sends)

            async def one(k, e):
                await asyncio.sleep(0.015 * k)
                return e["seq"], await post(c, e)

            for seq, res in await asyncio.gather(*[one(k, e) for k, e in enumerate(sends)]):
                if seq in out and out[seq] != res:
                    out[seq] = ("DUPLICATE DIFFERS", out[seq], res)
                else:
                    out.setdefault(seq, res)
    return out


async def main():
    rnd = random.Random(SEED)
    template = make_night("TMP", rnd)
    a_id, b_id = "CA-" + uuid.uuid4().hex[:6], "CB-" + uuid.uuid4().hex[:6]
    a = json.loads(json.dumps(template).replace('"TMP"', f'"{a_id}"'))
    b = json.loads(json.dumps(template).replace('"TMP"', f'"{b_id}"'))
    ra = await run(a, False, rnd)
    rb = await run(b, True, rnd)
    bad = 0
    for seq in sorted(ra):
        if ra[seq] != rb.get(seq):
            bad += 1
            print("DIFF seq", seq, "\n  in-order:", ra[seq], "\n  chaos:   ", rb.get(seq))
    decisions = {}
    for st, body in ra.values():
        d = body.get("decision") if isinstance(body, dict) else None
        decisions[d] = decisions.get(d, 0) + 1
    print(f"seed {SEED}: {len(ra)} events, decisions {decisions}, {bad} differences")


asyncio.run(main())
