"""Turns the desk's English rule texts into exact rules.

- Outcome (decision, reason, freeze, stop) is read deterministically: the desk always uses fixed words.
- Condition is translated by an LLM (any OpenAI-compatible API, default Gemini), then checked:
  numbers and quoted strings in the text must match the compiled values, operators must be valid.
- Results are cached by rule text, so a text is only ever translated once per process.
"""
import asyncio
import json
import os
import re
import time

import httpx

import fallback

from features import FEATURES, BUILTINS
from prompt import SYSTEM_PROMPT

LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
LLM_MODEL = os.environ.get("LLM_MODEL", "gemini-2.5-flash")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
# Reasoning effort for the "careful" call; a second fast call runs in parallel as a fallback.
LLM_EFFORT = os.environ.get("LLM_EFFORT", "low")
LLM_FAST_EFFORT = os.environ.get("LLM_FAST_EFFORT", "none")
LLM_FAST_MODEL = os.environ.get("LLM_FAST_MODEL", LLM_MODEL)
HEDGE_DELAY = float(os.environ.get("HEDGE_DELAY", "3.0"))  # start the backup request after this many seconds


def _build_pool():
    """Every (endpoint, key, model) we may use, best first. Free-tier limits are per key and per model,
    so several keys/models multiply the quota. On 429 an entry cools down and the next one is used."""
    pool = []
    keys = [k.strip() for k in LLM_API_KEY.split(",") if k.strip()]
    models = [m.strip() for m in os.environ.get("LLM_MODELS", f"{LLM_MODEL},gemini-2.5-flash-lite").split(",")
              if m.strip()]
    for m in dict.fromkeys(models):
        for k in keys:
            pool.append({"base": LLM_BASE_URL, "key": k, "model": m})
    b_keys = [k.strip() for k in os.environ.get("BACKUP_API_KEY", "").split(",") if k.strip()]
    b_base = os.environ.get("BACKUP_BASE_URL", "https://api.groq.com/openai/v1")
    for m in [x.strip() for x in os.environ.get("BACKUP_MODELS", "openai/gpt-oss-120b").split(",") if x.strip()]:
        for k in b_keys:
            pool.append({"base": b_base, "key": k, "model": m})
    for e in pool:
        e["cool_until"] = 0.0
        e["no_effort"] = False
    return pool


POOL = _build_pool()
_DISCOVERED = False
PREFERRED_BACKUP = ["openai/gpt-oss-120b", "moonshotai/kimi-k2", "qwen/qwen3-32b", "meta-llama/llama-4-maverick",
                    "llama-3.3-70b", "openai/gpt-oss-20b", "meta-llama/llama-4-scout"]


def _gemini_rank(mid):
    """Higher is better: newer version first, stable before preview, full before lite."""
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", mid)
    ver = float(m.group(1)) if m else 0.0
    return (ver, "preview" not in mid and "exp" not in mid, "lite" not in mid)


async def _discover_gemini_models(client, log):
    """Newer Google accounts can't use older models (404 'no longer available to new users').
    Add the newest available Flash models after LLM_MODEL, for every key; entries that 404 disable themselves."""
    if os.environ.get("LLM_MODELS"):
        return
    prim = [e for e in POOL if e["base"] == LLM_BASE_URL]
    if not prim:
        return
    try:
        r = await client.get(LLM_BASE_URL.rstrip("/") + "/models", headers={"Authorization": f"Bearer {prim[0]['key']}"},
                             timeout=4)
        ids = [str(m.get("id", "")).replace("models/", "") for m in r.json().get("data", [])]
    except Exception as ex:
        log(f"gemini model discovery failed: {ex!r}")
        return
    bad = ("image", "tts", "audio", "live", "embedding", "thinking", "native", "robotics", "computer", "8b")
    flash = [i for i in ids if "gemini" in i and "flash" in i and not any(b in i for b in bad)]
    flash = sorted(set(flash) - {LLM_MODEL}, key=_gemini_rank, reverse=True)[:3]
    if not flash:
        return
    keys = list(dict.fromkeys(e["key"] for e in prim))
    others = [e for e in POOL if e["base"] != LLM_BASE_URL]
    first = [e for e in prim if e["model"] == LLM_MODEL]
    POOL[:] = first + [{"base": LLM_BASE_URL, "key": k, "model": m, "cool_until": 0.0, "no_effort": False}
                       for m in flash for k in keys] + others
    log(f"gemini models: {[LLM_MODEL] + flash}")


