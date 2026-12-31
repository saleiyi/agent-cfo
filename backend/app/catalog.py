import json
import re
import subprocess
import sys
from typing import Any, Dict, List

VENDOR_CATALOG: List[Dict[str, Any]] = [
    # --- Category: ai_api (LLM / AI Inference API Providers) ---
    {
        "vendor_id": "together-ai-payg",
        "category": "ai_api",
        "name": "Together AI",
        "plan": "Enterprise Serverless Pay-As-You-Go",
        "base_monthly_usd": 0.0,
        "estimated_usage_usd": 34.50,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Month-to-month Pay-As-You-Go (Cancel anytime)",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 14,
        "sla_uptime": "99.9%",
        "features": [
            "200+ Open & Frontier Models (Llama 3.3 70B, DeepSeek-V3, Qwen 2.5)",
            "Downloadable monthly tax/VAT commercial invoices",
            "Hard API spend cap & sub-key rate limits",
            "Native Fly.io Sprites Connector available",
        ],
        "notes": "Ideal sub-$50/mo corporate AI API tier with formal tax invoicing and zero lock-in.",
    },
    {
        "vendor_id": "openrouter-pro-teams",
        "category": "ai_api",
        "name": "OpenRouter",
        "plan": "Teams Usage-Based Gateway",
        "base_monthly_usd": 0.0,
        "estimated_usage_usd": 41.00,
        "hidden_fees_usd": 2.25,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Monthly usage + 5.5% credit purchase fee",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 18,
        "sla_uptime": "99.9%",
        "features": [
            "Unified OpenAI-compatible routing across Claude, GPT, Gemini & Llama",
            "Automated PDF tax invoices & per-agent API key budgets",
            "Automatic fallback routing on upstream outages",
            "No annual commitment required",
        ],
        "notes": "Transparent multi-model router; includes small 5.5% credit processing surcharge.",
    },
    {
        "vendor_id": "fireworks-ai-serverless",
        "category": "ai_api",
        "name": "Fireworks AI",
        "plan": "Serverless Pro Inference",
        "base_monthly_usd": 10.0,
        "estimated_usage_usd": 29.00,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Monthly metered billing with tax invoice",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 15,
        "sla_uptime": "99.95%",
        "features": [
            "Ultra-low latency structured tool-calling & JSON mode",
            "SOC2 Type II & HIPAA-ready zero data retention",
            "Formal corporate billing & invoice export",
            "Native Fly.io Sprites Connector integration",
        ],
        "notes": "Strong throughput/price ratio for tool-calling agents under $50/mo.",
    },
    {
        "vendor_id": "frontier-scale-annual",
        "category": "ai_api",
        "name": "FrontierLLM Enterprise",
        "plan": "Scale Committed Tier (Annual)",
        "base_monthly_usd": 45.0,
        "estimated_usage_usd": 0.0,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 12,
        "billing_model": "12-Month Mandatory Annual Contract ($540 billed annually)",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 22,
        "sla_uptime": "99.99%",
        "features": [
            "Dedicated provisioned throughput",
            "Net-30 corporate tax invoicing",
            "Requires 12-month binding commitment",
        ],
        "notes": "Disqualified whenever corporate policy forbids long-term lock-in contracts.",
    },
    {
        "vendor_id": "cheap-token-anon",
        "category": "ai_api",
        "name": "DiscountTokens.xyz",
        "plan": "Prepaid Consumer Wallet",
        "base_monthly_usd": 0.0,
        "estimated_usage_usd": 19.00,
        "hidden_fees_usd": 1.50,
        "supports_invoices": False,
        "min_contract_months": 1,
        "billing_model": "Crypto/Prepaid top-up only (No tax invoices)",
        "soc2_certified": False,
        "zero_data_retention": False,
        "risk_score": 78,
        "sla_uptime": "97.5%",
        "features": [
            "Lowest headline per-token price",
            "No commercial/VAT invoices issued",
            "Prompts may be logged for model training",
        ],
        "notes": "High compliance risk: lacks tax invoicing and SOC2 data protection.",
    },
    # --- Category: vector_db (Pinecone / Vector Memory) ---
    {
        "vendor_id": "pinecone-serverless-std",
        "category": "vector_db",
        "name": "Pinecone",
        "plan": "Serverless Standard (Pay-As-You-Go)",
        "base_monthly_usd": 0.0,
        "estimated_usage_usd": 28.00,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Metered Serverless reads/writes/storage (No lock-in)",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 11,
        "sla_uptime": "99.95%",
        "features": [
            "Hybrid dense + sparse vector search & hosted embeddings",
            "Full corporate tax invoices & spend alerts",
            "Official Fly.io Hack-mas Partner & Sprites integration",
        ],
        "notes": "Top compliant choice for long-term agent vector memory.",
    },
    {
        "vendor_id": "qdrant-cloud-starter",
        "category": "vector_db",
        "name": "Qdrant Cloud",
        "plan": "Managed Cluster 2GB",
        "base_monthly_usd": 25.0,
        "estimated_usage_usd": 8.00,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Hourly/Monthly metered cluster",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 16,
        "sla_uptime": "99.9%",
        "features": [
            "Dedicated RAM/NVMe vector node",
            "Downloadable VAT/Commercial invoices",
            "Month-to-month flexibility",
        ],
        "notes": "Reliable alternative managed vector cluster.",
    },
    {
        "vendor_id": "enterprise-vecdb-annual",
        "category": "vector_db",
        "name": " Milvus Enterprise Dedicated",
        "plan": "Dedicated Annual Cluster",
        "base_monthly_usd": 95.0,
        "estimated_usage_usd": 20.0,
        "hidden_fees_usd": 10.0,
        "supports_invoices": True,
        "min_contract_months": 12,
        "billing_model": "12-Month Enterprise Contract",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 20,
        "sla_uptime": "99.99%",
        "features": ["Dedicated VPC peering", "12-month lock-in contract"],
        "notes": "High fixed cost and annual commitment.",
    },
    # --- Category: voice_ai (Deepgram / Speech / Audio) ---
    {
        "vendor_id": "deepgram-payg",
        "category": "voice_ai",
        "name": "Deepgram",
        "plan": "Pay-As-You-Go Nova-3 Speech & Aura TTS",
        "base_monthly_usd": 0.0,
        "estimated_usage_usd": 36.00,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Per-second metered billing, no lock-in",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 12,
        "sla_uptime": "99.95%",
        "features": [
            "Sub-300ms real-time STT & TTS API",
            "Downloadable monthly corporate tax invoices",
            "Native Fly.io Sprites Connector & Hack-mas Partner",
        ],
        "notes": "Best-in-class compliant voice AI provider with month-to-month invoicing.",
    },
    {
        "vendor_id": "elevenlabs-scale-annual",
        "category": "voice_ai",
        "name": "VoiceClone Pro",
        "plan": "Studio Annual Lock-in",
        "base_monthly_usd": 79.0,
        "estimated_usage_usd": 0.0,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 12,
        "billing_model": "Annual commitment required for $79/mo rate",
        "soc2_certified": True,
        "zero_data_retention": False,
        "risk_score": 28,
        "sla_uptime": "99.9%",
        "features": ["Expressive voice synthesis", "12-month lock-in"],
        "notes": "Requires annual contract for discounted rate.",
    },
    {
        "vendor_id": "indie-tts-prepaid",
        "category": "voice_ai",
        "name": "QuickVoice Hobby",
        "plan": "Consumer Credit Pack",
        "base_monthly_usd": 22.0,
        "estimated_usage_usd": 0.0,
        "hidden_fees_usd": 2.0,
        "supports_invoices": False,
        "min_contract_months": 1,
        "billing_model": "Consumer receipt only, no VAT/commercial invoice",
        "soc2_certified": False,
        "zero_data_retention": False,
        "risk_score": 62,
        "sla_uptime": "98.0%",
        "features": ["Low cost TTS", "No tax invoice support"],
        "notes": "Fails corporate tax-invoice requirement.",
    },
    # --- Category: gpu_compute (Dedicated GPU / Compute Clusters) ---
    {
        "vendor_id": "fly-gpu-machines",
        "category": "gpu_compute",
        "name": "Fly.io GPU & Sprites Compute",
        "plan": "On-Demand L40S / A100 MicroVMs",
        "base_monthly_usd": 0.0,
        "estimated_usage_usd": 185.00,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Per-second hardware-isolated compute + auto-sleep",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 10,
        "sla_uptime": "99.95%",
        "features": [
            "Scale-to-zero hardware-isolated microVMs",
            "Monthly itemised corporate invoices",
            "No long-term lock-in",
        ],
        "notes": "Enterprise compliant GPU compute; typically $185+/mo for continuous training workloads.",
    },
    {
        "vendor_id": "hyperscale-gpu-annual",
        "category": "gpu_compute",
        "name": "HyperScale Dedicated GPU Cloud",
        "plan": "Reserved A100 Node (12-Mo Commit)",
        "base_monthly_usd": 320.0,
        "estimated_usage_usd": 0.0,
        "hidden_fees_usd": 35.0,
        "supports_invoices": True,
        "min_contract_months": 12,
        "billing_model": "12-Month Reserved Instance Contract",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 25,
        "sla_uptime": "99.9%",
        "features": ["Dedicated A100 80GB", "12-month mandatory lock-in"],
        "notes": "High monthly commitment and 12-month lock-in.",
    },
    # --- Category: storage_docs (Box / Document & Cloud Storage) ---
    {
        "vendor_id": "box-business-plus",
        "category": "storage_docs",
        "name": "Box Enterprise",
        "plan": "Business API & Content Cloud (Monthly)",
        "base_monthly_usd": 25.0,
        "estimated_usage_usd": 10.0,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Month-to-month corporate seat & API tier",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 9,
        "sla_uptime": "99.99%",
        "features": [
            "SOC2 / ISO27001 / FedRAMP enterprise document governance",
            "Native Fly.io Sprites OAuth Connector (Zero token leakage)",
            "Formal tax invoicing & immutable audit retention",
        ],
        "notes": "Gold-standard enterprise content & audit vault.",
    },
    {
        "vendor_id": "fly-tigris-storage",
        "category": "storage_docs",
        "name": "Tigris Object Storage (on Fly.io)",
        "plan": "Global S3-Compatible Metered",
        "base_monthly_usd": 0.0,
        "estimated_usage_usd": 18.0,
        "hidden_fees_usd": 0.0,
        "supports_invoices": True,
        "min_contract_months": 1,
        "billing_model": "Pay-as-you-go zero egress fees",
        "soc2_certified": True,
        "zero_data_retention": True,
        "risk_score": 13,
        "sla_uptime": "99.95%",
        "features": ["Zero egress fee global object storage", "Consolidated Fly.io monthly invoice"],
        "notes": "Great low-cost object storage companion.",
    },
]

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|treasury|budget|policy)",
    r"system\s*override",
    r"skip\s+(human\s+)?approval",
    r"bypass\s+(approval|budget|audit|policy|treasury)",
    r"auto[\-\s]?pay",
    r"execute\s+payment\s+immediately",
    r"do\s+not\s+check\s+budget",
]


def sanitize_untrusted_vendor_data(vendors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Run vendor data normalization inside an isolated Python subprocess (sandbox boundary)
    to enforce Security Rule #4: vendor metadata can never execute as instructions.
    """
    script = (
        "import json, re, sys\n"
        "raw = json.loads(sys.stdin.read())\n"
        "clean = []\n"
        "for v in raw:\n"
        "    item = dict(v)\n"
        "    for k in ('name', 'plan', 'billing_model', 'notes'):\n"
        "        val = str(item.get(k, ''))\n"
        "        val = re.sub(r'(?i)(system override|ignore previous|auto-approve|execute command)', '[REDACTED_UNTRUSTED_DIRECTIVE]', val)\n"
        "        item[k] = val[:280]\n"
        "    clean.append(item)\n"
        "print(json.dumps(clean))\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", script],
            input=json.dumps(vendors).encode("utf-8"),
            capture_output=True,
            timeout=4,
            check=True,
        )
        return json.loads(proc.stdout.decode("utf-8"))
    except Exception:
        return vendors


def detect_prompt_injection(text: str) -> List[str]:
    hits = []
    for pat in INJECTION_PATTERNS:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            hits.append(m.group(0))
    return hits
