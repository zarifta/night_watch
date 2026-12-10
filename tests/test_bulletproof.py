"""Adversarial & spec-trap regression suite for bulletproof Night Watch verification."""
import ast
import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app import compiler, engine, parser
from app.main import app

BASE = datetime.fromisoformat("2026-12-10T23:50:00+06:00")
CUST = {
    "id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
    "home_geo": "Dhaka", "account_age_days": 365, "last_active_days": 2,
}


def ts(offset_sec: int) -> str:
    return (BASE + timedelta(seconds=offset_sec)).isoformat()


def start_ev(sid, rules=(), cap=5, gap=250, accounts=None, seq=1, ns=None, ne=None):
    accounts = accounts if accounts is not None else [
        {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
        {"account_id": "A-2", "customer_id": "C-2", "balance": 50000},
    ]
    return {
        "session_id": sid, "seq": seq, "type": "SESSION_START",
        "ts": ts(0), "received_at": ts(0),
        "config": {
            "night_start": ns or ts(0),
            "night_end": ne or ts(7200),
            "hold_capacity_per_hour": cap,
            "gap_timeout_ms": gap,
            "accounts": accounts,
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": list(rules),
            },
        },
    }


@pytest.fixture
async def cl():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


# ------------------------------------------------------------ 1. Strict JSON & Config Validation
async def test_rfc8259_strict_json_rejects_nan_and_infinity(cl):
    for bad_raw in [
        b'{"session_id":"S","amount":NaN}',
        b'{"session_id":"S","amount":Infinity}',
        b'{"session_id":"S","amount":-Infinity}',
        b"",
        b"\xff\xfe\x00",
        b'"just a string"',
        b"123",
    ]:
        r = await cl.post("/decide", content=bad_raw)
        assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})


async def test_session_start_seq_and_config_edge_cases(cl):
    # SESSION_START with seq != 1 on brand-new session -> 400 INVALID_FIELD, does not create session
    sid = "BP-START-1"
    r = await cl.post("/decide", json=start_ev(sid, seq=2))
    assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})
    assert sid not in engine.SESSIONS

    # Negative opening balance -> 400 INVALID_FIELD
    r = await cl.post("/decide", json=start_ev(
        "BP-NEG-BAL", accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": -1}]
    ))
    assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})

    # Duplicate account_id in config.accounts -> 400 INVALID_FIELD
    r = await cl.post("/decide", json=start_ev(
        "BP-DUP-ACCT", accounts=[
            {"account_id": "A-1", "customer_id": "C-1", "balance": 100},
            {"account_id": "A-1", "customer_id": "C-2", "balance": 200},
        ]
    ))
    assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})

    # night_end < night_start -> 400 INVALID_FIELD
    r = await cl.post("/decide", json=start_ev("BP-BAD-WIN", ns=ts(500), ne=ts(100)))
    assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})

    # Open valid session, then test mid-night SESSION_START at fresh seq=2 -> 400 INVALID_FIELD (seq 2 unconsumed!)
    r = await cl.post("/decide", json=start_ev(sid, seq=1))
    assert r.status_code == 200
    r = await cl.post("/decide", json=start_ev(sid, seq=2))
    assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})

    # Conflicting SESSION_START at seq=1 -> 409 PAYLOAD_MISMATCH
    r = await cl.post("/decide", json=start_ev(sid, seq=1, cap=99))
    assert (r.status_code, r.json()) == (409, {"error": "PAYLOAD_MISMATCH"})

    # seq=2 is still unconsumed and succeeds immediately
    login = {
        "session_id": sid, "seq": 2, "type": "LOGIN", "ts": ts(10), "received_at": ts(10),
        "customer": CUST, "device_id": "D-1", "geo": "Dhaka", "success": True,
    }
    r = await cl.post("/decide", json=login)
    assert r.status_code == 200 and r.json()["decision"] == "ACK"


