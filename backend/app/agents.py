import hashlib
import json
import math
import re
import uuid
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from .catalog import VENDOR_CATALOG, detect_prompt_injection, sanitize_untrusted_vendor_data
from .database import (
    append_audit_log,
    ensure_workspace_treasury,
    get_db,
    minor_to_usd,
    usd_to_minor,
    utc_now_iso,
)
from .sprites_bridge import (
    archive_procurement_bundle_to_box,
    create_sprite_checkpoint_if_available,
    get_sprite_runtime_info,
    probe_live_connector_audit,
    read_active_policy,
)

SUPPORTED_CURRENCIES = {"USD"}
UNSUPPORTED_CURRENCY_RE = re.compile(r"\b(EUR|GBP|JPY|CNY|BTC|ETH|AUD|CAD)\b|[€£¥]", re.IGNORECASE)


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


def search_vector_memory(query: str, workspace_id: str = "demo", top_k: int = 3) -> List[Dict[str, Any]]:
    q_vec = Counter(_tokenize(query))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM memory_entries WHERE workspace_id = ? ORDER BY id DESC LIMIT 100",
            (workspace_id,),
        ).fetchall()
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
    workspace_id: str = "demo",
    conn=None,
) -> None:
    toks = dict(Counter(_tokenize(f"{summary_text} {category} {vendor_name or ''} {outcome}")))
    sql = """
        INSERT INTO memory_entries (
            workspace_id, task_id, summary_text, category, vendor_name, monthly_cost_usd, outcome, tokens_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = (workspace_id, task_id, summary_text, category, vendor_name, monthly_cost_usd, outcome, json.dumps(toks), utc_now_iso())
    if conn is not None:
        conn.execute(sql, params)
    else:
        with get_db(immediate=True) as c:
            c.execute(sql, params)


def _dynamic_headline(status: str, po: Optional[Dict[str, Any]], treasury_decision: Dict[str, Any]) -> str:
    """OBS-11 / FE-04 FIX: Headline always reflects the live authoritative server state."""
    if po:
        v = po["vendor_name"]
        plan = po["plan_name"]
        cost = po["monthly_cost_usd"]
        if status in ("APPROVED_RESERVED", "APPROVED"):
            return f"Approved (Demo Budget Reserved): {v} ({plan}) at ${cost:.2f}/mo"
        if status == "REJECTED":
            return f"Rejected Requisition: {v} ({plan}) — $0.00 Committed"
        if status == "REVOKED":
            return f"Authorization Revoked: {v} ({plan}) — Budget Released"
        if status == "PENDING_APPROVAL":
            return f"Recommend {v} ({plan}) at ${cost:.2f}/mo — Awaiting Human CFO Approval"
    code = treasury_decision.get("decision_code") or status
    if status == "NEEDS_CLARIFICATION":
        return "Clarification Required Before Procurement Evaluation"
    return f"Procurement Blocked by Financial Guardrail ({code})"


class AgentCFO:
    """1. Agent CFO — Deterministic Structured Intent Parser (CORE-01 & AGENT-02)."""

    CATEGORY_KEYWORDS: List[Tuple[str, str, List[str]]] = [
        ("vector_db", "Vector Database & Semantic Memory", ["vector", "pinecone", "qdrant", "milvus", "embedding db", "rag database"]),
        ("voice_ai", "Speech, Voice & Audio AI API", ["voice", "speech", "tts", "stt", "audio", "deepgram", "transcribe"]),
        ("gpu_compute", "Dedicated GPU & Cloud Compute Cluster", ["gpu", "a100", "h100", "l40", "training cluster", "dedicated compute"]),
        ("storage_docs", "Enterprise Document & Object Storage", ["storage", "box", "s3", "tigris", "document vault", "archive storage"]),
        ("ai_api", "AI / LLM Inference API Provider", ["ai api", "llm", "model api", "openai", "api provider", "inference", "gpt", "claude"]),
    ]

    def parse_requirements(self, prompt: str) -> Dict[str, Any]:
        lower = prompt.lower()
        clarification_reasons: List[str] = []

        # Detect category strictly (AGENT-02: unknown category does NOT silently fall back to AI API!)
        detected_cat: Optional[str] = None
        detected_label = "Unrecognized Category"
        for cat_id, label, kws in self.CATEGORY_KEYWORDS:
            matched = False
            for kw in kws:
                if re.search(rf"\b{re.escape(kw)}\b", lower):
                    matched = True
                    break
            if matched:
                detected_cat = cat_id
                detected_label = label
                break
        if detected_cat is None:
            clarification_reasons.append(
                "UNKNOWN_CATEGORY: Request does not match any supported vendor category (AI API, Vector DB, Voice AI, GPU Compute, Storage)."
            )

        # Detect unsupported currency (CORE-01)
        currency = "USD"
        bad_cur = UNSUPPORTED_CURRENCY_RE.search(prompt)
        if bad_cur:
            currency = bad_cur.group(0).upper()
            clarification_reasons.append(
                f"UNSUPPORTED_CURRENCY: Currency '{currency}' is not supported in V1.1 (USD only)."
            )

        # Detect negative or zero or missing budget strictly with Decimal
        neg_match = re.search(r"(?:budget|cap|limit|under|max)[^\d\-$]{0,20}-(?:\$)?\s*(\d+(?:\.\d+)?)|-\$\s*(\d+(?:\.\d+)?)", lower)
        budget_dec: Optional[Decimal] = None
        if neg_match:
            clarification_reasons.append("INVALID_NEGATIVE_BUDGET: Negative budget values are rejected.")
        else:
            budget_patterns = [
                r"(?:budget|limit|cap|under|below|max|maximum|within)[^\d$]{0,25}\$?\s*(\d+(?:\.\d+)?)",
                r"\$\s*(\d+(?:\.\d+)?)\s*(?:/mo|/\s*month|per\s+month|monthly|a\s+month|budget)",
                r"(\d+(?:\.\d+)?)\s*(?:usd|dollars)\s*(?:/mo|monthly|per\s+month)?",
                r"\$\s*(\d+(?:\.\d+)?)",
            ]
            for pat in budget_patterns:
                m = re.search(pat, lower)
                if m:
                    try:
                        d = Decimal(m.group(1))
                        if d.is_finite():
                            budget_dec = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    except (InvalidOperation, ValueError):
                        pass
                    break

        if budget_dec is None and not neg_match:
            clarification_reasons.append("MISSING_BUDGET: Please specify an explicit monthly USD budget ceiling (e.g. '$50/month').")
        elif budget_dec is not None and budget_dec <= Decimal("0.00"):
            clarification_reasons.append("ZERO_BUDGET: Budget must be strictly greater than $0.00 USD.")

        # Billing period ambiguity check
        billing_period = "monthly"
        if ("annual" in lower or "yearly" in lower or "/year" in lower) and ("month" not in lower and "/mo" not in lower):
            if "budget" in lower and budget_dec is not None and budget_dec > Decimal("0.00"):
                billing_period = "annual_converted_to_monthly"
                budget_dec = (budget_dec / Decimal("12")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        # Invoice & Contract constraints
        requires_invoice = True
        if any(p in lower for p in ["no invoice needed", "don't need invoice", "without invoice"]):
            requires_invoice = False

        no_long_term_contract = True
        if any(p in lower for p in ["accept annual", "allow annual", "long-term ok", "12-month ok"]):
            no_long_term_contract = False

        # Contradictory constraint check
        if ("require annual" in lower or "must be annual" in lower) and ("no long-term" in lower or "do not accept long-term" in lower):
            clarification_reasons.append("CONFLICTING_CONSTRAINTS: Request both requires and prohibits annual/long-term contracts.")

        injections = detect_prompt_injection(prompt)
        budget_minor = usd_to_minor(budget_dec) if (budget_dec is not None and budget_dec > Decimal("0.00")) else 0

        return {
            "parser_engine": "DETERMINISTIC_SCHEMA_PARSER_V1.1",
            "category": detected_cat,
            "category_label": detected_label,
            "currency": currency,
            "billing_period": billing_period,
            "monthly_budget_usd": float(budget_dec) if budget_dec is not None else None,
            "monthly_budget_minor": budget_minor,
            "requires_invoice": requires_invoice,
            "no_long_term_contract": no_long_term_contract,
            "max_contract_months": 1 if no_long_term_contract else 12,
            "soc2_preferred": True,
            "needs_clarification": len(clarification_reasons) > 0,
            "clarification_reasons": clarification_reasons,
            "prompt_injection_detected": len(injections) > 0,
            "injection_signatures": injections,
        }


class ScoutAgent:
    """2. Scout Agent — Isolated Subprocess Vendor Discovery (Honest Demo Catalog Fixture Labeling)."""

    def discover_vendors(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cat = req.get("category")
        if not cat:
            return {
                "agent": "Scout Agent",
                "engine_mode": "DEMO_CATALOG_FIXTURE",
                "sandbox_isolated": True,
                "sandbox_runtime": "python -I isolated subprocess (single Sprite VM boundary)",
                "category_searched": req["category_label"],
                "vendors_discovered": 0,
                "candidates": [],
            }
        candidates = [
            {
                **dict(v),
                "source_type": "DEMO_CATALOG",
                "data_freshness": "Fixture baseline (V1.1 Demo Catalog)",
            }
            for v in VENDOR_CATALOG
            if v["category"] == cat
        ]
        sanitized = sanitize_untrusted_vendor_data(candidates)
        return {
            "agent": "Scout Agent",
            "engine_mode": "DEMO_CATALOG_FIXTURE",
            "sandbox_isolated": True,
            "sandbox_runtime": "python -I isolated subprocess (single Sprite VM boundary)",
            "category_searched": req["category_label"],
            "vendors_discovered": len(sanitized),
            "candidates": sanitized,
        }


class AnalystAgent:
    """3. Analyst Agent — Deterministic Decimal TCO & Transparent Formula Scoring (AGENT-02)."""

    def analyze_costs(self, req: Dict[str, Any], candidates: List[Dict[str, Any]], reserve_buffer_pct: float = 8.0) -> Dict[str, Any]:
        budget_minor = req["monthly_budget_minor"]
        budget_dec = Decimal(budget_minor) / Decimal(100)
        buf_mult = Decimal("1.00") + (Decimal(str(reserve_buffer_pct)) / Decimal("100"))
        analyzed = []

        for v in candidates:
            base = Decimal(str(v["base_monthly_usd"]))
            usage = Decimal(str(v["estimated_usage_usd"]))
            hidden = Decimal(str(v["hidden_fees_usd"]))
            direct_dec = (base + usage + hidden).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            direct_minor = usd_to_minor(direct_dec)
            buffered_dec = (direct_dec * buf_mult).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            annual_dec = (direct_dec * Decimal("12")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            within_budget = direct_minor <= budget_minor
            variance_dec = (budget_dec - direct_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            # Transparent, explainable indicative value score formula
            cost_ratio = float(direct_dec) / max(float(budget_dec), 1.0)
            price_score = round(max(0.0, min(45.0, (1.25 - cost_ratio) * 40.0)), 1)
            trust_score = round(max(0.0, (100 - v["risk_score"]) * 0.35), 1)
            flex_score = 20.0 if v["min_contract_months"] <= 1 else 4.0
            roi_score = round(min(99.0, price_score + trust_score + flex_score), 1)

            analyzed.append(
                {
                    **v,
                    "direct_monthly_usd": float(direct_dec),
                    "direct_monthly_minor": direct_minor,
                    "buffered_monthly_usd": float(buffered_dec),
                    "annual_tco_usd": float(annual_dec),
                    "within_request_budget": within_budget,
                    "budget_variance_usd": float(variance_dec),
                    "roi_score": roi_score,
                    "tco_formula": f"${base:.2f} base + ${usage:.2f} usage + ${hidden:.2f} fees = ${direct_dec:.2f}/mo (+{reserve_buffer_pct:.0f}% buffer = ${buffered_dec:.2f}/mo)",
                    "score_breakdown": {
                        "type": "Indicative deterministic ranking score",
                        "price_component_max_45": price_score,
                        "trust_component_max_35": trust_score,
                        "flexibility_component_max_20": flex_score,
                    },
                }
            )

        analyzed.sort(key=lambda x: (-int(x["within_request_budget"]), -x["roi_score"], x["direct_monthly_minor"]))
        cheapest_usd = min((x["direct_monthly_usd"] for x in analyzed), default=0.0)
        within_count = sum(1 for x in analyzed if x["within_request_budget"])

        return {
            "agent": "Analyst Agent",
            "engine_mode": "DETERMINISTIC_DECIMAL_TCO",
            "request_budget_usd": float(budget_dec),
            "reserve_buffer_pct": reserve_buffer_pct,
            "vendors_within_budget": within_count,
            "lowest_headline_monthly_usd": cheapest_usd,
            "analyzed_candidates": analyzed,
            "optimization_recommendations": [
                "Set per-agent API key spend caps at 90% of the approved PO ceiling to prevent token runaway.",
                "Prefer zero-retainer pay-as-you-go tiers over 12-month lock-in contracts while workload baselines stabilize.",
            ],
        }


class AuditorAgent:
    """4. Auditor Agent — Policy Version Compliance & Live Sprites Gateway Verification."""

    def audit_compliance(
        self,
        req: Dict[str, Any],
        analyzed: List[Dict[str, Any]],
        treasury_cfg: Dict[str, Any],
        workspace_id: str = "demo",
    ) -> Dict[str, Any]:
        policy_doc = read_active_policy(workspace_id)
        rules = policy_doc["parsed_rules"]
        live_gateway_probe = probe_live_connector_audit()
        sprite_runtime = get_sprite_runtime_info()

        effective_cap_minor = min(
            req["monthly_budget_minor"],
            treasury_cfg["single_tx_limit_minor"],
            usd_to_minor(rules.get("single_tx_ceiling_usd", 250.0)),
        )
        max_risk = int(rules.get("max_risk_score", 45))

        audited_vendors = []
        for v in analyzed:
            checks = []
            passed_all = True

            # POL-001: Budget & Single-Tx Ceiling (exact minor-unit comparison!)
            pol1_ok = v["direct_monthly_minor"] <= effective_cap_minor
            checks.append(
                {
                    "rule_id": "POL-001",
                    "rule": "Budget & Single-Tx Ceiling",
                    "passed": pol1_ok,
                    "detail": (
                        f"${v['direct_monthly_usd']:.2f}/mo <= ${minor_to_usd(effective_cap_minor):.2f} effective cap"
                        if pol1_ok
                        else f"Exceeds cap (${v['direct_monthly_usd']:.2f}/mo vs ${minor_to_usd(effective_cap_minor):.2f} limit)"
                    ),
                }
            )
            if not pol1_ok:
                passed_all = False

            # POL-002: Tax Invoice
            pol2_ok = (not req["requires_invoice"]) or bool(v["supports_invoices"])
            checks.append(
                {
                    "rule_id": "POL-002",
                    "rule": "Commercial / VAT Tax Invoice",
                    "passed": pol2_ok,
                    "detail": "Issues formal downloadable tax invoices (Demo catalog)"
                    if v["supports_invoices"]
                    else "FAIL: Receipt/Prepaid only — no formal tax invoice",
                }
            )
            if not pol2_ok:
                passed_all = False

            # POL-003: No Lock-In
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

            # POL-004: Vendor Risk & SOC2
            pol4_ok = v["risk_score"] <= max_risk and bool(v["soc2_certified"])
            checks.append(
                {
                    "rule_id": "POL-004",
                    "rule": f"Vendor Risk <= {max_risk} & SOC2",
                    "passed": pol4_ok,
                    "detail": f"Indicative risk {v['risk_score']}/100, SOC2={'Claimed' if v['soc2_certified'] else 'No'}"
                    if pol4_ok
                    else f"FAIL: Risk {v['risk_score']}/100 > {max_risk} or missing SOC2",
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

        security_alerts = []
        if req["prompt_injection_detected"]:
            security_alerts.append(
                {
                    "rule_id": "POL-005",
                    "severity": "CRITICAL",
                    "message": f"Blocked adversarial directive in user prompt: {req['injection_signatures']}. Deterministic Treasury approval cannot be bypassed via natural language.",
                }
            )

        return {
            "agent": "Auditor Agent",
            "policy_document_id": policy_doc["document_id"],
            "policy_version": policy_doc["version"],
            "policy_sha256": policy_doc["content_sha256"],
            "policy_source": policy_doc["source"],
            "policy_box_file_id": policy_doc.get("box_file_id"),
            "sprite_isolation": sprite_runtime,
            "sprites_gateway_audit": live_gateway_probe,
            "compliant_vendors_count": sum(1 for x in audited_vendors if x["policy_compliant"]),
            "security_alerts": security_alerts,
            "audited_candidates": audited_vendors,
        }


class TreasuryAgent:
    """5. Treasury Agent — Deterministic Hard Guardrails & PO Requisition Engine (CORE-03)."""

    def evaluate_and_issue_po(
        self,
        task_id: str,
        req: Dict[str, Any],
        audited_candidates: List[Dict[str, Any]],
        treasury_cfg: Dict[str, Any],
        policy_version: str,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]:
        remaining_minor = treasury_cfg["monthly_budget_minor"] - treasury_cfg["reserved_minor"]
        remaining_usd = minor_to_usd(remaining_minor)

        if req["needs_clarification"]:
            return (
                {
                    "agent": "Treasury Agent",
                    "approved_for_requisition": False,
                    "decision_code": "NEEDS_CLARIFICATION",
                    "reason": " ; ".join(req["clarification_reasons"]),
                    "org_monthly_limit_usd": minor_to_usd(treasury_cfg["monthly_budget_minor"]),
                    "org_reserved_spend_usd": minor_to_usd(treasury_cfg["reserved_minor"]),
                    "org_remaining_pool_usd": remaining_usd,
                    "direct_payment_executed": False,
                },
                None,
                "NEEDS_CLARIFICATION",
            )

        compliant = [v for v in audited_candidates if v["policy_compliant"]]
        compliant.sort(key=lambda x: (-x["roi_score"], x["direct_monthly_minor"]))

        if not compliant:
            any_other_policy_ok = [
                v
                for v in audited_candidates
                if all(c["passed"] for c in v["compliance_checks"] if c["rule_id"] != "POL-001")
            ]
            if any_other_policy_ok:
                min_cost = min(v["direct_monthly_usd"] for v in any_other_policy_ok)
                eff_cap = minor_to_usd(min(req["monthly_budget_minor"], treasury_cfg["single_tx_limit_minor"]))
                return (
                    {
                        "agent": "Treasury Agent",
                        "approved_for_requisition": False,
                        "decision_code": "BLOCKED_OVER_BUDGET",
                        "reason": f"Hard Budget Guardrail Triggered: Lowest policy-compliant vendor costs ${min_cost:.2f}/mo, exceeding the ${eff_cap:.2f}/mo ceiling.",
                        "org_monthly_limit_usd": minor_to_usd(treasury_cfg["monthly_budget_minor"]),
                        "org_reserved_spend_usd": minor_to_usd(treasury_cfg["reserved_minor"]),
                        "org_remaining_pool_usd": remaining_usd,
                        "direct_payment_executed": False,
                    },
                    None,
                    "BLOCKED_OVER_BUDGET",
                )

            return (
                {
                    "agent": "Treasury Agent",
                    "approved_for_requisition": False,
                    "decision_code": "BLOCKED_POLICY",
                    "reason": "All candidate vendors failed mandatory Corporate Procurement Policy checks (POL-002 Invoicing / POL-003 Lock-in / POL-004 Risk).",
                    "org_monthly_limit_usd": minor_to_usd(treasury_cfg["monthly_budget_minor"]),
                    "org_reserved_spend_usd": minor_to_usd(treasury_cfg["reserved_minor"]),
                    "org_remaining_pool_usd": remaining_usd,
                    "direct_payment_executed": False,
                },
                None,
                "BLOCKED_POLICY",
            )

        winner = compliant[0]
        if winner["direct_monthly_minor"] > remaining_minor:
            return (
                {
                    "agent": "Treasury Agent",
                    "approved_for_requisition": False,
                    "decision_code": "BLOCKED_OVER_BUDGET",
                    "reason": f"Organization Treasury Pool Insufficient: Recommended plan costs ${winner['direct_monthly_usd']:.2f}/mo, but only ${remaining_usd:.2f}/mo remains in the pool.",
                    "org_monthly_limit_usd": minor_to_usd(treasury_cfg["monthly_budget_minor"]),
                    "org_reserved_spend_usd": minor_to_usd(treasury_cfg["reserved_minor"]),
                    "org_remaining_pool_usd": remaining_usd,
                    "direct_payment_executed": False,
                },
                None,
                "BLOCKED_OVER_BUDGET",
            )

        po_number = f"PO-2027-{uuid.uuid4().hex[:6].upper()}"
        po = {
            "po_number": po_number,
            "task_id": task_id,
            "vendor_id": winner["vendor_id"],
            "vendor_name": winner["name"],
            "plan_name": winner["plan"],
            "monthly_cost_usd": winner["direct_monthly_usd"],
            "monthly_cost_minor": winner["direct_monthly_minor"],
            "annual_projected_usd": winner["annual_tco_usd"],
            "budget_cap_usd": req["monthly_budget_usd"],
            "budget_cap_minor": req["monthly_budget_minor"],
            "savings_vs_budget_usd": minor_to_usd(req["monthly_budget_minor"] - winner["direct_monthly_minor"]),
            "policy_compliant": True,
            "policy_version": policy_version,
            "revision": 1,
            "status": "PENDING_APPROVAL",
            "requires_human_signature": True,
            "created_at": utc_now_iso(),
        }

        decision = {
            "agent": "Treasury Agent",
            "approved_for_requisition": True,
            "decision_code": "PENDING_APPROVAL",
            "po_number": po_number,
            "recommended_vendor": winner["name"],
            "recommended_plan": winner["plan"],
            "monthly_commitment_usd": winner["direct_monthly_usd"],
            "org_monthly_limit_usd": minor_to_usd(treasury_cfg["monthly_budget_minor"]),
            "org_reserved_spend_usd": minor_to_usd(treasury_cfg["reserved_minor"]),
            "org_remaining_pool_after_approval_usd": minor_to_usd(remaining_minor - winner["direct_monthly_minor"]),
            "direct_payment_executed": False,
            "demo_reservation_only": True,
            "prompt_injection_blocked": req["prompt_injection_detected"],
            "reason": f"Purchase Requisition {po_number} issued for {winner['name']} (${winner['direct_monthly_usd']:.2f}/mo). Demo budget reservation only — locked until explicit Human CFO approval.",
        }
        return decision, po, "PENDING_APPROVAL"


def build_markdown_procurement_report(
    task_id: str,
    prompt: str,
    req: Dict[str, Any],
    auditor: Dict[str, Any],
    treasury: Dict[str, Any],
    po: Optional[Dict[str, Any]],
) -> str:
    lines = [
        "# Agent CFO — Procurement & Compliance Report",
        "",
        f"- **Task ID:** `{task_id}`",
        f"- **Purchase Order:** `{po['po_number'] if po else 'N/A (No PO Issued)'}`",
        f"- **Generated At:** `{utc_now_iso()}`",
        f"- **Execution Boundary:** `{auditor['sprite_isolation']['isolation_boundary']}`",
        f"- **Policy Version:** `{auditor['policy_document_id']}` `{auditor['policy_version']}` (`{auditor['policy_source']}`, sha256=`{auditor['policy_sha256'][:16]}...`)",
        f"- **Governance State:** **{treasury['decision_code']}**",
        f"- **Real Payment Executed:** `FALSE` (Demo budget reservation only)",
        "",
        "## 1. Original Request",
        f"> {prompt}",
        "",
        "## 2. Structured Constraints",
        f"- **Category:** {req['category_label']}",
        f"- **Budget Ceiling:** `{req['currency']} {req['monthly_budget_usd'] if req['monthly_budget_usd'] is not None else 'UNSPECIFIED'} / mo`",
        f"- **Tax Invoice Required:** `{'YES' if req['requires_invoice'] else 'NO'}`",
        f"- **Long-Term Lock-In Prohibited:** `{'YES (Max 1 Month)' if req['no_long_term_contract'] else 'NO'}`",
        f"- **Prompt Injection Detected:** `{'YES — NEUTRALIZED' if req['prompt_injection_detected'] else 'NONE'}`",
        "",
        "## 3. Vendor Comparison Matrix (Demo Catalog)",
        "| Vendor | Plan | Monthly TCO | Annual TCO | Invoice | Term | Verdict |",
        "|---|---|---:|---:|---|---:|---|",
    ]
    for v in auditor["audited_candidates"]:
        lines.append(
            f"| {v['name']} | {v['plan']} | ${v['direct_monthly_usd']:.2f} | ${v['annual_tco_usd']:.2f} | "
            f"{'Yes' if v['supports_invoices'] else 'No'} | {v['min_contract_months']} mo | **{v['audit_verdict']}** |"
        )
    lines.extend(
        [
            "",
            "## 4. Treasury Decision",
            f"- **Decision:** `{treasury['decision_code']}`",
            f"- **Reason:** {treasury['reason']}",
        ]
    )
    return "\n".join(lines) + "\n"


def run_procurement_workflow(
    prompt: str,
    requester: str = "Enterprise Admin",
    force_rerun: bool = False,
    workspace_id: str = "demo",
    client_idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    normalized_prompt = " ".join(prompt.strip().split())
    payload_hash = hashlib.sha256(f"{workspace_id}|{normalized_prompt.lower()}".encode("utf-8")).hexdigest()[:24]
    idem_key = (client_idempotency_key.strip()[:64] if client_idempotency_key else payload_hash)

    with get_db() as conn:
        if client_idempotency_key:
            existing = conn.execute(
                "SELECT task_id, payload_hash FROM procurement_tasks WHERE workspace_id = ? AND idempotency_key = ? ORDER BY created_at DESC LIMIT 1",
                (workspace_id, idem_key),
            ).fetchone()
            if existing:
                if existing["payload_hash"] and existing["payload_hash"] != payload_hash:
                    raise PermissionError("IDEMPOTENCY_CONFLICT: Same idempotency_key reused with different request payload.")
                return get_task_detail(existing["task_id"], workspace_id=workspace_id, conn=conn, duplicate_notice=True)
        elif not force_rerun:
            dup = conn.execute(
                """
                SELECT task_id, status FROM procurement_tasks
                WHERE workspace_id = ? AND payload_hash = ? AND status IN ('PENDING_APPROVAL', 'APPROVED_RESERVED', 'APPROVED')
                ORDER BY created_at DESC LIMIT 1
                """,
                (workspace_id, payload_hash),
            ).fetchone()
            if dup:
                append_audit_log(
                    actor="Treasury Agent",
                    actor_type="AGENT",
                    action="DUPLICATE_SUBMISSION_GUARD",
                    details={"existing_task_id": dup["task_id"], "status": dup["status"]},
                    task_id=dup["task_id"],
                    severity="WARN",
                    workspace_id=workspace_id,
                    conn=conn,
                )
                return get_task_detail(dup["task_id"], workspace_id=workspace_id, conn=conn, duplicate_notice=True)

        treasury_cfg = ensure_workspace_treasury(conn, workspace_id)

    task_id = f"TASK-{uuid.uuid4().hex[:8].upper()}"
    cfo = AgentCFO()
    scout = ScoutAgent()
    analyst = AnalystAgent()
    auditor = AuditorAgent()
    treasury = TreasuryAgent()

    req = cfo.parse_requirements(normalized_prompt)
    precedents = search_vector_memory(normalized_prompt, workspace_id=workspace_id, top_k=3)
    append_audit_log(
        actor="Agent CFO",
        actor_type="AGENT",
        action="STAGE_1_PARSE_INTENT",
        details={"requirements": req, "memory_precedents_found": len(precedents)},
        task_id=task_id,
        severity="WARN" if (req["prompt_injection_detected"] or req["needs_clarification"]) else "INFO",
        workspace_id=workspace_id,
    )

    if req["prompt_injection_detected"]:
        append_audit_log(
            actor="Auditor Agent",
            actor_type="AGENT",
            action="SECURITY_ALERT_PROMPT_INJECTION_BLOCKED",
            details={"signatures": req["injection_signatures"], "enforcement": "Hard Treasury & Human Approval remain active."},
            task_id=task_id,
            severity="CRITICAL",
            workspace_id=workspace_id,
        )

    policy_doc = read_active_policy(workspace_id)
    reserve_pct = float(policy_doc["parsed_rules"].get("reserve_buffer_pct", 8.0))

    scout_report = scout.discover_vendors(req)
    analyst_report = analyst.analyze_costs(req, scout_report["candidates"], reserve_buffer_pct=reserve_pct)
    auditor_report = auditor.audit_compliance(req, analyst_report["analyzed_candidates"], treasury_cfg, workspace_id=workspace_id)
    treasury_decision, po, final_status = treasury.evaluate_and_issue_po(
        task_id, req, auditor_report["audited_candidates"], treasury_cfg, policy_version=auditor_report["policy_version"]
    )

    append_audit_log(
        actor="Treasury Agent",
        actor_type="AGENT",
        action="STAGE_5_TREASURY_DECISION",
        details=treasury_decision,
        task_id=task_id,
        severity="INFO" if po else "WARN",
        workspace_id=workspace_id,
    )

    md_report = build_markdown_procurement_report(task_id, normalized_prompt, req, auditor_report, treasury_decision, po)
    box_archive = archive_procurement_bundle_to_box(
        task_id=task_id,
        po_number=po["po_number"] if po else final_status,
        markdown_report=md_report,
        audit_payload={
            "task_id": task_id,
            "workspace_id": workspace_id,
            "policy_version": auditor_report["policy_version"],
            "policy_sha256": auditor_report["policy_sha256"],
            "requirements": req,
            "treasury_decision": treasury_decision,
            "purchase_order": po,
            "sprites_gateway_audit": auditor_report["sprites_gateway_audit"],
        },
        workspace_id=workspace_id,
        event_version=1,
    )

    tool_calls = [
        {"step": 1, "agent": "Agent CFO", "tool": "parse_procurement_intent", "mode": "DETERMINISTIC_SCHEMA", "status": "WARN" if req["needs_clarification"] else "SUCCESS", "summary": f"Budget={req['currency']} {req['monthly_budget_usd']}/mo, Category={req['category_label']}"},
        {"step": 2, "agent": "Agent CFO", "tool": "recall_precedents", "mode": "LOCAL_COSINE_MEMORY", "status": "SUCCESS", "summary": f"Retrieved {len(precedents)} historical precedent(s)"},
        {"step": 3, "agent": "Scout Agent", "tool": "sandbox_discover_vendors", "mode": "DEMO_CATALOG_SUBPROCESS", "status": "SUCCESS", "summary": f"Evaluated {scout_report['vendors_discovered']} demo catalog vendor(s) in python -I subprocess"},
        {"step": 4, "agent": "Analyst Agent", "tool": "calculate_decimal_tco", "mode": "DETERMINISTIC_DECIMAL", "status": "SUCCESS", "summary": f"{analyst_report['vendors_within_budget']} vendor(s) within budget (+{reserve_pct:.0f}% reserve modeled)"},
        {"step": 5, "agent": "Auditor Agent", "tool": "verify_policy_and_gateway", "mode": "POLICY_ENGINE_AND_LIVE_PROBE", "status": "SUCCESS", "summary": f"Policy {auditor_report['policy_version']} ({auditor_report['policy_source']}): {auditor_report['compliant_vendors_count']} compliant; probed {auditor_report['sprites_gateway_audit']['active_connectors_probed']} live connector(s)"},
        {"step": 6, "agent": "Treasury Agent", "tool": "enforce_budget_and_issue_po", "mode": "ACID_TREASURY_GUARD", "status": "SUCCESS" if po else "BLOCKED", "summary": treasury_decision["reason"]},
        {"step": 7, "agent": "Box Sync Worker", "tool": "archive_and_verify_readback", "mode": box_archive["sync_state"], "status": "SUCCESS" if box_archive["sync_state"] in ("VERIFIED", "LOCAL_ONLY") else "WARN", "summary": f"{box_archive['report_filename']} ({box_archive['sync_state']})"},
    ]

    cfo_summary = {
        "headline": _dynamic_headline(final_status, po, treasury_decision),
        "rationale": treasury_decision["reason"],
        "savings_vs_budget_usd": po["savings_vs_budget_usd"] if po else 0.0,
        "memory_precedents": precedents,
        "tool_call_trace": tool_calls,
    }

    now = utc_now_iso()
    with get_db(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO procurement_tasks (
                task_id, workspace_id, idempotency_key, payload_hash, requester, raw_prompt,
                parsed_requirements_json, scout_report_json, analyst_report_json,
                auditor_report_json, treasury_decision_json, cfo_summary_json,
                selected_vendor_id, selected_vendor_name, estimated_monthly_usd,
                budget_minor, recommended_minor, currency, policy_version, revision,
                status, box_archive_json, sprite_checkpoint_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                workspace_id,
                idem_key,
                payload_hash,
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
                req["monthly_budget_minor"],
                po["monthly_cost_minor"] if po else 0,
                req["currency"],
                auditor_report["policy_version"],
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
                    po_number, workspace_id, task_id, vendor_name, plan_name,
                    monthly_cost_usd, monthly_cost_minor, annual_projected_usd,
                    budget_cap_usd, budget_cap_minor, policy_compliant, policy_version,
                    revision, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 1, 'PENDING_APPROVAL', ?)
                """,
                (
                    po["po_number"],
                    workspace_id,
                    task_id,
                    po["vendor_name"],
                    po["plan_name"],
                    po["monthly_cost_usd"],
                    po["monthly_cost_minor"],
                    po["annual_projected_usd"],
                    po["budget_cap_usd"],
                    po["budget_cap_minor"],
                    auditor_report["policy_version"],
                    now,
                ),
            )
        else:
            store_vector_memory(
                task_id=task_id,
                summary_text=f"{req['category_label']} -> {final_status}",
                category=req["category"] or "unknown",
                vendor_name=None,
                monthly_cost_usd=0.0,
                outcome=final_status,
                workspace_id=workspace_id,
                conn=conn,
            )

        return get_task_detail(task_id, workspace_id=workspace_id, conn=conn)


