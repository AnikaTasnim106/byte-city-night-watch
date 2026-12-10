"""Built-in facts and history features (Rule Language §1.5, §1.6, §2).

Every feature is described by a small spec, so one generic function computes all of them.
"""
from datetime import datetime, date

OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_EVENTS = OUT_TYPES | MONEY_IN

MISSING = object()  # sentinel: fact is missing


def get_path(ev, path):
    """Dotted path into an event. Returns MISSING when absent or null."""
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    if cur is None:
        return MISSING
    return cur


def parse_ts(s):
    return datetime.fromisoformat(s)


def whole_minutes(t_from, t_to):
    secs = (t_to - t_from).total_seconds()
    return int(secs // 60)


def same_value(a, b):
    """Equality where values of different JSON types never match (True != 1)."""
    if a is MISSING or b is MISSING:
        return False
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        return False
    return a == b


def typed(v):
    """Hashable value that keeps JSON types apart (for 'number of different values')."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        return ("n", v)
    if isinstance(v, str):
        return ("s", v)
    return ("o", repr(v))


# key name -> dotted path in the event
KEYS = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


def _big(ev):
    a = get_path(ev, "amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= 10000


def _small(ev):
    a = get_path(ev, "amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= 100


def _failed(ev):
    return get_path(ev, "success") is False


def _succeeded(ev):
    return get_path(ev, "success") is True


def _new_payee(ev):
    return get_path(ev, "counterparty.first_seen") is MISSING


def F(kind, types, key, window=None, cur=False, field=None, flt=None):
    return dict(kind=kind, types=set(types), key=key, window=window, cur=cur, field=field, flt=flt)


OUT = ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"]

FEATURES = {
    "f.agents_90m": F("distinct", ["MFS_CASHOUT"], "account", 90, True, "agent_id"),
    "f.bills_20m": F("count", ["BILL_PAY"], "account", 20),
    "f.card_30m": F("count", ["CARD_TXN"], "card", 30),
    "f.card_cnt_5m": F("count", ["CARD_TXN"], "card", 5),
    "f.card_count_10m": F("count", ["CARD_TXN"], "card", 10),
    "f.card_max_120m": F("max", ["CARD_TXN"], "card", 120, True, "amount"),
    "f.card_max_30m": F("max", ["CARD_TXN"], "card", 30, False, "amount"),
    "f.card_txn_15m": F("count", ["CARD_TXN"], "card", 15),
    "f.cash_count_60m": F("count", ["MFS_CASHOUT"], "customer", 60),
    "f.cash_max_45m": F("max", ["MFS_CASHOUT"], "account", 45, False, "amount"),
    "f.cashouts_10m": F("count", ["MFS_CASHOUT"], "account", 10),
    "f.cp_senders_30m": F("distinct", ["TRANSFER"], "payee", 30, True, "account_id"),
    "f.cust_amt_60m": F("sum", ["TRANSFER", "LOGIN"], "customer", 60, False, "amount"),
    "f.dev_big_60m": F("count", ["TRANSFER", "MFS_CASHOUT"], "device", 60, flt=_big),
    "f.dev_fail_30m": F("count", ["LOGIN"], "device", 30, flt=_failed),
    "f.dev_people_60m": F("distinct", ["LOGIN", "TRANSFER"], "device", 60, False, "customer.id"),
    "f.devices_60m": F("distinct", ["LOGIN"], "customer", 60, False, "device_id"),
    "f.failed_25m": F("count", ["LOGIN"], "customer", 25, flt=_failed),
    "f.last_memo": F("last", ["TRANSFER"], "account", field="memo"),
    "f.last_out_memo": F("last", ["TRANSFER", "MFS_CASHOUT"], "account", field="memo"),
    "f.last_reset_method": F("last", ["PASSWORD_RESET"], "customer", field="method"),
    "f.mins_since_device_change": F("since", ["DEVICE_CHANGE"], "customer"),
    "f.mins_since_fail": F("since", ["LOGIN"], "customer", flt=_failed),
    "f.mins_since_login": F("since", ["LOGIN"], "customer", flt=_succeeded),
    "f.mins_since_out": F("since", OUT, "account"),
    "f.mins_since_reset": F("since", ["PASSWORD_RESET"], "customer"),
    "f.mins_since_sim_swap": F("since", ["SIM_SWAP"], "customer"),
    "f.new_device": F("last", ["DEVICE_CHANGE"], "customer", field="new_device_id"),
    "f.out_cnt_60m": F("count", OUT, "account", 60),
    "f.out_new_sum_90m": F("sum", ["TRANSFER"], "account", 90, False, "amount", flt=_new_payee),
    "f.out_sum_30m_inc": F("sum", OUT, "account", 30, True, "amount"),
    "f.payers_60m": F("distinct", ["TRANSFER"], "payee", 60, False, "account_id"),
    "f.senders_15m": F("distinct", ["TRANSFER"], "payee", 15, True, "account_id"),
    "f.senders_to_cp_60m": F("distinct", ["TRANSFER"], "payee", 60, True, "account_id"),
    "f.small_card_10m": F("count", ["CARD_TXN"], "card", 10, flt=_small),
    "f.tr_max_60m": F("max", ["TRANSFER"], "account", 60, False, "amount"),
}
for n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{n}m"] = F("count", ["LOGIN"], "customer", n, flt=_failed)
for n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{n}m"] = F("count", OUT, "account", n)
for n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{n}m"] = F("sum", OUT, "account", n, False, "amount")

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


# Event fields the keyword table defines (Rule Language §2). Anything else is "missing".
EVENT_KEYWORDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id", "event.customer.segment",
    "event.customer.age_band", "event.customer.account_age_days", "event.customer.last_active_days",
    "event.customer.avg_monthly_out", "event.customer.home_geo", "event.geo", "event.device_id", "event.rail",
    "event.memo", "event.counterparty.account_id", "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id", "event.merchant.id",
    "event.merchant.category", "event.merchant.country", "event.entry_mode", "event.biller_category",
    "event.source", "event.source_country", "event.success", "event.old_device_id", "event.new_device_id",
    "event.method", "event.beneficiary.account_id", "event.beneficiary.bank", "event.beneficiary.name",
    "event.ref_seq", "event.verdict",
}


def is_known_fact(name):
    """Names the keyword table defines (event.* paths, built-ins, features)."""
    return name in EVENT_KEYWORDS or name in BUILTINS or name in FEATURES


def compute_feature(name, ev, t, history):
    """history: list of (event, ts_datetime) already processed, in seq order."""
    spec = FEATURES[name]
    key_path = KEYS[spec["key"]]
    my_key = get_path(ev, key_path)
    if my_key is MISSING:
        return MISSING

    def qualifies(e):
        if e.get("type") not in spec["types"]:
            return False
        if not same_value(get_path(e, key_path), my_key):
            return False
        if spec["flt"] and not spec["flt"](e):
            return False
        return True

    kind, W = spec["kind"], spec["window"]
    if kind in ("last", "since"):
        for e, et in reversed(history):
            if qualifies(e):
                if kind == "since":
                    return whole_minutes(et, t)
                v = get_path(e, spec["field"])
                return v  # MISSING if that event has no such field
        return MISSING

    items = []
    for e, et in history:
        if W is not None and (t - et).total_seconds() > W * 60:
            continue
        if et > t:
            continue
        if qualifies(e):
            items.append(e)
    if spec["cur"] and qualifies(ev):
        items.append(ev)

    if kind == "count":
        return len(items)
    if kind == "distinct":
        vals = set()
        for e in items:
            v = get_path(e, spec["field"])
            if v is not MISSING:
                vals.add(typed(v))
        return len(vals)
    if kind == "sum":
        s = 0
        for e in items:
            v = get_path(e, spec["field"])
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                s += v
        return s
    if kind == "max":
        vals = [get_path(e, spec["field"]) for e in items]
        vals = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        return max(vals) if vals else MISSING
    return MISSING


def compute_builtin(name, ev, t, ctx):
    """ctx: dict with avail_before, fraud_payees, history."""
    typ = ev.get("type")
    out = typ in OUT_TYPES
    if name == "account.balance":
        return ctx["avail_before"] if out else MISSING
    if name == "txn.hour":
        return t.hour if out else MISSING
    if name == "txn.geo_is_home":
        geo = get_path(ev, "geo")
        home = get_path(ev, "customer.home_geo")
        if not out or geo is MISSING:
            return MISSING
        return same_value(geo, home)
    if name == "txn.amount_pct_of_monthly_avg":
        if not out:
            return MISSING
        amt = get_path(ev, "amount")
        avg = get_path(ev, "customer.avg_monthly_out")
        if avg is MISSING:
            avg = 0
        return (amt * 100) // max(1, avg)
    if typ != "TRANSFER":
        return MISSING
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return MISSING
        return (t.date() - date.fromisoformat(fs)).days
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in ctx["fraud_payees"]
    if name == "counterparty.mins_since_beneficiary_add":
        payee = cp.get("account_id")
        cust = get_path(ev, "customer.id")
        for e, et in reversed(ctx["history"]):
            if e.get("type") == "BENEFICIARY_ADD" and same_value(get_path(e, "customer.id"), cust) \
                    and same_value(get_path(e, "beneficiary.account_id"), payee):
                return whole_minutes(et, t)
        return MISSING
    return MISSING


def get_fact(name, ev, t, ctx, cache):
    if name in cache:
        return cache[name]
    if name in EVENT_KEYWORDS:
        v = get_path(ev, name[len("event."):])
        if isinstance(v, (list, dict)):
            v = MISSING  # a block is not a value; arrays can't be addressed
    elif name in BUILTINS:
        v = compute_builtin(name, ev, t, ctx)
    elif name in FEATURES:
        v = compute_feature(name, ev, t, ctx["history"])
    else:
        v = MISSING
    cache[name] = v
    return v
