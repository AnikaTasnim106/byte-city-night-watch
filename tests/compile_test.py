"""Check the LLM compiler on rule texts with known answers. Run locally with your key:

  export LLM_API_KEY=...            (Windows PowerShell: $env:LLM_API_KEY="...")
  python tests/compile_test.py      (add your own cases to tests/compile_cases.json)
"""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import compiler  # noqa: E402
import re as _re


def _canon_cond(c):
    """Same meaning, same form: flatten all-in-all / any-in-any; names the table doesn't define -> undefined."""
    from features import is_known_fact
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        out = []
        for x in c[k]:
            x = _canon_cond(x)
            out += x[k] if k in x and len(x) == 1 else [x]
        return {k: out}
    if "not" in c:
        return {"not": _canon_cond(c["not"])}
    c = dict(c)
    if not is_known_fact(c["fact"]):
        c["fact"] = "undefined"
    return c


def _undef(x):
    """Facts the keyword table doesn't define all read as missing: their made-up names don't matter."""
    return _re.sub(r'"undefined\.[^"]*"', '"undefined"', x)

compiler.CACHE.clear()  # don't use the seeded cache: we want to test the LLM


async def main():
    cases = json.load(open(os.path.join(os.path.dirname(__file__), "compile_cases.json"), encoding="utf-8"))
    rules = [{"id": f"T{i}", "priority": i, "enabled": True, "text": c["text"]} for i, c in enumerate(cases)]
    ok = 0
    # compile in rulesets of up to 4 rules, like the grader would send
    for i in range(0, len(rules), 4):
        chunk = rules[i:i + 4]
        t0 = time.time()
        try:
            out = await compiler.compile_ruleset({"rules": chunk}, log=lambda m: print("   ", m[:300]))
        except Exception as e:
            print("FAILED to compile chunk:", e)
            continue
        print(f"chunk of {len(chunk)}: {len(out)} compiled in {time.time() - t0:.1f}s (model {compiler.LLM_MODEL})")
        got = {r["id"]: r for r in out}
        for r in chunk:
            exp = cases[int(r["id"][1:])]["expected"]
            if r["id"] not in got:
                print("NOT COMPILED", r["id"]); continue
            g = got[r["id"]]
            g2 = {k: g[k] for k in ("when", "decision", "reason", "freeze", "stop")}
            g2["when"] = _canon_cond(g2["when"])
            exp2 = {"freeze": False, **exp}
            exp2["when"] = _canon_cond(compiler.normalize_cond(exp2["when"]))
            if _undef(json.dumps(g2, sort_keys=True)) == _undef(json.dumps(exp2, sort_keys=True)):
                ok += 1
            else:
                print(f"\nMISMATCH {r['id']}: {r['text']}\n  expected: {json.dumps(exp2, ensure_ascii=False)}"
                      f"\n  got:      {json.dumps(g2, ensure_ascii=False)}")
    print(f"\n{ok}/{len(rules)} exactly right")


asyncio.run(main())
