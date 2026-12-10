"""Best-effort deterministic parser for the desk's English, used ONLY when the LLM is unavailable.

It follows the desk's published conventions (Rule Language §1.7): fixed boundary words, quoted open values,
"either/or", "both/and", "all of these:", "any one of these:", "it is not the case that", "is one of", etc.
"""
import re

QUOTE_RE = re.compile(r'"([^"]*)"|“([^”]*)”')
OUTPAY = r"(?:transfers?|mfs cash-outs?)[^()]*?bill payments?"


class ParseError(Exception):
    pass


def _protect(text):
    vals = []

    def sub(m):
        vals.append((m.group(1) or "") + (m.group(2) or ""))
        return f" QSTR{len(vals) - 1} "
    return QUOTE_RE.sub(sub, text), vals


OUTCOME_PATTERNS = [
    r"(?:,\s*)?(?:and\s+|then\s+)?(?:approve|hold|decline) it(?: for the analysts)?(?: as (?:an? )?(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation)| with no fraud reason)?",
    r"(?:,\s*)?(?:and\s+)?freeze the account",
    r"(?:,\s*)?(?:and\s+)?(?:once that matches,?\s*)?(?:don't|do not|dont) check any further rules",
    r"(?:,\s*)?(?:and\s+)?keep checking the rest",
]


def condition_text(text):
    t, vals = _protect(text)
    t = t.replace("’", "'").replace("\n", " ")
    low = t.lower()
    for p in OUTCOME_PATTERNS:
        low = re.sub(p, " ", low)
    low = re.sub(r"\(([^()]*)\)", " ", low)            # parenthetical lists of payment kinds
    low = re.sub(OUTPAY, "outpay", low)
    low = re.sub(r"outgoing payments?", "outpay", low)
    low = re.sub(r"\s+", " ", low).strip(" .,;")
    # leading/trailing connectors
    low = re.sub(r"^(?:\.|,)?\s*(?:if|when|whenever)\s+", "", low)
    low = re.sub(r"^(?:three|two|four|five) things come together\s*:", "three things:", low)
    low = re.sub(r"^(?:then\s+)", "", low)
    low = re.sub(r",?\s*then$", "", low).strip(" .,;")
    return low, vals


def _split_top(s, seps):
    for sep in seps:
        parts = [p.strip(" ,;.") for p in re.split(sep, s)]
        parts = [p for p in parts if p]
        if len(parts) > 1:
            return parts
    return [s]


def parse_group(s, vals):
    s = s.strip(" ,;.:")
    s = re.sub(r"^(?:and |also |on top of (?:both of |all of )?(?:those|that|these),? )", "", s).strip()
    parts = _split_conj(s)
    if len(parts) > 1:
        return {"all": [parse_group(p, vals) for p in parts]}
    if s.startswith("it is not the case that "):
        return {"not": parse_group(s[len("it is not the case that "):], vals)}
    if "all of an empty list of conditions" in s:
        return {"all": []}
    if "any of an empty list of conditions" in s or "one of an empty list of conditions" in s:
        return {"any": []}
    m = re.match(r"^(?:all of these|(?:two|three|four|five|\d+) things)(?: come together| hold| are true| happen)?\s*:\s*(.*)$", s)
    if m:
        return {"all": [parse_group(p, vals) for p in _list_items(m.group(1), "and")]}
    m = re.match(r"^any one of these(?: holds?| is true)?\s*:\s*(.*)$", s)
    if m:
        return {"any": [parse_group(p, vals) for p in _list_items(m.group(1), "or")]}
    if s.startswith("either "):
        parts = _split_top(s[7:], [r",? or (?!more\b|less\b)"])
        return {"any": [parse_group(p, vals) for p in parts]}
    if s.startswith("both "):
        parts = _split_top(s[5:], [r",? and (?!more\b|less\b)"])
        return {"all": [parse_group(p, vals) for p in parts]}
    return leaf(s, vals)


def _list_items(s, last):
    s = re.sub(r",?\s+" + last + r"\s+(?=[^,]*$)", ", ", s)
    return [p.strip() for p in re.split(r"[;,]\s+", s) if p.strip()]


