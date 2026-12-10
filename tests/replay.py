"""Replay a night file (Night_Watch_Night_0.json format) against a running service and diff answers.

Usage: python tests/replay.py <night.json> [base_url]
Optional: --session NEWID to replay under a fresh session id (so you can replay repeatedly).
"""
import asyncio
import json
import sys
import uuid

import httpx

IGNORED = {"explanation"}


def strip(b):
    return {k: v for k, v in b.items() if k not in IGNORED} if isinstance(b, dict) else b


async def send(client, base, ev):
    r = await client.post(base + "/decide", content=json.dumps(ev, ensure_ascii=False).encode())
    try:
        body = r.json()
    except Exception:
        body = r.text
    return r.status_code, body


async def main():
    path = sys.argv[1]
    base = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else "http://127.0.0.1:8000"
    d = json.load(open(path, encoding="utf-8"))
    sid = "T-" + uuid.uuid4().hex[:8]
    dels = d["deliveries"]
    for x in dels:
        if isinstance(x.get("event"), dict) and "session_id" in x["event"]:
            x["event"]["session_id"] = sid
    ok = bad = 0
    async with httpx.AsyncClient(timeout=10) as client:
        i = 0
        while i < len(dels):
            x = dels[i]
            if x["wave"] == "seq":
                group = [x]
                i += 1
            else:  # a block of a wave is sent concurrently with small stagger
                group = [x]
                i += 1
                while i < len(dels) and dels[i]["wave"] == x["wave"] and dels[i].get("block") == x.get("block"):
                    group.append(dels[i])
                    i += 1

            orders = [w.get("order") for w in d.get("waves", []) if w.get("kind") == x["wave"] and w.get("order")]
            for o in orders:
                if sorted(o) == sorted(g["event"].get("seq") for g in group):
                    group.sort(key=lambda g: o.index(g["event"]["seq"]))

            async def one(k, g):
                await asyncio.sleep(0.02 * k)
                return await send(client, base, g["event"])

            res = await asyncio.gather(*[one(k, g) for k, g in enumerate(group)])
            for g, (st, body) in zip(group, res):
                exp = (g["status"], strip(g["body"]))
                got = (st, strip(body))
                seq = g["event"].get("seq") if isinstance(g["event"], dict) else "?"
                if exp == got:
                    ok += 1
                else:
                    bad += 1
                    print(f"MISMATCH seq {seq} ({g['event'].get('type') if isinstance(g['event'], dict) else ''})")
                    print("  expected:", json.dumps(exp, ensure_ascii=False))
                    print("  got:     ", json.dumps(got, ensure_ascii=False))
    print(f"{ok} ok, {bad} mismatched")


asyncio.run(main())
