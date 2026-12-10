"""Request validation (Problem Statement §7, §8.4). Returns an error code or None."""
import re
from datetime import datetime, date

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

# field -> kind. kinds: str, int, posint, nonneg, bool, ts, customer, counterparty, merchant,
# beneficiary, config, rules, enum:<set>
CUSTOMER_FIELDS = ["customer"]
TYPE_FIELDS = {
    "ANALYST_VERDICT": {"ref_seq": "posint", "verdict": ("enum", VERDICTS)},
    "BENEFICIARY_ADD": {"customer": "customer", "beneficiary": "beneficiary"},
    "BILL_PAY": {"customer": "customer", "account_id": "str", "amount": "posint", "biller_category": "str"},
    "CARD_TXN": {"customer": "customer", "account_id": "str", "amount": "posint", "card_id": "str",
                 "merchant": "merchant", "entry_mode": ("enum", ENTRY_MODES)},
    "DEVICE_CHANGE": {"customer": "customer", "old_device_id": "str", "new_device_id": "str"},
    "LOGIN": {"customer": "customer", "device_id": "str", "geo": "str", "success": "bool"},
    "MFS_CASHOUT": {"customer": "customer", "account_id": "str", "amount": "posint", "agent_id": "str",
                    "geo": "str"},
    "PASSWORD_RESET": {"customer": "customer", "device_id": "str", "method": "str"},
    "REMITTANCE_IN": {"customer": "customer", "account_id": "str", "amount": "posint", "source_country": "str"},
    "RULES_UPDATE": {"rules": "rules"},
    "SALARY_CREDIT": {"customer": "customer", "account_id": "str", "amount": "posint", "source": "str"},
    "SESSION_END": {},
    "SESSION_START": {"config": "config"},
    "SIM_SWAP": {"customer": "customer"},
    "TRANSFER": {"customer": "customer", "account_id": "str", "amount": "posint", "rail": ("enum", RAILS),
                 "device_id": "str", "geo": "str", "counterparty": "counterparty"},
}
MEMO_TYPES = {"TRANSFER", "MFS_CASHOUT"}


class Bad(Exception):
    def __init__(self, code):
        self.code = code


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def valid_ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        return False
    try:
        datetime.fromisoformat(v)
        return True
    except ValueError:
        return False


def need(obj, key):
    if key not in obj or obj[key] is None:
        raise Bad("MISSING_FIELD")
    return obj[key]


def check(kind, v):
    if isinstance(kind, tuple):
        if not isinstance(v, str) or v not in kind[1]:
            raise Bad("INVALID_FIELD")
        return
    if kind == "str":
        if not isinstance(v, str):
            raise Bad("INVALID_FIELD")
    elif kind == "posint":
        if not is_int(v) or v <= 0:
            raise Bad("INVALID_FIELD")
    elif kind == "nonneg":
        if not is_int(v) or v < 0:
            raise Bad("INVALID_FIELD")
    elif kind == "int":
        if not is_int(v):
            raise Bad("INVALID_FIELD")
    elif kind == "bool":
        if not isinstance(v, bool):
            raise Bad("INVALID_FIELD")
    elif kind == "ts":
        if not valid_ts(v):
            raise Bad("INVALID_FIELD")
    elif kind in ("customer", "counterparty", "merchant", "beneficiary", "config", "rules"):
        if not isinstance(v, dict):
            raise Bad("INVALID_FIELD")
        SUB[kind](v)


def _obj(fields):
    def f(o):
        # missing first, then types (an event has exactly one problem anyway)
        for k in fields:
            need(o, k)
        for k, kind in fields.items():
            check(kind, o[k])
    return f


def _counterparty(o):
    for k in ("account_id", "bank", "name"):
        need(o, k)
    if "first_seen" not in o:
        raise Bad("MISSING_FIELD")
    for k in ("account_id", "bank", "name"):
        check("str", o[k])
    fs = o["first_seen"]
    if fs is not None:
        if not isinstance(fs, str) or not DATE_RE.match(fs):
            raise Bad("INVALID_FIELD")
        try:
            date.fromisoformat(fs)
        except ValueError:
            raise Bad("INVALID_FIELD")


def _config(o):
    for k in ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms", "accounts", "rules"):
        need(o, k)
    check("ts", o["night_start"])
    check("ts", o["night_end"])
    check("nonneg", o["hold_capacity_per_hour"])
    check("nonneg", o["gap_timeout_ms"])
    if not isinstance(o["accounts"], list):
        raise Bad("INVALID_FIELD")
    for a in o["accounts"]:
        if not isinstance(a, dict):
            raise Bad("INVALID_FIELD")
        for k in ("account_id", "customer_id", "balance"):
            need(a, k)
        check("str", a["account_id"])
        check("str", a["customer_id"])
        check("int", a["balance"])
    check("rules", o["rules"])


def _rules(o):
    for k in ("version", "default", "rules"):
        need(o, k)
    if not isinstance(o["rules"], list) or not isinstance(o["default"], dict):
        raise Bad("INVALID_FIELD")
    for r in o["rules"]:
        if not isinstance(r, dict):
            raise Bad("INVALID_FIELD")
        for k in ("id", "priority", "enabled", "text"):
            need(r, k)


SUB = {
    "customer": _obj({"id": "str", "segment": ("enum", SEGMENTS), "age_band": ("enum", AGE_BANDS),
                      "account_age_days": "nonneg", "last_active_days": "nonneg",
                      "avg_monthly_out": "nonneg", "home_geo": "str"}),
    "counterparty": _counterparty,
    "merchant": _obj({"id": "str", "category": "str", "country": "str"}),
    "beneficiary": _obj({"account_id": "str", "bank": "str", "name": "str"}),
    "config": _config,
    "rules": _rules,
}


def validate_static(ev):
    """Checks that need no session state. Raises Bad."""
    if not isinstance(ev, dict):
        raise Bad("MALFORMED_JSON")
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        need(ev, k)
    if not isinstance(ev["session_id"], str):
        raise Bad("INVALID_FIELD")
    if not is_int(ev["seq"]) or ev["seq"] < 1:
        raise Bad("INVALID_FIELD")
    if not isinstance(ev["type"], str):
        raise Bad("INVALID_FIELD")
    if ev["type"] not in TYPE_FIELDS:
        raise Bad("UNKNOWN_TYPE")
    fields = TYPE_FIELDS[ev["type"]]
    for k in fields:
        need(ev, k)
    check("ts", ev["ts"])
    check("ts", ev["received_at"])
    if ev["received_at"] < ev["ts"]:  # same format & offset -> string compare works
        raise Bad("INVALID_FIELD")
    for k, kind in fields.items():
        check(kind, ev[k])
    if ev["type"] in MEMO_TYPES and ev.get("memo") is not None and not isinstance(ev["memo"], str):
        raise Bad("INVALID_FIELD")
