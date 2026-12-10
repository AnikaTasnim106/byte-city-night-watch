"""Compile the test cases on the deployed server: python tests/remote_compile.py <base_url> <token> [cases.json]"""
import json, os, sys, time
import httpx
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import compiler  # noqa: E402
import re as _re


def _undef(x):
    """Facts the keyword table doesn't define all read as missing: their made-up names don't matter."""
    return _re.sub(r'"undefined\.[^"]*"', '"undefined"', x)

base, token = sys.argv[1], sys.argv[2]
cases_file = sys.argv[3] if len(sys.argv) > 3 else os.path.join(os.path.dirname(__file__), "compile_cases.json")
cases = json.load(open(cases_file, encoding="utf-8"))
ok = 0
for i in range(0, len(cases), 4):
    chunk = cases[i:i + 4]
    r = httpx.post(base + "/debug/compile", headers={"x-debug-token": token},
                   json={"texts": [c["text"] for c in chunk], "fresh": True}, timeout=60)
    d = r.json()
    print(f"chunk {i // 4}: {d.get('seconds')}s model={d.get('model')}")
    for l in d.get("logs", []):
        if "warn" in l or "fail" in l or "FALLBACK" in l or "error" in l:
            print("   log:", l[:300])
    got = {c["id"]: c for c in d.get("compiled", [])}
    for k, c in enumerate(chunk):
        g = got.get(f"T{k}")
        exp = {"freeze": False, **c["expected"]}
        exp["when"] = compiler.normalize_cond(exp["when"])
        g2 = {x: g[x] for x in ("when", "decision", "reason", "freeze", "stop")} if g else None
        if _undef(json.dumps(g2, sort_keys=True)) == _undef(json.dumps(exp, sort_keys=True)):
            ok += 1
        else:
            print(f"MISMATCH: {c['text']}\n  exp: {json.dumps(exp, ensure_ascii=False)}\n  got: {json.dumps(g2, ensure_ascii=False)}")
print(f"{ok}/{len(cases)}")
