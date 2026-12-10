"""Exhaustive unit tests for all 8 built-in facts, all ~45 history features, and all 10 operators."""
from datetime import datetime, timedelta

from app.features import BUILTINS, FEATURES, compute_fact
from app.rules import build_ruleset, evaluate, leaf, run_rules

T0 = int(datetime.fromisoformat("2026-12-10T23:00:00+06:00").timestamp())


def _ev(typ, dt_sec=0, **kw):
    base = {
        "type": typ,
        "customer": {"id": "C-1", "home_geo": "Dhaka", "avg_monthly_out": 20000},
        "account_id": "A-1",
    }
    base.update(kw)
    return {"seq": 1, "t": T0 + dt_sec, "ev": base}


# ------------------------------------------------------------ Built-in facts
def test_all_eight_builtins():
    assert len(BUILTINS) == 8
    hist = [
        _ev("BENEFICIARY_ADD", dt_sec=-650, beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}),
        _ev("BENEFICIARY_ADD", dt_sec=-125, beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}),
    ]
    ctx = {"balance": 50000, "fraud_payees": {"X-1"}, "hist": hist}
    tr = {
        "type": "TRANSFER",
        "customer": {"id": "C-1", "home_geo": "Dhaka", "avg_monthly_out": 20000},
        "account_id": "A-1",
        "amount": 15000,
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "first_seen": "2026-12-07"},
    }
    assert compute_fact("account.balance", tr, T0, ctx) == 50000
    assert compute_fact("txn.hour", tr, T0, ctx) == 23
    assert compute_fact("txn.geo_is_home", tr, T0, ctx) is True
    assert compute_fact("txn.amount_pct_of_monthly_avg", tr, T0, ctx) == 75
    assert compute_fact("counterparty.is_new", tr, T0, ctx) is False
    assert compute_fact("counterparty.first_seen_days", tr, T0, ctx) == 3
    assert compute_fact("counterparty.confirmed_fraud", tr, T0, ctx) is True
    assert compute_fact("counterparty.mins_since_beneficiary_add", tr, T0, ctx) == 2  # 125s // 60

    # avg_monthly_out == 0 uses max(1, 0) == 1
    tr_zero = dict(tr, customer={"id": "C-1", "home_geo": "Rajshahi", "avg_monthly_out": 0},
                   counterparty={"account_id": "X-2", "first_seen": None})
    assert compute_fact("txn.geo_is_home", tr_zero, T0, ctx) is False
    assert compute_fact("txn.amount_pct_of_monthly_avg", tr_zero, T0, ctx) == 15000 * 100
    assert compute_fact("counterparty.is_new", tr_zero, T0, ctx) is True
    assert compute_fact("counterparty.first_seen_days", tr_zero, T0, ctx) is None
    assert compute_fact("counterparty.confirmed_fraud", tr_zero, T0, ctx) is False
    assert compute_fact("counterparty.mins_since_beneficiary_add", tr_zero, T0, ctx) is None

    # BILL_PAY has no geo and is not TRANSFER
    bp = {"type": "BILL_PAY", "customer": {"id": "C-1", "home_geo": "Dhaka", "avg_monthly_out": 1000},
          "account_id": "A-1", "amount": 500}
    assert compute_fact("txn.geo_is_home", bp, T0, ctx) is None
    assert compute_fact("counterparty.is_new", bp, T0, ctx) is None
    assert compute_fact("counterparty.confirmed_fraud", bp, T0, ctx) is None

    # Non-money-out returns None for all built-ins
    login = {"type": "LOGIN", "customer": {"id": "C-1", "home_geo": "Dhaka", "avg_monthly_out": 1000}}
    for b in BUILTINS:
        assert compute_fact(b, login, T0, ctx) is None


