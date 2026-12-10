# Night Watch — Real-Time Fraud Rule Engine

**Event:** Byte City AI Hackathon · RUET CSE Fest 2K27 (Mission 01 — Online Preliminary)  
**Live Deployment Base URL:** `https://night-watch-32i2.onrender.com`

Night Watch is a deterministic, high-throughput, real-time banking fraud rule engine exposing `GET /health` and `POST /decide`. It reconstructs out-of-order and lossy event streams per isolated `session_id`, compiles spoken-English risk-desk fraud rulesets on the fly, enforces strict ledger/hold/freeze invariants, and returns synchronous decisions within strict latency budgets.

---

## Architecture Overview

| Module | Responsibility |
| :--- | :--- |
| `app/main.py` | FastAPI HTTP layer (`GET /health`, `POST /decide`), strict RFC 8259 JSON parsing (`MALFORMED_JSON` on `NaN`/`Infinity`), startup TLS pool warmup, structured latency logging. |
| `app/validation.py` | Strict schema & domain validation across all 15 event types (`MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`), plus `sanitize_event()` to isolate downstream evaluation from unlisted extra fields (§7.2). |
| `app/engine.py` | Isolated per-`session_id` state machine: out-of-order sequencing buffer, single-gap multi-drop skipping (`gap_timeout_ms`), overlapped `RULES_UPDATE` compilation, raw-payload idempotency (`received_at`-agnostic replay vs `409 PAYLOAD_MISMATCH` / `409 STALE_SEQ`), 7-step money pipeline, hourly Dhaka (`UTC+06:00`) hold capacity, analyst verdicts, account freezes, and idle session eviction. |
| `app/features.py` | Exact implementations of all **8 built-in facts** and **45 historical features** (`[t - W, t]` inclusive windows, `+cur`/`-cur` semantics, type-aware `distinct`, integer floor percentages, Dhaka calendar days). |
| `app/rules.py` | Strict JSON type-checked rule evaluator (`true != 1`), Unicode NFC + case-folded `contains_any` (including Bangla), missing-fact propagation, `(priority, id)` code-point ordering, `stop` short-circuiting, `DECLINE > HOLD > APPROVE` severity resolution, and winning-decision `reason_codes` aggregation. |
| `app/parser.py` | Compositional deterministic compiler for §1.7 spoken-English rules (`<0.2ms` latency, zero network calls) with quoted-literal masking, domain-specific unit checks, 5+ level recursive-descent boolean grouping, and canonical §1.7 outcome verification (`extract_outcome`). |
| `app/compiler.py` | Hybrid rule compiler: checks persistent cache -> strict deterministic parser -> `INFLIGHT`-deduplicated, 3-rule chunked, hedged multi-model Gemini fallback (`gemini-3.5-flash-lite` / `gemini-flash-lite-latest` / `gemini-3.5-flash` / `gemini-3.6-flash`) with irregular §2 keyword normalization and outcome cross-checking. |

---

## AI Tools & Development Environment Disclosure

In accordance with the hackathon participant guidelines:
- **IDE & AI Coding Assistant:** Built, audited, and hardened using **Google Antigravity IDE**, leveraged for specification cross-checking, compositional §1.7 parser design, hedged LLM failover engineering, and adversarial test generation.
- **Runtime AI API:** Uses the **Google Gemini API** (`generativelanguage.googleapis.com/v1beta`) strictly as the fallback rule-text compiler for free-worded natural-language rulesets that fall outside the deterministic parser's grammar. All event ordering, feature computation, rule evaluation, and ledger operations are 100% deterministic Python.

---

## Quick Start & Usage Guide

### 1. Prerequisites
- **Python 3.11+**
- **[`uv`](https://docs.astral.sh/uv/)** (recommended) or `pip`
- A **Google Gemini API Key** (`GEMINI_API_KEY`)

### 2. Local Installation
```bash
git clone https://github.com/zarifta/night_watch.git
cd night_watch

# Copy environment template and set your GEMINI_API_KEY
cp .env.example .env
```
Edit `.env`:
```env
GEMINI_API_KEY=your_gemini_api_key_here
```

Install dependencies:
```bash
# Using uv
uv sync

# Or using pip
pip install "fastapi>=0.115" "uvicorn>=0.30" "httpx>=0.27" "python-dotenv>=1.0"
```

### 3. Run the Server Locally
> **Important:** Always run with `--workers 1` so all events of a `session_id` share the single in-memory `asyncio` event loop (atomic ledger mutations with zero lock contention).

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

### 4. API Endpoints & Manual Usage

#### `GET /health`
```bash
curl https://night-watch-32i2.onrender.com/health
```
Response (`200 OK`):
```json
{"status": "ok"}
```

#### `POST /decide`
Every event (`SESSION_START`, `LOGIN`, `SIM_SWAP`, `RULES_UPDATE`, `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`, `SALARY_CREDIT`, `REMITTANCE_IN`, `ANALYST_VERDICT`, `SESSION_END`, etc.) is sent to `POST /decide`:

```bash
curl -X POST https://night-watch-32i2.onrender.com/decide \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "DEMO-01",
    "seq": 1,
    "type": "SESSION_START",
    "ts": "2026-12-10T22:30:00+06:00",
    "received_at": "2026-12-10T22:30:00+06:00",
    "config": {
      "night_start": "2026-12-10T22:30:00+06:00",
      "night_end": "2026-12-11T04:00:00+06:00",
      "hold_capacity_per_hour": 5,
      "gap_timeout_ms": 1500,
      "accounts": [{"account_id": "A-113", "customer_id": "C-113", "balance": 80000}],
      "rules": {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
          {
            "id": "R-ATO-01",
            "priority": 10,
            "enabled": true,
            "text": "If the amount is at least 50000 Taka, hold it for the analysts as an account takeover, and keep checking the rest."
          }
        ]
      }
    }
  }'
```

---

## Running the Test & Verification Suites

```bash
# 1. Full 46-test unit, adversarial, concurrency, and differential fuzz suite
uv run pytest -v

# 2. Replay official practice Night 0 (P-03) including out-of-order delivery waves
uv run python tests/replay.py

# 3. Benchmark hybrid & live Gemini compiler across 10 diverse §1.7 fraud rules
uv run python tests/simulate_desk.py
```

---

## Cloud Deployment (Render — Native Python)

- **Runtime:** Python 3 (`PYTHON_VERSION=3.12.7`)
- **Build Command:**
  ```bash
  pip install "fastapi>=0.115" "uvicorn>=0.30" "httpx>=0.27" "python-dotenv>=1.0"
  ```
- **Start Command:**
  ```bash
  uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1
  ```
- **Environment Variables:**
  - `GEMINI_API_KEY`: Google Gemini API key
  - `PYTHON_VERSION`: `3.12.7`
