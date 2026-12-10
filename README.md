# Night Watch: Byte City Bank rule engine

Submission for **BYTE CITY AI Hackathon, RUET CSE Fest 2K27, Mission 01 (online preliminary)**.

One HTTP service that receives every event of a simulated banking night, puts the night back in order, keeps the
bank's ledger, turns the risk desk's spoken English rules into exact rules, and answers every event synchronously.

- Live: `https://byte-city-night-watch.onrender.com`
- `GET /health` → `{"status":"ok"}`
- `POST /decide` → one event in, one decision out (Problem Statement §7–§8)

## How it works
| File | What it does |
|---|---|
| `app.py` | HTTP layer: parses JSON itself (so bad JSON gets `MALFORMED_JSON`), validates, finds the night, checks accounts, hands the event to the night. Pings itself every 10 min so the free instance never sleeps. |
| `validate.py` | Every schema check: required fields, types, enums, timestamps, positive integer amounts → the exact 400 code. |
| `engine.py` | One `Night` per `session_id`. **Ordering:** events wait until every lower `seq` is processed; a missing `seq` is given up after `gap_timeout_ms` and a late copy gets `409 STALE_SEQ`. **Idempotency:** answers are stored per `seq`; a duplicate (even with a different `received_at` or extra unlisted fields) gets the stored answer, a changed payload gets `409 PAYLOAD_MISMATCH`. **Pipeline (§10.2):** money in → frozen → funds → rules → hold capacity per Dhaka hour → freeze → apply. Strictest matched decision wins (DECLINE > HOLD > APPROVE); `reason_codes` come from the rules with the winning decision, `NONE` dropped when other reasons exist. Holds reserve money; analyst verdicts release or capture it and mark fraudulent payees. |
| `features.py` | All built-in facts and every feature of the keyword table, each described as a small spec (kind, event types, key, window, whether this event counts, filter) and computed by one generic function over the night's history. |
| `rules.py` | Condition evaluation with strict JSON types (booleans are never numbers; missing/null → leaf is false; `is_missing`; NFC + lower-case `contains_any`). |
| `compiler.py`, `prompt.py` | Rule compiler. The **outcome** (decision, reason, freeze, stop) is read by code from the desk's fixed words. The **condition** is translated by an LLM with the full keyword table, then checked: every number and quoted value must appear in the text, keyword names must exist, a feature's window must be said in the text. Results are cached by text and shared across nights. Slow LLM → the rules event is ACKed in time and compiling finishes in the background. Rate-limited → next model/key in the pool. |
| `fallback.py` | Deterministic parser used only if every LLM endpoint fails; such rules are re-compiled by the LLM in the background (15/30/60/120 s) and replaced when it answers. |

Concurrency: one asyncio event loop, one lock per night. Events of a night are applied strictly one at a time in
`seq` order (no double spend in a rush of 30 requests); different nights run independently.

## Run
```bash
pip install -r requirements.txt
export LLM_API_KEY=...            # never committed
uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1    # ONE worker: state lives in memory
```

Environment variables:
- `LLM_API_KEY`: Gemini key(s), comma-separated. Newer Flash models are discovered automatically.
- `BACKUP_API_KEY`: Groq key(s), comma-separated. Available models are discovered automatically.
- `PREFER`: model order, e.g. `gemini-2.5-flash,gemini-3.6-flash,gpt-oss-120b`
- `DEBUG_TOKEN`: enables `/debug/compile` and `/debug/pool` for testing; unset = off (it is unset in production)

## Tests (`tests/`)
| Script | Checks |
|---|---|
| `replay.py` | Replays the official Night 0 against a server: 7/7 |
| `validation_test.py` | Every field of every event type missing / null / wrong type, bad timestamps, bad JSON: 585 checks |
| `hard_test.py` | Priority ties, stop, disabled rules, holds and capacity, verdicts, freezes, rules updates, gaps, out-of-order, rush of 30, isolation: 40 checks |
| `features_test.py` | Hand-computed feature values: window edges, include-current, missing values: 48 checks |
| `chaos.py` | The same random night in order vs. shuffled with duplicates: identical answers |
| `scenarios.py` | End-to-end smoke test over HTTP |
| `remote_compile.py` | Rule compiler on the deployed server against `compile_cases*.json` (47 rule texts) |

## AI assistants used
- Claude (Anthropic): coding assistant while building.
- Google Gemini and Groq-hosted models: used at runtime to translate the English rule texts.
- Gemini was also used to review the code against the specification.

Every team member can explain the code.