# ------------------------------------------------------------ All ~45 features
def test_every_feature_in_catalog_is_exercised():
    """Verify exact window boundaries [t-W, t], cur inclusion/exclusion, empty values, and key matching."""
    seen = set()

    def check(name, ev, hist, expected):
        seen.add(name)
        ctx = {"balance": 100000, "fraud_payees": set(), "hist": hist}
        got = compute_fact(name, ev, T0, ctx)
        assert got == expected, f"{name}: expected {expected!r}, got {got!r}"

    # f.agents_90m (cur=True, distinct agent_id on MFS_CASHOUT, same account_id, 0 if none)
    cur_mfs = {"type": "MFS_CASHOUT", "account_id": "A-1", "agent_id": "AG-2", "customer": {"id": "C-1"}}
    check("f.agents_90m", cur_mfs, [
        _ev("MFS_CASHOUT", -90 * 60, agent_id="AG-1"),       # exact boundary: included
        _ev("MFS_CASHOUT", -90 * 60 - 1, agent_id="AG-OLD"),  # 1s outside: excluded
        _ev("MFS_CASHOUT", -10, agent_id="AG-1"),             # duplicate agent
        _ev("MFS_CASHOUT", -10, account_id="A-2", agent_id="AG-OTHER"),
    ], 2)  # AG-1 + current AG-2
    check("f.agents_90m", {"type": "TRANSFER", "account_id": "A-1"}, [], 0)

    # f.bills_20m (cur=False, BILL_PAY, account_id)
    cur_bp = {"type": "BILL_PAY", "account_id": "A-1"}
    check("f.bills_20m", cur_bp, [
        _ev("BILL_PAY", -20 * 60),
        _ev("BILL_PAY", -20 * 60 - 1),
        _ev("TRANSFER", -10),
    ], 1)
    check("f.bills_20m", cur_bp, [], 0)

    # card count features (cur=False, CARD_TXN, card_id)
    cur_card = {"type": "CARD_TXN", "account_id": "A-1", "card_id": "CARD-1", "amount": 500}
    for fname, mins in [("f.card_cnt_5m", 5), ("f.card_count_10m", 10),
                        ("f.card_txn_15m", 15), ("f.card_30m", 30)]:
        check(fname, cur_card, [
            _ev("CARD_TXN", -mins * 60, card_id="CARD-1", amount=50),
            _ev("CARD_TXN", -mins * 60 - 1, card_id="CARD-1", amount=50),
            _ev("CARD_TXN", -10, card_id="CARD-2", amount=50),
        ], 1)
        check(fname, cur_card, [], 0)

    # f.card_max_120m (cur=True, missing if none) & f.card_max_30m (cur=False, missing if none)
    check("f.card_max_120m", cur_card, [_ev("CARD_TXN", -120 * 60, card_id="CARD-1", amount=200)], 500)
    check("f.card_max_120m", {"type": "TRANSFER", "card_id": "CARD-1"}, [], None)
    check("f.card_max_30m", cur_card, [
        _ev("CARD_TXN", -30 * 60, card_id="CARD-1", amount=300),
        _ev("CARD_TXN", -30 * 60 - 1, card_id="CARD-1", amount=9999),
    ], 300)
    check("f.card_max_30m", cur_card, [], None)

    # f.small_card_10m (amount <= 100, cur=False)
    check("f.small_card_10m", cur_card, [
        _ev("CARD_TXN", -600, card_id="CARD-1", amount=100),
        _ev("CARD_TXN", -10, card_id="CARD-1", amount=101),
        _ev("CARD_TXN", -601, card_id="CARD-1", amount=50),
    ], 1)

    # MFS cashout features
    check("f.cash_count_60m", cur_mfs, [
        _ev("MFS_CASHOUT", -3600, account_id="A-OTHER"),  # same customer.id C-1!
        _ev("MFS_CASHOUT", -3601),
    ], 1)
    check("f.cash_max_45m", cur_mfs, [
        _ev("MFS_CASHOUT", -45 * 60, amount=4200),
        _ev("MFS_CASHOUT", -45 * 60 - 1, amount=9999),
    ], 4200)
    check("f.cash_max_45m", cur_mfs, [], None)
    check("f.cashouts_10m", cur_mfs, [_ev("MFS_CASHOUT", -600), _ev("MFS_CASHOUT", -601)], 1)

    # Payee distinct-sender features
    cur_tr = {"type": "TRANSFER", "account_id": "A-1", "customer": {"id": "C-1"},
              "device_id": "D-1", "counterparty": {"account_id": "X-9", "first_seen": None}, "amount": 1000}
    for fname, mins, inc_cur in [("f.cp_senders_30m", 30, True), ("f.payers_60m", 60, False),
                                 ("f.senders_15m", 15, True), ("f.senders_to_cp_60m", 60, True)]:
        hist = [
            _ev("TRANSFER", -mins * 60, account_id="A-2", counterparty={"account_id": "X-9"}),
            _ev("TRANSFER", -mins * 60 - 1, account_id="A-3", counterparty={"account_id": "X-9"}),
        ]
        check(fname, cur_tr, hist, 2 if inc_cur else 1)

    # f.cust_amt_60m (TRANSFER + LOGIN, skips events without amount)
    check("f.cust_amt_60m", cur_tr, [
        _ev("TRANSFER", -3600, amount=1200),
        _ev("LOGIN", -100, success=True),  # no amount -> skipped
        _ev("TRANSFER", -3601, amount=5000),
    ], 1200)

    # Device features
    check("f.dev_big_60m", cur_tr, [
        _ev("TRANSFER", -3600, device_id="D-1", amount=10000),
        _ev("MFS_CASHOUT", -10, device_id="D-1", amount=9999),
        _ev("MFS_CASHOUT", -10, device_id="D-1", amount=15000),
    ], 2)
    check("f.dev_fail_30m", cur_tr, [
        _ev("LOGIN", -1800, device_id="D-1", success=False),
        _ev("LOGIN", -10, device_id="D-1", success=True),
        _ev("LOGIN", -1801, device_id="D-1", success=False),
    ], 1)
    check("f.dev_people_60m", cur_tr, [
        _ev("LOGIN", -3600, device_id="D-1", customer={"id": "C-1"}),
        _ev("TRANSFER", -10, device_id="D-1", customer={"id": "C-2"}),
        _ev("LOGIN", -3601, device_id="D-1", customer={"id": "C-3"}),
    ], 2)
    check("f.devices_60m", cur_tr, [
        _ev("LOGIN", -3600, device_id="D-1"),
        _ev("LOGIN", -10, device_id="D-2"),
        _ev("TRANSFER", -10, device_id="D-3"),  # LOGIN only
    ], 2)

    # Failed login counts
    for fname, mins in [("f.failed_25m", 25), ("f.failed_logins_20m", 20), ("f.failed_logins_30m", 30),
                        ("f.failed_logins_45m", 45), ("f.failed_logins_60m", 60)]:
        check(fname, cur_tr, [
            _ev("LOGIN", -mins * 60, success=False),
            _ev("LOGIN", -mins * 60 - 1, success=False),
            _ev("LOGIN", -10, success=True),
        ], 1)

    # Latest value features
    check("f.last_memo", cur_tr, [
        _ev("TRANSFER", -100, memo="first"),
        _ev("MFS_CASHOUT", -50, memo="cash"),
        _ev("TRANSFER", -10, memo="second"),
    ], "second")
    check("f.last_memo", cur_tr, [_ev("TRANSFER", -10)], None)  # latest has no memo
    check("f.last_out_memo", cur_tr, [
        _ev("TRANSFER", -100, memo="first"),
        _ev("MFS_CASHOUT", -10, memo="cash"),
    ], "cash")
    check("f.last_reset_method", cur_tr, [_ev("PASSWORD_RESET", -10, method="CALL_CENTER")], "CALL_CENTER")
    check("f.new_device", cur_tr, [_ev("DEVICE_CHANGE", -10, new_device_id="D-NEW")], "D-NEW")

    # Minutes-since features (floor whole minutes, None if none)
    check("f.mins_since_device_change", cur_tr, [_ev("DEVICE_CHANGE", -119)], 1)
    check("f.mins_since_fail", cur_tr, [_ev("LOGIN", -180, success=False), _ev("LOGIN", -10, success=True)], 3)
    check("f.mins_since_login", cur_tr, [_ev("LOGIN", -180, success=True), _ev("LOGIN", -10, success=False)], 3)
    check("f.mins_since_out", cur_tr, [_ev("BILL_PAY", -245)], 4)
    check("f.mins_since_reset", cur_tr, [_ev("PASSWORD_RESET", -59)], 0)
    check("f.mins_since_sim_swap", cur_tr, [_ev("SIM_SWAP", -600)], 10)
    check("f.mins_since_sim_swap", cur_tr, [], None)

    # Outgoing counts & sums
    for fname, mins in [("f.out_cnt_60m", 60), ("f.out_count_10m", 10), ("f.out_count_15m", 15),
                        ("f.out_count_20m", 20), ("f.out_count_25m", 25), ("f.out_count_30m", 30)]:
        check(fname, cur_tr, [
            _ev("TRANSFER", -mins * 60),
            _ev("MFS_CASHOUT", -10),
            _ev("SALARY_CREDIT", -10),  # money-in does not count
            _ev("BILL_PAY", -mins * 60 - 1),
        ], 2)

    check("f.out_new_sum_90m", cur_tr, [
        _ev("TRANSFER", -90 * 60, amount=1000, counterparty={"first_seen": None}),
        _ev("TRANSFER", -10, amount=2000, counterparty={"first_seen": "2026-01-01"}),  # known payee skipped
        _ev("TRANSFER", -90 * 60 - 1, amount=3000, counterparty={"first_seen": None}),
    ], 1000)

    check("f.out_sum_30m_inc", cur_tr, [_ev("BILL_PAY", -30 * 60, amount=250)], 1250)  # includes cur_tr 1000
    for fname, mins in [("f.out_sum_15m", 15), ("f.out_sum_30m", 30),
                        ("f.out_sum_60m", 60), ("f.out_sum_90m", 90)]:
        check(fname, cur_tr, [
            _ev("CARD_TXN", -mins * 60, amount=400),
            _ev("CARD_TXN", -mins * 60 - 1, amount=999),
        ], 400)

    check("f.tr_max_60m", cur_tr, [
        _ev("TRANSFER", -3600, amount=700),
        _ev("MFS_CASHOUT", -10, amount=9999),
    ], 700)
    check("f.tr_max_60m", cur_tr, [], None)

    # Confirm we tested 100% of FEATURES in the catalog!
    assert seen == set(FEATURES.keys()), f"Untested features: {set(FEATURES.keys()) - seen}"


