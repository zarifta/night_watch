"""Strict compositional deterministic parser for §1.7 spoken rules + outcome verifier.

parse_rule(text) returns {"when", "then", "stop"} or None.
Iron invariant: if ANY single word, unit, string literal, or connective in `text` is not
100% unambiguously consumed, parse_rule returns None so the LLM fallback takes over.
"""
import re

NUM = r"-?\d+"
CMP_OPS = {
    "at least": "gte", "no more than": "lte", "more than": "gt", "less than": "lt",
    "or more": "gte", "or less": "lte",
}
STR_RE = re.compile(r'"(?:\\.|[^"\\])*"')


def _make_cmp(unit_pat: str = "", allow_ago: bool = False) -> str:
    u = rf"(?:\s+(?:{unit_pat}))?" if unit_pat else ""
    ago = r"(?:\s+ago)?" if allow_ago else ""
    return (
        rf"(?:(?P<pre>at least|no more than|more than|less than)\s+(?P<n1>{NUM}){u}{ago}"
        rf"|(?P<n2>{NUM}){u}{ago}\s+(?P<post>or more|or less){u}{ago})"
    )


CMP_MIN = _make_cmp(r"minutes?", allow_ago=True)
CMP_TAKA = _make_cmp(r"Taka")
CMP_CNT = _make_cmp(r"times?")
CMP_DAYS = _make_cmp(r"days?", allow_ago=True)
CMP_PURE = _make_cmp("")
CMP_ANY_UNIT = _make_cmp(r"Taka|minutes?|days?|times?")

SUBJ = r"(?:the customer's |this customer's |their |the customer |this customer |they )"
SUBJ_OPT = rf"(?:{SUBJ})?"
ACCT = r"(?:the|this|their) account"
KINDS_OK = ("transfer", "cash-out", "card payment", "bill payment")


def _cmp(m):
    if m.group("pre"):
        return CMP_OPS[m.group("pre").lower()], int(m.group("n1"))
    return CMP_OPS[m.group("post").lower()], int(m.group("n2"))


def _leaf(fact, op, value=None):
    if op == "is_missing":
        return {"fact": fact, "op": op}
    return {"fact": fact, "op": op, "value": value}


