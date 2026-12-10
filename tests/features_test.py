"""Hand-computed checks for features and built-in facts (window edges, include-current, missing values)."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from features import get_fact, MISSING, parse_ts

fails = 0
def T(m, s=0):  # minute offset from 22:00 (can roll into the next day)
    from datetime import datetime, timedelta
    d = datetime(2026, 12, 10, 22, 0, s) + timedelta(minutes=m)
    return d.strftime("%Y-%m-%dT%H:%M:%S") + "+06:00"
C1 = {"id": "C-1", "segment": "ELDERLY", "age_band": "60+", "account_age_days": 10, "last_active_days": 400,
      "avg_monthly_out": 0, "home_geo": "Dhaka"}
C2 = dict(C1, id="C-2")
def ev(seq, m, typ, s=0, **kw):
    e = {"seq": seq, "type": typ, "ts": T(m, s), "customer": kw.pop("cust", C1)}
    e.update(kw)
    return e
def tr(seq, m, amt, acc="A-1", to="X-1", fs=None, dev="D-1", memo=None, cust=C1, s=0, geo="Dhaka"):
    return ev(seq, m, "TRANSFER", s, cust=cust, account_id=acc, amount=amt, rail="NPSB", device_id=dev, geo=geo,
              counterparty={"account_id": to, "bank": "B", "name": "N", "first_seen": fs}, memo=memo)
def card(seq, m, amt, cid="K-1", s=0):
    return ev(seq, m, "CARD_TXN", s, account_id="A-1", amount=amt, card_id=cid,
              merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE")
def login(seq, m, ok, dev="D-1", cust=C1, s=0):
    return ev(seq, m, "LOGIN", s, cust=cust, device_id=dev, geo="Dhaka", success=ok)
def cash(seq, m, amt, agent, s=0):
    return ev(seq, m, "MFS_CASHOUT", s, account_id="A-1", amount=amt, agent_id=agent, geo="Dhaka")

def check(name, hist, cur, exp, avail=100000, fraud=()):
    global fails
    h = [(e, parse_ts(e["ts"])) for e in hist]
    ctx = {"avail_before": avail, "fraud_payees": set(fraud), "history": h}
    got = get_fact(name, cur, parse_ts(cur["ts"]), ctx, {})
    got = None if got is MISSING else got
    ok = got == exp and type(got) == type(exp)
    if not ok:
        fails += 1
    print(("PASS " if ok else "FAIL ") + f"{name}: got {got!r} expected {exp!r}")

# window edges: [t-10min, t] inclusive; 10:01 before is out
H = [tr(2, 0, 100), tr(3, 10, 200, s=0), card(4, 15, 50), cash(5, 19, 10, "AG1"), tr(6, 9, 1, s=59)]
H = [H[0], H[4], H[1], H[2], H[3]]
cur = tr(9, 20, 5000)
check("f.out_count_10m", H, cur, 3)              # 22:10:00 (edge, in), 22:15, 22:19 ; 22:09:59 out
check("f.out_sum_15m", H, cur, 261)              # 1 (22:09:59) + 200 + 50 + 10 ; 22:00 is 20 min before -> out
check("f.out_cnt_60m", H, cur, 5)
check("f.mins_since_out", H, cur, 1)            # 22:19 -> 22:20
check("f.out_sum_30m_inc", H, cur, 100 + 1 + 200 + 50 + 10 + 5000)
check("f.tr_max_60m", H, cur, 200)
check("f.cash_max_45m", H, cur, 10)
check("f.cashouts_10m", H, cur, 1)
check("f.card_30m", H, cur, None)               # current has no card_id -> missing
check("f.out_new_sum_90m", H + [tr(7, 19, 7, fs="2026-01-01")], cur, 100 + 1 + 200)
# include-current distinct
Hc = [cash(2, 0, 10, "AG1"), cash(3, 5, 10, "AG2"), cash(4, 6, 10, "AG1")]
check("f.agents_90m", Hc, cash(5, 10, 10, "AG3"), 3)
check("f.agents_90m", Hc, tr(5, 10, 10), 2)     # current transfer does not qualify, account key present
# payee distinct senders
Hp = [tr(2, 0, 1, acc="A-2", to="X-9", cust=C2), tr(3, 1, 1, acc="A-3", to="X-9"), tr(4, 2, 1, acc="A-2", to="X-9", cust=C2)]
curp = tr(5, 10, 1, acc="A-1", to="X-9")
check("f.payers_60m", Hp, curp, 2)
check("f.senders_to_cp_60m", Hp, curp, 3)
check("f.senders_15m", Hp, curp, 3)
check("f.cp_senders_30m", Hp, tr(5, 10, 1, acc="A-2", to="X-9", cust=C2), 2)
# logins
Hl = [login(2, 0, False), login(3, 10, False, dev="D-2"), login(4, 30, True), login(5, 40, False, cust=C2)]
curl = tr(6, 45, 10)
check("f.failed_logins_45m", Hl, curl, 2)        # 22:00 is exactly 45 min before -> in
check("f.failed_logins_30m", Hl, curl, 0)        # 22:10 is 35 before -> out
check("f.failed_25m", Hl, curl, 0)
check("f.mins_since_fail", Hl, curl, 35)
check("f.mins_since_login", Hl, curl, 15)
check("f.devices_60m", Hl, curl, 2)
check("f.dev_fail_30m", Hl, curl, 1)             # D-1 failed: 22:00 (45 before, out of 30); C2's D-1 fail at 22:40 in
check("f.dev_people_60m", Hl, curl, 2)
check("f.cust_amt_60m", Hl + [tr(6, 44, 70)], tr(7, 45, 1), 70)
# since with seconds -> rounded down
check("f.mins_since_sim_swap", [ev(2, 0, "SIM_SWAP", s=30)], tr(3, 10, 1), 9)
check("f.mins_since_sim_swap", [], tr(3, 10, 1), None)
# last memo
Hm = [tr(2, 0, 1, memo="gift"), cash(3, 1, 5, "AG"), tr(4, 2, 1, memo=None)]
check("f.last_memo", Hm, tr(5, 3, 1), None)      # latest transfer has no memo -> missing
check("f.last_out_memo", Hm[:2], tr(5, 3, 1), None)  # latest out (cash-out) has no memo field
check("f.last_memo", Hm[:2], tr(5, 3, 1), "gift")
# cards
Hk = [card(2, 0, 50), card(3, 4, 100), card(4, 5, 101), card(5, 8, 900, cid="K-2")]
curk = card(6, 10, 5000)
check("f.small_card_10m", Hk, curk, 2)
check("f.card_count_10m", Hk, curk, 3)
check("f.card_cnt_5m", Hk, curk, 1)               # 22:05 edge in, 22:04 out
check("f.card_max_30m", Hk, curk, 101)
check("f.card_max_120m", Hk, curk, 5000)          # current counts
# built-ins
check("txn.amount_pct_of_monthly_avg", [], tr(2, 0, 7), 700)  # avg 0 -> max(1,0)=1
check("txn.hour", [], tr(2, 125, 7), 0)            # 00:05 next day
check("txn.geo_is_home", [], tr(2, 0, 7, geo="Rajshahi"), False)
check("txn.geo_is_home", [], card(2, 0, 7), None)
check("counterparty.is_new", [], tr(2, 0, 7), True)
check("counterparty.first_seen_days", [], tr(2, 0, 7, fs="2026-12-08"), 2)
check("counterparty.first_seen_days", [], tr(2, 0, 7), None)
check("counterparty.confirmed_fraud", [], tr(2, 0, 7, to="X-5"), True, fraud=("X-5",))
check("counterparty.confirmed_fraud", [], card(2, 0, 7), None)
check("counterparty.mins_since_beneficiary_add",
      [ev(2, 0, "BENEFICIARY_ADD", beneficiary={"account_id": "X-1", "bank": "B", "name": "N"})], tr(3, 7, 1), 7)
check("account.balance", [], tr(2, 0, 7), 100000)
check("event.memo", [], tr(2, 0, 7), None)
check("event.customer.age_band", [], tr(2, 0, 7), "60+")
print("FAILS:", fails)
