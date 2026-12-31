import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agents import (
    decide_approval_order,
    get_task_detail,
    run_procurement_workflow,
    search_vector_memory,
)
from .auth import ActorContext, get_actor_context, require_permission
from .database import (
    append_audit_log,
    ensure_workspace_treasury,
    get_db,
    init_db,
    minor_to_usd,
    usd_to_minor,
    utc_now_iso,
    verify_audit_chain,
)
from .invoice_engine import parse_and_audit_invoice
from .sprites_bridge import (
    ARCHIVES_DIR,
    fetch_invoice_file_from_box,
    get_sprite_runtime_info,
    import_policy_from_box,
    list_box_vault_files,
    list_sprites_connectors,
    probe_box_connector,
    probe_live_connector_audit,
    read_active_policy,
    save_policy_version,
    sync_artifact_to_box,
)

app = FastAPI(
    title="Agent CFO — Your AI's Financial Guardian",
    description="V1.1 Multi-Agent Autonomous Procurement, Box Vault & Financial Governance Platform on Fly.io Sprites",
    version="1.1.0",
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
    idempotency_key: Optional[str] = Field(default=None)


class ApprovalDecisionRequest(BaseModel):
    action: str = Field(..., description="APPROVE | REJECT | REVOKE")
    reviewer: str = Field(default="Human CFO")
    note: str = Field(default="")
    expected_revision: Optional[int] = Field(default=None)
    idempotency_key: Optional[str] = Field(default=None)


class BudgetUpdateRequest(BaseModel):
    monthly_budget_limit: float = Field(..., ge=1.0, le=100000.0)
    single_tx_limit: float = Field(..., ge=1.0, le=50000.0)
    reason: str = Field(default="Admin treasury cap update")


class PolicyUpdateRequest(BaseModel):
    content: str = Field(..., min_length=20)


class BoxFileImportRequest(BaseModel):
    file_id: str = Field(..., min_length=1, max_length=128)


class InvoiceExtractRequest(BaseModel):
    invoice_text: str = Field(..., min_length=10)
    filename: Optional[str] = Field(default=None)


def _csv_safe(val: Any) -> Any:
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    with get_db() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM procurement_tasks WHERE workspace_id = 'demo'").fetchone()["c"]
    if cnt == 0:
        run_procurement_workflow(
            prompt="Find an AI API provider for my company. The monthly budget is $50. I require invoices and do not accept long-term contracts.",
            requester="Flagship Demo Seed",
            force_rerun=True,
            workspace_id="demo",
        )


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "version": "1.1.0",
        "service": "Agent CFO",
        "tagline": "Your AI Can Spend. Agent CFO Makes Sure It Spends Wisely.",
        "runtime": get_sprite_runtime_info(),
        "audit_chain": verify_audit_chain(),
    }


@app.get("/api/dashboard")
def get_dashboard_overview(actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "workspace:read")
    ws = actor.workspace_id
    with get_db() as conn:
        cfg = ensure_workspace_treasury(conn, ws)
        agents = [dict(r) for r in conn.execute("SELECT * FROM agent_permissions ORDER BY agent_id").fetchall()]
        tasks_rows = conn.execute(
            """
            SELECT task_id, requester, raw_prompt, selected_vendor_name, estimated_monthly_usd,
                   status, policy_version, revision, created_at, updated_at
            FROM procurement_tasks WHERE workspace_id = ? ORDER BY created_at DESC LIMIT 30
            """,
            (ws,),
        ).fetchall()
        pos_rows = conn.execute(
            "SELECT * FROM approval_orders WHERE workspace_id = ? ORDER BY created_at DESC LIMIT 30",
            (ws,),
        ).fetchall()
        pending_minor_row = conn.execute(
            "SELECT COALESCE(SUM(monthly_cost_minor), 0) AS s FROM approval_orders WHERE workspace_id = ? AND status = 'PENDING_APPROVAL'",
            (ws,),
        ).fetchone()
        logs_rows = conn.execute(
            "SELECT * FROM audit_logs WHERE workspace_id = ? ORDER BY id DESC LIMIT 80",
            (ws,),
        ).fetchall()
        mem_rows = conn.execute(
            "SELECT * FROM memory_entries WHERE workspace_id = ? ORDER BY id DESC LIMIT 15",
            (ws,),
        ).fetchall()
        inv_rows = conn.execute(
            "SELECT invoice_id, invoice_number, vendor_name, currency, total_minor, extraction_status, audit_verdict, source, box_file_id, created_at FROM invoices WHERE workspace_id = ? ORDER BY created_at DESC LIMIT 15",
            (ws,),
        ).fetchall()

    remaining_minor = cfg["monthly_budget_minor"] - cfg["reserved_minor"]
    pending_minor = pending_minor_row["s"] if pending_minor_row else 0
    return {
        "actor": {
            "workspace_id": actor.workspace_id,
            "role": actor.role,
            "actor_id": actor.actor_id,
            "is_demo_workspace": actor.is_demo_workspace,
        },
        "treasury": {
            **cfg,
            "monthly_budget_limit": minor_to_usd(cfg["monthly_budget_minor"]),
            "single_tx_limit": minor_to_usd(cfg["single_tx_limit_minor"]),
            "reserved_spend": minor_to_usd(cfg["reserved_minor"]),
            "pending_approval_usd": minor_to_usd(pending_minor),
            "remaining_budget_usd": minor_to_usd(remaining_minor),
            "settled_real_usd": 0.0,
            "utilization_pct": round((cfg["reserved_minor"] / max(cfg["monthly_budget_minor"], 1)) * 100.0, 1),
        },
        "agent_permissions": agents,
        "tasks": [dict(r) for r in tasks_rows],
        "purchase_orders": [dict(r) for r in pos_rows],
        "recent_invoices": [dict(r) for r in inv_rows],
        "audit_logs": [{**dict(r), "details": json.loads(r["details_json"])} for r in logs_rows],
        "audit_integrity": verify_audit_chain(),
        "memory_entries": [dict(r) for r in mem_rows],
        "runtime": get_sprite_runtime_info(),
        "connectors": list_sprites_connectors(include_internal_urls=(actor.role == "ADMIN")),
        "box_vault": list_box_vault_files(ws),
    }