def _mask_strings(text: str):
    strings = []

    def _sub(m):
        raw = m.group(0)[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        strings.append(raw)
        return f" @S{len(strings) - 1}@ "

    return STR_RE.sub(_sub, text), strings


# ------------------------------------------------------------ Outcome extraction
DECISION_RE = re.compile(
    r"\b(approve|hold|decline)\s+(?:it|this(?:\s+[a-z-]+)?)(?:\s+for\s+the\s+analysts)?\b",
    re.I,
)
REASON_RE = re.compile(
    r"\b(?:as\s+(?:an?\s+)?(account takeover|mule activity|social engineering scam|card testing|dormant reactivation)"
    r"|with\s+(no fraud reason))\b",
    re.I,
)
FREEZE_RE = re.compile(r"\bfreeze\s+the\s+account\b", re.I)
STOP_RE = re.compile(
    r"\b(?:once\s+that\s+matches,?\s+)?(don't\s+check\s+any\s+further\s+rules|do\s+not\s+check\s+any\s+further\s+rules|keep\s+checking\s+the\s+rest)\b",
    re.I,
)
REASON_MAP = {
    "account takeover": "ACCOUNT_TAKEOVER",
    "mule activity": "MULE_ACTIVITY",
    "social engineering scam": "SOCIAL_ENGINEERING_SCAM",
    "card testing": "CARD_TESTING",
    "dormant reactivation": "DORMANT_REACTIVATION",
    "no fraud reason": "NONE",
}


def extract_outcome(text: str):
    """Extract canonical §1.7 (then_dict, stop_bool) after masking string literals, or None."""
    try:
        s = " " + text.replace("\u2019", "'").strip() + " "
        s, _ = _mask_strings(s)
        if '"' in s:
            return None
        out, _ = _strip_outcome(s)
        return out
    except Exception:
        return None


def _strip_outcome(s: str):
    found = {}

    def grab(name, rx, fn):
        nonlocal s

        def sub(m):
            found.setdefault(name, []).append(fn(m))
            return " @O@ "

        s = rx.sub(sub, s)

    grab("decision", DECISION_RE, lambda m: m.group(1).upper())
    grab("reason", REASON_RE, lambda m: REASON_MAP[(m.group(1) or m.group(2)).lower()])
    grab("freeze", FREEZE_RE, lambda m: True)
    grab("stop", STOP_RE, lambda m: not m.group(1).lower().startswith("keep"))

    for k in ("decision", "reason", "stop"):
        if len(found.get(k, [])) != 1:
            return None, s
    if len(found.get("freeze", [])) > 1:
        return None, s
    decision, reason, stop = found["decision"][0], found["reason"][0], found["stop"][0]
    freeze = bool(found.get("freeze"))
    if freeze and decision != "DECLINE":
        return None, s
    if re.search(r"\bfreeze\b", s, re.I):
        return None, s
    return ({"decision": decision, "reason": reason, "freeze": freeze}, stop), s


# ------------------------------------------------------------ Value & operator parsing
ENUM_WORDS = {
    "npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL",
    "online": "ONLINE", "pos": "POS",
    "student": "STUDENT", "salaried": "SALARIED", "business": "BUSINESS",
    "elderly": "ELDERLY", "expat_family": "EXPAT_FAMILY", "general": "GENERAL",
    "fraud": "FRAUD", "legit": "LEGIT",
}


def _parse_single_val(tok: str, strings: list):
    t = tok.strip()
    m = re.fullmatch(r"(?:the\s+string\s+)?@S(\d+)@", t, re.I)
    if m:
        return True, strings[int(m.group(1))]
    m = re.fullmatch(rf"the\s+number\s+({NUM})", t, re.I)
    if m:
        return True, int(m.group(1))
    m = re.fullmatch(rf"({NUM})(?:\s+(?:Taka|minutes?|days?))?", t, re.I)
    if m:
        return True, int(m.group(1))
    low = t.lower()
    if low == "true":
        return True, True
    if low == "false":
        return True, False
    if low == "null":
        return True, None
    if low in ENUM_WORDS:
        return True, ENUM_WORDS[low]
    return False, None


def _parse_val_list(raw: str, strings: list, strings_only: bool = False):
    parts = [p.strip() for p in re.split(r"\s*(?:,|\bor\b|\band\b)\s*", raw.strip()) if p.strip()]
    if not parts:
        return None
    vals = []
    for p in parts:
        ok, v = _parse_single_val(p, strings)
        if not ok or (strings_only and not isinstance(v, str)):
            return None
        vals.append(v)
    return vals


# Fact subject phrases -> canonical §2 fact keyword (with expected unit group: "taka","min","days","num","any")
FACT_PHRASES = [
    # Built-ins
    (r"(?:what (?:the|this) customer could still spend from (?:the|this|their) account just before this event|(?:the )?available balance(?: of (?:the|this) account)?(?: just before this event)?)", "account.balance", "taka"),
    (r"(?:the )?(?:Dhaka hour|hour (?:a|on a) clock in Dhaka showed when (?:the|this) event happened)", "txn.hour", "num"),
    (r"whether (?:the )?(?:event location|payment location|geo|place where this event was made) is(?: exactly)? (?:the customer's|this customer's|their) (?:home|usual) (?:city|district|city or district|geo)", "txn.geo_is_home", "any"),
    (r"(?:the )?amount as a whole percent of (?:the customer's|this customer's|their) average monthly outgoing(?: amount)?", "txn.amount_pct_of_monthly_avg", "num"),
    (r"whether (?:the|this) payee is new", "counterparty.is_new", "any"),
    (r"whether this is a transfer to a payee (?:this customer|the customer|they) (?:has|have) never paid before", "counterparty.is_new", "any"),
    (r"(?:how many )?days ago(?:, counted on a calendar in Dhaka,)? (?:the|this) customer first paid (?:this|the) payee", "counterparty.first_seen_days", "days"),
    (r"whether the bank's analysts have confirmed (?:this|the) payee as a fraudster", "counterparty.confirmed_fraud", "any"),
    (r"(?:the )?full minutes(?: that had passed)? since (?:this|the) customer last added (?:this|the) payee as a beneficiary", "counterparty.mins_since_beneficiary_add", "min"),

    # Features (inclusive / exclusive carefully separated!)
    (r"(?:the )?number of different MFS agents among(?: the)?(?: earlier)? MFS cash-outs of the same account in the 90 minutes before this (?:event|one)\s*(?:,\s*|\()?(?:including this (?:event|one)|this (?:event|one) also counts)(?:\)|,)?", "f.agents_90m", "num"),
    (r"(?:the )?number of earlier bill payments (?:of|from) the same account in the 20 minutes before this (?:event|one)", "f.bills_20m", "num"),
    (r"(?:the )?number of earlier card payments (?:of|on) the same card in the 5 minutes before this (?:event|one)", "f.card_cnt_5m", "num"),
    (r"(?:the )?number of earlier card payments (?:of|on) the same card in the 10 minutes before this (?:event|one)", "f.card_count_10m", "num"),
    (r"(?:the )?number of earlier card payments (?:of|on) the same card in the 15 minutes before this (?:event|one)", "f.card_txn_15m", "num"),
    (r"(?:the )?number of earlier card payments (?:of|on) the same card in the 30 minutes before this (?:event|one)", "f.card_30m", "num"),
    (r"(?:the )?largest amount among(?: the)?(?: earlier)? card payments (?:of|on) the same card in the 120 minutes before this (?:event|one)\s*(?:,\s*|\()?(?:including this (?:event|one)|this (?:event|one) also counts)(?:\)|,)?", "f.card_max_120m", "taka"),
    (r"(?:the )?largest amount among(?: the)? earlier card payments (?:of|on) the same card in the 30 minutes before this (?:event|one)", "f.card_max_30m", "taka"),
    (r"(?:the )?number of earlier card payments of (?:at most|no more than|100 Taka or less|100 or less)(?: 100(?: Taka)?)? (?:of|on) the same card in the 10 minutes before this (?:event|one)", "f.small_card_10m", "num"),
    (r"(?:the )?number of earlier MFS cash-outs (?:of|by) the same customer in the 60 minutes before this (?:event|one)", "f.cash_count_60m", "num"),
    (r"(?:the )?largest amount among(?: the)? earlier MFS cash-outs (?:of|from) the same account in the 45 minutes before this (?:event|one)", "f.cash_max_45m", "taka"),
    (r"(?:the )?number of earlier MFS cash-outs (?:of|from) the same account in the 10 minutes before this (?:event|one)", "f.cashouts_10m", "num"),
    (r"(?:the )?number of different sending accounts among(?: the)?(?: earlier)? transfers to the same payee(?: account)? in the 30 minutes before this (?:event|one)\s*(?:,\s*|\()?(?:including this (?:event|one)|this (?:event|one) also counts)(?:\)|,)?", "f.cp_senders_30m", "num"),
    (r"(?:the )?number of different sending accounts among(?: the)?(?: earlier)? transfers to the same payee(?: account)? in the 15 minutes before this (?:event|one)\s*(?:,\s*|\()?(?:including this (?:event|one)|this (?:event|one) also counts)(?:\)|,)?", "f.senders_15m", "num"),
    (r"(?:the )?number of different sending accounts among(?: the)?(?: earlier)? transfers to the same payee(?: account)? in the 60 minutes before this (?:event|one)\s*(?:,\s*|\()?(?:including this (?:event|one)|this (?:event|one) also counts)(?:\)|,)?", "f.senders_to_cp_60m", "num"),
    (r"(?:the )?number of different sending accounts among(?: the)? earlier transfers to the same payee(?: account)? in the 60 minutes before this (?:event|one)(?:\s*\((?:not counting|excluding) this (?:event|one)\))?", "f.payers_60m", "num"),
    (r"(?:the )?sum of amounts (?:of|over)(?: the)? earlier transfers or logins of the same customer in the 60 minutes before this (?:event|one)", "f.cust_amt_60m", "taka"),
    (r"(?:the )?number of earlier transfers or MFS cash-outs of at least 10000(?: Taka)? (?:of|on|made on) the same device in the 60 minutes before this (?:event|one)", "f.dev_big_60m", "num"),
    (r"(?:the )?number of earlier failed logins (?:of|on) the same device in the 30 minutes before this (?:event|one)", "f.dev_fail_30m", "num"),
    (r"(?:the )?number of different customers (?:among earlier logins or transfers|who logged in or transferred) (?:of|on) the same device in the 60 minutes before this (?:event|one)", "f.dev_people_60m", "num"),
    (r"(?:the )?number of different devices among(?: the)? earlier logins of the same customer in the 60 minutes before this (?:event|one)", "f.devices_60m", "num"),
    (r"(?:the )?number of earlier failed logins of the same customer in the 20 minutes before this (?:event|one)", "f.failed_logins_20m", "num"),
    (r"(?:the )?number of earlier failed logins of the same customer in the 25 minutes before this (?:event|one)", "f.failed_25m", "num"),
    (r"(?:the )?number of earlier failed logins of the same customer in the 30 minutes before this (?:event|one)", "f.failed_logins_30m", "num"),
    (r"(?:the )?number of earlier failed logins of the same customer in the 45 minutes before this (?:event|one)", "f.failed_logins_45m", "num"),
    (r"(?:the )?number of earlier failed logins of the same customer in the 60 minutes before this (?:event|one)", "f.failed_logins_60m", "num"),
    (r"(?:the )?memo of the latest earlier transfer (?:of|from) the same account", "f.last_memo", "any"),
    (r"(?:the )?memo of the latest earlier transfer or MFS cash-out (?:of|from) the same account", "f.last_out_memo", "any"),
    (r"(?:the )?method of (?:their|the customer's|this customer's|(?:the )?latest earlier) (?:latest )?(?:earlier )?password reset(?: of the same customer)?", "f.last_reset_method", "any"),
    (r"(?:the )?new device(?: id)? of (?:their|the customer's|this customer's) latest(?: earlier)? device change", "f.new_device", "any"),
    (r"(?:the )?whole minutes since (?:the customer's|this customer's|their) latest(?: earlier)? device change", "f.mins_since_device_change", "min"),
    (r"(?:the )?whole minutes since (?:the customer's|this customer's|their) latest(?: earlier)? failed login", "f.mins_since_fail", "min"),
    (r"(?:the )?whole minutes since (?:the customer's|this customer's|their) latest(?: earlier)? successful login", "f.mins_since_login", "min"),
    (r"(?:the )?whole minutes since (?:the account's|this account's) latest(?: earlier)? outgoing payment\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)", "f.mins_since_out", "min"),
    (r"(?:the )?whole minutes since (?:the customer's|this customer's|their) latest(?: earlier)? password reset", "f.mins_since_reset", "min"),
    (r"(?:the )?whole minutes since (?:the customer's|this customer's|their) latest(?: earlier)? SIM swap", "f.mins_since_sim_swap", "min"),
    (r"(?:the )?number of(?: earlier)? outgoing payments\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)\s*(?:of|from) the same account in the 10 minutes before this (?:one|event)", "f.out_count_10m", "num"),
    (r"(?:the )?number of(?: earlier)? outgoing payments\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)\s*(?:of|from) the same account in the 15 minutes before this (?:one|event)", "f.out_count_15m", "num"),
    (r"(?:the )?number of(?: earlier)? outgoing payments\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)\s*(?:of|from) the same account in the 20 minutes before this (?:one|event)", "f.out_count_20m", "num"),
    (r"(?:the )?number of(?: earlier)? outgoing payments\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)\s*(?:of|from) the same account in the 25 minutes before this (?:one|event)", "f.out_count_25m", "num"),
    (r"(?:the )?number of(?: earlier)? outgoing payments\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)\s*(?:of|from) the same account in the 30 minutes before this (?:one|event)", "f.out_count_30m", "num"),
    (r"(?:the )?number of(?: earlier)? outgoing payments\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)\s*(?:of|from) the same account in the 60 minutes before this (?:one|event)", "f.out_cnt_60m", "num"),
    (r"(?:the )?sum of amounts (?:of|over)(?: the)? earlier transfers to payees never paid before (?:of|from) the same account in the 90 minutes before this (?:event|one)", "f.out_new_sum_90m", "taka"),
    (r"(?:the )?sum of amounts (?:of|over)(?: the)?(?: earlier)? outgoing payments\s*\([^)]*transfer[^)]*cash-out[^)]*card payment[^)]*bill payment[^)]*\)\s*(?:of|from) the same account in the 30 minutes before this (?:event|one)\s*(?:,\s*|\()?(?:including this (?:event|one)|this (?:event|one) also counts)(?:\)|,)?", "f.out_sum_30m_inc", "taka"),
    (r"(?:the )?largest amount among(?: the)? earlier transfers (?:of|from) the same account in the 60 minutes before this (?:event|one)", "f.tr_max_60m", "taka"),

    # Event fields
    (r"(?:the )?amount", "event.amount", "taka"),
    (r"(?:the )?transfer rail|(?:the )?rail", "event.rail", "any"),
    (r"(?:the )?memo", "event.memo", "any"),
    (r"(?:the )?(?:event location|place where this event was made)", "event.geo", "any"),
    (r"(?:the )?device(?: id)? used", "event.device_id", "any"),
    (r"(?:the )?MFS agent(?: id)?", "event.agent_id", "any"),
    (r"(?:the )?card(?: id)? used", "event.card_id", "any"),
    (r"(?:the )?merchant(?:'s)? country", "event.merchant.country", "any"),
    (r"(?:the )?merchant(?:'s)? category", "event.merchant.category", "any"),
    (r"(?:the )?merchant(?:'s)? id", "event.merchant.id", "any"),
    (r"(?:the )?card entry mode|how the card was used", "event.entry_mode", "any"),
    (r"(?:the )?biller category|what kind of bill", "event.biller_category", "any"),
    (r"(?:the )?salary source|who paid the salary", "event.source", "any"),
    (r"(?:the )?remittance source country|where the remittance came from", "event.source_country", "any"),
    (r"(?:the )?password reset method|how the password was reset", "event.method", "any"),
    (r"(?:the )?payee(?:'s)? account(?: id)?", "event.counterparty.account_id", "any"),
    (r"(?:the )?payee(?:'s)? bank", "event.counterparty.bank", "any"),
    (r"(?:the )?payee(?:'s)? name", "event.counterparty.name", "any"),
    (r"(?:the )?date (?:this|the) customer first paid (?:this|the) payee", "event.counterparty.first_seen", "any"),
    (r"(?:the )?customer(?:'s)? segment", "event.customer.segment", "any"),
    (r"(?:the )?customer(?:'s)? age band", "event.customer.age_band", "any"),
    (r"(?:the )?days since (?:the customer's|this customer's|their) account was opened", "event.customer.account_age_days", "days"),
    (r"(?:the )?days since (?:the|this) customer was last active before tonight", "event.customer.last_active_days", "days"),
    (r"(?:the )?customer(?:'s)? average monthly outgoing(?: amount)?", "event.customer.avg_monthly_out", "taka"),
    (r"(?:the )?customer(?:'s)? (?:usual|home) (?:city|district|city or district)", "event.customer.home_geo", "any"),
]

PRED_PAT = (
    r"(?:"
    r"is\s+missing\s+or\s+null"
    r"|(?:is|equals)\s+one\s+of\s+an\s+empty\s+list\s+of\s+values(?:,\s*which\s+is\s+never\s+true)?"
    r"|(?:is|equals)\s+none\s+of\s+an\s+empty\s+list\s+of\s+values(?:,\s*which\s+is\s+always\s+true)?"
    r"|contains\s+any\s+of\s+these,\s*ignoring\s+case:?\s+(?:@S\d+@(?:\s*(?:,|\bor\b)\s*@S\d+@)*)"
    r"|is\s+(?:one|none)\s+of(?:\s+these)?:?\s+(?:(?:the\s+string\s+)?@S\d+@|the\s+number\s+-?\d+|-?\d+|true|false|null)(?:\s*(?:,|\bor\b)\s*(?:(?:the\s+string\s+)?@S\d+@|the\s+number\s+-?\d+|-?\d+|true|false|null))*"
    rf"|(?:is|equals)\s+{CMP_ANY_UNIT}"
    r"|(?:is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than)\s+(?:(?:the\s+string\s+)?@S\d+@|the\s+number\s+-?\d+|-?\d+(?:\s+(?:Taka|minutes?|days?))?|true|false|null|NPSB|BEFTN|RTGS|INTERNAL|ONLINE|POS|STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL|FRAUD|LEGIT)(?!\s+or\s+(?:more|less))"
    r"|(?:is\s+equal\s+to|equals|is)\s+(?:(?:the\s+string\s+)?@S\d+@|the\s+number\s+-?\d+|-?\d+(?:\s+(?:Taka|minutes?|days?))?|true|false|null|NPSB|BEFTN|RTGS|INTERNAL|ONLINE|POS|STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL|FRAUD|LEGIT)(?!\s+or\s+(?:more|less))"
    r")"
)

UNIT_FOR_KIND = {
    "taka": re.compile(rf"^(?:is|equals)\s+{CMP_TAKA}$", re.I),
    "min": re.compile(rf"^(?:is|equals)\s+{CMP_MIN}$", re.I),
    "days": re.compile(rf"^(?:is|equals)\s+{CMP_DAYS}$", re.I),
    "num": re.compile(rf"^(?:is|equals)\s+{CMP_PURE}$", re.I),
    "any": re.compile(rf"^(?:is|equals)\s+{CMP_ANY_UNIT}$", re.I),
}


def _eval_predicate(fact: str, ukind: str, pred: str, strings: list):
    p = pred.strip()
    if re.fullmatch(r"is\s+missing\s+or\s+null", p, re.I):
        return _leaf(fact, "is_missing")
    if re.fullmatch(r"(?:is|equals)\s+one\s+of\s+an\s+empty\s+list\s+of\s+values(?:,\s*which\s+is\s+never\s+true)?", p, re.I):
        return _leaf(fact, "in", [])
    if re.fullmatch(r"(?:is|equals)\s+none\s+of\s+an\s+empty\s+list\s+of\s+values(?:,\s*which\s+is\s+always\s+true)?", p, re.I):
        return _leaf(fact, "not_in", [])
    m = re.fullmatch(r"contains\s+any\s+of\s+these,\s*ignoring\s+case:?\s+(.+)", p, re.I)
    if m:
        vals = _parse_val_list(m.group(1), strings, strings_only=True)
        return _leaf(fact, "contains_any", vals) if vals is not None else None
    m = re.fullmatch(r"is\s+(one|none)\s+of(?:\s+these)?:?\s+(.+)", p, re.I)
    if m:
        op = "in" if m.group(1).lower() == "one" else "not_in"
        vals = _parse_val_list(m.group(2), strings, strings_only=False)
        return _leaf(fact, op, vals) if vals is not None else None
    m = UNIT_FOR_KIND[ukind].fullmatch(p)
    if m:
        op, n = _cmp(m)
        return _leaf(fact, op, n)
    # If numeric comparison matched CMP_ANY_UNIT with the WRONG unit (e.g. "hours" or "days" on "min"), reject!
    if re.fullmatch(rf"(?:is|equals)\s+{CMP_ANY_UNIT}", p, re.I):
        return None
    m = re.fullmatch(r"(?:is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than)\s+(.+)", p, re.I)
    if m:
        ok, v = _parse_single_val(m.group(1), strings)
        return _leaf(fact, "neq", v) if ok else None
    m = re.fullmatch(r"(?:is\s+equal\s+to|equals|is)\s+(.+)", p, re.I)
    if m:
        ok, v = _parse_single_val(m.group(1), strings)
        return _leaf(fact, "eq", v) if ok else None
    return None


COMPILED_FACT_PREDS = [
    (re.compile(rf"\b(?P<subj>{fp})\s+(?P<pred>{PRED_PAT})(?=\s|$|[,;:.])", re.I), fact, ukind)
    for fp, fact, ukind in FACT_PHRASES
]


# ------------------------------------------------------------ Parameterized & verbal leaves
def _h_sim(m):
    op, n = _cmp(m)
    return _leaf("f.mins_since_sim_swap", op, n)


def _h_reset(m):
    op, n = _cmp(m)
    return _leaf("f.mins_since_reset", op, n)


def _h_dev_chg(m):
    op, n = _cmp(m)
    return _leaf("f.mins_since_device_change", op, n)


def _h_failed(m):
    op, n = _cmp(m)
    w = int(m.group("w"))
    if w == 25:
        return _leaf("f.failed_25m", op, n)
    if w in (20, 30, 45, 60):
        return _leaf(f"f.failed_logins_{w}m", op, n)
    return None


def _h_small_card(m):
    op, n = _cmp(m)
    return _leaf("f.small_card_10m", op, n)


def _h_out(m):
    paren = (m.group("par") or "").lower()
    if not all(k in paren for k in KINDS_OK):
        return None
    op, n = _cmp(m)
    w = int(m.group("w"))
    if w == 60:
        return _leaf("f.out_cnt_60m", op, n)
    if w in (10, 15, 20, 25, 30):
        return _leaf(f"f.out_count_{w}m", op, n)
    return None


def _h_out_sum_param(m):
    paren = (m.group("par") or "").lower()
    if not all(k in paren for k in KINDS_OK):
        return None
    op, n = _cmp(m)
    w = int(m.group("w"))
    if w in (15, 30, 60, 90):
        return _leaf(f"f.out_sum_{w}m", op, n)
    return None


SEG_WORDS = {
    "elderly": "ELDERLY", "student": "STUDENT", "salaried": "SALARIED",
    "business": "BUSINESS", "expat family": "EXPAT_FAMILY", "general": "GENERAL",
}

VERBAL_LEAVES = [
    (re.compile(rf"{SUBJ_OPT}(?:latest )?SIM (?:was swapped|swap was) {CMP_MIN}", re.I), _h_sim),
    (re.compile(rf"{SUBJ_OPT}(?:latest )?password (?:was reset|reset was) {CMP_MIN}", re.I), _h_reset),
    (re.compile(rf"{SUBJ_OPT}(?:latest )?device (?:was changed|change was) {CMP_MIN}", re.I), _h_dev_chg),
    (re.compile(rf"(?:the|this) card (?:has )?had {CMP_PURE} earlier card payments? of at most 100 Taka in the 10 minutes before this (?:event|one)", re.I), _h_small_card),
    (re.compile(rf"{SUBJ_OPT}(?:has |have |had )?failed to log in {CMP_CNT} in the (?P<w>\d+) minutes before this (?:event|one)", re.I), _h_failed),
    (re.compile(rf"{SUBJ_OPT}(?:has |have |had )?(?:made |had )?{CMP_PURE} failed logins? in the (?P<w>\d+) minutes before this (?:event|one)", re.I), _h_failed),
    (re.compile(r"it's a transfer to a payee (?:that )?(?:this customer|the customer|they) (?:has|have) never paid before", re.I),
     lambda m: _leaf("counterparty.is_new", "eq", True)),
    (re.compile(r"the bank's analysts have confirmed (?:this|the) payee as a fraudster", re.I),
     lambda m: _leaf("counterparty.confirmed_fraud", "eq", True)),
    (re.compile(rf"{SUBJ}was last active {CMP_DAYS} before tonight", re.I),
     lambda m: _leaf("event.customer.last_active_days", *_cmp(m))),
    (re.compile(r"(?:it is |it's )?sent by (?P<rail>NPSB|BEFTN|RTGS|INTERNAL)\b", re.I),
     lambda m: _leaf("event.rail", "eq", m.group("rail").upper())),
    (re.compile(r"(?:the|this) card was used online\b", re.I),
     lambda m: _leaf("event.entry_mode", "eq", "ONLINE")),
    (re.compile(r"(?:the|this) card was used at (?:a )?(?:point of sale|POS)\b", re.I),
     lambda m: _leaf("event.entry_mode", "eq", "POS")),
    (re.compile(r"(?:the|this) customer is (?:an? )?(?P<seg>elderly|student|salaried|business|expat family|general)(?: customer)?\b", re.I),
     lambda m: _leaf("event.customer.segment", "eq", SEG_WORDS[m.group("seg").lower()])),
    (re.compile(r"(?:they are|(?:the|this) customer is) aged 60 or more\b", re.I),
     lambda m: _leaf("event.customer.age_band", "eq", "60+")),
    (re.compile(r"(?:they are|(?:the|this) customer is) aged (?P<a>18|26|36|46)(?:\s+to\s+|-)(?P<b>25|35|45|59)\b", re.I),
     lambda m: _leaf("event.customer.age_band", "eq", f"{m.group('a')}-{m.group('b')}")
     if f"{m.group('a')}-{m.group('b')}" in ("18-25", "26-35", "36-45", "46-59") else None),
    (re.compile(rf"{ACCT} (?:has )?(?:already )?(?:made|sent) {CMP_PURE} outgoing payments?\s*\((?P<par>[^)]*)\)\s*in the (?P<w>\d+) minutes before this (?:one|event)", re.I), _h_out),
    (re.compile(rf"(?:the )?sum of amounts (?:of|over)(?: the)? earlier outgoing payments?\s*\((?P<par>[^)]*)\)\s*(?:of|from) the same account in the (?P<w>\d+) minutes before this (?:event|one)\s+(?:is|equals)\s+{CMP_TAKA}", re.I), _h_out_sum_param),
    (re.compile(r"all of an empty list of conditions are met(?:,\s*which is always true)?", re.I),
     lambda m: {"all": []}),
    (re.compile(r"any(?: one)? of an empty list of conditions (?:are|is) met(?:,\s*which is never true)?", re.I),
     lambda m: {"any": []}),
]

WORDS = {"two": 2, "three": 3, "four": 4, "five": 5}
FILLER = {"if", "when", "then"}
TOKEN_RE = re.compile(r"@L\d+@|@S\d+@|@O@|NOTCASE|ALLOF\d*|ANYONE|[A-Za-z']+|[,;:.]|\S")


def parse_rule(text):
    try:
        return _parse(text)
    except Exception:
        return None


def _parse(text):
    s = " " + text.replace("\u2019", "'").strip() + " "
    s, strings = _mask_strings(s)
    if '"' in s:
        return None

    outcome, s = _strip_outcome(s)
    if outcome is None:
        return None
    then_dict, stop = outcome

    leaves = []

    # 1. Verbal & parameterized leaves first
    for rx, h in VERBAL_LEAVES:
        def sub_v(m, h=h):
            c = h(m)
            if c is None:
                return m.group(0)
            leaves.append(c)
            return f" @L{len(leaves) - 1}@ "

        s = rx.sub(sub_v, s)

    # 2. Compositional <fact phrase> + <predicate> leaves
    for rx, fact, ukind in COMPILED_FACT_PREDS:
        def sub_fp(m, fact=fact, ukind=ukind):
            c = _eval_predicate(fact, ukind, m.group("pred"), strings)
            if c is None:
                return m.group(0)
            leaves.append(c)
            return f" @L{len(leaves) - 1}@ "

        s = rx.sub(sub_fp, s)

    # 3. Connective markers
    s = re.sub(r"\bit\s+is\s+not\s+the\s+case\s+that\b", " NOTCASE ", s, flags=re.I)

    def _sub_nthings(m):
        n = WORDS[m.group(1).lower()]
        return f" ALLOF{n} "

    s = re.sub(r"\b(two|three|four|five)\s+things(?:\s+come\s+together)?\b", _sub_nthings, s, flags=re.I)
    s = re.sub(r"\ball\s+of\s+these\b", " ALLOF ", s, flags=re.I)
    s = re.sub(r"\bany\s+one\s+of\s+these\b", " ANYONE ", s, flags=re.I)
    s = re.sub(r"\bon\s+top\s+of\s+both\s+of\s+those\b", " ", s, flags=re.I)

    toks = []
    for t in TOKEN_RE.findall(s):
        low = t.lower()
        if t.startswith("@L") or t in ("@O@", "NOTCASE", "ALLOF", "ANYONE") or t.startswith("ALLOF"):
            toks.append(t)
        elif t.startswith("@S"):
            return None  # unconsumed string literal -> delegate to LLM
        elif low in FILLER:
            continue
        elif low in (",", ";", ":", "."):
            if not toks or toks[-1] != "SEP":
                toks.append("SEP")
        elif low in ("and", "or", "either", "both"):
            toks.append(low)
        else:
            return None  # unknown word, digit, Bangla char, or symbol -> delegate to LLM

    # Strip separators and outcome markers at the edges; outcome markers must never sit inside condition
    start = 0
    while start < len(toks) and toks[start] in ("@O@", "SEP", "and"):
        start += 1
    end = len(toks)
    while end > start and toks[end - 1] in ("@O@", "SEP", "and"):
        end -= 1
    toks = toks[start:end]
    if not toks or any(t == "@O@" for t in toks):
        return None

    when = _parse_bool_expr(toks, leaves)
    if when is None:
        return None
    return {"when": when, "then": then_dict, "stop": stop}


# ------------------------------------------------------------ Recursive-descent boolean parser
def _parse_bool_expr(toks: list, leaves: list):
    node, pos = _rd_expr(toks, 0, leaves, depth=0)
    if node is None:
        return None
    while pos < len(toks) and toks[pos] == "SEP":
        pos += 1
    if pos != len(toks):
        return None
    return node


def _skip_sep(toks, pos):
    while pos < len(toks) and toks[pos] == "SEP":
        pos += 1
    return pos


def _rd_expr(toks, pos, leaves, depth):
    """Top-level or grouped expression: supports NOTCASE, ALLOF, ANYONE, both..and, either..or, or implicit conjunction."""
    if depth > 6:
        return None, pos
    pos = _skip_sep(toks, pos)
    if pos >= len(toks):
        return None, pos

    t = toks[pos]

    # Top-level explicit list headers: "all of these: A, B, [and] C" or "any one of these: A, B, [or] C"
    if t == "ALLOF" or t.startswith("ALLOF"):
        n_exp = int(t[5:]) if len(t) > 5 else None
        pos = _skip_sep(toks, pos + 1)
        items = []
        while pos < len(toks):
            child, pos = _rd_atom(toks, pos, leaves, depth + 1)
            if child is None:
                return None, pos
            items.append(child)
            nxt = _skip_sep(toks, pos)
            if nxt < len(toks) and toks[nxt] == "and":
                pos = _skip_sep(toks, nxt + 1)
            elif nxt > pos and nxt < len(toks) and toks[nxt] not in ("or",):
                # comma/semicolon-separated item in ALLOF list
                pos = nxt
            else:
                pos = nxt
                break
        if not items or (n_exp is not None and len(items) != n_exp):
            return None, pos
        return (items[0] if len(items) == 1 and n_exp is None else {"all": items}), pos

    if t == "ANYONE":
        pos = _skip_sep(toks, pos + 1)
        items = []
        while pos < len(toks):
            child, pos = _rd_atom(toks, pos, leaves, depth + 1)
            if child is None:
                return None, pos
            items.append(child)
            nxt = _skip_sep(toks, pos)
            # Note: inside ANYONE, only SEP or "or" may separate items — "and" is ambiguous and rejected!
            if nxt < len(toks) and toks[nxt] == "or":
                pos = _skip_sep(toks, nxt + 1)
            elif nxt > pos and nxt < len(toks) and toks[nxt] != "and":
                pos = nxt
            else:
                pos = nxt
                break
        if not items:
            return None, pos
        return {"any": items}, pos

    # Otherwise parse a top-level `and`-chain of atoms (bare `or` without `either` is rejected per §1.7)
    first, pos = _rd_atom(toks, pos, leaves, depth)
    if first is None:
        return None, pos
    items = [first]
    while True:
        nxt = _skip_sep(toks, pos)
        if nxt < len(toks) and toks[nxt] == "and":
            pos = _skip_sep(toks, nxt + 1)
            child, pos = _rd_atom(toks, pos, leaves, depth)
            if child is None:
                return None, pos
            items.append(child)
        else:
            break
    return (items[0] if len(items) == 1 else {"all": items}), pos


def _rd_atom(toks, pos, leaves, depth):
    """Single atomic or explicitly bracketed boolean group: @L@, NOTCASE <atom>, both <atom> and <atom>, either <atom> or <atom>."""
    if depth > 6:
        return None, pos
    pos = _skip_sep(toks, pos)
    if pos >= len(toks):
        return None, pos
    t = toks[pos]

    if t.startswith("@L"):
        return leaves[int(t[2:-1])], pos + 1

    if t == "NOTCASE":
        child, pos = _rd_atom(toks, pos + 1, leaves, depth + 1)
        if child is None:
            return None, pos
        return {"not": child}, pos

    if t == "both":
        c1, pos = _rd_atom(toks, pos + 1, leaves, depth + 1)
        if c1 is None:
            return None, pos
        pos = _skip_sep(toks, pos)
        if pos >= len(toks) or toks[pos] != "and":
            return None, pos
        c2, pos = _rd_atom(toks, pos + 1, leaves, depth + 1)
        if c2 is None:
            return None, pos
        return {"all": [c1, c2]}, pos

    if t == "either":
        c1, pos = _rd_atom(toks, pos + 1, leaves, depth + 1)
        if c1 is None:
            return None, pos
        alts = [c1]
        while True:
            nxt = _skip_sep(toks, pos)
            if nxt < len(toks) and toks[nxt] == "or":
                c_next, pos = _rd_atom(toks, nxt + 1, leaves, depth + 1)
                if c_next is None:
                    return None, pos
                alts.append(c_next)
            else:
                break
        if len(alts) < 2:
            return None, pos
        return {"any": alts}, pos

    return None, pos
