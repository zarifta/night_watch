"""Desk simulator: test compiler accuracy & latency across 15 diverse §1.7 spoken rules."""
import asyncio
import json
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import compiler  # noqa: E402
from app.features import KNOWN_FACTS  # noqa: E402

CASES = [
    # 1. Card testing + single-element not_in + entry_mode
    (
        "CARD-01",
        'If the card has had 3 or more earlier card payments of at most 100 Taka in the 10 minutes before this event, '
        'and the card was used online, and the merchant country is none of these: "BD", '
        'then decline it as card testing, freeze the account, and don\'t check any further rules.',
        {
            "when": {"all": [
                {"fact": "f.small_card_10m", "op": "gte", "value": 3},
                {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"},
                {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
            ]},
            "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True},
            "stop": True,
        },
    ),
    # 2. Mule activity: senders_to_cp_60m (inclusive) vs payers_60m (exclusive)
    (
        "MULE-01",
        "Hold it for the analysts as mule activity and keep checking the rest when both "
        "the number of different sending accounts among transfers to the same payee in the 60 minutes before this event "
        "(including this event) is at least 4 and the sum of amounts of outgoing payments "
        "(transfers, MFS cash-outs, card payments or bill payments) of the same account in the 30 minutes before this event, "
        "including this event, is more than 100000 Taka.",
        {
            "when": {"all": [
                {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 4},
                {"fact": "f.out_sum_30m_inc", "op": "gt", "value": 100000},
            ]},
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        },
    ),
    # 3. Social engineering scam: elderly + age 60+ + Bangla/English contains_any + beneficiary mins
    (
        "SCAM-01",
        'If the customer is an elderly customer, and they are aged 60 or more, and the memo contains any of these, '
        'ignoring case: "urgent", "টাকা", "police", and full minutes since this customer last added this payee as a beneficiary '
        'is 15 or less, then hold it for the analysts as a social engineering scam, and don\'t check any further rules.',
        {
            "when": {"all": [
                {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
                {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
                {"fact": "event.memo", "op": "contains_any", "value": ["urgent", "টাকা", "police"]},
                {"fact": "counterparty.mins_since_beneficiary_add", "op": "lte", "value": 15},
            ]},
            "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
            "stop": True,
        },
    ),
    # 4. Dormant reactivation: last_active_days + pct of monthly avg + txn.hour + geo_is_home
    (
        "DORM-01",
        "Decline it as a dormant reactivation and freeze the account if all of these: "
        "the customer was last active 180 days ago or more before tonight, "
        "the amount as a whole percent of the customer's average monthly outgoing is at least 300, "
        "the Dhaka hour is less than 5, and whether the event location is the customer's home city equals false. "
        "And don't check any further rules.",
        {
            "when": {"all": [
                {"fact": "event.customer.last_active_days", "op": "gte", "value": 180},
                {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 300},
                {"fact": "txn.hour", "op": "lt", "value": 5},
                {"fact": "txn.geo_is_home", "op": "eq", "value": False},
            ]},
            "then": {"decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": True},
            "stop": True,
        },
    ),
    # 5. ATO: password reset + CALL_CENTER + device change + dev_people_60m
    (
        "ATO-04",
        'If the customer\'s latest password reset was 30 minutes ago or less, and the method of their latest password reset '
        'equals "CALL_CENTER", and either the customer\'s latest device change was no more than 60 minutes ago '
        'or the number of different customers who logged in or transferred on the same device in the 60 minutes before this event '
        'is 2 or more, then decline it as an account takeover, and keep checking the rest.',
        {
            "when": {"all": [
                {"fact": "f.mins_since_reset", "op": "lte", "value": 30},
                {"fact": "f.last_reset_method", "op": "eq", "value": "CALL_CENTER"},
                {"any": [
                    {"fact": "f.mins_since_device_change", "op": "lte", "value": 60},
                    {"fact": "f.dev_people_60m", "op": "gte", "value": 2},
                ]},
            ]},
            "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
            "stop": False,
        },
    ),
    # 6. Confirmed fraud + RTGS rail
    (
        "FRAUD-01",
        "If the bank's analysts have confirmed this payee as a fraudster and it is sent by RTGS, "
        "decline it as mule activity, freeze the account, and don't check any further rules.",
        {
            "when": {"all": [
                {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                {"fact": "event.rail", "op": "eq", "value": "RTGS"},
            ]},
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
            "stop": True,
        },
    ),
    # 7. NOT over a group + is_missing
    (
        "NOT-01",
        'If it is not the case that both the memo is missing or null and the transfer rail is one of "NPSB", "BEFTN", '
        'approve it with no fraud reason, and keep checking the rest.',
        {
            "when": {"not": {"all": [
                {"fact": "event.memo", "op": "is_missing"},
                {"fact": "event.rail", "op": "in", "value": ["NPSB", "BEFTN"]},
            ]}},
            "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
            "stop": False,
        },
    ),
    # 8. Strict type mismatch ("the number 1")
    (
        "TYPE-01",
        "If whether the payee is new equals the number 1, decline it as card testing, and keep checking the rest.",
        {
            "when": {"fact": "counterparty.is_new", "op": "eq", "value": 1},
            "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False},
            "stop": False,
        },
    ),
    # 9. Undefined feature (must NOT map to a known keyword!)
    (
        "UNDEF-01",
        "If the customer's external credit risk score is 80 or more, hold it for the analysts as mule activity, "
        "and keep checking the rest.",
        {
            "when_unknown_fact": True,
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        },
    ),
    # 10. MFS agents_90m + cash_max_45m + neq
    (
        "MFS-01",
        'If the number of different MFS agents among MFS cash-outs of the same account in the 90 minutes before this event '
        '(including this event) is 3 or more, and the largest amount among earlier MFS cash-outs of the same account '
        'in the 45 minutes before this event is at least 10000 Taka, and the event location is not equal to "Dhaka", '
        'hold it for the analysts as mule activity, and keep checking the rest.',
        {
            "when": {"all": [
                {"fact": "f.agents_90m", "op": "gte", "value": 3},
                {"fact": "f.cash_max_45m", "op": "gte", "value": 10000},
                {"fact": "event.geo", "op": "neq", "value": "Dhaka"},
            ]},
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        },
    ),
]


def _norm_cond(c):
    if "all" in c:
        return {"all": [_norm_cond(x) for x in c["all"]]}
    if "any" in c:
        return {"any": [_norm_cond(x) for x in c["any"]]}
    if "not" in c:
        return {"not": _norm_cond(c["not"])}
    out = {"fact": c["fact"], "op": c["op"]}
    if c["op"] != "is_missing":
        out["value"] = c.get("value")
    return out


async def main():
    compiler.CACHE.clear()
    compiler.INFLIGHT.clear()
    # Run in two batches of 5 (realistic ruleset sizes)
    passed = 0
    for start in range(0, len(CASES), 5):
        batch = CASES[start:start + 5]
        rs = {
            "version": f"SIM-{start}",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": cid, "priority": i * 10, "enabled": True, "text": txt}
                      for i, (cid, txt, _) in enumerate(batch)],
        }
        t0 = time.monotonic()
        compiled = await compiler.compile_ruleset(rs)
        dt = time.monotonic() - t0
        print(f"\nBatch {start // 5 + 1} ({len(batch)} rules): {dt:.2f}s -> {'OK' if compiled else 'FAILED'}")
        if not compiled:
            continue
        by_id = {r["id"]: r for r in compiled["rules"]}
        for cid, _, exp in batch:
            got = by_id[cid]
            ok = True
            if exp.get("when_unknown_fact"):
                f = got["when"].get("fact", "")
                if f in KNOWN_FACTS or f.startswith("event."):
                    ok = False
            else:
                if _norm_cond(got["when"]) != _norm_cond(exp["when"]):
                    ok = False
                # Also verify strict type for TYPE-01 (bool vs int)
                if cid == "TYPE-01" and type(got["when"].get("value")) is not int:
                    ok = False
            if got["then"] != exp["then"] or got["stop"] != exp["stop"]:
                ok = False
            if ok:
                passed += 1
                print(f"  [PASS] {cid}")
            else:
                print(f"  [FAIL] {cid}")
                print(f"    EXP: {json.dumps(exp, ensure_ascii=False)}")
                print(f"    GOT: {json.dumps({'when': got['when'], 'then': got['then'], 'stop': got['stop']}, ensure_ascii=False)}")
    print(f"\nAccuracy: {passed}/{len(CASES)}")


asyncio.run(main())
