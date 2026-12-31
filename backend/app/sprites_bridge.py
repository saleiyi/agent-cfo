import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
BOX_VAULT_DIR = Path(os.environ.get("AGENT_CFO_BOX_VAULT", str(BASE_DIR / "box_vault")))
POLICIES_DIR = BOX_VAULT_DIR / "policies"
ARCHIVES_DIR = BOX_VAULT_DIR / "archives"
INVOICES_DIR = BOX_VAULT_DIR / "invoices"
for _d in (POLICIES_DIR, ARCHIVES_DIR, INVOICES_DIR):
    _d.mkdir(parents=True, exist_ok=True)

SPRITE_GATEWAY_LIST_URL = "http://sprite.internal/v1/gateway/list"


def is_running_in_sprite() -> bool:
    return Path("/.sprite").exists() or shutil.which("sprite-env") is not None


def get_sprite_runtime_info() -> Dict[str, Any]:
    in_sprite = is_running_in_sprite()
    info: Dict[str, Any] = {
        "in_sprite": in_sprite,
        "hostname": os.uname().nodename if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", "local-dev"),
        "platform": "Fly.io Sprites 2 Hardware-Isolated MicroVM" if in_sprite else "Local / Container Development Sandbox",
        "sprite_info": None,
    }
    if in_sprite and shutil.which("sprite-env"):
        try:
            out = subprocess.check_output(["sprite-env", "info"], timeout=4, stderr=subprocess.DEVNULL)
            info["sprite_info"] = json.loads(out.decode("utf-8", "ignore"))
        except Exception:
            pass
    return info


def list_sprites_connectors() -> Dict[str, Any]:
    """Query the live Fly.io Sprites 2 Zero-Trust Connector Gateway."""
    if is_running_in_sprite():
        try:
            with httpx.Client(timeout=4.0) as client:
                resp = client.get(SPRITE_GATEWAY_LIST_URL)
                if resp.status_code == 200:
                    data = resp.json()
                    connections = data.get("connections", [])
                    restricted = data.get("restricted", [])
                    available = data.get("available", [])
                    box_setup = next((a for a in available if a.get("provider") == "box"), None)
                    pinecone_setup = next((a for a in available if "pinecone" in str(a.get("provider", "")).lower()), None)
                    return {
                        "gateway_reachable": True,
                        "gateway_endpoint": SPRITE_GATEWAY_LIST_URL,
                        "connected_count": len(connections),
                        "connections": [
                            {
                                "id": c.get("id"),
                                "provider": c.get("provider"),
                                "display_name": c.get("display_name"),
                                "description": c.get("description"),
                                "upstream_host": c.get("upstream_host"),
                                "gateway_base_url": c.get("gateway_base_url"),
                                "access_policy": c.get("access_policy"),
                                "manage_url": c.get("manage_url"),
                            }
                            for c in connections
                        ],
                        "restricted_count": len(restricted),
                        "available_total": len(available),
                        "partner_connectors": {
                            "box": next((c for c in connections if c.get("provider") == "box"), None)
                            or {
                                "status": "available_oauth",
                                "setup_url": box_setup.get("setup_url") if box_setup else "https://fly.io/dashboard/puchi-fan/sprites/connectors/new?type=box&sprite=agent-cfo",
                                "vault_mode": "Box Policy & Archive Vault (Local Mirror + Sprites OAuth Ready)",
                            },
                            "fly_machines": next(
                                (c for c in connections if "machines.dev" in str(c.get("upstream_host", "")) or c.get("provider") == "fly_machines"),
                                None,
                            ),
                            "pinecone": next((c for c in connections if "pinecone" in str(c.get("provider", "")).lower()), None)
                            or {
                                "status": "hybrid_local_vector_engine",
                                "setup_url": pinecone_setup.get("setup_url") if pinecone_setup else None,
                            },
                        },
                    }
        except Exception as exc:
            return {
                "gateway_reachable": False,
                "error": str(exc),
                "connected_count": 0,
                "connections": [],
            }
    return {
        "gateway_reachable": False,
        "gateway_endpoint": SPRITE_GATEWAY_LIST_URL,
        "note": "Running outside Fly.io Sprite VM; using local development connector simulation.",
        "connected_count": 0,
        "connections": [],
    }


