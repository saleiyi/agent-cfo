import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("AGENT_CFO_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "agent_cfo.db"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS treasury_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                monthly_budget_limit REAL NOT NULL DEFAULT 500.0,
                single_tx_limit REAL NOT NULL DEFAULT 250.0,
                reserved_spend REAL NOT NULL DEFAULT 0.0,
                require_human_approval INTEGER NOT NULL DEFAULT 1,
                strict_invoice_default INTEGER NOT NULL DEFAULT 1,
                no_lockin_default INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS agent_permissions (
                agent_id TEXT PRIMARY KEY,
                agent_name TEXT NOT NULL,
                role TEXT NOT NULL,
                max_single_tx_usd REAL NOT NULL,
                monthly_quota_usd REAL NOT NULL,
                used_month_usd REAL NOT NULL DEFAULT 0.0,
                can_execute_payment INTEGER NOT NULL DEFAULT 0,
                sandbox_isolated INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'ACTIVE'
            );

            CREATE TABLE IF NOT EXISTS procurement_tasks (
                task_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL,
                requester TEXT NOT NULL DEFAULT 'Enterprise Admin',
                raw_prompt TEXT NOT NULL,
                parsed_requirements_json TEXT NOT NULL,
                scout_report_json TEXT NOT NULL,
                analyst_report_json TEXT NOT NULL,
                auditor_report_json TEXT NOT NULL,
                treasury_decision_json TEXT NOT NULL,
                cfo_summary_json TEXT NOT NULL,
                selected_vendor_id TEXT,
                selected_vendor_name TEXT,
                estimated_monthly_usd REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                box_archive_json TEXT,
                sprite_checkpoint_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS approval_orders (
                po_number TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                vendor_name TEXT NOT NULL,
                plan_name TEXT NOT NULL,
                monthly_cost_usd REAL NOT NULL,
                annual_projected_usd REAL NOT NULL,
                budget_cap_usd REAL NOT NULL,
                policy_compliant INTEGER NOT NULL,
                status TEXT NOT NULL,
                approver TEXT,
                decision_note TEXT,
                decided_at TEXT,
                revoked_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES procurement_tasks(task_id)
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                task_id TEXT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'INFO',
                details_json TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memory_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                summary_text TEXT NOT NULL,
                category TEXT NOT NULL,
                vendor_name TEXT,
                monthly_cost_usd REAL,
                outcome TEXT NOT NULL,
                tokens_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

        row = conn.execute("SELECT id FROM treasury_config WHERE id = 1").fetchone()
        if not row:
            conn.execute(
                """
                INSERT INTO treasury_config (
                    id, monthly_budget_limit, single_tx_limit, reserved_spend,
                    require_human_approval, strict_invoice_default, no_lockin_default, updated_at
                ) VALUES (1, 500.0, 250.0, 0.0, 1, 1, 1, ?)
                """,
                (utc_now_iso(),),
            )

        perms = [
            ("agent-cfo", "Agent CFO", "Central Orchestrator & Decision Synthesis", 0.0, 500.0, 0.0, 0, 1, "ACTIVE"),
            ("scout-agent", "Scout Agent", "Sandboxed Vendor Discovery & Quote Scraping", 0.0, 0.0, 0.0, 0, 1, "ACTIVE"),
            ("analyst-agent", "Analyst Agent", "TCO Modeling, Variance & ROI Optimization", 0.0, 0.0, 0.0, 0, 1, "ACTIVE"),
            ("auditor-agent", "Auditor Agent", "Box Policy Compliance & Sprites Infra Audit", 0.0, 0.0, 0.0, 0, 1, "ACTIVE"),
            ("treasury-agent", "Treasury Agent", "Deterministic Budget Guard & PO Issuance", 250.0, 500.0, 0.0, 0, 1, "ACTIVE"),
        ]
        for p in perms:
            conn.execute(
                """
                INSERT OR IGNORE INTO agent_permissions (
                    agent_id, agent_name, role, max_single_tx_usd, monthly_quota_usd,
                    used_month_usd, can_execute_payment, sandbox_isolated, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                p,
            )


def append_audit_log(
    actor: str,
    action: str,
    details: Dict[str, Any],
    task_id: Optional[str] = None,
    severity: str = "INFO",
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    def _insert(c: sqlite3.Connection) -> Dict[str, Any]:
        last = c.execute("SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = last["entry_hash"] if last else "GENESIS_00000000000000000000000000000000"
        ts = utc_now_iso()
        details_str = json.dumps(details, sort_keys=True, ensure_ascii=False)
        payload = f"{ts}|{task_id or ''}|{actor}|{action}|{severity}|{details_str}|{prev_hash}"
        entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        cur = c.execute(
            """
            INSERT INTO audit_logs (timestamp, task_id, actor, action, severity, details_json, prev_hash, entry_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts, task_id, actor, action, severity, details_str, prev_hash, entry_hash),
        )
        return {
            "id": cur.lastrowid,
            "timestamp": ts,
            "task_id": task_id,
            "actor": actor,
            "action": action,
            "severity": severity,
            "details": details,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }

    if conn is not None:
        return _insert(conn)
    with get_db() as c:
        return _insert(c)


def verify_audit_chain() -> Dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY id ASC").fetchall()
    prev = "GENESIS_00000000000000000000000000000000"
    for r in rows:
        payload = f"{r['timestamp']}|{r['task_id'] or ''}|{r['actor']}|{r['action']}|{r['severity']}|{r['details_json']}|{prev}"
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if expected != r["entry_hash"] or r["prev_hash"] != prev:
            return {"valid": False, "checked_entries": len(rows), "broken_at_id": r["id"]}
        prev = r["entry_hash"]
    return {"valid": True, "checked_entries": len(rows), "head_hash": prev}
