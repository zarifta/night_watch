"""Compile spoken-English rules into exact rules (hybrid: strict parser first, then compact hedged LLM)."""
import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

import httpx

from . import parser
from .features import KNOWN_FACTS
from .rules import build_ruleset
from .validation import DECISIONS, EVENT_FIELDS, REASONS

log = logging.getLogger("nightwatch.compiler")

CACHE = {}        # text -> {"when","then","stop"}
INFLIGHT = {}     # text -> asyncio.Future (resolves to compiled rule dict or None)
DEAD_MODELS = set()
NO_THINKING_MODELS = set()
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

_CACHE_FILE = Path(os.environ.get("RULE_CACHE_FILE", ".rule_cache.json"))
_CLIENT = None
_CLIENT_LOOP = None
_SEM = None
_SEM_LOOP = None

# Exact-meaning, exact-window spelling normalizations for irregular §2 keyword names ONLY.
FACT_ALIASES = {
    "f.out_count_60m": "f.out_cnt_60m",
    "f.out_cnt_10m": "f.out_count_10m",
    "f.out_cnt_15m": "f.out_count_15m",
    "f.out_cnt_20m": "f.out_count_20m",
    "f.out_cnt_25m": "f.out_count_25m",
    "f.out_cnt_30m": "f.out_count_30m",
    "f.failed_logins_25m": "f.failed_25m",
    "f.failed_20m": "f.failed_logins_20m",
    "f.failed_30m": "f.failed_logins_30m",
    "f.failed_45m": "f.failed_logins_45m",
    "f.failed_60m": "f.failed_logins_60m",
    "f.card_count_5m": "f.card_cnt_5m",
    "f.card_txn_5m": "f.card_cnt_5m",
    "f.card_5m": "f.card_cnt_5m",
    "f.card_cnt_10m": "f.card_count_10m",
    "f.card_txn_10m": "f.card_count_10m",
    "f.card_10m": "f.card_count_10m",
    "f.card_cnt_15m": "f.card_txn_15m",
    "f.card_count_15m": "f.card_txn_15m",
    "f.card_15m": "f.card_txn_15m",
    "f.card_cnt_30m": "f.card_30m",
    "f.card_count_30m": "f.card_30m",
    "f.card_txn_30m": "f.card_30m",
    "event.account.balance": "account.balance",
    "event.txn.hour": "txn.hour",
    "event.txn.geo_is_home": "txn.geo_is_home",
    "event.txn.amount_pct_of_monthly_avg": "txn.amount_pct_of_monthly_avg",
    "event.counterparty.is_new": "counterparty.is_new",
    "event.counterparty.first_seen_days": "counterparty.first_seen_days",
    "event.counterparty.confirmed_fraud": "counterparty.confirmed_fraud",
    "event.counterparty.mins_since_beneficiary_add": "counterparty.mins_since_beneficiary_add",
}

MODEL_THINKING = {
    "gemini-3.5-flash-lite": {"thinkingLevel": "MINIMAL"},
    "gemini-flash-lite-latest": None,
    "gemini-3.5-flash": {"thinkingLevel": "MINIMAL"},
    "gemini-3.6-flash": {"thinkingLevel": "MINIMAL"},
    "gemini-flash-latest": {"thinkingLevel": "MINIMAL"},
}

