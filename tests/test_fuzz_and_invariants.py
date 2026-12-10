"""Differential delivery fuzzing and ledger conservation invariants."""
import asyncio
import copy
import random
from datetime import datetime, timedelta

import httpx
import pytest

from app import engine
from app.main import app

BASE = datetime.fromisoformat("2026-12-10T22:30:00+06:00")
GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"]

R_HOLD_20K = {
    "id": "R-H20", "priority": 20, "enabled": True,
    "text": "If the amount is at least 20000 Taka, hold it for the analysts as card testing, and keep checking the rest.",
}
R_DEC_SIM = {
    "id": "R-DSIM", "priority": 10, "enabled": True,
    "text": "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, "
            "decline it as an account takeover, freeze the account, and don't check any further rules.",
}
R_HOLD_FAIL = {
    "id": "R-HFAIL", "priority": 30, "enabled": True,
    "text": "If the customer has failed to log in 2 or more times in the 45 minutes before this event, "
            "hold it for the analysts as an account takeover, and keep checking the rest.",
}


def _ts(seq):
    return (BASE + timedelta(seconds=45 * seq)).isoformat()


def _cust(i):
    return {
        "id": f"C-{i}", "segment": "SALARIED", "age_band": "26-35",
        "avg_monthly_out": 25000, "home_geo": "Dhaka",
        "account_age_days": 365, "last_active_days": 2,
    }


def _make_night(sid, seed, n_events=25):
    rng = random.Random(seed)
    accts = [
        {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
        {"account_id": "A-2", "customer_id": "C-2", "balance": 80000},
        {"account_id": "A-3", "customer_id": "C-3", "balance": 60000},
    ]
    events = [{
        "session_id": sid, "seq": 1, "type": "SESSION_START", "ts": _ts(1), "received_at": _ts(1),
        "config": {
            "night_start": _ts(0), "night_end": _ts(5000),
            "hold_capacity_per_hour": 3, "gap_timeout_ms": 500,
            "accounts": accts,
            "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"},
                      "rules": [R_HOLD_20K]},
        },
    }]
    money_seqs = []
    for seq in range(2, n_events + 1):
        if seq == 12:
            events.append({
                "session_id": sid, "seq": seq, "type": "RULES_UPDATE", "ts": _ts(seq), "received_at": _ts(seq),
                "rules": {"version": "R-2", "default": {"decision": "APPROVE", "reason": "NONE"},
                          "rules": [R_DEC_SIM, R_HOLD_20K, R_HOLD_FAIL]},
            })
            continue
        ci = rng.choice([1, 2, 3])
        acct = f"A-{ci}"
        kind = rng.choice(["TRANSFER", "TRANSFER", "MFS_CASHOUT", "SALARY_CREDIT", "LOGIN", "SIM_SWAP", "VERDICT"])
        if kind == "VERDICT" and money_seqs:
            ref = rng.choice(money_seqs)
            events.append({
                "session_id": sid, "seq": seq, "type": "ANALYST_VERDICT", "ts": _ts(seq), "received_at": _ts(seq),
                "ref_seq": ref, "verdict": rng.choice(["FRAUD", "LEGIT"]),
            })
        elif kind == "LOGIN":
            events.append({
                "session_id": sid, "seq": seq, "type": "LOGIN", "ts": _ts(seq), "received_at": _ts(seq),
                "customer": _cust(ci), "device_id": "D-1", "geo": "Dhaka", "success": rng.choice([True, False]),
            })
        elif kind == "SIM_SWAP":
            events.append({
                "session_id": sid, "seq": seq, "type": "SIM_SWAP", "ts": _ts(seq), "received_at": _ts(seq),
                "customer": _cust(ci),
            })
        elif kind == "SALARY_CREDIT":
            events.append({
                "session_id": sid, "seq": seq, "type": "SALARY_CREDIT", "ts": _ts(seq), "received_at": _ts(seq),
                "customer": _cust(ci), "account_id": acct, "amount": rng.choice([5000, 15000]), "source": "CORP",
            })
        elif kind == "MFS_CASHOUT":
            money_seqs.append(seq)
            events.append({
                "session_id": sid, "seq": seq, "type": "MFS_CASHOUT", "ts": _ts(seq), "received_at": _ts(seq),
                "customer": _cust(ci), "account_id": acct, "amount": rng.choice([5000, 22000, 35000]),
                "agent_id": "AG-1", "geo": "Dhaka",
            })
        else:
            money_seqs.append(seq)
            internal = rng.random() < 0.4
            recv = rng.choice([f"A-{j}" for j in (1, 2, 3) if j != ci]) if internal else "X-99"
            events.append({
                "session_id": sid, "seq": seq, "type": "TRANSFER", "ts": _ts(seq), "received_at": _ts(seq),
                "customer": _cust(ci), "account_id": acct, "amount": rng.choice([4000, 25000, 40000]),
                "rail": "INTERNAL" if internal else "NPSB", "device_id": "D-1", "geo": "Dhaka",
                "counterparty": {"account_id": recv, "bank": "BCB", "name": "Payee",
                                 "first_seen": None if rng.random() < 0.6 else "2026-10-01"},
            })
    events.append({
        "session_id": sid, "seq": n_events + 1, "type": "SESSION_END",
        "ts": _ts(n_events + 1), "received_at": _ts(n_events + 1),
    })
    return events


