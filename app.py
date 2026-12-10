"""Night Watch — Byte City Bank's real-time rule engine (RUET CSE Fest 2K27, Mission 01).

Run: uvicorn app:app --host 0.0.0.0 --port $PORT --workers 1   (ONE worker: state lives in memory)
"""
import asyncio
import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from engine import Night, log
from features import MONEY_EVENTS
from validate import validate_static, Bad

app = FastAPI()
NIGHTS = {}
NIGHT_TTL = 6 * 3600  # forget nights idle for 6 hours


def err(status, code):
    return JSONResponse({"error": code}, status_code=status)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"status": "ok", "service": "night-watch"}


@app.post("/debug/compile")
async def debug_compile(request: Request):
    """Test the rule compiler on the server (uses the server's LLM key). Locked by DEBUG_TOKEN; off if unset."""
    import os
    import compiler
    token = os.environ.get("DEBUG_TOKEN", "")
    if not token or request.headers.get("x-debug-token") != token:
        return JSONResponse({"error": "NOT_FOUND"}, status_code=404)
    body = json.loads(await request.body())
    texts = body.get("texts", [])
    compiler.ONLY_MODEL = body.get("only", "")
    if body.get("fresh"):
        for t in texts:
            compiler.CACHE.pop(t, None)
    logs = []
    t0 = time.time()
    rules = [{"id": f"T{i}", "priority": i, "enabled": True, "text": t} for i, t in enumerate(texts)]
    try:
        out = await compiler.compile_ruleset({"rules": rules}, log=logs.append)
    finally:
        compiler.ONLY_MODEL = ""
    return {"seconds": round(time.time() - t0, 2), "model": compiler.LLM_MODEL, "compiled": out, "logs": logs}


@app.post("/debug/pool")
async def debug_pool(request: Request):
    """Ping every LLM endpoint once with a tiny request and report which ones work. Locked by DEBUG_TOKEN."""
    import os
    import httpx
    import compiler
    token = os.environ.get("DEBUG_TOKEN", "")
    if not token or request.headers.get("x-debug-token") != token:
        return JSONResponse({"error": "NOT_FOUND"}, status_code=404)
    out = []
    async with httpx.AsyncClient(timeout=15) as c:
        await compiler._discover_backup_models(c, lambda m: out.append({"log": m}))
        for e in compiler.POOL:
            t0 = time.time()
            try:
                r = await c.post(e["base"].rstrip("/") + "/chat/completions",
                                 headers={"Authorization": f"Bearer {e['key']}"},
                                 json={"model": e["model"], "messages": [{"role": "user", "content": "Reply with {}"}]})
                st = r.status_code
                msg = "" if st == 200 else r.text[:150]
            except Exception as ex:
                st, msg = 0, repr(ex)[:150]
            out.append({"model": e["model"], "base": e["base"][:40], "key": e["key"][:6] + "…", "status": st,
                        "seconds": round(time.time() - t0, 2), "error": msg})
    return out


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")
    try:
        validate_static(ev)
    except Bad as b:
        return err(400, b.code)

    sid = ev["session_id"]
    night = NIGHTS.get(sid)
    if ev["type"] == "SESSION_START":
        if night is None:
            night = Night(sid)
            NIGHTS[sid] = night
    elif night is None:
        return err(400, "UNKNOWN_SESSION")

    # account checks need the night's config
    if ev["type"] in MONEY_EVENTS:
        accounts = night_accounts(night)
        if accounts is not None:
            if ev["account_id"] not in accounts:
                return err(400, "UNKNOWN_ACCOUNT")
            if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL" \
                    and ev["counterparty"]["account_id"] not in accounts:
                return err(400, "UNKNOWN_ACCOUNT")

    try:
        status, body = await asyncio.wait_for(night.submit(ev), timeout=7.6)
    except asyncio.TimeoutError:
        log(f"[{sid}] seq {ev['seq']} timed out")
        return JSONResponse({"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    return JSONResponse(body, status_code=status)


def night_accounts(night):
    if night.config is not None:
        return {a["account_id"] for a in night.config["accounts"]}
    for ev, _, _ in night.pending.values():
        if ev["type"] == "SESSION_START":
            return {a["account_id"] for a in ev["config"]["accounts"]}
    return None


async def janitor():
    while True:
        await asyncio.sleep(600)
        now = time.time()
        for sid in [s for s, n in NIGHTS.items() if now - n.last_touch > NIGHT_TTL]:
            NIGHTS.pop(sid, None)


async def keep_awake():
    """Render's free plan sleeps after 15 idle minutes; a wake-up takes ~1 minute, longer than the 8 s limit.
    Pinging our own public URL every 10 minutes counts as traffic and keeps the instance awake."""
    import os
    import httpx
    url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SELF_URL")
    if not url:
        return
    while True:
        await asyncio.sleep(600)
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                await c.get(url.rstrip("/") + "/health")
        except Exception as e:
            log(f"keep-awake ping failed: {e!r}")


@app.on_event("startup")
async def startup():
    asyncio.create_task(janitor())
    asyncio.create_task(keep_awake())