@app.post("/api/procure")
def create_procurement_task(body: ProcurementRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "procure:create")
    try:
        return run_procurement_workflow(
            prompt=body.prompt,
            requester=body.requester or actor.actor_id,
            force_rerun=body.force_rerun,
            workspace_id=actor.workspace_id,
            client_idempotency_key=body.idempotency_key,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail={"code": "IDEMPOTENCY_CONFLICT", "message": str(exc), "retryable": False})


@app.get("/api/tasks/{task_id}")
def read_task(task_id: str, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "workspace:read")
    try:
        return get_task_detail(task_id, workspace_id=actor.workspace_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND", "message": str(exc), "retryable": False})


@app.post("/api/orders/{po_number}/decide")
def decide_order(po_number: str, body: ApprovalDecisionRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "order:decide")
    try:
        return decide_approval_order(
            po_number=po_number,
            action=body.action,
            reviewer=body.reviewer or actor.actor_id,
            note=body.note,
            workspace_id=actor.workspace_id,
            expected_revision=body.expected_revision,
            idempotency_key=body.idempotency_key,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "ORDER_NOT_FOUND", "message": str(exc), "retryable": False})
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail={"code": "STATE_OR_BUDGET_CONFLICT", "message": str(exc), "retryable": False})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "INVALID_ACTION", "message": str(exc), "retryable": False})


def _update_treasury_impl(body: BudgetUpdateRequest, actor: ActorContext) -> Dict[str, Any]:
    require_permission(actor, "treasury:write")
    ws = actor.workspace_id
    new_monthly_minor = usd_to_minor(body.monthly_budget_limit)
    new_single_minor = usd_to_minor(body.single_tx_limit)
    now = utc_now_iso()

    with get_db(immediate=True) as conn:
        cfg = ensure_workspace_treasury(conn, ws)
        if new_monthly_minor < cfg["reserved_minor"]:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BELOW_RESERVED_FLOOR",
                    "message": f"Cannot lower monthly pool (${body.monthly_budget_limit:.2f}) below already reserved spend (${minor_to_usd(cfg['reserved_minor']):.2f}).",
                    "retryable": False,
                },
            )
        conn.execute(
            """
            UPDATE treasury_config
            SET monthly_budget_limit = ?, single_tx_limit = ?,
                monthly_budget_minor = ?, single_tx_limit_minor = ?,
                revision = revision + 1, updated_at = ?
            WHERE workspace_id = ?
            """,
            (
                minor_to_usd(new_monthly_minor),
                minor_to_usd(new_single_minor),
                new_monthly_minor,
                new_single_minor,
                now,
                ws,
            ),
        )
        append_audit_log(
            actor=actor.actor_id,
            actor_type="HUMAN",
            action="TREASURY_LIMITS_UPDATED",
            details={
                "old_monthly_limit": minor_to_usd(cfg["monthly_budget_minor"]),
                "new_monthly_limit": minor_to_usd(new_monthly_minor),
                "old_single_limit": minor_to_usd(cfg["single_tx_limit_minor"]),
                "new_single_limit": minor_to_usd(new_single_minor),
                "reason": body.reason,
            },
            workspace_id=ws,
            conn=conn,
        )
        return ensure_workspace_treasury(conn, ws)