@pytest.fixture
async def cl():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_differential_messy_delivery_matches_serial(cl, seed):
    rng = random.Random(seed + 100)
    truth_events = _make_night(f"FUZZ-TRUTH-{seed}", seed)
    messy_events = _make_night(f"FUZZ-MESSY-{seed}", seed)

    # 1. Serial ground truth
    truth = {}
    for ev in truth_events:
        r = await cl.post("/decide", json=ev)
        assert r.status_code == 200
        truth[ev["seq"]] = r.json()

    # 2. Messy delivery: SESSION_START alone, then shuffled waves + duplicates + injected 400s
    r0 = await cl.post("/decide", json=messy_events[0])
    assert r0.status_code == 200 and r0.json() == truth[1]

    rest = messy_events[1:]
    got = {}
    i = 0
    while i < len(rest):
        chunk = rest[i:i + rng.randint(2, 5)]
        i += len(chunk)
        wave = list(chunk)
        rng.shuffle(wave)
        # Inject an invalid 400 with the same seq as the first item in wave
        bad = copy.deepcopy(wave[0])
        bad["type"] = "NOT_A_REAL_TYPE"
        r_bad = await cl.post("/decide", json=bad)
        assert (r_bad.status_code, r_bad.json()) == (400, {"error": "UNKNOWN_TYPE"})

        # Send wave concurrently + a duplicate of one item
        dup = copy.deepcopy(wave[0])
        dup["received_at"] = _ts(9999)
        tasks = [cl.post("/decide", json=ev) for ev in wave] + [cl.post("/decide", json=dup)]
        resps = await asyncio.gather(*tasks)
        for ev, resp in zip(wave, resps[:-1]):
            assert resp.status_code == 200
            got[ev["seq"]] = resp.json()
        # Duplicate must match its original response
        assert resps[-1].status_code == 200
        assert resps[-1].json() == got[dup["seq"]]

    # Compare every graded field against serial ground truth
    for seq, exp in truth.items():
        if seq == 1:
            continue
        actual = got[seq]
        for k in GRADED:
            assert actual.get(k) == exp.get(k), f"seed={seed} seq={seq} field={k}: {actual.get(k)} != {exp.get(k)}"


async def test_ledger_conservation_and_invariants(cl):
    sid = "INVARIANT-NIGHT"
    events = _make_night(sid, seed=42, n_events=40)
    opening_total = sum(a["balance"] for a in events[0]["config"]["accounts"])
    total_credits = 0
    total_external_debits = 0
    frozen_seen = set()
    holds_by_seq = {}  # seq -> (amt, is_internal)

    for ev in events:
        r = await cl.post("/decide", json=ev)
        assert r.status_code == 200
        body = r.json()
        typ = ev["type"]

        if typ == "SALARY_CREDIT":
            total_credits += ev["amount"]
        elif typ in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
            acct = ev["account_id"]
            if acct in frozen_seen:
                assert body["decision"] == "DECLINE" and body["reason_codes"] == ["ACCOUNT_FROZEN"]
            is_internal = (typ == "TRANSFER" and ev.get("rail") == "INTERNAL")
            if body["decision"] == "APPROVE" and not is_internal:
                total_external_debits += ev["amount"]
            elif body["decision"] == "HOLD":
                holds_by_seq[ev["seq"]] = (ev["amount"], is_internal)
            for act in body["actions"]:
                if act["type"] == "FREEZE":
                    frozen_seen.add(act["account_id"])
        elif typ == "ANALYST_VERDICT":
            ref = ev["ref_seq"]
            if ref in holds_by_seq:
                amt, is_internal = holds_by_seq.pop(ref)
                if ev["verdict"] == "LEGIT" and not is_internal:
                    total_external_debits += amt

        sess = engine.SESSIONS[sid]
        # Invariant 1: No negative balances
        assert all(b >= 0 for b in sess.balances.values()), sess.balances
        # Invariant 2: Money conservation
        open_holds = sum(h["amt"] for h in sess.holds.values())
        assert sum(sess.balances.values()) + open_holds == opening_total + total_credits - total_external_debits
        # Invariant 3: Hourly hold capacity never exceeded
        assert all(c <= sess.cap for c in sess.hold_used.values()), sess.hold_used
