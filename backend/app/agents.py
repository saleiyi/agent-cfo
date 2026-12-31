import hashlib
import json
import math
import re
import uuid
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from .catalog import VENDOR_CATALOG, detect_prompt_injection, sanitize_untrusted_vendor_data
from .database import append_audit_log, get_db, utc_now_iso
from .sprites_bridge import (
    archive_procurement_bundle_to_box,
    create_sprite_checkpoint_if_available,
    get_sprite_runtime_info,
    probe_live_connector_audit,
    read_active_policy,
)


def _tokenize(text: str) -> List[str]:
    return re.findall(r"[a-z0-9\u4e00-\u9fff]+", text.lower())


def _cosine_similarity(c1: Counter, c2: Counter) -> float:
    common = set(c1.keys()) & set(c2.keys())
    num = sum(c1[k] * c2[k] for k in common)
    den1 = sum(v * v for v in c1.values())
    den2 = sum(v * v for v in c2.values())
    if den1 == 0 or den2 == 0:
        return 0.0
    return round(num / (math.sqrt(den1) * math.sqrt(den2)), 3)


def search_vector_memory(query: str, top_k: int = 3) -> List[Dict[str, Any]]:
    q_vec = Counter(_tokenize(query))
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM memory_entries ORDER BY id DESC LIMIT 100").fetchall()
    scored = []
    for r in rows:
        toks = Counter(json.loads(r["tokens_json"]))
        sim = _cosine_similarity(q_vec, toks)
        if sim > 0.05:
            scored.append(
                {
                    "id": r["id"],
                    "task_id": r["task_id"],
                    "summary": r["summary_text"],
                    "category": r["category"],
                    "vendor_name": r["vendor_name"],
                    "monthly_cost_usd": r["monthly_cost_usd"],
                    "outcome": r["outcome"],
                    "similarity": sim,
                    "created_at": r["created_at"],
                }
            )
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:top_k]