@app.post("/api/treasury/config")
def update_treasury_config(body: BudgetUpdateRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    return _update_treasury_impl(body, actor)


@app.patch("/api/treasury/limits")
def patch_treasury_limits(body: BudgetUpdateRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    return _update_treasury_impl(body, actor)


@app.get("/api/integrations/box/status")
def get_box_integration_status(actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "workspace:read")
    conns = list_sprites_connectors(include_internal_urls=False)
    return {
        "workspace_id": actor.workspace_id,
        "box": conns["box_status"],
        "active_policy": read_active_policy(actor.workspace_id),
    }


@app.post("/api/integrations/box/probe")
def post_box_probe(actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "box:probe")
    return probe_box_connector(workspace_id=actor.workspace_id, actor=actor.actor_id)


@app.get("/api/sprites/probe")
def trigger_sprites_connector_probe(actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "workspace:read")
    res = probe_live_connector_audit()
    append_audit_log(
        actor=actor.actor_id,
        actor_type="HUMAN" if actor.role != "SERVICE_AGENT" else "AGENT",
        action="MANUAL_SPRITES_GATEWAY_PROBE",
        details=res,
        workspace_id=actor.workspace_id,
    )
    return res


@app.get("/api/box/policy")
@app.get("/api/policies/current")
def get_box_policy(actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "workspace:read")
    return read_active_policy(actor.workspace_id)


@app.post("/api/box/policy")
def update_box_policy(body: PolicyUpdateRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "policy:write")
    try:
        return save_policy_version(
            content=body.content,
            workspace_id=actor.workspace_id,
            source="local_demo_vault",
            actor=actor.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "INVALID_POLICY", "message": str(exc), "retryable": False})


@app.post("/api/policies/import")
def import_box_policy_endpoint(body: BoxFileImportRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "box:import")
    try:
        return import_policy_from_box(file_id=body.file_id, workspace_id=actor.workspace_id, actor=actor.actor_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": "BOX_IMPORT_FAILED", "message": str(exc), "retryable": True})


@app.post("/api/invoices/import")
def import_box_invoice_endpoint(body: BoxFileImportRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "box:import")
    try:
        f = fetch_invoice_file_from_box(body.file_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": "BOX_INVOICE_FETCH_FAILED", "message": str(exc), "retryable": True})
    return parse_and_audit_invoice(
        invoice_text=f["content"],
        workspace_id=actor.workspace_id,
        source="box_cloud_gateway",
        filename=f["filename"],
        box_file_id=f["box_file_id"],
        box_file_version=f["box_file_version"],
        actor=actor.actor_id,
    )


@app.post("/api/invoices/extract")
def extract_invoice_endpoint(body: InvoiceExtractRequest, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "invoice:audit")
    return parse_and_audit_invoice(
        invoice_text=body.invoice_text,
        workspace_id=actor.workspace_id,
        source="manual_paste",
        filename=body.filename,
        actor=actor.actor_id,
    )


@app.post("/api/archives/{artifact_id}/retry")
def retry_archive_sync(artifact_id: str, actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "archive:retry")
    try:
        return sync_artifact_to_box(artifact_id=artifact_id, workspace_id=actor.workspace_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "ARTIFACT_NOT_FOUND", "message": str(exc), "retryable": False})


@app.get("/api/box/archives/{filename}")
def download_box_archive(filename: str, actor: ActorContext = Depends(get_actor_context)):
    require_permission(actor, "workspace:read")
    safe_name = Path(filename).name
    with get_db() as conn:
        art = conn.execute("SELECT workspace_id FROM archive_artifacts WHERE local_filename = ?", (safe_name,)).fetchone()
        if art and art["workspace_id"] != actor.workspace_id:
            raise HTTPException(status_code=403, detail={"code": "CROSS_WORKSPACE_FORBIDDEN", "message": "Archive belongs to another workspace.", "retryable": False})
    target = ARCHIVES_DIR / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="Archive file not found")
    media = "application/json" if safe_name.endswith(".json") else "text/markdown; charset=utf-8"
    return FileResponse(str(target), media_type=media, filename=safe_name)


@app.get("/api/audit/verify")
def verify_audit_endpoint(actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "workspace:read")
    return verify_audit_chain()


@app.get("/api/memory/search")
def search_memory_endpoint(q: str = "AI API", actor: ActorContext = Depends(get_actor_context)) -> Dict[str, Any]:
    require_permission(actor, "workspace:read")
    return {"query": q, "results": search_vector_memory(q, workspace_id=actor.workspace_id, top_k=5)}


@app.get("/api/reports/export.csv")
def export_financial_audit_csv(actor: ActorContext = Depends(get_actor_context)):
    require_permission(actor, "workspace:read")
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT po_number, task_id, vendor_name, plan_name, monthly_cost_usd,
                   annual_projected_usd, budget_cap_usd, status, approver, decision_note, created_at, decided_at
            FROM approval_orders WHERE workspace_id = ? ORDER BY created_at DESC
            """,
            (actor.workspace_id,),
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
        writer.writerow([_csv_safe(r[k]) for k in r.keys()])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="agent_cfo_financial_ledger.csv"'},
    )


STATIC_OUT_DIR = Path(__file__).resolve().parent.parent.parent / "frontend" / "out"
if STATIC_OUT_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_OUT_DIR), html=True), name="frontend")
else:
    @app.get("/")
    def root_fallback():
        return PlainTextResponse("Agent CFO API is running. Build frontend/out to serve Next.js UI.")
