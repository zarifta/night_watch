"""Edge-case nights: validation, idempotency, ordering, gaps, ledger, verdicts, concurrency."""
import asyncio
import itertools
import random
import time
from datetime import datetime, timedelta

import httpx
import pytest

from app import engine
from app.main import app

BASE = datetime.fromisoformat("2026-12-10T22:30:00+06:00")
_ids = itertools.count(1)

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
        "home_geo": "Dhaka", "account_age_days": 100, "last_active_days": 1}

R_DECLINE = {"id": "R-D", "priority": 10, "enabled": True,
             "text": "If the amount is at least 50000 Taka, decline it as mule activity, freeze the account, and keep checking the rest."}
R_HOLD = {"id": "R-H", "priority": 20, "enabled": True,
          "text": "If the amount is at least 20000 Taka, hold it for the analysts as card testing, and keep checking the rest."}


def ts(seq, extra=0):
    return (BASE + timedelta(seconds=30 * seq + extra)).isoformat()


def new_sid():
    return f"T-{next(_ids)}-{random.randint(0, 10**6)}"


def ruleset(rules, ver="R"):
    return {"version": ver, "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": rules}


def start(sid, rules=(), accounts=None, cap=5, gap=1500):
    accounts = accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                            {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}]
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(1), "received_at": ts(1),
            "config": {"night_start": ts(0), "night_end": ts(10000), "hold_capacity_per_hour": cap,
                       "gap_timeout_ms": gap, "accounts": accounts, "rules": ruleset(list(rules))}}


def transfer(sid, seq, amount, acct="A-1", cp="X-9", rail="NPSB", first_seen=None):
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(seq), "received_at": ts(seq),
            "customer": CUST, "account_id": acct, "amount": amount, "rail": rail, "device_id": "D-1",
            "geo": "Dhaka", "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen},
            "memo": "x"}


def credit(sid, seq, amount, acct="A-1"):
    return {"session_id": sid, "seq": seq, "type": "SALARY_CREDIT", "ts": ts(seq), "received_at": ts(seq),
            "customer": CUST, "account_id": acct, "amount": amount, "source": "ACME"}


def login(sid, seq):
    return {"session_id": sid, "seq": seq, "type": "LOGIN", "ts": ts(seq), "received_at": ts(seq),
            "customer": CUST, "device_id": "D-1", "geo": "Dhaka", "success": True}


def verdict(sid, seq, ref, v):
    return {"session_id": sid, "seq": seq, "type": "ANALYST_VERDICT", "ts": ts(seq), "received_at": ts(seq),
            "ref_seq": ref, "verdict": v}


def update(sid, seq, rules):
    return {"session_id": sid, "seq": seq, "type": "RULES_UPDATE", "ts": ts(seq), "received_at": ts(seq),
            "rules": ruleset(list(rules), "R2")}


@pytest.fixture
async def cl():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def post(cl, ev):
    r = await cl.post("/decide", json=ev)
    return r.status_code, r.json()


async def open_night(cl, sid, **kw):
    st, b = await post(cl, start(sid, **kw))
    assert st == 200 and b["decision"] == "ACK", (st, b)


async def test_health(cl):
    r = await cl.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


# ------------------------------------------------------------- validation
async def test_malformed_json(cl):
    r = await cl.post("/decide", content=b"{not json")
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
    r = await cl.post("/decide", content=b"[1,2]")
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})


async def test_validation_errors_and_seq_not_consumed(cl):
    sid = new_sid()
    await open_night(cl, sid)
    ev = transfer(sid, 2, 1000)

    bad = dict(ev); del bad["amount"]
    assert await post(cl, bad) == (400, {"error": "MISSING_FIELD"})
    bad = dict(ev, amount=None)
    assert await post(cl, bad) == (400, {"error": "MISSING_FIELD"})
    for amt in (0, -5, 10.5, "100", True):
        assert await post(cl, dict(ev, amount=amt)) == (400, {"error": "INVALID_FIELD"})
    assert await post(cl, dict(ev, rail="WIRE")) == (400, {"error": "INVALID_FIELD"})
    assert await post(cl, dict(ev, ts="yesterday")) == (400, {"error": "INVALID_FIELD"})
    assert await post(cl, dict(ev, type="TELEPORT")) == (400, {"error": "UNKNOWN_TYPE"})
    assert await post(cl, dict(ev, account_id="A-404")) == (400, {"error": "UNKNOWN_ACCOUNT"})
    assert await post(cl, dict(ev, session_id="nope")) == (400, {"error": "UNKNOWN_SESSION"})
    internal = transfer(sid, 2, 10, rail="INTERNAL", cp="A-404")
    assert await post(cl, internal) == (400, {"error": "UNKNOWN_ACCOUNT"})
    noseen = transfer(sid, 2, 10)
    del noseen["counterparty"]["first_seen"]
    assert await post(cl, noseen) == (400, {"error": "MISSING_FIELD"})
    # memo optional
    nomemo = transfer(sid, 2, 1000); del nomemo["memo"]
    # all the 400s above did not consume seq 2: the valid one is processed at once
    t0 = time.time()
    st, body = await post(cl, nomemo)
    assert st == 200 and body["decision"] == "APPROVE" and time.time() - t0 < 0.5
    assert body["balance_after"] == 99000


