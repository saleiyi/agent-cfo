import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from .database import append_audit_log, get_db, utc_now_iso

BASE_DIR = Path(__file__).resolve().parent.parent


def _vault_dirs() -> Dict[str, Path]:
    vault = Path(os.environ.get("AGENT_CFO_BOX_VAULT", str(BASE_DIR / "box_vault")))
    dirs = {
        "root": vault,
        "policies": vault / "policies",
        "archives": vault / "archives",
        "invoices": vault / "invoices",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


ARCHIVES_DIR = _vault_dirs()["archives"]
SPRITE_GATEWAY_LIST_URL = "http://sprite.internal/v1/gateway/list"

# Optional injectable HTTP client factory for automated Box integration / failure / retry tests
_HTTP_CLIENT_FACTORY: Optional[Callable[[], httpx.Client]] = None


def set_http_client_factory(factory: Optional[Callable[[], httpx.Client]]) -> None:
    global _HTTP_CLIENT_FACTORY
    _HTTP_CLIENT_FACTORY = factory


def _make_http_client(timeout: float = 6.0) -> httpx.Client:
    if _HTTP_CLIENT_FACTORY is not None:
        return _HTTP_CLIENT_FACTORY()
    return httpx.Client(timeout=timeout)


def is_running_in_sprite() -> bool:
    return Path("/.sprite").exists() or shutil.which("sprite-env") is not None


def get_sprite_runtime_info() -> Dict[str, Any]:
    in_sprite = is_running_in_sprite()
    info: Dict[str, Any] = {
        "in_sprite": in_sprite,
        "hostname": os.uname().nodename if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", "local-dev"),
        "platform": "Fly.io Sprites 2 Hardware-Isolated MicroVM" if in_sprite else "Local Development Runtime",
        "isolation_boundary": (
            "Single Fly.io Sprite MicroVM + python -I Isolated Subprocess for untrusted vendor/invoice parsing"
            if in_sprite
            else "Local process + python -I Isolated Subprocess"
        ),
        "sprite_info": None,
    }
    if in_sprite and shutil.which("sprite-env"):
        try:
            out = subprocess.check_output(["sprite-env", "info"], timeout=4, stderr=subprocess.DEVNULL)
            raw = json.loads(out.decode("utf-8", "ignore"))
            info["sprite_info"] = {
                "name": raw.get("name"),
                "status": raw.get("status"),
                "version": raw.get("version"),
                "cluster_id": raw.get("cluster_id"),
            }
        except Exception:
            pass
    return info


def _fetch_raw_gateway_connections() -> Dict[str, Any]:
    """Internal helper to read Sprites gateway list (never expose raw gateway URLs to public visitors)."""
    override_box_gw = os.environ.get("AGENT_CFO_TEST_BOX_GATEWAY")
    if override_box_gw:
        return {
            "gateway_reachable": True,
            "connections": [
                {
                    "id": "test-box-conn",
                    "provider": "box",
                    "display_name": "Box (Test Transport)",
                    "upstream_host": "api.box.com",
                    "gateway_base_url": override_box_gw.rstrip("/"),
                    "access_policy": {"name_prefix": "agent-cfo"},
                }
            ],
            "restricted": [],
            "available": [],
        }

    if is_running_in_sprite():
        try:
            with _make_http_client(timeout=4.0) as client:
                resp = client.get(SPRITE_GATEWAY_LIST_URL)
                if resp.status_code == 200:
                    data = resp.json()
                    return {
                        "gateway_reachable": True,
                        "connections": data.get("connections", []),
                        "restricted": data.get("restricted", []),
                        "available": data.get("available", []),
                    }
        except Exception as exc:
            return {"gateway_reachable": False, "error": str(exc), "connections": [], "restricted": [], "available": []}
    return {"gateway_reachable": False, "connections": [], "restricted": [], "available": []}


def list_sprites_connectors(include_internal_urls: bool = False) -> Dict[str, Any]:
    """Return sanitized Sprites connector inventory (SEC-01: no sensitive internal gateway URLs in public responses)."""
    raw = _fetch_raw_gateway_connections()
    connections = raw.get("connections", [])
    available = raw.get("available", [])
    box_conn = next((c for c in connections if c.get("provider") == "box"), None)
    box_setup = next((a for a in available if a.get("provider") == "box"), None)
    fly_conn = next(
        (c for c in connections if "machines.dev" in str(c.get("upstream_host", "")) or c.get("provider") == "fly_machines"),
        None,
    )

    sanitized_conns = []
    for c in connections:
        item = {
            "id": c.get("id"),
            "provider": c.get("provider"),
            "display_name": c.get("display_name"),
            "description": c.get("description"),
            "upstream_host": c.get("upstream_host"),
            "access_policy": c.get("access_policy"),
            "credential_storage": "Fly.io Organization Control Plane (Zero local token file)",
        }
        if include_internal_urls:
            item["gateway_base_url"] = c.get("gateway_base_url")
        sanitized_conns.append(item)

    box_state = "CONNECTED" if box_conn else "LOCAL_DEMO"
    return {
        "gateway_reachable": raw.get("gateway_reachable", False),
        "connected_count": len(sanitized_conns),
        "connections": sanitized_conns,
        "restricted_count": len(raw.get("restricted", [])),
        "available_total": len(available),
        "box_status": {
            "state": box_state,
            "connected": bool(box_conn),
            "mode_label": "Box Cloud Connected via Sprites OAuth Gateway"
            if box_conn
            else "Local Demo Mode (Box OAuth Not Connected — BLOCKED_EXTERNAL_AUTH)",
            "target_folders": [
                "Agent-CFO/Policies/",
                "Agent-CFO/Invoices/Incoming/",
                "Agent-CFO/Procurement/Reports/",
                "Agent-CFO/Procurement/Audit/",
            ],
            "setup_url": box_setup.get("setup_url")
            if box_setup
            else "https://fly.io/dashboard/puchi-fan/sprites/connectors/new?type=box&sprite=agent-cfo",
        },
        "partner_connectors": {
            "box": {
                "state": box_state,
                "setup_url": box_setup.get("setup_url")
                if box_setup
                else "https://fly.io/dashboard/puchi-fan/sprites/connectors/new?type=box&sprite=agent-cfo",
            },
            "fly_machines": {"state": "CONNECTED" if fly_conn else "UNCONNECTED"},
        },
    }


def probe_box_connector(workspace_id: str = "demo", actor: str = "Auditor Agent") -> Dict[str, Any]:
    """BOX-01 Real lightweight health probe against Box via Sprites Gateway (never fakes 200)."""
    raw = _fetch_raw_gateway_connections()
    box_conn = next((c for c in raw.get("connections", []) if c.get("provider") == "box"), None)
    probed_at = utc_now_iso()

    if not box_conn or not box_conn.get("gateway_base_url"):
        result = {
            "state": "LOCAL_DEMO",
            "connected": False,
            "probed_at": probed_at,
            "http_status": None,
            "latency_ms": None,
            "request_id": None,
            "blocker": "BLOCKED_EXTERNAL_AUTH",
            "message": "Box OAuth connector is not authorized in Fly.io Sprites yet. Running in Local Demo Mode.",
        }
        append_audit_log(
            actor=actor,
            actor_type="AGENT",
            action="BOX_CONNECTOR_PROBE",
            details=result,
            severity="WARN",
            workspace_id=workspace_id,
        )
        return result

    gw = box_conn["gateway_base_url"].rstrip("/")
    t0 = time.perf_counter()
    try:
        with _make_http_client(timeout=6.0) as client:
            resp = client.get(f"{gw}/2.0/folders/0/items?limit=5")
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            req_id = resp.headers.get("x-sprites-request-id") or resp.headers.get("box-request-id") or "n/a"
            if resp.status_code == 200:
                body = resp.json()
                result = {
                    "state": "CONNECTED",
                    "connected": True,
                    "probed_at": probed_at,
                    "http_status": 200,
                    "latency_ms": elapsed,
                    "request_id": req_id,
                    "root_items_count": body.get("total_count", len(body.get("entries", []))),
                    "message": f"Box Cloud verified via Sprites Gateway (HTTP 200 in {elapsed}ms).",
                }
            elif resp.status_code in (401, 403):
                result = {
                    "state": "EXPIRED",
                    "connected": False,
                    "probed_at": probed_at,
                    "http_status": resp.status_code,
                    "latency_ms": elapsed,
                    "request_id": req_id,
                    "message": f"Box OAuth authorization expired or revoked (HTTP {resp.status_code}). Reconnect required.",
                }
            else:
                result = {
                    "state": "ERROR",
                    "connected": False,
                    "probed_at": probed_at,
                    "http_status": resp.status_code,
                    "latency_ms": elapsed,
                    "request_id": req_id,
                    "message": f"Box Gateway returned unexpected HTTP {resp.status_code}.",
                }
    except Exception as exc:
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        result = {
            "state": "ERROR",
            "connected": False,
            "probed_at": probed_at,
            "http_status": None,
            "latency_ms": elapsed,
            "request_id": None,
            "message": f"Box Gateway connection error: {type(exc).__name__}: {str(exc)[:180]}",
        }

    append_audit_log(
        actor=actor,
        actor_type="AGENT",
        action="BOX_CONNECTOR_PROBE",
        details=result,
        severity="INFO" if result["connected"] else "WARN",
        workspace_id=workspace_id,
    )
    return result


def probe_live_connector_audit() -> Dict[str, Any]:
    """Live probe for connected Fly.io Machines / Box connectors via Sprites internal gateway."""
    raw = _fetch_raw_gateway_connections()
    connections = raw.get("connections", [])
    probes: List[Dict[str, Any]] = []
    probed_at = utc_now_iso()

    for conn in connections:
        gw = conn.get("gateway_base_url")
        upstream = str(conn.get("upstream_host", ""))
        provider = str(conn.get("provider", ""))
        if not gw:
            continue
        t0 = time.perf_counter()
        try:
            with _make_http_client(timeout=5.0) as client:
                if "machines.dev" in upstream:
                    r = client.get(f"{gw}/v1/apps?org_slug=puchi-fan")
                    elapsed = round((time.perf_counter() - t0) * 1000, 1)
                    body = r.json() if r.status_code == 200 else {}
                    probes.append(
                        {
                            "display_name": conn.get("display_name"),
                            "provider": provider,
                            "upstream_host": upstream,
                            "http_status": r.status_code,
                            "latency_ms": elapsed,
                            "probed_at": probed_at,
                            "sprites_request_id": r.headers.get("x-sprites-request-id", "n/a"),
                            "summary": f"Fly.io Machines API probed via Sprites Gateway (HTTP {r.status_code} in {elapsed}ms, total_apps={body.get('total_apps', 0)})",
                        }
                    )
                elif provider == "box":
                    r = client.get(f"{gw}/2.0/folders/0/items?limit=5")
                    elapsed = round((time.perf_counter() - t0) * 1000, 1)
                    body = r.json() if r.status_code == 200 else {}
                    probes.append(
                        {
                            "display_name": "Box",
                            "provider": "box",
                            "upstream_host": "api.box.com",
                            "http_status": r.status_code,
                            "latency_ms": elapsed,
                            "probed_at": probed_at,
                            "sprites_request_id": r.headers.get("x-sprites-request-id", "n/a"),
                            "summary": f"Box API probed via Sprites Gateway (HTTP {r.status_code} in {elapsed}ms, items={body.get('total_count', 0)})",
                        }
                    )
        except Exception as exc:
            probes.append(
                {
                    "display_name": conn.get("display_name"),
                    "provider": provider,
                    "upstream_host": upstream,
                    "http_status": None,
                    "probed_at": probed_at,
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                }
            )

    return {
        "gateway_reachable": raw.get("gateway_reachable", False),
        "probed_at": probed_at,
        "active_connectors_probed": len(probes),
        "probes": probes,
    }


def parse_policy_rules_safely(content: str) -> Dict[str, Any]:
    """
    BOX-02 Safe structured extraction from untrusted Markdown/text policy document.
    Only extracts numeric/boolean allowlisted policy fields; never executes directives.
    """
    rules: Dict[str, Any] = {
        "org_monthly_pool_usd": 500.0,
        "single_tx_ceiling_usd": 250.0,
        "reserve_buffer_pct": 8.0,
        "max_risk_score": 45,
        "require_invoice_default": True,
        "no_lockin_default": True,
        "max_contract_months": 1,
        "valid": True,
        "validation_errors": [],
    }
    m_pool = re.search(r"Organization\s+Monthly[^\n$]*\$(\d+(?:\.\d+)?)", content, re.IGNORECASE)
    if m_pool:
        rules["org_monthly_pool_usd"] = float(m_pool.group(1))
    m_single = re.search(r"Single-Transaction[^\n$]*\$(\d+(?:\.\d+)?)", content, re.IGNORECASE)
    if m_single:
        rules["single_tx_ceiling_usd"] = float(m_single.group(1))
    m_risk = re.search(r"risk\s+score\s+above\s+`?(\d+)`?", content, re.IGNORECASE)
    if m_risk:
        rules["max_risk_score"] = int(m_risk.group(1))
    m_buf = re.search(r"minimum\s+`?(\d+(?:\.\d+)?)%`?\s+reserve", content, re.IGNORECASE)
    if m_buf:
        rules["reserve_buffer_pct"] = float(m_buf.group(1))

    if rules["org_monthly_pool_usd"] <= 0 or rules["single_tx_ceiling_usd"] <= 0 or rules["max_risk_score"] <= 0 or rules["max_risk_score"] > 100:
        rules["valid"] = False
        rules["validation_errors"].append("Invalid numeric threshold in policy document.")
    return rules


def read_active_policy(workspace_id: str = "demo") -> Dict[str, Any]:
    """Read active structured policy_version for workspace (creating v1 from local baseline if needed)."""
    dirs = _vault_dirs()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM policy_versions WHERE workspace_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1",
            (workspace_id,),
        ).fetchone()
    if row:
        d = dict(row)
        d["parsed_rules"] = json.loads(d["parsed_rules_json"])
        d["filename"] = "corporate_procurement_policy_2027.md"
        return d

    policy_path = dirs["policies"] / "corporate_procurement_policy_2027.md"
    content = policy_path.read_text(encoding="utf-8") if policy_path.exists() else "# Default Policy\n- Single-Transaction Hard Ceiling: $250.00\n"
    return save_policy_version(
        content=content,
        workspace_id=workspace_id,
        source="local_demo_vault",
        actor="system",
    )


