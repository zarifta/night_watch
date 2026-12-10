"""Session state, ordering buffer, idempotency and the money pipeline."""
import asyncio
import json
import logging
import os
import time

from . import compiler
from .features import OUT, compute_fact, dhaka_dt, getp
from .rules import build_ruleset, run_rules
from .validation import EVENT_FIELDS, MONEY, MONEY_IN, VErr, parse_ts, sanitize_event, validate_event

log = logging.getLogger("nightwatch")
SESSIONS = {}
SESSION_TTL = float(os.environ.get("SESSION_TTL_SEC", "300"))
IDLE_SESSION_TTL = float(os.environ.get("IDLE_SESSION_TTL_SEC", "900"))
_LAST_SWEEP = 0.0


def ack():
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def pkey(ev):
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True)


class Session:
    def __init__(self, sid, cfg):
        self.sid = sid
        self.gap = cfg["gap_timeout_ms"] / 1000.0
        self.cap = cfg["hold_capacity_per_hour"]
        self.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen = set()
        self.hist = []
        self.by_seq = {}
        self.holds = {}
        self.hold_used = {}
        self.fraud_payees = set()
        self.ruleset = build_ruleset(cfg["rules"]["default"], [])
        self.responses = {}   # seq -> (key, status, body)
        self.pending = {}     # seq -> (key, ev, compile_task, future, deadline)
        self.given_up = set()
        self.next_seq = 1
        self.timer = None
        self.timer_deadline = None
        self._waiting_compile = None
        self.last_touch = time.monotonic()

    # ---------------------------------------------------------- ordering
    async def submit(self, ev, compile_task=None, key=None):
        seq = ev["seq"]
        key = key if key is not None else pkey(ev)
        if seq in self.responses:
            k, st, body = self.responses[seq]
            return (st, body) if k == key else (409, {"error": "PAYLOAD_MISMATCH"})
        if seq in self.pending:
            k, _, _, fut, _ = self.pending[seq]
            if k != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(fut)
        if seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        deadline = loop.time() + self.gap
        self.pending[seq] = (key, ev, compile_task, fut, deadline)
        self._drain()
        self._kick()
        return await asyncio.shield(fut)

    def _after_compile(self):
        self._drain()
        self._kick()

    def _drain(self):
        while self.next_seq in self.pending:
            seq = self.next_seq
            key, ev, compile_task, fut, _ = self.pending[seq]
            if compile_task is not None and not compile_task.done():
                if self._waiting_compile is not compile_task:
                    self._waiting_compile = compile_task
                    compile_task.add_done_callback(lambda _: self._after_compile())
                return
            self._waiting_compile = None
            self.pending.pop(seq)
            compiled = None
            if compile_task is not None:
                try:
                    compiled = compile_task.result()
                except Exception:
                    log.exception("compile_task failed")
                    compiled = None
            try:
                st, body = process(self, ev, compiled)
            except Exception:
                log.exception("process failed")
                try:
                    record(self, ev, parse_ts(ev["ts"]))
                except Exception:
                    pass
                st, body = 500, {"error": "INTERNAL"}
            self.responses[seq] = (key, st, body)
            self.next_seq += 1
            if not fut.done():
                fut.set_result((st, body))

    def _kick(self):
        gap_open = bool(self.pending) and self.next_seq not in self.pending
        if not gap_open:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
                self.timer_deadline = None
            return
        earliest = min(item[4] for item in self.pending.values())
        if self.timer is not None and self.timer_deadline == earliest:
            return
        if self.timer is not None:
            self.timer.cancel()
        self.timer_deadline = earliest
        delay = max(0.0, earliest - asyncio.get_running_loop().time())
        self.timer = asyncio.get_running_loop().create_task(self._gap_wait(delay))

    async def _gap_wait(self, delay):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self.timer = None
        self.timer_deadline = None
        if self.pending and self.next_seq not in self.pending:
            first_parked = min(self.pending)
            for s in range(self.next_seq, first_parked):
                self.given_up.add(s)
            self.next_seq = first_parked
            self._drain()
            self._kick()


# ------------------------------------------------------------------ processing
def record(sess, ev, t):
    sess.hist.append({"seq": ev["seq"], "t": t, "ev": ev})
    sess.by_seq[ev["seq"]] = ev


def process(sess, ev, compiled):
    typ = ev["type"]
    t = parse_ts(ev["ts"])
    if typ == "RULES_UPDATE":
        if compiled is None:
            record(sess, ev, t)
            return 422, {"error": "COMPILATION_FAILED"}
        sess.ruleset = compiled
        record(sess, ev, t)
        return 200, ack()
    if typ == "ANALYST_VERDICT":
        out = verdict(sess, ev)
        record(sess, ev, t)
        return 200, out
    if typ in MONEY:
        out = money(sess, ev, t)
        record(sess, ev, t)
        return 200, out
    if typ == "SESSION_END":
        record(sess, ev, t)
        if SESSION_TTL > 0:
            loop = asyncio.get_running_loop()
            loop.call_later(SESSION_TTL, _evict_session, sess.sid, sess)
        return 200, ack()
    record(sess, ev, t)
    return 200, ack()


def _evict_session(sid, sess):
    if SESSIONS.get(sid) is sess and not sess.pending:
        SESSIONS.pop(sid, None)