# ------------------------------------------------------------ idempotency
async def test_duplicate_returns_first_response_even_after_rules_change(cl):
    sid = new_sid()
    await open_night(cl, sid)
    ev = transfer(sid, 2, 60000)
    first = await post(cl, ev)
    assert first[1]["decision"] == "APPROVE"
    assert (await post(cl, update(sid, 3, [R_DECLINE])))[0] == 200
    again = await post(cl, dict(ev, received_at=ts(99)))   # same payload, later arrival
    assert again == first
    assert await post(cl, dict(ev, amount=60001)) == (409, {"error": "PAYLOAD_MISMATCH"})
    # balance was debited only once
    nxt = await post(cl, transfer(sid, 4, 1000))
    assert nxt[1]["balance_after"] == 100000 - 60000 - 1000


# ----------------------------------------------------- ordering and gaps
async def test_out_of_order_arrives_within_gap(cl):
    sid = new_sid()
    await open_night(cl, sid)
    a = asyncio.create_task(post(cl, transfer(sid, 3, 2000)))
    await asyncio.sleep(0.05)
    assert not a.done()
    st2 = await post(cl, transfer(sid, 2, 1000))
    st3 = await a
    assert st2[1]["balance_after"] == 99000 and st3[1]["balance_after"] == 97000


async def test_gap_timeout_then_stale(cl):
    sid = new_sid()
    await open_night(cl, sid, gap=300)
    t0 = time.time()
    st, body = await post(cl, transfer(sid, 3, 2000))   # seq 2 never arrives
    dt = time.time() - t0
    assert st == 200 and body["balance_after"] == 98000
    assert 0.25 <= dt < 1.5
    # the dropped event shows up late
    assert await post(cl, transfer(sid, 2, 1000)) == (409, {"error": "STALE_SEQ"})
    # the night keeps going
    assert (await post(cl, transfer(sid, 4, 1000)))[1]["balance_after"] == 97000


async def test_two_missing_slots(cl):
    sid = new_sid()
    await open_night(cl, sid, gap=200)
    st, body = await post(cl, transfer(sid, 4, 500))   # 2 and 3 missing
    assert st == 200 and body["balance_after"] == 99500


async def test_duplicate_of_parked_event(cl):
    sid = new_sid()
    await open_night(cl, sid, gap=300)
    ev = transfer(sid, 3, 1000)
    r = await asyncio.gather(post(cl, ev), post(cl, ev))
    assert r[0] == r[1] and r[0][0] == 200
    nxt = await post(cl, transfer(sid, 4, 1000))
    assert nxt[1]["balance_after"] == 98000   # debited once


# ---------------------------------------------------------------- ledger
async def test_credit_insufficient_and_frozen(cl):
    sid = new_sid()
    await open_night(cl, sid, rules=[R_DECLINE])
    st, b = await post(cl, credit(sid, 2, 500, acct="A-2"))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 5500
    st, b = await post(cl, transfer(sid, 3, 9000, acct="A-2"))
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["balance_after"] == 5500
    assert b["matched_rules"] == [] and b["actions"] == []
    # freeze via rule
    st, b = await post(cl, transfer(sid, 4, 70000))
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["MULE_ACTIVITY"]
    assert b["matched_rules"] == ["R-D"]
    assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert b["balance_after"] == 100000
    st, b = await post(cl, transfer(sid, 5, 10))
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["actions"] == []
    # money in still credited on a frozen account
    st, b = await post(cl, credit(sid, 6, 100))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 100100
    # the other account is untouched
    st, b = await post(cl, transfer(sid, 7, 100, acct="A-2"))
    assert b["decision"] == "APPROVE"


async def test_internal_transfer_credits_receiver(cl):
    sid = new_sid()
    await open_night(cl, sid)
    await post(cl, transfer(sid, 2, 4000, rail="INTERNAL", cp="A-2"))
    st, b = await post(cl, credit(sid, 3, 1, acct="A-2"))
    assert b["balance_after"] == 5000 + 4000 + 1


