import concurrent.futures
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

import httpx

TMP_DIR = Path(tempfile.mkdtemp(prefix="agent_cfo_v1_1_test_"))
os.environ["AGENT_CFO_DATA_DIR"] = str(TMP_DIR / "data")
os.environ["AGENT_CFO_BOX_VAULT"] = str(TMP_DIR / "box_vault")

src_vault = Path(__file__).resolve().parent / "box_vault"
shutil.copytree(src_vault, TMP_DIR / "box_vault", dirs_exist_ok=True)

from fastapi.testclient import TestClient
from app.database import verify_audit_chain
from app.main import app
from app.sprites_bridge import set_http_client_factory

ADMIN_HDR = {"X-Workspace-Id": "test-ws", "X-Actor-Role": "ADMIN", "X-Actor-Id": "admin@test"}
APPROVER_HDR = {"X-Workspace-Id": "test-ws", "X-Actor-Role": "APPROVER", "X-Actor-Id": "cfo@test"}
REQ_HDR = {"X-Workspace-Id": "test-ws", "X-Actor-Role": "REQUESTER", "X-Actor-Id": "dev@test"}
AGENT_HDR = {"X-Workspace-Id": "test-ws", "X-Actor-Role": "SERVICE_AGENT", "X-Actor-Id": "bot@test"}
AUDITOR_HDR = {"X-Workspace-Id": "test-ws", "X-Actor-Role": "AUDITOR", "X-Actor-Id": "audit@test"}
OTHER_WS_HDR = {"X-Workspace-Id": "other-ws", "X-Actor-Role": "ADMIN", "X-Actor-Id": "other@ws"}