def _split_conj(s):
    # do not split inside "either ... or ..." / "both ... and ..." tails: split before them only
    if re.match(r"^(either |both |all of these|any one of these|three things|two things|four things)", s):
        return [s]
    head_s = s.split(" either ")[0]
    parts = [p for p in re.split(r",\s*and\s+(?!more\b|less\b)|,\s+(?=it is not the case|either |both )", head_s) if p.strip()]
    if " either " in s and parts:
        parts[-1] = parts[-1] + " either " + s.split(" either ", 1)[1]
    if len(parts) == 1 and " both " not in s and not s.startswith("it is not"):
        idx = s.find(" either ")
        head = s if idx < 0 else s[:idx]
        sub = [p for p in re.split(r"\s+and\s+(?!more\b|less\b)", head) if p.strip()]
        if len(sub) > 1:
            if idx >= 0:
                sub[-1] = sub[-1] + s[idx:]
            parts = sub
    return [p.strip(" ,") for p in parts if p.strip(" ,")]


# ---------- leaves ----------
def _values(s, vals):
    return [vals[int(i)] for i in re.findall(r"qstr(\d+)", s)]


def _num(s):
    m = re.findall(r"(?<![\w.])-?\d+", s)
    if not m:
        raise ParseError("no number: " + s)
    return int(m[-1])


def _cmp(s, vals):
    """Return (op, value) from a leaf's comparison wording."""
    if "is missing or null" in s:
        return "is_missing", None
    if "contains any of these" in s:
        return "contains_any", _values(s, vals)
    if "empty list of values" in s:
        return ("not_in" if "none of" in s else "in"), []
    if re.search(r"\bis none of\b|\bnone of these\b", s):
        return "not_in", _typed_list(s, vals)
    if re.search(r"\bis one of\b|\bone of these\b", s):
        return "in", _typed_list(s, vals)
    neg = bool(re.search(r"is not equal to|is something other than", s))
    m = re.search(r"the number (-?\d+)", s)
    if m:
        return ("neq" if neg else "eq"), int(m.group(1))
    m = re.search(r"the string qstr(\d+)", s)
    if m:
        return ("neq" if neg else "eq"), vals[int(m.group(1))]
    if re.search(r"(-?\d+)(?: taka| minutes| days| percent)?(?: ago)? or more|at least (-?\d+)", s):
        return "gte", _num(re.search(r"(-?\d+)(?: taka| minutes| days| percent)?(?: ago)? or more|at least (-?\d+)", s).group(0))
    if re.search(r"(-?\d+)(?: taka| minutes| days| percent)?(?: ago)? or less|no more than (-?\d+)", s):
        return "lte", _num(re.search(r"(-?\d+)(?: taka| minutes| days| percent)?(?: ago)? or less|no more than (-?\d+)", s).group(0))
    m = re.search(r"more than (-?\d+)", s)
    if m:
        return "gt", int(m.group(1))
    m = re.search(r"less than (-?\d+)", s)
    if m:
        return "lt", int(m.group(1))
    if re.search(r"\b(true)\b", s):
        return ("neq" if neg else "eq"), True
    if re.search(r"\b(false)\b", s):
        return ("neq" if neg else "eq"), False
    q = _values(s, vals)
    if q:
        return ("neq" if neg else "eq"), q[-1]
    m = re.search(r"(?:equals?|is equal to|is|of exactly) (-?\d+)\b", s)
    if m:
        return ("neq" if neg else "eq"), int(m.group(1))
    raise ParseError("no comparison: " + s)


def _typed_list(s, vals):
    q = _values(s, vals)
    if q:
        return q
    return [x.upper() for x in re.findall(r"\b(npsb|beftn|rtgs|internal|online|pos)\b", s)]


ENUM_WORDS = [
    (r"\brtgs\b", "event.rail", "RTGS"), (r"\bnpsb\b", "event.rail", "NPSB"), (r"\bbeftn\b", "event.rail", "BEFTN"),
    (r"\binternal\b", "event.rail", "INTERNAL"),
    (r"\belderly\b", "event.customer.segment", "ELDERLY"), (r"\bstudents?\b", "event.customer.segment", "STUDENT"),
    (r"\bsalaried\b", "event.customer.segment", "SALARIED"), (r"\bbusiness customers?\b", "event.customer.segment", "BUSINESS"),
    (r"\bexpat famil", "event.customer.segment", "EXPAT_FAMILY"), (r"\bgeneral customers?\b", "event.customer.segment", "GENERAL"),
    (r"aged 60 or more|60\+", "event.customer.age_band", "60+"), (r"aged 18 to 25|18-25", "event.customer.age_band", "18-25"),
    (r"aged 26 to 35|26-35", "event.customer.age_band", "26-35"), (r"aged 36 to 45|36-45", "event.customer.age_band", "36-45"),
    (r"aged 46 to 59|46-59", "event.customer.age_band", "46-59"),
    (r"\bonline\b", "event.entry_mode", "ONLINE"), (r"point of sale|\bpos\b|in person", "event.entry_mode", "POS"),
]