# Compact, lossless keyword catalog (~1,450 tokens total prompt for fast TTFT under congestion)
KEYWORDS = """
EVENT FIELDS (prefix event.):
type (LOGIN|DEVICE_CHANGE|SIM_SWAP|PASSWORD_RESET|BENEFICIARY_ADD|TRANSFER|MFS_CASHOUT|CARD_TXN|BILL_PAY|SALARY_CREDIT|REMITTANCE_IN|ANALYST_VERDICT), amount, account_id, customer.id, customer.segment (STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL), customer.age_band (18-25|26-35|36-45|46-59|60+), customer.account_age_days, customer.last_active_days, customer.avg_monthly_out, customer.home_geo, geo, device_id, rail (NPSB|BEFTN|RTGS|INTERNAL), memo, counterparty.account_id, counterparty.bank, counterparty.name, counterparty.first_seen, agent_id, card_id, merchant.id, merchant.category, merchant.country, entry_mode (ONLINE|POS), biller_category, source, source_country, success (bool), old_device_id, new_device_id, method, beneficiary.account_id, beneficiary.bank, beneficiary.name, ref_seq, verdict (FRAUD|LEGIT).

BUILT-INS (no event. prefix):
account.balance: spendable balance of account_id before this event
txn.hour: Dhaka hour 0-23
txn.geo_is_home: bool, event geo == customer.home_geo
txn.amount_pct_of_monthly_avg: floor(amount*100/max(1,avg_monthly_out))
counterparty.is_new: bool, transfer to payee customer never paid before (first_seen is null)
counterparty.first_seen_days: days ago (Dhaka calendar) customer first paid payee
counterparty.confirmed_fraud: bool, analysts confirmed payee as fraudster
counterparty.mins_since_beneficiary_add: full mins since customer last added payee as beneficiary

FEATURES ([+cur]=current event ALSO counts; default=earlier only, current does NOT count; OUT=transfer/MFS cash-out/card/bill):
f.agents_90m: distinct agent_id in MFS_CASHOUT of account_id in 90m [+cur]
f.bills_20m: count BILL_PAY of account_id in 20m
f.card_cnt_5m | f.card_count_10m | f.card_txn_15m | f.card_30m: count CARD_TXN of card_id in 5/10/15/30m (exact names; no other windows)
f.card_max_120m: max amount in CARD_TXN of card_id in 120m [+cur]
f.card_max_30m: max amount in earlier CARD_TXN of card_id in 30m
f.small_card_10m: count CARD_TXN (amount<=100) of card_id in 10m
f.cash_count_60m: count MFS_CASHOUT of CUSTOMER (customer.id) in 60m
f.cash_max_45m: max amount in MFS_CASHOUT of account_id in 45m
f.cashouts_10m: count MFS_CASHOUT of ACCOUNT (account_id) in 10m
f.cp_senders_30m: distinct account_id in TRANSFER to counterparty.account_id in 30m [+cur]
f.senders_15m: distinct account_id in TRANSFER to counterparty.account_id in 15m [+cur]
f.senders_to_cp_60m: distinct account_id in TRANSFER to counterparty.account_id in 60m [+cur]
f.payers_60m: distinct account_id in earlier TRANSFER to counterparty.account_id in 60m (current NOT counted!)
f.cust_amt_60m: sum amount over TRANSFER or LOGIN of customer.id in 60m
f.dev_big_60m: count TRANSFER or MFS_CASHOUT (amount>=10000) of device_id in 60m
f.dev_fail_30m: count failed LOGIN of DEVICE (device_id) in 30m
f.dev_people_60m: distinct customer.id in LOGIN or TRANSFER of device_id in 60m
f.devices_60m: distinct device_id in LOGIN of customer.id in 60m
f.failed_25m | f.failed_logins_20m | f.failed_logins_30m | f.failed_logins_45m | f.failed_logins_60m: count failed LOGIN of CUSTOMER (customer.id) in 25/20/30/45/60m (no other windows)
f.last_memo: memo of latest TRANSFER of account_id
f.last_out_memo: memo of latest TRANSFER or MFS_CASHOUT of account_id
f.last_reset_method: method of latest PASSWORD_RESET of customer.id
f.new_device: new_device_id of latest DEVICE_CHANGE of customer.id
f.mins_since_device_change | f.mins_since_fail | f.mins_since_login | f.mins_since_reset | f.mins_since_sim_swap: whole mins since customer's latest DEVICE_CHANGE / failed LOGIN / successful LOGIN / PASSWORD_RESET / SIM_SWAP
f.mins_since_out: whole mins since account_id's latest OUT
f.out_cnt_60m | f.out_count_10m | f.out_count_15m | f.out_count_20m | f.out_count_25m | f.out_count_30m: count OUT of account_id in 60/10/15/20/25/30m (no other windows)
f.out_new_sum_90m: sum amount in earlier TRANSFER (first_seen null) of account_id in 90m
f.out_sum_30m_inc: sum amount in OUT of account_id in 30m [+cur]
f.out_sum_15m | f.out_sum_30m | f.out_sum_60m | f.out_sum_90m: sum amount in earlier OUT of account_id in 15/30/60/90m (current NOT counted; no other windows)
f.tr_max_60m: max amount in earlier TRANSFER of account_id in 60m
"""

