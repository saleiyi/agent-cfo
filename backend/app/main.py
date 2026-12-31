import csv
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agents import (
    decide_approval_order,
    extract_and_audit_invoice,
    get_task_detail,
    run_procurement_workflow,
    search_vector_memory,
)
from .database import append_audit_log, get_db, init_db, utc_now_iso, verify_audit_chain
from .sprites_bridge import (
    ARCHIVES_DIR,
    get_sprite_runtime_info,
    list_box_vault_files,
    list_sprites_connectors,
    probe_live_connector_audit,
    read_active_policy,
    save_policy_content,
)

app = FastAPI(
    title="Agent CFO — Your AI's Financial Guardian",
    description="Multi-Agent Autonomous Procurement & Financial Governance Platform on Fly.io Sprites + Box",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ProcurementRequest(BaseModel):
    prompt: str = Field(..., min_length=5, max_length=2000)
    requester: str = Field(default="Enterprise Admin")
    force_rerun: bool = Field(default=False)


class ApprovalDecisionRequest(BaseModel):
    action: str = Field(..., description="APPROVE | REJECT | REVOKE")
    reviewer: str = Field(default="Human CFO (fanpuchi@gmail.com)")
    note: str = Field(default="")


class BudgetUpdateRequest(BaseModel):
    monthly_budget_limit: float = Field(..., ge=10.0, le=100000.0)
    single_tx_limit: float = Field(..., ge=5.0, le=50000.0)


class PolicyUpdateRequest(BaseModel):
    content: str = Field(..., min_length=40)


class InvoiceExtractRequest(BaseModel):
    invoice_text: str = Field(..., min_length=20)


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    with get_db() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM procurement_tasks").fetchone()["c"]
    if cnt == 0:
        # Seed the flagship Section VI demonstration task so judges immediately see a rich live state
        # while also being able to run fresh prompts, approve/reject/revoke, or reset!
        run_procurement_workflow(
            prompt="Find an AI API provider for my company. The monthly budget is $50. I require invoices and do not accept long-term contracts.",
            requester="Flagship Demo Seed",
            force_rerun=True,
        )


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "Agent CFO",
        "tagline": "Your AI Can Spend. Agent CFO Makes Sure It Spends Wisely.",
        "runtime": get_sprite_runtime_info(),
        "audit_chain": verify_audit_chain(),
    }