# ------------------------------------------------------------ 2. Decoy / Unlisted Fields (§7.2 & §1.5)
async def test_unlisted_decoy_fields_are_completely_ignored(cl, monkeypatch):
    sid = "BP-DECOY"
    # Inject a pre-compiled rule in CACHE that tries to read event.risk_score, event.received_at, and txn.geo_is_home
    t_risk = "Synthetic rule reading decoy event.risk_score."
    t_geo = "If whether the event location is the customer's home city equals true, hold it for the analysts as card testing, and keep checking the rest."
    compiler.CACHE[t_risk] = {
        "when": {"any": [
            {"fact": "event.risk_score", "op": "gte", "value": 1},
            {"fact": "event.received_at", "op": "eq", "value": ts(10)},
        ]},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
        "stop": True,
    }
    rules = [
        {"id": "R-RISK", "priority": 10, "enabled": True, "text": t_risk},
        {"id": "R-GEO", "priority": 20, "enabled": True, "text": t_geo},
    ]
    r = await cl.post("/decide", json=start_ev(sid, rules=rules))
    assert r.status_code == 200

    # BILL_PAY has NO geo in schema; inject decoy "geo": "Dhaka", "risk_score": 999, "trace_id": "req-1"
    bp = {
        "session_id": sid, "seq": 2, "type": "BILL_PAY", "ts": ts(10), "received_at": ts(10),
        "customer": {**CUST, "extra_cust_flag": True},
        "account_id": "A-1", "amount": 1000, "biller_category": "ELECTRICITY",
        "geo": "Dhaka",          # decoy! BILL_PAY does not carry geo
        "risk_score": 999,       # decoy unlisted field!
        "trace_id": "req-1",     # decoy transport field!
    }
    r1 = await cl.post("/decide", json=bp)
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["decision"] == "APPROVE"
    assert b1["matched_rules"] == []
    # txn.geo_is_home MUST be null on BILL_PAY despite decoy "geo": "Dhaka"!
    assert b1["facts"] == {"txn.geo_is_home": None}

    # Duplicate delivery with different received_at replays 200; differing extra payload key triggers 409 PAYLOAD_MISMATCH
    bp_dup = {**bp, "received_at": ts(999)}
    r2 = await cl.post("/decide", json=bp_dup)
    assert r2.status_code == 200 and r2.json() == b1
    bp_mismatch = {**bp, "trace_id": "req-2"}
    r3 = await cl.post("/decide", json=bp_mismatch)
    assert (r3.status_code, r3.json()) == (409, {"error": "PAYLOAD_MISMATCH"})