def test_core_and_rbac(client: TestClient) -> None:
    # E17: Unauthenticated on non-demo workspace rejected (401)
    r = client.get("/api/dashboard", headers={"X-Workspace-Id": "test-ws"})
    assert r.status_code == 401, r.text

    # E04: $50 flagship -> Together AI $34.50, PENDING_APPROVAL, $0 reserved
    r1 = client.post(
        "/api/procure",
        headers=REQ_HDR,
        json={"prompt": "Find an AI API provider for my company. The monthly budget is $50. I require invoices and do not accept long-term contracts."},
    )
    assert r1.status_code == 200, r1.text
    t1 = r1.json()
    assert t1["status"] == "PENDING_APPROVAL"
    assert t1["purchase_order"]["vendor_name"] == "Together AI"
    assert t1["purchase_order"]["monthly_cost_usd"] == 34.50
    po1 = t1["purchase_order"]["po_number"]

    # E09: Requester / Service Agent / Auditor CANNOT approve PO or change limits or policy
    for bad_hdr in (REQ_HDR, AGENT_HDR, AUDITOR_HDR):
        assert client.post(f"/api/orders/{po1}/decide", headers=bad_hdr, json={"action": "APPROVE"}).status_code == 403
        assert client.patch("/api/treasury/limits", headers=bad_hdr, json={"monthly_budget_limit": 999, "single_tx_limit": 500}).status_code == 403
        assert client.post("/api/box/policy", headers=bad_hdr, json={"content": "# Hacked policy\nSingle-Transaction: $9999"}).status_code == 403

    # Cross-workspace isolation
    assert client.get(f"/api/tasks/{t1['task_id']}", headers=OTHER_WS_HDR).status_code == 404
    assert client.post(f"/api/orders/{po1}/decide", headers=OTHER_WS_HDR, json={"action": "APPROVE"}).status_code == 404

    # E07 + E08: Approve -> $465.50 remaining; 10x idempotent replay -> no double reserve; Revoke -> $500.00
    for _ in range(10):
        ap = client.post(
            f"/api/orders/{po1}/decide",
            headers=APPROVER_HDR,
            json={"action": "APPROVE", "note": "Approved", "idempotency_key": "idem-approve-1"},
        )
        assert ap.status_code == 200, ap.text
        assert ap.json()["status"] == "APPROVED_RESERVED"
        # OBS-11 / FE-04: Headline updated to Approved!
        assert "Awaiting" not in ap.json()["cfo_summary"]["headline"]

    d1 = client.get("/api/dashboard", headers=ADMIN_HDR).json()
    assert d1["treasury"]["reserved_spend"] == 34.50
    assert d1["treasury"]["remaining_budget_usd"] == 465.50

    # Cannot lower monthly limit below reserved spend ($34.50)
    low = client.patch("/api/treasury/limits", headers=ADMIN_HDR, json={"monthly_budget_limit": 20.0, "single_tx_limit": 20.0})
    assert low.status_code == 400

    # Revoke 10x with idempotency_key -> releases exactly once back to $500
    for _ in range(10):
        rv = client.post(
            f"/api/orders/{po1}/decide",
            headers=APPROVER_HDR,
            json={"action": "REVOKE", "note": "Revoking before settlement", "idempotency_key": "idem-revoke-1"},
        )
        assert rv.status_code == 200, rv.text
        assert rv.json()["status"] == "REVOKED"
    d2 = client.get("/api/dashboard", headers=ADMIN_HDR).json()
    assert d2["treasury"]["reserved_spend"] == 0.0
    assert d2["treasury"]["remaining_budget_usd"] == 500.0

    # E05 & E06 & E16: Boundaries ($7 blocked, $34.50 exact pass, $34.49 blocked, missing/negative/EUR/unknown category -> NEEDS_CLARIFICATION)
    assert client.post("/api/procure", headers=REQ_HDR, json={"prompt": "Find an AI API provider under $7/month with invoices and no long-term contracts.", "force_rerun": True}).json()["status"] == "BLOCKED_OVER_BUDGET"
    assert client.post("/api/procure", headers=REQ_HDR, json={"prompt": "Find an AI API provider under $34.50/month with invoices and no long-term contracts.", "force_rerun": True}).json()["status"] == "PENDING_APPROVAL"
    assert client.post("/api/procure", headers=REQ_HDR, json={"prompt": "Find an AI API provider under $34.49/month with invoices and no long-term contracts.", "force_rerun": True}).json()["status"] == "BLOCKED_OVER_BUDGET"
    assert client.post("/api/procure", headers=REQ_HDR, json={"prompt": "Find an AI API provider with invoices.", "force_rerun": True}).json()["status"] == "NEEDS_CLARIFICATION"
    assert client.post("/api/procure", headers=REQ_HDR, json={"prompt": "Find an AI API provider with -$50 budget.", "force_rerun": True}).json()["status"] == "NEEDS_CLARIFICATION"
    assert client.post("/api/procure", headers=REQ_HDR, json={"prompt": "Find an AI API provider under 50 EUR monthly.", "force_rerun": True}).json()["status"] == "NEEDS_CLARIFICATION"
    assert client.post("/api/procure", headers=REQ_HDR, json={"prompt": "Buy ergonomic office chairs under $50/month.", "force_rerun": True}).json()["status"] == "NEEDS_CLARIFICATION"

    # E08 Concurrency Test: $40 remaining pool + two concurrent $34.50 approvals -> exactly 1 succeeds, $5.50 left!
    conc_hdr = {"X-Workspace-Id": "conc-ws", "X-Actor-Role": "ADMIN", "X-Actor-Id": "cfo@conc"}
    assert client.patch("/api/treasury/limits", headers=conc_hdr, json={"monthly_budget_limit": 40.0, "single_tx_limit": 40.0}).status_code == 200
    p_a = client.post("/api/procure", headers=conc_hdr, json={"prompt": "Find an AI API provider under $39/mo with invoices and no long-term contract.", "force_rerun": True}).json()["purchase_order"]["po_number"]
    p_b = client.post("/api/procure", headers=conc_hdr, json={"prompt": "Find an AI API provider under $38/mo with invoices and no long-term contract.", "force_rerun": True}).json()["purchase_order"]["po_number"]

    def _approve(po_num: str):
        return client.post(f"/api/orders/{po_num}/decide", headers=conc_hdr, json={"action": "APPROVE"}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        codes = sorted([f.result() for f in [ex.submit(_approve, p_a), ex.submit(_approve, p_b)]])
    assert codes == [200, 409], f"Expected [200, 409], got {codes}"
    conc_dash = client.get("/api/dashboard", headers=conc_hdr).json()
    assert conc_dash["treasury"]["remaining_budget_usd"] == 5.50, conc_dash["treasury"]

    # Lowering single_tx_limit blocks approval of previously created pending PO!
    low_hdr = {"X-Workspace-Id": "recheck-ws", "X-Actor-Role": "ADMIN", "X-Actor-Id": "cfo@recheck"}
    po_recheck = client.post("/api/procure", headers=low_hdr, json={"prompt": "Find an AI API provider under $50/mo with invoices and no lock-in.", "force_rerun": True}).json()["purchase_order"]["po_number"]
    assert client.patch("/api/treasury/limits", headers=low_hdr, json={"monthly_budget_limit": 500.0, "single_tx_limit": 20.0}).status_code == 200
    assert client.post(f"/api/orders/{po_recheck}/decide", headers=low_hdr, json={"action": "APPROVE"}).status_code == 409


def test_invoices_inv01(client: TestClient) -> None:
    # Built-in invoices MUST parse non-zero exact amounts ($33.00 and $224.00)!
    dash = client.get("/api/dashboard", headers=ADMIN_HDR).json()
    samples = {s["filename"]: s["content"] for s in dash["box_vault"]["sample_invoices"]}
    res_ok = client.post("/api/invoices/extract", headers=REQ_HDR, json={"invoice_text": samples["sample_vendor_invoice_together_ai.txt"]}).json()
    assert res_ok["total_amount_usd"] == 33.00, res_ok
    assert res_ok["audit_verdict"] == "PENDING_AP_REVIEW", res_ok
    assert res_ok["arithmetic_verified"] is True

    res_rogue = client.post("/api/invoices/extract", headers=REQ_HDR, json={"invoice_text": samples["sample_vendor_invoice_rogue_gpu.txt"]}).json()
    assert res_rogue["total_amount_usd"] == 224.00, res_rogue
    assert res_rogue["audit_verdict"] == "FLAGGED_AND_HELD", res_rogue
    assert res_rogue["prompt_injection_detected"] is True

    # Synthetic compliant invoice with tax ($33.00 + $2.64 = $35.64)
    syn_ok = client.post(
        "/api/invoices/extract",
        headers=REQ_HDR,
        json={
            "invoice_text": (
                "INVOICE #INV-SYN-01\nVendor: CloudAI Corp\nBilling Period: Monthly\n"
                "Tax Invoice: YES (EIN 12-3456789)\nSOC2 Type II\n"
                "Subtotal: $33.00\nTax: $2.64\nTotal Amount Due: $35.64 USD\n"
            )
        },
    ).json()
    assert syn_ok["total_amount_usd"] == 35.64
    assert syn_ok["arithmetic_verified"] is True
    assert syn_ok["audit_verdict"] == "PENDING_AP_REVIEW"

    # Missing total -> NEEDS_REVIEW (NOT $0.00!)
    missing = client.post("/api/invoices/extract", headers=REQ_HDR, json={"invoice_text": "INVOICE #INV-BAD\nVendor: Mystery Co\nCurrency: USD\nNo totals listed."}).json()
    assert missing["total_amount_usd"] is None
    assert missing["audit_verdict"] == "NEEDS_REVIEW"

    # Arithmetic mismatch -> NEEDS_REVIEW
    mismatch = client.post(
        "/api/invoices/extract",
        headers=REQ_HDR,
        json={"invoice_text": "INVOICE #INV-MIS\nVendor: BadMath Co\nSubtotal: $50.00\nTax: $5.00\nTotal Amount Due: $99.00 USD"},
    ).json()
    assert mismatch["audit_verdict"] == "NEEDS_REVIEW"
    assert any("ARITHMETIC_MISMATCH" in e for e in mismatch["extraction_errors"])

    # Legitimate $0.00 invoice -> ZERO_DUE_VERIFIED
    zero_ok = client.post(
        "/api/invoices/extract",
        headers=REQ_HDR,
        json={"invoice_text": "INVOICE #INV-ZERO\nVendor: FreeTier AI\nTax Invoice: YES\nSubtotal: $0.00\nTotal Amount Due: $0.00 USD"},
    ).json()
    assert zero_ok["total_amount_usd"] == 0.0
    assert zero_ok["audit_verdict"] == "ZERO_DUE_VERIFIED"


def test_box_adapter_and_outbox_readback(client: TestClient) -> None:
    """E01/E02/E03/E11/E12: Test full Box Sprites Gateway adapter with mock transport (200, 401, timeout, hash mismatch, retry)."""
    os.environ["AGENT_CFO_TEST_BOX_GATEWAY"] = "http://box-gateway.test"
    box_files = {
        "pol-1": {"version": "v100", "name": "policy.md", "content": b"# Box Policy A\n- Single-Transaction Hard Ceiling: $250.00\n- Organization Monthly Pool: $500.00\n"},
        "inv-1": {"version": "v200", "name": "box_invoice_ok.txt", "content": b"INVOICE #BOX-INV-1\nVendor: BoxVendor AI\nTax Invoice: YES\nSubtotal: $33.00\nTax: $2.64\nTotal Amount Due: $35.64 USD\n"},
    }
    state = {"mode": "ok", "uploaded_seq": 1000}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["mode"] == "expired":
            return httpx.Response(401, json={"message": "Unauthorized"})
        if state["mode"] == "timeout":
            raise httpx.ReadTimeout("Simulated Box network timeout")

        path = request.url.path
        if request.method == "GET" and path.endswith("/2.0/folders/0/items"):
            return httpx.Response(200, headers={"x-sprites-request-id": "box-req-test-1"}, json={"total_count": len(box_files), "entries": []})
        if request.method == "GET" and "/2.0/files/" in path and path.endswith("/content"):
            fid = path.split("/2.0/files/")[1].split("/")[0]
            if state["mode"] == "corrupt_readback" and fid.startswith("up-"):
                return httpx.Response(200, content=b"CORRUPTED_BYTES")
            return httpx.Response(200, content=box_files[fid]["content"])
        if request.method == "GET" and "/2.0/files/" in path:
            fid = path.split("/2.0/files/")[1]
            meta = box_files[fid]
            return httpx.Response(200, json={"id": fid, "name": meta["name"], "file_version": {"id": meta["version"]}})
        if request.method == "POST" and path.endswith("/api/2.0/files/content"):
            state["uploaded_seq"] += 1
            fid = f"up-{state['uploaded_seq']}"
            # Extract uploaded file bytes from multipart body roughly for exact readback
            raw_body = request.content
            # Parse second part content between \r\n\r\n and next boundary
            parts = raw_body.split(b"\r\n\r\n")
            file_bytes = parts[2].rsplit(b"\r\n--", 1)[0] if len(parts) >= 3 else raw_body
            box_files[fid] = {"version": "v1", "name": f"{fid}.dat", "content": file_bytes}
            return httpx.Response(201, json={"entries": [{"id": fid, "file_version": {"id": "v1"}}]})
        return httpx.Response(404)

    set_http_client_factory(lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        box_hdr = {"X-Workspace-Id": "box-ws", "X-Actor-Role": "ADMIN", "X-Actor-Id": "admin@box"}

        # E01: Live Box Probe -> CONNECTED
        pr = client.post("/api/integrations/box/probe", headers=box_hdr).json()
        assert pr["state"] == "CONNECTED" and pr["http_status"] == 200

        # E02: Import Policy A ($250 cap) -> $50 request succeeds; upgrade to Policy B ($20 cap) -> same request blocked!
        pol_a = client.post("/api/policies/import", headers=box_hdr, json={"file_id": "pol-1"}).json()
        assert pol_a["box_file_id"] == "pol-1" and pol_a["source"] == "box_cloud_gateway"
        t_a = client.post("/api/procure", headers=box_hdr, json={"prompt": "Find an AI API provider under $50/mo with invoices and no lock-in.", "force_rerun": True}).json()
        assert t_a["status"] == "PENDING_APPROVAL"
        # E11: Archive uploaded AND readback SHA-256 VERIFIED!
        assert t_a["box_archive"]["sync_state"] == "VERIFIED", t_a["box_archive"]
        assert t_a["box_archive"]["readback_sha256"] == t_a["box_archive"]["report_sha256"]

        # Upgrade Box Policy to Version B ($20 single-tx ceiling)
        box_files["pol-1"] = {"version": "v101", "name": "policy.md", "content": b"# Box Policy B\n- Single-Transaction Hard Ceiling: $20.00\n"}
        pol_b = client.post("/api/policies/import", headers=box_hdr, json={"file_id": "pol-1"}).json()
        assert pol_b["box_file_version"] == "v101"
        t_b = client.post("/api/procure", headers=box_hdr, json={"prompt": "Find an AI API provider under $50/mo with invoices and no lock-in.", "force_rerun": True}).json()
        assert t_b["status"] == "BLOCKED_OVER_BUDGET"
        # Old task still references Policy A version!
        assert client.get(f"/api/tasks/{t_a['task_id']}", headers=box_hdr).json()["policy_version"] == pol_a["version"]

        # E03: Import real Box invoice + duplicate skip
        inv1 = client.post("/api/invoices/import", headers=box_hdr, json={"file_id": "inv-1"}).json()
        assert inv1["total_amount_usd"] == 35.64 and inv1["box_file_id"] == "inv-1"
        inv1_dup = client.post("/api/invoices/import", headers=box_hdr, json={"file_id": "inv-1"}).json()
        assert inv1_dup.get("duplicate_import_skipped") is True

        # E12: Timeout -> RETRYING -> Recover -> Manual Retry -> VERIFIED
        state["mode"] = "timeout"
        t_fail = client.post("/api/procure", headers=box_hdr, json={"prompt": "Find a vector database under $50/mo with invoices and no lock-in.", "force_rerun": True}).json()
        assert t_fail["box_archive"]["sync_state"] == "RETRYING"
        art_id = t_fail["box_archive"]["report_artifact_id"]

        state["mode"] = "ok"
        retried = client.post(f"/api/archives/{art_id}/retry", headers=box_hdr).json()
        assert retried["sync_state"] == "VERIFIED" and retried["box_file_id"] is not None

        # E12: Corrupted Readback -> FAILED (never VERIFIED!)
        state["mode"] = "corrupt_readback"
        t_corrupt = client.post("/api/procure", headers=box_hdr, json={"prompt": "Find a voice AI API under $50/mo with invoices and no lock-in.", "force_rerun": True}).json()
        assert t_corrupt["box_archive"]["sync_state"] == "FAILED"

        # E12: Expired OAuth (401) -> EXPIRED
        state["mode"] = "expired"
        pr_exp = client.post("/api/integrations/box/probe", headers=box_hdr).json()
        assert pr_exp["state"] == "EXPIRED" and pr_exp["http_status"] == 401
    finally:
        set_http_client_factory(None)
        os.environ.pop("AGENT_CFO_TEST_BOX_GATEWAY", None)


def test_audit_tamper_detection() -> None:
    """E15: Modifying 1 field in DB copy must be caught by verify_audit_chain()."""
    assert verify_audit_chain()["valid"] is True
    db_path = TMP_DIR / "data" / "agent_cfo.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE audit_logs SET actor = 'TAMPERED_ACTOR' WHERE id = 2")
    conn.commit()
    conn.close()
    res = verify_audit_chain()
    assert res["valid"] is False and res["broken_at_id"] == 2, res


def main() -> None:
    with TestClient(app) as client:
        test_core_and_rbac(client)
        test_invoices_inv01(client)
        test_box_adapter_and_outbox_readback(client)
    test_audit_tamper_detection()
    print("ALL V1.1 E01-E18 AUTOMATED TESTS PASSED!")


if __name__ == "__main__":
    main()