async def _discover_backup_models(client, log):
    """Ask the backup provider which models exist, so a retired model name never wastes a request."""
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True
    await _discover_gemini_models(client, log)
    backups = [e for e in POOL if e["base"] != LLM_BASE_URL]
    if not backups or os.environ.get("BACKUP_MODELS"):
        return
    e0 = backups[0]
    try:
        r = await client.get(e0["base"].rstrip("/") + "/models", headers={"Authorization": f"Bearer {e0['key']}"},
                             timeout=4)
        ids = [m.get("id", "") for m in r.json().get("data", [])]
    except Exception as ex:
        log(f"backup model discovery failed: {ex!r}")
        return
    chosen = []
    for pref in PREFERRED_BACKUP:
        for i in ids:
            if i.startswith(pref) and i not in chosen and "guard" not in i:
                chosen.append(i)
    chosen = chosen[:2]
    if not chosen:
        return
    keys = list(dict.fromkeys(e["key"] for e in backups))
    POOL[:] = [e for e in POOL if e["base"] == LLM_BASE_URL]
    for m in chosen:
        for k in keys:
            POOL.append({"base": e0["base"], "key": k, "model": m, "cool_until": 0.0, "no_effort": False})
    log(f"backup models: {chosen}")
COMPILE_DEADLINE = float(os.environ.get("COMPILE_DEADLINE", "12.5"))  # total budget (background after ACK)
SOFT_DEADLINE = float(os.environ.get("SOFT_DEADLINE", "5.0"))  # prefer a clean fast answer after this

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
REASONS = {
    "account takeover": "ACCOUNT_TAKEOVER",
    "mule activity": "MULE_ACTIVITY",
    "social engineering scam": "SOCIAL_ENGINEERING_SCAM",
    "card testing": "CARD_TESTING",
    "dormant reactivation": "DORMANT_REACTIVATION",
    "no fraud reason": "NONE",
}

# Names an LLM may plausibly produce for a defined feature with identical meaning.
ALIASES = {
    "f.failed_logins_25m": "f.failed_25m",
    "f.out_count_60m": "f.out_cnt_60m",
    "f.card_count_5m": "f.card_cnt_5m",
    "f.card_count_15m": "f.card_txn_15m",
    "f.card_count_30m": "f.card_30m",
    "f.card_cnt_10m": "f.card_count_10m",
    "f.card_txn_10m": "f.card_count_10m",
    "f.card_txn_30m": "f.card_30m",
    "f.card_txn_5m": "f.card_cnt_5m",
    "f.cashouts_60m_customer": "f.cash_count_60m",
}

INFLIGHT = {}  # text -> asyncio.Event while some night is compiling it
CACHE = {}  # text -> compiled {"when","decision","reason","freeze","stop"}
_load_path = os.path.join(os.path.dirname(__file__), "compiled_cache.json")
if os.path.exists(_load_path):
    try:
        CACHE.update(json.load(open(_load_path, encoding="utf-8")))
    except Exception:
        pass

ENUM_VALUES = {"NPSB", "BEFTN", "RTGS", "INTERNAL", "STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY",
               "GENERAL", "18-25", "26-35", "36-45", "46-59", "60+", "ONLINE", "POS", "FRAUD", "LEGIT",
               "LOGIN", "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET", "BENEFICIARY_ADD", "TRANSFER",
               "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT"}
QUOTE_RE = re.compile(r'"([^"]*)"|“([^”]*)”')


