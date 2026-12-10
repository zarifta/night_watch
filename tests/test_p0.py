"""Phase 1 P0 regression tests: multi-gap, compile budget/dedup/fallback, parser nesting, combine_matches."""
import asyncio
import time
from datetime import datetime, timedelta

import httpx
import pytest

from app import compiler, engine
from app.main import app
from app.parser import parse_rule
from app.rules import combine_matches

BASE = datetime.fromisoformat("2026-12-10T22:30:00+06:00")
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
        "home_geo": "Dhaka", "account_age_days": 100, "last_active_days": 1}


def ts(seq):
    return (BASE + timedelta(seconds=30 * seq)).isoformat()


def start(sid, gap=300, rules=()):
    return {
        "session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(1), "received_at": ts(1),
        "config": {
            "night_start": ts(0), "night_end": ts(10000), "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
            "rules": {"version": "R1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": list(rules)},
        },
    }


def transfer(sid, seq, amount=1000):
    return {
        "session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(seq), "received_at": ts(seq),
        "customer": CUST, "account_id": "A-1", "amount": amount, "rail": "NPSB", "device_id": "D-1",
        "geo": "Dhaka", "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
    }


@pytest.fixture
async def cl():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


# ------------------------------------------------------------ F2: multi-gap
async def test_six_consecutive_dropped_slots_resolve_in_one_gap(cl):
    sid = "P0-GAP-6"
    r = await cl.post("/decide", json=start(sid, gap=250))
    assert r.status_code == 200

    # seq 2..7 never arrive; seq 8 arrives immediately
    t0 = time.monotonic()
    r = await cl.post("/decide", json=transfer(sid, 8, 500))
    dt = time.monotonic() - t0
    assert r.status_code == 200
    assert r.json()["balance_after"] == 99500
    # Must take ~1 gap (0.25s), NOT 6 * 0.25s = 1.5s
    assert 0.2 <= dt < 0.75

    # Every skipped slot must now return 409 STALE_SEQ
    for dropped in range(2, 8):
        r = await cl.post("/decide", json=transfer(sid, dropped, 100))
        assert (r.status_code, r.json()) == (409, {"error": "STALE_SEQ"})


# ------------------------------------------------------------ F1/F8/F9: compile
async def test_compile_respects_budget_and_warms_cache(monkeypatch):
    compiler.CACHE.clear()
    compiler.INFLIGHT.clear()
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("GEMINI_BUDGET", "0.25")

    sample_compiled = {
        "when": {"fact": "event.amount", "op": "gte", "value": 999},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }

    async def slow_llm(texts, budget=6.0):
        await asyncio.sleep(0.4)
        return {i: sample_compiled for i in range(len(texts))}

    monkeypatch.setattr(compiler, "_llm", slow_llm)
    text = "Unique unparseable rule text for timeout test alpha."
    rs = {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
          "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": text}]}

    t0 = time.monotonic()
    res = await compiler.compile_ruleset(rs)
    dt = time.monotonic() - t0
    assert res is None
    assert dt < 0.45

    # Background task completes and warms cache
    await asyncio.sleep(0.25)
    assert text in compiler.CACHE
    res2 = await compiler.compile_ruleset(rs)
    assert res2 is not None and len(res2["rules"]) == 1


async def test_compile_deduplicates_concurrent_identical_texts(monkeypatch):
    compiler.CACHE.clear()
    compiler.INFLIGHT.clear()
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("GEMINI_BUDGET", "2.0")

    calls = 0
    sample_compiled = {
        "when": {"fact": "event.amount", "op": "gte", "value": 500},
        "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False},
        "stop": True,
    }

    async def counting_llm(texts, budget=6.0):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.1)
        return {i: sample_compiled for i in range(len(texts))}

    monkeypatch.setattr(compiler, "_llm", counting_llm)
    text = "Unique unparseable rule text for dedup test beta."
    rs = {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
          "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": text}]}

    results = await asyncio.gather(*[compiler.compile_ruleset(rs) for _ in range(5)])
    assert all(r is not None for r in results)
    assert calls == 1


async def test_compile_model_fallback_chain(monkeypatch):
    compiler.CACHE.clear()
    compiler.INFLIGHT.clear()
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("GEMINI_BUDGET", "3.0")

    tried = []
    sample_compiled = {
        "when": {"fact": "event.amount", "op": "gt", "value": 10},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        "stop": False,
    }

    async def fake_llm_once(texts, model, timeout):
        tried.append(model)
        if len(tried) == 1:
            return None, True  # simulate 429 on primary
        return {0: sample_compiled}, False

    monkeypatch.setattr(compiler, "_llm_once", fake_llm_once)
    text = "Unique unparseable rule text for fallback test gamma."
    rs = {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
          "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": text}]}

    res = await compiler.compile_ruleset(rs)
    assert res is not None
    assert len(tried) == 2
    assert tried[0] == "gemini-3.5-flash-lite"


async def test_rules_update_overlaps_with_gap_wait(cl, monkeypatch):
    compiler.CACHE.clear()
    compiler.INFLIGHT.clear()
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("GEMINI_BUDGET", "2.0")

    sample_compiled = {
        "when": {"fact": "event.amount", "op": "gte", "value": 500},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }

    async def slow_llm(texts, budget=6.0):
        await asyncio.sleep(0.25)
        return {i: sample_compiled for i in range(len(texts))}

    monkeypatch.setattr(compiler, "_llm", slow_llm)
    sid = "P0-OVERLAP"
    await cl.post("/decide", json=start(sid, gap=300))

    upd = {
        "session_id": sid, "seq": 3, "type": "RULES_UPDATE", "ts": ts(3), "received_at": ts(3),
        "rules": {"version": "R2", "default": {"decision": "APPROVE", "reason": "NONE"},
                  "rules": [{"id": "R1", "priority": 1, "enabled": True,
                             "text": "Unique unparseable rule text for overlap test delta."}]},
    }
    t0 = time.monotonic()
    # seq 2 is dropped (gap=300ms) and compile takes 250ms; overlapped total should be ~0.35s, not 0.55s+
    r = await cl.post("/decide", json=upd)
    dt = time.monotonic() - t0
    assert r.status_code == 200
    assert dt < 0.50


# ------------------------------------------------------------ F4: parser bug
def test_parser_rejects_both_inside_any():
    text = (
        "If any one of these: the amount is at least 50000 Taka, "
        "and both the customer's SIM was swapped 60 minutes ago or less "
        "and it's a transfer to a payee they have never paid before, "
        "decline it as an account takeover, and don't check any further rules."
    )
    assert parse_rule(text) is None


# ------------------------------------------------------------ F3: combine_matches
def test_combine_matches_precedence_and_reasons():
    default = {"decision": "APPROVE", "reason": "NONE"}
    r_app = {"id": "R1", "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}}
    r_hold = {"id": "R2", "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False}}
    r_dec1 = {"id": "R3", "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False}}
    r_dec2 = {"id": "R4", "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}}
    r_dec_dup = {"id": "R5", "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False}}

    assert combine_matches([], default) == ("APPROVE", ["NONE"], [], False)
    assert combine_matches([r_app, r_hold], default) == ("HOLD", ["CARD_TESTING"], ["R1", "R2"], False)
    assert combine_matches([r_hold, r_dec1, r_dec2, r_dec_dup], default) == (
        "DECLINE", ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"], ["R2", "R3", "R4", "R5"], True
    )