SYSTEM = f"""Translate spoken English bank fraud rules into exact JSON.
Return JSON array: [{{"index":0,"when":<cond>,"then":{{"decision":"APPROVE"|"HOLD"|"DECLINE","reason":"ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE","freeze":bool}},"stop":bool}},...]
cond = {{"fact":<kw>,"op":"eq"|"neq"|"gt"|"gte"|"lt"|"lte"|"in"|"not_in"|"contains_any"|"is_missing","value":<val>}} | {{"all":[...]}} | {{"any":[...]}} | {{"not":<cond>}}

STRICT RULES:
1. Map every phrase to its exact keyword below. If a concept or window does NOT exist in the table (e.g. risk score, failed logins in 15m, outgoing count in 45m), emit fact "unknown.undefined" (NEVER approximate, NEVER use event. prefix).
2. Twin checks: 60m payee senders [+cur]=f.senders_to_cp_60m vs earlier-only=f.payers_60m; 30m OUT sum [+cur]=f.out_sum_30m_inc vs earlier-only=f.out_sum_30m; 30m failed logins device=f.dev_fail_30m vs customer=f.failed_logins_30m; transfer-only memo=f.last_memo vs transfer/cashout memo=f.last_out_memo.
3. NEVER simplify logic: "it is not the case that ..." MUST wrap {{"not":...}} (never turn not(neq) into eq or not(gt) into lte).
4. Ops: "at least"/"or more"=gte; "no more than"/"or less"=lte; "more than"=gt; "less than"=lt; "is not equal to"/"something other than"=neq; "is missing or null"=is_missing; "is one of"=in [...]; "is none of"=not_in [...] (even 1 item or empty []); "contains any of these, ignoring case"=contains_any [...]. For "<fact> is one/none of an empty list of values", keep <fact> with value:[]. Only empty condition groups use {{"all":[]}} / {{"any":[]}}.
5. Strict types: integers stay int; quoted strings keep exact text/Bangla; true/false/null; "the number 1"->1; "the string \\"7000\\""->"7000". "aged 60 or more"->event.customer.age_band eq "60+". Only add event.type eq "..." when event kind is stated standalone (not inside counterparty.is_new).
6. Outcome: approve/hold/decline; "no fraud reason"=NONE; "freeze the account"=>freeze:true (DECLINE only); "don't check any further rules"=>stop:true, "keep checking the rest"=>stop:false.
{KEYWORDS}"""


def _load_disk_cache():
    try:
        if _CACHE_FILE.is_file():
            data = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(k, str) and _clean(v) is not None:
                        CACHE[k] = _clean(v)
    except Exception:
        pass


def _save_disk_cache(new_entries: dict):
    if not new_entries or os.environ.get("GEMINI_API_KEY") in (None, "", "fake-key"):
        return
    try:
        existing = {}
        if _CACHE_FILE.is_file():
            raw = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                existing = raw
        existing.update(new_entries)
        tmp = _CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_CACHE_FILE)
    except Exception:
        pass


def _get_client() -> httpx.AsyncClient:
    global _CLIENT, _CLIENT_LOOP
    loop = asyncio.get_running_loop()
    if _CLIENT is None or _CLIENT_LOOP is not loop or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        _CLIENT_LOOP = loop
    return _CLIENT