TYPE_WORDS = [("mfs cash-out", "MFS_CASHOUT"), ("card payment", "CARD_TXN"), ("bill payment", "BILL_PAY"),
              ("transfer", "TRANSFER")]


def _window(s):
    m = re.search(r"in the (\d+) minutes (?:before|leading up to|prior)", s)
    return int(m.group(1)) if m else None


def _incl(s):
    if re.search(r"not counting this|excluding this|without this one|this one excluded|not including this", s):
        return False
    return bool(re.search(r"including this one|this one included|counting this one|including this|this one counts", s))


def _fixed(name, W, expected):
    """A fixed-window feature only when the said window matches; anything else is undefined (missing)."""
    return name if W in (None, expected) else "undefined.window"


def _fact(s):
    W = _window(s)
    inc = _incl(s)
    has = lambda *ws: all(w in s for w in ws)  # noqa: E731
    if has("sim"):
        return "f.mins_since_sim_swap"
    if "password" in s or "reset" in s:
        if "method" in s or " by " in s or " done " in s or "how" in s:
            return "f.last_reset_method"
        return "f.mins_since_reset"
    if "device" in s and ("change" in s or "moved" in s or "switched" in s or "changed devices" in s):
        if "new device" in s and "minutes" not in s:
            return "f.new_device"
        return "f.mins_since_device_change"
    if "log" in s and ("fail" in s or "unsuccessful" in s):
        if "same device" in s or "this device" in s:
            return _fixed("f.dev_fail_30m", W, 30)
        if "since" in s or "ago" in s:
            return "f.mins_since_fail"
        if W == 25:
            return "f.failed_25m"
        return f"f.failed_logins_{W}m" if W in (20, 30, 45, 60) else "undefined.failed_logins"
    if "log" in s and ("success" in s or "logged in" in s) and ("since" in s or "ago" in s):
        return "f.mins_since_login"
    if ("transfers or logins" in s or "logins or transfers" in s) and ("sum" in s or "total" in s or "amount" in s):
        return _fixed("f.cust_amt_60m", W, 60)
    if "different devices" in s:
        return _fixed("f.devices_60m", W, 60)
    if "different customers" in s or "different people" in s:
        return _fixed("f.dev_people_60m", W, 60)
    if "device" in s and ("10000" in s or "big" in s):
        return _fixed("f.dev_big_60m", W, 60)
    if "beneficiary" in s or "saved" in s and "payee" in s:
        return "counterparty.mins_since_beneficiary_add"
    if "different accounts" in s or "different senders" in s or "different sender" in s:
        if W == 15:
            return "f.senders_15m"
        if W == 30:
            return "f.cp_senders_30m"
        if W == 60:
            return "f.senders_to_cp_60m" if inc else "f.payers_60m"
    if "different agents" in s or "different mfs agents" in s:
        return _fixed("f.agents_90m", W, 90)
    if "confirmed" in s and "fraud" in s:
        return "counterparty.confirmed_fraud"
    if "never paid" in s or "not paid before" in s or "new payee" in s:
        return "counterparty.is_new"
    if "first paid" in s and "days" in s:
        return "counterparty.first_seen_days"
    if "first paid" in s or "first_seen" in s:
        return "event.counterparty.first_seen"
    if "memo" in s or "note" in s:
        if "latest" in s or "last" in s or "previous" in s or "earlier" in s:
            return "f.last_out_memo" if "cash-out" in s else "f.last_memo"
        return "event.memo"
    if "card" in s and ("largest" in s or "biggest" in s or "highest" in s):
        return "f.card_max_120m" if W == 120 else _fixed("f.card_max_30m", W, 30)
    if "card" in s and ("100" in s and ("or less" in s or "small" in s)):
        return _fixed("f.small_card_10m", W, 10)
    if "card" in s and ("same card" in s or "this card" in s) and W:
        return {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}.get(W, "undefined.card")
    if "cash-out" in s and ("largest" in s or "biggest" in s):
        return _fixed("f.cash_max_45m", W, 45)
    if "cash-out" in s and W == 10:
        return "f.cashouts_10m"
    if "cash-out" in s and W == 60:
        return "f.cash_count_60m"
    if "bill payment" in s and W == 20:
        return "f.bills_20m"
    if "transfer" in s and ("largest" in s or "biggest" in s):
        return _fixed("f.tr_max_60m", W, 60)
    if "outpay" in s:
        if "since" in s or "ago" in s and not W:
            return "f.mins_since_out"
        if any(w in s for w in ("total", "sum", "add up", "added up", "amount of")):
            if W == 30 and inc:
                return "f.out_sum_30m_inc"
            return f"f.out_sum_{W}m" if W in (15, 30, 60, 90) else "undefined.out_sum"
        if W == 60:
            return "f.out_cnt_60m"
        return f"f.out_count_{W}m" if W in (10, 15, 20, 25, 30) else "undefined.out_count"
    if "never paid" in s and "total" in s:
        return "f.out_new_sum_90m"
    if "hour" in s:
        return "txn.hour"
    if "usual" in s or "home" in s:
        if "where this" in s or "made in" in s or "geo" in s:
            return "txn.geo_is_home"
        return "event.customer.home_geo"
    if "percent" in s or "percentage" in s:
        return "txn.amount_pct_of_monthly_avg"
    if "average monthly" in s:
        return "event.customer.avg_monthly_out"
    if "could still spend" in s or "balance" in s:
        return "account.balance"
    if "last active" in s:
        return "event.customer.last_active_days"
    if "opened" in s or "account is" in s and "days old" in s:
        return "event.customer.account_age_days"
    if "merchant" in s and "country" in s:
        return "event.merchant.country"
    if "merchant" in s and ("category" in s or "sells" in s):
        return "event.merchant.category"
    if "bill" in s and ("kind" in s or "category" in s or "type" in s):
        return "event.biller_category"
    if "bank" in s and "payee" in s:
        return "event.counterparty.bank"
    if "payee" in s and "name" in s:
        return "event.counterparty.name"
    if "salary" in s and ("paid" in s or "source" in s or "employer" in s):
        return "event.source"
    if "remittance" in s and ("country" in s or "came from" in s):
        return "event.source_country"
    if "agent" in s:
        return "event.agent_id"
    if "made" in s and ("city" in s or "district" in s or "place" in s):
        return "event.geo"
    if "amount" in s or "taka" in s:
        return "event.amount"
    if "rail" in s or "sent by" in s or "goes over" in s:
        return "event.rail"
    if "segment" in s:
        return "event.customer.segment"
    if "age band" in s or "aged" in s:
        return "event.customer.age_band"
    if "entry mode" in s:
        return "event.entry_mode"
    for pat, fact, _ in ENUM_WORDS:
        if re.search(pat, s):
            return fact
    return "undefined.unparsed"