def _maybe_sweep_idle():
    global _LAST_SWEEP
    now = time.monotonic()
    if IDLE_SESSION_TTL <= 0 or now - _LAST_SWEEP < 60.0:
        return
    _LAST_SWEEP = now
    stale = [sid for sid, s in SESSIONS.items() if not s.pending and now - s.last_touch > IDLE_SESSION_TTL]
    for sid in stale:
        SESSIONS.pop(sid, None)


def verdict(sess, ev):
    ref, v = ev["ref_seq"], ev["verdict"]
    h = sess.holds.pop(ref, None)
    if h is not None:
        if v == "FRAUD":
            sess.balances[h["acct"]] += h["amt"]
        elif h["recv"]:
            sess.balances[h["recv"]] += h["amt"]
    src = sess.by_seq.get(ref)
    if v == "FRAUD" and src is not None and src.get("type") == "TRANSFER":
        sess.fraud_payees.add(getp(src, "counterparty.account_id"))
    return ack()


def money(sess, ev, t):
    typ, acct, amt = ev["type"], ev["account_id"], ev["amount"]
    bal = sess.balances[acct]
    if typ in MONEY_IN:
        sess.balances[acct] = bal + amt
        return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                "actions": [], "balance_after": bal + amt,
                "explanation": f"Credit of {amt} Taka applied."}
    base = {"matched_rules": [], "actions": [], "balance_after": bal}
    if acct in sess.frozen:
        return {**base, "decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"],
                "explanation": "Declined: the account is frozen."}
    if bal < amt:
        return {**base, "decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"],
                "explanation": f"Declined: balance {bal} is lower than amount {amt}."}

    ctx = {"balance": bal, "fraud_payees": sess.fraud_payees, "hist": sess.hist}
    facts = {}
    for n in sess.ruleset["facts"]:
        try:
            facts[n] = compute_fact(n, ev, t, ctx)
        except Exception:
            log.exception("compute_fact failed for %s", n)
            facts[n] = None

    def get(name):
        if name.startswith("event."):
            field = name[6:]
            return getp(ev, field) if field in EVENT_FIELDS else None
        return facts.get(name)

    decision, reasons, matched, freeze = run_rules(sess.ruleset, get)

    dt = dhaka_dt(t)
    hkey = (dt.date().isoformat(), dt.hour)
    if decision == "HOLD":
        if sess.hold_used.get(hkey, 0) >= sess.cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            freeze = False
        else:
            sess.hold_used[hkey] = sess.hold_used.get(hkey, 0) + 1
    actions = []
    if decision == "DECLINE" and freeze:
        actions = [{"type": "FREEZE", "account_id": acct}]
        sess.frozen.add(acct)

    recv = None
    if typ == "TRANSFER" and ev.get("rail") == "INTERNAL":
        recv = getp(ev, "counterparty.account_id")
    after = bal
    if decision == "APPROVE":
        sess.balances[acct] = bal - amt
        if recv in sess.balances:
            sess.balances[recv] += amt
        after = sess.balances[acct]
    elif decision == "HOLD":
        after = bal - amt
        sess.balances[acct] = after
        sess.holds[ev["seq"]] = {"acct": acct, "amt": amt, "recv": recv if recv in sess.balances else None}

    return {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
            "actions": actions, "balance_after": after, "facts": facts,
            "explanation": f"{decision} ({', '.join(reasons)}); matched rules: {matched or 'none'}; "
                           f"facts: {facts}."}


# ------------------------------------------------------------------ entry point
async def handle(ev):
    try:
        typ = validate_event(ev)
    except VErr as e:
        return 400, {"error": e.code}
    raw_key = pkey(ev)
    ev = sanitize_event(ev)
    sid, seq = ev["session_id"], ev["seq"]
    _maybe_sweep_idle()
    sess = SESSIONS.get(sid)

    if typ == "SESSION_START" and sess is None:
        if seq != 1:
            return 400, {"error": "INVALID_FIELD"}
        cfg = ev["config"]
        compiled = await compiler.compile_ruleset(cfg["rules"])
        sess = SESSIONS.get(sid)
        if sess is None:
            sess = Session(sid, cfg)
            SESSIONS[sid] = sess
            t = parse_ts(ev["ts"])
            if compiled is None:
                st, body = 422, {"error": "COMPILATION_FAILED"}
            else:
                sess.ruleset = compiled
                st, body = 200, ack()
            record(sess, ev, t)
            sess.responses[seq] = (raw_key, st, body)
            sess.next_seq = seq + 1
            return st, body

    if sess is None:
        return 400, {"error": "UNKNOWN_SESSION"}

    sess.last_touch = time.monotonic()

    if typ == "SESSION_START" and seq not in sess.responses and seq not in sess.pending and seq >= sess.next_seq:
        return 400, {"error": "INVALID_FIELD"}

    if typ in MONEY:
        if ev["account_id"] not in sess.balances:
            return 400, {"error": "UNKNOWN_ACCOUNT"}
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL" \
                and ev["counterparty"]["account_id"] not in sess.balances:
            return 400, {"error": "UNKNOWN_ACCOUNT"}

    compile_task = None
    if typ == "RULES_UPDATE" and seq not in sess.responses and seq not in sess.pending \
            and seq >= sess.next_seq:
        compile_task = asyncio.create_task(compiler.compile_ruleset(ev["rules"]))
    return await sess.submit(ev, compile_task, key=raw_key)