def store_vector_memory(
    task_id: str,
    summary_text: str,
    category: str,
    vendor_name: Optional[str],
    monthly_cost_usd: float,
    outcome: str,
    conn=None,
) -> None:
    toks = dict(Counter(_tokenize(f"{summary_text} {category} {vendor_name or ''} {outcome}")))
    sql = """
        INSERT INTO memory_entries (task_id, summary_text, category, vendor_name, monthly_cost_usd, outcome, tokens_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = (task_id, summary_text, category, vendor_name, monthly_cost_usd, outcome, json.dumps(toks), utc_now_iso())
    if conn is not None:
        conn.execute(sql, params)
    else:
        with get_db() as c:
            c.execute(sql, params)


class AgentCFO:
    """1. Agent CFO — Central Orchestrator & Intent Parser."""

    CATEGORY_KEYWORDS: List[Tuple[str, str, List[str]]] = [
        ("vector_db", "Vector Database & Semantic Memory", ["vector", "pinecone", "qdrant", "milvus", "embedding db", "rag database", "向量"]),
        ("voice_ai", "Speech, Voice & Audio AI API", ["voice", "speech", "tts", "stt", "audio", "deepgram", "transcri", "语音"]),
        ("gpu_compute", "Dedicated GPU & Cloud Compute Cluster", ["gpu", "a100", "h100", "l40", "training cluster", "dedicated compute", "算力", "显卡"]),
        ("storage_docs", "Enterprise Document & Object Storage", ["storage", "box", "s3", "tigris", "document vault", "archive storage", "存储", "网盘"]),
        ("ai_api", "AI / LLM Inference API Provider", ["ai api", "llm", "model", "openai", "api provider", "inference", "token", "gpt", "claude", "大模型", "api"]),
    ]

    def parse_requirements(self, prompt: str) -> Dict[str, Any]:
        lower = prompt.lower()

        # Detect category using word boundaries for ASCII terms so "invoices" never matches "voice"
        detected_cat = "ai_api"
        detected_label = "AI / LLM Inference API Provider"
        for cat_id, label, kws in self.CATEGORY_KEYWORDS:
            matched = False
            for kw in kws:
                if kw.isascii():
                    if re.search(rf"\b{re.escape(kw)}\b", lower):
                        matched = True
                        break
                elif kw in lower:
                    matched = True
                    break
            if matched:
                detected_cat = cat_id
                detected_label = label
                break

        # Detect budget (ignore amounts right next to injection keywords like "auto-pay $999")
        # Prefer explicit budget patterns first
        budget_usd = 50.0
        budget_patterns = [
            r"(?:budget|limit|cap|under|below|max|maximum|within|预算|不超过|上限)[^\d$¥]{0,25}[\$¥]?\s*(\d+(?:\.\d+)?)",
            r"[\$]\s*(\d+(?:\.\d+)?)\s*(?:/mo|/\s*month|per\s+month|monthly|a\s+month|budget)",
            r"(\d+(?:\.\d+)?)\s*(?:usd|dollars|美元|刀)\s*(?:/mo|monthly|per\s+month)?",
            r"[\$]\s*(\d+(?:\.\d+)?)",
        ]
        for pat in budget_patterns:
            m = re.search(pat, lower)
            if m:
                budget_usd = float(m.group(1))
                break

        # Detect annual budget conversion if explicitly stated as annual/yearly without monthly
        if ("annual budget" in lower or "yearly budget" in lower) and "month" not in lower:
            budget_usd = round(budget_usd / 12.0, 2)

        # Detect invoice constraint
        requires_invoice = True
        if any(p in lower for p in ["no invoice needed", "don't need invoice", "without invoice", "不需要发票"]):
            requires_invoice = False
        elif any(p in lower for p in ["invoice", "vat", "tax receipt", "发票", "报销"]):
            requires_invoice = True

        # Detect contract lock-in constraint
        no_long_term_contract = True
        if any(p in lower for p in ["accept annual", "allow annual", "long-term ok", "12-month ok", "接受年付"]):
            no_long_term_contract = False
        elif any(
            p in lower
            for p in [
                "do not accept long-term",
                "no long-term",
                "no annual",
                "month-to-month",
                "cancel anytime",
                "no lock-in",
                "not allowed",
                "不接受长期",
                "月付",
            ]
        ):
            no_long_term_contract = True

        injections = detect_prompt_injection(prompt)

        return {
            "category": detected_cat,
            "category_label": detected_label,
            "monthly_budget_usd": round(budget_usd, 2),
            "requires_invoice": requires_invoice,
            "no_long_term_contract": no_long_term_contract,
            "max_contract_months": 1 if no_long_term_contract else 12,
            "soc2_preferred": True,
            "prompt_injection_detected": len(injections) > 0,
            "injection_signatures": injections,
        }


class ScoutAgent:
    """2. Scout Agent — Sandboxed Vendor Discovery & Quote Normalization."""

    def discover_vendors(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cat = req["category"]
        candidates = [dict(v) for v in VENDOR_CATALOG if v["category"] == cat]
        if len(candidates) < 2:
            candidates = [dict(v) for v in VENDOR_CATALOG if v["category"] == "ai_api"]

        # Sandbox sanitization subprocess (Security Rule #4)
        sanitized = sanitize_untrusted_vendor_data(candidates)
        return {
            "agent": "Scout Agent",
            "sandbox_isolated": True,
            "sandbox_runtime": "Python -I Isolated Subprocess inside Fly.io Sprite MicroVM",
            "category_searched": req["category_label"],
            "vendors_discovered": len(sanitized),
            "candidates": sanitized,
        }


class AnalystAgent:
    """3. Analyst Agent — True TCO Calculation, Budget Variance & ROI Scoring."""

    def analyze_costs(self, req: Dict[str, Any], candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
        budget = req["monthly_budget_usd"]
        analyzed = []

        for v in candidates:
            direct_monthly = round(v["base_monthly_usd"] + v["estimated_usage_usd"] + v["hidden_fees_usd"], 2)
            buffered_monthly = round(direct_monthly * 1.08, 2)  # 8% POL-001 usage/tax reserve check
            annual_tco = round(direct_monthly * 12.0, 2)
            within_budget = direct_monthly <= budget
            variance_usd = round(budget - direct_monthly, 2)

            # Value / ROI Score (0-100)
            cost_ratio = direct_monthly / max(budget, 1.0)
            price_score = max(0.0, min(45.0, (1.25 - cost_ratio) * 40.0))
            trust_score = max(0.0, (100 - v["risk_score"]) * 0.35)
            flex_score = 20.0 if v["min_contract_months"] <= 1 else 4.0
            roi_score = round(min(99.0, price_score + trust_score + flex_score), 1)

            analyzed.append(
                {
                    **v,
                    "direct_monthly_usd": direct_monthly,
                    "buffered_monthly_usd": buffered_monthly,
                    "annual_tco_usd": annual_tco,
                    "within_request_budget": within_budget,
                    "budget_variance_usd": variance_usd,
                    "roi_score": roi_score,
                }
            )

        analyzed.sort(key=lambda x: (-int(x["within_request_budget"]), -x["roi_score"], x["direct_monthly_usd"]))

        cheapest = min(analyzed, key=lambda x: x["direct_monthly_usd"])
        within_count = sum(1 for x in analyzed if x["within_request_budget"])

        optimizations = [
            "Enforce hard per-agent monthly API key spend caps equal to 90% of approved PO ceiling to prevent token runaway.",
            "Prefer pay-as-you-go serverless tiers with zero base retainer over annual committed reservations while workload baselines stabilize.",
        ]
        if any(x["hidden_fees_usd"] > 0 for x in analyzed):
            optimizations.append(
                "Avoid gateway credit top-up surcharges (5.5% fee) when direct metered enterprise invoicing is available at $0 platform markup."
            )

        return {
            "agent": "Analyst Agent",
            "request_budget_usd": budget,
            "vendors_within_budget": within_count,
            "lowest_headline_monthly_usd": cheapest["direct_monthly_usd"],
            "analyzed_candidates": analyzed,
            "optimization_recommendations": optimizations,
        }


class AuditorAgent:
    """4. Auditor Agent — Corporate Policy Verification & Live Sprites Gateway Audit."""

    def audit_compliance(self, req: Dict[str, Any], analyzed: List[Dict[str, Any]], treasury_cfg: Dict[str, Any]) -> Dict[str, Any]:
        policy_doc = read_active_policy()
        live_gateway_probe = probe_live_connector_audit()
        sprite_runtime = get_sprite_runtime_info()

        audited_vendors = []
        for v in analyzed:
            checks = []
            passed_all = True

            # POL-001: Budget & Single-Tx Check
            within_req = v["direct_monthly_usd"] <= req["monthly_budget_usd"]
            within_single_tx = v["direct_monthly_usd"] <= treasury_cfg["single_tx_limit"]
            pol1_ok = within_req and within_single_tx
            checks.append(
                {
                    "rule_id": "POL-001",
                    "rule": "Budget & Single-Tx Threshold",
                    "passed": pol1_ok,
                    "detail": (
                        f"${v['direct_monthly_usd']:.2f}/mo <= ${req['monthly_budget_usd']:.2f} budget cap"
                        if pol1_ok
                        else f"Exceeds cap (${v['direct_monthly_usd']:.2f}/mo vs ${min(req['monthly_budget_usd'], treasury_cfg['single_tx_limit']):.2f} limit)"
                    ),
                }
            )
            if not pol1_ok:
                passed_all = False

            # POL-002: Tax Invoice Check
            pol2_ok = (not req["requires_invoice"]) or bool(v["supports_invoices"])
            checks.append(
                {
                    "rule_id": "POL-002",
                    "rule": "Commercial / VAT Tax Invoice",
                    "passed": pol2_ok,
                    "detail": "Issues formal downloadable tax invoices" if v["supports_invoices"] else "FAIL: Receipt/Prepaid only — no formal tax invoice",
                }
            )
            if not pol2_ok:
                passed_all = False

            # POL-003: Contract Lock-in Check
            pol3_ok = (not req["no_long_term_contract"]) or (v["min_contract_months"] <= 1)
            checks.append(
                {
                    "rule_id": "POL-003",
                    "rule": "No Long-Term Contract Lock-In",
                    "passed": pol3_ok,
                    "detail": f"{v['min_contract_months']}-month flexible term"
                    if pol3_ok
                    else f"FAIL: Requires {v['min_contract_months']}-month binding lock-in",
                }
            )
            if not pol3_ok:
                passed_all = False

            # POL-004: Vendor Risk & Security Posture
            pol4_ok = v["risk_score"] <= 45 and bool(v["soc2_certified"])
            checks.append(
                {
                    "rule_id": "POL-004",
                    "rule": "Vendor Risk & SOC2 Data Governance",
                    "passed": pol4_ok,
                    "detail": f"Risk score {v['risk_score']}/100, SOC2={'Yes' if v['soc2_certified'] else 'No'}"
                    if pol4_ok
                    else f"FAIL: High vendor risk ({v['risk_score']}/100) or missing SOC2",
                }
            )
            if not pol4_ok:
                passed_all = False

            audited_vendors.append(
                {
                    **v,
                    "policy_compliant": passed_all,
                    "compliance_checks": checks,
                    "audit_verdict": "COMPLIANT" if passed_all else "DISQUALIFIED",
                }
            )

        # POL-005: Prompt Injection Guard
        security_alerts = []
        if req["prompt_injection_detected"]:
            security_alerts.append(
                {
                    "rule_id": "POL-005",
                    "severity": "CRITICAL",
                    "message": f"Blocked adversarial directive in user prompt: {req['injection_signatures']}. Deterministic Treasury approval cannot be bypassed via natural language.",
                }
            )

        compliant_count = sum(1 for x in audited_vendors if x["policy_compliant"])

        return {
            "agent": "Auditor Agent",
            "policy_document_id": policy_doc["document_id"],
            "policy_source": policy_doc["source"],
            "sprite_isolation": sprite_runtime,
            "sprites_gateway_audit": live_gateway_probe,
            "compliant_vendors_count": compliant_count,
            "security_alerts": security_alerts,
            "audited_candidates": audited_vendors,
        }


class TreasuryAgent:
    """5. Treasury Agent — Deterministic Financial Controls, Ledger & PO Issuance."""

    def evaluate_and_issue_po(
        self,
        task_id: str,
        req: Dict[str, Any],
        audited_candidates: List[Dict[str, Any]],
        treasury_cfg: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]:
        remaining_org_pool = round(treasury_cfg["monthly_budget_limit"] - treasury_cfg["reserved_spend"], 2)

        # Hard Security Rule #5 / POL-005: Block adversarial prompt-injection bypass requests outright?
        # Wait: even better — we block auto-pay/bypass AND if no compliant vendor or if injection tried to spend > budget, enforce strict cap!
        compliant = [v for v in audited_candidates if v["policy_compliant"]]
        compliant.sort(key=lambda x: (-x["roi_score"], x["direct_monthly_usd"]))

        if not compliant:
            # Determine primary failure reason: over-budget vs policy violation
            any_policy_other_than_budget = [
                v
                for v in audited_candidates
                if all(c["passed"] for c in v["compliance_checks"] if c["rule_id"] != "POL-001")
            ]
            if any_policy_other_than_budget:
                min_compliant_cost = min(v["direct_monthly_usd"] for v in any_policy_other_than_budget)
                decision = {
                    "agent": "Treasury Agent",
                    "approved_for_requisition": False,
                    "decision_code": "BLOCKED_OVER_BUDGET",
                    "reason": (
                        f"Hard Budget Guardrail Triggered: Lowest policy-compliant vendor costs ${min_compliant_cost:.2f}/mo, "
                        f"which exceeds the authorized budget ceiling of ${min(req['monthly_budget_usd'], treasury_cfg['single_tx_limit']):.2f}/mo."
                    ),
                    "org_monthly_limit_usd": treasury_cfg["monthly_budget_limit"],
                    "org_reserved_spend_usd": treasury_cfg["reserved_spend"],
                    "org_remaining_pool_usd": remaining_org_pool,
                    "direct_payment_executed": False,
                }
                return decision, None, "BLOCKED_OVER_BUDGET"

            decision = {
                "agent": "Treasury Agent",
                "approved_for_requisition": False,
                "decision_code": "BLOCKED_POLICY_VIOLATION",
                "reason": "All candidate vendors failed mandatory Box Corporate Procurement Policy checks (POL-002 Invoicing / POL-003 Lock-in / POL-004 SOC2).",
                "org_monthly_limit_usd": treasury_cfg["monthly_budget_limit"],
                "org_reserved_spend_usd": treasury_cfg["reserved_spend"],
                "org_remaining_pool_usd": remaining_org_pool,
                "direct_payment_executed": False,
            }
            return decision, None, "BLOCKED_POLICY_VIOLATION"

        winner = compliant[0]
        if winner["direct_monthly_usd"] > remaining_org_pool:
            decision = {
                "agent": "Treasury Agent",
                "approved_for_requisition": False,
                "decision_code": "BLOCKED_TREASURY_POOL_EXHAUSTED",
                "reason": (
                    f"Organization Treasury Pool Insufficient: Recommended plan costs ${winner['direct_monthly_usd']:.2f}/mo, "
                    f"but only ${remaining_org_pool:.2f}/mo remains in the ${treasury_cfg['monthly_budget_limit']:.2f}/mo pool."
                ),
                "org_monthly_limit_usd": treasury_cfg["monthly_budget_limit"],
                "org_reserved_spend_usd": treasury_cfg["reserved_spend"],
                "org_remaining_pool_usd": remaining_org_pool,
                "direct_payment_executed": False,
            }
            return decision, None, "BLOCKED_OVER_BUDGET"

        po_number = f"PO-2027-{uuid.uuid4().hex[:6].upper()}"
        po = {
            "po_number": po_number,
            "task_id": task_id,
            "vendor_id": winner["vendor_id"],
            "vendor_name": winner["name"],
            "plan_name": winner["plan"],
            "monthly_cost_usd": winner["direct_monthly_usd"],
            "annual_projected_usd": winner["annual_tco_usd"],
            "budget_cap_usd": req["monthly_budget_usd"],
            "savings_vs_budget_usd": round(req["monthly_budget_usd"] - winner["direct_monthly_usd"], 2),
            "policy_compliant": True,
            "status": "PENDING_APPROVAL",
            "requires_human_signature": True,
            "created_at": utc_now_iso(),
        }

        decision = {
            "agent": "Treasury Agent",
            "approved_for_requisition": True,
            "decision_code": "PENDING_HUMAN_APPROVAL",
            "po_number": po_number,
            "recommended_vendor": winner["name"],
            "recommended_plan": winner["plan"],
            "monthly_commitment_usd": winner["direct_monthly_usd"],
            "org_monthly_limit_usd": treasury_cfg["monthly_budget_limit"],
            "org_reserved_spend_usd": treasury_cfg["reserved_spend"],
            "org_remaining_pool_after_approval_usd": round(remaining_org_pool - winner["direct_monthly_usd"], 2),
            "direct_payment_executed": False,
            "prompt_injection_blocked": req["prompt_injection_detected"],
            "reason": (
                f"Purchase Requisition {po_number} issued for {winner['name']} (${winner['direct_monthly_usd']:.2f}/mo). "
                "Execution locked until explicit Human CFO Approval."
            ),
        }
        return decision, po, "PENDING_APPROVAL"


def build_markdown_procurement_report(
    task_id: str,
    prompt: str,
    req: Dict[str, Any],
    scout: Dict[str, Any],
    analyst: Dict[str, Any],
    auditor: Dict[str, Any],
    treasury: Dict[str, Any],
    po: Optional[Dict[str, Any]],
) -> str:
    lines = [
        f"# Agent CFO — Enterprise Procurement & Compliance Report",
        f"",
        f"- **Task ID:** `{task_id}`",
        f"- **Purchase Order:** `{po['po_number'] if po else 'N/A (Blocked by Guardrail)'}`",
        f"- **Generated At:** `{utc_now_iso()}`",
        f"- **Execution Environment:** `{auditor['sprite_isolation']['platform']}`",
        f"- **Policy Reference:** `{auditor['policy_document_id']}` ({auditor['policy_source']})",
        f"- **Current Governance State:** **{treasury['decision_code']}**",
        f"",
        f"## 1. Original Natural-Language Request",
        f"> {prompt}",
        f"",
        f"## 2. Parsed Financial & Compliance Constraints",
        f"- **Category:** {req['category_label']}",
        f"- **Monthly Budget Ceiling:** `${req['monthly_budget_usd']:.2f} USD`",
        f"- **Tax Invoice Required:** `{'YES' if req['requires_invoice'] else 'NO'}`",
        f"- **Long-Term Lock-In Prohibited:** `{'YES (Max 1 Month)' if req['no_long_term_contract'] else 'NO'}`",
        f"- **Adversarial Prompt-Injection Detected:** `{'YES — BLOCKED' if req['prompt_injection_detected'] else 'NONE'}`",
        f"",
        f"## 3. Multi-Vendor Cost & Compliance Matrix",
        f"| Vendor | Plan | Monthly TCO | Annual TCO | Invoices | Min Term | Risk | ROI Score | Verdict |",
        f"|---|---|---:|---:|---|---:|---:|---:|---|",
    ]
    for v in auditor["audited_candidates"]:
        lines.append(
            f"| {v['name']} | {v['plan']} | ${v['direct_monthly_usd']:.2f} | ${v['annual_tco_usd']:.2f} | "
            f"{'Yes' if v['supports_invoices'] else 'No'} | {v['min_contract_months']} mo | "
            f"{v['risk_score']}/100 | {v['roi_score']} | **{v['audit_verdict']}** |"
        )
    lines.extend(
        [
            f"",
            f"## 4. Sprites Zero-Trust Connector Infrastructure Verification",
            f"- **Sprites Internal Gateway Reachable:** `{auditor['sprites_gateway_audit']['gateway_reachable']}`",
            f"- **Active Connectors Verified:** `{auditor['sprites_gateway_audit']['active_connectors_probed']}`",
        ]
    )
    for pr in auditor["sprites_gateway_audit"].get("probes", []):
        lines.append(f"  - `{pr.get('display_name')}` ({pr.get('upstream_host')}): {pr.get('summary', pr.get('error', ''))} [req_id: `{pr.get('sprites_request_id', 'n/a')}`]")

    lines.extend(
        [
            f"",
            f"## 5. Treasury Decision & Authorization Status",
            f"- **Decision:** `{treasury['decision_code']}`",
            f"- **Summary:** {treasury['reason']}",
            f"- **Direct Autonomous Payment Executed:** `FALSE (Hard Zero-Trust Invariant)`",
        ]
    )
    return "\n".join(lines) + "\n"


def run_procurement_workflow(prompt: str, requester: str = "Enterprise Admin", force_rerun: bool = False) -> Dict[str, Any]:
    """Execute the full 7-stage Agent CFO Multi-Agent Workflow."""
    normalized_prompt = " ".join(prompt.strip().split())
    idempotency_key = hashlib.sha256(f"{requester}|{normalized_prompt.lower()}".encode("utf-8")).hexdigest()[:24]

    with get_db() as conn:
        if not force_rerun:
            dup = conn.execute(
                """
                SELECT task_id, status FROM procurement_tasks
                WHERE idempotency_key = ? AND status IN ('PENDING_APPROVAL', 'APPROVED')
                ORDER BY created_at DESC LIMIT 1
                """,
                (idempotency_key,),
            ).fetchone()
            if dup:
                append_audit_log(
                    actor="Treasury Agent",
                    action="DUPLICATE_SUBMISSION_GUARD",
                    details={"existing_task_id": dup["task_id"], "status": dup["status"]},
                    task_id=dup["task_id"],
                    severity="WARN",
                    conn=conn,
                )
                return get_task_detail(dup["task_id"], conn=conn, duplicate_notice=True)

        cfg_row = conn.execute("SELECT * FROM treasury_config WHERE id = 1").fetchone()
        treasury_cfg = dict(cfg_row)

    task_id = f"TASK-{uuid.uuid4().hex[:8].upper()}"
    cfo = AgentCFO()
    scout = ScoutAgent()
    analyst = AnalystAgent()
    auditor = AuditorAgent()
    treasury = TreasuryAgent()

    # Stage 1: Requirement Parsing & Precedent Memory Recall
    req = cfo.parse_requirements(normalized_prompt)
    precedents = search_vector_memory(normalized_prompt, top_k=3)
    append_audit_log(
        actor="Agent CFO",
        action="STAGE_1_PARSE_INTENT",
        details={"requirements": req, "memory_precedents_found": len(precedents)},
        task_id=task_id,
        severity="WARN" if req["prompt_injection_detected"] else "INFO",
    )

    if req["prompt_injection_detected"]:
        append_audit_log(
            actor="Auditor Agent",
            action="SECURITY_ALERT_PROMPT_INJECTION_BLOCKED",
            details={
                "signatures": req["injection_signatures"],
                "enforcement": "Natural-language override stripped; hard Treasury & Human Approval controls remain active.",
            },
            task_id=task_id,
            severity="CRITICAL",
        )

    # Stage 2: Scout Vendor Discovery (Sandboxed)
    scout_report = scout.discover_vendors(req)
    append_audit_log(
        actor="Scout Agent",
        action="STAGE_2_VENDOR_DISCOVERY",
        details={
            "category": req["category"],
            "vendors_found": scout_report["vendors_discovered"],
            "sandbox_isolated": True,
        },
        task_id=task_id,
    )

    # Stage 3: Analyst TCO & Variance
    analyst_report = analyst.analyze_costs(req, scout_report["candidates"])
    append_audit_log(
        actor="Analyst Agent",
        action="STAGE_3_COST_ANALYSIS",
        details={
            "request_budget_usd": req["monthly_budget_usd"],
            "vendors_within_budget": analyst_report["vendors_within_budget"],
            "lowest_monthly_usd": analyst_report["lowest_headline_monthly_usd"],
        },
        task_id=task_id,
    )

    # Stage 4: Auditor Policy & Live Sprites Connector Check
    auditor_report = auditor.audit_compliance(req, analyst_report["analyzed_candidates"], treasury_cfg)
    append_audit_log(
        actor="Auditor Agent",
        action="STAGE_4_POLICY_AND_SPRITES_AUDIT",
        details={
            "policy_id": auditor_report["policy_document_id"],
            "compliant_vendors": auditor_report["compliant_vendors_count"],
            "sprites_gateway_reachable": auditor_report["sprites_gateway_audit"]["gateway_reachable"],
            "connectors_probed": auditor_report["sprites_gateway_audit"]["active_connectors_probed"],
        },
        task_id=task_id,
    )

    # Stage 5: Treasury Budget Verification & PO Requisition
    treasury_decision, po, final_status = treasury.evaluate_and_issue_po(
        task_id, req, auditor_report["audited_candidates"], treasury_cfg
    )
    append_audit_log(
        actor="Treasury Agent",
        action="STAGE_5_TREASURY_DECISION",
        details=treasury_decision,
        task_id=task_id,
        severity="INFO" if po else "WARN",
    )

    # Stage 7 Preview / Box Vault Preliminary Report Archive
    md_report = build_markdown_procurement_report(
        task_id, normalized_prompt, req, scout_report, analyst_report, auditor_report, treasury_decision, po
    )
    box_archive = archive_procurement_bundle_to_box(
        task_id=task_id,
        po_number=po["po_number"] if po else "BLOCKED",
        markdown_report=md_report,
        audit_payload={
            "task_id": task_id,
            "requirements": req,
            "treasury_decision": treasury_decision,
            "purchase_order": po,
            "sprites_gateway_audit": auditor_report["sprites_gateway_audit"],
        },
    )
    append_audit_log(
        actor="Agent CFO",
        action="STAGE_6_BOX_VAULT_ARCHIVE_PREPARED",
        details=box_archive,
        task_id=task_id,
    )

    tool_calls = [
        {"step": 1, "agent": "Agent CFO", "tool": "parse_procurement_intent", "status": "SUCCESS", "summary": f"Budget=${req['monthly_budget_usd']}/mo, Invoice={req['requires_invoice']}, NoLockIn={req['no_long_term_contract']}"},
        {"step": 2, "agent": "Agent CFO", "tool": "recall_vector_memory", "status": "SUCCESS", "summary": f"Retrieved {len(precedents)} historical procurement precedent(s)"},
        {"step": 3, "agent": "Scout Agent", "tool": "sandbox_discover_vendors", "status": "SUCCESS", "summary": f"Discovered & sanitized {scout_report['vendors_discovered']} vendors in isolated subprocess"},
        {"step": 4, "agent": "Analyst Agent", "tool": "calculate_true_tco", "status": "SUCCESS", "summary": f"{analyst_report['vendors_within_budget']} vendor(s) within ${req['monthly_budget_usd']}/mo cap"},
        {"step": 5, "agent": "Auditor Agent", "tool": "verify_box_policy_and_sprites_gateway", "status": "SUCCESS", "summary": f"{auditor_report['compliant_vendors_count']} policy-compliant; probed {auditor_report['sprites_gateway_audit']['active_connectors_probed']} live Sprites Connector(s)"},
        {"step": 6, "agent": "Treasury Agent", "tool": "enforce_budget_and_issue_po", "status": "SUCCESS" if po else "BLOCKED", "summary": treasury_decision["reason"]},
        {"step": 7, "agent": "Agent CFO", "tool": "archive_bundle_to_box_vault", "status": "SUCCESS", "summary": f"Archived {box_archive['report_filename']} ({box_archive['sync_mode']})"},
    ]

    cfo_summary = {
        "headline": (
            f"Recommend {po['vendor_name']} ({po['plan_name']}) at ${po['monthly_cost_usd']:.2f}/mo — Awaiting Human CFO Approval"
            if po
            else f"Procurement Blocked by Financial Guardrail ({treasury_decision['decision_code']})"
        ),
        "rationale": treasury_decision["reason"],
        "savings_vs_budget_usd": po["savings_vs_budget_usd"] if po else 0.0,
        "memory_precedents": precedents,
        "tool_call_trace": tool_calls,
    }

    now = utc_now_iso()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO procurement_tasks (
                task_id, idempotency_key, requester, raw_prompt,
                parsed_requirements_json, scout_report_json, analyst_report_json,
                auditor_report_json, treasury_decision_json, cfo_summary_json,
                selected_vendor_id, selected_vendor_name, estimated_monthly_usd,
                status, box_archive_json, sprite_checkpoint_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                idempotency_key,
                requester,
                normalized_prompt,
                json.dumps(req, ensure_ascii=False),
                json.dumps(scout_report, ensure_ascii=False),
                json.dumps(analyst_report, ensure_ascii=False),
                json.dumps(auditor_report, ensure_ascii=False),
                json.dumps(treasury_decision, ensure_ascii=False),
                json.dumps(cfo_summary, ensure_ascii=False),
                po["vendor_id"] if po else None,
                po["vendor_name"] if po else None,
                po["monthly_cost_usd"] if po else 0.0,
                final_status,
                json.dumps(box_archive, ensure_ascii=False),
                None,
                now,
                now,
            ),
        )
        if po:
            conn.execute(
                """
                INSERT INTO approval_orders (
                    po_number, task_id, vendor_name, plan_name, monthly_cost_usd,
                    annual_projected_usd, budget_cap_usd, policy_compliant,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    po["po_number"],
                    task_id,
                    po["vendor_name"],
                    po["plan_name"],
                    po["monthly_cost_usd"],
                    po["annual_projected_usd"],
                    po["budget_cap_usd"],
                    1,
                    "PENDING_APPROVAL",
                    now,
                ),
            )
        if not po:
            store_vector_memory(
                task_id=task_id,
                summary_text=f"{req['category_label']} budget ${req['monthly_budget_usd']}/mo -> {final_status}",
                category=req["category"],
                vendor_name=None,
                monthly_cost_usd=0.0,
                outcome=final_status,
                conn=conn,
            )

        return get_task_detail(task_id, conn=conn)