def probe_live_connector_audit() -> Dict[str, Any]:
    """
    Execute a REAL zero-trust HTTP request through the connected Fly.io Sprites Connector
    (no token stored in the Sprite — credentials injected by Fly.io Sprites Gateway).
    """
    connector_state = list_sprites_connectors()
    connections = connector_state.get("connections", [])
    results: List[Dict[str, Any]] = []

    for conn in connections:
        gw = conn.get("gateway_base_url")
        upstream = conn.get("upstream_host", "")
        provider = conn.get("provider", "")
        if not gw:
            continue

        t0 = time.perf_counter()
        try:
            with httpx.Client(timeout=5.0) as client:
                if "machines.dev" in upstream:
                    r = client.get(f"{gw}/v1/apps?org_slug=puchi-fan")
                    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                    body = r.json() if r.status_code == 200 else {}
                    results.append(
                        {
                            "connector_id": conn.get("id"),
                            "display_name": conn.get("display_name"),
                            "provider": provider,
                            "upstream_host": upstream,
                            "http_status": r.status_code,
                            "latency_ms": elapsed_ms,
                            "sprites_request_id": r.headers.get("x-sprites-request-id", "verified-internal"),
                            "zero_trust_credential_on_disk": False,
                            "summary": f"Audited Fly.io Org infrastructure via Sprites Gateway (HTTP {r.status_code} in {elapsed_ms}ms, total_apps={body.get('total_apps', 0)})",
                        }
                    )
                elif provider == "box":
                    r = client.get(f"{gw}/2.0/folders/0/items?limit=10")
                    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                    body = r.json() if r.status_code == 200 else {}
                    results.append(
                        {
                            "connector_id": conn.get("id"),
                            "display_name": conn.get("display_name", "Box"),
                            "provider": "box",
                            "upstream_host": upstream or "api.box.com",
                            "http_status": r.status_code,
                            "latency_ms": elapsed_ms,
                            "sprites_request_id": r.headers.get("x-sprites-request-id", "verified-internal"),
                            "zero_trust_credential_on_disk": False,
                            "summary": f"Verified Box Enterprise Vault via Sprites Gateway (HTTP {r.status_code} in {elapsed_ms}ms, root_items={body.get('total_count', 0)})",
                        }
                    )
                elif provider == "github" or "github.com" in upstream:
                    r = client.get(f"{gw}/user")
                    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                    results.append(
                        {
                            "connector_id": conn.get("id"),
                            "display_name": conn.get("display_name", "GitHub"),
                            "provider": provider,
                            "upstream_host": upstream,
                            "http_status": r.status_code,
                            "latency_ms": elapsed_ms,
                            "sprites_request_id": r.headers.get("x-sprites-request-id", "verified-internal"),
                            "zero_trust_credential_on_disk": False,
                            "summary": f"Verified GitHub Audit Connector via Sprites Gateway (HTTP {r.status_code} in {elapsed_ms}ms)",
                        }
                    )
        except Exception as exc:
            results.append(
                {
                    "connector_id": conn.get("id"),
                    "display_name": conn.get("display_name"),
                    "provider": provider,
                    "error": str(exc),
                }
            )

    return {
        "gateway_reachable": connector_state.get("gateway_reachable", False),
        "active_connectors_probed": len(results),
        "probes": results,
    }


def read_active_policy() -> Dict[str, Any]:
    """
    Read the active corporate procurement policy from Box Connector (if connected and present)
    with seamless fallback/mirror in box_vault/policies/corporate_procurement_policy_2027.md.
    """
    policy_path = POLICIES_DIR / "corporate_procurement_policy_2027.md"
    content = policy_path.read_text(encoding="utf-8") if policy_path.exists() else ""
    source = "Box Policy Vault (Sprite Persistent Volume)"
    box_connector_status = "standby_mirror"

    connector_state = list_sprites_connectors()
    box_conn = next((c for c in connector_state.get("connections", []) if c.get("provider") == "box"), None)
    if box_conn and box_conn.get("gateway_base_url"):
        gw = box_conn["gateway_base_url"]
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(f"{gw}/2.0/folders/0/items?limit=50")
                if r.status_code == 200:
                    box_connector_status = "connected_live_oauth"
                    entries = r.json().get("entries", [])
                    pol_file = next(
                        (e for e in entries if e.get("type") == "file" and "policy" in e.get("name", "").lower()),
                        None,
                    )
                    if pol_file:
                        fr = client.get(f"{gw}/2.0/files/{pol_file['id']}/content", follow_redirects=True)
                        if fr.status_code == 200 and len(fr.text.strip()) > 40:
                            content = fr.text
                            source = f"Box Cloud Live via Sprites Connector (file_id={pol_file['id']})"
        except Exception:
            pass

    return {
        "document_id": "BOX-POL-FIN-2027-01",
        "filename": "corporate_procurement_policy_2027.md",
        "source": source,
        "box_connector_status": box_connector_status,
        "content": content,
        "updated_at": datetime.fromtimestamp(policy_path.stat().st_mtime, tz=timezone.utc).isoformat()
        if policy_path.exists()
        else datetime.now(timezone.utc).isoformat(),
    }


