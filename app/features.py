"""Built-in facts and history features (keyword table, Rule Language section 2)."""
from datetime import datetime, timezone, timedelta, date

DHAKA = timezone(timedelta(hours=6))
OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


def getp(d, path):
    cur = d
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def same(a, b):
    return type(a) is type(b) and a == b


def dhaka_dt(t):
    return datetime.fromtimestamp(t, DHAKA)


# ---------------------------------------------------------------- features
FEATURES = {}


def _add(name, types, key, win=None, cur=False, agg="count", field=None, flt=None, mins=False):
    FEATURES[name] = dict(types=set(types), key=key, win=win, cur=cur, agg=agg,
                          field=field, flt=flt, mins=mins)


_fail = lambda e: e.get("success") is False
_ok = lambda e: e.get("success") is True


def _num_ge(n):
    return lambda e: isinstance(e.get("amount"), (int, float)) and not isinstance(e.get("amount"), bool) and e["amount"] >= n


def _num_le(n):
    return lambda e: isinstance(e.get("amount"), (int, float)) and not isinstance(e.get("amount"), bool) and e["amount"] <= n


def _new_payee(e):
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


_add("f.agents_90m", ["MFS_CASHOUT"], "account_id", 90, True, "distinct", "agent_id")
_add("f.bills_20m", ["BILL_PAY"], "account_id", 20)
_add("f.card_30m", ["CARD_TXN"], "card_id", 30)
_add("f.card_cnt_5m", ["CARD_TXN"], "card_id", 5)
_add("f.card_count_10m", ["CARD_TXN"], "card_id", 10)
_add("f.card_max_120m", ["CARD_TXN"], "card_id", 120, True, "max", "amount")
_add("f.card_max_30m", ["CARD_TXN"], "card_id", 30, False, "max", "amount")
_add("f.card_txn_15m", ["CARD_TXN"], "card_id", 15)
_add("f.cash_count_60m", ["MFS_CASHOUT"], "customer.id", 60)
_add("f.cash_max_45m", ["MFS_CASHOUT"], "account_id", 45, False, "max", "amount")
_add("f.cashouts_10m", ["MFS_CASHOUT"], "account_id", 10)
_add("f.cp_senders_30m", ["TRANSFER"], "counterparty.account_id", 30, True, "distinct", "account_id")
_add("f.cust_amt_60m", ["TRANSFER", "LOGIN"], "customer.id", 60, False, "sum", "amount")
_add("f.dev_big_60m", ["TRANSFER", "MFS_CASHOUT"], "device_id", 60, False, "count", None, _num_ge(10000))
_add("f.dev_fail_30m", ["LOGIN"], "device_id", 30, False, "count", None, _fail)
_add("f.dev_people_60m", ["LOGIN", "TRANSFER"], "device_id", 60, False, "distinct", "customer.id")
_add("f.devices_60m", ["LOGIN"], "customer.id", 60, False, "distinct", "device_id")
_add("f.failed_25m", ["LOGIN"], "customer.id", 25, False, "count", None, _fail)
for _n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{_n}m", ["LOGIN"], "customer.id", _n, False, "count", None, _fail)
_add("f.last_memo", ["TRANSFER"], "account_id", None, False, "latest", "memo")
_add("f.last_out_memo", ["TRANSFER", "MFS_CASHOUT"], "account_id", None, False, "latest", "memo")
_add("f.last_reset_method", ["PASSWORD_RESET"], "customer.id", None, False, "latest", "method")
_add("f.mins_since_device_change", ["DEVICE_CHANGE"], "customer.id", None, False, "latest", None, None, True)
_add("f.mins_since_fail", ["LOGIN"], "customer.id", None, False, "latest", None, _fail, True)
_add("f.mins_since_login", ["LOGIN"], "customer.id", None, False, "latest", None, _ok, True)
_add("f.mins_since_out", list(OUT), "account_id", None, False, "latest", None, None, True)
_add("f.mins_since_reset", ["PASSWORD_RESET"], "customer.id", None, False, "latest", None, None, True)
_add("f.mins_since_sim_swap", ["SIM_SWAP"], "customer.id", None, False, "latest", None, None, True)
_add("f.new_device", ["DEVICE_CHANGE"], "customer.id", None, False, "latest", "new_device_id")
_add("f.out_cnt_60m", list(OUT), "account_id", 60)
for _n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{_n}m", list(OUT), "account_id", _n)
_add("f.out_new_sum_90m", ["TRANSFER"], "account_id", 90, False, "sum", "amount", _new_payee)
_add("f.out_sum_30m_inc", list(OUT), "account_id", 30, True, "sum", "amount")
for _n in (15, 30, 60, 90):
    _add(f"f.out_sum_{_n}m", list(OUT), "account_id", _n, False, "sum", "amount")