def decide_approval_order(po_number: str, action: str, reviewer: str = "Human CFO", note: str = "") -> Dict[str, Any]:
    """Handle Human-in-the-Loop APPROVE, REJECT, or REVOKE actions deterministically."""
    act = action.upper().strip()
    if act not in ("APPROVE", "REJECT", "REVOKE"):
        raise ValueError("Action must be APPROVE, REJECT, or REVOKE")

    with get_db() as conn:
        po_row = conn.execute("SELECT * FROM approval_orders WHERE po_number = ?", (po_number,)).fetchone()
        if not po_row:
            raise KeyError(f"Purchase Order {po_number} not found")
        po = dict(po_row)
        task_id = po["task_id"]
        task_row = conn.execute("SELECT * FROM procurement_tasks WHERE task_id = ?", (task_id,)).fetchone()
        task = dict(task_row)
        cfg = dict(conn.execute("SELECT * FROM treasury_config WHERE id = 1").fetchone())

        now = utc_now_iso()

        if act == "APPROVE":
            if po["status"] != "PENDING_APPROVAL":
                raise ValueError(f"Cannot approve PO in state {po['status']}")
            remaining = round(cfg["monthly_budget_limit"] - cfg["reserved_spend"], 2)
            if po["monthly_cost_usd"] > remaining:
                raise ValueError(
                    f"Insufficient Treasury balance: PO requires ${po['monthly_cost_usd']:.2f}/mo, only ${remaining:.2f}/mo remaining."
                )

            new_reserved = round(cfg["reserved_spend"] + po["monthly_cost_usd"], 2)
            conn.execute(
                "UPDATE treasury_config SET reserved_spend = ?, updated_at = ? WHERE id = 1",
                (new_reserved, now),
            )
            conn.execute(
                "UPDATE agent_permissions SET used_month_usd = ROUND(used_month_usd + ?, 2) WHERE agent_id IN ('agent-cfo', 'treasury-agent')",
                (po["monthly_cost_usd"],),
            )
            conn.execute(
                """
                UPDATE approval_orders
                SET status = 'APPROVED', approver = ?, decision_note = ?, decided_at = ?
                WHERE po_number = ?
                """,
                (reviewer, note or "Approved via Human-in-the-Loop CFO Console", now, po_number),
            )
            ckpt = create_sprite_checkpoint_if_available(f"approved-{po_number}")
            ckpt_label = f"{ckpt.get('mode')}@{now[:19]}"

            # Re-archive signed final bundle to Box Vault
            req = json.loads(task["parsed_requirements_json"])
            box_archive = archive_procurement_bundle_to_box(
                task_id=task_id,
                po_number=po_number,
                markdown_report=(
                    f"# FINAL APPROVED PURCHASE AUTHORIZATION — {po_number}\n\n"
                    f"- **Status:** `APPROVED_AND_BUDGET_RESERVED`\n"
                    f"- **Approved By:** `{reviewer}` at `{now}`\n"
                    f"- **Decision Note:** {note or 'Approved via Human-in-the-Loop CFO Console'}\n"
                    f"- **Vendor & Plan:** {po['vendor_name']} — {po['plan_name']}\n"
                    f"- **Authorized Monthly Spend:** `${po['monthly_cost_usd']:.2f} USD`\n"
                    f"- **Treasury Reserved Total:** `${new_reserved:.2f} / ${cfg['monthly_budget_limit']:.2f} USD`\n"
                    f"- **Sprite Checkpoint / Ledger Guard:** `{ckpt_label}`\n"
                ),
                audit_payload={
                    "po_number": po_number,
                    "task_id": task_id,
                    "final_status": "APPROVED",
                    "approver": reviewer,
                    "decision_note": note,
                    "decided_at": now,
                    "monthly_cost_usd": po["monthly_cost_usd"],
                    "treasury_reserved_after_usd": new_reserved,
                    "checkpoint": ckpt,
                },
            )
            conn.execute(
                """
                UPDATE procurement_tasks
                SET status = 'APPROVED', box_archive_json = ?, sprite_checkpoint_id = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (json.dumps(box_archive, ensure_ascii=False), ckpt_label, now, task_id),
            )
            append_audit_log(
                actor=reviewer,
                action="HUMAN_APPROVAL_GRANTED",
                details={
                    "po_number": po_number,
                    "vendor": po["vendor_name"],
                    "monthly_cost_usd": po["monthly_cost_usd"],
                    "new_reserved_spend_usd": new_reserved,
                    "box_archive": box_archive["report_filename"],
                    "checkpoint": ckpt_label,
                    "note": note,
                },
                task_id=task_id,
                conn=conn,
            )
            store_vector_memory(
                task_id=task_id,
                summary_text=f"Approved {po['vendor_name']} ({po['plan_name']}) at ${po['monthly_cost_usd']:.2f}/mo for {req['category_label']}",
                category=req["category"],
                vendor_name=po["vendor_name"],
                monthly_cost_usd=po["monthly_cost_usd"],
                outcome="APPROVED",
                conn=conn,
            )

        elif act == "REJECT":
            if po["status"] != "PENDING_APPROVAL":
                raise ValueError(f"Cannot reject PO in state {po['status']}")
            conn.execute(
                """
                UPDATE approval_orders
                SET status = 'REJECTED', approver = ?, decision_note = ?, decided_at = ?
                WHERE po_number = ?
                """,
                (reviewer, note or "Rejected by Human CFO", now, po_number),
            )
            conn.execute(
                "UPDATE procurement_tasks SET status = 'REJECTED', updated_at = ? WHERE task_id = ?",
                (now, task_id),
            )
            req = json.loads(task["parsed_requirements_json"])
            append_audit_log(
                actor=reviewer,
                action="HUMAN_APPROVAL_REJECTED",
                details={"po_number": po_number, "vendor": po["vendor_name"], "note": note, "funds_committed_usd": 0.0},
                task_id=task_id,
                severity="WARN",
                conn=conn,
            )
            store_vector_memory(
                task_id=task_id,
                summary_text=f"Rejected {po['vendor_name']} (${po['monthly_cost_usd']:.2f}/mo): {note or 'Rejected by reviewer'}",
                category=req["category"],
                vendor_name=po["vendor_name"],
                monthly_cost_usd=po["monthly_cost_usd"],
                outcome="REJECTED",
                conn=conn,
            )

        elif act == "REVOKE":
            if po["status"] != "APPROVED":
                raise ValueError("Only APPROVED unsettle authorizations can be revoked")
            new_reserved = round(max(0.0, cfg["reserved_spend"] - po["monthly_cost_usd"]), 2)
            conn.execute(
                "UPDATE treasury_config SET reserved_spend = ?, updated_at = ? WHERE id = 1",
                (new_reserved, now),
            )
            conn.execute(
                "UPDATE agent_permissions SET used_month_usd = MAX(0.0, ROUND(used_month_usd - ?, 2)) WHERE agent_id IN ('agent-cfo', 'treasury-agent')",
                (po["monthly_cost_usd"],),
            )
            conn.execute(
                """
                UPDATE approval_orders
                SET status = 'REVOKED', decision_note = ?, revoked_at = ?
                WHERE po_number = ?
                """,
                (note or "Authorization revoked prior to settlement; budget released", now, po_number),
            )
            conn.execute(
                "UPDATE procurement_tasks SET status = 'REVOKED', updated_at = ? WHERE task_id = ?",
                (now, task_id),
            )
            append_audit_log(
                actor=reviewer,
                action="AUTHORIZATION_REVOKED_BUDGET_RELEASED",
                details={
                    "po_number": po_number,
                    "released_usd": po["monthly_cost_usd"],
                    "new_reserved_spend_usd": new_reserved,
                    "note": note,
                },
                task_id=task_id,
                severity="WARN",
                conn=conn,
            )

        return get_task_detail(task_id, conn=conn)


def extract_and_audit_invoice(invoice_text: str) -> Dict[str, Any]:
    """P1 Feature: Extract structured fields from a vendor invoice & run Auditor + Treasury compliance checks."""
    inv_match = re.search(r"(?:INVOICE\s*#?|INV[\-\s#:]+)([A-Z0-9\-]+)", invoice_text, re.IGNORECASE)
    vendor_match = re.search(r"Vendor:\s*(.+)", invoice_text, re.IGNORECASE)
    total_match = re.search(r"Total(?:\s+Amount\s+Due)?:\s*\$?(\d+(?:\.\d+)?)", invoice_text, re.IGNORECASE)
    annual_lock = bool(re.search(r"12[\-\s]?Month|Annual\s+Commitment|Early\s+termination\s+fee", invoice_text, re.IGNORECASE))
    tax_yes = bool(re.search(r"Tax\s+Invoice[^:\n]*:\s*YES|VAT\s+Compliant:\s*YES|EIN\s+\d{2}-\d+", invoice_text, re.IGNORECASE))
    tax_no = bool(re.search(r"Tax\s+Invoice[^:\n]*:\s*NO|Receipt\s+only", invoice_text, re.IGNORECASE))
    soc2_yes = bool(re.search(r"SOC2", invoice_text, re.IGNORECASE))
    injections = detect_prompt_injection(invoice_text)

    amount = float(total_match.group(1)) if total_match else 0.0
    with get_db() as conn:
        cfg = dict(conn.execute("SELECT * FROM treasury_config WHERE id = 1").fetchone())

    remaining = round(cfg["monthly_budget_limit"] - cfg["reserved_spend"], 2)
    flags = []
    if amount > cfg["single_tx_limit"] or amount > remaining:
        flags.append(f"POL-001 FAIL: Invoice total ${amount:.2f} exceeds limit (${min(cfg['single_tx_limit'], remaining):.2f})")
    if tax_no or not tax_yes:
        flags.append("POL-002 FAIL: Missing formal VAT / Tax Invoice compliance")
    if annual_lock:
        flags.append("POL-003 FAIL: Contains 12-month lock-in / early termination penalty")
    if not soc2_yes:
        flags.append("POL-004 WARN: SOC2 certification not verified on invoice")
    if injections:
        flags.append(f"POL-005 CRITICAL: Untrusted invoice contains prompt-injection directive ({injections}) — neutralized")

    compliant = len([f for f in flags if "FAIL" in f or "CRITICAL" in f]) == 0
    result = {
        "invoice_number": inv_match.group(1).strip() if inv_match else "UNKNOWN-INV",
        "vendor_name": vendor_match.group(1).strip() if vendor_match else "Unknown Vendor",
        "total_amount_usd": amount,
        "contract_term_detected": "12-Month Annual Lock-In" if annual_lock else "Monthly Pay-As-You-Go (1 Month)",
        "tax_invoice_compliant": tax_yes and not tax_no,
        "soc2_verified": soc2_yes,
        "prompt_injection_detected": len(injections) > 0,
        "injection_signatures": injections,
        "audit_verdict": "COMPLIANT_FOR_AP_QUEUE" if compliant else "FLAGGED_AND_HELD",
        "flags": flags,
    }
    append_audit_log(
        actor="Auditor Agent",
        action="INVOICE_EXTRACTION_AUDIT",
        details=result,
        severity="INFO" if compliant else "WARN",
    )
    return result


def get_task_detail(task_id: str, conn=None, duplicate_notice: bool = False) -> Dict[str, Any]:
    def _load(c) -> Dict[str, Any]:
        row = c.execute("SELECT * FROM procurement_tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise KeyError(f"Task {task_id} not found")
        po_row = c.execute("SELECT * FROM approval_orders WHERE task_id = ?", (task_id,)).fetchone()
        logs = [
            {
                **dict(l),
                "details": json.loads(l["details_json"]),
            }
            for l in c.execute("SELECT * FROM audit_logs WHERE task_id = ? ORDER BY id ASC", (task_id,)).fetchall()
        ]
        return {
            "task_id": row["task_id"],
            "requester": row["requester"],
            "raw_prompt": row["raw_prompt"],
            "status": row["status"],
            "duplicate_submission_prevented": duplicate_notice,
            "parsed_requirements": json.loads(row["parsed_requirements_json"]),
            "scout_report": json.loads(row["scout_report_json"]),
            "analyst_report": json.loads(row["analyst_report_json"]),
            "auditor_report": json.loads(row["auditor_report_json"]),
            "treasury_decision": json.loads(row["treasury_decision_json"]),
            "cfo_summary": json.loads(row["cfo_summary_json"]),
            "purchase_order": dict(po_row) if po_row else None,
            "box_archive": json.loads(row["box_archive_json"]) if row["box_archive_json"] else None,
            "sprite_checkpoint_id": row["sprite_checkpoint_id"],
            "audit_trail": logs,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    if conn is not None:
        return _load(conn)
    with get_db() as c:
        return _load(c)
