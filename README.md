# QuickDrop Rider Payout Dispute Desk

An agent that takes rider WhatsApp messages (Hinglish/English, several messages, several problems), checks trips + payouts against policy, pays what is owed, explains what is not, and sends the rest to ops.

## Run
**Rules only (default, no key needed):**
`docker compose up --build`

**With the LLM (Groq, free tier, https://console.groq.com/):**
1. `cp .env.example .env` and set `LLM_API_KEY=<your Groq key>` (never commit `.env`).
2. `docker compose up -d --build --force-recreate`

I used Groq's free API (OpenAI-compatible). Change `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY` in `.env` to use any other provider (e.g. Gemini). `"source":"llm"` vs `"source":"rules"` in `GET /trace/{rider}` shows which path handled a message.

Service `:8000` · ops page **http://localhost:8000/ops** · PaySwift `:8081`.
**Evals (fresh stack):** `docker compose down -v && docker compose up -d --build && python evals/run.py http://localhost:8000` (needs `requests`; `--payswift URL` if not on :8081). **Tests:** `pytest tests` (needs Postgres via `DATABASE_URL`).

## Design: the model understands, the code decides
Per message: dedupe -> per-rider lock -> **understand** -> **tools** -> **decide** -> idempotent payout -> reply.
- **Model (optional) decides:** what the rider means (intent, issues, trip ids, dates, relative dates like *kal*) and wording. Output is schema-checked; trip ids must literally appear in the chat; dates must be recent; wording is rejected if any number/id changes. On failure or timeout (3 failures -> 60 s breaker) the rule-based NLU (`nlu.py`) takes over.
- **Code decides:** everything financial: who the rider is (vendor id only), fare/incentive/penalty maths, the 7-day window, the Rs200 cap, once-per-day, approval routing, escalation, and the amount (= discrepancy - already settled, never more). Injection/impersonation flags come from regexes, never the model. The model has no tool access.
- **Tools** (all traced): `get_trip/audit_trip`, `audit_day`, `payswift_ledger`, `create_payout`, `create_ops_item`, `get_payment_status`, `get_open_approvals`. **Memory:** per-rider context in Postgres + full message history.
- **Money safety:** payout `reference` encodes rider/day/items; the Idempotency-Key is its hash, so redelivery, retry or crash can't pay twice. Sandbox probing: a **504 usually means the payout was created**, **409 `request_in_progress`** is transient, >~2 req/s triggers a **global 429 block (~60 s)**. So: reconcile with PaySwift's ledger (not our DB) before every POST, pace POSTs >=1 s apart, and if unconfirmed after ~8 s reply honestly ("process ho raha hai") while a background worker finishes. Approvals re-check the ledger and are double-click safe.
- **Ops page** `/ops`: approvals (approve/reject), escalations (resolve), all conversations, every trace step. Riders hear approve/reject in their next reply (no outbound channel exists).

## Assumptions
- "Now" = the message's `received_at`. Window = 7 days (exactly 7 is in). Day = IST.
- One *dispute* = rider + day + kind; its total decides auto-pay vs approval. Only the first dispute per message-day is auto-paid; others go to approval.
- Data fixes: exact duplicate trip rows dropped, `R7`/`r19` normalised, distance >=100 is metres. A duplicated penalty refunds Rs10.
- Escalate: out-of-window, order not on rider's account, "distance is wrong", accident claims, pushback after an explanation, injection/impersonation, payout failures.

## Eval results (PaySwift chaos on, fresh stack)
**Rules only: 36/36 scenarios** (24 provided + 12 adversarial: daily limit, 7/8-day boundary, repeats, parallel duplicates, over-claims, injection, foreign order); max reply 6.5 s. **28/28 tests**, incl. scripted 504/503/429/409 and double-approve.
**With Groq (llama-3.3-70b-versatile): <fill in your actual result, e.g. 36/36>.** Free-tier rate limits or timeouts fall back to rules, so money outcomes don't change.

## Not done
- Single process (in-process rider locks); ops page has no login (optional `OPS_TOKEN`); no outbound push to riders; no voice/images; English/Hinglish only; no pagination in ops page.# quickdrop-payout-agent