# ------------------------------------------------------------ All 10 operators
def test_all_ten_operators_and_strict_types():
    # eq / neq: strict types, case-sensitive, no trimming
    assert leaf("Cash", "eq", "Cash") is True
    assert leaf("Cash", "eq", "cash") is False
    assert leaf("Cash ", "eq", "Cash") is False
    assert leaf(True, "eq", 1) is False
    assert leaf(True, "neq", 1) is False       # type mismatch -> False!
    assert leaf(None, "neq", "x") is False     # missing -> False!
    assert leaf("a", "neq", "b") is True

    # gt / gte / lt / lte: >32-bit ints, bool is NOT a number
    big = 10**12
    assert leaf(big, "gt", big - 1) is True
    assert leaf(big, "gte", big) is True
    assert leaf(big, "lt", big + 1) is True
    assert leaf(big, "lte", big) is True
    assert leaf(True, "gte", 1) is False
    assert leaf("10", "gt", 5) is False
    assert leaf(None, "lt", 5) is False

    # in / not_in: strict element types, empty arrays, missing -> False
    assert leaf("BD", "in", ["BD", "US"]) is True
    assert leaf(True, "in", [1, "true"]) is False
    assert leaf("BD", "in", []) is False
    assert leaf("BD", "not_in", []) is True
    assert leaf(None, "not_in", ["BD"]) is False
    assert leaf(None, "not_in", []) is False

    # contains_any: Unicode NFC + lower-case + Bangla + empty string
    assert leaf("Urgent ট\u09beকা send", "contains_any", ["টাকা"]) is True
    assert leaf("Café", "contains_any", ["cafe\u0301"]) is True  # NFD vs NFC
    assert leaf("hello", "contains_any", [""]) is True
    assert leaf("hello", "contains_any", []) is False
    assert leaf(123, "contains_any", ["1"]) is False
    assert leaf(None, "contains_any", [""]) is False

    # is_missing
    assert leaf(None, "is_missing", None) is True
    assert leaf("", "is_missing", None) is False
    assert leaf(0, "is_missing", None) is False
    assert leaf(False, "is_missing", None) is False

    # not over missing neq -> True (intended per Rule Language §1.4)
    assert evaluate({"not": {"fact": "x", "op": "neq", "value": "y"}}, lambda _: None) is True
    # empty all -> True, empty any -> False
    assert evaluate({"all": []}, lambda _: None) is True
    assert evaluate({"any": []}, lambda _: None) is False


def test_priority_tiebreak_and_stop():
    default = {"decision": "APPROVE", "reason": "NONE"}
    rules = [
        {"id": "R-B", "priority": 10, "when": {"all": []},
         "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False},
        {"id": "R-A", "priority": 10, "when": {"all": []},
         "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False}, "stop": True},
    ]
    rs = build_ruleset(default, rules)
    # R-A comes before R-B on code-point tiebreak and has stop=True, so R-B is never evaluated
    dec, reasons, matched, freeze = run_rules(rs, lambda _: None)
    assert (dec, reasons, matched, freeze) == ("HOLD", ["CARD_TESTING"], ["R-A"], False)