def leaf(s, vals):
    m = re.search(r"aged (60 or more|18 to 25|26 to 35|36 to 45|46 to 59)", s)
    if m and "one of" not in s and "none of" not in s:
        band = {"60 or more": "60+", "18 to 25": "18-25", "26 to 35": "26-35", "36 to 45": "36-45", "46 to 59": "46-59"}[m.group(1)]
        neg = bool(re.search(r"is not equal to|is something other than", s))
        return {"fact": "event.customer.age_band", "op": "neq" if neg else "eq", "value": band}
    # enum-in-words leaves ("it is sent by RTGS", "the customer is elderly")
    for pat, fact, val in ENUM_WORDS:
        if re.search(pat, s) and "qstr" not in s and not re.search(r"\d", s.replace("60+", "")):
            if fact == "event.customer.age_band" or "one of" not in s:
                return {"fact": fact, "op": "eq", "value": val}
    if re.match(r"^(?:it(?:'s| is) )?(?:an? )?(transfer|mfs cash-out|card payment|bill payment)s?$", s.strip()):
        for w, t in TYPE_WORDS:
            if w in s:
                return {"fact": "event.type", "op": "eq", "value": t}
    fact = _fact(s)
    if fact == "counterparty.is_new":
        neg = bool(re.search(r"has paid before|already paid|paid before", s)) and "never" not in s
        return {"fact": fact, "op": "eq", "value": not neg}
    if fact == "txn.geo_is_home" and not re.search(r"\b(true|false)\b", s):
        return {"fact": fact, "op": "eq", "value": not bool(re.search(r"\bnot\b|outside|away from", s))}
    op, val = _cmp(s, vals)
    return {"fact": fact, "op": op, "value": val}


def parse_condition(text):
    cond_text, vals = condition_text(text)
    return parse_group(cond_text, vals)
