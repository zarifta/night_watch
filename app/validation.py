"""Strict request validation -> VErr(code) for the 400 error codes."""
import re
from datetime import datetime

TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"}

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class VErr(Exception):
    def __init__(self, code):
        self.code = code


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def parse_ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        raise VErr("INVALID_FIELD")
    try:
        return int(datetime.fromisoformat(v).timestamp())
    except ValueError:
        raise VErr("INVALID_FIELD")


def need(d, k):
    if not isinstance(d, dict):
        raise VErr("INVALID_FIELD")
    if k not in d or d[k] is None:
        raise VErr("MISSING_FIELD")
    return d[k]


def s_str(d, k):
    v = need(d, k)
    if not isinstance(v, str):
        raise VErr("INVALID_FIELD")
    return v


def s_int(d, k, minimum=None):
    v = need(d, k)
    if not is_int(v) or (minimum is not None and v < minimum):
        raise VErr("INVALID_FIELD")
    return v


def s_enum(d, k, allowed):
    v = need(d, k)
    if not isinstance(v, str) or v not in allowed:
        raise VErr("INVALID_FIELD")
    return v


def s_bool(d, k):
    v = need(d, k)
    if not isinstance(v, bool):
        raise VErr("INVALID_FIELD")
    return v


def v_customer(ev):
    c = need(ev, "customer")
    if not isinstance(c, dict):
        raise VErr("INVALID_FIELD")
    s_str(c, "id")
    s_enum(c, "segment", SEGMENTS)
    s_enum(c, "age_band", AGE_BANDS)
    s_int(c, "account_age_days", 0)
    s_int(c, "last_active_days", 0)
    s_int(c, "avg_monthly_out", 0)
    s_str(c, "home_geo")


def v_rules(r):
    if not isinstance(r, dict):
        raise VErr("INVALID_FIELD")
    s_str(r, "version")
    d = need(r, "default")
    if not isinstance(d, dict):
        raise VErr("INVALID_FIELD")
    s_enum(d, "decision", DECISIONS)
    s_enum(d, "reason", REASONS)
    rules = need(r, "rules")
    if not isinstance(rules, list):
        raise VErr("INVALID_FIELD")
    for ru in rules:
        if not isinstance(ru, dict):
            raise VErr("INVALID_FIELD")
        s_str(ru, "id")
        s_int(ru, "priority")
        s_bool(ru, "enabled")
        s_str(ru, "text")


def v_config(c):
    if not isinstance(c, dict):
        raise VErr("INVALID_FIELD")
    ns = parse_ts(need(c, "night_start"))
    ne = parse_ts(need(c, "night_end"))
    if ne < ns:
        raise VErr("INVALID_FIELD")
    s_int(c, "hold_capacity_per_hour", 0)
    s_int(c, "gap_timeout_ms", 0)
    accts = need(c, "accounts")
    if not isinstance(accts, list):
        raise VErr("INVALID_FIELD")
    seen_accts = set()
    for a in accts:
        aid = s_str(a, "account_id")
        if aid in seen_accts:
            raise VErr("INVALID_FIELD")
        seen_accts.add(aid)
        s_str(a, "customer_id")
        s_int(a, "balance", 0)
    v_rules(need(c, "rules"))


def v_money_common(ev):
    v_customer(ev)
    s_str(ev, "account_id")
    s_int(ev, "amount", 1)


def validate_event(ev):
    """Raise VErr on the first problem. Returns the event type."""
    s_str(ev, "session_id")
    seq = need(ev, "seq")
    if not is_int(seq) or seq < 1:
        raise VErr("INVALID_FIELD")
    typ = need(ev, "type")
    if not isinstance(typ, str):
        raise VErr("INVALID_FIELD")
    if typ not in TYPES:
        raise VErr("UNKNOWN_TYPE")
    parse_ts(need(ev, "ts"))
    parse_ts(need(ev, "received_at"))

    if typ == "SESSION_START":
        v_config(need(ev, "config"))
    elif typ == "RULES_UPDATE":
        v_rules(need(ev, "rules"))
    elif typ == "SESSION_END":
        pass
    elif typ == "ANALYST_VERDICT":
        s_int(ev, "ref_seq", 1)
        s_enum(ev, "verdict", VERDICTS)
    elif typ == "BENEFICIARY_ADD":
        v_customer(ev)
        b = need(ev, "beneficiary")
        s_str(b, "account_id")
        s_str(b, "bank")
        s_str(b, "name")
    elif typ == "BILL_PAY":
        v_money_common(ev)
        s_str(ev, "biller_category")
    elif typ == "CARD_TXN":
        v_money_common(ev)
        s_str(ev, "card_id")
        m = need(ev, "merchant")
        s_str(m, "id")
        s_str(m, "category")
        s_str(m, "country")
        s_enum(ev, "entry_mode", ENTRY_MODES)
    elif typ == "DEVICE_CHANGE":
        v_customer(ev)
        s_str(ev, "old_device_id")
        s_str(ev, "new_device_id")
    elif typ == "LOGIN":
        v_customer(ev)
        s_str(ev, "device_id")
        s_str(ev, "geo")
        s_bool(ev, "success")
    elif typ == "MFS_CASHOUT":
        v_money_common(ev)
        s_str(ev, "agent_id")
        s_str(ev, "geo")
        _memo(ev)
    elif typ == "PASSWORD_RESET":
        v_customer(ev)
        s_str(ev, "device_id")
        s_str(ev, "method")
    elif typ == "REMITTANCE_IN":
        v_money_common(ev)
        s_str(ev, "source_country")
    elif typ == "SALARY_CREDIT":
        v_money_common(ev)
        s_str(ev, "source")
    elif typ == "SIM_SWAP":
        v_customer(ev)
    elif typ == "TRANSFER":
        v_money_common(ev)
        s_enum(ev, "rail", RAILS)
        s_str(ev, "device_id")
        s_str(ev, "geo")
        cp = need(ev, "counterparty")
        s_str(cp, "account_id")
        s_str(cp, "bank")
        s_str(cp, "name")
        if "first_seen" not in cp:
            raise VErr("MISSING_FIELD")
        fs = cp["first_seen"]
        if fs is not None:
            if not isinstance(fs, str) or not DATE_RE.match(fs):
                raise VErr("INVALID_FIELD")
            try:
                datetime.fromisoformat(fs)
            except ValueError:
                raise VErr("INVALID_FIELD")
        _memo(ev)
    return typ