def _get_sem() -> asyncio.Semaphore:
    global _SEM, _SEM_LOOP
    loop = asyncio.get_running_loop()
    if _SEM is None or _SEM_LOOP is not loop:
        _SEM = asyncio.Semaphore(int(os.environ.get("GEMINI_CONCURRENCY", "6")))
        _SEM_LOOP = loop
    return _SEM


def _valid_cond(c, depth=0):
    if not isinstance(c, dict) or depth > 12:
        return False
    if "all" in c:
        return len(c) == 1 and isinstance(c["all"], list) and all(_valid_cond(x, depth + 1) for x in c["all"])
    if "any" in c:
        return len(c) == 1 and isinstance(c["any"], list) and all(_valid_cond(x, depth + 1) for x in c["any"])
    if "not" in c:
        return len(c) == 1 and _valid_cond(c["not"], depth + 1)
    f, op = c.get("fact"), c.get("op")
    if not isinstance(f, str) or not f or op not in OPS:
        return False
    if op == "is_missing":
        return True
    if "value" not in c:
        return False
    v = c["value"]
    if op in ("in", "not_in"):
        return isinstance(v, list)
    if op == "contains_any":
        return isinstance(v, list) and all(isinstance(x, str) for x in v)
    if op in ("gt", "gte", "lt", "lte"):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    return True


def _coerce_num(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_coerce_num(x) for x in v]
    return v


def _normalize_cond(c):
    if "all" in c:
        return {"all": [_normalize_cond(x) for x in c["all"]]}
    if "any" in c:
        return {"any": [_normalize_cond(x) for x in c["any"]]}
    if "not" in c:
        return {"not": _normalize_cond(c["not"])}
    f = c["fact"].strip()
    f = FACT_ALIASES.get(f, f)
    if f not in KNOWN_FACTS and not f.startswith("event.") and f in EVENT_FIELDS:
        f = "event." + f
    if f.startswith("event.") and f[6:] not in EVENT_FIELDS:
        f = "unknown." + f[6:]
    op = c["op"]
    if op == "is_missing":
        return {"fact": f, "op": "is_missing"}
    return {"fact": f, "op": op, "value": _coerce_num(c["value"])}


def _clean(r, src_text=None):
    if not isinstance(r, dict) or not _valid_cond(r.get("when")):
        return None
    th = r.get("then")
    if not isinstance(th, dict) or th.get("decision") not in DECISIONS or th.get("reason") not in REASONS:
        return None
    if not isinstance(r.get("stop"), bool):
        return None
    freeze = bool(th.get("freeze")) and th["decision"] == "DECLINE"
    then_out = {"decision": th["decision"], "reason": th["reason"], "freeze": freeze}
    stop_out = r["stop"]

    if isinstance(src_text, str):
        det = parser.extract_outcome(src_text)
        if det is not None:
            det_then, det_stop = det
            if det_then != then_out or det_stop != stop_out:
                log.warning("outcome repaired by §1.7 verifier: llm=%s/%s -> det=%s/%s",
                            then_out, stop_out, det_then, det_stop)
                then_out, stop_out = det_then, det_stop

    return {"when": _normalize_cond(r["when"]), "then": then_out, "stop": stop_out}


def _models():
    primary = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    chain = [
        primary,
        "gemini-flash-lite-latest",
        "gemini-3.5-flash",
        "gemini-3.6-flash",
        "gemini-flash-latest",
    ]
    seen = []
    for m in chain:
        if m and m not in seen:
            seen.append(m)
    live = [m for m in seen if m not in DEAD_MODELS]
    return live or seen


def _thinking_for(model: str):
    if model in NO_THINKING_MODELS:
        return None
    env_budget = os.environ.get("GEMINI_THINKING")
    if env_budget is not None:
        return {"thinkingBudget": int(env_budget)}
    return MODEL_THINKING.get(model)


