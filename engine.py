"""One night (session): ordering, ledger, holds, freezes, and the decision pipeline (§6, §10)."""
import asyncio
import json
import os
import time

from features import OUT_TYPES, MONEY_IN, MISSING, parse_ts
from rules import evaluate, graded_fact_names, SEVERITY
import compiler

# How several matched rules combine. "severity": strongest decision wins (DECLINE > HOLD > APPROVE).
# "first": the first matched rule's decision wins.
COMBINE = os.environ.get("COMBINE", "severity")
# reason_codes: "all" = reasons of all matched rules in order (dedup, NONE dropped);
# "decision" = only reasons of matched rules whose decision equals the final decision.
REASONS_MODE = os.environ.get("REASONS_MODE", "decision")

ACK_WAIT = float(os.environ.get("ACK_WAIT", "6.8")); UPGRADE_DELAYS = [float(x) for x in os.environ.get("UPGRADE_DELAYS", "15,30,60,120").split(",")]
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


SUB_FIELDS = {
    "customer": ["id", "segment", "age_band", "account_age_days", "last_active_days", "avg_monthly_out", "home_geo"],
    "counterparty": ["account_id", "bank", "name", "first_seen"],
    "merchant": ["id", "category", "country"],
    "beneficiary": ["account_id", "bank", "name"],
}


def canon(ev):
    """The event's identity for duplicate detection: only fields the problem statement lists
    (unlisted fields "may appear on any event. Ignore them."); received_at is delivery metadata."""
    from validate import TYPE_FIELDS
    keys = ["session_id", "seq", "type", "ts"] + list(TYPE_FIELDS.get(ev.get("type"), {}))
    if ev.get("type") in ("TRANSFER", "MFS_CASHOUT"):
        keys.append("memo")
    e = {}
    for k in keys:
        if k not in ev:
            continue
        v = ev[k]
        if k in SUB_FIELDS and isinstance(v, dict):
            v = {sk: v[sk] for sk in SUB_FIELDS[k] if sk in v}
        e[k] = v
    if e.get("memo") is None:
        e.pop("memo", None)
    return json.dumps(e, sort_keys=True, ensure_ascii=False)


def log(*a):
    print(*a, flush=True)