def _memo(ev):
    if "memo" in ev and ev["memo"] is not None and not isinstance(ev["memo"], str):
        raise VErr("INVALID_FIELD")


EVENT_FIELDS = {
    "type", "amount", "account_id", "customer.id", "customer.segment", "customer.age_band",
    "customer.account_age_days", "customer.last_active_days", "customer.avg_monthly_out",
    "customer.home_geo", "geo", "device_id", "rail", "memo", "counterparty.account_id",
    "counterparty.bank", "counterparty.name", "counterparty.first_seen", "agent_id",
    "card_id", "merchant.id", "merchant.category", "merchant.country", "entry_mode",
    "biller_category", "source", "source_country", "success", "old_device_id",
    "new_device_id", "method", "beneficiary.account_id", "beneficiary.bank",
    "beneficiary.name", "ref_seq", "verdict",
}

_ENV_KEYS = ("session_id", "seq", "type", "ts", "received_at")
_CUST_KEYS = ("id", "segment", "age_band", "account_age_days", "last_active_days", "avg_monthly_out", "home_geo")
_CP_KEYS = ("account_id", "bank", "name", "first_seen")
_BEN_KEYS = ("account_id", "bank", "name")
_MERCH_KEYS = ("id", "category", "country")
_TYPE_KEYS = {
    "SESSION_START": ("config",),
    "RULES_UPDATE": ("rules",),
    "SESSION_END": (),
    "ANALYST_VERDICT": ("ref_seq", "verdict"),
    "BENEFICIARY_ADD": ("customer", "beneficiary"),
    "BILL_PAY": ("customer", "account_id", "amount", "biller_category"),
    "CARD_TXN": ("customer", "account_id", "amount", "card_id", "merchant", "entry_mode"),
    "DEVICE_CHANGE": ("customer", "old_device_id", "new_device_id"),
    "LOGIN": ("customer", "device_id", "geo", "success"),
    "MFS_CASHOUT": ("customer", "account_id", "amount", "agent_id", "geo", "memo"),
    "PASSWORD_RESET": ("customer", "device_id", "method"),
    "REMITTANCE_IN": ("customer", "account_id", "amount", "source_country"),
    "SALARY_CREDIT": ("customer", "account_id", "amount", "source"),
    "SIM_SWAP": ("customer",),
    "TRANSFER": ("customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty", "memo"),
}


def _pick(d, keys):
    return {k: d[k] for k in keys if k in d}


def _clean_rules(r):
    d = _pick(r["default"], ("decision", "reason"))
    rules = [_pick(ru, ("id", "priority", "enabled", "text")) for ru in r["rules"]]
    return {"version": r["version"], "default": d, "rules": rules}


def sanitize_event(ev):
    """Strip any unlisted extra fields (§7.2: ignore unlisted fields everywhere)."""
    typ = ev["type"]
    out = _pick(ev, _ENV_KEYS)
    for k in _TYPE_KEYS[typ]:
        if k not in ev:
            continue
        v = ev[k]
        if k == "customer":
            out[k] = _pick(v, _CUST_KEYS)
        elif k == "counterparty":
            out[k] = _pick(v, _CP_KEYS)
        elif k == "beneficiary":
            out[k] = _pick(v, _BEN_KEYS)
        elif k == "merchant":
            out[k] = _pick(v, _MERCH_KEYS)
        elif k == "rules":
            out[k] = _clean_rules(v)
        elif k == "config":
            accts = [_pick(a, ("account_id", "customer_id", "balance")) for a in v["accounts"]]
            out[k] = {
                "night_start": v["night_start"],
                "night_end": v["night_end"],
                "hold_capacity_per_hour": v["hold_capacity_per_hour"],
                "gap_timeout_ms": v["gap_timeout_ms"],
                "accounts": accts,
                "rules": _clean_rules(v["rules"]),
            }
        else:
            out[k] = v
    return out
