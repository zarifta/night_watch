"""Rule evaluation: operators, conditions, rule ordering and outcome aggregation."""
import unicodedata

from .features import KNOWN_FACTS, getp


def kind(x):
    if isinstance(x, bool):
        return "b"
    if isinstance(x, (int, float)):
        return "n"
    if isinstance(x, str):
        return "s"
    if x is None:
        return "z"
    if isinstance(x, list):
        return "l"
    return "o"


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def leaf(fv, op, value):
    if op == "is_missing":
        return fv is None
    if fv is None:
        return False
    fk = kind(fv)
    if op in ("eq", "neq"):
        if kind(value) != fk:
            return False
        eq = fv == value
        return eq if op == "eq" else not eq
    if op in ("gt", "gte", "lt", "lte"):
        if fk != "n" or kind(value) != "n":
            return False
        return {"gt": fv > value, "gte": fv >= value, "lt": fv < value, "lte": fv <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(kind(e) == fk and e == fv for e in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if fk != "s" or not isinstance(value, list) or not all(isinstance(e, str) for e in value):
            return False
        h = _norm(fv)
        return any(_norm(e) in h for e in value)
    return False


def evaluate(cond, get):
    if "all" in cond:
        return all(evaluate(c, get) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, get) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], get)
    return leaf(get(cond["fact"]), cond["op"], cond.get("value"))


def collect_facts(cond, out):
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any")):
            collect_facts(c, out)
    elif "not" in cond:
        collect_facts(cond["not"], out)
    else:
        f = cond.get("fact")
        if isinstance(f, str) and f in KNOWN_FACTS and f not in out:
            out.append(f)


def build_ruleset(default, rules):
    """rules: list of dicts {id, priority, when, then, stop}. Returns live ruleset."""
    rules = sorted(rules, key=lambda r: (r["priority"], r["id"]))
    facts = []
    for r in rules:
        collect_facts(r["when"], facts)
    return {"default": default, "rules": rules, "facts": facts}


SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def combine_matches(matched, default):
    """Resolve final (decision, reason_codes, matched_ids, freeze) from matched rules."""
    if not matched:
        return default["decision"], [default["reason"]], [], False
    final = max((m["then"]["decision"] for m in matched), key=lambda d: SEVERITY[d])
    reasons = []
    for m in matched:
        if m["then"]["decision"] == final:
            rs = m["then"]["reason"]
            if rs != "NONE" and rs not in reasons:
                reasons.append(rs)
    if not reasons:
        reasons = ["NONE"]
    freeze = final == "DECLINE" and any(
        m["then"]["decision"] == "DECLINE" and m["then"].get("freeze") for m in matched)
    return final, reasons, [m["id"] for m in matched], freeze


def run_rules(ruleset, get):
    """Returns (decision, reason_codes, matched_ids, freeze)."""
    matched = []
    for r in ruleset["rules"]:
        try:
            hit = evaluate(r["when"], get)
        except Exception:
            hit = False
        if hit:
            matched.append(r)
            if r["stop"]:
                break
    return combine_matches(matched, ruleset["default"])