class Night:
    def __init__(self, session_id):
        self.id = session_id
        self.lock = asyncio.Lock()
        self.next_seq = 1
        self.pending = {}        # seq -> (event, canon, future)
        self.done = {}           # seq -> (canon, status, body)
        self.given_up = set()
        self.processing = None   # seq being processed (compile may await)
        self.gap_handle = None
        self.gap_for = None
        self.last_touch = time.time()
        # bank state
        self.config = None
        self.gap_ms = 1500
        self.avail = {}
        self.frozen = set()
        self.ruleset = None      # {"default":..., "rules":[compiled...], "facts":[names]}
        self.history = []        # [(event, ts)] processed, seq order
        self.by_seq = {}         # seq -> event (processed)
        self.holds = {}          # seq -> {"account","amount","to","open"}
        self.hold_used = {}      # "YYYY-MM-DDTHH" -> count
        self.fraud_payees = set()

    # ---------- ordering ----------
    async def submit(self, ev):
        """Returns (status, body) for a validated event."""
        self.last_touch = time.time()
        seq, c = ev["seq"], canon(ev)
        if seq in self.done:
            dc, st, body = self.done[seq]
            if dc != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return st, body
        if seq in self.given_up or seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        if seq in self.pending:
            _, pc, fut = self.pending[seq]
            if pc != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (ev, c, fut)
        asyncio.ensure_future(self.advance())  # separate task: a background compile must not block this reply
        return await asyncio.shield(fut)

    async def advance(self):
        async with self.lock:
            while self.next_seq in self.pending:
                seq = self.next_seq
                ev, c, fut = self.pending[seq]
                self.processing = seq
                after = None
                try:
                    res = await self.process(ev)
                    st, body = res[0], res[1]
                    after = res[2] if len(res) > 2 else None
                except Exception as e:  # never crash a night
                    log(f"[{self.id}] seq {seq} crashed: {e!r}")
                    import traceback; traceback.print_exc()
                    st, body = 200, dict(ACK)
                self.processing = None
                self.done[seq] = (c, st, body)
                del self.pending[seq]
                self.next_seq += 1
                if not fut.done():
                    fut.set_result((st, body))
                if after is not None:  # rules still compiling: keep the lock until done
                    try:
                        await after
                    except Exception as e:
                        log(f"[{self.id}] background compile error: {e!r}")
            self._arm_gap()

    def _arm_gap(self):
        if self.pending and self.next_seq not in self.pending:
            if self.gap_for == self.next_seq and self.gap_handle:
                return
            if self.gap_handle:
                self.gap_handle.cancel()
            self.gap_for = self.next_seq
            loop = asyncio.get_running_loop()
            self.gap_handle = loop.call_later(self.gap_ms / 1000.0,
                                              lambda s=self.next_seq: asyncio.ensure_future(self._gap_fired(s)))
        else:
            if self.gap_handle:
                self.gap_handle.cancel()
            self.gap_handle, self.gap_for = None, None

    async def _gap_fired(self, waited_for):
        async with self.lock:
            self.gap_handle, self.gap_for = None, None
            if self.next_seq != waited_for or self.next_seq in self.pending or not self.pending:
                return
            target = min(self.pending)
            for s in range(self.next_seq, target):
                self.given_up.add(s)
            log(f"[{self.id}] gave up seq {self.next_seq}..{target - 1}")
            self.next_seq = target
        await self.advance()

    # ---------- processing ----------
    async def process(self, ev):
        typ = ev["type"]
        t = parse_ts(ev["ts"])
        if typ == "SESSION_START":
            cfg = ev["config"]
            self.config = cfg
            self.gap_ms = cfg.get("gap_timeout_ms", 1500)
            for a in cfg["accounts"]:
                self.avail[a["account_id"]] = a["balance"]
            self.ruleset = {"default": cfg["rules"]["default"], "rules": [], "facts": []}
            self._remember(ev, t)
            return await self.rules_event(cfg["rules"])
        if typ == "RULES_UPDATE":
            self._remember(ev, t)
            return await self.rules_event(ev["rules"])
        if typ == "ANALYST_VERDICT":
            self.verdict(ev)
            self._remember(ev, t)
            return 200, dict(ACK)
        if typ in MONEY_IN:
            acc = ev["account_id"]
            self.avail[acc] += ev["amount"]
            self._remember(ev, t)
            return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                         "balance_after": self.avail[acc], "facts": {},
                         "explanation": f"Money coming in: credited {ev['amount']} Taka; no rules run."}
        if typ in OUT_TYPES:
            body = self.money_out(ev, t)
            self._remember(ev, t)
            return 200, body
        self._remember(ev, t)
        return 200, dict(ACK)

    def _remember(self, ev, t):
        self.history.append((ev, t))
        self.by_seq[ev["seq"]] = ev

    async def rules_event(self, ruleset):
        """Compile a ruleset. The expected answer is always the ACK, so we always ACK.
        If compiling takes longer than ACK_WAIT, we ACK now and keep the night's lock until it finishes,
        so later events of this night still see the new rules."""
        task = asyncio.ensure_future(self.install_rules(ruleset))
        try:
            await asyncio.wait_for(asyncio.shield(task), ACK_WAIT)
            return 200, dict(ACK)
        except asyncio.TimeoutError:
            log(f"[{self.id}] compile still running; ACK early, finishing in background")
            return 200, dict(ACK), task

    async def install_rules(self, ruleset):
        try:
            compiled = await compiler.compile_ruleset(ruleset, log=lambda m: log(f"[{self.id}] {m}"))
        except Exception as e:
            log(f"[{self.id}] COMPILATION FAILED: {e!r}")
            return False
        self.ruleset = {"default": ruleset["default"], "rules": compiled, "facts": graded_fact_names(compiled)}; self._schedule_upgrade(ruleset)
        return True

    def verdict(self, ev):
        ref, v = ev["ref_seq"], ev["verdict"]
        h = self.holds.get(ref)
        if h and h["open"]:
            h["open"] = False
            if v == "FRAUD":
                self.avail[h["account"]] += h["amount"]
            elif h["to"] is not None:
                self.avail[h["to"]] = self.avail.get(h["to"], 0) + h["amount"]
        orig = self.by_seq.get(ref)
        if v == "FRAUD" and orig is not None and orig.get("type") == "TRANSFER" and ref < ev["seq"]:
            self.fraud_payees.add(orig["counterparty"]["account_id"])

    def money_out(self, ev, t):
        acc, amt = ev["account_id"], ev["amount"]
        base = {"matched_rules": [], "actions": []}
        if acc in self.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], **base,
                    "balance_after": self.avail[acc], "facts": {},
                    "explanation": f"Declined: account {acc} is frozen."}
        if self.avail[acc] < amt:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], **base,
                    "balance_after": self.avail[acc], "facts": {},
                    "explanation": f"Declined: available balance {self.avail[acc]} is less than {amt}."}

        ctx = {"avail_before": self.avail[acc], "fraud_payees": self.fraud_payees, "history": self.history}
        cache = {}
        matched = []
        for r in self.ruleset["rules"]:
            if not r["enabled"]:
                continue
            if evaluate(r["when"], ev, t, ctx, cache):
                matched.append(r)
                if r["stop"]:
                    break

        # facts read by every enabled rule (computed even if the rule was not reached)
        facts = {}
        from features import get_fact
        for n in self.ruleset["facts"]:
            v = get_fact(n, ev, t, ctx, cache)
            facts[n] = None if v is MISSING else v

        if matched:
            if COMBINE == "first":
                decision = matched[0]["decision"]
            else:
                decision = max((r["decision"] for r in matched), key=lambda d: SEVERITY[d])
            reasons = []
            for r in matched:
                if REASONS_MODE == "decision" and r["decision"] != decision:
                    continue
                if r["reason"] != "NONE" and r["reason"] not in reasons:
                    reasons.append(r["reason"])
            reasons = reasons or ["NONE"]
        else:
            d = self.ruleset["default"]
            decision, reasons = d["decision"], [d["reason"]]
        matched_ids = [r["id"] for r in matched]

        # step 5: hold capacity
        if decision == "HOLD":
            hour = ev["ts"][:13]
            cap = self.config.get("hold_capacity_per_hour", 0)
            if self.hold_used.get(hour, 0) >= cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[hour] = self.hold_used.get(hour, 0) + 1

        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(r["decision"] == "DECLINE" and r["freeze"] for r in matched):
            actions = [{"type": "FREEZE", "account_id": acc}]
            self.frozen.add(acc)

        # step 7: money
        to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.avail[acc] -= amt
            if to is not None:
                self.avail[to] = self.avail.get(to, 0) + amt
        elif decision == "HOLD":
            self.avail[acc] -= amt
            self.holds[ev["seq"]] = {"account": acc, "amount": amt, "to": to, "open": True}

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        if matched_ids:
            expl = f"{decision} by {', '.join(matched_ids)} ({', '.join(reasons)})"
        else:
            expl = f"{decision} by default ({', '.join(reasons)})"
        if fact_txt:
            expl += f"; facts: {fact_txt}."
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids, "actions": actions,
                "balance_after": self.avail[acc], "facts": facts, "explanation": expl}

    # ---------- late upgrade: rules compiled by the fallback parser get the LLM's answer when quota returns ----------
    def _schedule_upgrade(self, ruleset):
        self._rules_token = token = object()
        if any(r["text"] not in compiler.CACHE for r in ruleset.get("rules", []) or []):
            asyncio.ensure_future(self._upgrade(ruleset, token))

    async def _upgrade(self, ruleset, token):
        for delay in UPGRADE_DELAYS:
            await asyncio.sleep(delay)
            if getattr(self, "_rules_token", None) is not token:
                return  # a newer ruleset is live
            try:
                compiled = await compiler.compile_ruleset(ruleset, log=lambda m: log(f"[{self.id}] upgrade: {m}"))
            except Exception as e:
                log(f"[{self.id}] upgrade failed: {e!r}")
                continue
            if all(r["text"] in compiler.CACHE for r in ruleset.get("rules", [])) and self._rules_token is token:
                self.ruleset = {"default": ruleset["default"], "rules": compiled, "facts": graded_fact_names(compiled)}
                log(f"[{self.id}] rules upgraded from fallback to LLM")
                return