_add("f.payers_60m", ["TRANSFER"], "counterparty.account_id", 60, False, "distinct", "account_id")
_add("f.senders_15m", ["TRANSFER"], "counterparty.account_id", 15, True, "distinct", "account_id")
_add("f.senders_to_cp_60m", ["TRANSFER"], "counterparty.account_id", 60, True, "distinct", "account_id")
_add("f.small_card_10m", ["CARD_TXN"], "card_id", 10, False, "count", None, _num_le(100))
_add("f.tr_max_60m", ["TRANSFER"], "account_id", 60, False, "max", "amount")

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}
KNOWN_FACTS = BUILTINS | set(FEATURES)


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def compute_feature(name, ev, t, hist):
    sp = FEATURES[name]
    kv = getp(ev, sp["key"])
    if kv is None:
        return None
    types, flt, key = sp["types"], sp["flt"], sp["key"]

    def qual(e):
        if e.get("type") not in types:
            return False
        if not same(getp(e, key), kv):
            return False
        return flt is None or flt(e)

    agg = sp["agg"]
    if agg == "latest":
        for rec in reversed(hist):
            e = rec["ev"]
            if qual(e):
                if sp["mins"]:
                    return (t - rec["t"]) // 60
                return getp(e, sp["field"])
        return None

    lo = t - sp["win"] * 60
    items = [rec["ev"] for rec in hist if lo <= rec["t"] <= t and qual(rec["ev"])]
    if sp["cur"] and qual(ev):
        items.append(ev)
    if agg == "count":
        return len(items)
    field = sp["field"]
    if agg == "sum":
        return sum(getp(e, field) for e in items if _isnum(getp(e, field)))
    if agg == "max":
        vals = [getp(e, field) for e in items if _isnum(getp(e, field))]
        return max(vals) if vals else None
    if agg == "distinct":
        vals = set()
        for e in items:
            v = getp(e, field)
            if v is not None:
                vals.add((type(v).__name__, v))
        return len(vals)
    return None


def compute_builtin(name, ev, t, ctx):
    typ = ev.get("type")
    if typ not in OUT:
        return None
    if name == "account.balance":
        return ctx["balance"]
    if name == "txn.hour":
        return dhaka_dt(t).hour
    if name == "txn.geo_is_home":
        if typ not in ("TRANSFER", "MFS_CASHOUT"):
            return None
        geo = ev.get("geo")
        home = getp(ev, "customer.home_geo")
        if geo is None or home is None:
            return None
        return geo == home
    if name == "txn.amount_pct_of_monthly_avg":
        amt = ev.get("amount")
        avg = getp(ev, "customer.avg_monthly_out")
        if not _isnum(amt) or not _isnum(avg):
            return None
        return int(amt * 100 // max(1, avg))
    if typ != "TRANSFER":
        return None
    cp = ev.get("counterparty") or {}
    fs = cp.get("first_seen")
    if name == "counterparty.is_new":
        return fs is None
    if name == "counterparty.first_seen_days":
        if fs is None:
            return None
        try:
            return (dhaka_dt(t).date() - date.fromisoformat(fs)).days
        except ValueError:
            return None
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in ctx["fraud_payees"]
    if name == "counterparty.mins_since_beneficiary_add":
        cid = getp(ev, "customer.id")
        pid = cp.get("account_id")
        for rec in reversed(ctx["hist"]):
            e = rec["ev"]
            if e.get("type") == "BENEFICIARY_ADD" and getp(e, "customer.id") == cid \
                    and getp(e, "beneficiary.account_id") == pid:
                return (t - rec["t"]) // 60
        return None
    return None


def compute_fact(name, ev, t, ctx):
    if name in FEATURES:
        return compute_feature(name, ev, t, ctx["hist"])
    if name in BUILTINS:
        return compute_builtin(name, ev, t, ctx)
    return None
