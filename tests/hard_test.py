"""Hardest cases a judge could think of: rule-engine semantics, ledger, holds, verdicts, freezes,
ordering, gaps, duplicates, isolation and rushes. In-process, no LLM: python tests/hard_test.py"""
import asyncio
import json
import os
import sys
import time
import unicodedata

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import httpx  # noqa: E402
import app as appmod  # noqa: E402
import compiler  # noqa: E402

fails = 0
checks = 0


def ok(name, cond, info=""):
    global fails, checks
    checks += 1
    if not cond:
        fails += 1
        print("FAIL", name, info)


def rule(rid, prio, when, dec, reason="NONE", freeze=False, stop=False, enabled=True):
    text = f"TEST-RULE {rid} {json.dumps(when)} {dec} {reason} {freeze} {stop}"
    compiler.CACHE[text] = {"when": when, "decision": dec, "reason": reason, "freeze": freeze, "stop": stop}
    return {"id": rid, "priority": prio, "enabled": enabled, "text": text}


def T(m, s=0):
    from datetime import datetime, timedelta
    d = datetime(2026, 12, 10, 22, 0, s) + timedelta(minutes=m)
    return d.strftime("%Y-%m-%dT%H:%M:%S") + "+06:00"


CUST = {"id": "C-1", "segment": "ELDERLY", "age_band": "60+", "account_age_days": 10, "last_active_days": 1,
        "avg_monthly_out": 1000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2", segment="STUDENT")


class Night:
    def __init__(self, client, sid, rules, balances=(100000, 0), cap=5, default=("APPROVE", "NONE"), gap=1500):
        self.c, self.sid, self.seq = client, sid, 1
        self.start = {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": T(0), "received_at": T(0),
                      "config": {"night_start": T(0), "night_end": T(300), "hold_capacity_per_hour": cap,
                                 "gap_timeout_ms": gap,
                                 "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balances[0]},
                                              {"account_id": "A-2", "customer_id": "C-2", "balance": balances[1]}],
                                 "rules": {"version": "R1", "default": {"decision": default[0], "reason": default[1]},
                                           "rules": rules}}}

    async def post(self, ev):
        r = await self.c.post("/decide", content=json.dumps(ev, ensure_ascii=False).encode())
        b = r.json()
        if isinstance(b, dict):
            b.pop("explanation", None)
        return r.status_code, b

    def next(self):
        self.seq += 1
        return self.seq

    def tr(self, m, amt, acc="A-1", to="X-1", fs=None, memo=None, rail="NPSB", cust=CUST, seq=None):
        return {"session_id": self.sid, "seq": seq or self.next(), "type": "TRANSFER", "ts": T(m), "received_at": T(m),
                "customer": cust, "account_id": acc, "amount": amt, "rail": rail, "device_id": "D-1", "geo": "Dhaka",
                "counterparty": {"account_id": to, "bank": "B", "name": "N", "first_seen": fs}, "memo": memo}

    def ev(self, m, typ, seq=None, **kw):
        e = {"session_id": self.sid, "seq": seq or self.next(), "type": typ, "ts": T(m), "received_at": T(m)}
        e.update(kw)
        return e