def strip_quotes(text):
    return QUOTE_RE.sub(" QUOTED ", text)


def quoted_strings(text):
    return [a + b for a, b in QUOTE_RE.findall(text)]


DEC_WORDS = (("approve", "APPROVE"), ("hold", "HOLD"), ("decline", "DECLINE"))
# "hold" is also an ordinary verb in conditions ("when all of these hold:", "both hold"): never a decision there
NOT_DECISION_HOLD = re.compile(r"\b(?:these|those|they|both|conditions?|things|all|which|that|following|facts|true)\s+(?:all\s+)?hold\b"
                               r"|\bhold\s+(?:true|at the same time|together)\b")


def parse_outcome(text):
    """Deterministic outcome reading. Returns dict; a key is left out when the text is ambiguous."""
    t = strip_quotes(text).lower().replace("’", "'")
    # 1) the desk's outcome form: "approve it" / "hold it (for the analysts)" / "decline it"
    decs = {dec for word, dec in DEC_WORDS if re.search(r"\b" + word + r"\s+(?:it|this|the (?:payment|transfer|cash-out|card payment|bill payment|transaction|event))\b", t)}
    if len(decs) != 1:
        # 2) any decision word, ignoring "hold" used as a verb in the condition
        t2 = NOT_DECISION_HOLD.sub(" ", t)
        decs = {dec for word, dec in DEC_WORDS if re.search(r"\b" + word + r"\b", t2)}
    reasons = [code for phrase, code in REASONS.items() if phrase in t]
    freeze = bool(re.search(r"\bfreeze\b", t))  # quoted text is stripped; conditions never use the word
    stop_yes = bool(re.search(r"(?:don't|do not|dont)\s+check\s+(?:any\s+)?(?:further|more|other|remaining)\s+rules", t))
    stop_no = bool(re.search(r"keep checking", t))
    out = {}
    if len(decs) == 1:
        out["decision"] = decs.pop()
    if len(set(reasons)) == 1:
        out["reason"] = reasons[0]
    out["freeze"] = freeze
    if stop_yes != stop_no:
        out["stop"] = stop_yes
    return out


def normalize_cond(c):
    if not isinstance(c, dict):
        raise ValueError("condition is not an object")
    for k in ("all", "any"):
        if k in c:
            if not isinstance(c[k], list):
                raise ValueError(f"{k} not list")
            return {k: [normalize_cond(x) for x in c[k]]}
    if "not" in c:
        return {"not": normalize_cond(c["not"])}
    if "fact" in c:
        fact = str(c["fact"]).strip()
        fact = ALIASES.get(fact, fact)
        from features import EVENT_KEYWORDS, is_known_fact
        if not is_known_fact(fact) and "event." + fact in EVENT_KEYWORDS:
            fact = "event." + fact  # e.g. "counterparty.first_seen" is the event field, not a built-in
        if fact.startswith("f.") and not is_known_fact(fact):
            cands = feature_candidates(fact)
            if len(cands) == 1:
                fact = cands[0]  # an invented name with exactly one matching feature
        op = c.get("op")
        if op not in OPS:
            raise ValueError(f"bad op {op}")
        out = {"fact": fact, "op": op, "value": c.get("value")}
        if op in ("in", "not_in", "contains_any") and not isinstance(out["value"], list):
            out["value"] = [out["value"]]
        return out
    raise ValueError("unknown condition form")


def _walk_values(c, nums, strs):
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any", [])):
            _walk_values(x, nums, strs)
    elif "not" in c:
        _walk_values(c["not"], nums, strs)
    else:
        vals = c["value"] if isinstance(c["value"], list) else [c["value"]]
        for v in vals:
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                nums.append(v)
            elif isinstance(v, str):
                strs.append(v)


def _fact_names(c):
    if "all" in c or "any" in c:
        return [n for x in c.get("all", c.get("any", [])) for n in _fact_names(x)]
    if "not" in c:
        return _fact_names(c["not"])
    return [c["fact"]]