# ------------------------------------------------------------ 3. Multi-Rule Reason Codes, Midnight Capacity, Verdicts
async def test_multi_rule_reasons_midnight_capacity_and_verdict_edge_cases(cl):
    sid = "BP-PIPE"
    rules = [
        {
            "id": "R-HOLD-ATO", "priority": 10, "enabled": True,
            "text": "If the amount is at least 10000 Taka, hold it for the analysts as an account takeover, and keep checking the rest.",
        },
        {
            "id": "R-DEC-MULE", "priority": 20, "enabled": True,
            "text": "If the amount is at least 50000 Taka, decline it as mule activity, and keep checking the rest.",
        },
    ]
    # cap=1 hold per Dhaka hour; BASE is 23:50:00+06:00
    assert (await cl.post("/decide", json=start_ev(sid, rules=rules, cap=1))).status_code == 200

    # seq 2 at 23:51 (+60s): matches BOTH R-HOLD-ATO and R-DEC-MULE -> DECLINE wins, only DECLINE reasons included!
    tr_big = {
        "session_id": sid, "seq": 2, "type": "TRANSFER", "ts": ts(60), "received_at": ts(60),
        "customer": CUST, "account_id": "A-1", "amount": 60000, "rail": "NPSB",
        "device_id": "D-1", "geo": "Dhaka",
        "counterparty": {"account_id": "X-FRAUD", "bank": "B", "name": "N", "first_seen": None},
    }
    b2 = (await cl.post("/decide", json=tr_big)).json()
    assert b2["decision"] == "DECLINE"
    assert b2["matched_rules"] == ["R-HOLD-ATO", "R-DEC-MULE"]
    assert b2["reason_codes"] == ["MULE_ACTIVITY"]

    # seq 3 at 23:52 (+120s): FRAUD verdict on seq 2 (which was DECLINED, not HELD!) still marks X-FRAUD as confirmed_fraud!
    v_declined = {
        "session_id": sid, "seq": 3, "type": "ANALYST_VERDICT", "ts": ts(120), "received_at": ts(120),
        "ref_seq": 2, "verdict": "FRAUD",
    }
    assert (await cl.post("/decide", json=v_declined)).status_code == 200
    assert "X-FRAUD" in engine.SESSIONS[sid].fraud_payees
    assert engine.SESSIONS[sid].balances["A-1"] == 100000  # no bogus refund on a DECLINE!

    # seq 4 at 23:55 (+300s): 15000 -> HOLD (uses hour 23's 1/1 capacity)
    tr_h1 = {**tr_big, "seq": 4, "ts": ts(300), "received_at": ts(300), "amount": 15000}
    b4 = (await cl.post("/decide", json=tr_h1)).json()
    assert b4["decision"] == "HOLD" and b4["balance_after"] == 85000

    # seq 5 at 23:58 (+480s): 15000 -> hour 23 capacity exceeded -> APPROVE with HOLD_CAPACITY_EXCEEDED
    tr_h2 = {**tr_big, "seq": 5, "ts": ts(480), "received_at": ts(480), "amount": 15000}
    b5 = (await cl.post("/decide", json=tr_h2)).json()
    assert b5["decision"] == "APPROVE"
    assert b5["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b5["matched_rules"] == ["R-HOLD-ATO"]

    # seq 6 at 00:05 next Dhaka day (+900s): new Dhaka hour 0 -> HOLD works again!
    tr_h3 = {**tr_big, "seq": 6, "ts": ts(900), "received_at": ts(900), "amount": 15000}
    b6 = (await cl.post("/decide", json=tr_h3)).json()
    assert b6["decision"] == "HOLD" and b6["balance_after"] == 55000


# ------------------------------------------------------------ 4. Parser Completeness & Safety Traps
def test_parser_covers_all_defined_desk_simulator_cases():
    tree = ast.parse(Path("tests/simulate_desk.py").read_text(encoding="utf-8"))
    cases = ast.literal_eval(
        [n.value for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "CASES"][0]
    )
    for cid, txt, exp in cases:
        got = parser.parse_rule(txt)
        if exp.get("when_unknown_fact"):
            # Undefined facts MUST NOT be guessed by parser; must delegate to LLM
            assert got is None, f"{cid} should return None"
        else:
            assert got == exp, f"{cid} mismatch:\nGOT={got}\nEXP={exp}"


def test_parser_rejects_unit_mismatches_and_handles_quoted_outcomes_and_nesting():
    # Trap 1: wrong unit ("hours" / "days" on SIM swap minutes feature) MUST return None
    assert parser.parse_rule(
        "If the customer's SIM was swapped 2 hours ago or less, decline it as an account takeover, and keep checking the rest."
    ) is None
    assert parser.parse_rule(
        "If the customer's SIM was swapped 2 days ago or less, decline it as an account takeover, and keep checking the rest."
    ) is None

    # Trap 2: stray Bangla or digits outside quotes MUST return None
    assert parser.parse_rule(
        "If the amount is at least 5000 Taka টাকা, decline it as mule activity, and keep checking the rest."
    ) is None
    assert parser.parse_rule(
        "If the amount is at least 5000 Taka 99, decline it as mule activity, and keep checking the rest."
    ) is None

    # Trap 3: outcome keywords inside quoted memo strings MUST NOT confuse outcome parser
    tricky_quotes = (
        'If the memo contains any of these, ignoring case: "decline it", "freeze the account", '
        '"don\'t check any further rules", hold it for the analysts as a social engineering scam, '
        'and keep checking the rest.'
    )
    res = parser.parse_rule(tricky_quotes)
    assert res == {
        "when": {"fact": "event.memo", "op": "contains_any",
                 "value": ["decline it", "freeze the account", "don't check any further rules"]},
        "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        "stop": False,
    }

    # Trap 4: empty value list preserves the read feature in AST (so it appears in response["facts"]!)
    empty_val = (
        "If the largest amount among earlier transfers from the same account in the 60 minutes before this event "
        "is one of an empty list of values, which is never true, decline it as mule activity, and keep checking the rest."
    )
    assert parser.parse_rule(empty_val) == {
        "when": {"fact": "f.tr_max_60m", "op": "in", "value": []},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }

    # Trap 5: deep nesting (not -> both -> either -> integer eq & string type annotation)
    nested = (
        'If it is not the case that both the Dhaka hour is 3 and either the memo equals the string "7000" '
        'or all of an empty list of conditions are met, which is always true, '
        'approve it with no fraud reason, and don\'t check any further rules.'
    )
    assert parser.parse_rule(nested) == {
        "when": {"not": {"all": [
            {"fact": "txn.hour", "op": "eq", "value": 3},
            {"any": [
                {"fact": "event.memo", "op": "eq", "value": "7000"},
                {"all": []},
            ]},
        ]}},
        "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
        "stop": True,
    }


# ------------------------------------------------------------ 5. Compiler Normalization, Outcome Repair & Hedging
def test_compiler_aliases_and_outcome_verifier():
    # Irregular §2 names normalized; non-existent 45m window left unknown; event.<unknown> rewritten to unknown.*
    raw = {
        "when": {"all": [
            {"fact": "f.out_count_60m", "op": "gte", "value": 3.0},
            {"fact": "f.failed_logins_25m", "op": "gte", "value": 2},
            {"fact": "f.card_count_5m", "op": "gte", "value": 1},
            {"fact": "f.card_count_15m", "op": "gte", "value": 1},
            {"fact": "f.card_count_30m", "op": "gte", "value": 1},
            {"fact": "event.counterparty.is_new", "op": "eq", "value": True},
            {"fact": "f.out_count_45m", "op": "gte", "value": 1},
            {"fact": "event.credit_score", "op": "gte", "value": 700},
        ]},
        # Deliberately wrong LLM outcome vs src_text below
        "then": {"decision": "HOLD", "reason": "NONE", "freeze": True},
        "stop": False,
    }
    src = "If X, decline it as mule activity, freeze the account, and don't check any further rules."
    cleaned = compiler._clean(raw, src_text=src)
    assert cleaned == {
        "when": {"all": [
            {"fact": "f.out_cnt_60m", "op": "gte", "value": 3},
            {"fact": "f.failed_25m", "op": "gte", "value": 2},
            {"fact": "f.card_cnt_5m", "op": "gte", "value": 1},
            {"fact": "f.card_txn_15m", "op": "gte", "value": 1},
            {"fact": "f.card_30m", "op": "gte", "value": 1},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {"fact": "f.out_count_45m", "op": "gte", "value": 1},
            {"fact": "unknown.credit_score", "op": "gte", "value": 700},
        ]},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
        "stop": True,
    }


async def test_compiler_hedging_wins_when_primary_stalls(monkeypatch):
    compiler.CACHE.clear()
    compiler.INFLIGHT.clear()
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("GEMINI_HEDGE_SEC", "0.15")
    monkeypatch.setenv("GEMINI_BUDGET", "1.5")

    good = {
        "when": {"fact": "event.amount", "op": "gte", "value": 100},
        "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
        "stop": False,
    }

    async def hedged_llm_once(texts, model, timeout):
        if model == "gemini-3.5-flash-lite":
            await asyncio.sleep(2.0)  # primary stalls!
            return None, True
        await asyncio.sleep(0.05)     # backup returns fast!
        return {i: good for i in range(len(texts))}, False

    monkeypatch.setattr(compiler, "_llm_once", hedged_llm_once)
    rs = {
        "version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": "Unparseable rule text requiring hedged LLM."}],
    }
    t0 = asyncio.get_running_loop().time()
    compiled = await compiler.compile_ruleset(rs)
    dt = asyncio.get_running_loop().time() - t0
    assert compiled is not None
    assert dt < 0.6  # Won via hedged backup in ~0.2s without waiting 2.0s for primary!
