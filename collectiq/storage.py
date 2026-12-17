"""Thread-safe SQLite persistence layer for CollectIQ (Python stdlib only).

Uses Write-Ahead Logging (``PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;``)
and a shared re-entrant lock so concurrent requests on ``ThreadingHTTPServer``
never interleave transactions or fork the SHA-256 audit hash chain.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB_REL = Path("data") / "collectiq.db"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def resolve_db_path(db_path: str | Path | None = None) -> str:
    """Resolve the configured SQLite database path.

    Precedence:
      1. Explicit ``db_path`` argument
      2. ``COLLECTIQ_DB_PATH`` environment variable
      3. ``/tmp/collectiq.db`` when running on Vercel serverless (``VERCEL`` env var truthy)
      4. ``data/collectiq.db`` (auto-creating ``data/`` if missing)

    Supports ``:memory:`` for isolated in-memory databases.
    """
    if db_path is not None:
        raw = str(db_path).strip()
    else:
        raw = os.environ.get("COLLECTIQ_DB_PATH", "").strip()
    if not raw and os.environ.get("VERCEL", "").strip():
        if os.name != "nt":
            Path("/tmp").mkdir(parents=True, exist_ok=True)
        return "/tmp/collectiq.db"
    if not raw:
        raw = str(Path(__file__).resolve().parents[1] / DEFAULT_DB_REL)
    if raw == ":memory:":
        return ":memory:"
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


class Storage:
    """SQLite persistence backing the audit ledger, arrangements, HITL packs, and state."""

    def __init__(self, db_path: str | Path | None = None, lock: threading.RLock | None = None):
        self.db_path = resolve_db_path(db_path)
        self._lock = lock if lock is not None else threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=FULL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=30000;")
            self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS audit_ledger (
                    seq           INTEGER PRIMARY KEY,
                    timestamp_utc TEXT NOT NULL,
                    event_type    TEXT NOT NULL,
                    actor         TEXT NOT NULL,
                    account_id    TEXT,
                    details_json  TEXT NOT NULL,
                    prev_hash     TEXT NOT NULL,
                    record_hash   TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_account ON audit_ledger(account_id);
                CREATE INDEX IF NOT EXISTS idx_audit_event   ON audit_ledger(event_type);

                CREATE TABLE IF NOT EXISTS arrangements (
                    account_id   TEXT PRIMARY KEY,
                    state        TEXT NOT NULL,
                    updated_utc  TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS hitl_packs (
                    account_id   TEXT NOT NULL,
                    pack_type    TEXT NOT NULL,
                    reference    TEXT NOT NULL,
                    status       TEXT NOT NULL,
                    drafted_by   TEXT NOT NULL,
                    updated_utc  TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (account_id, pack_type)
                );

                CREATE TABLE IF NOT EXISTS portfolio_state (
                    key         TEXT PRIMARY KEY,
                    updated_utc TEXT NOT NULL,
                    value_json  TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS webhook_subscribers (
                    id             TEXT PRIMARY KEY,
                    name           TEXT NOT NULL,
                    target_url     TEXT NOT NULL,
                    events_json    TEXT NOT NULL,
                    format         TEXT NOT NULL,
                    secret         TEXT NOT NULL,
                    dry_run        INTEGER NOT NULL DEFAULT 1,
                    active         INTEGER NOT NULL DEFAULT 1,
                    created_at_utc TEXT NOT NULL,
                    created_by     TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS webhook_deliveries (
                    delivery_id   TEXT PRIMARY KEY,
                    subscriber_id TEXT NOT NULL,
                    event_type    TEXT NOT NULL,
                    format        TEXT NOT NULL,
                    target_url    TEXT NOT NULL,
                    status        TEXT NOT NULL,
                    http_status   INTEGER,
                    signature     TEXT NOT NULL,
                    payload_hash  TEXT NOT NULL,
                    payload_json  TEXT NOT NULL,
                    timestamp_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_wh_del_ts ON webhook_deliveries(timestamp_utc DESC);

                CREATE TABLE IF NOT EXISTS underwriting_cases (
                    case_id                 TEXT PRIMARY KEY,
                    buyer_name              TEXT NOT NULL,
                    account_id              TEXT NOT NULL,
                    entity_type             TEXT NOT NULL,
                    annual_turnover_zar     REAL NOT NULL,
                    requested_limit_zar     REAL NOT NULL,
                    approved_limit_zar      REAL NOT NULL DEFAULT 0,
                    credit_terms_days       INTEGER NOT NULL DEFAULT 30,
                    insured_pct             REAL NOT NULL DEFAULT 85,
                    sop_checklist_json      TEXT NOT NULL,
                    underwriter_notes       TEXT NOT NULL DEFAULT '',
                    escalation_required     INTEGER NOT NULL DEFAULT 0,
                    escalation_reasons_json TEXT NOT NULL DEFAULT '[]',
                    status                  TEXT NOT NULL,
                    reviewed_by             TEXT NOT NULL DEFAULT '',
                    escalated_approved_by   TEXT NOT NULL DEFAULT '',
                    updated_at_utc          TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_uw_account ON underwriting_cases(account_id);
                CREATE INDEX IF NOT EXISTS idx_uw_status  ON underwriting_cases(status);

                CREATE TABLE IF NOT EXISTS trade_credit_accounts (
                    account_id     TEXT PRIMARY KEY,
                    status         TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL,
                    payload_json   TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS model_inventory (
                    model_id                  TEXT PRIMARY KEY,
                    version_hash              TEXT NOT NULL,
                    risk_tier                 TEXT NOT NULL,
                    accountable_owner         TEXT NOT NULL,
                    last_validated_utc        TEXT NOT NULL,
                    next_review_due           TEXT NOT NULL,
                    vendor_concentration_risk TEXT NOT NULL,
                    aiia_status               TEXT NOT NULL,
                    metadata_json             TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS external_panels (
                    panel_id                 TEXT PRIMARY KEY,
                    panel_name               TEXT NOT NULL,
                    panel_type               TEXT NOT NULL,
                    bbee_level               TEXT NOT NULL,
                    cfdc_reg_number          TEXT NOT NULL,
                    cfdc_expiry_date         TEXT NOT NULL,
                    goi_outsourcing_approved INTEGER NOT NULL DEFAULT 1,
                    status                   TEXT NOT NULL,
                    updated_at_utc           TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_panels_type ON external_panels(panel_type);

                CREATE TABLE IF NOT EXISTS popia_s71_contests (
                    contest_id         TEXT PRIMARY KEY,
                    account_id         TEXT NOT NULL,
                    submitted_by       TEXT NOT NULL,
                    reason             TEXT NOT NULL,
                    drivers_json       TEXT NOT NULL,
                    status             TEXT NOT NULL,
                    sla_due_date       TEXT NOT NULL,
                    resolution_outcome TEXT NOT NULL DEFAULT '',
                    resolution_reason  TEXT NOT NULL DEFAULT '',
                    resolved_by        TEXT NOT NULL DEFAULT '',
                    created_at_utc     TEXT NOT NULL,
                    resolved_at_utc    TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_s71_account ON popia_s71_contests(account_id);

                CREATE TABLE IF NOT EXISTS iso_dsar_requests (
                    dsar_id            TEXT PRIMARY KEY,
                    account_id         TEXT NOT NULL,
                    request_type       TEXT NOT NULL,
                    role_tag           TEXT NOT NULL,
                    requester_name     TEXT NOT NULL,
                    retention_override INTEGER NOT NULL DEFAULT 0,
                    retention_note     TEXT NOT NULL DEFAULT '',
                    status             TEXT NOT NULL,
                    sla_due_date       TEXT NOT NULL,
                    audit_hash         TEXT NOT NULL DEFAULT '',
                    completed_by       TEXT NOT NULL DEFAULT '',
                    created_at_utc     TEXT NOT NULL,
                    completed_at_utc   TEXT
                );

                CREATE TABLE IF NOT EXISTS iso_capa_items (
                    capa_id                   TEXT PRIMARY KEY,
                    source                    TEXT NOT NULL,
                    title                     TEXT NOT NULL DEFAULT '',
                    root_cause                TEXT NOT NULL,
                    corrective_action         TEXT NOT NULL,
                    preventive_action         TEXT NOT NULL,
                    owner_id                  TEXT NOT NULL,
                    created_by                TEXT NOT NULL,
                    due_date                  TEXT NOT NULL,
                    effectiveness_verified_by TEXT NOT NULL DEFAULT '',
                    verification_note         TEXT NOT NULL DEFAULT '',
                    status                    TEXT NOT NULL,
                    created_at_utc            TEXT NOT NULL,
                    updated_at_utc            TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS iso_risk_register (
                    risk_id               TEXT PRIMARY KEY,
                    domain                TEXT NOT NULL,
                    title                 TEXT NOT NULL,
                    description           TEXT NOT NULL,
                    likelihood            INTEGER NOT NULL,
                    impact                INTEGER NOT NULL,
                    control_effectiveness INTEGER NOT NULL DEFAULT 50,
                    residual_likelihood   INTEGER NOT NULL DEFAULT 2,
                    residual_impact       INTEGER NOT NULL DEFAULT 2,
                    inherent_score        INTEGER NOT NULL,
                    residual_score        INTEGER NOT NULL,
                    appetite_threshold    INTEGER NOT NULL DEFAULT 9,
                    appetite_status       TEXT NOT NULL,
                    owner_id              TEXT NOT NULL,
                    treatment_plan        TEXT NOT NULL DEFAULT '',
                    updated_at_utc        TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS iso_bcms_drills (
                    drill_id           TEXT PRIMARY KEY,
                    scenario           TEXT NOT NULL,
                    rto_target_minutes INTEGER NOT NULL,
                    rto_actual_minutes REAL NOT NULL,
                    rpo_target         TEXT NOT NULL,
                    rpo_actual         TEXT NOT NULL,
                    offline_scoring_ok INTEGER NOT NULL DEFAULT 1,
                    sqlite_wal_ok      INTEGER NOT NULL DEFAULT 1,
                    sha256_chain_ok    INTEGER NOT NULL DEFAULT 1,
                    status             TEXT NOT NULL,
                    executed_by        TEXT NOT NULL,
                    details_json       TEXT NOT NULL DEFAULT '{}',
                    executed_at_utc    TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sox_financial_events (
                    event_id          TEXT PRIMARY KEY,
                    control_id        TEXT NOT NULL,
                    accounting_period TEXT NOT NULL,
                    account_id        TEXT,
                    event_type        TEXT NOT NULL,
                    before_value_zar  REAL NOT NULL,
                    after_value_zar   REAL NOT NULL,
                    delta_zar         REAL NOT NULL,
                    materiality_tier  TEXT NOT NULL,
                    maker_id          TEXT NOT NULL,
                    checker_id        TEXT NOT NULL DEFAULT '',
                    reason_code       TEXT NOT NULL DEFAULT '',
                    audit_seq         INTEGER,
                    timestamp_utc     TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sox_fin_period ON sox_financial_events(accounting_period);

                CREATE TABLE IF NOT EXISTS sox_accounting_periods (
                    period_key            TEXT PRIMARY KEY,
                    status                TEXT NOT NULL,
                    sealed_by             TEXT NOT NULL DEFAULT '',
                    sealed_at_utc         TEXT,
                    period_head_hash      TEXT NOT NULL DEFAULT '',
                    total_adjustments_zar REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS sox_change_log (
                    change_id        TEXT PRIMARY KEY,
                    change_ticket_id TEXT NOT NULL,
                    category         TEXT NOT NULL,
                    summary          TEXT NOT NULL,
                    before_json      TEXT NOT NULL,
                    after_json       TEXT NOT NULL,
                    requested_by     TEXT NOT NULL,
                    approved_by      TEXT NOT NULL,
                    status           TEXT NOT NULL,
                    timestamp_utc    TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sox_access_reviews (
                    review_id        TEXT PRIMARY KEY,
                    quarter          TEXT NOT NULL,
                    scope_json       TEXT NOT NULL,
                    status           TEXT NOT NULL,
                    created_by       TEXT NOT NULL,
                    certified_by     TEXT NOT NULL DEFAULT '',
                    notes            TEXT NOT NULL DEFAULT '',
                    created_at_utc   TEXT NOT NULL,
                    certified_at_utc TEXT
                );

                CREATE TABLE IF NOT EXISTS sox_attestations (
                    attestation_id    TEXT PRIMARY KEY,
                    section           TEXT NOT NULL,
                    period_key        TEXT NOT NULL,
                    attested_by       TEXT NOT NULL,
                    head_hash         TEXT NOT NULL,
                    checked_records   INTEGER NOT NULL,
                    open_deficiencies INTEGER NOT NULL,
                    statement         TEXT NOT NULL,
                    timestamp_utc     TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS governance_incidents (
                    incident_id        TEXT PRIMARY KEY,
                    title              TEXT NOT NULL,
                    category           TEXT NOT NULL,
                    severity           TEXT NOT NULL,
                    description        TEXT NOT NULL,
                    detected_at_utc    TEXT NOT NULL,
                    notify_24h_due_utc TEXT NOT NULL,
                    notify_72h_due_utc TEXT NOT NULL,
                    containment_status TEXT NOT NULL,
                    regulator_notified INTEGER NOT NULL DEFAULT 0,
                    reported_by        TEXT NOT NULL,
                    updated_at_utc     TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS connector_sync_logs (
                    sync_id        TEXT PRIMARY KEY,
                    adapter_id     TEXT NOT NULL,
                    mode           TEXT NOT NULL,
                    record_count   INTEGER NOT NULL,
                    status         TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    audit_hash     TEXT NOT NULL DEFAULT '',
                    actor          TEXT NOT NULL,
                    summary_json   TEXT NOT NULL DEFAULT '{}',
                    timestamp_utc  TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_conn_sync_adapter ON connector_sync_logs(adapter_id);
                """
            )

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def append_audit(self, record: dict, details_json: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO audit_ledger
                        (seq, timestamp_utc, event_type, actor, account_id, details_json, prev_hash, record_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["seq"],
                        record["timestamp_utc"],
                        record["event_type"],
                        record["actor"],
                        record.get("account_id"),
                        details_json,
                        record["prev_hash"],
                        record["record_hash"],
                    ),
                )

    def load_audit(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, timestamp_utc, event_type, actor, account_id, details_json, prev_hash, record_hash
                FROM audit_ledger
                ORDER BY seq ASC
                """
            ).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "seq": r["seq"],
                    "timestamp_utc": r["timestamp_utc"],
                    "event_type": r["event_type"],
                    "actor": r["actor"],
                    "account_id": r["account_id"],
                    "details": json.loads(r["details_json"]),
                    "prev_hash": r["prev_hash"],
                    "record_hash": r["record_hash"],
                }
            )
        return out

    def save_arrangement(self, account_id: str, arr: dict) -> None:
        payload = json.dumps(arr, default=str)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO arrangements (account_id, state, updated_utc, payload_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(account_id) DO UPDATE SET
                        state=excluded.state,
                        updated_utc=excluded.updated_utc,
                        payload_json=excluded.payload_json
                    """,
                    (account_id, arr["state"], _utc_now(), payload),
                )

    def load_arrangements(self) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute("SELECT account_id, payload_json FROM arrangements").fetchall()
        return {r["account_id"]: json.loads(r["payload_json"]) for r in rows}

    def delete_arrangements_not_in(self, valid_ids: set[str]) -> None:
        with self._lock:
            rows = self._conn.execute("SELECT account_id FROM arrangements").fetchall()
            stale = [r["account_id"] for r in rows if r["account_id"] not in valid_ids]
            if stale:
                with self._conn:
                    self._conn.executemany("DELETE FROM arrangements WHERE account_id = ?", [(i,) for i in stale])

    def save_hitl_pack(self, account_id: str, pack_type: str, pack: dict) -> None:
        payload = json.dumps(pack, default=str)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO hitl_packs (account_id, pack_type, reference, status, drafted_by, updated_utc, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, pack_type) DO UPDATE SET
                        reference=excluded.reference,
                        status=excluded.status,
                        drafted_by=excluded.drafted_by,
                        updated_utc=excluded.updated_utc,
                        payload_json=excluded.payload_json
                    """,
                    (
                        account_id,
                        pack_type,
                        pack["reference"],
                        pack["status"],
                        str(pack.get("drafted_by", "")),
                        _utc_now(),
                        payload,
                    ),
                )

    def load_hitl_packs(self) -> tuple[dict[str, dict], dict[str, dict]]:
        with self._lock:
            rows = self._conn.execute("SELECT account_id, pack_type, payload_json FROM hitl_packs").fetchall()
        aods: dict[str, dict] = {}
        handovers: dict[str, dict] = {}
        for r in rows:
            item = json.loads(r["payload_json"])
            if r["pack_type"] == "AOD":
                aods[r["account_id"]] = item
            elif r["pack_type"] == "HANDOVER":
                handovers[r["account_id"]] = item
        return aods, handovers

    def delete_hitl_packs_not_in(self, valid_ids: set[str]) -> None:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT account_id FROM hitl_packs").fetchall()
            stale = [r["account_id"] for r in rows if r["account_id"] not in valid_ids]
            if stale:
                with self._conn:
                    self._conn.executemany("DELETE FROM hitl_packs WHERE account_id = ?", [(i,) for i in stale])

    def set_state(self, key: str, value) -> None:
        payload = json.dumps(value, default=str)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO portfolio_state (key, updated_utc, value_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        updated_utc=excluded.updated_utc,
                        value_json=excluded.value_json
                    """,
                    (key, _utc_now(), payload),
                )

    def get_state(self, key: str, default=None):
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM portfolio_state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value_json"]) if row else default

    def delete_state(self, key: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM portfolio_state WHERE key = ?", (key,))

    def save_webhook_subscriber(self, sub: dict) -> None:
        events_json = json.dumps(list(sub["events"]))
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO webhook_subscribers
                        (id, name, target_url, events_json, format, secret, dry_run, active, created_at_utc, created_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        target_url=excluded.target_url,
                        events_json=excluded.events_json,
                        format=excluded.format,
                        secret=excluded.secret,
                        dry_run=excluded.dry_run,
                        active=excluded.active
                    """,
                    (
                        sub["id"],
                        sub["name"],
                        sub["target_url"],
                        events_json,
                        sub["format"],
                        sub["secret"],
                        1 if sub.get("dry_run", True) else 0,
                        1 if sub.get("active", True) else 0,
                        sub.get("created_at_utc") or _utc_now(),
                        sub.get("created_by") or "system",
                    ),
                )

    def load_webhook_subscribers(self, active_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM webhook_subscribers"
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY created_at_utc ASC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "target_url": r["target_url"],
                "events": json.loads(r["events_json"]),
                "format": r["format"],
                "secret": r["secret"],
                "dry_run": bool(r["dry_run"]),
                "active": bool(r["active"]),
                "created_at_utc": r["created_at_utc"],
                "created_by": r["created_by"],
            }
            for r in rows
        ]

    def record_webhook_delivery(self, delivery: dict) -> None:
        payload_json = delivery["payload_json"]
        if not isinstance(payload_json, str):
            payload_json = json.dumps(payload_json, default=str)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO webhook_deliveries
                        (delivery_id, subscriber_id, event_type, format, target_url, status,
                         http_status, signature, payload_hash, payload_json, timestamp_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        delivery["delivery_id"],
                        delivery["subscriber_id"],
                        delivery["event_type"],
                        delivery["format"],
                        delivery["target_url"],
                        delivery["status"],
                        delivery.get("http_status"),
                        delivery["signature"],
                        delivery["payload_hash"],
                        payload_json,
                        delivery.get("timestamp_utc") or _utc_now(),
                    ),
                )

    def list_webhook_deliveries(
        self,
        limit: int = 50,
        subscriber_id: str | None = None,
        event_type: str | None = None,
    ) -> list[dict]:
        clauses, params = [], []
        if subscriber_id:
            clauses.append("subscriber_id = ?")
            params.append(subscriber_id)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM webhook_deliveries{where} ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "delivery_id": r["delivery_id"],
                    "subscriber_id": r["subscriber_id"],
                    "event_type": r["event_type"],
                    "format": r["format"],
                    "target_url": r["target_url"],
                    "status": r["status"],
                    "http_status": r["http_status"],
                    "signature": r["signature"],
                    "payload_hash": r["payload_hash"],
                    "payload_json": r["payload_json"],
                    "payload": json.loads(r["payload_json"]),
                    "timestamp_utc": r["timestamp_utc"],
                }
            )
        return out

    def save_underwriting_case(self, case: dict) -> None:
        sop_json = json.dumps(case["sop_checklist"], default=str)
        reasons_json = json.dumps(list(case.get("escalation_reasons") or []), default=str)
        updated = case.get("updated_at_utc") or _utc_now()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO underwriting_cases (
                        case_id, buyer_name, account_id, entity_type, annual_turnover_zar,
                        requested_limit_zar, approved_limit_zar, credit_terms_days, insured_pct,
                        sop_checklist_json, underwriter_notes, escalation_required,
                        escalation_reasons_json, status, reviewed_by, escalated_approved_by, updated_at_utc
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(case_id) DO UPDATE SET
                        buyer_name=excluded.buyer_name,
                        account_id=excluded.account_id,
                        entity_type=excluded.entity_type,
                        annual_turnover_zar=excluded.annual_turnover_zar,
                        requested_limit_zar=excluded.requested_limit_zar,
                        approved_limit_zar=excluded.approved_limit_zar,
                        credit_terms_days=excluded.credit_terms_days,
                        insured_pct=excluded.insured_pct,
                        sop_checklist_json=excluded.sop_checklist_json,
                        underwriter_notes=excluded.underwriter_notes,
                        escalation_required=excluded.escalation_required,
                        escalation_reasons_json=excluded.escalation_reasons_json,
                        status=excluded.status,
                        reviewed_by=excluded.reviewed_by,
                        escalated_approved_by=excluded.escalated_approved_by,
                        updated_at_utc=excluded.updated_at_utc
                    """,
                    (
                        case["case_id"],
                        case["buyer_name"],
                        case["account_id"],
                        case["entity_type"],
                        float(case["annual_turnover_zar"]),
                        float(case["requested_limit_zar"]),
                        float(case.get("approved_limit_zar") or 0.0),
                        int(case.get("credit_terms_days") or 30),
                        float(case.get("insured_pct") or 85.0),
                        sop_json,
                        str(case.get("underwriter_notes") or ""),
                        1 if case.get("escalation_required") else 0,
                        reasons_json,
                        case["status"],
                        str(case.get("reviewed_by") or ""),
                        str(case.get("escalated_approved_by") or ""),
                        updated,
                    ),
                )

    def _row_to_uw_case(self, r: sqlite3.Row) -> dict:
        return {
            "case_id": r["case_id"],
            "buyer_name": r["buyer_name"],
            "account_id": r["account_id"],
            "entity_type": r["entity_type"],
            "annual_turnover_zar": float(r["annual_turnover_zar"]),
            "requested_limit_zar": float(r["requested_limit_zar"]),
            "approved_limit_zar": float(r["approved_limit_zar"]),
            "credit_terms_days": int(r["credit_terms_days"]),
            "insured_pct": float(r["insured_pct"]),
            "sop_checklist": json.loads(r["sop_checklist_json"]),
            "underwriter_notes": r["underwriter_notes"],
            "escalation_required": bool(r["escalation_required"]),
            "escalation_reasons": json.loads(r["escalation_reasons_json"]),
            "status": r["status"],
            "reviewed_by": r["reviewed_by"],
            "escalated_approved_by": r["escalated_approved_by"],
            "updated_at_utc": r["updated_at_utc"],
        }

    def load_underwriting_cases(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM underwriting_cases ORDER BY case_id ASC"
            ).fetchall()
        return [self._row_to_uw_case(r) for r in rows]

    def get_underwriting_case(self, case_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM underwriting_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
        return self._row_to_uw_case(row) if row else None

    def save_trade_account(self, account: dict) -> None:
        payload = json.dumps(account, default=str)
        updated = account.get("updated_at_utc") or _utc_now()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO trade_credit_accounts (account_id, status, updated_at_utc, payload_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(account_id) DO UPDATE SET
                        status=excluded.status,
                        updated_at_utc=excluded.updated_at_utc,
                        payload_json=excluded.payload_json
                    """,
                    (
                        account["account_id"],
                        str(account.get("lifecycle_stage") or "ACTIVE"),
                        updated,
                        payload,
                    ),
                )

    def load_trade_accounts(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM trade_credit_accounts ORDER BY account_id ASC"
            ).fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

    # ------------------------------------ v1.4 thread-safe generic SQL helpers

    def execute_write(self, sql: str, params: tuple | list = ()) -> None:
        """Execute a parameterised INSERT/UPDATE/DELETE inside the shared RLock transaction."""
        with self._lock:
            with self._conn:
                self._conn.execute(sql, tuple(params))

    def query_all(self, sql: str, params: tuple | list = ()) -> list[dict]:
        """Execute a parameterised SELECT and return a list of plain dicts."""
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def query_one(self, sql: str, params: tuple | list = ()) -> dict | None:
        """Execute a parameterised SELECT and return the first row as a plain dict."""
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    def count_rows(self, table: str) -> int:
        """Return row count for a known v1.4 governance/ISO/SOX/connector table."""
        allowed = {
            "model_inventory", "external_panels", "popia_s71_contests",
            "iso_dsar_requests", "iso_capa_items", "iso_risk_register", "iso_bcms_drills",
            "sox_financial_events", "sox_accounting_periods", "sox_change_log",
            "sox_access_reviews", "sox_attestations", "governance_incidents",
            "connector_sync_logs",
        }
        if table not in allowed:
            raise ValueError(f"unsupported table {table!r}")
        with self._lock:
            row = self._conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
        return int(row["c"]) if row else 0

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

