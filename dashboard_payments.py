"""Per-dashboard payment, 30-day interactive access, permanent report downloads, and admin APIs."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from typing import Any

from flask import Blueprint, g, jsonify, request, send_file
from werkzeug.utils import secure_filename

import cashfree_gateway
import database
import mailer


blueprint = Blueprint("dashboard_payments", __name__, url_prefix="/api/dashboard-payments")
logger = logging.getLogger(__name__)

def _credential_problem() -> str:
    """Return a secret-safe explanation from the centralized Cashfree validator."""
    validation = cashfree_gateway.configuration_validation()
    if validation["configured"]:
        return ""
    return "; ".join(validation["issues"]) or "Cashfree configuration is invalid."

ACCESS_VALIDITY_DAYS = 30
PRICING = {
    "INR": {"amount": 99.00, "minor": 9900, "symbol": "₹", "country": "IN", "label": "India (INR)"},
    "USD": {"amount": 2.00, "minor": 200, "symbol": "$", "country": "INTL", "label": "International (USD)"},
}
PRICE_RUPEES = PRICING["INR"]["amount"]
PRICE_PAISE = PRICING["INR"]["minor"]

MAX_DASHBOARD_JSON_BYTES = 45 * 1024 * 1024
MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024
MAX_ARTIFACT_REQUEST_BYTES = MAX_ARTIFACT_BYTES + 1024 * 1024
ARTIFACT_CHUNK_BYTES = 1024 * 1024
ARTIFACT_TYPES = {
    "dashboard_pdf": (".pdf", "application/pdf"),
    "report_pdf": (".pdf", "application/pdf"),
    "csv": (".csv", "text/csv; charset=utf-8"),
    "xlsx": (".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "json": (".json", "application/json; charset=utf-8"),
    "html_export": (".html", "text/html; charset=utf-8"),
    "chart_png": (".png", "image/png"),
}


def price_spec(currency: str = "INR") -> dict[str, Any]:
    code = str(currency or "INR").strip().upper()
    if code not in PRICING:
        raise ValueError("Unsupported currency. Choose INR or USD.")
    return {"currency": code, **PRICING[code]}


def _to_minor_units(value: Any) -> int | None:
    try:
        amount = Decimal(str(value))
        return int((amount * 100).quantize(Decimal("1")))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _cashfree_amount_paise(value: Any) -> int | None:
    return _to_minor_units(value)


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _compute_access_window(granted_at: str | None, expires_at: str | None) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    granted_dt = _parse_utc(granted_at) or now
    expires_dt = _parse_utc(expires_at)
    if expires_dt is None:
        expires_dt = granted_dt + timedelta(days=ACCESS_VALIDITY_DAYS)
    seconds_left = (expires_dt - now).total_seconds()
    is_active = seconds_left > 0
    remaining_days = max(0, int(math.ceil(seconds_left / 86400))) if is_active else 0
    return {
        "granted_at_iso": granted_dt.isoformat(),
        "expires_at_iso": expires_dt.isoformat(),
        "is_interactive_active": is_active,
        "is_expired": not is_active,
        "remaining_days": remaining_days,
    }


def init_db() -> None:
    """Apply additive dashboard-payment schema v2 without replacing legacy tables."""
    conn = database.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gw_dashboard_payment_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dashboards (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                dataset_name TEXT NOT NULL DEFAULT '',
                dashboard_type TEXT NOT NULL DEFAULT 'Analytics',
                dashboard_json TEXT NOT NULL,
                config_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT,
                UNIQUE(id, user_id),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        dash_cols = {row["name"] for row in conn.execute("PRAGMA table_info(dashboards)").fetchall()}
        for col, defn in {
            "dashboard_type": "TEXT NOT NULL DEFAULT 'Analytics'",
            "config_json": "TEXT NOT NULL DEFAULT '{}'",
            "updated_at": "TEXT",
        }.items():
            if col not in dash_cols:
                conn.execute(f"ALTER TABLE dashboards ADD COLUMN {col} {defn}")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reports (
                id TEXT PRIMARY KEY,
                dashboard_id TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                report_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(id, dashboard_id, user_id),
                FOREIGN KEY(dashboard_id, user_id)
                    REFERENCES dashboards(id, user_id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )

        payment_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(payments)").fetchall()
        }
        additions = {
            "dashboard_id": "TEXT REFERENCES dashboards(id) ON DELETE CASCADE",
            "report_id": "TEXT REFERENCES reports(id) ON DELETE SET NULL",
            "gateway_provider": "TEXT NOT NULL DEFAULT ''",
            "gateway_session_id": "TEXT",
            "gateway_transaction_id": "TEXT",
            "access_type": "TEXT NOT NULL DEFAULT 'PAID'",
            "download_permission": "INTEGER NOT NULL DEFAULT 0",
            "amount_paise": "INTEGER",
            "receipt_number": "TEXT",
            "refund_id": "TEXT",
            "refund_status": "TEXT NOT NULL DEFAULT 'NONE'",
            "refund_amount": "REAL NOT NULL DEFAULT 0",
            "refunded_at": "TEXT",
            "country_code": "TEXT NOT NULL DEFAULT 'IN'",
            "purchase_type": "TEXT NOT NULL DEFAULT 'INITIAL'",
            "access_expires_at": "TEXT",
            "gateway_response_json": "TEXT",
        }
        for column, definition in additions.items():
            if column not in payment_columns:
                conn.execute(f"ALTER TABLE payments ADD COLUMN {column} {definition}")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS special_access_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code_hash TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL DEFAULT 'Special access',
                is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1)),
                created_by INTEGER,
                updated_by INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(created_by) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY(updated_by) REFERENCES users(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dashboard_access (
                dashboard_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                access_type TEXT NOT NULL CHECK(access_type IN ('PAID', 'SPECIAL_CODE')),
                payment_id INTEGER,
                code_id INTEGER,
                granted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expires_at TEXT,
                last_renewed_at TEXT,
                renewal_count INTEGER NOT NULL DEFAULT 0,
                report_download_permanent INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(dashboard_id, user_id)
                    REFERENCES dashboards(id, user_id) ON DELETE CASCADE,
                FOREIGN KEY(payment_id) REFERENCES payments(id) ON DELETE SET NULL,
                FOREIGN KEY(code_id) REFERENCES special_access_codes(id) ON DELETE SET NULL,
                CHECK(
                    (access_type = 'PAID' AND payment_id IS NOT NULL AND code_id IS NULL)
                    OR
                    (access_type = 'SPECIAL_CODE' AND code_id IS NOT NULL)
                )
            )
            """
        )
        da_cols = {row["name"] for row in conn.execute("PRAGMA table_info(dashboard_access)").fetchall()}
        for col, defn in {
            "expires_at": "TEXT",
            "last_renewed_at": "TEXT",
            "renewal_count": "INTEGER NOT NULL DEFAULT 0",
            "report_download_permanent": "INTEGER NOT NULL DEFAULT 1",
        }.items():
            if col not in da_cols:
                conn.execute(f"ALTER TABLE dashboard_access ADD COLUMN {col} {defn}")

        # Backfill expires_at for existing access grants (30 days from granted_at)
        for da_row in conn.execute(
            "SELECT dashboard_id, granted_at FROM dashboard_access WHERE expires_at IS NULL OR trim(expires_at) = ''"
        ).fetchall():
            win = _compute_access_window(da_row["granted_at"], None)
            conn.execute(
                "UPDATE dashboard_access SET expires_at = ? WHERE dashboard_id = ?",
                (win["expires_at_iso"], da_row["dashboard_id"]),
            )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS special_access_redemptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code_id INTEGER NOT NULL,
                dashboard_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                redeemed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(code_id, dashboard_id),
                FOREIGN KEY(code_id) REFERENCES special_access_codes(id) ON DELETE RESTRICT,
                FOREIGN KEY(dashboard_id, user_id)
                    REFERENCES dashboards(id, user_id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS special_access_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                ip_hash TEXT NOT NULL,
                code_id INTEGER,
                succeeded INTEGER NOT NULL CHECK(succeeded IN (0, 1)),
                attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(code_id) REFERENCES special_access_codes(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dashboard_artifacts (
                id TEXT PRIMARY KEY,
                dashboard_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                artifact_type TEXT NOT NULL,
                file_name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                content BLOB NOT NULL,
                storage_path TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(dashboard_id, artifact_type),
                FOREIGN KEY(dashboard_id, user_id)
                    REFERENCES dashboards(id, user_id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        artifact_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(dashboard_artifacts)").fetchall()
        }
        if "storage_path" not in artifact_columns:
            conn.execute("ALTER TABLE dashboard_artifacts ADD COLUMN storage_path TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payment_webhooks (
                event_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL DEFAULT '',
                event_type TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                processing_status TEXT NOT NULL DEFAULT 'RECEIVED',
                received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                processed_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS download_history (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                dashboard_id TEXT NOT NULL,
                artifact_id TEXT,
                artifact_type TEXT NOT NULL,
                file_name TEXT NOT NULL,
                downloaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                ip_hash TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(dashboard_id) REFERENCES dashboards(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payment_receipts (
                id TEXT PRIMARY KEY,
                receipt_number TEXT NOT NULL UNIQUE,
                payment_row_id INTEGER NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                dashboard_id TEXT,
                order_id TEXT,
                transaction_id TEXT,
                amount REAL NOT NULL,
                currency TEXT NOT NULL DEFAULT 'INR',
                payment_method TEXT NOT NULL DEFAULT 'Cashfree',
                status TEXT NOT NULL DEFAULT 'PAID',
                issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(payment_row_id) REFERENCES payments(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(dashboard_id) REFERENCES dashboards(id) ON DELETE SET NULL
            )
            """
        )

        # Backfill payment_receipts for existing successful Cashfree payments
        existing_success = conn.execute(
            """
            SELECT p.id, p.user_id, p.dashboard_id, p.order_id, p.gateway_transaction_id,
                   p.payment_id, p.amount, p.currency, p.payment_method, p.paid_at, p.created_at,
                   p.receipt_number
            FROM payments p
            LEFT JOIN payment_receipts pr ON pr.payment_row_id = p.id
            WHERE p.payment_status = 'SUCCESS' AND pr.id IS NULL
            """
        ).fetchall()
        for p in existing_success:
            stamp_src = _parse_utc(p["paid_at"] or p["created_at"]) or datetime.now(timezone.utc)
            rec_no = p["receipt_number"] or f"GW-REC-{stamp_src.strftime('%y%m%d')}-{p['user_id']}-{p['id']}"
            conn.execute(
                "UPDATE payments SET receipt_number = ? WHERE id = ?",
                (rec_no, p["id"]),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO payment_receipts(
                    id, receipt_number, payment_row_id, user_id, dashboard_id, order_id,
                    transaction_id, amount, currency, payment_method, status, issued_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PAID', ?)
                """,
                (
                    uuid.uuid4().hex,
                    rec_no,
                    p["id"],
                    p["user_id"],
                    p["dashboard_id"],
                    p["order_id"] or "",
                    p["gateway_transaction_id"] or p["payment_id"] or "",
                    float(p["amount"] or 0),
                    p["currency"] or "INR",
                    p["payment_method"] or "Cashfree",
                    p["paid_at"] or p["created_at"] or datetime.now(timezone.utc).isoformat(),
                ),
            )

        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_dashboard_payment_owner_insert
            BEFORE INSERT ON payments
            WHEN NEW.dashboard_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM dashboards
                WHERE id = NEW.dashboard_id AND user_id = NEW.user_id
            )
            BEGIN
                SELECT RAISE(ABORT, 'dashboard payment owner mismatch');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_dashboard_payment_owner_update
            BEFORE UPDATE OF dashboard_id, user_id ON payments
            WHEN NEW.dashboard_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM dashboards
                WHERE id = NEW.dashboard_id AND user_id = NEW.user_id
            )
            BEGIN
                SELECT RAISE(ABORT, 'dashboard payment owner mismatch');
            END
            """
        )

        for sql in (
            "CREATE INDEX IF NOT EXISTS idx_dashboards_user_created ON dashboards(user_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_reports_user_created ON reports(user_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_dashboard_access_user ON dashboard_access(user_id, granted_at)",
            "CREATE INDEX IF NOT EXISTS idx_special_redemptions_user ON special_access_redemptions(user_id, redeemed_at)",
            "CREATE INDEX IF NOT EXISTS idx_special_attempts_ip_time ON special_access_attempts(ip_hash, attempted_at)",
            "CREATE INDEX IF NOT EXISTS idx_dashboard_payments_user_created ON payments(user_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_dashboard_payments_dashboard ON payments(dashboard_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_payment_webhooks_order ON payment_webhooks(order_id, received_at)",
            "CREATE INDEX IF NOT EXISTS idx_download_history_user_time ON download_history(user_id, downloaded_at)",
            "CREATE INDEX IF NOT EXISTS idx_download_history_dash_time ON download_history(dashboard_id, downloaded_at)",
            "CREATE INDEX IF NOT EXISTS idx_payment_receipts_user ON payment_receipts(user_id, issued_at)",
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_dashboard_payment_pending
            ON payments(dashboard_id)
            WHERE dashboard_id IS NOT NULL
              AND gateway_provider = 'cashfree'
              AND payment_status = 'PENDING'
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_dashboard_gateway_transaction
            ON payments(trim(gateway_transaction_id))
            WHERE trim(COALESCE(gateway_transaction_id, '')) <> ''
            """,
        ):
            conn.execute(sql)

        conn.execute(
            """
            INSERT OR IGNORE INTO gw_dashboard_payment_migrations(version)
            VALUES (1)
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO gw_dashboard_payment_migrations(version)
            VALUES (2)
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    seed_configured_special_code()


def _special_code_hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def seed_configured_special_code() -> None:
    code = os.getenv("GW_SPECIAL_ACCESS_CODE", "").strip()
    if not code:
        return
    conn = database.get_db_connection()
    try:
        conn.execute(
            """
            INSERT OR IGNORE INTO special_access_codes(code_hash, label, is_active)
            VALUES (?, 'Configured Special Access Code', 1)
            """,
            (_special_code_hash(code),),
        )
        conn.commit()
    finally:
        conn.close()


def _user() -> dict[str, Any]:
    return g.current_user


def _admin() -> bool:
    return str(_user().get("role", "")).lower() == "admin"


def _owned_dashboard(conn: sqlite3.Connection, dashboard_id: str, user_id: int):
    return conn.execute(
        "SELECT * FROM dashboards WHERE id = ? AND user_id = ?",
        (dashboard_id, user_id),
    ).fetchone()


def _access(conn: sqlite3.Connection, dashboard_id: str, user_id: int):
    return conn.execute(
        """
        SELECT da.access_type, da.granted_at, da.expires_at, da.last_renewed_at,
               da.renewal_count, da.report_download_permanent,
               p.order_id, p.gateway_transaction_id, p.payment_status, p.payment_id,
               p.amount, p.currency, p.paid_at, p.receipt_number, p.refund_status,
               sac.label AS code_label
        FROM dashboard_access da
        LEFT JOIN payments p ON p.id = da.payment_id
        LEFT JOIN special_access_codes sac ON sac.id = da.code_id
        WHERE da.dashboard_id = ? AND da.user_id = ?
        """,
        (dashboard_id, user_id),
    ).fetchone()


def _dashboard_access_payload(conn: sqlite3.Connection, dashboard_id: str, user_id: int) -> dict[str, Any]:
    access = _access(conn, dashboard_id, user_id)
    if access:
        win = _compute_access_window(access["granted_at"], access["expires_at"])
        report_allowed = bool(access["report_download_permanent"] if access["report_download_permanent"] is not None else 1)
        return {
            "allowed": win["is_interactive_active"],
            "is_purchased": True,
            "is_interactive_active": win["is_interactive_active"],
            "is_expired": win["is_expired"],
            "report_downloads_allowed": report_allowed,
            "access_status": "ACTIVE" if win["is_interactive_active"] else "EXPIRED",
            "access_type": access["access_type"],
            "granted_at": access["granted_at"],
            "purchase_date": access["paid_at"] or access["granted_at"],
            "expires_at": win["expires_at_iso"],
            "remaining_days": win["remaining_days"],
            "renewal_count": int(access["renewal_count"] or 0),
            "last_renewed_at": access["last_renewed_at"],
            "amount_paid": float(access["amount"] or 0),
            "currency": access["currency"] or ("INR" if access["access_type"] == "PAID" else "FREE"),
            "payment_status": access["payment_status"] or ("SPECIAL_ACCESS" if access["access_type"] == "SPECIAL_CODE" else "SUCCESS"),
            "transaction_id": access["gateway_transaction_id"] or access["payment_id"],
            "order_id": access["order_id"],
            "receipt_number": access["receipt_number"],
            "refund_status": access["refund_status"] or "NONE",
        }
    payment = conn.execute(
        """
        SELECT order_id, payment_status, gateway_transaction_id, amount, currency, refund_status
        FROM payments
        WHERE dashboard_id = ? AND user_id = ? AND gateway_provider = 'cashfree'
        ORDER BY id DESC LIMIT 1
        """,
        (dashboard_id, user_id),
    ).fetchone()
    return {
        "allowed": False,
        "is_purchased": False,
        "is_interactive_active": False,
        "is_expired": False,
        "report_downloads_allowed": False,
        "access_status": "UNPAID",
        "access_type": None,
        "expires_at": None,
        "remaining_days": 0,
        "renewal_count": 0,
        "amount_paid": 0,
        "currency": payment["currency"] if payment else "INR",
        "payment_status": payment["payment_status"] if payment else "NOT_STARTED",
        "order_id": payment["order_id"] if payment else None,
        "transaction_id": payment["gateway_transaction_id"] if payment else None,
        "receipt_number": None,
        "refund_status": payment["refund_status"] if payment else "NONE",
    }


def create_dashboard_record(
    user_id: int,
    dashboard_name: str,
    dataset_name: str,
    rows: list[dict[str, Any]],
    report_name: str,
    dashboard_type: str = "Analytics",
    config: dict[str, Any] | None = None,
) -> dict[str, str]:
    dashboard_id = uuid.uuid4().hex
    report_id = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat()
    dashboard_json = json.dumps(
        {"rows": rows, "row_count": len(rows)},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    config_json = json.dumps(config or {}, ensure_ascii=False, separators=(",", ":"))
    report_json = json.dumps(
        {
            "dashboard_id": dashboard_id,
            "dashboard_type": dashboard_type,
            "row_count": len(rows),
            "columns": list(rows[0].keys()) if rows else [],
            "generated_at": created_at,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(dashboard_json.encode("utf-8")) > MAX_DASHBOARD_JSON_BYTES:
        raise ValueError("This dashboard dataset is too large to save. Reduce the dataset and retry.")

    conn = database.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO dashboards(id, user_id, name, dataset_name, dashboard_type, dashboard_json, config_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (dashboard_id, user_id, dashboard_name, dataset_name, dashboard_type[:80], dashboard_json, config_json, created_at),
        )
        conn.execute(
            """
            INSERT INTO reports(id, dashboard_id, user_id, name, report_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (report_id, dashboard_id, user_id, report_name, report_json, created_at),
        )
        conn.commit()
        return {"dashboard_id": dashboard_id, "report_id": report_id}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finalize_payment(order_id: str, transaction_id: str, amount_minor: int, currency: str) -> bool:
    """Atomically verify & finalize Cashfree payment, issue receipt, and grant/extend 30-day access."""
    norm_currency = str(currency or "").strip().upper()
    if norm_currency not in PRICING or not transaction_id:
        return False
    expected_minor = PRICING[norm_currency]["minor"]
    if int(amount_minor) != expected_minor:
        return False

    conn = database.get_db_connection()
    notify_payload: dict[str, Any] | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        payment = conn.execute(
            """
            SELECT p.id, p.user_id, p.dashboard_id, p.payment_status, p.gateway_transaction_id,
                   p.amount_paise, p.amount, p.currency, p.purchase_type, p.receipt_number,
                   u.name AS user_name, u.email AS user_email,
                   d.name AS dashboard_name
            FROM payments p
            JOIN users u ON u.id = p.user_id
            LEFT JOIN dashboards d ON d.id = p.dashboard_id
            WHERE p.order_id = ? AND p.gateway_provider = 'cashfree'
            """,
            (order_id,),
        ).fetchone()
        if not payment:
            conn.rollback()
            return False
        if payment["payment_status"] == "SUCCESS":
            conn.rollback()
            return payment["gateway_transaction_id"] == transaction_id

        recorded_currency = str(payment["currency"] or "INR").upper()
        if recorded_currency != norm_currency:
            conn.rollback()
            return False

        recorded_minor = payment["amount_paise"]
        if recorded_minor is None:
            recorded_minor = int((Decimal(str(payment["amount"])) * 100).quantize(Decimal("1")))
        if int(recorded_minor) != expected_minor:
            conn.rollback()
            return False

        duplicate = conn.execute(
            """
            SELECT id FROM payments
            WHERE gateway_transaction_id = ? AND id <> ?
            """,
            (transaction_id, payment["id"]),
        ).fetchone()
        if duplicate:
            conn.rollback()
            return False

        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        existing_access = conn.execute(
            "SELECT dashboard_id, expires_at, renewal_count FROM dashboard_access WHERE dashboard_id = ?",
            (payment["dashboard_id"],),
        ).fetchone()

        is_renewal = existing_access is not None or str(payment["purchase_type"] or "").upper() == "RENEWAL"
        if existing_access:
            prev_exp = _parse_utc(existing_access["expires_at"])
            base_dt = prev_exp if (prev_exp and prev_exp > now_dt) else now_dt
            new_expires_iso = (base_dt + timedelta(days=ACCESS_VALIDITY_DAYS)).isoformat()
            conn.execute(
                """
                UPDATE dashboard_access
                SET access_type = 'PAID', payment_id = ?, code_id = NULL,
                    expires_at = ?, last_renewed_at = ?,
                    renewal_count = COALESCE(renewal_count, 0) + 1,
                    report_download_permanent = 1
                WHERE dashboard_id = ? AND user_id = ?
                """,
                (payment["id"], new_expires_iso, now_iso, payment["dashboard_id"], payment["user_id"]),
            )
        else:
            new_expires_iso = (now_dt + timedelta(days=ACCESS_VALIDITY_DAYS)).isoformat()
            conn.execute(
                """
                INSERT INTO dashboard_access(
                    dashboard_id, user_id, access_type, payment_id, granted_at, expires_at, report_download_permanent
                )
                VALUES (?, ?, 'PAID', ?, ?, ?, 1)
                """,
                (payment["dashboard_id"], payment["user_id"], payment["id"], now_iso, new_expires_iso),
            )

        receipt_no = payment["receipt_number"] or f"GW-REC-{now_dt.strftime('%y%m%d')}-{payment['user_id']}-{payment['id']}"
        conn.execute(
            """
            UPDATE payments
            SET payment_status = 'SUCCESS', status = 'approved', paid_at = ?,
                payment_method = 'Cashfree', payment_id = ?, transaction_id = ?,
                gateway_transaction_id = ?, download_permission = 1, access_type = 'PAID',
                receipt_number = ?, access_expires_at = ?, valid_until = ?
            WHERE id = ?
            """,
            (
                now_iso,
                transaction_id,
                transaction_id,
                transaction_id,
                receipt_no,
                new_expires_iso,
                new_expires_iso,
                payment["id"],
            ),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO payment_receipts(
                id, receipt_number, payment_row_id, user_id, dashboard_id, order_id,
                transaction_id, amount, currency, payment_method, status, issued_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Cashfree', 'PAID', ?)
            """,
            (
                uuid.uuid4().hex,
                receipt_no,
                payment["id"],
                payment["user_id"],
                payment["dashboard_id"],
                order_id,
                transaction_id,
                float(payment["amount"] or PRICING[norm_currency]["amount"]),
                norm_currency,
                now_iso,
            ),
        )
        conn.commit()

        symbol = PRICING[norm_currency]["symbol"]
        amt_val = float(payment["amount"] or PRICING[norm_currency]["amount"])
        notify_payload = {
            "user_id": payment["user_id"],
            "user_name": payment["user_name"],
            "user_email": payment["user_email"],
            "dashboard_id": payment["dashboard_id"],
            "dashboard_name": payment["dashboard_name"] or "Analytics Dashboard",
            "is_renewal": is_renewal,
            "receipt": {
                "receipt_no": receipt_no,
                "order_id": order_id,
                "transaction_id": transaction_id,
                "dashboard_id": payment["dashboard_id"],
                "dashboard_name": payment["dashboard_name"] or "Analytics Dashboard",
                "amount": f"{symbol}{amt_val:.2f} {norm_currency}",
                "plan": "30-Day Dashboard Renewal" if is_renewal else "Premium Dashboard Access (30 Days)",
                "valid_until": new_expires_iso[:10],
                "method": "Cashfree",
            },
        }
    except sqlite3.IntegrityError:
        conn.rollback()
        return False
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if notify_payload:
        try:
            title = (
                f"Access Renewed: {notify_payload['dashboard_name']}"
                if notify_payload["is_renewal"]
                else f"Dashboard Unlocked: {notify_payload['dashboard_name']}"
            )
            msg = (
                f"Payment verified ({notify_payload['receipt']['amount']}, Receipt {notify_payload['receipt']['receipt_no']}). "
                f"Interactive access is active until {notify_payload['receipt']['valid_until']}."
            )
            database.add_notification(
                notify_payload["user_id"],
                "PAYMENT",
                title,
                msg,
                link=f"/my-dashboards.html?highlight={notify_payload['dashboard_id']}",
            )
            if notify_payload["is_renewal"]:
                mailer.send_renewal_confirmation(
                    notify_payload["user_name"],
                    notify_payload["user_email"],
                    notify_payload["receipt"],
                )
            else:
                mailer.send_payment_notification(
                    notify_payload["user_name"],
                    notify_payload["user_email"],
                    notify_payload["receipt"],
                )
        except Exception as err:
            logger.warning("Post-payment notification failed: %s", err)
    return True


def _set_payment_failure(order_id: str, status: str, reason: str = "") -> None:
    normalized = status.upper()
    if normalized not in {"FAILED", "CANCELLED", "EXPIRED", "TERMINATED"}:
        return
    conn = database.get_db_connection()
    notify_info = None
    try:
        row = conn.execute(
            """
            SELECT p.user_id, p.dashboard_id, u.name AS user_name, u.email AS user_email,
                   d.name AS dashboard_name
            FROM payments p
            JOIN users u ON u.id = p.user_id
            LEFT JOIN dashboards d ON d.id = p.dashboard_id
            WHERE p.order_id = ? AND p.gateway_provider = 'cashfree' AND p.payment_status = 'PENDING'
            """,
            (order_id,),
        ).fetchone()
        cur = conn.execute(
            """
            UPDATE payments
            SET payment_status = ?, status = lower(?), download_permission = 0
            WHERE order_id = ? AND gateway_provider = 'cashfree'
              AND payment_status = 'PENDING'
            """,
            (normalized, normalized, order_id),
        )
        conn.commit()
        if cur.rowcount and row:
            notify_info = dict(row)
    finally:
        conn.close()

    if notify_info:
        try:
            database.add_notification(
                notify_info["user_id"],
                "PAYMENT",
                f"Payment {normalized.title()}: {notify_info.get('dashboard_name') or 'Dashboard'}",
                reason or f"Order {order_id} was marked {normalized}. No access was unlocked.",
                link=f"/payment.html?dashboard_id={notify_info['dashboard_id']}",
            )
            mailer.send_payment_failure_notification(
                notify_info["user_name"],
                notify_info["user_email"],
                notify_info.get("dashboard_name") or "Analytics Dashboard",
                notify_info["dashboard_id"] or "",
                order_id,
                reason or f"Order status: {normalized}",
            )
        except Exception as err:
            logger.warning("Payment failure notification error: %s", err)


@blueprint.get("/pricing")
@blueprint.get("/config")
def gateway_config():
    validation = cashfree_gateway.configuration_validation()
    return jsonify(
        {
            "success": True,
            "configured": validation["configured"],
            "mode": validation["mode"],
            "api_version": validation["api_version"],
            "app_id_present": validation["app_id_present"],
            "secret_present": validation["secret_present"],
            "configuration_error": None if validation["configured"] else "; ".join(validation["issues"]),
            "international_enabled": cashfree_gateway.international_configured_flag(),
            "validity_days": ACCESS_VALIDITY_DAYS,
            "pricing": {
                "INR": {"amount": PRICING["INR"]["amount"], "symbol": "₹", "label": "India · ₹99 INR"},
                "USD": {"amount": PRICING["USD"]["amount"], "symbol": "$", "label": "International · $2 USD"},
            },
        }
    )


@blueprint.post("/dashboards")
def create_dashboard_api():
    data = request.get_json(silent=True) or {}
    name = str(data.get("dashboard_name", "")).strip()
    report_name = str(data.get("report_name", "")).strip() or f"{name} Report"
    dataset_name = str(data.get("dataset_name", "")).strip()
    dashboard_type = str(data.get("dashboard_type", "Analytics")).strip() or "Analytics"
    config = data.get("config") if isinstance(data.get("config"), dict) else {}
    rows = data.get("rows")
    if not name or len(name) > 160 or not report_name or len(report_name) > 200:
        return jsonify({"success": False, "message": "A valid dashboard and report name are required."}), 400
    if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
        return jsonify({"success": False, "message": "Generate a dashboard with valid dataset rows first."}), 400
    try:
        ids = create_dashboard_record(
            _user()["id"],
            name,
            dataset_name[:255],
            rows,
            report_name,
            dashboard_type=dashboard_type,
            config=config,
        )
    except (ValueError, TypeError) as error:
        return jsonify({"success": False, "message": str(error)}), 400
    except Exception:
        logger.exception("Dashboard and report could not be saved.")
        return jsonify({"success": False, "message": "The dashboard could not be saved."}), 500
    return jsonify(
        {
            "success": True,
            **ids,
            "amount": PRICING["INR"]["amount"],
            "pricing": PRICING,
            "payment_status": "NOT_STARTED",
        }
    ), 201


@blueprint.get("/dashboards")
def list_dashboards_api():
    user_id = _user()["id"]
    filter_mode = str(request.args.get("filter", "all")).strip().lower()
    search_q = str(request.args.get("q", "")).strip().lower()
    conn = database.get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT d.id AS dashboard_id, d.name AS dashboard_name, d.dataset_name,
                   d.dashboard_type, d.created_at,
                   r.id AS report_id, r.name AS report_name,
                   da.access_type, da.granted_at, da.expires_at, da.last_renewed_at,
                   da.renewal_count, da.report_download_permanent,
                   p.order_id, p.payment_status, p.amount AS amount_paid, p.currency,
                   p.paid_at, p.gateway_transaction_id, p.receipt_number, p.refund_status
            FROM dashboards d
            JOIN reports r ON r.dashboard_id = d.id AND r.user_id = d.user_id
            LEFT JOIN dashboard_access da ON da.dashboard_id = d.id AND da.user_id = d.user_id
            LEFT JOIN payments p ON p.id = da.payment_id
            WHERE d.user_id = ?
            ORDER BY d.created_at DESC
            """,
            (user_id,),
        ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            artifacts = conn.execute(
                "SELECT artifact_type, file_name, created_at FROM dashboard_artifacts WHERE dashboard_id = ? AND user_id = ?",
                (item["dashboard_id"], user_id),
            ).fetchall()
            item["artifacts"] = [dict(a) for a in artifacts]

            if item.get("access_type"):
                win = _compute_access_window(item.get("granted_at"), item.get("expires_at"))
                item["is_purchased"] = True
                item["is_interactive_active"] = win["is_interactive_active"]
                item["is_expired"] = win["is_expired"]
                item["expires_at"] = win["expires_at_iso"]
                item["remaining_days"] = win["remaining_days"]
                item["access_status"] = "ACTIVE" if win["is_interactive_active"] else "EXPIRED"
                item["purchase_date"] = item.get("paid_at") or item.get("granted_at")
                item["report_downloads_allowed"] = True
                item["payment_status"] = item.get("payment_status") or (
                    "SPECIAL_ACCESS" if item["access_type"] == "SPECIAL_CODE" else "SUCCESS"
                )
            else:
                latest_pay = conn.execute(
                    """
                    SELECT order_id, payment_status, amount, currency, gateway_transaction_id, refund_status
                    FROM payments
                    WHERE dashboard_id = ? AND user_id = ? AND gateway_provider = 'cashfree'
                    ORDER BY id DESC LIMIT 1
                    """,
                    (item["dashboard_id"], user_id),
                ).fetchone()
                item["is_purchased"] = False
                item["is_interactive_active"] = False
                item["is_expired"] = False
                item["expires_at"] = None
                item["remaining_days"] = 0
                item["access_status"] = "UNPAID"
                item["purchase_date"] = None
                item["report_downloads_allowed"] = False
                item["amount_paid"] = float(latest_pay["amount"] or 0) if latest_pay else 0
                item["currency"] = latest_pay["currency"] if latest_pay else "INR"
                item["payment_status"] = latest_pay["payment_status"] if latest_pay else "UNPAID"
                item["order_id"] = latest_pay["order_id"] if latest_pay else None

            if search_q:
                hay = f"{item['dashboard_name']} {item['dashboard_id']} {item['dataset_name']}".lower()
                if search_q not in hay:
                    continue

            if filter_mode == "purchased" and not item["is_purchased"]:
                continue
            elif filter_mode == "active" and not item["is_interactive_active"]:
                continue
            elif filter_mode == "expired" and not item["is_expired"]:
                continue
            elif filter_mode == "unpaid" and item["is_purchased"]:
                continue

            items.append(item)

        return jsonify({"success": True, "dashboards": items, "count": len(items)})
    finally:
        conn.close()


@blueprint.get("/dashboards/<dashboard_id>")
def get_dashboard_detail_api(dashboard_id: str):
    """Loads owned dashboard data: full interactive data when active, limited preview when unpaid/expired."""
    user_id = _user()["id"]
    conn = database.get_db_connection()
    try:
        dashboard = _owned_dashboard(conn, dashboard_id, user_id)
        if not dashboard:
            return jsonify({"success": False, "message": "Dashboard not found."}), 404
        report = conn.execute(
            "SELECT id, name, report_json, created_at FROM reports WHERE dashboard_id = ? AND user_id = ?",
            (dashboard_id, user_id),
        ).fetchone()
        access_info = _dashboard_access_payload(conn, dashboard_id, user_id)
        parsed_data = json.loads(dashboard["dashboard_json"])
        rows = parsed_data.get("rows", [])
        preview_only = not access_info["is_interactive_active"]
        returned_rows = rows[:15] if preview_only else rows
        return jsonify(
            {
                "success": True,
                "dashboard_id": dashboard["id"],
                "dashboard_name": dashboard["name"],
                "dataset_name": dashboard["dataset_name"],
                "dashboard_type": dashboard["dashboard_type"],
                "created_at": dashboard["created_at"],
                "config": json.loads(dashboard["config_json"] or "{}"),
                "report": dict(report) if report else None,
                "preview_only": preview_only,
                "total_rows": len(rows),
                "rows": returned_rows,
                "access": access_info,
            }
        )
    finally:
        conn.close()


@blueprint.get("/dashboards/<dashboard_id>/access")
def dashboard_access_api(dashboard_id: str):
    conn = database.get_db_connection()
    try:
        dashboard = _owned_dashboard(conn, dashboard_id, _user()["id"])
        if not dashboard:
            return jsonify({"success": False, "message": "Dashboard not found."}), 404
        report = conn.execute(
            "SELECT id, name FROM reports WHERE dashboard_id = ? AND user_id = ?",
            (dashboard_id, _user()["id"]),
        ).fetchone()
        return jsonify(
            {
                "success": True,
                "dashboard_id": dashboard_id,
                "dashboard_name": dashboard["name"],
                "dataset_name": dashboard["dataset_name"],
                "created_at": dashboard["created_at"],
                "report": dict(report) if report else None,
                "amount": PRICING["INR"]["amount"],
                "pricing": PRICING,
                **_dashboard_access_payload(conn, dashboard_id, _user()["id"]),
            }
        )
    finally:
        conn.close()


@blueprint.post("/dashboards/<dashboard_id>/orders")
def create_dashboard_order_api(dashboard_id: str):
    user = _user()
    if not cashfree_gateway.is_configured():
        problem = _credential_problem() or "Cashfree credentials are not configured on the server."
        logger.error("Cashfree not configured: %s", problem)
        return jsonify({"success": False, "code": "CASHFREE_NOT_CONFIGURED", "message": problem}), 503

    data = request.get_json(silent=True) or {}
    requested_currency = str(data.get("currency") or "INR").strip().upper()
    country_code = str(data.get("country") or ("IN" if requested_currency == "INR" else "INTL")).strip().upper()[:12]
    renew_requested = bool(data.get("renew"))

    try:
        spec = price_spec(requested_currency)
    except ValueError as err:
        return jsonify({"success": False, "message": str(err)}), 400

    conn = database.get_db_connection()
    try:
        dashboard = _owned_dashboard(conn, dashboard_id, user["id"])
        if not dashboard:
            return jsonify({"success": False, "message": "Dashboard not found."}), 404

        access_info = _dashboard_access_payload(conn, dashboard_id, user["id"])
        if access_info["is_interactive_active"]:
            return jsonify({"success": True, "already_authorized": True, **access_info})

        if access_info["is_purchased"] and not access_info["is_expired"] and not renew_requested:
            return jsonify({"success": True, "already_authorized": True, **access_info})

        purchase_type = "RENEWAL" if access_info["is_purchased"] else "INITIAL"

        account = conn.execute(
            "SELECT name, email, phone, mobile FROM users WHERE id = ?",
            (user["id"],),
        ).fetchone()
        pending = conn.execute(
            """
            SELECT order_id, gateway_session_id, amount, currency
            FROM payments
            WHERE dashboard_id = ? AND user_id = ? AND gateway_provider = 'cashfree'
              AND payment_status = 'PENDING'
            ORDER BY id DESC LIMIT 1
            """,
            (dashboard_id, user["id"]),
        ).fetchone()
        if pending:
            # If user switched currency while a previous pending order exists, expire old pending so a new currency order can be created
            if str(pending["currency"] or "INR").upper() != spec["currency"]:
                conn.execute(
                    """
                    UPDATE payments
                    SET payment_status = 'CANCELLED', status = 'cancelled'
                    WHERE order_id = ? AND user_id = ? AND payment_status = 'PENDING'
                    """,
                    (pending["order_id"], user["id"]),
                )
                conn.commit()
            else:
                if not pending["gateway_session_id"]:
                    return jsonify({"success": False, "message": "A payment order is already being prepared. Retry shortly."}), 409
                return jsonify(
                    {
                        "success": True,
                        "order_id": pending["order_id"],
                        "payment_session_id": pending["gateway_session_id"],
                        "amount": float(pending["amount"]),
                        "currency": spec["currency"],
                        "purchase_type": purchase_type,
                        "mode": cashfree_gateway.mode(),
                    }
                )

        report = conn.execute(
            "SELECT id FROM reports WHERE dashboard_id = ? AND user_id = ?",
            (dashboard_id, user["id"]),
        ).fetchone()
        order_id = "gw_" + uuid.uuid4().hex
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO payments(
                    user_id, email, amount, method, order_id, currency, payment_status,
                    status, dashboard_id, report_id, gateway_provider, access_type,
                    download_permission, amount_paise, country_code, purchase_type
                )
                VALUES (?, ?, ?, 'Cashfree', ?, ?, 'PENDING', 'pending', ?, ?,
                        'cashfree', 'PAID', 0, ?, ?, ?)
                """,
                (
                    user["id"],
                    account["email"],
                    spec["amount"],
                    order_id,
                    spec["currency"],
                    dashboard_id,
                    report["id"] if report else None,
                    spec["minor"],
                    country_code,
                    purchase_type,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            existing = conn.execute(
                """
                SELECT order_id, gateway_session_id, amount, currency FROM payments
                WHERE dashboard_id = ? AND user_id = ? AND gateway_provider = 'cashfree'
                  AND payment_status = 'PENDING'
                ORDER BY id DESC LIMIT 1
                """,
                (dashboard_id, user["id"]),
            ).fetchone()
            if existing and existing["gateway_session_id"]:
                return jsonify(
                    {
                        "success": True,
                        "order_id": existing["order_id"],
                        "payment_session_id": existing["gateway_session_id"],
                        "amount": float(existing["amount"]),
                        "currency": existing["currency"],
                        "purchase_type": purchase_type,
                        "mode": cashfree_gateway.mode(),
                    }
                )
            return jsonify({"success": False, "message": "A payment order is already being prepared. Retry shortly."}), 409

        phone = re.sub(r"\D", "", str(account["mobile"] or account["phone"] or ""))
        if len(phone) < 10:
            phone = "9999999999"
        public_base = os.getenv("GW_PUBLIC_BASE_URL", request.host_url.rstrip("/")).rstrip("/")
        return_url = f"{public_base}/payment.html?dashboard_id={dashboard_id}&payment_order_id={{order_id}}"
        notify_url = f"{public_base}/api/dashboard-payments/webhook"
        try:
            gateway_order = cashfree_gateway.create_order(
                order_id=order_id,
                amount=spec["amount"],
                customer_id=str(user["id"]),
                customer_email=account["email"],
                customer_phone=phone[-10:],
                customer_name=account["name"] or "",
                return_url=return_url,
                notify_url=notify_url if public_base.startswith("https://") else "",
                currency=spec["currency"],
                order_note=f"GW Smart Analytics · {dashboard['name'][:80]} ({purchase_type})",
            )
        except cashfree_gateway.CashfreeError as error:
            _set_payment_failure(order_id, "FAILED", str(error))
            return jsonify({"success": False, "code": error.code, "message": str(error)}), error.status_code

        returned_minor = _to_minor_units(gateway_order.get("order_amount"))
        returned_currency = str(gateway_order.get("order_currency", "")).upper()
        if (
            gateway_order.get("order_id") != order_id
            or returned_minor != spec["minor"]
            or returned_currency != spec["currency"]
            or not gateway_order.get("payment_session_id")
        ):
            logger.error("Cashfree returned an incomplete or mismatched order.")
            _set_payment_failure(order_id, "FAILED", "Cashfree returned a mismatched order.")
            return jsonify({"success": False, "message": "Cashfree returned an invalid payment order."}), 502

        session_id = str(gateway_order["payment_session_id"])
        conn.execute(
            """
            UPDATE payments SET gateway_session_id = ?, gateway_response_json = ?
            WHERE order_id = ? AND user_id = ? AND payment_status = 'PENDING'
            """,
            (session_id, json.dumps(gateway_order), order_id, user["id"]),
        )
        conn.commit()
        return jsonify(
            {
                "success": True,
                "order_id": order_id,
                "payment_session_id": session_id,
                "amount": spec["amount"],
                "currency": spec["currency"],
                "purchase_type": purchase_type,
                "mode": cashfree_gateway.mode(),
            }
        ), 201
    finally:
        conn.close()


@blueprint.post("/verify")
def verify_dashboard_order_api():
    user = _user()
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id", "")).strip()
    if not re.fullmatch(r"gw_[a-f0-9]{32}", order_id):
        return jsonify({"success": False, "message": "A valid payment order ID is required."}), 400

    conn = database.get_db_connection()
    try:
        payment = conn.execute(
            """
            SELECT dashboard_id, payment_status, gateway_transaction_id, amount_paise, amount, currency
            FROM payments WHERE order_id = ? AND user_id = ? AND gateway_provider = 'cashfree'
            """,
            (order_id, user["id"]),
        ).fetchone()
    finally:
        conn.close()

    if not payment:
        return jsonify({"success": False, "message": "Payment order was not found for this account."}), 404

    if payment["payment_status"] == "SUCCESS":
        conn = database.get_db_connection()
        try:
            return jsonify(
                {
                    "success": True,
                    "verified": True,
                    "order_id": order_id,
                    "transaction_id": payment["gateway_transaction_id"],
                    **_dashboard_access_payload(conn, payment["dashboard_id"], user["id"]),
                }
            )
        finally:
            conn.close()

    expected_currency = str(payment["currency"] or "INR").upper()
    if expected_currency not in PRICING:
        return jsonify({"success": False, "message": "Invalid order currency."}), 400
    expected_minor = PRICING[expected_currency]["minor"]

    try:
        gateway_order = cashfree_gateway.fetch_order(order_id)
        payments = cashfree_gateway.fetch_order_payments(order_id)
    except cashfree_gateway.CashfreeError as error:
        return jsonify({"success": False, "message": str(error)}), error.status_code

    if (
        gateway_order.get("order_id") != order_id
        or _to_minor_units(gateway_order.get("order_amount")) != expected_minor
        or str(gateway_order.get("order_currency", "")).upper() != expected_currency
        or int(payment["amount_paise"] or 0) != expected_minor
    ):
        return jsonify({"success": False, "message": "Cashfree order details did not match this dashboard."}), 400

    successful = next(
        (
            item for item in payments
            if item.get("order_id") == order_id
            and str(item.get("payment_status", "")).upper() == "SUCCESS"
            and str(item.get("payment_currency", expected_currency)).upper() == expected_currency
            and _to_minor_units(item.get("payment_amount")) == expected_minor
            and item.get("cf_payment_id") is not None
        ),
        None,
    )
    if successful:
        transaction_id = str(successful["cf_payment_id"])
        if not finalize_payment(order_id, transaction_id, expected_minor, expected_currency):
            return jsonify({"success": False, "message": "Payment verification could not be completed. Contact support."}), 409
        conn = database.get_db_connection()
        try:
            return jsonify(
                {
                    "success": True,
                    "verified": True,
                    "order_id": order_id,
                    "transaction_id": transaction_id,
                    **_dashboard_access_payload(conn, payment["dashboard_id"], user["id"]),
                }
            )
        finally:
            conn.close()

    order_status = str(gateway_order.get("order_status", "PENDING")).upper()
    _set_payment_failure(order_id, order_status, f"Cashfree order status: {order_status}")
    conn = database.get_db_connection()
    try:
        return jsonify(
            {
                "success": True,
                "verified": False,
                "allowed": False,
                "payment_status": order_status,
                "message": "Payment is not confirmed by Cashfree yet.",
                **_dashboard_access_payload(conn, payment["dashboard_id"], user["id"]),
            }
        ), 202
    finally:
        conn.close()


@blueprint.post("/webhook")
def cashfree_webhook_api():
    raw_body = request.get_data(cache=True)
    if len(raw_body) > 1024 * 1024:
        return jsonify({"success": False, "message": "Webhook payload is too large."}), 413
    timestamp = request.headers.get("x-webhook-timestamp") or request.headers.get("cf-webhook-timestamp", "")
    signature = request.headers.get("x-webhook-signature") or request.headers.get("cf-webhook-signature", "")
    if not cashfree_gateway.verify_webhook_signature(timestamp, signature, raw_body):
        return jsonify({"success": False, "message": "Invalid Cashfree webhook signature."}), 401
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return jsonify({"success": False, "message": "Invalid webhook payload."}), 400
    if not isinstance(payload, dict):
        return jsonify({"success": False, "message": "Invalid webhook payload."}), 400

    event_type = str(payload.get("type", ""))
    data_value = payload.get("data")
    data: dict[str, Any] = data_value if isinstance(data_value, dict) else {}
    order: dict[str, Any] = data.get("order") if isinstance(data.get("order"), dict) else {}
    payment: dict[str, Any] = data.get("payment") if isinstance(data.get("payment"), dict) else {}
    refund: dict[str, Any] = data.get("refund") if isinstance(data.get("refund"), dict) else {}
    order_id = str(order.get("order_id") or payment.get("order_id") or refund.get("order_id") or "")
    event_id = str(payload.get("id") or hashlib.sha256(timestamp.encode() + raw_body).hexdigest())

    conn = database.get_db_connection()
    try:
        try:
            conn.execute(
                """
                INSERT INTO payment_webhooks(event_id, order_id, event_type, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (event_id, order_id, event_type, raw_body.decode("utf-8")),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            return jsonify({"success": True, "duplicate": True}), 200
    finally:
        conn.close()

    processing_status = "IGNORED"
    if event_type == "PAYMENT_SUCCESS_WEBHOOK" and str(payment.get("payment_status", "")).upper() == "SUCCESS":
        currency = str(order.get("order_currency") or payment.get("payment_currency") or "").upper()
        expected_minor = PRICING.get(currency, {}).get("minor")
        amount_minor = _to_minor_units(order.get("order_amount"))
        payment_amount_minor = _to_minor_units(payment.get("payment_amount"))
        if (
            order_id
            and expected_minor is not None
            and amount_minor == expected_minor
            and payment_amount_minor == expected_minor
            and str(payment.get("payment_currency", currency)).upper() == currency
            and payment.get("cf_payment_id") is not None
            and finalize_payment(order_id, str(payment["cf_payment_id"]), expected_minor, currency)
        ):
            processing_status = "PROCESSED"
        else:
            processing_status = "REJECTED"
    elif event_type in {"PAYMENT_FAILED_WEBHOOK", "PAYMENT_USER_DROPPED_WEBHOOK"}:
        status = str(payment.get("payment_status", "FAILED")).upper()
        _set_payment_failure(order_id, "CANCELLED" if status == "USER_DROPPED" else "FAILED")
        processing_status = "PROCESSED"
    elif event_type == "REFUND_STATUS_WEBHOOK" and order_id:
        ref_status = str(refund.get("refund_status") or "PENDING").upper()
        ref_id = str(refund.get("refund_id") or refund.get("cf_refund_id") or "")
        ref_amt = float(refund.get("refund_amount") or 0)
        conn = database.get_db_connection()
        try:
            conn.execute(
                """
                UPDATE payments
                SET refund_id = COALESCE(NULLIF(?, ''), refund_id),
                    refund_status = ?,
                    refund_amount = CASE WHEN ? > 0 THEN ? ELSE refund_amount END,
                    refunded_at = CASE WHEN ? = 'SUCCESS' THEN ? ELSE refunded_at END
                WHERE order_id = ? AND gateway_provider = 'cashfree'
                """,
                (ref_id, ref_status, ref_amt, ref_amt, ref_status, datetime.now(timezone.utc).isoformat(), order_id),
            )
            conn.commit()
        finally:
            conn.close()
        processing_status = "PROCESSED"

    conn = database.get_db_connection()
    try:
        conn.execute(
            """
            UPDATE payment_webhooks SET processing_status = ?, processed_at = ?
            WHERE event_id = ?
            """,
            (processing_status, datetime.now(timezone.utc).isoformat(), event_id),
        )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, "processed": processing_status == "PROCESSED"}), 200


@blueprint.post("/dashboards/<dashboard_id>/special-access")
def apply_special_access_api(dashboard_id: str):
    data = request.get_json(silent=True) or {}
    code = data.get("code")
    if not isinstance(code, str) or not code.strip() or len(code) > 256:
        return jsonify({"success": False, "message": "Enter a valid special access code."}), 400
    conn = database.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        ip_hash = hashlib.sha256((request.remote_addr or "unknown").encode("utf-8")).hexdigest()
        attempts = conn.execute(
            """
            SELECT COUNT(*) FROM special_access_attempts
            WHERE user_id = ? AND ip_hash = ?
              AND attempted_at >= datetime('now', '-15 minutes')
            """,
            (_user()["id"], ip_hash),
        ).fetchone()[0]
        if attempts >= 10:
            conn.rollback()
            return jsonify({"success": False, "message": "Too many code attempts. Try again in 15 minutes."}), 429
        dashboard = _owned_dashboard(conn, dashboard_id, _user()["id"])
        if not dashboard:
            conn.rollback()
            return jsonify({"success": False, "message": "Dashboard not found."}), 404
        existing = _access(conn, dashboard_id, _user()["id"])
        if existing:
            win = _compute_access_window(existing["granted_at"], existing["expires_at"])
            if win["is_interactive_active"]:
                conn.rollback()
                return jsonify({"success": True, "already_authorized": True, **_dashboard_access_payload(conn, dashboard_id, _user()["id"])})
        code_row = conn.execute(
            """
            SELECT id FROM special_access_codes
            WHERE code_hash = ? AND is_active = 1
            """,
            (_special_code_hash(code),),
        ).fetchone()
        if not code_row:
            conn.execute(
                """
                INSERT INTO special_access_attempts(user_id, ip_hash, succeeded)
                VALUES (?, ?, 0)
                """,
                (_user()["id"], ip_hash),
            )
            conn.commit()
            return jsonify({"success": False, "message": "Invalid or inactive special access code."}), 400

        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(days=ACCESS_VALIDITY_DAYS)).isoformat()
        if existing:
            conn.execute(
                """
                UPDATE dashboard_access
                SET access_type = 'SPECIAL_CODE', code_id = ?, expires_at = ?,
                    last_renewed_at = ?, renewal_count = COALESCE(renewal_count, 0) + 1,
                    report_download_permanent = 1
                WHERE dashboard_id = ? AND user_id = ?
                """,
                (code_row["id"], expires_iso, now_iso, dashboard_id, _user()["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO dashboard_access(
                    dashboard_id, user_id, access_type, code_id, granted_at, expires_at, report_download_permanent
                )
                VALUES (?, ?, 'SPECIAL_CODE', ?, ?, ?, 1)
                """,
                (dashboard_id, _user()["id"], code_row["id"], now_iso, expires_iso),
            )
        conn.execute(
            """
            INSERT OR IGNORE INTO special_access_redemptions(code_id, dashboard_id, user_id)
            VALUES (?, ?, ?)
            """,
            (code_row["id"], dashboard_id, _user()["id"]),
        )
        conn.execute(
            """
            INSERT INTO special_access_attempts(user_id, ip_hash, code_id, succeeded)
            VALUES (?, ?, ?, 1)
            """,
            (_user()["id"], ip_hash, code_row["id"]),
        )
        conn.commit()
        return jsonify(
            {
                "success": True,
                "allowed": True,
                "access_type": "SPECIAL_CODE",
                "expires_at": expires_iso,
                "remaining_days": ACCESS_VALIDITY_DAYS,
                "message": "Special access applied. Interactive access active for 30 days and report downloads enabled.",
            }
        )
    except sqlite3.IntegrityError:
        conn.rollback()
        return jsonify({"success": False, "message": "Special access could not be applied. Refresh and retry."}), 409
    finally:
        conn.close()


@blueprint.post("/dashboards/<dashboard_id>/artifacts")
def upload_dashboard_artifact_api(dashboard_id: str):
    request.max_content_length = MAX_ARTIFACT_REQUEST_BYTES
    user_id = _user()["id"]
    artifact_type = str(request.form.get("artifact_type", ""))
    if artifact_type not in ARTIFACT_TYPES:
        return jsonify({"success": False, "message": "Unsupported download format."}), 400
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"success": False, "message": "The generated file is missing."}), 400
    suffix, mime_type = ARTIFACT_TYPES[artifact_type]
    original_name = secure_filename(uploaded.filename)
    if not original_name.lower().endswith(suffix):
        original_name = (original_name or artifact_type) + suffix
    artifact_id = uuid.uuid4().hex
    artifact_dir = database.UPLOAD_DIR / "dashboard_artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    temporary_path = artifact_dir / f".{artifact_id}.uploading"
    storage_name = f"{artifact_id}{suffix}"
    storage_path = artifact_dir / storage_name
    committed = False
    conn = database.get_db_connection()
    try:
        dashboard = _owned_dashboard(conn, dashboard_id, user_id)
        if not dashboard:
            return jsonify({"success": False, "message": "Dashboard not found."}), 404
        previous_artifact = conn.execute(
            "SELECT storage_path FROM dashboard_artifacts WHERE dashboard_id = ? AND artifact_type = ?",
            (dashboard_id, artifact_type),
        ).fetchone()
        total_bytes = 0
        with temporary_path.open("xb") as destination:
            while chunk := uploaded.stream.read(ARTIFACT_CHUNK_BYTES):
                total_bytes += len(chunk)
                if total_bytes > MAX_ARTIFACT_BYTES:
                    return jsonify(
                        {"success": False, "message": "The generated file exceeds the 1 GB limit."}
                    ), 413
                destination.write(chunk)
        if total_bytes == 0:
            return jsonify({"success": False, "message": "The generated file is empty."}), 400
        os.replace(temporary_path, storage_path)
        conn.execute(
            """
            INSERT INTO dashboard_artifacts(
                id, dashboard_id, user_id, artifact_type, file_name, mime_type, content, storage_path
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dashboard_id, artifact_type) DO UPDATE SET
                id = excluded.id, user_id = excluded.user_id, file_name = excluded.file_name,
                mime_type = excluded.mime_type, content = excluded.content,
                storage_path = excluded.storage_path,
                created_at = CURRENT_TIMESTAMP
            """,
            (
                artifact_id, dashboard_id, user_id, artifact_type, original_name,
                mime_type, sqlite3.Binary(b""), storage_name,
            ),
        )
        conn.commit()
        committed = True
        if previous_artifact and previous_artifact["storage_path"]:
            previous_path = (artifact_dir / previous_artifact["storage_path"]).resolve()
            if previous_path.parent == artifact_dir.resolve() and previous_path.is_file():
                try:
                    previous_path.unlink()
                except OSError:
                    logger.warning("Unable to remove replaced dashboard artifact: %s", previous_path)
        return jsonify({"success": True, "artifact_id": artifact_id}), 201
    finally:
        conn.close()
        if not committed:
            for path in (temporary_path, storage_path):
                if path.exists():
                    path.unlink()


def _build_dynamic_export(dashboard_row: sqlite3.Row, artifact_type: str) -> tuple[BytesIO, str, str] | None:
    """Dynamically builds CSV, XLSX, or JSON export for an owned, purchased dashboard."""
    try:
        payload = json.loads(dashboard_row["dashboard_json"])
        rows = payload.get("rows", [])
    except Exception:
        rows = []
    safe_base = secure_filename(dashboard_row["name"] or "GW_Dashboard") or "GW_Dashboard"
    if artifact_type == "csv":
        sio = StringIO()
        if rows and isinstance(rows[0], dict):
            fieldnames = list(rows[0].keys())
            writer = csv.DictWriter(sio, fieldnames=fieldnames)
            writer.writeheader()
            for r in rows:
                writer.writerow({k: r.get(k, "") for k in fieldnames})
        bio = BytesIO(("\ufeff" + sio.getvalue()).encode("utf-8"))
        return bio, "text/csv; charset=utf-8", f"{safe_base}.csv"
    if artifact_type == "json":
        bio = BytesIO(json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8"))
        return bio, "application/json; charset=utf-8", f"{safe_base}.json"
    if artifact_type == "xlsx":
        import pandas as pd
        df = pd.DataFrame(rows)
        bio = BytesIO()
        with pd.ExcelWriter(bio, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="Dashboard Data")
        bio.seek(0)
        return bio, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", f"{safe_base}.xlsx"
    return None


@blueprint.get("/dashboards/<dashboard_id>/downloads/<artifact_type>")
def download_dashboard_artifact_api(dashboard_id: str, artifact_type: str):
    """Protected download handler: verifies auth, ownership, and permanent purchased report rights."""
    if artifact_type not in ARTIFACT_TYPES:
        return jsonify({"success": False, "message": "Unsupported download format."}), 404
    user_id = _user()["id"]
    conn = database.get_db_connection()
    try:
        dashboard = _owned_dashboard(conn, dashboard_id, user_id)
        if not dashboard:
            return jsonify({"success": False, "message": "Dashboard not found."}), 404

        access = _access(conn, dashboard_id, user_id)
        if not access:
            return jsonify(
                {
                    "success": False,
                    "payment_required": True,
                    "message": "Payment or special access is required before downloading.",
                }
            ), 402

        # Purchased report downloads remain available permanently even after 30-day interactive expiry.
        if not (access["report_download_permanent"] if access["report_download_permanent"] is not None else 1):
            return jsonify({"success": False, "payment_required": True, "message": "Download access revoked."}), 402

        artifact = conn.execute(
            """
            SELECT a.id, a.file_name, a.mime_type, a.content, a.storage_path
            FROM dashboard_artifacts a
            WHERE a.dashboard_id = ? AND a.user_id = ? AND a.artifact_type = ?
            """,
            (dashboard_id, user_id, artifact_type),
        ).fetchone()

        artifact_id = None
        if artifact:
            artifact_id = artifact["id"]
            if artifact["storage_path"]:
                artifact_dir = (database.UPLOAD_DIR / "dashboard_artifacts").resolve()
                artifact_path = (artifact_dir / artifact["storage_path"]).resolve()
                if artifact_path.parent != artifact_dir or not artifact_path.is_file():
                    logger.error("Stored dashboard artifact is missing or has an invalid path: %s", artifact["id"])
                    return jsonify({"success": False, "message": "The stored download is unavailable."}), 500
                file_obj: Any = artifact_path
            else:
                file_obj = BytesIO(artifact["content"])
            mime_type = artifact["mime_type"]
            file_name = artifact["file_name"]
        else:
            dynamic = _build_dynamic_export(dashboard, artifact_type)
            if not dynamic:
                return jsonify({"success": False, "message": "Generate this file in the dashboard before downloading."}), 404
            file_obj, mime_type, file_name = dynamic

        ip_hash = hashlib.sha256((request.remote_addr or "unknown").encode("utf-8")).hexdigest()
        conn.execute(
            """
            INSERT INTO download_history(
                id, user_id, dashboard_id, artifact_id, artifact_type, file_name,
                downloaded_at, ip_hash, user_agent
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                user_id,
                dashboard_id,
                artifact_id,
                artifact_type,
                file_name,
                datetime.now(timezone.utc).isoformat(),
                ip_hash,
                str(request.headers.get("User-Agent", ""))[:240],
            ),
        )
        conn.commit()

        return send_file(
            file_obj,
            mimetype=mime_type,
            as_attachment=True,
            download_name=file_name,
            max_age=0,
        )
    finally:
        conn.close()


@blueprint.get("/downloads/history")
def user_download_history_api():
    user_id = _user()["id"]
    conn = database.get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT dh.id, dh.dashboard_id, d.name AS dashboard_name, d.dataset_name,
                   dh.artifact_type, dh.file_name, dh.downloaded_at
            FROM download_history dh
            LEFT JOIN dashboards d ON d.id = dh.dashboard_id
            WHERE dh.user_id = ?
            ORDER BY dh.downloaded_at DESC
            LIMIT 250
            """,
            (user_id,),
        ).fetchall()
        return jsonify({"success": True, "downloads": [dict(r) for r in rows]})
    finally:
        conn.close()


@blueprint.get("/history")
def dashboard_payment_history_api():
    user_id = _user()["id"]
    status_filter = str(request.args.get("status", "")).strip().upper()
    currency_filter = str(request.args.get("currency", "")).strip().upper()
    search_q = str(request.args.get("q", "")).strip().lower()
    conn = database.get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT p.id, p.order_id, p.user_id, u.user_uuid, p.dashboard_id, p.amount,
                   p.currency, p.payment_status, p.gateway_transaction_id, p.payment_id,
                   p.transaction_id, p.payment_method, p.method, p.paid_at, p.created_at,
                   p.access_type, p.download_permission, p.receipt_number,
                   p.refund_id, p.refund_status, p.refund_amount, p.refunded_at,
                   p.purchase_type, p.access_expires_at,
                   d.name AS dashboard_name, r.name AS report_name
            FROM payments p
            JOIN users u ON u.id = p.user_id
            LEFT JOIN dashboards d ON d.id = p.dashboard_id
            LEFT JOIN reports r ON r.id = p.report_id
            WHERE p.user_id = ?
            ORDER BY p.id DESC
            """,
            (user_id,),
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            st = str(item.get("payment_status") or "").upper()
            cur = str(item.get("currency") or "INR").upper()
            if status_filter and status_filter != "ALL":
                if status_filter == "REFUNDED":
                    if str(item.get("refund_status") or "NONE").upper() not in {"SUCCESS", "PENDING"}:
                        continue
                elif st != status_filter:
                    continue
            if currency_filter and currency_filter != "ALL" and cur != currency_filter:
                continue
            if search_q:
                hay = f"{item.get('order_id','')} {item.get('gateway_transaction_id','')} {item.get('receipt_number','')} {item.get('dashboard_id','')} {item.get('dashboard_name','')}".lower()
                if search_q not in hay:
                    continue
            items.append(item)
        return jsonify({"success": True, "payments": items})
    finally:
        conn.close()


@blueprint.get("/receipts/<receipt_number>")
def get_dashboard_receipt_api(receipt_number: str):
    user = _user()
    conn = database.get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT pr.*, u.name AS customer_name, u.email AS customer_email,
                   u.mobile AS customer_mobile, u.user_uuid,
                   d.name AS dashboard_name, d.dataset_name,
                   p.purchase_type, p.access_expires_at, p.refund_status, p.refund_amount
            FROM payment_receipts pr
            JOIN users u ON u.id = pr.user_id
            LEFT JOIN dashboards d ON d.id = pr.dashboard_id
            LEFT JOIN payments p ON p.id = pr.payment_row_id
            WHERE pr.receipt_number = ?
            """,
            (receipt_number,),
        ).fetchone()
        if not row:
            return jsonify({"success": False, "message": "Receipt not found."}), 404
        if row["user_id"] != user["id"] and not _admin():
            return jsonify({"success": False, "message": "Access denied."}), 403
        return jsonify({"success": True, "receipt": dict(row)})
    finally:
        conn.close()


@blueprint.get("/admin/overview")
def admin_billing_overview_api():
    if not _admin():
        return jsonify({"success": False, "message": "Admin access required."}), 403
    search_q = str(request.args.get("q", "")).strip().lower()
    conn = database.get_db_connection()
    try:
        users = conn.execute(
            """
            SELECT u.id AS user_id, u.user_uuid, u.name, u.email, u.mobile, u.role,
                   COALESCE(u.account_status, 'ACTIVE') AS account_status, u.created_at,
                   COUNT(DISTINCT d.id) AS dashboard_count,
                   SUM(CASE WHEN da.access_type = 'PAID' THEN 1 ELSE 0 END) AS paid_count,
                   SUM(CASE WHEN da.access_type = 'SPECIAL_CODE' THEN 1 ELSE 0 END) AS free_count
            FROM users u
            LEFT JOIN dashboards d ON d.user_id = u.id
            LEFT JOIN dashboard_access da ON da.dashboard_id = d.id AND da.user_id = u.id
            GROUP BY u.id
            ORDER BY u.id DESC
            """
        ).fetchall()

        payments = conn.execute(
            """
            SELECT p.id, p.user_id, u.user_uuid, u.name AS user_name, u.email, p.dashboard_id,
                   d.name AS dashboard_name, p.report_id, r.name AS report_name,
                   p.order_id, p.amount, p.currency, p.payment_status, p.access_type,
                   p.gateway_provider, p.gateway_transaction_id, p.download_permission,
                   p.receipt_number, p.refund_id, p.refund_status, p.refund_amount,
                   p.refunded_at, p.purchase_type, p.access_expires_at, p.paid_at, p.created_at
            FROM payments p
            JOIN users u ON u.id = p.user_id
            LEFT JOIN dashboards d ON d.id = p.dashboard_id
            LEFT JOIN reports r ON r.id = p.report_id
            ORDER BY p.id DESC
            LIMIT 1000
            """
        ).fetchall()

        access_rows = conn.execute(
            "SELECT dashboard_id, user_id, access_type, granted_at, expires_at FROM dashboard_access"
        ).fetchall()
        active_access_count = 0
        expired_access_count = 0
        for ar in access_rows:
            win = _compute_access_window(ar["granted_at"], ar["expires_at"])
            if win["is_interactive_active"]:
                active_access_count += 1
            else:
                expired_access_count += 1

        total_dashboards = conn.execute("SELECT COUNT(*) FROM dashboards").fetchone()[0]
        total_downloads = conn.execute("SELECT COUNT(*) FROM download_history").fetchone()[0]

        inr_revenue = 0.0
        usd_revenue = 0.0
        successful_count = 0
        failed_count = 0
        pending_count = 0
        refund_count = 0
        daily_rev: dict[str, dict[str, float]] = {}
        monthly_rev: dict[str, dict[str, float]] = {}

        payment_list = [dict(row) for row in payments]
        for p in payment_list:
            st = str(p.get("payment_status") or "").upper()
            cur = str(p.get("currency") or "INR").upper()
            amt = float(p.get("amount") or 0)
            if st == "SUCCESS":
                successful_count += 1
                if cur == "USD":
                    usd_revenue += amt
                else:
                    inr_revenue += amt
                dt_str = str(p.get("paid_at") or p.get("created_at") or "")
                day_key = dt_str[:10] if len(dt_str) >= 10 else "Unknown"
                month_key = dt_str[:7] if len(dt_str) >= 7 else "Unknown"
                daily_rev.setdefault(day_key, {"INR": 0.0, "USD": 0.0, "count": 0})
                daily_rev[day_key]["INR" if cur != "USD" else "USD"] += amt
                daily_rev[day_key]["count"] += 1
                monthly_rev.setdefault(month_key, {"INR": 0.0, "USD": 0.0, "count": 0})
                monthly_rev[month_key]["INR" if cur != "USD" else "USD"] += amt
                monthly_rev[month_key]["count"] += 1
            elif st == "PENDING":
                pending_count += 1
            elif st in {"FAILED", "CANCELLED", "EXPIRED", "TERMINATED", "REJECTED"}:
                failed_count += 1
            if str(p.get("refund_status") or "NONE").upper() in {"SUCCESS", "PENDING"}:
                refund_count += 1

        free_users = conn.execute(
            """
            SELECT DISTINCT u.id AS user_id, u.name, u.email, u.mobile,
                   COUNT(DISTINCT da.dashboard_id) AS free_dashboard_count
            FROM users u
            JOIN dashboard_access da ON da.user_id = u.id AND da.access_type = 'SPECIAL_CODE'
            GROUP BY u.id
            ORDER BY u.id DESC
            """
        ).fetchall()
        paid_users = conn.execute(
            """
            SELECT DISTINCT u.id AS user_id, u.name, u.email, u.mobile,
                   COUNT(DISTINCT da.dashboard_id) AS paid_dashboard_count
            FROM users u
            JOIN dashboard_access da ON da.user_id = u.id AND da.access_type = 'PAID'
            GROUP BY u.id
            ORDER BY u.id DESC
            """
        ).fetchall()
        recent_downloads = conn.execute(
            """
            SELECT dh.id, dh.user_id, u.name AS user_name, u.email, dh.dashboard_id,
                   d.name AS dashboard_name, dh.artifact_type, dh.file_name, dh.downloaded_at
            FROM download_history dh
            JOIN users u ON u.id = dh.user_id
            LEFT JOIN dashboards d ON d.id = dh.dashboard_id
            ORDER BY dh.downloaded_at DESC
            LIMIT 200
            """
        ).fetchall()

        if search_q:
            user_list = [
                dict(r) for r in users
                if search_q in f"{r['name']} {r['email']} {r['user_uuid'] or ''} {r['user_id']}".lower()
            ]
            payment_list = [
                p for p in payment_list
                if search_q in f"{p.get('user_name','')} {p.get('email','')} {p.get('dashboard_id','')} {p.get('order_id','')} {p.get('gateway_transaction_id','')}".lower()
            ]
        else:
            user_list = [dict(r) for r in users]

        today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        month_key = datetime.now(timezone.utc).strftime("%Y-%m")
        daily_series = [{"date": k, **v} for k, v in sorted(daily_rev.items())][-30:]
        monthly_series = [{"month": k, **v} for k, v in sorted(monthly_rev.items())][-12:]

        return jsonify(
            {
                "success": True,
                "stats": {
                    "total_users": len(users),
                    "total_dashboards": int(total_dashboards),
                    "total_purchases": successful_count,
                    "inr_revenue": round(inr_revenue, 2),
                    "usd_revenue": round(usd_revenue, 2),
                    "today_inr_revenue": round(daily_rev.get(today_key, {}).get("INR", 0.0), 2),
                    "today_usd_revenue": round(daily_rev.get(today_key, {}).get("USD", 0.0), 2),
                    "month_inr_revenue": round(monthly_rev.get(month_key, {}).get("INR", 0.0), 2),
                    "month_usd_revenue": round(monthly_rev.get(month_key, {}).get("USD", 0.0), 2),
                    "successful_payments": successful_count,
                    "failed_payments": failed_count,
                    "pending_payments": pending_count,
                    "refunds": refund_count,
                    "active_access": active_access_count,
                    "expired_access": expired_access_count,
                    "total_downloads": int(total_downloads),
                },
                "charts": {
                    "daily_revenue": daily_series,
                    "monthly_revenue": monthly_series,
                },
                "users": user_list,
                "payments": payment_list,
                "paid_users": [dict(row) for row in paid_users],
                "free_users": [dict(row) for row in free_users],
                "downloads": [dict(row) for row in recent_downloads],
                "activity_logs": database.get_admin_activity_logs(100),
            }
        )
    finally:
        conn.close()


@blueprint.post("/admin/payments/<order_id>/verify")
def admin_verify_cashfree_order_api(order_id: str):
    if not _admin():
        return jsonify({"success": False, "message": "Admin access required."}), 403
    conn = database.get_db_connection()
    try:
        payment = conn.execute(
            "SELECT id, user_id, dashboard_id, amount_paise, currency, payment_status FROM payments WHERE order_id = ? AND gateway_provider = 'cashfree'",
            (order_id,),
        ).fetchone()
    finally:
        conn.close()
    if not payment:
        return jsonify({"success": False, "message": "Cashfree order not found."}), 404
    try:
        gw_order = cashfree_gateway.fetch_order(order_id)
        gw_payments = cashfree_gateway.fetch_order_payments(order_id)
    except cashfree_gateway.CashfreeError as error:
        return jsonify({"success": False, "message": str(error)}), error.status_code

    currency = str(payment["currency"] or "INR").upper()
    expected_minor = PRICING.get(currency, {}).get("minor", 9900)
    successful = next(
        (
            item for item in gw_payments
            if item.get("order_id") == order_id
            and str(item.get("payment_status", "")).upper() == "SUCCESS"
            and _to_minor_units(item.get("payment_amount")) == expected_minor
            and item.get("cf_payment_id") is not None
        ),
        None,
    )
    if successful:
        finalize_payment(order_id, str(successful["cf_payment_id"]), expected_minor, currency)
        database.log_admin_activity(_user()["id"], "VERIFY_ORDER_SUCCESS", "payment", order_id, {"cf_payment_id": successful["cf_payment_id"]})
        return jsonify({"success": True, "status": "SUCCESS", "transaction_id": str(successful["cf_payment_id"])})

    order_status = str(gw_order.get("order_status", "PENDING")).upper()
    _set_payment_failure(order_id, order_status, f"Verified by admin: {order_status}")
    database.log_admin_activity(_user()["id"], "VERIFY_ORDER_STATUS", "payment", order_id, {"order_status": order_status})
    return jsonify({"success": True, "status": order_status})


@blueprint.post("/admin/payments/<order_id>/refund")
def admin_refund_order_api(order_id: str):
    if not _admin():
        return jsonify({"success": False, "message": "Admin access required."}), 403
    data = request.get_json(silent=True) or {}
    note = str(data.get("note", "Refund initiated by administrator")).strip() or "Refund initiated by administrator"
    conn = database.get_db_connection()
    try:
        payment = conn.execute(
            """
            SELECT p.*, u.name AS user_name, u.email AS user_email
            FROM payments p
            JOIN users u ON u.id = p.user_id
            WHERE p.order_id = ? AND p.gateway_provider = 'cashfree'
            """,
            (order_id,),
        ).fetchone()
    finally:
        conn.close()
    if not payment:
        return jsonify({"success": False, "message": "Cashfree order not found."}), 404
    if str(payment["payment_status"]).upper() != "SUCCESS":
        return jsonify({"success": False, "message": "Only successful payments can be refunded."}), 400
    if str(payment["refund_status"] or "NONE").upper() in {"SUCCESS", "PENDING"}:
        return jsonify({"success": False, "message": f"Refund already {payment['refund_status']}."}), 409

    refund_amount = float(data.get("amount") or payment["amount"] or 0)
    if refund_amount <= 0 or refund_amount > float(payment["amount"] or 0):
        return jsonify({"success": False, "message": "Invalid refund amount."}), 400

    refund_id = f"rf_{uuid.uuid4().hex[:24]}"
    try:
        cf_refund = cashfree_gateway.create_refund(
            order_id=order_id,
            refund_id=refund_id,
            refund_amount=refund_amount,
            refund_note=note,
        )
    except cashfree_gateway.CashfreeError as error:
        return jsonify({"success": False, "message": str(error)}), error.status_code

    ref_status = str(cf_refund.get("refund_status") or "PENDING").upper()
    cf_ref_id = str(cf_refund.get("refund_id") or cf_refund.get("cf_refund_id") or refund_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = database.get_db_connection()
    try:
        conn.execute(
            """
            UPDATE payments
            SET refund_id = ?, refund_status = ?, refund_amount = ?,
                refunded_at = CASE WHEN ? = 'SUCCESS' THEN ? ELSE refunded_at END
            WHERE id = ?
            """,
            (cf_ref_id, ref_status, refund_amount, ref_status, now_iso, payment["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    database.log_admin_activity(
        _user()["id"],
        "INITIATE_REFUND",
        "payment",
        order_id,
        {"refund_id": cf_ref_id, "amount": refund_amount, "currency": payment["currency"], "status": ref_status},
    )
    symbol = PRICING.get(str(payment["currency"] or "INR").upper(), {}).get("symbol", "₹")
    amount_str = f"{symbol}{refund_amount:.2f} {payment['currency']}"
    database.add_notification(
        payment["user_id"],
        "REFUND",
        f"Refund {ref_status} for Order {order_id}",
        f"Refund {cf_ref_id} ({amount_str}) is {ref_status}.",
        link="/payment-history.html",
    )
    mailer.send_refund_confirmation(
        payment["user_name"],
        payment["user_email"],
        order_id,
        cf_ref_id,
        amount_str,
        ref_status,
    )
    return jsonify({"success": True, "refund_id": cf_ref_id, "refund_status": ref_status, "amount": refund_amount})


@blueprint.post("/admin/users/<int:user_id>/status")
def admin_set_user_status_api(user_id: int):
    if not _admin():
        return jsonify({"success": False, "message": "Admin access required."}), 403
    if user_id == _user()["id"]:
        return jsonify({"success": False, "message": "You cannot suspend or disable your own admin account."}), 400
    data = request.get_json(silent=True) or {}
    result = database.set_user_account_status(user_id, str(data.get("status", "")), _user()["id"])
    return jsonify(result), 200 if result.get("success") else 400


@blueprint.get("/admin/codes")
def admin_special_codes_api():
    if not _admin():
        return jsonify({"success": False, "message": "Admin access required."}), 403
    conn = database.get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT c.id, c.label, c.is_active, c.created_at, c.updated_at,
                   COUNT(r.id) AS redemption_count
            FROM special_access_codes c
            LEFT JOIN special_access_redemptions r ON r.code_id = c.id
            GROUP BY c.id
            ORDER BY c.id
            """
        ).fetchall()
        return jsonify({"success": True, "codes": [dict(row) for row in rows]})
    finally:
        conn.close()


@blueprint.post("/admin/codes/<int:code_id>")
def set_special_code_status_api(code_id: int):
    if not _admin():
        return jsonify({"success": False, "message": "Admin access required."}), 403
    data = request.get_json(silent=True) or {}
    active = data.get("active")
    if not isinstance(active, bool):
        return jsonify({"success": False, "message": "active must be true or false."}), 400
    conn = database.get_db_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE special_access_codes
            SET is_active = ?, updated_by = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (int(active), _user()["id"], code_id),
        )
        conn.commit()
        if not cursor.rowcount:
            return jsonify({"success": False, "message": "Special access code not found."}), 404
        database.log_admin_activity(_user()["id"], "TOGGLE_SPECIAL_CODE", "special_code", str(code_id), {"active": active})
        return jsonify({"success": True, "active": active})
    finally:
        conn.close()


@blueprint.get("/admin/users/<int:user_id>/dashboards")
def admin_user_dashboards_api(user_id: int):
    if not _admin():
        return jsonify({"success": False, "message": "Admin access required."}), 403
    conn = database.get_db_connection()
    try:
        user = conn.execute(
            "SELECT id, user_uuid, name, email, mobile, COALESCE(account_status, 'ACTIVE') AS account_status FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not user:
            return jsonify({"success": False, "message": "User not found."}), 404
        rows = conn.execute(
            """
            SELECT d.id AS dashboard_id, d.name AS dashboard_name, d.dataset_name,
                   d.created_at, r.id AS report_id, r.name AS report_name,
                   da.access_type, da.granted_at, da.expires_at, da.renewal_count,
                   p.order_id, p.payment_status, p.gateway_transaction_id, p.amount, p.currency
            FROM dashboards d
            LEFT JOIN reports r ON r.dashboard_id = d.id AND r.user_id = d.user_id
            LEFT JOIN dashboard_access da ON da.dashboard_id = d.id AND da.user_id = d.user_id
            LEFT JOIN payments p ON p.id = da.payment_id
            WHERE d.user_id = ?
            ORDER BY d.created_at DESC
            """,
            (user_id,),
        ).fetchall()
        dashboards = []
        for r in rows:
            item = dict(r)
            if item.get("access_type"):
                win = _compute_access_window(item.get("granted_at"), item.get("expires_at"))
                item["remaining_days"] = win["remaining_days"]
                item["access_status"] = "ACTIVE" if win["is_interactive_active"] else "EXPIRED"
            else:
                item["remaining_days"] = 0
                item["access_status"] = "UNPAID"
            dashboards.append(item)
        return jsonify({"success": True, "user": dict(user), "dashboards": dashboards})
    finally:
        conn.close()