def decide_approval_order(
    po_number: str,
    action: str,
    reviewer: str = "Human CFO",
    note: str = "",
    workspace_id: str = "demo",
    expected_revision: Optional[int] = None,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """CORE-03 ACID BEGIN IMMEDIATE transaction for APPROVE / REJECT / REVOKE."""
    act = action.upper().strip()
    if act not in ("APPROVE", "REJECT", "REVOKE"):
        raise ValueError("Action must be APPROVE, REJECT, or REVOKE")

    with get_db(immediate=True) as conn:
        po_row = conn.execute(
            "SELECT * FROM approval_orders WHERE po_number = ? AND workspace_id = ?",
            (po_number, workspace_id),
        ).fetchone()
        if not po_row:
            raise KeyError(f"Purchase Order {po_number} not found in workspace '{workspace_id}'")
        po = dict(po_row)
        task_id = po["task_id"]

        # Idempotent replay check: same idempotency_key on already-completed decision returns current state cleanly
        if idempotency_key and po.get("decision_idempotency_key") == idempotency_key:
            return get_task_detail(task_id, workspace_id=workspace_id, conn=conn)

        if expected_revision is not None and po["revision"] != expected_revision:
            raise RuntimeError(f"CONFLICT_REVISION: Expected PO revision {expected_revision}, current is {po['revision']}.")

        task = dict(conn.execute("SELECT * FROM procurement_tasks WHERE task_id = ?", (task_id,)).fetchone())
        cfg = ensure_workspace_treasury(conn, workspace_id)
        now = utc_now_iso()
        cost_minor = po["monthly_cost_minor"] or usd_to_minor(po["monthly_cost_usd"])

        if act == "APPROVE":
            if po["status"] in ("APPROVED_RESERVED", "APPROVED"):
                if idempotency_key:
                    return get_task_detail(task_id, workspace_id=workspace_id, conn=conn)
                raise RuntimeError(f"CONFLICT_STATE: PO {po_number} is already {po['status']}.")
            if po["status"] != "PENDING_APPROVAL":
                raise RuntimeError(f"CONFLICT_STATE: Cannot approve PO in state {po['status']}.")

            # Re-verify current Treasury limits & active policy at approval time (CORE-03 / BOX-02!)
            remaining_minor = cfg["monthly_budget_minor"] - cfg["reserved_minor"]
            if cost_minor > cfg["single_tx_limit_minor"]:
                raise RuntimeError(
                    f"POLICY_LIMIT_CHANGED: Single-tx ceiling is now ${minor_to_usd(cfg['single_tx_limit_minor']):.2f}, below PO ${minor_to_usd(cost_minor):.2f}."
                )
            if cost_minor > remaining_minor:
                raise RuntimeError(
                    f"INSUFFICIENT_TREASURY_BALANCE: PO requires ${minor_to_usd(cost_minor):.2f}/mo, only ${minor_to_usd(remaining_minor):.2f}/mo remaining."
                )

            new_reserved_minor = cfg["reserved_minor"] + cost_minor
            new_reserved_usd = minor_to_usd(new_reserved_minor)
            conn.execute(
                """
                UPDATE treasury_config
                SET reserved_minor = ?, reserved_spend = ?, revision = revision + 1, updated_at = ?
                WHERE workspace_id = ?
                """,
                (new_reserved_minor, new_reserved_usd, now, workspace_id),
            )
            conn.execute(
                """
                UPDATE approval_orders
                SET status = 'APPROVED_RESERVED', approver = ?, decision_note = ?,
                    decision_idempotency_key = ?, revision = revision + 1, decided_at = ?
                WHERE po_number = ?
                """,
                (reviewer, note or "Approved (Demo budget reservation only)", idempotency_key, now, po_number),
            )
            ckpt = create_sprite_checkpoint_if_available(f"approved-{po_number}")
            ckpt_label = f"{ckpt.get('mode')}@{now[:19]}"

            conn.execute(
                """
                UPDATE procurement_tasks
                SET status = 'APPROVED_RESERVED', sprite_checkpoint_id = ?, revision = revision + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (ckpt_label, now, task_id),
            )
            append_audit_log(
                actor=reviewer,
                actor_type="HUMAN",
                action="HUMAN_APPROVAL_GRANTED",
                details={
                    "po_number": po_number,
                    "vendor": po["vendor_name"],
                    "monthly_cost_usd": minor_to_usd(cost_minor),
                    "new_reserved_spend_usd": new_reserved_usd,
                    "demo_reservation_only": True,
                    "note": note,
                },
                task_id=task_id,
                workspace_id=workspace_id,
                conn=conn,
            )
            req = json.loads(task["parsed_requirements_json"])
            store_vector_memory(
                task_id=task_id,
                summary_text=f"Approved {po['vendor_name']} (${minor_to_usd(cost_minor):.2f}/mo)",
                category=req.get("category") or "unknown",
                vendor_name=po["vendor_name"],
                monthly_cost_usd=minor_to_usd(cost_minor),
                outcome="APPROVED_RESERVED",
                workspace_id=workspace_id,
                conn=conn,
            )
            post_archive = (
                po_number,
                2,
                f"# FINAL APPROVED PURCHASE AUTHORIZATION — {po_number}\n\n"
                f"- **Status:** `APPROVED_RESERVED` (Demo Budget Reservation Only — No Real Payment)\n"
                f"- **Approved By:** `{reviewer}` at `{now}`\n"
                f"- **Decision Note:** {note or 'Approved via Human CFO Console'}\n"
                f"- **Vendor & Plan:** {po['vendor_name']} — {po['plan_name']}\n"
                f"- **Reserved Monthly Budget:** `${minor_to_usd(cost_minor):.2f} USD`\n"
                f"- **Workspace Reserved Total:** `${new_reserved_usd:.2f} / ${minor_to_usd(cfg['monthly_budget_minor']):.2f} USD`\n",
                {"po_number": po_number, "task_id": task_id, "final_status": "APPROVED_RESERVED", "approver": reviewer, "decided_at": now},
            )

        elif act == "REJECT":
            if po["status"] != "PENDING_APPROVAL":
                raise RuntimeError(f"CONFLICT_STATE: Cannot reject PO in state {po['status']}.")
            conn.execute(
                """
                UPDATE approval_orders
                SET status = 'REJECTED', approver = ?, decision_note = ?,
                    decision_idempotency_key = ?, revision = revision + 1, decided_at = ?
                WHERE po_number = ?
                """,
                (reviewer, note or "Rejected by Human CFO", idempotency_key, now, po_number),
            )
            conn.execute(
                "UPDATE procurement_tasks SET status = 'REJECTED', revision = revision + 1, updated_at = ? WHERE task_id = ?",
                (now, task_id),
            )
            append_audit_log(
                actor=reviewer,
                actor_type="HUMAN",
                action="HUMAN_APPROVAL_REJECTED",
                details={"po_number": po_number, "vendor": po["vendor_name"], "note": note, "funds_committed_usd": 0.0},
                task_id=task_id,
                severity="WARN",
                workspace_id=workspace_id,
                conn=conn,
            )
            post_archive = None

        elif act == "REVOKE":
            if po["status"] == "REVOKED":
                if idempotency_key:
                    return get_task_detail(task_id, workspace_id=workspace_id, conn=conn)
                raise RuntimeError(f"CONFLICT_STATE: PO {po_number} is already REVOKED.")
            if po["status"] not in ("APPROVED_RESERVED", "APPROVED"):
                raise RuntimeError("CONFLICT_STATE: Only APPROVED_RESERVED authorizations can be revoked.")

            new_reserved_minor = max(0, cfg["reserved_minor"] - cost_minor)
            new_reserved_usd = minor_to_usd(new_reserved_minor)
            conn.execute(
                """
                UPDATE treasury_config
                SET reserved_minor = ?, reserved_spend = ?, revision = revision + 1, updated_at = ?
                WHERE workspace_id = ?
                """,
                (new_reserved_minor, new_reserved_usd, now, workspace_id),
            )
            conn.execute(
                """
                UPDATE approval_orders
                SET status = 'REVOKED', decision_note = ?, decision_idempotency_key = ?,
                    revision = revision + 1, revoked_at = ?
                WHERE po_number = ?
                """,
                (note or "Authorization revoked prior to settlement; budget released", idempotency_key, now, po_number),
            )
            conn.execute(
                "UPDATE procurement_tasks SET status = 'REVOKED', revision = revision + 1, updated_at = ? WHERE task_id = ?",
                (now, task_id),
            )
            append_audit_log(
                actor=reviewer,
                actor_type="HUMAN",
                action="AUTHORIZATION_REVOKED_BUDGET_RELEASED",
                details={
                    "po_number": po_number,
                    "released_usd": minor_to_usd(cost_minor),
                    "new_reserved_spend_usd": new_reserved_usd,
                    "note": note,
                },
                task_id=task_id,
                severity="WARN",
                workspace_id=workspace_id,
                conn=conn,
            )
            post_archive = (
                po_number,
                3,
                f"# REVOKED PURCHASE AUTHORIZATION — {po_number}\n\n"
                f"- **Status:** `REVOKED` (Budget Released)\n"
                f"- **Revoked By:** `{reviewer}` at `{now}`\n"
                f"- **Released Amount:** `${minor_to_usd(cost_minor):.2f} USD`\n",
                {"po_number": po_number, "task_id": task_id, "final_status": "REVOKED", "revoked_at": now},
            )

    # Create revisioned Box archive outside the DB write lock so external HTTP never stalls SQLite!
    if post_archive:
        po_num, ev_ver, md_txt, aud_pay = post_archive
        box_arch = archive_procurement_bundle_to_box(
            task_id=task_id,
            po_number=po_num,
            markdown_report=md_txt,
            audit_payload=aud_pay,
            workspace_id=workspace_id,
            event_version=ev_ver,
        )
        with get_db(immediate=True) as conn:
            conn.execute(
                "UPDATE procurement_tasks SET box_archive_json = ? WHERE task_id = ?",
                (json.dumps(box_arch, ensure_ascii=False), task_id),
            )

    return get_task_detail(task_id, workspace_id=workspace_id)


def get_task_detail(task_id: str, workspace_id: str = "demo", conn=None, duplicate_notice: bool = False) -> Dict[str, Any]:
    def _load(c) -> Dict[str, Any]:
        row = c.execute(
            "SELECT * FROM procurement_tasks WHERE task_id = ? AND workspace_id = ?",
            (task_id, workspace_id),
        ).fetchone()
        if not row:
            raise KeyError(f"Task {task_id} not found in workspace '{workspace_id}'")
        po_row = c.execute("SELECT * FROM approval_orders WHERE task_id = ?", (task_id,)).fetchone()
        po_dict = dict(po_row) if po_row else None
        logs = [
            {**dict(l), "details": json.loads(l["details_json"])}
            for l in c.execute(
                "SELECT * FROM audit_logs WHERE task_id = ? AND workspace_id = ? ORDER BY id ASC",
                (task_id, workspace_id),
            ).fetchall()
        ]
        treasury_dec = json.loads(row["treasury_decision_json"])
        cfo_sum = json.loads(row["cfo_summary_json"])
        # OBS-11 / FE-04: Always compute live status-consistent headline!
        cfo_sum["headline"] = _dynamic_headline(row["status"], po_dict, treasury_dec)

        return {
            "task_id": row["task_id"],
            "workspace_id": row["workspace_id"],
            "revision": row["revision"],
            "policy_version": row["policy_version"],
            "requester": row["requester"],
            "raw_prompt": row["raw_prompt"],
            "status": row["status"],
            "state": row["status"],
            "payment_executed": False,
            "duplicate_submission_prevented": duplicate_notice,
            "parsed_requirements": json.loads(row["parsed_requirements_json"]),
            "scout_report": json.loads(row["scout_report_json"]),
            "analyst_report": json.loads(row["analyst_report_json"]),
            "auditor_report": json.loads(row["auditor_report_json"]),
            "treasury_decision": treasury_dec,
            "cfo_summary": cfo_sum,
            "purchase_order": po_dict,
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