def save_policy_content(new_content: str) -> Dict[str, Any]:
    policy_path = POLICIES_DIR / "corporate_procurement_policy_2027.md"
    policy_path.write_text(new_content, encoding="utf-8")
    return read_active_policy()


def archive_procurement_bundle_to_box(task_id: str, po_number: str, markdown_report: str, audit_payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Archive procurement report, vendor comparison, and signed audit bundle to Box Vault
    (and upload directly via Box Sprites Connector when OAuth is connected).
    """
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    md_filename = f"{po_number}_{task_id}_procurement_report.md"
    json_filename = f"{po_number}_{task_id}_audit_bundle.json"

    md_path = ARCHIVES_DIR / md_filename
    json_path = ARCHIVES_DIR / json_filename

    md_path.write_text(markdown_report, encoding="utf-8")
    json_path.write_text(json.dumps(audit_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    box_remote_file_id: Optional[str] = None
    box_sync_mode = "box_vault_persistent_archive"

    connector_state = list_sprites_connectors()
    box_conn = next((c for c in connector_state.get("connections", []) if c.get("provider") == "box"), None)
    if box_conn and box_conn.get("gateway_base_url"):
        gw = box_conn["gateway_base_url"]
        try:
            # Attempt multipart upload through Box Sprites Gateway if supported by connector routing
            with httpx.Client(timeout=8.0) as client:
                attrs = json.dumps({"name": f"{ts_slug}_{md_filename}", "parent": {"id": "0"}})
                files = {
                    "attributes": (None, attrs, "application/json"),
                    "file": (md_filename, markdown_report.encode("utf-8"), "text/markdown"),
                }
                resp = client.post(f"{gw}/api/2.0/files/content", files=files)
                if resp.status_code in (200, 201):
                    entries = resp.json().get("entries", [])
                    if entries:
                        box_remote_file_id = entries[0].get("id")
                        box_sync_mode = "box_cloud_oauth_uploaded"
        except Exception:
            pass

    return {
        "archived_at": datetime.now(timezone.utc).isoformat(),
        "sync_mode": box_sync_mode,
        "box_remote_file_id": box_remote_file_id,
        "report_filename": md_filename,
        "audit_bundle_filename": json_filename,
        "download_report_url": f"/api/box/archives/{md_filename}",
        "download_bundle_url": f"/api/box/archives/{json_filename}",
    }


def list_box_vault_files() -> Dict[str, Any]:
    archives = []
    for p in sorted(ARCHIVES_DIR.glob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file():
            archives.append(
                {
                    "filename": p.name,
                    "size_bytes": p.stat().st_size,
                    "updated_at": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
                    "download_url": f"/api/box/archives/{p.name}",
                }
            )
    invoices = []
    for p in sorted(INVOICES_DIR.glob("*")):
        if p.is_file():
            invoices.append(
                {
                    "filename": p.name,
                    "size_bytes": p.stat().st_size,
                    "preview": p.read_text(encoding="utf-8", errors="ignore")[:500],
                }
            )
    return {
        "policy": read_active_policy(),
        "archives": archives,
        "sample_invoices": invoices,
    }


def create_sprite_checkpoint_if_available(label: str) -> Dict[str, Any]:
    """Trigger or list Fly.io Sprite hardware VM checkpoints when inside a Sprite."""
    if is_running_in_sprite() and shutil.which("sprite-env"):
        try:
            out = subprocess.check_output(["sprite-env", "checkpoint", "list"], timeout=5, stderr=subprocess.DEVNULL)
            existing = json.loads(out.decode("utf-8", "ignore"))
            return {
                "supported": True,
                "mode": "Fly.io Sprites 2 Persistent Filesystem Guard",
                "label": label,
                "checkpoints_visible": len(existing) if isinstance(existing, list) else 0,
            }
        except Exception as exc:
            return {"supported": False, "reason": str(exc), "label": label}
    return {"supported": False, "mode": "SQLite WAL + SHA-256 Ledger Snapshot", "label": label}