async def _llm_once(texts, model, timeout):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None, False
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    user = "Translate these rules:\n" + "\n".join(
        f"[{i}] {json.dumps(t, ensure_ascii=False)}" for i, t in enumerate(texts)
    )
    gen_cfg = {"temperature": 0, "responseMimeType": "application/json"}
    tc = _thinking_for(model)
    if tc is not None:
        gen_cfg["thinkingConfig"] = tc
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen_cfg,
    }
    cl = _get_client()
    sem = _get_sem()
    t0 = time.monotonic()
    try:
        async with sem:
            r = await cl.post(url, json=body, headers={"x-goog-api-key": key}, timeout=timeout)
            if r.status_code == 400 and "thinkingConfig" in body["generationConfig"]:
                NO_THINKING_MODELS.add(model)
                body["generationConfig"].pop("thinkingConfig", None)
                rem = max(0.5, timeout - (time.monotonic() - t0))
                r = await cl.post(url, json=body, headers={"x-goog-api-key": key}, timeout=rem)
        dt = int((time.monotonic() - t0) * 1000)
        if r.status_code == 404 and key != "fake-key":
            DEAD_MODELS.add(model)
            log.warning("llm model=%s returned 404 (blacklisted) ms=%d", model, dt)
            return None, True
        if r.status_code != 200:
            log.warning("llm model=%s status=%s ms=%d body=%s", model, r.status_code, dt, r.text[:200])
            return None, r.status_code in (408, 429, 500, 502, 503, 504)
        payload = r.json()
        parts = ((payload.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        text_parts = [p["text"] for p in parts if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)]
        if not text_parts:
            text_parts = [p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if not text_parts:
            return None, True
        txt = text_parts[-1].strip()
        if txt.startswith("```"):
            txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.I)
        arr = json.loads(txt)
        if isinstance(arr, dict):
            arr = arr.get("rules") if isinstance(arr.get("rules"), list) else [arr]
        if not isinstance(arr, list):
            return None, True

        raw_idxs = [item.get("index") for item in arr if isinstance(item, dict)]
        shift = -1 if (len(arr) == len(texts) and raw_idxs == list(range(1, len(texts) + 1))) else 0
        positional = len(arr) == len(texts) and all(x is None for x in raw_idxs)

        out = {}
        for pos, item in enumerate(arr):
            if not isinstance(item, dict):
                continue
            i = pos if positional else item.get("index")
            if isinstance(i, int) and not isinstance(i, bool):
                i += shift
                if 0 <= i < len(texts):
                    cl_ = _clean(item, src_text=texts[i])
                    if cl_ is not None:
                        out[i] = cl_
        log.info("compile source=llm model=%s count=%d/%d ms=%d", model, len(out), len(texts), dt)
        return out, len(out) < len(texts)
    except Exception as e:
        dt = int((time.monotonic() - t0) * 1000)
        log.warning("llm model=%s failed ms=%d err=%r", model, dt, e)
        return None, True


async def _llm_chunk(texts, deadline):
    """Compile <=3 rules with fast hedged multi-model failover before deadline."""
    got = {}
    models = _models()
    next_m = 0
    inflight = {}  # asyncio.Task -> (model, list_of_missing_indices)
    hedge_delay = float(os.environ.get("GEMINI_HEDGE_SEC", "1.85"))

    def _spawn():
        nonlocal next_m
        if next_m >= len(models):
            return False
        missing = [i for i in range(len(texts)) if i not in got]
        if not missing:
            return False
        rem = deadline - time.monotonic()
        if rem < 0.45:
            return False
        model = models[next_m]
        next_m += 1
        has_more = next_m < len(models)
        attempt_timeout = min(rem, 4.2) if has_more else rem
        sub = [texts[i] for i in missing]
        t = asyncio.create_task(_llm_once(sub, model, attempt_timeout))
        inflight[t] = (model, missing)
        return True

    try:
        _spawn()
        while inflight:
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                break
            can_hedge = next_m < len(models) and len(inflight) < 2
            wait_t = min(hedge_delay, rem) if can_hedge else rem
            done, _ = await asyncio.wait(list(inflight.keys()), timeout=wait_t, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                _spawn()
                continue
            for task in done:
                _, idx_map = inflight.pop(task)
                try:
                    res, _ = task.result()
                except Exception:
                    res = None
                if res:
                    for j, orig_i in enumerate(idx_map):
                        if j in res and orig_i not in got:
                            got[orig_i] = res[j]
            if len(got) == len(texts):
                break
            if not inflight:
                _spawn()
    finally:
        for task in inflight:
            task.cancel()
        if inflight:
            await asyncio.gather(*inflight.keys(), return_exceptions=True)

    return got or None


async def _llm(texts, budget=6.0):
    """Compile a batch of texts within budget seconds using small parallel chunks + hedged models."""
    if not os.environ.get("GEMINI_API_KEY"):
        return None
    deadline = time.monotonic() + budget
    if len(texts) <= 3:
        return await _llm_chunk(texts, deadline)
    chunks = [texts[i:i + 3] for i in range(0, len(texts), 3)]
    results = await asyncio.gather(*[_llm_chunk(ch, deadline) for ch in chunks], return_exceptions=True)
    got = {}
    offset = 0
    for ch, res in zip(chunks, results):
        if isinstance(res, dict):
            for j, val in res.items():
                got[offset + j] = val
        offset += len(ch)
    return got or None


async def _run_batch(texts, futs, budget):
    try:
        got = await _llm(texts, budget=budget)
        new_disk = {}
        for i, t in enumerate(texts):
            res = got.get(i) if got else None
            if res is not None:
                CACHE[t] = res
                new_disk[t] = res
            if not futs[i].done():
                futs[i].set_result(res)
        if new_disk:
            _save_disk_cache(new_disk)
    except Exception:
        log.exception("compile batch failed")
        for f in futs:
            if not f.done():
                f.set_result(None)
    finally:
        for t in texts:
            INFLIGHT.pop(t, None)


async def compile_ruleset(rs):
    """rs: ruleset dict (validated shape). Returns live ruleset or None on failure."""
    enabled = [r for r in rs["rules"] if r["enabled"]]
    budget = float(os.environ.get("GEMINI_BUDGET", "6.5"))
    loop = asyncio.get_running_loop()

    to_fetch = []
    fetch_futs = []
    wait_futs = []
    seen_texts = set()

    for r in enabled:
        t = r["text"]
        if t in seen_texts:
            continue
        seen_texts.add(t)
        if t in CACHE:
            continue
        p = parser.parse_rule(t)
        if p is not None:
            CACHE[t] = p
            log.info("compile source=parser rule=%s", r["id"])
            continue
        if t in INFLIGHT:
            wait_futs.append(INFLIGHT[t])
            continue
        fut = loop.create_future()
        INFLIGHT[t] = fut
        to_fetch.append(t)
        fetch_futs.append(fut)
        wait_futs.append(fut)

    if to_fetch:
        asyncio.create_task(_run_batch(to_fetch, fetch_futs, budget))

    if wait_futs:
        try:
            await asyncio.wait_for(
                asyncio.gather(*[asyncio.shield(f) for f in wait_futs], return_exceptions=True),
                timeout=budget,
            )
        except asyncio.TimeoutError:
            log.warning("compile timed out after %.2fs for %d texts", budget, len(wait_futs))
            return None

    compiled = []
    for r in enabled:
        c = CACHE.get(r["text"])
        if c is None:
            return None
        compiled.append({"id": r["id"], "priority": r["priority"], **c})
    return build_ruleset(rs["default"], compiled)


async def warmup():
    if not os.environ.get("GEMINI_API_KEY"):
        return
    try:
        cl = _get_client()
        await cl.get("https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta", timeout=3.0)
    except Exception:
        pass


_load_disk_cache()