def check_against_text(text, cond):
    """Cheap sanity checks: every compiled number/string appears in the text, every quoted string is used."""
    problems = []
    nums, strs = [], []
    _walk_values(cond, nums, strs)
    bare = strip_quotes(text)
    text_nums = [int(x) for x in re.findall(r"(?<![\w.])-?\d+", bare)]
    for n in nums:
        if n not in text_nums:
            problems.append(f"number {n} is not in the text")
    from features import is_known_fact
    for name in _fact_names(cond):
        if not is_known_fact(name) and not name.startswith("undefined."):
            hint = feature_candidates(name, loose=True)
            extra = f" Closest keywords: {', '.join(hint)}." if hint else ""
            problems.append(f'"{name}" is not a keyword of the table: use the exact keyword whose meaning matches, '
                            f'or "undefined.<name>" only if the table has nothing with that meaning.{extra}')
    q = quoted_strings(text)
    for s in strs:
        if s not in q and s not in text and s not in ENUM_VALUES:
            problems.append(f'string "{s}" is not quoted in the text (enum values are fine if they are exact)')
    for s in q:
        if s not in strs:
            problems.append(f'quoted text "{s}" from the rule is not used as a value')
    return problems


def _extract_json(s):
    s = s.strip()
    s = re.sub(r"^```(?:json)?", "", s).strip()
    s = re.sub(r"```$", "", s).strip()
    try:
        return json.loads(s)
    except Exception:
        m = re.search(r"\{.*\}", s, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def _ordered_pool():
    """PREFER (env, comma-separated model-name parts) moves matching entries to the front, in that order."""
    pref = [p.strip() for p in os.environ.get("PREFER", "").split(",") if p.strip()]
    if ONLY_MODEL:
        return [e for e in POOL if ONLY_MODEL in e["model"]] or POOL
    if not pref:
        return POOL

    def rank(e):
        for i, p in enumerate(pref):
            if p in e["model"]:
                return i
        return len(pref)
    return sorted(POOL, key=rank)


ONLY_MODEL = ""  # set only by the debug endpoint to test one model
PER_CALL_TIMEOUT = float(os.environ.get("PER_CALL_TIMEOUT", "8"))  # one slow endpoint must not eat the whole budget


async def _call_llm(client, user_msg, effort, model=None, prefer=0):
    """Try pool entries (starting at `prefer`), skipping ones cooling down after a 429."""
    if not POOL:
        raise RuntimeError("no LLM key configured")
    pool = _ordered_pool()
    n = len(pool)
    order = [pool[(prefer + i) % n] for i in range(n)]
    usable = [e for e in order if e["cool_until"] != float("inf")]
    order = [e for e in usable if e["cool_until"] <= time.monotonic()] or usable
    if not order:
        raise RuntimeError("no usable LLM endpoint")
    last = None
    for e in order:
        body = {
            "model": e["model"],
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_msg}],
            "temperature": 0,
        }
        if effort and not e["no_effort"]:
            body["reasoning_effort"] = effort
        r = None
        for _ in range(2):
            try:
                r = await client.post(e["base"].rstrip("/") + "/chat/completions",
                                      headers={"Authorization": f"Bearer {e['key']}"}, json=body,
                                      timeout=httpx.Timeout(PER_CALL_TIMEOUT, connect=3.0))
            except httpx.HTTPError as ex:
                last, r = ex, None
                e["cool_until"] = time.monotonic() + 5
                break
            if r.status_code == 400 and "reasoning_effort" in body:  # model without reasoning control
                body.pop("reasoning_effort")
                e["no_effort"] = True
                continue
            break
        if r is None:
            continue
        if r.status_code == 200:
            try:
                return _extract_json(r.json()["choices"][0]["message"]["content"])
            except Exception as ex:
                last = ex
                continue
        last = RuntimeError(f"{e['model']}: HTTP {r.status_code} {r.text[:200]}")
        if r.status_code in (429, 500, 502, 503, 504):
            e["cool_until"] = time.monotonic() + 60  # quota or overloaded model: skip it for a minute
        elif r.status_code in (400, 401, 403, 404):  # model gone / bad key: never try this entry again
            e["cool_until"] = float("inf")
    raise last or RuntimeError("all LLM endpoints failed")