async def main():
    transport = httpx.ASGITransport(app=appmod.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=20) as c:
        # ---------- 1. priority ties, stop, disabled, facts of unreached rules ----------
        rules = [
            rule("R-9", 5, {"fact": "event.amount", "op": "gte", "value": 1}, "HOLD", "MULE_ACTIVITY"),
            rule("R-10", 5, {"fact": "event.amount", "op": "gte", "value": 1}, "APPROVE", "NONE", stop=True),
            rule("R-A", 1, {"fact": "f.out_count_10m", "op": "gte", "value": 99}, "DECLINE", "CARD_TESTING", stop=True),
            rule("R-Z", 9, {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 5}, "DECLINE", "ACCOUNT_TAKEOVER"),
            rule("R-OFF", 0, {"fact": "f.tr_max_60m", "op": "gte", "value": 0}, "DECLINE", "MULE_ACTIVITY", enabled=False),
        ]
        n = Night(c, "H1", rules)
        ok("start", (await n.post(n.start))[0] == 200)
        st, b = await n.post(n.tr(1, 100))
        ok("tie by id codepoint: R-10 before R-9, R-10 stops", b["matched_rules"] == ["R-10"] and b["decision"] == "APPROVE", b)
        ok("non-matching stop rule has no effect", "R-A" not in b["matched_rules"])
        ok("facts include unreached rule R-Z, exclude disabled R-OFF",
           b["facts"] == {"f.out_count_10m": 0, "f.mins_since_sim_swap": None}, b["facts"])
        ok("reason NONE when only NONE rules matched", b["reason_codes"] == ["NONE"], b)

        # ---------- 2. strictest decision, reasons in order, freeze from any matched DECLINE ----------
        rules = [
            rule("A", 1, {"fact": "event.amount", "op": "gte", "value": 1}, "HOLD", "MULE_ACTIVITY"),
            rule("B", 2, {"fact": "event.amount", "op": "gte", "value": 1}, "DECLINE", "CARD_TESTING"),
            rule("C", 3, {"fact": "event.amount", "op": "gte", "value": 1}, "DECLINE", "MULE_ACTIVITY", freeze=True),
            rule("D", 4, {"fact": "event.amount", "op": "gte", "value": 1}, "APPROVE", "NONE"),
        ]
        n = Night(c, "H2", rules)
        await n.post(n.start)
        st, b = await n.post(n.tr(1, 100))
        ok("strictest wins + freeze", b["decision"] == "DECLINE" and b["matched_rules"] == ["A", "B", "C", "D"]
           and b["reason_codes"] == ["MULE_ACTIVITY", "CARD_TESTING"] and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
           and b["balance_after"] == 100000, b)
        st, b = await n.post(n.tr(2, 100))
        ok("frozen -> ACCOUNT_FROZEN, no rules", b == {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                                                    "actions": [], "balance_after": 100000, "facts": {}}, b)
        st, b = await n.post(n.ev(3, "SALARY_CREDIT", customer=CUST, account_id="A-1", amount=500, source="X"))
        ok("credit into frozen account", b["decision"] == "APPROVE" and b["balance_after"] == 100500 and b["reason_codes"] == ["NONE"], b)
        st, b = await n.post(n.tr(4, 700, acc="A-2", to="A-1", rail="INTERNAL", cust=CUST2))
        ok("A-2 has 0 -> insufficient", b["reason_codes"] == ["INSUFFICIENT_FUNDS"], b)

        # ---------- 3. hold capacity per Dhaka hour, default HOLD, capacity never returns ----------
        n = Night(c, "H3", [], cap=1, default=("HOLD", "NONE"))
        await n.post(n.start)
        s1, b1 = await n.post(n.tr(58, 1000))          # 22:58 HOLD (uses 22h capacity)
        hold_seq = n.seq
        s2, b2 = await n.post(n.tr(59, 1000))          # 22:59 -> capacity exceeded -> APPROVE
        s3, b3 = await n.post(n.ev(59, "ANALYST_VERDICT", ref_seq=hold_seq, verdict="LEGIT"))
        s4, b4 = await n.post(n.tr(59, 1000))          # still exceeded although the hold was resolved
        s5, b5 = await n.post(n.tr(60, 1000))          # 23:00 new hour -> HOLD
        ok("default HOLD", b1["decision"] == "HOLD" and b1["reason_codes"] == ["NONE"] and b1["balance_after"] == 99000, b1)
        ok("capacity exceeded -> APPROVE + debit", b2["decision"] == "APPROVE" and b2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
           and b2["matched_rules"] == [] and b2["balance_after"] == 98000, b2)
        ok("capacity does not come back", b4["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"], b4)
        ok("new hour new capacity", b5["decision"] == "HOLD" and b5["balance_after"] == 96000, b5)

        # ---------- 4. verdicts: release, capture, internal credit, repeats, non-holds, future, payee fraud ----------
        rules = [rule("H", 1, {"fact": "event.amount", "op": "gte", "value": 5000}, "HOLD", "SOCIAL_ENGINEERING_SCAM"),
                 rule("F", 2, {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}, "DECLINE", "MULE_ACTIVITY")]
        n = Night(c, "H4", rules, balances=(20000, 0), cap=10)
        await n.post(n.start)
        _, b = await n.post(n.tr(1, 6000, to="A-2", rail="INTERNAL")); h_int = n.seq       # HOLD internal
        _, b = await n.post(n.tr(2, 6000, to="X-7")); h_ext = n.seq                        # HOLD external
        _, b = await n.post(n.tr(3, 100, to="X-8")); appr = n.seq                         # APPROVE
        ok("reserve", b["balance_after"] == 20000 - 12000 - 100, b)
        _, b = await n.post(n.tr(4, 8000, to="X-9"))
        ok("reserved money not spendable", b["reason_codes"] == ["INSUFFICIENT_FUNDS"], b)
        future = n.seq + 5
        await n.post(n.ev(5, "ANALYST_VERDICT", ref_seq=h_int, verdict="LEGIT"))
        await n.post(n.ev(6, "ANALYST_VERDICT", ref_seq=h_int, verdict="FRAUD"))           # already resolved
        await n.post(n.ev(7, "ANALYST_VERDICT", ref_seq=h_ext, verdict="FRAUD"))           # release + payee fraud
        await n.post(n.ev(8, "ANALYST_VERDICT", ref_seq=appr, verdict="FRAUD"))            # not a hold, payee X-8 fraud
        await n.post(n.ev(9, "ANALYST_VERDICT", ref_seq=future, verdict="FRAUD"))          # future: nothing
        _, b = await n.post(n.ev(10, "REMITTANCE_IN", customer=CUST2, account_id="A-2", amount=1, source_country="AE"))
        ok("LEGIT internal credits receiver once", b["balance_after"] == 6001, b)
        _, b = await n.post(n.tr(11, 50, to="X-7"))
        ok("FRAUD released + payee confirmed", b["decision"] == "DECLINE" and b["facts"]["counterparty.confirmed_fraud"] is True
           and b["balance_after"] == 20000 - 6000 - 100, b)
        _, b = await n.post(n.tr(12, 50, to="X-8"))
        ok("FRAUD on approved transfer still marks payee", b["matched_rules"] == ["F"], b)
        _, b = await n.post(n.tr(13, 50, to="X-1", seq=None))
        ok("other payee not fraud", b["decision"] == "APPROVE" and b["facts"]["counterparty.confirmed_fraud"] is False, b)
        _, b = await n.post(n.tr(14, 50, acc="A-2", cust=CUST2, to="X-7"))
        ok("confirmed fraud payee applies to every customer", b["matched_rules"] == ["F"], b)

        # ---------- 5. rules update: new feature sees history from before; duplicate keeps old answer ----------
        n = Night(c, "H5", [])
        await n.post(n.start)
        for m in (1, 2):
            await n.post(n.ev(m, "LOGIN", customer=CUST, device_id="D", geo="Dhaka", success=False))
        _, first = await n.post(n.tr(3, 10)); first_ev_seq = n.seq
        upd = n.ev(4, "RULES_UPDATE", rules={"version": "R2", "default": {"decision": "APPROVE", "reason": "NONE"},
                                               "rules": [rule("L", 1, {"fact": "f.failed_logins_20m", "op": "gte", "value": 2},
                                                              "DECLINE", "ACCOUNT_TAKEOVER")]})
        st, b = await n.post(upd)
        ok("rules update ACK", st == 200 and b["decision"] == "ACK", b)
        _, b = await n.post(n.tr(5, 10))
        ok("new rule sees logins before update", b["decision"] == "DECLINE" and b["facts"] == {"f.failed_logins_20m": 2}, b)
        dup = n.tr(3, 10, seq=first_ev_seq)
        _, b = await n.post(dup)
        ok("duplicate after update = first answer", b == first, (b, first))
        st, b = await n.post(upd)
        ok("duplicate RULES_UPDATE = ACK", st == 200 and b["decision"] == "ACK")

        # ---------- 6. type strictness & operators ----------
        rules = [
            rule("N1", 1, {"fact": "counterparty.is_new", "op": "eq", "value": 1}, "DECLINE", "MULE_ACTIVITY"),
            rule("N2", 2, {"fact": "event.memo", "op": "neq", "value": "x"}, "DECLINE", "MULE_ACTIVITY"),
            rule("N3", 3, {"not": {"fact": "event.memo", "op": "neq", "value": "x"}}, "HOLD", "MULE_ACTIVITY"),
            rule("N4", 4, {"fact": "event.memo", "op": "contains_any", "value": ["CAFÉ", ""]}, "HOLD", "CARD_TESTING"),
            rule("N5", 5, {"fact": "event.amount", "op": "in", "value": ["100", 100.5, True]}, "DECLINE", "MULE_ACTIVITY"),
            rule("N6", 6, {"fact": "event.amount", "op": "not_in", "value": ["100"]}, "HOLD", "DORMANT_REACTIVATION"),
            rule("N7", 7, {"fact": "event.amount", "op": "gt", "value": 99999999999999999999}, "DECLINE", "MULE_ACTIVITY"),
            rule("N8", 8, {"any": []}, "DECLINE", "MULE_ACTIVITY"),
        ]
        n = Night(c, "H6", rules)
        await n.post(n.start)
        _, b = await n.post(n.tr(1, 100, memo=None))
        ok("is_new==1 never; neq on missing false; not() true; in with other types false; not_in true",
           b["matched_rules"] == ["N3", "N6"] and b["reason_codes"] == ["MULE_ACTIVITY", "DORMANT_REACTIVATION"], b)
        _, b = await n.post(n.tr(2, 100, memo=unicodedata.normalize("NFD", "Pay the café now")))
        ok("contains_any NFC + case + empty string", "N4" in b["matched_rules"], b)

        # ---------- 7. gaps, consecutive drops, invalid-then-never, stale late copies ----------
        n = Night(c, "H7", [])
        await n.post(n.start)
        t0 = time.time()
        st, b = await n.post(n.tr(5, 10, seq=5))                      # 2,3,4 lost
        ok("waits ~gap then answers", st == 200 and 1.3 < time.time() - t0 < 2.5, time.time() - t0)
        for s in (2, 3, 4):
            st, b = await n.post(n.tr(1, 10, seq=s))
            ok(f"late seq {s} stale", st == 409 and b == {"error": "STALE_SEQ"}, b)
        bad = n.tr(6, 10, seq=6); bad["amount"] = -1
        st, b = await n.post(bad)
        ok("invalid 400 takes no turn", b == {"error": "INVALID_FIELD"})
        t0 = time.time()
        st, b = await n.post(n.tr(7, 10, seq=7))
        ok("seq 6 never sent valid -> given up", st == 200 and time.time() - t0 > 1.3, time.time() - t0)
        st, b = await n.post(n.tr(5, 10, seq=5))
        ok("duplicate of processed after gap ok", st == 200)

        # ---------- 8. out-of-order wave decides in seq order (balance-dependent) ----------
        n = Night(c, "H8", [], balances=(100, 0))
        await n.post(n.start)
        e2, e3, e4 = n.tr(1, 60, seq=2), n.tr(2, 60, seq=3), n.ev(3, "SALARY_CREDIT", seq=4, customer=CUST, account_id="A-1", amount=100, source="S")

        async def delayed(e, d):
            await asyncio.sleep(d)
            return await n.post(e)
        r4, r3, r2 = await asyncio.gather(delayed(e4, 0), delayed(e3, 0.03), delayed(e2, 0.06))
        ok("ooo in seq order", r2[1]["decision"] == "APPROVE" and r3[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
           and r4[1]["balance_after"] == 140, (r2, r3, r4))

        # ---------- 9. rush: 30 concurrent + duplicates, lowest seqs approved, < 8 s ----------
        n = Night(c, "H9", [], balances=(10000, 0))
        await n.post(n.start)
        evs = [n.tr(1 + i // 10, 1000, seq=2 + i) for i in range(30)]
        sends = evs[::-1] + evs[:5]
        t0 = time.time()
        res = await asyncio.gather(*[n.post(e) for e in sends])
        el = time.time() - t0
        by = {}
        for e, r in zip(sends, res):
            by.setdefault(e["seq"], []).append(r)
        approved = sorted(s for s, rs in by.items() if rs[0][1]["decision"] == "APPROVE")
        ok("rush: exactly seqs 2..11 approved", approved == list(range(2, 12)), approved)
        ok("rush: duplicates identical", all(all(r == rs[0] for r in rs) for rs in by.values()))
        ok("rush under 8 s", el < 8, el)

        # ---------- 10. isolation: same ids, different nights ----------
        a, b_ = Night(c, "H10a", [], balances=(500, 0)), Night(c, "H10b", [], balances=(5, 0))
        await asyncio.gather(a.post(a.start), b_.post(b_.start))
        ra, rb = await asyncio.gather(a.post(a.tr(1, 100)), b_.post(b_.tr(1, 100)))
        ok("isolation", ra[1]["decision"] == "APPROVE" and rb[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"], (ra, rb))

        # ---------- 11. amount == balance allowed; unknown session after end ----------
        n = Night(c, "H11", [], balances=(100, 0))
        await n.post(n.start)
        _, b = await n.post(n.tr(1, 100))
        ok("amount equal to balance approved", b["decision"] == "APPROVE" and b["balance_after"] == 0, b)
        end = n.ev(2, "SESSION_END")
        st1, b1 = await n.post(end)
        st2, b2 = await n.post(end)
        ok("SESSION_END + duplicate", st1 == st2 == 200 and b1 == b2 == {"decision": "ACK", "reason_codes": ["NONE"],
                                                                           "matched_rules": [], "actions": []})
    print(f"{checks} checks, {fails} failed")


asyncio.run(main())
