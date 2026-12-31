import hashlib
import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("AGENT_CFO_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "agent_cfo.db"

_AUDIT_LOCK = threading.Lock()
GENESIS_HASH = "GENESIS_00000000000000000000000000000000"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def usd_to_minor(val: Any) -> int:
    d = Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(d * 100)


def minor_to_usd(minor: int) -> float:
    return float((Decimal(int(minor)) / Decimal(100)).quantize(Decimal("0.01")))


def _get_db_path() -> Path:
    data_dir = Path(os.environ.get("AGENT_CFO_DATA_DIR", str(BASE_DIR / "data")))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "agent_cfo.db"


@contextmanager
def get_db(immediate: bool = False):
    db_file = _get_db_path()
    conn = sqlite3.connect(str(db_file), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        conn.execute("BEGIN IMMEDIATE;" if immediate else "BEGIN;")
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
        raise
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_db() -> None:
    with get_db(immediate=True) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS treasury_config (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL UNIQUE DEFAULT 'demo',
                currency TEXT NOT NULL DEFAULT 'USD',
                period TEXT NOT NULL DEFAULT '2027-01',
                monthly_budget_limit REAL NOT NULL DEFAULT 500.0,
                single_tx_limit REAL NOT NULL DEFAULT 250.0,
                reserved_spend REAL NOT NULL DEFAULT 0.0,
                monthly_budget_minor INTEGER NOT NULL DEFAULT 50000,
                single_tx_limit_minor INTEGER NOT NULL DEFAULT 25000,
                reserved_minor INTEGER NOT NULL DEFAULT 0,
                require_human_approval INTEGER NOT NULL DEFAULT 1,
                strict_invoice_default INTEGER NOT NULL DEFAULT 1,
                no_lockin_default INTEGER NOT NULL DEFAULT 1,
                revision INTEGER NOT NULL DEFAULT 1,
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

            CREATE TABLE IF NOT EXISTS policy_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'demo',
                version TEXT NOT NULL,
                document_id TEXT NOT NULL DEFAULT 'BOX-POL-FIN-2027-01',
                source TEXT NOT NULL,
                box_file_id TEXT,
                box_file_version TEXT,
                content_sha256 TEXT NOT NULL,
                parsed_rules_json TEXT NOT NULL,
                content TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT 'system',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                UNIQUE(workspace_id, version)
            );

            CREATE TABLE IF NOT EXISTS procurement_tasks (
                task_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'demo',
                idempotency_key TEXT NOT NULL,
                payload_hash TEXT NOT NULL DEFAULT '',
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
                budget_minor INTEGER NOT NULL DEFAULT 0,
                recommended_minor INTEGER NOT NULL DEFAULT 0,
                currency TEXT NOT NULL DEFAULT 'USD',
                policy_version TEXT NOT NULL DEFAULT 'v1',
                revision INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                box_archive_json TEXT,
                sprite_checkpoint_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS approval_orders (
                po_number TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'demo',
                task_id TEXT NOT NULL,
                vendor_name TEXT NOT NULL,
                plan_name TEXT NOT NULL,
                monthly_cost_usd REAL NOT NULL,
                monthly_cost_minor INTEGER NOT NULL DEFAULT 0,
                annual_projected_usd REAL NOT NULL,
                budget_cap_usd REAL NOT NULL,
                budget_cap_minor INTEGER NOT NULL DEFAULT 0,
                policy_compliant INTEGER NOT NULL,
                policy_version TEXT NOT NULL DEFAULT 'v1',
                revision INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                approver TEXT,
                decision_note TEXT,
                decision_idempotency_key TEXT,
                decided_at TEXT,
                revoked_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES procurement_tasks(task_id)
            );

            CREATE TABLE IF NOT EXISTS invoices (
                invoice_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'demo',
                source TEXT NOT NULL DEFAULT 'manual',
                filename TEXT,
                box_file_id TEXT,
                box_file_version TEXT,
                content_sha256 TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                invoice_number TEXT,
                vendor_name TEXT,
                currency TEXT,
                subtotal_minor INTEGER,
                tax_minor INTEGER,
                discount_minor INTEGER,
                total_minor INTEGER,
                amount_due_minor INTEGER,
                extraction_status TEXT NOT NULL,
                audit_verdict TEXT NOT NULL,
                result_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS archive_artifacts (
                artifact_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'demo',
                task_id TEXT NOT NULL,
                po_number TEXT,
                event_version INTEGER NOT NULL DEFAULT 1,
                artifact_type TEXT NOT NULL,
                local_filename TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                sync_state TEXT NOT NULL DEFAULT 'LOCAL_ONLY',
                box_file_id TEXT,
                box_file_version TEXT,
                box_web_url TEXT,
                readback_sha256 TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                synced_at TEXT,
                verified_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(workspace_id, task_id, event_version, artifact_type)
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT,
                workspace_id TEXT NOT NULL DEFAULT 'demo',
                timestamp TEXT NOT NULL,
                task_id TEXT,
                actor TEXT NOT NULL,
                actor_type TEXT NOT NULL DEFAULT 'SYSTEM',
                action TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'INFO',
                details_json TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL,
                schema_version TEXT NOT NULL DEFAULT '1.1'
            );

            CREATE TABLE IF NOT EXISTS memory_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'demo',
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

        # Migrate legacy V1.0 treasury_config if it still carries CHECK (id = 1)
        tbl_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='treasury_config'"
        ).fetchone()
        if tbl_sql_row and "CHECK (id = 1)" in (tbl_sql_row["sql"] or ""):
            conn.executescript(
                """
                CREATE TABLE treasury_config_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL UNIQUE DEFAULT 'demo',
                    currency TEXT NOT NULL DEFAULT 'USD',
                    period TEXT NOT NULL DEFAULT '2027-01',
                    monthly_budget_limit REAL NOT NULL DEFAULT 500.0,
                    single_tx_limit REAL NOT NULL DEFAULT 250.0,
                    reserved_spend REAL NOT NULL DEFAULT 0.0,
                    monthly_budget_minor INTEGER NOT NULL DEFAULT 50000,
                    single_tx_limit_minor INTEGER NOT NULL DEFAULT 25000,
                    reserved_minor INTEGER NOT NULL DEFAULT 0,
                    require_human_approval INTEGER NOT NULL DEFAULT 1,
                    strict_invoice_default INTEGER NOT NULL DEFAULT 1,
                    no_lockin_default INTEGER NOT NULL DEFAULT 1,
                    revision INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO treasury_config_new (
                    workspace_id, currency, period, monthly_budget_limit, single_tx_limit, reserved_spend,
                    monthly_budget_minor, single_tx_limit_minor, reserved_minor,
                    require_human_approval, strict_invoice_default, no_lockin_default, revision, updated_at
                )
                SELECT
                    'demo', 'USD', '2027-01', monthly_budget_limit, single_tx_limit, reserved_spend,
                    CAST(ROUND(monthly_budget_limit * 100) AS INTEGER),
                    CAST(ROUND(single_tx_limit * 100) AS INTEGER),
                    CAST(ROUND(reserved_spend * 100) AS INTEGER),
                    require_human_approval, strict_invoice_default, no_lockin_default, 1, updated_at
                FROM treasury_config;
                DROP TABLE treasury_config;
                ALTER TABLE treasury_config_new RENAME TO treasury_config;
                """
            )

        # Safe backward-compatible migrations for existing V1.0 tables
        _ensure_column(conn, "treasury_config", "workspace_id", "TEXT NOT NULL DEFAULT 'demo'")
        _ensure_column(conn, "treasury_config", "currency", "TEXT NOT NULL DEFAULT 'USD'")
        _ensure_column(conn, "treasury_config", "period", "TEXT NOT NULL DEFAULT '2027-01'")
        _ensure_column(conn, "treasury_config", "monthly_budget_minor", "INTEGER NOT NULL DEFAULT 50000")
        _ensure_column(conn, "treasury_config", "single_tx_limit_minor", "INTEGER NOT NULL DEFAULT 25000")
        _ensure_column(conn, "treasury_config", "reserved_minor", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "treasury_config", "revision", "INTEGER NOT NULL DEFAULT 1")

        _ensure_column(conn, "procurement_tasks", "workspace_id", "TEXT NOT NULL DEFAULT 'demo'")
        _ensure_column(conn, "procurement_tasks", "payload_hash", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "procurement_tasks", "budget_minor", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "procurement_tasks", "recommended_minor", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "procurement_tasks", "currency", "TEXT NOT NULL DEFAULT 'USD'")
        _ensure_column(conn, "procurement_tasks", "policy_version", "TEXT NOT NULL DEFAULT 'v1'")
        _ensure_column(conn, "procurement_tasks", "revision", "INTEGER NOT NULL DEFAULT 1")

        _ensure_column(conn, "approval_orders", "workspace_id", "TEXT NOT NULL DEFAULT 'demo'")
        _ensure_column(conn, "approval_orders", "monthly_cost_minor", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "approval_orders", "budget_cap_minor", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "approval_orders", "policy_version", "TEXT NOT NULL DEFAULT 'v1'")
        _ensure_column(conn, "approval_orders", "revision", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "approval_orders", "decision_idempotency_key", "TEXT")

        _ensure_column(conn, "audit_logs", "event_id", "TEXT")
        _ensure_column(conn, "audit_logs", "workspace_id", "TEXT NOT NULL DEFAULT 'demo'")
        _ensure_column(conn, "audit_logs", "actor_type", "TEXT NOT NULL DEFAULT 'SYSTEM'")
        _ensure_column(conn, "audit_logs", "schema_version", "TEXT NOT NULL DEFAULT '1.1'")

        _ensure_column(conn, "memory_entries", "workspace_id", "TEXT NOT NULL DEFAULT 'demo'")

        # Sync minor units on any existing V1.0 rows
        t_rows = conn.execute("SELECT id, monthly_budget_limit, single_tx_limit, reserved_spend, monthly_budget_minor FROM treasury_config").fetchall()
        for r in t_rows:
            conn.execute(
                """
                UPDATE treasury_config
                SET monthly_budget_minor = ?, single_tx_limit_minor = ?, reserved_minor = ?
                WHERE id = ?
                """,
                (
                    usd_to_minor(r["monthly_budget_limit"]),
                    usd_to_minor(r["single_tx_limit"]),
                    usd_to_minor(r["reserved_spend"]),
                    r["id"],
                ),
            )

        o_rows = conn.execute("SELECT po_number, monthly_cost_usd, budget_cap_usd, monthly_cost_minor, status FROM approval_orders").fetchall()
        for r in o_rows:
            if r["monthly_cost_minor"] == 0 and r["monthly_cost_usd"] > 0:
                conn.execute(
                    "UPDATE approval_orders SET monthly_cost_minor = ?, budget_cap_minor = ? WHERE po_number = ?",
                    (usd_to_minor(r["monthly_cost_usd"]), usd_to_minor(r["budget_cap_usd"]), r["po_number"]),
                )

        # Ensure default 'demo' workspace treasury row exists
        ensure_workspace_treasury(conn, "demo")

        perms = [
            ("agent-cfo", "Agent CFO", "Central Orchestrator & Structured Intent Parser", 0.0, 500.0, 0.0, 0, 1, "ACTIVE"),
            ("scout-agent", "Scout Agent", "Subprocess-Isolated Vendor Discovery & Sanitization", 0.0, 0.0, 0.0, 0, 1, "ACTIVE"),
            ("analyst-agent", "Analyst Agent", "Deterministic TCO, Reserve Buffer & Variance Engine", 0.0, 0.0, 0.0, 0, 1, "ACTIVE"),
            ("auditor-agent", "Auditor Agent", "Box Policy, Invoice & Sprites Gateway Auditor", 0.0, 0.0, 0.0, 0, 1, "ACTIVE"),
            ("treasury-agent", "Treasury Agent", "ACID Budget Guard, Reservation & PO Engine", 250.0, 500.0, 0.0, 0, 1, "ACTIVE"),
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


def ensure_workspace_treasury(conn: sqlite3.Connection, workspace_id: str) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM treasury_config WHERE workspace_id = ?", (workspace_id,)).fetchone()
    if row:
        return dict(row)
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO treasury_config (
            workspace_id, currency, period,
            monthly_budget_limit, single_tx_limit, reserved_spend,
            monthly_budget_minor, single_tx_limit_minor, reserved_minor,
            require_human_approval, strict_invoice_default, no_lockin_default, revision, updated_at
        ) VALUES (?, 'USD', '2027-01', 500.0, 250.0, 0.0, 50000, 25000, 0, 1, 1, 1, 1, ?)
        """,
        (workspace_id, now),
    )
    return dict(conn.execute("SELECT * FROM treasury_config WHERE workspace_id = ?", (workspace_id,)).fetchone())


def append_audit_log(
    actor: str,
    action: str,
    details: Dict[str, Any],
    task_id: Optional[str] = None,
    severity: str = "INFO",
    workspace_id: str = "demo",
    actor_type: str = "SYSTEM",
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    def _insert(c: sqlite3.Connection) -> Dict[str, Any]:
        last = c.execute("SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = last["entry_hash"] if last else GENESIS_HASH
        ts = utc_now_iso()
        event_id = f"EVT-{uuid.uuid4().hex[:10].upper()}"
        details_str = json.dumps(details, sort_keys=True, ensure_ascii=False)
        # Keep hash formula 100% backward compatible with existing V1.0 audit entries!
        payload = f"{ts}|{task_id or ''}|{actor}|{action}|{severity}|{details_str}|{prev_hash}"
        entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        cur = c.execute(
            """
            INSERT INTO audit_logs (
                event_id, workspace_id, timestamp, task_id, actor, actor_type,
                action, severity, details_json, prev_hash, entry_hash, schema_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '1.1')
            """,
            (event_id, workspace_id, ts, task_id, actor, actor_type, action, severity, details_str, prev_hash, entry_hash),
        )
        return {
            "id": cur.lastrowid,
            "event_id": event_id,
            "workspace_id": workspace_id,
            "timestamp": ts,
            "task_id": task_id,
            "actor": actor,
            "actor_type": actor_type,
            "action": action,
            "severity": severity,
            "details": details,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }

    if conn is not None:
        return _insert(conn)
    with _AUDIT_LOCK:
        with get_db(immediate=True) as c:
            return _insert(c)


def verify_audit_chain() -> Dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY id ASC").fetchall()
    prev = GENESIS_HASH
    for r in rows:
        payload = f"{r['timestamp']}|{r['task_id'] or ''}|{r['actor']}|{r['action']}|{r['severity']}|{r['details_json']}|{prev}"
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if expected != r["entry_hash"] or r["prev_hash"] != prev:
            return {
                "valid": False,
                "tamper_evident_mode": "SHA-256 local hash chain (detects post-hoc DB edits)",
                "checked_entries": len(rows),
                "broken_at_id": r["id"],
                "expected_hash_prefix": expected[:16],
                "actual_hash_prefix": str(r["entry_hash"])[:16],
            }
        prev = r["entry_hash"]
    return {
        "valid": True,
        "tamper_evident_mode": "SHA-256 local hash chain (detects post-hoc DB edits)",
        "checked_entries": len(rows),
        "head_hash": prev,
    }