def _user_msg(rules):
    payload = [{"id": r["id"], "text": r["text"]} for r in rules]
    return ("Compile these rules. Answer with JSON only: "
            '{"rules":[{"id":...,"when":<condition>,"decision":...,"reason":...,"freeze":...,"stop":...}]}\n\n'
            + json.dumps(payload, ensure_ascii=False, indent=1))


def _finish(rule, raw):
    """Merge LLM output with the deterministic outcome; returns (compiled, problems)."""
    when = _window_guard(normalize_cond(raw.get("when", {"all": []})), rule["text"])
    oc = parse_outcome(rule["text"])
    dec = oc.get("decision", raw.get("decision"))
    reason = oc.get("reason", raw.get("reason"))
    freeze = bool(oc.get("freeze", raw.get("freeze", False))) and dec == "DECLINE"
    stop = oc.get("stop", raw.get("stop", False))
    if dec not in ("APPROVE", "HOLD", "DECLINE"):
        dec = "APPROVE"
    if reason not in set(REASONS.values()):
        reason = "NONE"
    compiled = {"when": when, "decision": dec, "reason": reason, "freeze": freeze, "stop": bool(stop)}
    return compiled, check_against_text(rule["text"], when)


async def _attempt(client, rules, effort, feedback=None, model=None, prefer=0):
    msg = _user_msg(rules)
    if feedback:
        msg += "\n\nYour previous answer had problems, fix them:\n" + feedback
    data = await _call_llm(client, msg, effort, model, prefer)
    items = data.get("rules", data if isinstance(data, list) else [])
    by_id = {str(x.get("id")): x for x in items if isinstance(x, dict)}
    results, problems = {}, []
    for r in rules:
        raw = by_id.get(r["id"])
        if raw is None:
            problems.append(f"{r['id']}: missing from answer")
            continue
        try:
            comp, probs = _finish(r, raw)
        except Exception as e:  # malformed condition
            problems.append(f"{r['id']}: {e}")
            continue
        results[r["id"]] = comp
        problems += [f"{r['id']}: {p}" for p in probs]
    return results, problems


async def compile_ruleset(ruleset, log=print):
    """Returns list of compiled rules (sorted by priority, id) or raises on total failure."""
    rules = ruleset.get("rules", []) or []
    todo = [r for r in rules if r["text"] not in CACHE]
    # texts another night is compiling right now: wait for that instead of spending quota twice
    waits = [INFLIGHT[r["text"]] for r in todo if r["text"] in INFLIGHT]
    mine = [r for r in todo if r["text"] not in INFLIGHT]
    mine = list({r["text"]: r for r in mine}.values())  # same text twice in one ruleset
    events = {}
    for r in mine:
        events[r["text"]] = INFLIGHT[r["text"]] = asyncio.Event()
    try:
        jobs = []
        if mine and POOL:
            jobs.append(_compile_texts(mine, log))
        if waits:
            jobs.append(asyncio.wait_for(asyncio.gather(*[w.wait() for w in waits]), COMPILE_DEADLINE + 1))
        if jobs:
            res = await asyncio.gather(*jobs, return_exceptions=True)
            for x in res:
                if isinstance(x, Exception):
                    log(f"LLM compile error: {x!r}")
    finally:
        for t, ev in events.items():
            ev.set()
            INFLIGHT.pop(t, None)
    compiled = []
    for r in rules:
        c = CACHE.get(r["text"])
        if c is None:
            c = fallback_compile(r["text"], log)
        if c is None:
            log(f"could not compile {r['id']}; rule skipped")
            continue
        compiled.append({"id": r["id"], "priority": r["priority"], "enabled": r["enabled"], **c})
    compiled.sort(key=lambda x: (x["priority"], x["id"]))
    return compiled