@app.get("/api/dashboard")
def get_dashboard_overview() -> Dict[str, Any]:
    with get_db() as conn:
        cfg = dict(conn.execute("SELECT * FROM treasury_config WHERE id = 1").fetchone())
        agents = [dict(r) for r in conn.execute("SELECT * FROM agent_permissions ORDER BY agent_id").fetchall()]
        tasks_rows = conn.execute(
            "SELECT task_id, requester, raw_prompt, selected_vendor_name, estimated_monthly_usd, status, created_at, updated_at FROM procurement_tasks ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
        pos_rows = conn.execute("SELECT * FROM approval_orders ORDER BY created_at DESC LIMIT 30").fetchall()
        logs_rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 60").fetchall()
        mem_rows = conn.execute("SELECT * FROM memory_entries ORDER BY id DESC LIMIT 15").fetchall()

    remaining = round(cfg["monthly_budget_limit"] - cfg["reserved_spend"], 2)
    return {
        "treasury": {
            **cfg,
            "remaining_budget_usd": remaining,
            "utilization_pct": round((cfg["reserved_spend"] / max(cfg["monthly_budget_limit"], 1.0)) * 100.0, 1),
        },
        "agent_permissions": agents,
        "tasks": [dict(r) for r in tasks_rows],
        "purchase_orders": [dict(r) for r in pos_rows],
        "audit_logs": [
            {
                **dict(r),
                "details": json.loads(r["details_json"]),
            }
            for r in logs_rows
        ],
        "audit_integrity": verify_audit_chain(),
        "memory_entries": [dict(r) for r in mem_rows],
        "runtime": get_sprite_runtime_info(),
        "connectors": list_sprites_connectors(),
        "box_vault": list_box_vault_files(),
    }


@app.post("/api/procure")
def create_procurement_task(body: ProcurementRequest) -> Dict[str, Any]:
    return run_procurement_workflow(
        prompt=body.prompt,
        requester=body.requester,
        force_rerun=body.force_rerun,
    )


@app.get("/api/tasks/{task_id}")
def read_task(task_id: str) -> Dict[str, Any]:
    try:
        return get_task_detail(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/orders/{po_number}/decide")
def decide_order(po_number: str, body: ApprovalDecisionRequest) -> Dict[str, Any]:
    try:
        return decide_approval_order(
            po_number=po_number,
            action=body.action,
            reviewer=body.reviewer,
            note=body.note,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/treasury/config")
def update_treasury_config(body: BudgetUpdateRequest) -> Dict[str, Any]:
    now = utc_now_iso()
    with get_db() as conn:
        conn.execute(
            """
            UPDATE treasury_config
            SET monthly_budget_limit = ?, single_tx_limit = ?, updated_at = ?
            WHERE id = 1
            """,
            (body.monthly_budget_limit, body.single_tx_limit, now),
        )
        append_audit_log(
            actor="Human CFO",
            action="TREASURY_LIMITS_UPDATED",
            details={
                "monthly_budget_limit": body.monthly_budget_limit,
                "single_tx_limit": body.single_tx_limit,
            },
            conn=conn,
        )
        cfg = dict(conn.execute("SELECT * FROM treasury_config WHERE id = 1").fetchone())
    return cfg


@app.get("/api/sprites/probe")
def trigger_sprites_connector_probe() -> Dict[str, Any]:
    res = probe_live_connector_audit()
    append_audit_log(
        actor="Auditor Agent",
        action="MANUAL_SPRITES_GATEWAY_PROBE",
        details=res,
    )
    return res


@app.get("/api/box/policy")
def get_box_policy() -> Dict[str, Any]:
    return read_active_policy()


@app.post("/api/box/policy")
def update_box_policy(body: PolicyUpdateRequest) -> Dict[str, Any]:
    pol = save_policy_content(body.content)
    append_audit_log(
        actor="Human CFO",
        action="BOX_POLICY_UPDATED",
        details={"document_id": pol["document_id"], "length": len(body.content)},
    )
    return pol


@app.get("/api/box/archives/{filename}")
def download_box_archive(filename: str):
    safe_name = Path(filename).name
    target = ARCHIVES_DIR / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="Archive file not found")
    media = "application/json" if safe_name.endswith(".json") else "text/markdown; charset=utf-8"
    return FileResponse(str(target), media_type=media, filename=safe_name)


@app.post("/api/invoices/extract")
def extract_invoice_endpoint(body: InvoiceExtractRequest) -> Dict[str, Any]:
    return extract_and_audit_invoice(body.invoice_text)


@app.get("/api/memory/search")
def search_memory_endpoint(q: str = "AI API") -> Dict[str, Any]:
    return {"query": q, "results": search_vector_memory(q, top_k=5)}


@app.get("/api/reports/export.csv")
def export_financial_audit_csv():
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT po_number, task_id, vendor_name, plan_name, monthly_cost_usd,
                   annual_projected_usd, budget_cap_usd, status, approver, decision_note, created_at, decided_at
            FROM approval_orders ORDER BY created_at DESC
            """
        ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "PO_Number",
            "Task_ID",
            "Vendor",
            "Plan",
            "Monthly_USD",
            "Annual_Projected_USD",
            "Request_Budget_Cap_USD",
            "Status",
            "Approver",
            "Decision_Note",
            "Created_At",
            "Decided_At",
        ]
    )
    for r in rows:
        writer.writerow([r[k] for k in r.keys()])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="agent_cfo_financial_ledger.csv"'},
    )


# Serve Next.js static export (`frontend/out`) when built
STATIC_OUT_DIR = Path(__file__).resolve().parent.parent.parent / "frontend" / "out"
if STATIC_OUT_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_OUT_DIR), html=True), name="frontend")
else:
    @app.get("/")
    def root_fallback():
        return PlainTextResponse("Agent CFO API is running. Build frontend/out to serve Next.js UI.")
