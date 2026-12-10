"""Condition evaluation (Rule Language §1.3, §1.4). Strict JSON types, missing => false."""
import unicodedata
from features import MISSING, get_fact, is_known_fact

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def jtype(v):
    if v is None or v is MISSING:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def _eq(a, b):
    ta, tb = jtype(a), jtype(b)
    if ta != tb or ta in ("null",):
        return False
    return a == b


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def leaf(op, fact, value):
    if op == "is_missing":
        return fact is MISSING or fact is None
    if fact is MISSING or fact is None:
        return False
    tf = jtype(fact)
    if op in ("eq", "neq"):
        if tf != jtype(value) or tf in ("array", "object"):
            return False
        return (fact == value) if op == "eq" else (fact != value)
    if op in ("gt", "gte", "lt", "lte"):
        if tf != "number" or jtype(value) != "number":
            return False
        return {"gt": fact > value, "gte": fact >= value, "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or tf in ("array", "object"):
            return False
        hit = any(_eq(fact, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if tf != "string" or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(isinstance(x, str) and _norm(x) in f for x in value)
    return False


def evaluate(cond, ev, t, ctx, cache):
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(evaluate(c, ev, t, ctx, cache) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, ev, t, ctx, cache) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], ev, t, ctx, cache)
    if "fact" in cond:
        fact = get_fact(cond["fact"], ev, t, ctx, cache)
        return leaf(cond.get("op"), fact, cond.get("value"))
    return False


def facts_read(cond, out):
    """Collect fact names (ordered, unique) a condition reads."""
    if not isinstance(cond, dict):
        return out
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any", [])):
            facts_read(c, out)
    elif "not" in cond:
        facts_read(cond["not"], out)
    elif "fact" in cond:
        n = cond["fact"]
        if n not in out:
            out.append(n)
    return out


def graded_fact_names(compiled_rules):
    """Built-ins + features read by enabled rules (no event.* fields, no unknown names)."""
    names = []
    for r in compiled_rules:
        if not r["enabled"]:
            continue
        for n in facts_read(r["when"], []):
            if n.startswith("event.") or not is_known_fact(n):
                continue
            if n not in names:
                names.append(n)
    return names