async def test_hold_verdict_flows(cl):
    sid = new_sid()
    await open_night(cl, sid, rules=[R_HOLD])
    st, b = await post(cl, transfer(sid, 2, 30000, rail="INTERNAL", cp="A-2"))
    assert b["decision"] == "HOLD" and b["reason_codes"] == ["CARD_TESTING"] and b["balance_after"] == 70000
    # held internal: receiver not credited yet
    assert (await post(cl, credit(sid, 3, 0 + 1, acct="A-2")))[1]["balance_after"] == 5001
    # FRAUD releases the reservation
    st, b = await post(cl, verdict(sid, 4, 2, "FRAUD"))
    assert st == 200 and b["decision"] == "ACK"
    assert (await post(cl, transfer(sid, 5, 100)))[1]["balance_after"] == 100000 - 100
    # repeated verdict changes nothing more
    await post(cl, verdict(sid, 6, 2, "FRAUD"))
    assert (await post(cl, transfer(sid, 7, 100)))[1]["balance_after"] == 100000 - 200
    assert "A-2" in engine.SESSIONS[sid].fraud_payees

    # LEGIT captures and credits the internal receiver
    st, b = await post(cl, transfer(sid, 8, 25000, rail="INTERNAL", cp="A-2"))
    assert b["decision"] == "HOLD"
    await post(cl, verdict(sid, 9, 8, "LEGIT"))
    st, b = await post(cl, credit(sid, 10, 1, acct="A-2"))
    assert b["balance_after"] == 5001 + 25000 + 1
    assert (await post(cl, transfer(sid, 11, 100)))[1]["balance_after"] == 100000 - 200 - 25000 - 100
    # verdict on a non-hold / unknown seq has no money effect
    await post(cl, verdict(sid, 12, 11, "FRAUD"))
    await post(cl, verdict(sid, 13, 999, "FRAUD"))
    assert (await post(cl, transfer(sid, 14, 100)))[1]["balance_after"] == 100000 - 200 - 25000 - 200


async def test_hold_capacity(cl):
    sid = new_sid()
    await open_night(cl, sid, rules=[R_HOLD], cap=1)
    b1 = (await post(cl, transfer(sid, 2, 21000)))[1]
    b2 = (await post(cl, transfer(sid, 3, 21000)))[1]
    assert b1["decision"] == "HOLD"
    assert b2["decision"] == "APPROVE" and b2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b2["matched_rules"] == ["R-H"]
    # resolving the hold does not bring capacity back
    await post(cl, verdict(sid, 4, 2, "LEGIT"))
    b3 = (await post(cl, transfer(sid, 5, 21000)))[1]
    assert b3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]


async def test_rules_update_and_default_only(cl):
    sid = new_sid()
    await open_night(cl, sid)
    assert (await post(cl, transfer(sid, 2, 10000)))[1]["decision"] == "APPROVE"
    assert (await post(cl, update(sid, 3, [R_DECLINE])))[1]["decision"] == "ACK"
    b = (await post(cl, transfer(sid, 4, 50000)))[1]
    assert b["decision"] == "DECLINE" and b["matched_rules"] == ["R-D"]
    # disabled rules are skipped completely
    sid2 = new_sid()
    await open_night(cl, sid2, rules=[dict(R_DECLINE, enabled=False)])
    assert (await post(cl, transfer(sid2, 2, 60000)))[1]["decision"] == "APPROVE"


async def test_compilation_failure(cl, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    junk = {"id": "R-X", "priority": 1, "enabled": True,
            "text": "If the weather is nice and the moon is full, decline it as card testing, and keep checking the rest."}
    sid = new_sid()
    ev = start(sid, rules=[junk])
    assert await post(cl, ev) == (422, {"error": "COMPILATION_FAILED"})
    assert await post(cl, ev) == (422, {"error": "COMPILATION_FAILED"})   # duplicate
    # night exists with no rules: default applies
    assert (await post(cl, transfer(sid, 2, 1000)))[1]["decision"] == "APPROVE"
    # a failed update keeps the previous ruleset
    assert (await post(cl, update(sid, 3, [R_DECLINE])))[0] == 200
    assert await post(cl, update(sid, 4, [junk])) == (422, {"error": "COMPILATION_FAILED"})
    assert (await post(cl, transfer(sid, 5, 60000)))[1]["decision"] == "DECLINE"


async def test_non_money_ack_and_facts(cl):
    sid = new_sid()
    await open_night(cl, sid)
    st, b = await post(cl, login(sid, 2))
    assert st == 200 and b == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


# ------------------------------------------------- concurrency / isolation
async def test_burst_same_account(cl):
    sid = new_sid()
    await open_night(cl, sid)
    seqs = list(range(2, 32))            # 30 transfers of 10000 against 100000
    random.shuffle(seqs)
    res = await asyncio.gather(*[post(cl, transfer(sid, s, 10000)) for s in seqs])
    by = {s: r for s, r in zip(seqs, res)}
    for s in range(2, 12):
        assert by[s][1]["decision"] == "APPROVE", s
        assert by[s][1]["balance_after"] == 100000 - 10000 * (s - 1)
    for s in range(12, 32):
        assert by[s][1]["decision"] == "DECLINE" and by[s][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert engine.SESSIONS[sid].balances["A-1"] == 0


async def test_sessions_are_isolated(cl):
    s1, s2 = new_sid(), new_sid()
    await open_night(cl, s1, rules=[R_DECLINE])
    await open_night(cl, s2)
    b1 = (await post(cl, transfer(s1, 2, 60000)))[1]
    b2 = (await post(cl, transfer(s2, 2, 60000)))[1]
    assert b1["decision"] == "DECLINE" and b2["decision"] == "APPROVE"
    assert (await post(cl, transfer(s1, 3, 100)))[1]["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert (await post(cl, transfer(s2, 3, 100)))[1]["balance_after"] == 100000 - 60000 - 100