def fallback_compile(text, log):
    """Deterministic parser, used only when the LLM gave nothing (not cached, so the LLM can retry later)."""
    try:
        when = normalize_cond(fallback.parse_condition(text))
        oc = parse_outcome(text)
        dec = oc.get("decision", "APPROVE")
        comp = {"when": when, "decision": dec, "reason": oc.get("reason", "NONE"),
                "freeze": oc.get("freeze", False) and dec == "DECLINE", "stop": oc.get("stop", False)}
        log(f"FALLBACK parser used: {json.dumps(comp, ensure_ascii=False)}")
        return comp
    except Exception as e:
        log(f"fallback parser failed: {e!r}")
        return None


async def _compile_texts(todo, log):
    start = time.monotonic()
    deadline = start + COMPILE_DEADLINE
    soft = start + SOFT_DEADLINE
    async with httpx.AsyncClient(timeout=COMPILE_DEADLINE) as client:
        await _discover_backup_models(client, log)
        careful = asyncio.create_task(_attempt(client, todo, LLM_EFFORT))

        async def hedged():
            # second request only if the first is slow or failed: saves rate-limit quota
            try:
                await asyncio.wait_for(asyncio.shield(careful), HEDGE_DELAY)
                res = careful.result()
                if len(res[0]) == len(todo) and not res[1]:
                    return None
            except Exception:
                pass
            return await _attempt(client, todo, LLM_FAST_EFFORT, prefer=1)

        fast = asyncio.create_task(hedged())

        async def take(task, until):
            if task is None:
                return None
            remaining = max(0.01, until - time.monotonic())
            try:
                return await asyncio.wait_for(asyncio.shield(task), remaining)
            except asyncio.TimeoutError:
                return None
            except Exception as e:
                log(f"compile attempt failed: {e!r}")
                return None

        def clean(res):
            return bool(res) and len(res[0]) == len(todo) and not res[1]

        best = None
        res_c = await take(careful, soft)
        if clean(res_c):
            best = res_c
        else:
            res_f = await take(fast, deadline)
            if clean(res_f) and not careful.done():
                best = res_f
            else:
                if res_c is None and not careful.done():
                    res_c = await take(careful, deadline)
                cands = [x for x in (res_c, res_f) if x]
                cands.sort(key=lambda x: (-len(x[0]), len(x[1])))
                best = cands[0] if cands else None
                if best is None or best[1]:
                    # one repair round with feedback if time allows
                    if deadline - time.monotonic() > 2.0:
                        fb = "\n".join(best[1]) if best else "Answer with valid JSON for every rule id."
                        try:
                            fix = await asyncio.wait_for(_attempt(client, todo, LLM_FAST_EFFORT, fb, prefer=1),
                                                         deadline - time.monotonic())
                            if best is None or (len(fix[0]) >= len(best[0]) and len(fix[1]) < len(best[1])):
                                best = fix
                        except Exception as e:
                            log(f"repair failed: {e!r}")
        for t in (careful, fast):
            if t and not t.done():
                t.cancel()
    if best:
        results, probs = best
        if probs:
            log(f"compiled with warnings: {probs}")
        for r in todo:
            if r["id"] in results:
                CACHE[r["text"]] = results[r["id"]]
                log(f"compiled {r['id']}: {json.dumps(results[r['id']], ensure_ascii=False)}")
    log(f"compile took {time.monotonic() - start:.2f}s")


