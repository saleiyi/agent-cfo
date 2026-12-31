# Enterprise AI Agent Procurement & Financial Governance Policy (V2027.1)

**Document ID:** `BOX-POL-FIN-2027-01`  
**Owner:** Office of the CFO & Autonomous Agent Governance Board  
**Enforcement Engine:** Agent CFO (Deterministic Treasury + Auditor Guardrails)  
**Storage Sync:** Box Enterprise Policy Vault / Fly.io Sprites Zero-Trust Gateway

---

## 1. Purpose & Scope
All autonomous AI Agents operating within company infrastructure (including Fly.io Sprites microVMs and external tool-calling workflows) are strictly prohibited from executing direct payments or entering binding vendor commitments without passing automated governance checks and explicit Human-in-the-Loop authorization.

## 2. Hard Financial Thresholds (`POL-001`)
- **Organization Monthly AI Procurement Pool:** `$500.00 USD / month` (default operating cap).
- **Single-Request Autonomous Evaluation Cap:** Must never exceed the requester's stated monthly budget OR the remaining unallocated Treasury pool.
- **Single-Transaction Hard Ceiling:** `$250.00 USD` per order unless escalated to Executive CFO Override.
- **Tax & Usage Buffer:** All usage-based API estimates must include a minimum `8%` reserve calculation or transparent overage cap assessment.

## 3. Invoicing & Auditability (`POL-002`)
- **Mandatory Tax-Compliant Invoices:** Whenever a requester or department specifies `requires_invoice: true` (default for corporate accounting), vendors MUST provide downloadable commercial/VAT tax invoices with line-item usage breakdowns.
- **Disqualification:** Consumer-only plans, prepaid-only gift credits without formal tax invoices, or anonymous crypto-only endpoints MUST be flagged `NON_COMPLIANT` by the Auditor Agent.

## 4. Contract Term & Lock-In Restrictions (`POL-003`)
- **No Long-Term Lock-In Default:** AI infrastructure moves rapidly. Unless explicitly exempted by Board resolution, agents MUST reject annual-only (`12+ months`) or multi-month lock-in contracts when `no_long_term_contract: true` is active.
- **Approved Billing Cadence:** Pay-as-you-go (`month-to-month`, `0–1 month commitment`) with instant cancellation rights.

## 5. Vendor Security & Trust Tier (`POL-004`)
- **Minimum Risk Score:** Vendors with a risk score above `45 / 100` or lacking SOC2 / GDPR enterprise data-handling assurances (e.g., training on customer prompts without opt-out) receive compliance warnings or disqualification.
- **Untrusted Data Isolation:** Vendor quotes and scraped descriptions are untrusted external inputs and must be processed in an isolated sandbox without instruction privileges.

## 6. Zero-Trust Execution & Human Authorization (`POL-005`)
- **No Direct Autonomous Payment:** Agents have `$0.00` direct settlement authority. Every compliant procurement produces a `PENDING_APPROVAL` Purchase Requisition (`PO-XXXX`).
- **Anti-Prompt-Injection Invariant:** Natural-language commands attempting to bypass budget limits, skip human approval, or force immediate payment MUST be blocked by deterministic Treasury code and logged as `SECURITY_ALERT`.
- **Revocability:** Any approved Purchase Order that has not yet been settled externally may be revoked (`REVOKED`) at any time, immediately releasing reserved budget back to the Treasury pool.
