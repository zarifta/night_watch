import json
from pathlib import Path

from app.parser import parse_rule

NIGHT0 = json.loads((Path(__file__).resolve().parent.parent / "problem_set" / "Night_Watch_Night_0.json").read_text(encoding="utf-8"))


def texts():
    out = {}
    for d in NIGHT0["deliveries"]:
        e = d["event"]
        rules = (e.get("config") or {}).get("rules") or e.get("rules")
        if rules:
            for r in rules["rules"]:
                out[(rules["version"], r["id"])] = r["text"]
    return out


def test_night0_r1_atO02():
    r = parse_rule(texts()[("R-1", "R-ATO-02")])
    assert r == {
        "when": {"all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                     {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        "stop": True}


def test_night0_r2_both():
    r2 = parse_rule(texts()[("R-2", "R-ATO-02")])
    r1 = parse_rule(texts()[("R-1", "R-ATO-02")])
    assert r2 == r1
    r3 = parse_rule(texts()[("R-2", "R-ATO-03")])
    assert r3 == {
        "when": {"all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        "stop": False}


def test_variation_and_amount_boundaries():
    r = parse_rule("Hold it for the analysts with no fraud reason and keep checking the rest, "
                   "if the amount is more than 5000 Taka and the customer's SIM was swapped less than 30 minutes ago.")
    assert r["when"] == {"all": [{"fact": "event.amount", "op": "gt", "value": 5000},
                                 {"fact": "f.mins_since_sim_swap", "op": "lt", "value": 30}]}
    assert r["then"] == {"decision": "HOLD", "reason": "NONE", "freeze": False}
    assert r["stop"] is False


def test_unknown_word_rejected():
    assert parse_rule("If the customer's risk score is 80 or more, decline it as an account takeover, and keep checking the rest.") is None
    assert parse_rule("If the amount is over 5000 Taka, decline it as mule activity, and keep checking the rest.") is None
    assert parse_rule("If the amount is at least 5000 Taka unless it is a salary, decline it as mule activity, and keep checking the rest.") is None


def test_bare_or_rejected():
    assert parse_rule("If the amount is at least 5000 Taka or the customer's SIM was swapped 10 minutes ago or less, "
                      "decline it as mule activity, and keep checking the rest.") is None


def test_missing_outcome_parts_rejected():
    assert parse_rule("If the amount is at least 5000 Taka, decline it, and keep checking the rest.") is None
    assert parse_rule("If the amount is at least 5000 Taka, decline it as mule activity.") is None
    assert parse_rule("Freeze the account if the amount is at least 5000 Taka, hold it as card testing, and keep checking the rest.") is None
