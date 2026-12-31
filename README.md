# Agent CFO (V1.1) — Your AI's Financial Guardian 🛡️💸

> **"Your AI Can Spend. Agent CFO Makes Sure It Spends Wisely."**  
> Financial governance, deterministic budget guardrails, RBAC enforcement, Box policy/evidence sync, and tamper-evident auditing for AI agents on **Fly.io Sprites 2**.

---

## 🌐 Live Public Demo

- **Live URL (Fly.io Sprites 2 MicroVM):** https://agent-cfo-carma.sprites.app
- **Public Repository:** https://github.com/saleiyi/agent-cfo
- **Runtime Boundary:** Single Fly.io Sprites 2 MicroVM (`Linux 6.1.189-s2`) + `python -I` isolated subprocess for untrusted vendor/invoice parsing.
- **Real Payment Authority:** **`$0.00`** — Approvals reserve **demo/virtual budget only**; no real funds or payment credentials are held or settled.

---

## 🏗️ V1.1 Architecture & Honest Disclosure

```mermaid
flowchart TD
    A["Procurement Request / Box Invoice"] --> B["Agent CFO: Deterministic Schema Parser"]
    B --> C["Scout Agent: python -I Subprocess (Demo Catalog)"]
    C --> D["Analyst Agent: Decimal TCO + 8% Reserve"]
    D --> E["Auditor Agent: Policy Version + Sprites Gateway Probe"]
    E --> F["Treasury Agent: ACID BEGIN IMMEDIATE Guardrails"]
    F -->|Fail| G["BLOCKED / NEEDS_CLARIFICATION"]
    F -->|Pass| H["PENDING_APPROVAL Purchase Order"]
    H -->|Authorized Approver| I["APPROVED_RESERVED (Demo Pool Reserved)"]
    H -->|Reject| J["REJECTED ($0 Committed)"]
    I -->|Revoke Pre-Settlement| K["REVOKED (Budget Released)"]
    G --> L["Tamper-Evident SHA-256 Chain + Transactional Outbox"]
    H --> L
    I --> L
    J --> L
    K --> L
    L --> M["Box Cloud Sync + SHA-256 Readback Verification"]
```

### What Is Live vs. Demo Fixture (Transparent Engineering Disclosure)
- **Live Cloud Infrastructure:** Runs on a real Fly.io Sprite (`agent-cfo`) with a live **Fly.io Machines API Sprites Connector** (`http://sprite.internal/v1/gateway/...`) probed in real time (`HTTP 200`, latency, `x-sprites-request-id`, zero credentials stored on VM disk).
- **Box Sprites OAuth Connector:** Full production adapter implemented (`GET /api/integrations/box/status`, `POST /api/integrations/box/probe`, `POST /api/policies/import`, `POST /api/invoices/import`, transactional outbox upload + SHA-256 readback verification + `POST /api/archives/{id}/retry`), verified via automated mock-transport tests (`tests_v1_1.py`). When no Box OAuth account is authorized on the Fly.io organization, the UI explicitly displays **`LOCAL_DEMO`** (`BLOCKED_EXTERNAL_AUTH`) and never fakes cloud sync success.
- **Vendor Quotes & Parsing:** Uses deterministic `Decimal`/integer-cent financial math and a clearly labeled **`Demo Catalog`** fixture baseline for reproducible judge testing; unknown categories, missing/negative budgets, or unsupported currencies fail closed with `NEEDS_CLARIFICATION`.
- **Audit Chain:** Local SQLite WAL + SHA-256 hash chain (`GET /api/audit/verify`), honestly described as **tamper-evident** (detects post-hoc database edits).

---

## 🔒 V1.1 Security, RBAC & Concurrency Guarantees

1. **Server-Side RBAC & Workspace Isolation (`backend/app/auth.py`):**
   - Roles: `DEMO_VISITOR` (isolated `demo` workspace only), `REQUESTER`, `APPROVER`, `ADMIN`, `AUDITOR`, `SERVICE_AGENT`.
   - Non-demo workspaces return `401 UNAUTHENTICATED` without role headers; `REQUESTER`, `AUDITOR`, and `SERVICE_AGENT` receive `403 FORBIDDEN` on approval, Treasury limit, and policy write endpoints; cross-workspace task/PO IDs return `404`.
2. **ACID Concurrency & Idempotency (`backend/app/agents.py`):**
   - Approvals and revocations run inside `BEGIN IMMEDIATE` transactions with optimistic `revision` checks, `idempotency_key` deduplication, and approval-time re-verification of active Treasury caps.
   - Proven by automated concurrency test: `$40` pool + two simultaneous `$34.50` approvals → exactly one succeeds (`200`), one fails (`409`), leaving `$5.50`.
3. **Decimal Invoice Extractor (`backend/app/invoice_engine.py`):**
   - Parses line items, subtotal, tax, discount, credits, and Amount Due with `Decimal` arithmetic cross-checking; never silently defaults missing/conflicting totals to `$0.00`; distinguishes `CLAIMED` vs `UNKNOWN` for SOC2/VAT claims.
4. **CSV Formula Injection Protection:** Escapes leading `=`, `+`, `-`, `@` in exported financial ledgers.

---

## 🧪 Running the E01–E18 Automated Verification Suite

```bash
cd backend
pip install -r requirements.txt
python tests_v1_1.py
```

### Build & Run Locally
```bash
cd frontend && npm install && npm run build
cd ../backend && uvicorn app.main:app --host 0.0.0.0 --port 8080
```

### Deploy to Fly.io Sprites 2
```bash
fly sprites create -o personal agent-cfo --skip-console
bash deploy_sprite.sh
```
