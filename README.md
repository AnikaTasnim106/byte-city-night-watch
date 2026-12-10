# Night Watch — Byte City Bank rule engine

Team submission for **BYTE CITY AI Hackathon, RUET CSE Fest 2K27 — Mission 01 (online preliminary)**.

A single HTTP service that receives every event of a simulated banking night, puts it back in order, keeps the
bank's ledger, turns the risk desk's spoken English rules into exact rules, and answers each event synchronously.

## Endpoints
- `GET /health` → `{"status":"ok"}`
- `POST /decide` → one event in, one decision out (Problem Statement §7–§8)

## How it works
| File | What it does |
|---|---|
| `app.py` | HTTP layer. Parses JSON, validates (`400` errors), finds the night, checks accounts, hands the event to the night. |
| `validate.py` | Every schema check: required fields, types, enums, timestamps, positive integer amounts. |
| `engine.py` | One `Night` per `session_id`. **Ordering**: events wait until every lower `seq` is processed; a missing `seq` is given up after `gap_timeout_ms` and a late copy gets `409 STALE_SEQ`. **Idempotency**: answers are stored per `seq`; a duplicate gets the stored answer, a different payload gets `409 PAYLOAD_MISMATCH`. **Pipeline** (§10.2): money in → frozen → funds → rules → hold capacity → freeze → apply. Holds reserve money; analyst verdicts release or capture it. |
| `features.py` | Built-in facts and all history features from the keyword table, described as small specs (kind, event types, key, window, include-current, filter) and computed by one generic function over the night's history. |
| `rules.py` | Condition evaluation with strict JSON types (booleans are never numbers, missing/null → leaf is false, `is_missing`, NFC + lower-case `contains_any`). |
| `compiler.py`, `prompt.py` | Rule compiler. The **outcome** (decision, reason, freeze, stop) is read deterministically from the desk's fixed words. The **condition** is translated by an LLM (Gemini through its OpenAI-compatible API) using the keyword table, then checked: every number and quoted string in the text must appear in the compiled rule. Two calls run in parallel (careful + fast) within the 8 s limit; compiled rules are cached by text. |

Concurrency: one asyncio event loop and one lock per night, so events of a night are applied strictly one at a time
in `seq` order (no double-spend in a rush), while different nights run independently.

## Run
```bash
pip install -r requirements.txt
export LLM_API_KEY=...            # Gemini key (never committed)
uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1
python tests/replay.py path/to/Night_Watch_Night_0.json http://127.0.0.1:8000
python tests/scenarios.py http://127.0.0.1:8000
python tests/compile_test.py
```
Must run with **one worker**: all state is in memory.

Environment variables:
- `LLM_API_KEY`: one or more Gemini keys, comma-separated (free-tier limits are per key and per model)
- `LLM_MODELS`: models to rotate through (default `gemini-2.5-flash,gemini-2.5-flash-lite`)
- `BACKUP_API_KEY`: optional Groq key(s); `BACKUP_MODELS` (default `openai/gpt-oss-120b,llama-3.3-70b-versatile`)
- `COMBINE`, `REASONS_MODE`: how several matched rules combine (default: strictest decision wins)
- `DEBUG_TOKEN`: enables `POST /debug/compile` for testing the compiler; unset = endpoint off

When an LLM endpoint answers 429 it cools down for 30 s and the next key/model/provider is used.
If none answers, a deterministic parser (`fallback.py`) compiles the rule so the night never runs without rules.

## AI assistants used
- Claude (Anthropic) — coding assistant while building.
- Google Gemini — used at runtime to translate the English rule texts into the rule language.

Every team member can explain the code.