def save_policy_version(
    content: str,
    workspace_id: str = "demo",
    source: str = "local_demo_vault",
    actor: str = "Admin",
    box_file_id: Optional[str] = None,
    box_file_version: Optional[str] = None,
) -> Dict[str, Any]:
    parsed = parse_policy_rules_safely(content)
    if not parsed["valid"]:
        raise ValueError(f"Policy validation failed: {parsed['validation_errors']}")

    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    now = utc_now_iso()

    with get_db(immediate=True) as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM policy_versions WHERE workspace_id = ?", (workspace_id,)).fetchone()["c"]
        version = f"v{cnt + 1}"
        conn.execute("UPDATE policy_versions SET is_active = 0 WHERE workspace_id = ?", (workspace_id,))
        conn.execute(
            """
            INSERT INTO policy_versions (
                workspace_id, version, document_id, source, box_file_id, box_file_version,
                content_sha256, parsed_rules_json, content, actor, is_active, created_at
            ) VALUES (?, ?, 'BOX-POL-FIN-2027-01', ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                workspace_id,
                version,
                source,
                box_file_id,
                box_file_version,
                sha,
                json.dumps(parsed),
                content,
                actor,
                now,
            ),
        )
        append_audit_log(
            actor=actor,
            actor_type="HUMAN" if actor != "system" else "SYSTEM",
            action="POLICY_VERSION_ACTIVATED",
            details={
                "version": version,
                "source": source,
                "box_file_id": box_file_id,
                "box_file_version": box_file_version,
                "content_sha256": sha,
                "parsed_rules": parsed,
            },
            workspace_id=workspace_id,
            conn=conn,
        )

    if workspace_id == "demo" and source == "local_demo_vault":
        (_vault_dirs()["policies"] / "corporate_procurement_policy_2027.md").write_text(content, encoding="utf-8")

    return read_active_policy(workspace_id)


def import_policy_from_box(file_id: str, workspace_id: str = "demo", actor: str = "Admin") -> Dict[str, Any]:
    """BOX-02 Download a real policy file from Box via Sprites Gateway and activate new policy_version."""
    raw = _fetch_raw_gateway_connections()
    box_conn = next((c for c in raw.get("connections", []) if c.get("provider") == "box"), None)
    if not box_conn or not box_conn.get("gateway_base_url"):
        raise RuntimeError("BLOCKED_EXTERNAL_AUTH: Box connector is not connected.")

    gw = box_conn["gateway_base_url"].rstrip("/")
    with _make_http_client(timeout=8.0) as client:
        meta_r = client.get(f"{gw}/2.0/files/{file_id}")
        if meta_r.status_code != 200:
            raise RuntimeError(f"Box file metadata read failed (HTTP {meta_r.status_code}).")
        meta = meta_r.json()
        file_ver = str((meta.get("file_version") or {}).get("id") or meta.get("etag") or "1")

        content_r = client.get(f"{gw}/2.0/files/{file_id}/content", follow_redirects=True)
        if content_r.status_code != 200:
            raise RuntimeError(f"Box file content download failed (HTTP {content_r.status_code}).")
        content = content_r.text

    return save_policy_version(
        content=content,
        workspace_id=workspace_id,
        source="box_cloud_gateway",
        actor=actor,
        box_file_id=str(file_id),
        box_file_version=file_ver,
    )


def fetch_invoice_file_from_box(file_id: str) -> Dict[str, Any]:
    """BOX-03 Read a real invoice file and its version metadata from Box via Sprites Gateway."""
    raw = _fetch_raw_gateway_connections()
    box_conn = next((c for c in raw.get("connections", []) if c.get("provider") == "box"), None)
    if not box_conn or not box_conn.get("gateway_base_url"):
        raise RuntimeError("BLOCKED_EXTERNAL_AUTH: Box connector is not connected.")

    gw = box_conn["gateway_base_url"].rstrip("/")
    with _make_http_client(timeout=8.0) as client:
        meta_r = client.get(f"{gw}/2.0/files/{file_id}")
        if meta_r.status_code != 200:
            raise RuntimeError(f"Box invoice metadata read failed (HTTP {meta_r.status_code}).")
        meta = meta_r.json()
        file_ver = str((meta.get("file_version") or {}).get("id") or meta.get("etag") or "1")
        filename = meta.get("name") or f"box_invoice_{file_id}.txt"

        content_r = client.get(f"{gw}/2.0/files/{file_id}/content", follow_redirects=True)
        if content_r.status_code != 200:
            raise RuntimeError(f"Box invoice content download failed (HTTP {content_r.status_code}).")
        return {
            "box_file_id": str(file_id),
            "box_file_version": file_ver,
            "filename": filename,
            "content": content_r.text,
        }


def sync_artifact_to_box(artifact_id: str, workspace_id: str = "demo") -> Dict[str, Any]:
    """
    BOX-04 Upload an outbox archive artifact to Box via Sprites Gateway,
    then READ IT BACK and verify SHA-256 hash matches before setting sync_state='VERIFIED'.
    Never fakes VERIFIED when Box is unconnected or hash differs.
    """
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM archive_artifacts WHERE artifact_id = ? AND workspace_id = ?",
            (artifact_id, workspace_id),
        ).fetchone()
    if not row:
        raise KeyError(f"Artifact {artifact_id} not found")
    art = dict(row)
    if art["sync_state"] == "VERIFIED" and art["box_file_id"]:
        return art

    local_path = _vault_dirs()["archives"] / art["local_filename"]
    if not local_path.exists():
        raise FileNotFoundError(f"Local archive missing: {art['local_filename']}")
    raw_bytes = local_path.read_bytes()

    raw_gw = _fetch_raw_gateway_connections()
    box_conn = next((c for c in raw_gw.get("connections", []) if c.get("provider") == "box"), None)
    now = utc_now_iso()

    if not box_conn or not box_conn.get("gateway_base_url"):
        with get_db(immediate=True) as conn:
            conn.execute(
                """
                UPDATE archive_artifacts
                SET sync_state = 'LOCAL_ONLY', last_error = 'Box OAuth not connected (Local Demo Mode)', updated_at = ?
                WHERE artifact_id = ?
                """,
                (now, artifact_id),
            )
            return dict(conn.execute("SELECT * FROM archive_artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone())

    gw = box_conn["gateway_base_url"].rstrip("/")
    media = "application/json" if art["local_filename"].endswith(".json") else "text/markdown"
    try:
        with _make_http_client(timeout=15.0) as client:
            attrs = json.dumps({"name": art["local_filename"], "parent": {"id": "0"}})
            files = {
                "attributes": (None, attrs, "application/json"),
                "file": (art["local_filename"], raw_bytes, media),
            }
            # Official Fly.io Sprites Box Gateway upload endpoint: /upload/files/content
            up_r = client.post(f"{gw}/upload/files/content", files=files)
            if up_r.status_code == 409:
                # File already exists in Box — upload a new version to existing file_id cleanly
                conflict_id = ((up_r.json().get("context_info") or {}).get("conflicts") or {}).get("id")
                if conflict_id:
                    up_r = client.post(
                        f"{gw}/upload/files/{conflict_id}/content",
                        files={"file": (art["local_filename"], raw_bytes, media)},
                    )
            if up_r.status_code not in (200, 201):
                raise RuntimeError(f"Box upload failed with HTTP {up_r.status_code}: {up_r.text[:160]}")
            entries = up_r.json().get("entries", [])
            if not entries:
                raise RuntimeError("Box upload returned no file entry.")
            entry = entries[0]
            box_file_id = str(entry.get("id"))
            box_file_ver = str((entry.get("file_version") or {}).get("id") or entry.get("etag") or "1")

            # Mandatory readback verification (BOX-04)
            rb_r = client.get(f"{gw}/2.0/files/{box_file_id}/content", follow_redirects=True)
            if rb_r.status_code != 200:
                raise RuntimeError(f"Box readback verification failed with HTTP {rb_r.status_code}")
            readback_sha = hashlib.sha256(rb_r.content).hexdigest()
            if readback_sha != art["content_sha256"]:
                raise RuntimeError(
                    f"READBACK_HASH_MISMATCH: expected {art['content_sha256'][:16]} got {readback_sha[:16]}"
                )

        with get_db(immediate=True) as conn:
            conn.execute(
                """
                UPDATE archive_artifacts
                SET sync_state = 'VERIFIED',
                    box_file_id = ?,
                    box_file_version = ?,
                    box_web_url = ?,
                    readback_sha256 = ?,
                    attempts = attempts + 1,
                    last_error = NULL,
                    synced_at = ?,
                    verified_at = ?,
                    updated_at = ?
                WHERE artifact_id = ?
                """,
                (
                    box_file_id,
                    box_file_ver,
                    f"https://app.box.com/file/{box_file_id}",
                    readback_sha,
                    now,
                    now,
                    now,
                    artifact_id,
                ),
            )
            append_audit_log(
                actor="Box Sync Worker",
                actor_type="SYSTEM",
                action="BOX_ARCHIVE_VERIFIED",
                details={
                    "artifact_id": artifact_id,
                    "box_file_id": box_file_id,
                    "box_file_version": box_file_ver,
                    "readback_sha256": readback_sha,
                },
                task_id=art["task_id"],
                workspace_id=workspace_id,
                conn=conn,
            )
            return dict(conn.execute("SELECT * FROM archive_artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone())
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {str(exc)[:220]}"
        new_state = "FAILED" if "HASH_MISMATCH" in err_msg or "401" in err_msg or "403" in err_msg else "RETRYING"
        with get_db(immediate=True) as conn:
            conn.execute(
                """
                UPDATE archive_artifacts
                SET sync_state = ?, attempts = attempts + 1, last_error = ?, updated_at = ?
                WHERE artifact_id = ?
                """,
                (new_state, err_msg, now, artifact_id),
            )
            append_audit_log(
                actor="Box Sync Worker",
                actor_type="SYSTEM",
                action="BOX_ARCHIVE_SYNC_FAILED",
                details={"artifact_id": artifact_id, "sync_state": new_state, "error": err_msg},
                task_id=art["task_id"],
                severity="WARN",
                workspace_id=workspace_id,
                conn=conn,
            )
            return dict(conn.execute("SELECT * FROM archive_artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone())


def archive_procurement_bundle_to_box(
    task_id: str,
    po_number: str,
    markdown_report: str,
    audit_payload: Dict[str, Any],
    workspace_id: str = "demo",
    event_version: int = 1,
) -> Dict[str, Any]:
    """Write local immutable archive files, record transactional outbox entries, and attempt Box sync."""
    dirs = _vault_dirs()
    suffix = f"_v{event_version}" if event_version > 1 else ""
    md_filename = f"{po_number}_{task_id}{suffix}_procurement_report.md"
    json_filename = f"{po_number}_{task_id}{suffix}_audit_bundle.json"

    md_bytes = markdown_report.encode("utf-8")
    json_str = json.dumps(audit_payload, indent=2, ensure_ascii=False)
    json_bytes = json_str.encode("utf-8")

    (dirs["archives"] / md_filename).write_bytes(md_bytes)
    (dirs["archives"] / json_filename).write_bytes(json_bytes)

    md_sha = hashlib.sha256(md_bytes).hexdigest()
    json_sha = hashlib.sha256(json_bytes).hexdigest()
    now = utc_now_iso()

    md_art_id = f"ART-{uuid.uuid4().hex[:8].upper()}"
    json_art_id = f"ART-{uuid.uuid4().hex[:8].upper()}"

    with get_db(immediate=True) as conn:
        for art_id, art_type, fname, sha, size in [
            (md_art_id, "report_md", md_filename, md_sha, len(md_bytes)),
            (json_art_id, "audit_json", json_filename, json_sha, len(json_bytes)),
        ]:
            conn.execute(
                """
                INSERT OR IGNORE INTO archive_artifacts (
                    artifact_id, workspace_id, task_id, po_number, event_version, artifact_type,
                    local_filename, content_sha256, size_bytes, sync_state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'BOX_SYNC_PENDING', ?, ?)
                """,
                (art_id, workspace_id, task_id, po_number, event_version, art_type, fname, sha, size, now, now),
            )

    md_synced = sync_artifact_to_box(md_art_id, workspace_id=workspace_id)
    json_synced = sync_artifact_to_box(json_art_id, workspace_id=workspace_id)

    return {
        "archived_at": now,
        "event_version": event_version,
        "sync_state": md_synced["sync_state"],
        "sync_mode": "box_cloud_verified" if md_synced["sync_state"] == "VERIFIED" else "local_demo_vault_only",
        "report_artifact_id": md_synced["artifact_id"],
        "audit_artifact_id": json_synced["artifact_id"],
        "box_remote_file_id": md_synced["box_file_id"],
        "box_web_url": md_synced["box_web_url"],
        "report_sha256": md_sha,
        "readback_sha256": md_synced["readback_sha256"],
        "report_filename": md_filename,
        "audit_bundle_filename": json_filename,
        "download_report_url": f"/api/box/archives/{md_filename}",
        "download_bundle_url": f"/api/box/archives/{json_filename}",
        "last_error": md_synced["last_error"],
    }


def list_box_vault_files(workspace_id: str = "demo") -> Dict[str, Any]:
    dirs = _vault_dirs()
    with get_db() as conn:
        art_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM archive_artifacts WHERE workspace_id = ? ORDER BY created_at DESC LIMIT 40",
                (workspace_id,),
            ).fetchall()
        ]
    # Include any legacy local files in demo workspace not yet in archive_artifacts
    seen = {a["local_filename"] for a in art_rows}
    archives = [
        {
            "artifact_id": a["artifact_id"],
            "task_id": a["task_id"],
            "filename": a["local_filename"],
            "size_bytes": a["size_bytes"],
            "sync_state": a["sync_state"],
            "box_file_id": a["box_file_id"],
            "box_web_url": a["box_web_url"],
            "content_sha256": a["content_sha256"],
            "readback_sha256": a["readback_sha256"],
            "last_error": a["last_error"],
            "updated_at": a["updated_at"],
            "download_url": f"/api/box/archives/{a['local_filename']}",
        }
        for a in art_rows
    ]
    if workspace_id == "demo":
        for p in sorted(dirs["archives"].glob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file() and p.name not in seen:
                archives.append(
                    {
                        "artifact_id": None,
                        "filename": p.name,
                        "size_bytes": p.stat().st_size,
                        "sync_state": "LOCAL_ONLY",
                        "box_file_id": None,
                        "updated_at": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
                        "download_url": f"/api/box/archives/{p.name}",
                    }
                )

    # OBS-04 FIX: Return FULL invoice text (`content` + `preview`), never truncating Total Amount Due!
    invoices = []
    for p in sorted(dirs["invoices"].glob("*")):
        if p.is_file():
            full_text = p.read_text(encoding="utf-8", errors="ignore")
            invoices.append(
                {
                    "filename": p.name,
                    "size_bytes": p.stat().st_size,
                    "content": full_text,
                    "preview": full_text,
                }
            )
    return {
        "policy": read_active_policy(workspace_id),
        "archives": archives,
        "sample_invoices": invoices,
    }


def create_sprite_checkpoint_if_available(label: str) -> Dict[str, Any]:
    if is_running_in_sprite() and shutil.which("sprite-env"):
        try:
            out = subprocess.check_output(["sprite-env", "checkpoint", "list"], timeout=5, stderr=subprocess.DEVNULL)
            existing = json.loads(out.decode("utf-8", "ignore"))
            return {
                "supported": True,
                "mode": "Fly.io Sprites 2 Persistent Filesystem",
                "label": label,
                "checkpoints_visible": len(existing) if isinstance(existing, list) else 0,
            }
        except Exception as exc:
            return {"supported": False, "reason": str(exc), "label": label}
    return {"supported": False, "mode": "SQLite WAL + SHA-256 Ledger", "label": label}
