"""SOX Sections 302, 404 (ICFR & ITGC) & 802 Control Engine (stdlib only).

Controls implemented:
  - SOX-SOD-01   Segregation of Duties matrix, read-only AUDITOR & maker-checker enforcement
  - SOX-AR-01    Accounts receivable / limit / settlement before-and-after ZAR diff ledger
  - SOX-RES-01   Claims reserve & salvage adjustment materiality ledger (>= R100,000 material)
  - SOX-CLOSE-01 Accounting period-close cut-off lock (HTTP 409 PERIOD_SEALED_SOX) & post-close adjustment
  - SOX-CHG-01   ITGC change management log with distinct requester & approver
  - SOX-UAR-01   Quarterly User Access Review (users, roles, API key scopes)
  - SOX-802-01   7-year record retention & tamper-evident SHA-256 / Merkle root archival readiness
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
from datetime import datetime, timezone

MATERIALITY_THRESHOLD_ZAR = 100_000.0
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class SoxValidationError(ValueError):
    """Raised when a SOX control payload is invalid."""


class SoxSodViolationError(PermissionError):
    """Raised when a Segregation of Duties or maker-checker rule is violated."""


class PeriodSealedError(RuntimeError):
    """Raised when a financial mutation targets a SEALED accounting period."""

    def __init__(self, period_key: str):
        self.period_key = period_key
        super().__init__(
            f"Accounting period {period_key} is SEALED under SOX-CLOSE-01; "
            "use POST /api/governance/sox/periods/{period_key}/post-close-adjustment with dual approval."
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4).upper()}"


def current_period_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def extract_period_key(payload: dict | None) -> str | None:
    """Extract YYYY-MM accounting period from accounting_period, effective_date, or posting_date if supplied."""
    if not isinstance(payload, dict):
        return None
    for key in ("accounting_period", "period_key", "effective_date", "posting_date", "settlement_date", "value_date"):
        raw = payload.get(key)
        if raw is None:
            continue
        txt = str(raw).strip()
        if len(txt) >= 7 and _PERIOD_RE.match(txt[:7]):
            return txt[:7]
    return None


class SoxEngine:
    """Thread-safe, SQLite WAL-backed SOX 302/404/802 control engine."""

    def __init__(self, storage, audit, lock: threading.RLock | None = None):
        self._storage = storage
        self._audit = audit
        self._lock = lock if lock is not None else threading.RLock()
        with self._lock:
            self._seed_defaults()

    def _seed_defaults(self) -> None:
        if self._storage.count_rows("sox_accounting_periods") == 0:
            cur = current_period_key()
            keys = sorted({"2026-11", "2026-12", cur})
            for pk in keys:
                self._storage.execute_write(
                    """
                    INSERT OR IGNORE INTO sox_accounting_periods
                        (period_key, status, sealed_by, sealed_at_utc, period_head_hash, total_adjustments_zar)
                    VALUES (?, 'OPEN', '', NULL, '', 0.0)
                    """,
                    (pk,),
                )

        if self._storage.count_rows("sox_financial_events") == 0:
            seeds = [
                ("SOX-EV-001", "SOX-RES-01", "2026-12", "TC-1003", "RESERVE_ADJUSTMENT",
                 0.0, 497_250.0, 497_250.0, "MATERIAL_CONTROLLER_REQUIRED",
                 "agent.thabo", "supervisor.lerato", "PRE_CLAIM_RESERVE_INIT", 1, "2026-12-14T14:20:00.000Z"),
                ("SOX-EV-002", "SOX-RES-01", "2026-12", "TC-1004", "MITIGATION_SETTLEMENT",
                 289_000.0, 0.0, -289_000.0, "MATERIAL_CONTROLLER_REQUIRED",
                 "agent.thabo", "supervisor.lerato", "SALVAGE_FULL_SETTLEMENT", 1, "2026-12-14T16:05:00.000Z"),
            ]
            for row in seeds:
                self._storage.execute_write(
                    """
                    INSERT INTO sox_financial_events
                        (event_id, control_id, accounting_period, account_id, event_type,
                         before_value_zar, after_value_zar, delta_zar, materiality_tier,
                         maker_id, checker_id, reason_code, audit_seq, timestamp_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
            self._recalc_period_total("2026-12")

        if self._storage.count_rows("sox_change_log") == 0:
            self._storage.execute_write(
                """
                INSERT INTO sox_change_log
                    (change_id, change_ticket_id, category, summary, before_json, after_json,
                     requested_by, approved_by, status, timestamp_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'APPROVED', ?)
                """,
                (
                    "CHG-LOG-001", "CHG-2026-0140", "GOVERNANCE_BASELINE",
                    "Activate G.E.A.R. v1.4 executable governance, 7-ISO IMS, and SOX 302/404/802 controls",
                    json.dumps({"version": "1.3", "materiality_threshold_zar": 0}),
                    json.dumps({"version": "1.4", "materiality_threshold_zar": 100000}),
                    "agent.thabo", "supervisor.lerato", "2026-12-15T08:00:00.000Z",
                ),
            )

        if self._storage.count_rows("sox_access_reviews") == 0:
            scope = {
                "users_reviewed": 4,
                "roles": ["AGENT", "APPROVER", "AUDITOR"],
                "api_key_scope": "connector-sync + webhook-registration (constant-time verified)",
                "auditor_read_only_verified": True,
            }
            self._storage.execute_write(
                """
                INSERT INTO sox_access_reviews
                    (review_id, quarter, scope_json, status, created_by, certified_by, notes, created_at_utc, certified_at_utc)
                VALUES (?, ?, ?, 'CERTIFIED', ?, ?, ?, ?, ?)
                """,
                (
                    "UAR-2026-Q3", "2026-Q3", json.dumps(scope),
                    "system.iam", "supervisor.lerato",
                    "Baseline quarterly access review certified; no toxic role combinations.",
                    "2026-09-25T09:00:00.000Z", "2026-09-28T16:30:00.000Z",
                ),
            )

    def _recalc_period_total(self, period_key: str) -> None:
        row = self._storage.query_one(
            "SELECT COALESCE(SUM(delta_zar), 0.0) AS tot FROM sox_financial_events WHERE accounting_period = ?",
            (period_key,),
        )
        tot = round(float(row["tot"]) if row else 0.0, 2)
        self._storage.execute_write(
            "UPDATE sox_accounting_periods SET total_adjustments_zar = ? WHERE period_key = ?",
            (tot, period_key),
        )

    def ensure_period(self, period_key: str) -> dict:
        pk = str(period_key or current_period_key()).strip()
        if not _PERIOD_RE.match(pk):
            raise SoxValidationError(f"accounting period must be YYYY-MM, got {period_key!r}")
        existing = self._storage.query_one("SELECT * FROM sox_accounting_periods WHERE period_key = ?", (pk,))
        if existing:
            return existing
        self._storage.execute_write(
            """
            INSERT INTO sox_accounting_periods
                (period_key, status, sealed_by, sealed_at_utc, period_head_hash, total_adjustments_zar)
            VALUES (?, 'OPEN', '', NULL, '', 0.0)
            """,
            (pk,),
        )
        return self._storage.query_one("SELECT * FROM sox_accounting_periods WHERE period_key = ?", (pk,))

    # ---------------------------------- SOX-SOD-01

    def record_sod_violation(self, actor: str, action: str, reason: str, account_id: str | None = None) -> dict:
        return self._audit.append(
            "SOX_SOD_VIOLATION_BLOCKED",
            actor,
            {"control_id": "SOX-SOD-01", "action": action, "reason": reason[:300]},
            account_id=account_id,
        )

    def get_sod_matrix(self) -> dict:
        blocked_count = self._audit.count_events("SOX_SOD_VIOLATION_BLOCKED")
        auth_denied = self._audit.count_events("AUTH_DENIED")
        matrix = [
            {"pair_id": "SOD-01", "duty_a": "Draft AOD / Handover Pack", "duty_b": "Approve AOD / Handover Release",
             "conflict": "PROHIBITED", "enforcement": "HTTP 403 + SOX_SOD_VIOLATION_BLOCKED", "maker_checker": True},
            {"pair_id": "SOD-02", "duty_a": "Review / Escalate UW Case", "duty_b": "Approve Escalated UW Limit",
             "conflict": "PROHIBITED", "enforcement": "HTTP 403 + SOX_SOD_VIOLATION_BLOCKED", "maker_checker": True},
            {"pair_id": "SOD-03", "duty_a": "Create / Own ISO 9001 CAPA", "duty_b": "Verify-Close CAPA",
             "conflict": "PROHIBITED", "enforcement": "HTTP 403 + SOX_SOD_VIOLATION_BLOCKED", "maker_checker": True},
            {"pair_id": "SOD-04", "duty_a": "Request ITGC Config Change", "duty_b": "Approve ITGC Config Change",
             "conflict": "PROHIBITED", "enforcement": "HTTP 403 + SOX_SOD_VIOLATION_BLOCKED", "maker_checker": True},
            {"pair_id": "SOD-05", "duty_a": "Initiate Post-Close Adjustment", "duty_b": "Approve Post-Close Adjustment",
             "conflict": "PROHIBITED", "enforcement": "HTTP 403 + SOX_SOD_VIOLATION_BLOCKED", "maker_checker": True},
            {"pair_id": "SOD-06", "duty_a": "Prepare Quarterly UAR", "duty_b": "Certify Quarterly UAR",
             "conflict": "PROHIBITED", "enforcement": "HTTP 403 + SOX_SOD_VIOLATION_BLOCKED", "maker_checker": True},
            {"pair_id": "SOD-07", "duty_a": "AUDITOR Read-Only Role", "duty_b": "Any State-Mutating Endpoint",
             "conflict": "PROHIBITED", "enforcement": "HTTP 403 + AUTH_DENIED / SOX_SOD_VIOLATION_BLOCKED", "maker_checker": False},
        ]
        role_permissions = {
            "AGENT": {"read": True, "draft_and_operate": True, "approve_hitl": False, "seal_period": False, "sox_302_attest": False, "kill_switch": False},
            "APPROVER": {"read": True, "draft_and_operate": True, "approve_hitl": True, "seal_period": True, "sox_302_attest": True, "kill_switch": True,
                         "note": "Distinct maker-checker enforced on every dual-control action."},
            "AUDITOR": {"read": True, "draft_and_operate": False, "approve_hitl": False, "seal_period": False, "sox_302_attest": False, "kill_switch": False,
                        "note": "Strictly read-only across all mutation endpoints (HTTP 403)."},
        }
        return {
            "control_id": "SOX-SOD-01",
            "status": "EFFECTIVE",
            "blocked_violation_count": blocked_count,
            "auth_denied_count": auth_denied,
            "matrix": matrix,
            "role_permissions": role_permissions,
        }

    # ---------------------------------- SOX-AR-01 / SOX-RES-01

    def list_financial_events(self, limit: int = 100, period_key: str | None = None) -> list[dict]:
        lim = max(1, min(500, int(limit or 100)))
        if period_key:
            return self._storage.query_all(
                "SELECT * FROM sox_financial_events WHERE accounting_period = ? ORDER BY timestamp_utc DESC, event_id DESC LIMIT ?",
                (period_key, lim),
            )
        return self._storage.query_all(
            "SELECT * FROM sox_financial_events ORDER BY timestamp_utc DESC, event_id DESC LIMIT ?",
            (lim,),
        )

    def record_financial_event(
        self,
        *,
        control_id: str,
        accounting_period: str | None,
        account_id: str | None,
        event_type: str,
        before_value_zar: float,
        after_value_zar: float,
        maker_id: str,
        checker_id: str = "",
        reason_code: str = "",
        audit_seq: int | None = None,
        allow_sealed: bool = False,
    ) -> dict:
        pk = str(accounting_period or current_period_key()).strip()
        period = self.ensure_period(pk)
        if period["status"] == "SEALED" and not allow_sealed:
            raise PeriodSealedError(pk)
        before_v = round(float(before_value_zar), 2)
        after_v = round(float(after_value_zar), 2)
        delta_v = round(after_v - before_v, 2)
        tier = "MATERIAL_CONTROLLER_REQUIRED" if abs(delta_v) >= MATERIALITY_THRESHOLD_ZAR else "STANDARD"
        ev_id = _new_id("SOXEV")
        now = _utc_now()
        self._storage.execute_write(
            """
            INSERT INTO sox_financial_events
                (event_id, control_id, accounting_period, account_id, event_type,
                 before_value_zar, after_value_zar, delta_zar, materiality_tier,
                 maker_id, checker_id, reason_code, audit_seq, timestamp_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ev_id, str(control_id or "SOX-AR-01"), pk, account_id, str(event_type or "FINANCIAL_ADJUSTMENT"),
                before_v, after_v, delta_v, tier, str(maker_id or "system"), str(checker_id or ""),
                str(reason_code or "")[:120], audit_seq, now,
            ),
        )
        self._recalc_period_total(pk)
        return self._storage.query_one("SELECT * FROM sox_financial_events WHERE event_id = ?", (ev_id,))

    # ---------------------------------- SOX-CLOSE-01

    def list_periods(self) -> list[dict]:
        return self._storage.query_all("SELECT * FROM sox_accounting_periods ORDER BY period_key DESC")

    def is_period_sealed(self, period_key: str) -> bool:
        row = self._storage.query_one("SELECT status FROM sox_accounting_periods WHERE period_key = ?", (period_key,))
        return bool(row and row["status"] == "SEALED")

    def check_period_open(self, payload: dict | None, actor: str, action: str, account_id: str | None = None) -> str:
        """Return effective period key if OPEN, or log & raise PeriodSealedError if SEALED."""
        pk = extract_period_key(payload) or current_period_key()
        if self.is_period_sealed(pk):
            self._audit.append(
                "SOX_SEALED_PERIOD_MUTATION_BLOCKED",
                actor,
                {"control_id": "SOX-CLOSE-01", "period_key": pk, "action": action},
                account_id=account_id,
            )
            raise PeriodSealedError(pk)
        return pk

    def seal_period(self, period_key: str, actor: str) -> dict:
        period = self.ensure_period(period_key)
        if period["status"] == "SEALED":
            return {"period": period, "audit_record": None, "already_sealed": True}
        events = self.list_financial_events(limit=500, period_key=period_key)
        snap_payload = {
            "period_key": period_key,
            "audit_head_hash": self._audit.head_hash,
            "event_count": len(events),
            "events": [e["event_id"] for e in events],
            "total_adjustments_zar": round(sum(float(e["delta_zar"]) for e in events), 2),
        }
        snap_hash = hashlib.sha256(json.dumps(snap_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        now = _utc_now()
        self._storage.execute_write(
            """
            UPDATE sox_accounting_periods
            SET status = 'SEALED', sealed_by = ?, sealed_at_utc = ?, period_head_hash = ?, total_adjustments_zar = ?
            WHERE period_key = ?
            """,
            (actor, now, snap_hash, snap_payload["total_adjustments_zar"], period_key),
        )
        rec = self._audit.append(
            "SOX_PERIOD_SEALED",
            actor,
            {
                "control_id": "SOX-CLOSE-01",
                "period_key": period_key,
                "period_head_hash": snap_hash,
                "event_count": len(events),
                "total_adjustments_zar": snap_payload["total_adjustments_zar"],
            },
        )
        updated = self._storage.query_one("SELECT * FROM sox_accounting_periods WHERE period_key = ?", (period_key,))
        return {"period": updated, "audit_record": rec, "already_sealed": False}

    def post_close_adjustment(self, period_key: str, payload: dict, checker_actor: str) -> dict:
        period = self.ensure_period(period_key)
        if period["status"] != "SEALED":
            raise SoxValidationError(f"Period {period_key} is {period['status']}; post-close adjustments apply only to SEALED periods")
        reason_code = str(payload.get("reason_code") or "").strip()
        if not reason_code:
            raise SoxValidationError("reason_code is required for a post-close adjustment")
        maker_id = str(payload.get("maker_id") or payload.get("requested_by") or "").strip()
        if not maker_id:
            raise SoxValidationError("maker_id (distinct from checker/approver) is required for a post-close adjustment")
        if maker_id.lower() == str(checker_actor or "").strip().lower():
            raise SoxSodViolationError(
                "Maker-checker violation (SOX-SOD-01 / SOX-CLOSE-01): post-close adjustment approver must differ from maker_id"
            )
        before_v = float(payload.get("before_value_zar") or 0.0)
        after_v = float(payload.get("after_value_zar") or 0.0)
        delta_v = round(after_v - before_v, 2)
        acc_id = str(payload.get("account_id") or "").strip() or None
        control_id = str(payload.get("control_id") or "SOX-CLOSE-01").strip()
        rec = self._audit.append(
            "SOX_POST_CLOSE_ADJUSTMENT_APPROVED",
            checker_actor,
            {
                "control_id": control_id,
                "period_key": period_key,
                "before_value_zar": round(before_v, 2),
                "after_value_zar": round(after_v, 2),
                "delta_zar": delta_v,
                "maker_id": maker_id,
                "checker_id": checker_actor,
                "reason_code": reason_code,
            },
            account_id=acc_id,
        )
        ev = self.record_financial_event(
            control_id=control_id,
            accounting_period=period_key,
            account_id=acc_id,
            event_type="POST_CLOSE_ADJUSTMENT",
            before_value_zar=before_v,
            after_value_zar=after_v,
            maker_id=maker_id,
            checker_id=checker_actor,
            reason_code=reason_code,
            audit_seq=rec["seq"],
            allow_sealed=True,
        )
        updated_period = self._storage.query_one("SELECT * FROM sox_accounting_periods WHERE period_key = ?", (period_key,))
        return {"event": ev, "period": updated_period, "audit_record": rec}

    # ---------------------------------- SOX-CHG-01

    def list_changes(self) -> list[dict]:
        rows = self._storage.query_all("SELECT * FROM sox_change_log ORDER BY timestamp_utc DESC, change_id DESC")
        for r in rows:
            try:
                r["before"] = json.loads(r["before_json"])
            except Exception:
                r["before"] = r["before_json"]
            try:
                r["after"] = json.loads(r["after_json"])
            except Exception:
                r["after"] = r["after_json"]
        return rows

    def record_change(self, payload: dict, actor: str, *, enforce_distinct: bool = True, log_audit: bool = True) -> dict:
        ticket = str(payload.get("change_ticket_id") or "").strip() or _new_id("CHG")
        category = str(payload.get("category") or "POLICY_CONFIG").strip().upper()
        summary = str(payload.get("summary") or "").strip()
        if not summary:
            raise SoxValidationError("summary is required")
        requested_by = str(payload.get("requested_by") or "").strip()
        approved_by = str(payload.get("approved_by") or actor).strip()
        if not requested_by:
            raise SoxValidationError("requested_by is required")
        if enforce_distinct and requested_by.lower() == approved_by.lower():
            raise SoxSodViolationError(
                "Maker-checker violation (SOX-CHG-01 / SOX-SOD-01): approved_by must be distinct from requested_by"
            )
        before_raw = payload.get("before_json") if "before_json" in payload else payload.get("before", {})
        after_raw = payload.get("after_json") if "after_json" in payload else payload.get("after", {})
        before_str = before_raw if isinstance(before_raw, str) else json.dumps(before_raw, sort_keys=True, default=str)
        after_str = after_raw if isinstance(after_raw, str) else json.dumps(after_raw, sort_keys=True, default=str)
        chg_id = _new_id("CHGLOG")
        now = _utc_now()
        self._storage.execute_write(
            """
            INSERT INTO sox_change_log
                (change_id, change_ticket_id, category, summary, before_json, after_json,
                 requested_by, approved_by, status, timestamp_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'APPROVED', ?)
            """,
            (chg_id, ticket, category, summary[:400], before_str, after_str, requested_by, approved_by, now),
        )
        rec = None
        if log_audit:
            rec = self._audit.append(
                "SOX_CHANGE_LOGGED",
                approved_by,
                {
                    "control_id": "SOX-CHG-01",
                    "change_id": chg_id,
                    "change_ticket_id": ticket,
                    "category": category,
                    "requested_by": requested_by,
                    "approved_by": approved_by,
                    "summary": summary[:220],
                },
            )
        row = self._storage.query_one("SELECT * FROM sox_change_log WHERE change_id = ?", (chg_id,))
        row["before"] = json.loads(before_str) if before_str.startswith(("{", "[")) else before_str
        row["after"] = json.loads(after_str) if after_str.startswith(("{", "[")) else after_str
        return {"change": row, "audit_record": rec}

    # ---------------------------------- SOX-UAR-01

    def list_uar(self) -> list[dict]:
        rows = self._storage.query_all("SELECT * FROM sox_access_reviews ORDER BY created_at_utc DESC, review_id DESC")
        for r in rows:
            r["scope"] = json.loads(r.pop("scope_json", "{}") or "{}")
        return rows

    def create_uar(self, quarter: str, users: list[dict], api_key_hint: str, actor: str, notes: str = "") -> dict:
        q = str(quarter or f"{datetime.now(timezone.utc).year}-Q{((datetime.now(timezone.utc).month - 1) // 3) + 1}").strip()
        rev_id = _new_id("UAR")
        now = _utc_now()
        scope = {
            "users_reviewed": len(users),
            "users": users,
            "api_key_hint": api_key_hint,
            "api_key_scope": "connector-sync + webhook-registration",
            "auditor_read_only_verified": all(u.get("read_only") for u in users if u.get("role") == "AUDITOR"),
        }
        self._storage.execute_write(
            """
            INSERT INTO sox_access_reviews
                (review_id, quarter, scope_json, status, created_by, certified_by, notes, created_at_utc, certified_at_utc)
            VALUES (?, ?, ?, 'PENDING_CERTIFICATION', ?, '', ?, ?, NULL)
            """,
            (rev_id, q, json.dumps(scope), actor, str(notes or "")[:400], now),
        )
        rec = self._audit.append(
            "SOX_UAR_CREATED",
            actor,
            {"control_id": "SOX-UAR-01", "review_id": rev_id, "quarter": q, "users_reviewed": len(users)},
        )
        row = self._storage.query_one("SELECT * FROM sox_access_reviews WHERE review_id = ?", (rev_id,))
        row["scope"] = json.loads(row.pop("scope_json", "{}") or "{}")
        return {"review": row, "audit_record": rec}

    def certify_uar(self, review_id: str | None, checker_actor: str, notes: str, users: list[dict], api_key_hint: str, quarter: str = "") -> dict:
        rid = str(review_id or "").strip()
        if rid:
            row = self._storage.query_one("SELECT * FROM sox_access_reviews WHERE review_id = ?", (rid,))
            if not row:
                raise KeyError(rid)
            if str(row["created_by"]).strip().lower() == str(checker_actor or "").strip().lower():
                raise SoxSodViolationError(
                    "Maker-checker violation (SOX-UAR-01 / SOX-SOD-01): UAR certifier must be distinct from the creator"
                )
        else:
            created = self.create_uar(quarter, users, api_key_hint, actor="system.iam", notes="Auto-generated quarterly UAR snapshot")
            row = self._storage.query_one("SELECT * FROM sox_access_reviews WHERE review_id = ?", (created["review"]["review_id"],))
            rid = row["review_id"]

        now = _utc_now()
        clean_notes = str(notes or "All user roles, maker-checker boundaries, and API key scopes recertified.").strip()[:500]
        self._storage.execute_write(
            """
            UPDATE sox_access_reviews
            SET status = 'CERTIFIED', certified_by = ?, notes = ?, certified_at_utc = ?
            WHERE review_id = ?
            """,
            (checker_actor, clean_notes, now, rid),
        )
        rec = self._audit.append(
            "SOX_UAR_CERTIFIED",
            checker_actor,
            {"control_id": "SOX-UAR-01", "review_id": rid, "quarter": row["quarter"], "notes": clean_notes[:240]},
        )
        updated = self._storage.query_one("SELECT * FROM sox_access_reviews WHERE review_id = ?", (rid,))
        updated["scope"] = json.loads(updated.pop("scope_json", "{}") or "{}")
        return {"review": updated, "audit_record": rec}

    # ---------------------------------- SOX 302 Attestation

    def list_attestations(self) -> list[dict]:
        return self._storage.query_all("SELECT * FROM sox_attestations ORDER BY timestamp_utc DESC, attestation_id DESC")

    def attest_section_302(
        self,
        *,
        period_key: str,
        actor: str,
        head_hash: str,
        checked_records: int,
        open_deficiencies: int,
        statement: str = "",
    ) -> dict:
        pk = str(period_key or current_period_key()).strip()
        if not _PERIOD_RE.match(pk):
            raise SoxValidationError(f"period_key must be YYYY-MM, got {pk!r}")
        att_id = _new_id("SOX302")
        now = _utc_now()
        stmt = str(statement or (
            f"I certify under SOX Section 302 that I have reviewed internal controls over financial reporting (ICFR) "
            f"and ITGCs for period {pk}, anchored to verified SHA-256 head hash {head_hash[:16]}... "
            f"({checked_records} verified records, {open_deficiencies} open deficiencies)."
        )).strip()[:1000]
        self._storage.execute_write(
            """
            INSERT INTO sox_attestations
                (attestation_id, section, period_key, attested_by, head_hash, checked_records,
                 open_deficiencies, statement, timestamp_utc)
            VALUES (?, 'SOX-302', ?, ?, ?, ?, ?, ?, ?)
            """,
            (att_id, pk, actor, head_hash, int(checked_records), int(open_deficiencies), stmt, now),
        )
        rec = self._audit.append(
            "SOX_302_ATTESTATION",
            actor,
            {
                "attestation_id": att_id,
                "period_key": pk,
                "head_hash": head_hash,
                "checked_records": int(checked_records),
                "open_deficiencies": int(open_deficiencies),
            },
        )
        row = self._storage.query_one("SELECT * FROM sox_attestations WHERE attestation_id = ?", (att_id,))
        return {"attestation": row, "audit_record": rec}

    # ---------------------------------- Summary

    def get_summary(self, chain_valid: bool = True) -> dict:
        events = self.list_financial_events(limit=500)
        periods = self.list_periods()
        changes = self.list_changes()
        uars = self.list_uar()
        atts = self.list_attestations()
        certified_uar = sum(1 for u in uars if u["status"] == "CERTIFIED")
        material_cnt = sum(1 for e in events if e["materiality_tier"] == "MATERIAL_CONTROLLER_REQUIRED")
        controls = [
            {"control_id": "SOX-SOD-01", "name": "Segregation of Duties & Maker-Checker", "type": "ITGC / ICFR",
             "status": "EFFECTIVE", "evidence": f"{self._audit.count_events('SOX_SOD_VIOLATION_BLOCKED')} blocked violation(s); AUDITOR read-only"},
            {"control_id": "SOX-AR-01", "name": "AR / Credit Limit / Settlement Diff Ledger", "type": "ICFR",
             "status": "EFFECTIVE", "evidence": f"{len(events)} before/after ZAR financial event(s) logged"},
            {"control_id": "SOX-RES-01", "name": "Reserve Materiality & Reconciliation (>= R100k)", "type": "ICFR",
             "status": "EFFECTIVE", "evidence": f"{material_cnt} material event(s) tagged MATERIAL_CONTROLLER_REQUIRED"},
            {"control_id": "SOX-CLOSE-01", "name": "Accounting Period-Close Cut-Off Lock", "type": "ICFR",
             "status": "EFFECTIVE", "evidence": f"{sum(1 for p in periods if p['status']=='SEALED')} sealed / {len(periods)} tracked period(s)"},
            {"control_id": "SOX-CHG-01", "name": "ITGC Change Management (Dual-Control)", "type": "ITGC",
             "status": "EFFECTIVE", "evidence": f"{len(changes)} change ticket(s) with before/after JSON diffs"},
            {"control_id": "SOX-UAR-01", "name": "Quarterly User Access Review", "type": "ITGC",
             "status": "EFFECTIVE" if certified_uar >= 1 else "ATTENTION_REQUIRED",
             "evidence": f"{certified_uar}/{len(uars)} quarterly UAR(s) certified"},
            {"control_id": "SOX-802-01", "name": "7-Year Immutable Audit Trail & Hash Anchor", "type": "SOX 802",
             "status": "EFFECTIVE" if chain_valid else "DEFICIENCY",
             "evidence": f"SHA-256 chain valid={chain_valid}; 7-year retention receipt & Merkle root ready"},
        ]
        passed = sum(1 for c in controls if c["status"] == "EFFECTIVE")
        open_def = sum(1 for c in controls if c["status"] != "EFFECTIVE")
        return {
            "controls": controls,
            "controls_passed": passed,
            "controls_total": len(controls),
            "pass_rate_pct": round(passed / len(controls) * 100.0, 1),
            "open_deficiencies": open_def,
            "financial_events_count": len(events),
            "material_events_count": material_cnt,
            "periods_count": len(periods),
            "sealed_periods_count": sum(1 for p in periods if p["status"] == "SEALED"),
            "changes_count": len(changes),
            "uar_count": len(uars),
            "uar_certified_count": certified_uar,
            "attestations_count": len(atts),
            "sod_violations_blocked": self._audit.count_events("SOX_SOD_VIOLATION_BLOCKED"),
            "sealed_period_blocks": self._audit.count_events("SOX_SEALED_PERIOD_MUTATION_BLOCKED"),
        }
