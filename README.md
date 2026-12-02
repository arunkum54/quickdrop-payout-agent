# 🛵 QuickDrop Rider Payout Dispute Desk

An agent that takes rider WhatsApp messages (Hinglish / English, several messages, several problems), checks trips and payouts against policy, **pays what is owed**, **explains what is not**, and **sends the rest to ops**.

![Docker](https://img.shields.io/badge/Docker-2496ED?style=flat&logo=docker&logoColor=white)
![Python](https://img.shields.io/badge/Python-3776AB?style=flat&logo=python&logoColor=white)
![Postgres](https://img.shields.io/badge/PostgreSQL-4169E1?style=flat&logo=postgresql&logoColor=white)
![LLM](https://img.shields.io/badge/LLM-optional-8A2BE2?style=flat)

---

## Table of Contents

- [Quick Start](#-quick-start)
- [Services & URLs](#-services--urls)
- [Design: the model understands, the code decides](#-design-the-model-understands-the-code-decides)
- [Money Safety](#-money-safety)
- [Ops Page](#-ops-page)
- [Assumptions](#-assumptions)
- [Evals & Tests](#-evals--tests)
- [Known Limitations](#-known-limitations)

---

## 🚀 Quick Start

**Prerequisites:** Docker with Docker Compose. Python 3 is only needed to run evals and tests.

### Option 1: Rules only (default, no API key needed)

```bash
docker compose up --build
```

### Option 2: With the LLM

I used [Groq](https://console.groq.com/)'s free tier (OpenAI-compatible).

1. Copy the example env file and add your key. **Never commit `.env`.**

   ```bash
   cp .env.example .env
   # then set LLM_API_KEY=<your Groq key>
   ```

2. Rebuild the stack:

   ```bash
   docker compose up -d --build --force-recreate
   ```

To use another provider (e.g. Gemini), change `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY` in `.env`.

To see which path handled a message, call `GET /trace/{rider}` and check `"source"`: `"llm"` or `"rules"`.

---

## 🌐 Services & URLs

| Service | URL |
|---|---|
| Dispute Desk API | http://localhost:8000 |
| Ops page | http://localhost:8000/ops |
| PaySwift (payment sandbox) | http://localhost:8081 |

---

## 🧠 Design: the model understands, the code decides

Every message goes through this pipeline:

```mermaid
flowchart LR
    A[Dedupe] --> B[Per-rider lock] --> C[Understand] --> D[Tools] --> E[Decide] --> F[Idempotent payout] --> G[Reply]
```

### What the model does (optional)

- Works out what the rider means: intent, issues, trip ids, dates (including relative ones like *kal*), and the wording of the reply.
- Its output is **schema-checked**:
  - trip ids must literally appear in the chat
  - dates must be recent
  - wording is rejected if any number or id changes
- On failure or timeout (3 failures trips a 60 s circuit breaker), the **rule-based NLU** (`nlu.py`) takes over.
- The model has **no tool access**.

### What the code does

Code decides **everything financial**:

- who the rider is (vendor id only)
- fare, incentive and penalty maths
- the 7-day window, the Rs 200 cap and the once-per-day rule
- approval routing and escalation
- the payout amount: `discrepancy − already settled`, never more

Injection and impersonation flags come from regexes, never from the model.

### Tools (all traced)

| Tool | Purpose |
|---|---|
| `get_trip` / `audit_trip` | Look up and check a single trip |
| `audit_day` | Check a rider's whole day |
| `payswift_ledger` | Read the payment ledger |
| `create_payout` | Create an idempotent payout |
| `create_ops_item` | Escalate to ops |
| `get_payment_status` | Check payout status |
| `get_open_approvals` | List pending approvals |

**Memory:** per-rider context in Postgres plus the full message history.

---

## 🔒 Money Safety

The payout `reference` encodes rider, day and items. The Idempotency-Key is its hash, so redelivery, retry or a crash cannot pay twice.

What sandbox probing showed, and how the agent handles it:

| PaySwift behaviour | Handling |
|---|---|
| `504`: payout usually **was** created | Reconcile with PaySwift's ledger (not our DB) before every POST |
| `409 request_in_progress`: transient | Retry |
| More than ~2 req/s triggers a global `429` block (~60 s) | Pace POSTs at least 1 s apart |
| Still unconfirmed after ~8 s | Reply honestly ("process ho raha hai"); a background worker finishes the payout |

Approvals re-check the ledger and are safe against double-clicks.

---

## 🖥️ Ops Page

`/ops` shows:

- approvals (approve / reject)
- escalations (resolve)
- all conversations
- every trace step

Riders hear approve / reject in their **next reply**, because there is no outbound channel.

---

## 📋 Assumptions

- "Now" is the message's `received_at`. The window is 7 days (exactly 7 days is in). A day is IST.
- One dispute is rider + day + kind, and its total decides auto-pay vs approval. Only the first dispute per message-day is auto-paid; others go to approval.
- Data fixes: exact duplicate trip rows are dropped, `R7` / `r19` are normalised, and a distance of 100 or more is treated as metres. A duplicated penalty refunds Rs 10.
- **Escalate to ops** on: out-of-window claims, an order not on the rider's account, "distance is wrong", accident claims, pushback after an explanation, injection or impersonation, and payout failures.

---

## ✅ Evals & Tests

### Evals (fresh stack, PaySwift chaos on)

```bash
pip install requests
docker compose down -v        # ⚠️ deletes the database volume
docker compose up -d --build
python evals/run.py http://localhost:8000
# add --payswift URL if PaySwift is not on :8081
```

### Tests

Tests need Postgres, set through `DATABASE_URL`:

```bash
export DATABASE_URL=postgresql://user:password@localhost:5432/dbname
pytest tests
```

### Results

| Mode | Scenarios | Notes |
|---|---|---|
| Rules only | **36/36** (24 provided + 12 adversarial) | Max reply 6.5 s |
| Groq (`llama-3.3-70b-versatile`) | ⚠️ **TODO: add your actual result** | Rate limits or timeouts fall back to rules, so money outcomes don't change |

The 12 adversarial scenarios cover the daily limit, the 7/8-day boundary, repeats, parallel duplicates, over-claims, injection and a foreign order.

**Tests:** 28/28 pass, including scripted 504 / 503 / 429 / 409 responses and double-approve.

---

## 🚧 Known Limitations

- Single process (rider locks are in-process)
- Ops page has no login (optional `OPS_TOKEN`)
- No outbound push to riders
- No voice or image messages
- English / Hinglish only
- No pagination on the ops page