def feature_candidates(name, loose=False):
    """Defined features that an invented f.* name most likely means: same window, kind, key and event family.
    Ambiguity about whether the current event counts is only resolved from the name (inc/exc/earlier)."""
    n = name.lower()
    m = re.search(r"(\d+)m(?![a-z])", n)
    window = int(m.group(1)) if m else None
    toks = set(re.split(r"[._]", n))
    key = None
    if toks & {"cp", "payee", "payees", "payer", "payers", "sender", "senders", "counterparty"}:
        key = "payee"
    elif toks & {"dev", "device"} and not toks & {"devices"}:
        key = "device"
    elif "card" in toks:
        key = "card"
    kind = "count"
    if toks & {"sum", "amt", "total", "amount"}:
        kind = "sum"
    elif toks & {"max", "largest", "biggest"}:
        kind = "max"
    elif toks & {"senders", "payers", "agents", "devices", "people", "distinct", "uniq", "unique"}:
        kind = "distinct"
    elif toks & {"since", "mins"}:
        kind = "since"
    filt_hint = bool(toks & {"big", "large", "10000", "10k", "small", "100", "new", "never", "unseen"})
    if toks & {"current", "cur", "this", "self", "now"}:
        toks |= {"inc"}
    fam = None
    for words, f in ((("fail", "failed", "failure"), "LOGIN"), (("card",), "CARD_TXN"), (("cash", "cashout", "cashouts", "mfs", "agents"), "MFS_CASHOUT"),
                     (("bill", "bills"), "BILL_PAY"), (("out", "outgoing"), "OUT"), (("tr", "transfer", "transfers", "senders", "payers", "cp"), "TRANSFER")):
        if toks & set(words):
            fam = f
            break
    cur = None
    if toks & {"inc", "incl", "including", "with", "current", "cur"}:
        cur = True
    elif toks & {"exc", "excl", "excluding", "earlier", "prev", "before", "prior"}:
        cur = False
    if key is None:  # account vs customer must be said, except where the table has only one
        if toks & {"cust", "customer", "customers", "user"}:
            key = "customer"
        elif toks & {"acc", "acct", "account", "accounts"}:
            key = "account"
        elif fam == "LOGIN" or kind == "since":
            key = None
        elif fam in ("OUT", "BILL_PAY", "MFS_CASHOUT", "TRANSFER"):
            key = "account"
    out = []
    for fname, spec in FEATURES.items():
        if window is not None and spec["window"] != window:
            continue
        if window is None and kind != "since":
            continue
        if kind == "since" and spec["kind"] != "since":
            continue
        if kind != "since" and spec["kind"] != kind:
            continue
        if key and spec["key"] != key:
            continue
        if fam == "OUT" and len(spec["types"]) != 4:
            continue
        if fam and fam != "OUT" and (fam not in spec["types"] or len(spec["types"]) == 4):
            continue
        if fam == "LOGIN" and not spec["flt"]:
            continue
        if cur is not None and spec["cur"] != cur:
            continue
        if not loose and spec["flt"] and fam != "LOGIN" and not filt_hint:
            continue  # a filtered feature (>= 10000, <= 100, new payee) must be named as such
        if not loose and spec["cur"] and cur is None:
            continue  # "this event also counts" must be said in the name
        if not loose and fam not in (None, "OUT") and set(spec["types"]) != {fam}:
            continue  # multi-type features (logins + transfers ...) are not one event type
        out.append(fname)
    if not loose and (not fam and not key):
        return []
    return sorted(out)


def _window_guard(cond, text):
    """A windowed feature whose window ("N minutes") the text never says is a wrong keyword: the desk says
    every number in digits, so a rule about a window the table lacks reads a missing fact (Rule Language §1.6)."""
    if "all" in cond or "any" in cond:
        k = "all" if "all" in cond else "any"
        return {k: [_window_guard(x, text) for x in cond[k]]}
    if "not" in cond:
        return {"not": _window_guard(cond["not"], text)}
    spec = FEATURES.get(cond.get("fact"))
    if spec and spec["window"]:
        w = spec["window"]
        if not re.search(r"(?<!\d)" + str(w) + r"(?:\s*|-)min", strip_quotes(text).lower()):
            return {**cond, "fact": f"undefined.window_{w}_not_said"}
    return cond
