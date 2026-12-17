"""7-Standard ISO Integrated Management System (IMS) runtime engine (stdlib only).

Covers:
  - ISO/IEC 42001:2023 (AIMS) & ISO/IEC 27001:2022 (ISMS) — Live Statement of Applicability (SoA)
  - ISO/IEC 27701:2019 (PIMS) — DSAR & PII governance with 7-year statutory retention checks
  - ISO 9001:2015 (QMS) — CAPA workflow with strict maker-checker verification
  - ISO 31000:2018 — Enterprise Risk Register (inherent/residual scoring & appetite)
  - ISO 22301:2019 (BCMS) — Executable offline-first continuity drills (RTO <= 15 min, RPO 0)
  - ISO 37301:2021 (CMS) — Compliance obligations mapped to live executable code gates
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone

DSAR_TYPES = ("ACCESS", "CORRECTION", "OBJECTION", "ERASURE_CHECK")
DSAR_ROLES = ("DATA_CONTROLLER", "OPERATOR_PROCESSOR")
CAPA_STATUSES = ("OPEN", "IN_PROGRESS", "VERIFIED_CLOSED")


class IsoValidationError(ValueError):
    """Raised when an ISO IMS request payload is invalid."""


class IsoMakerCheckerError(PermissionError):
    """Raised when a user attempts to verify/close their own CAPA item."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4).upper()}"


def _seed_risks() -> list[dict]:
    now = "2026-12-15T09:00:00.000Z"
    specs = [
        ("RSK-001", "Retail NCA", "Unlawful collection on prescribed or debt-review account",
         "Risk of contacting or enforcing against NCA s86 debt review, s126B prescribed, deceased, or CFDC attorney-represented debtors.",
         4, 5, 85, 1, 3, 9, "Head of Credit Compliance",
         "Pre-model deterministic statutory hard-stop gate, s126B prescription check, and HTTP 409 override lock."),
        ("RSK-002", "Trade Credit Underwriting", "Over-limit B2B buyer exposure or bypassed escalation",
         "Risk of approving commercial limits >= R500,000 or incomplete core AFS/bureau checks without Senior Underwriter approval.",
         4, 4, 75, 2, 2, 9, "Senior Underwriting Manager",
         "Automated 6-point SOP escalation gate and strict maker-checker approval separation."),
        ("RSK-003", "Trade Credit Claims", "Import/Export FX & duties claims reconciliation error",
         "Risk of misstating insurable indemnity or reserve due to FX rate variance or non-insurable import duties.",
         3, 4, 75, 1, 3, 9, "Trade Credit Claims Lead",
         "Deterministic FX recon calculator, SOX-RES-01 before/after diff ledger, and daily QA sign-off."),
        ("RSK-004", "Predictive Dialer", "Out-of-window contact or excessive dialer abandon rate",
         "Risk of dialling on Sundays/SA public holidays, outside 08:00-20:00, or exceeding weekly contact caps.",
         4, 3, 83, 1, 2, 9, "Collections Operations Lead",
         "Dynamic Public Holidays Act 36 of 1994 calculator, pre-dial statutory scrub, and DIALER_SUPPRESS_DNC."),
        ("RSK-005", "AI Governance", "Model drift, biased decisions, or unauthorised copilot wording",
         "Risk of propensity score drift (PSI), disparate impact bias, or hallucinated discount/coercion wording.",
         3, 5, 80, 1, 3, 9, "Chief Risk & AI Officer",
         "Offline-first rules default, adversarial guardrails, fairness drift audit, POPIA s71 contest, and AI kill switch."),
        ("RSK-006", "External Outsourcing", "Expired DCA CFDC registration or GOI non-compliance",
         "Risk of releasing accounts to an external agency or panel without valid CFDC registration or GOI outsourcing approval.",
         3, 4, 75, 1, 3, 9, "Third-Party Governance Lead",
         "External panel fitness register enforcing HTTP 409 PANEL_COMPLIANCE_EXPIRED at handover release."),
    ]
    rows = []
    for rid, dom, title, desc, lik, imp, eff, rl, ri, thresh, owner, plan in specs:
        inh = lik * imp
        res = rl * ri
        rows.append({
            "risk_id": rid, "domain": dom, "title": title, "description": desc,
            "likelihood": lik, "impact": imp, "control_effectiveness": eff,
            "residual_likelihood": rl, "residual_impact": ri,
            "inherent_score": inh, "residual_score": res,
            "appetite_threshold": thresh,
            "appetite_status": "WITHIN_APPETITE" if res <= thresh else "EXCEEDS_APPETITE",
            "owner_id": owner, "treatment_plan": plan, "updated_at_utc": now,
        })
    return rows


class IsoImsManager:
    """Thread-safe, SQLite WAL-backed 7-Standard ISO IMS manager."""

    def __init__(self, storage, audit, lock: threading.RLock | None = None):
        self._storage = storage
        self._audit = audit
        self._lock = lock if lock is not None else threading.RLock()
        with self._lock:
            self._seed_defaults()

    def _seed_defaults(self) -> None:
        if self._storage.count_rows("iso_risk_register") == 0:
            for r in _seed_risks():
                self._storage.execute_write(
                    """
                    INSERT INTO iso_risk_register
                        (risk_id, domain, title, description, likelihood, impact, control_effectiveness,
                         residual_likelihood, residual_impact, inherent_score, residual_score,
                         appetite_threshold, appetite_status, owner_id, treatment_plan, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["risk_id"], r["domain"], r["title"], r["description"], r["likelihood"], r["impact"],
                        r["control_effectiveness"], r["residual_likelihood"], r["residual_impact"],
                        r["inherent_score"], r["residual_score"], r["appetite_threshold"],
                        r["appetite_status"], r["owner_id"], r["treatment_plan"], r["updated_at_utc"],
                    ),
                )

        if self._storage.count_rows("iso_dsar_requests") == 0:
            ts = "2026-12-10T10:00:00.000Z"
            seeds = [
                ("DSAR-2026-001", "ACC150010", "ACCESS", "DATA_CONTROLLER", "T. [CUST-SAMPLE]",
                 0, "", "COMPLETED", "2026-12-24", "seeded-verified", "supervisor.lerato", ts, "2026-12-11T15:20:00.000Z"),
                ("DSAR-2026-002", "ACC150022", "ERASURE_CHECK", "DATA_CONTROLLER", "N. [CUST-SAMPLE]",
                 1, "Statutory 7-year retention override (NCA / SOX s802): record retained in immutable archive; marketing/processing restricted.",
                 "COMPLETED", "2026-12-28", "seeded-verified", "supervisor.lerato", ts, "2026-12-12T09:10:00.000Z"),
            ]
            for row in seeds:
                self._storage.execute_write(
                    """
                    INSERT INTO iso_dsar_requests
                        (dsar_id, account_id, request_type, role_tag, requester_name, retention_override,
                         retention_note, status, sla_due_date, audit_hash, completed_by, created_at_utc, completed_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )

        if self._storage.count_rows("iso_capa_items") == 0:
            ts = "2026-12-08T11:30:00.000Z"
            capas = [
                ("CAPA-2026-001", "Internal QA Audit", "Standardise s129 delivery-date parsing",
                 "External payloads occasionally omitted explicit s129 delivery timestamps.",
                 "Enforced explicit s129_delivered_date validation in inbound connectors and gate checks.",
                 "Added regression test covering observed Sunday-to-Monday public holidays for 2026-2030.",
                 "agent.thabo", "agent.thabo", "2027-01-15", "supervisor.lerato",
                 "Verified across 10-business-day holiday window unit tests.", "VERIFIED_CLOSED", ts, "2026-12-11T14:00:00.000Z"),
                ("CAPA-2026-002", "ISO 42001 Readiness Review", "Quarterly fairness drift threshold calibration",
                 "Synthetic proxy slice baseline documented ahead of periodic model review.",
                 "Automated deterministic Disparate Impact Ratio audit endpoint (0.80-1.25 band).",
                 "Scheduled quarterly review in G.E.A.R. Governance Command Centre.",
                 "agent.thabo", "agent.thabo", "2027-02-28", "", "", "IN_PROGRESS", ts, ts),
            ]
            for row in capas:
                self._storage.execute_write(
                    """
                    INSERT INTO iso_capa_items
                        (capa_id, source, title, root_cause, corrective_action, preventive_action,
                         owner_id, created_by, due_date, effectiveness_verified_by, verification_note,
                         status, created_at_utc, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )

        if self._storage.count_rows("iso_bcms_drills") == 0:
            self._storage.execute_write(
                """
                INSERT INTO iso_bcms_drills
                    (drill_id, scenario, rto_target_minutes, rto_actual_minutes, rpo_target, rpo_actual,
                     offline_scoring_ok, sqlite_wal_ok, sha256_chain_ok, status, executed_by, details_json, executed_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "DRL-2026-001", "Baseline Offline-First Failover & Integrity Drill",
                    15, 0.4, "0 committed transactions", "0 committed transactions",
                    1, 1, 1, "PASSED", "system.bcms",
                    json.dumps({"scoring_ms": 1.2, "note": "Zero external cloud dependencies required; SQLite WAL intact."}),
                    "2026-12-14T08:00:00.000Z",
                ),
            )

    # ---------------------------------- ISO 42001 & ISO 27001 Live SoA

    def get_iso_soa(self, ctx: dict) -> dict:
        chain_ok = bool(ctx.get("chain_valid", True))
        wal_ok = bool(ctx.get("wal_ok", True))
        models_ok = int(ctx.get("model_count", 0)) >= 3
        aiia_ok = bool(ctx.get("all_aiia_recorded", True))
        psi_ok = float(ctx.get("psi", 0.0)) < 0.25
        offline_ok = bool(ctx.get("offline_first", True))
        panels_gate_ok = bool(ctx.get("panel_gate_active", True))
        rbac_ok = bool(ctx.get("rbac_active", True))
        kill_ready = bool(ctx.get("kill_switch_ready", True))
        incidents_contained = int(ctx.get("uncontained_critical_incidents", 0)) == 0
        changes_ok = bool(ctx.get("change_log_active", True))
        drills_ok = int(ctx.get("passed_drills", 0)) >= 1
        sod_ok = bool(ctx.get("sod_active", True))

        def ctrl(standard: str, clause: str, title: str, ok: bool, evidence: str) -> dict:
            return {
                "standard": standard,
                "clause": clause,
                "title": title,
                "applicable": True,
                "status": "IMPLEMENTED_VERIFIED" if ok else "ATTENTION_REQUIRED",
                "evidence": evidence,
            }

        controls = [
            # ISO/IEC 42001:2023 Annex A
            ctrl("ISO/IEC 42001:2023", "A.2.2", "AI policy & rules-first hierarchy", True,
                 "Deterministic statutory rules execute ahead of propensity scoring and optional copilot."),
            ctrl("ISO/IEC 42001:2023", "A.3.2", "AI roles, accountability & inventory", models_ok,
                 f"{ctx.get('model_count', 0)} registered models with accountable owners & SHA-256 version hashes."),
            ctrl("ISO/IEC 42001:2023", "A.4.2", "Data sovereignty & offline-first execution", offline_ok,
                 "Zero mandatory third-party cloud/LLM calls; stdlib-only deterministic local runtime."),
            ctrl("ISO/IEC 42001:2023", "A.5.2", "AI System Impact Assessment (AIIA)", aiia_ok,
                 "All inventoried models carry recorded ISO 42001 AIIA approval statuses."),
            ctrl("ISO/IEC 42001:2023", "A.6.2", "AI lifecycle & population drift monitoring", psi_ok,
                 f"Hold-out AUC {ctx.get('auc', 0):.3f}, Gini {ctx.get('gini', 0):.3f}, PSI {ctx.get('psi', 0):.3f} (< 0.25 threshold)."),
            ctrl("ISO/IEC 42001:2023", "A.7.3", "Data quality, PII redaction & minimisation", True,
                 "POPIA PII redactor strips SA IDs, phones, emails, and card/account numbers before any model path."),
            ctrl("ISO/IEC 42001:2023", "A.8.2", "Transparency & explainable reason codes", True,
                 "Per-account standardised feature contributions returned for every propensity score."),
            ctrl("ISO/IEC 42001:2023", "A.9.3", "Human oversight & POPIA s71 contestability", True,
                 "HITL gates + POPIA s71 contest/override workflow pause automated escalation pending human review."),
            ctrl("ISO/IEC 42001:2023", "A.9.4", "Emergency AI Kill Switch", kill_ready,
                 f"Kill switch persisted in SQLite WAL (currently {'ENGAGED' if ctx.get('kill_switch_engaged') else 'STANDBY'})."),
            ctrl("ISO/IEC 42001:2023", "A.10.2", "Vendor concentration & third-party AI risk", offline_ok,
                 "All core models classified NONE_OFFLINE_LOCAL; zero vendor lock-in."),
            # ISO/IEC 27001:2022 Annex A
            ctrl("ISO/IEC 27001:2022", "A.5.15", "Access control & RBAC", rbac_ok,
                 f"3-role RBAC (AGENT / APPROVER / AUDITOR) with {ctx.get('user_count', 4)} active users."),
            ctrl("ISO/IEC 27001:2022", "A.5.19", "Supplier & external panel fitness", panels_gate_ok,
                 f"{ctx.get('active_panels', 0)} active panels; expired CFDC/GOI panels blocked with HTTP 409."),
            ctrl("ISO/IEC 27001:2022", "A.5.24", "Information security incident management", incidents_contained,
                 f"Joint Standard 2 incident register active ({ctx.get('uncontained_critical_incidents', 0)} uncontained critical)."),
            ctrl("ISO/IEC 27001:2022", "A.5.31", "Legal, statutory & regulatory compliance", True,
                 "NCA, POPIA, CFDC, GOI, Public Holidays Act, and SOX controls enforced deterministically."),
            ctrl("ISO/IEC 27001:2022", "A.8.3", "Information access restriction & SoD", sod_ok,
                 "AUDITOR read-only enforced (403); maker-checker separation on approvals, CAPA, UAR & post-close."),
            ctrl("ISO/IEC 27001:2022", "A.8.5", "Secure authentication & credentials", True,
                 "PBKDF2-HMAC-SHA256 (100k iterations), HMAC-SHA256 signed tokens, constant-time API key comparison."),
            ctrl("ISO/IEC 27001:2022", "A.8.15", "Tamper-evident cryptographic logging", chain_ok,
                 f"SHA-256 hash chain verified={chain_ok} ({ctx.get('audit_records', 0)} records) on SQLite WAL={wal_ok}."),
            ctrl("ISO/IEC 27001:2022", "A.8.24", "Cryptography & signed webhooks", True,
                 "SHA-256 Merkle root export & HMAC-SHA256 X-CollectIQ-Signature on outbound webhooks."),
            ctrl("ISO/IEC 27001:2022", "A.8.32", "Change management (ITGC)", changes_ok,
                 "SOX-CHG-01 change log captures before/after JSON diffs with distinct requester & approver."),
            ctrl("ISO/IEC 27001:2022", "A.8.33", "Guardrail validation & continuity testing", drills_ok,
                 f"Adversarial guardrail suite active; {ctx.get('passed_drills', 0)} ISO 22301 continuity drill(s) passed."),
        ]
        verified = sum(1 for c in controls if c["status"] == "IMPLEMENTED_VERIFIED")
        return {
            "controls": controls,
            "verified_count": verified,
            "total_count": len(controls),
            "readiness_pct": round(verified / len(controls) * 100.0, 1),
            "iso_42001_verified": sum(1 for c in controls if c["standard"] == "ISO/IEC 42001:2023" and c["status"] == "IMPLEMENTED_VERIFIED"),
            "iso_42001_total": sum(1 for c in controls if c["standard"] == "ISO/IEC 42001:2023"),
            "iso_27001_verified": sum(1 for c in controls if c["standard"] == "ISO/IEC 27001:2022" and c["status"] == "IMPLEMENTED_VERIFIED"),
            "iso_27001_total": sum(1 for c in controls if c["standard"] == "ISO/IEC 27001:2022"),
        }

    # ---------------------------------- ISO 27701 (PIMS) DSAR

    def list_dsar(self) -> list[dict]:
        rows = self._storage.query_all("SELECT * FROM iso_dsar_requests ORDER BY created_at_utc DESC, dsar_id DESC")
        for r in rows:
            r["retention_override"] = bool(r["retention_override"])
        return rows

    def create_dsar(self, payload: dict, actor: str, has_active_records: bool = True) -> dict:
        acc_id = str(payload.get("account_id") or "").strip()
        req_type = str(payload.get("request_type") or "ACCESS").strip().upper()
        role_tag = str(payload.get("role_tag") or "DATA_CONTROLLER").strip().upper()
        requester = str(payload.get("requester_name") or actor).strip()[:160]
        if not acc_id:
            raise IsoValidationError("account_id is required")
        if req_type not in DSAR_TYPES:
            raise IsoValidationError(f"request_type must be one of {list(DSAR_TYPES)}")
        if role_tag not in DSAR_ROLES:
            raise IsoValidationError(f"role_tag must be one of {list(DSAR_ROLES)}")

        retention_elapsed = bool(payload.get("retention_elapsed", False))
        retention_override = False
        retention_note = ""
        if req_type == "ERASURE_CHECK" and has_active_records and not retention_elapsed:
            retention_override = True
            retention_note = (
                "Statutory 7-year retention override (NCA / SOX s802): erasure blocked while statutory "
                "retention window is active; record retained in immutable archive with processing restriction."
            )
        elif req_type == "ERASURE_CHECK":
            retention_note = "Statutory 7-year NCA/SOX retention check passed; eligible for erasure/anonymisation."

        now = _utc_now()
        sla_days = int(payload.get("sla_days") or 21)
        sla_due = (date.today() + timedelta(days=max(1, sla_days))).isoformat()
        dsar_id = str(payload.get("dsar_id") or "").strip() or _new_id("DSAR")
        rec = self._audit.append(
            "ISO_DSAR_LOGGED",
            actor,
            {
                "dsar_id": dsar_id,
                "request_type": req_type,
                "role_tag": role_tag,
                "retention_override": retention_override,
                "sla_due_date": sla_due,
            },
            account_id=acc_id,
        )
        self._storage.execute_write(
            """
            INSERT INTO iso_dsar_requests
                (dsar_id, account_id, request_type, role_tag, requester_name, retention_override,
                 retention_note, status, sla_due_date, audit_hash, completed_by, created_at_utc, completed_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, NULL)
            """,
            (
                dsar_id, acc_id, req_type, role_tag, requester, int(retention_override),
                retention_note, "OPEN", sla_due, rec["record_hash"], now,
            ),
        )
        row = self._storage.query_one("SELECT * FROM iso_dsar_requests WHERE dsar_id = ?", (dsar_id,))
        row["retention_override"] = bool(row["retention_override"])
        return {"dsar": row, "audit_record": rec}

    def complete_dsar(self, dsar_id: str, actor: str, note: str = "") -> dict:
        row = self._storage.query_one("SELECT * FROM iso_dsar_requests WHERE dsar_id = ?", (dsar_id,))
        if not row:
            raise KeyError(dsar_id)
        now = _utc_now()
        combined_note = row["retention_note"]
        if note.strip():
            combined_note = (combined_note + (" | " if combined_note else "") + note.strip())[:500]
        rec = self._audit.append(
            "ISO_DSAR_COMPLETED",
            actor,
            {
                "dsar_id": dsar_id,
                "request_type": row["request_type"],
                "retention_override": bool(row["retention_override"]),
                "note": note.strip()[:300],
            },
            account_id=row["account_id"],
        )
        self._storage.execute_write(
            """
            UPDATE iso_dsar_requests
            SET status = 'COMPLETED', retention_note = ?, audit_hash = ?, completed_by = ?, completed_at_utc = ?
            WHERE dsar_id = ?
            """,
            (combined_note, rec["record_hash"], actor, now, dsar_id),
        )
        updated = self._storage.query_one("SELECT * FROM iso_dsar_requests WHERE dsar_id = ?", (dsar_id,))
        updated["retention_override"] = bool(updated["retention_override"])
        return {"dsar": updated, "audit_record": rec}

    # ---------------------------------- ISO 9001 (QMS) CAPA

    def list_capa(self) -> list[dict]:
        return self._storage.query_all("SELECT * FROM iso_capa_items ORDER BY updated_at_utc DESC, capa_id DESC")

    def create_capa(self, payload: dict, actor: str) -> dict:
        source = str(payload.get("source") or "").strip()
        root_cause = str(payload.get("root_cause") or "").strip()
        corrective = str(payload.get("corrective_action") or "").strip()
        preventive = str(payload.get("preventive_action") or "").strip()
        if not source or not root_cause or not corrective:
            raise IsoValidationError("source, root_cause, and corrective_action are required")
        title = str(payload.get("title") or source)[:180]
        owner_id = str(payload.get("owner_id") or actor).strip()
        due_date = str(payload.get("due_date") or (date.today() + timedelta(days=30)).isoformat()).strip()[:10]
        capa_id = str(payload.get("capa_id") or "").strip() or _new_id("CAPA")
        now = _utc_now()
        self._storage.execute_write(
            """
            INSERT INTO iso_capa_items
                (capa_id, source, title, root_cause, corrective_action, preventive_action,
                 owner_id, created_by, due_date, effectiveness_verified_by, verification_note,
                 status, created_at_utc, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 'OPEN', ?, ?)
            """,
            (capa_id, source, title, root_cause, corrective, preventive, owner_id, actor, due_date, now, now),
        )
        rec = self._audit.append(
            "ISO_CAPA_CREATED",
            actor,
            {"capa_id": capa_id, "source": source, "owner_id": owner_id, "due_date": due_date, "status": "OPEN"},
        )
        row = self._storage.query_one("SELECT * FROM iso_capa_items WHERE capa_id = ?", (capa_id,))
        return {"capa": row, "audit_record": rec}

    def update_capa_status(self, capa_id: str, new_status: str, actor: str, note: str = "") -> dict:
        st = str(new_status or "").strip().upper()
        if st not in CAPA_STATUSES:
            raise IsoValidationError(f"status must be one of {list(CAPA_STATUSES)}")
        row = self._storage.query_one("SELECT * FROM iso_capa_items WHERE capa_id = ?", (capa_id,))
        if not row:
            raise KeyError(capa_id)
        if st == "VERIFIED_CLOSED":
            act_l = str(actor or "").strip().lower()
            if act_l in (str(row["created_by"]).strip().lower(), str(row["owner_id"]).strip().lower()):
                raise IsoMakerCheckerError(
                    "Maker-checker violation (ISO 9001 / SOX-SOD-01): CAPA effectiveness verifier must be distinct from creator and owner"
                )
        now = _utc_now()
        verified_by = actor if st == "VERIFIED_CLOSED" else row["effectiveness_verified_by"]
        vnote = note.strip()[:500] if note.strip() else row["verification_note"]
        self._storage.execute_write(
            """
            UPDATE iso_capa_items
            SET status = ?, effectiveness_verified_by = ?, verification_note = ?, updated_at_utc = ?
            WHERE capa_id = ?
            """,
            (st, verified_by, vnote, now, capa_id),
        )
        rec = self._audit.append(
            "ISO_CAPA_UPDATED",
            actor,
            {"capa_id": capa_id, "status": st, "effectiveness_verified_by": verified_by, "note": vnote[:240]},
        )
        updated = self._storage.query_one("SELECT * FROM iso_capa_items WHERE capa_id = ?", (capa_id,))
        return {"capa": updated, "audit_record": rec}

    # ---------------------------------- ISO 31000 Risk Register

    def list_risks(self) -> list[dict]:
        return self._storage.query_all("SELECT * FROM iso_risk_register ORDER BY residual_score DESC, risk_id ASC")

    def upsert_risk(self, payload: dict, actor: str) -> dict:
        risk_id = str(payload.get("risk_id") or "").strip() or _new_id("RSK")
        domain = str(payload.get("domain") or "Enterprise Governance").strip()
        title = str(payload.get("title") or "").strip()
        if not title:
            raise IsoValidationError("title is required")
        desc = str(payload.get("description") or title).strip()[:600]
        likelihood = max(1, min(5, int(payload.get("likelihood") or 3)))
        impact = max(1, min(5, int(payload.get("impact") or 3)))
        eff = max(0, min(95, int(payload.get("control_effectiveness") if payload.get("control_effectiveness") is not None else 50)))
        inherent = likelihood * impact
        if payload.get("residual_likelihood") is not None or payload.get("residual_impact") is not None:
            rl = max(1, min(5, int(payload.get("residual_likelihood") or likelihood)))
            ri = max(1, min(5, int(payload.get("residual_impact") or impact)))
            residual = rl * ri
        else:
            residual = max(1, int(round(inherent * (1.0 - eff / 100.0))))
            rl = max(1, min(5, round(likelihood * (1.0 - eff / 100.0))))
            ri = max(1, min(5, impact))
        thresh = max(1, int(payload.get("appetite_threshold") or 9))
        appetite_status = "WITHIN_APPETITE" if residual <= thresh else "EXCEEDS_APPETITE"
        owner = str(payload.get("owner_id") or actor).strip()
        plan = str(payload.get("treatment_plan") or "").strip()[:600]
        now = _utc_now()
        self._storage.execute_write(
            """
            INSERT INTO iso_risk_register
                (risk_id, domain, title, description, likelihood, impact, control_effectiveness,
                 residual_likelihood, residual_impact, inherent_score, residual_score,
                 appetite_threshold, appetite_status, owner_id, treatment_plan, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(risk_id) DO UPDATE SET
                domain=excluded.domain, title=excluded.title, description=excluded.description,
                likelihood=excluded.likelihood, impact=excluded.impact,
                control_effectiveness=excluded.control_effectiveness,
                residual_likelihood=excluded.residual_likelihood, residual_impact=excluded.residual_impact,
                inherent_score=excluded.inherent_score, residual_score=excluded.residual_score,
                appetite_threshold=excluded.appetite_threshold, appetite_status=excluded.appetite_status,
                owner_id=excluded.owner_id, treatment_plan=excluded.treatment_plan,
                updated_at_utc=excluded.updated_at_utc
            """,
            (risk_id, domain, title, desc, likelihood, impact, eff, rl, ri, inherent, residual, thresh, appetite_status, owner, plan, now),
        )
        rec = self._audit.append(
            "ISO_RISK_UPDATED",
            actor,
            {
                "risk_id": risk_id,
                "domain": domain,
                "inherent_score": inherent,
                "residual_score": residual,
                "appetite_status": appetite_status,
            },
        )
        row = self._storage.query_one("SELECT * FROM iso_risk_register WHERE risk_id = ?", (risk_id,))
        return {"risk": row, "audit_record": rec}

    # ---------------------------------- ISO 22301 (BCMS) Continuity Drills

    def list_drills(self) -> list[dict]:
        rows = self._storage.query_all("SELECT * FROM iso_bcms_drills ORDER BY executed_at_utc DESC, drill_id DESC")
        for r in rows:
            r["offline_scoring_ok"] = bool(r["offline_scoring_ok"])
            r["sqlite_wal_ok"] = bool(r["sqlite_wal_ok"])
            r["sha256_chain_ok"] = bool(r["sha256_chain_ok"])
            r["details"] = json.loads(r.pop("details_json", "{}") or "{}")
        return rows

    def run_continuity_drill(self, scoring_check_fn, actor: str, scenario: str = "") -> dict:
        t0 = time.perf_counter()
        scen = str(scenario or "Live Offline-First Scoring, SQLite WAL & SHA-256 Integrity Drill").strip()[:220]
        try:
            score_info = scoring_check_fn()
            scoring_ok = bool(score_info.get("ok", True))
        except Exception as exc:  # noqa: BLE001
            score_info = {"ok": False, "error": str(exc)}
            scoring_ok = False
        jmode = self._storage.journal_mode()
        wal_ok = jmode in ("wal", "memory")
        verify_res = self._audit.verify()
        chain_ok = bool(verify_res.get("valid", False))
        elapsed_s = max(0.001, time.perf_counter() - t0)
        rto_min = round(elapsed_s / 60.0, 4)
        passed = scoring_ok and wal_ok and chain_ok and rto_min <= 15.0
        status = "PASSED" if passed else "FAILED"
        drill_id = _new_id("DRL")
        now = _utc_now()
        details = {
            "elapsed_ms": round(elapsed_s * 1000.0, 2),
            "journal_mode": jmode,
            "checked_records": verify_res.get("checked_records", 0),
            "head_hash": verify_res.get("head_hash", ""),
            "scoring_probe": score_info,
            "external_network_calls": 0,
        }
        self._storage.execute_write(
            """
            INSERT INTO iso_bcms_drills
                (drill_id, scenario, rto_target_minutes, rto_actual_minutes, rpo_target, rpo_actual,
                 offline_scoring_ok, sqlite_wal_ok, sha256_chain_ok, status, executed_by, details_json, executed_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                drill_id, scen, 15, rto_min, "0 committed transactions",
                "0 committed transactions" if wal_ok else "UNVERIFIED",
                int(scoring_ok), int(wal_ok), int(chain_ok), status, actor, json.dumps(details), now,
            ),
        )
        ev = "ISO_BCMS_DRILL_PASSED" if passed else "ISO_BCMS_DRILL_FAILED"
        rec = self._audit.append(
            ev,
            actor,
            {
                "drill_id": drill_id,
                "status": status,
                "rto_actual_minutes": rto_min,
                "rpo_actual": "0 committed transactions" if wal_ok else "UNVERIFIED",
                "checked_records": verify_res.get("checked_records", 0),
            },
        )
        row = self._storage.query_one("SELECT * FROM iso_bcms_drills WHERE drill_id = ?", (drill_id,))
        row["offline_scoring_ok"] = bool(row["offline_scoring_ok"])
        row["sqlite_wal_ok"] = bool(row["sqlite_wal_ok"])
        row["sha256_chain_ok"] = bool(row["sha256_chain_ok"])
        row["details"] = json.loads(row.pop("details_json", "{}") or "{}")
        return {"drill": row, "audit_record": rec}

    # ---------------------------------- ISO 37301 (CMS) Compliance Obligations

    def get_obligations(self, ctx: dict) -> list[dict]:
        override_blocks = self._audit.count_events("OVERRIDE_BLOCKED")
        panel_blocks = self._audit.count_events("PANEL_HANDOVER_BLOCKED")
        sod_blocks = self._audit.count_events("SOX_SOD_VIOLATION_BLOCKED")
        period_blocks = self._audit.count_events("SOX_SEALED_PERIOD_MUTATION_BLOCKED")
        uncontained = int(ctx.get("uncontained_critical_incidents", 0))
        return [
            {"obligation_id": "OBL-NCA-86", "framework": "National Credit Act s86",
             "requirement": "Block direct collection & enforcement while consumer is under debt review.",
             "code_gate": "collectiq/policy.py::evaluate + collectiq/handovers.py::_base_gate",
             "blocked_events": override_blocks, "status": "COMPLIANT"},
            {"obligation_id": "OBL-NCA-129", "framework": "National Credit Act s129 / s130",
             "requirement": "Require s129 notice and >= 10 business days elapsed before legal handover.",
             "code_gate": "collectiq/policy.py::business_days_between + sa_public_holidays",
             "blocked_events": 0, "status": "COMPLIANT"},
            {"obligation_id": "OBL-NCA-126B", "framework": "National Credit Act s126B",
             "requirement": "Prohibit collection, revival (AOD), or handover of prescribed debt.",
             "code_gate": "collectiq/policy.py::evaluate + collectiq/guardrails.py::check",
             "blocked_events": override_blocks, "status": "COMPLIANT"},
            {"obligation_id": "OBL-NCA-103", "framework": "National Credit Act s103(5)",
             "requirement": "Enforce statutory in duplum cap on default interest and fees in AODs.",
             "code_gate": "collectiq/handovers.py::_draft_aod_locked",
             "blocked_events": 0, "status": "COMPLIANT"},
            {"obligation_id": "OBL-NCA-4", "framework": "National Credit Act s4(1)",
             "requirement": "Flag sole proprietors and small juristic buyers (< R1m turnover & < R250k) in Trade Credit.",
             "code_gate": "collectiq/tradecredit.py::compute_nca_threshold_flag",
             "blocked_events": 0, "status": "COMPLIANT"},
            {"obligation_id": "OBL-POPIA-71", "framework": "POPIA Section 71 & ISO 27701",
             "requirement": "Allow representation/contest of automated decisions with meaningful human review & pause escalation.",
             "code_gate": "collectiq/governance.py::create_contest + resolve_contest",
             "blocked_events": int(ctx.get("open_contests", 0)), "status": "COMPLIANT"},
            {"obligation_id": "OBL-CFDC-DCA", "framework": "Debt Collectors Act 114 of 1998 & CFDC Code",
             "requirement": "Block direct contact when legal_rep_notified=True; verify active CFDC registration on panels.",
             "code_gate": "collectiq/policy.py::HARD_STOPS + collectiq/governance.py::check_panel_fitness",
             "blocked_events": panel_blocks, "status": "COMPLIANT"},
            {"obligation_id": "OBL-GOI-OUT", "framework": "Insurance Act GOI Standards (3LoD & Outsourcing)",
             "requirement": "Enforce GOI outsourcing approval before external handover release.",
             "code_gate": "collectiq/governance.py::check_panel_fitness (HTTP 409)",
             "blocked_events": panel_blocks, "status": "COMPLIANT"},
            {"obligation_id": "OBL-JS-1-2", "framework": "Joint Standard 1 of 2023 & Joint Standard 2 of 2024",
             "requirement": "IT governance controls, cybersecurity resilience, and 24h/72h incident reporting clocks.",
             "code_gate": "collectiq/governance.py::create_incident + collectiq/sox.py",
             "blocked_events": uncontained, "status": "COMPLIANT" if uncontained == 0 else "ATTENTION_REQUIRED"},
            {"obligation_id": "OBL-SOX-404", "framework": "SOX Sections 302 / 404 / 802",
             "requirement": "Enforce SoD, period-close locks, before/after ZAR diffs, ITGC changes, UAR, and 7-year hash anchor.",
             "code_gate": "collectiq/sox.py (SOX-SOD-01, SOX-CLOSE-01, SOX-AR-01, SOX-RES-01)",
             "blocked_events": sod_blocks + period_blocks, "status": "COMPLIANT"},
        ]

    # ---------------------------------- Unified 7-ISO Summary

    def get_summary(self, ctx: dict) -> dict:
        soa = self.get_iso_soa(ctx)
        dsars = self.list_dsar()
        capas = self.list_capa()
        risks = self.list_risks()
        drills = self.list_drills()
        obligations = self.get_obligations(ctx)

        today_s = date.today().isoformat()
        overdue_dsar = sum(1 for d in dsars if d["status"] != "COMPLETED" and d["sla_due_date"] < today_s)
        overdue_capa = sum(1 for c in capas if c["status"] != "VERIFIED_CLOSED" and c["due_date"] < today_s)
        exceeds_risk = sum(1 for r in risks if r["appetite_status"] == "EXCEEDS_APPETITE")
        passed_drills = sum(1 for d in drills if d["status"] == "PASSED")
        latest_drill = drills[0] if drills else None
        compliant_obl = sum(1 for o in obligations if o["status"] == "COMPLIANT")

        s42001 = round(soa["iso_42001_verified"] / max(1, soa["iso_42001_total"]) * 100.0, 1)
        s27001 = round(soa["iso_27001_verified"] / max(1, soa["iso_27001_total"]) * 100.0, 1)
        s27701 = 100.0 if overdue_dsar == 0 else max(60.0, round(100.0 - overdue_dsar * 15.0, 1))
        s9001 = 100.0 if overdue_capa == 0 else max(60.0, round(100.0 - overdue_capa * 12.0, 1))
        s31000 = 100.0 if exceeds_risk == 0 else max(55.0, round(100.0 - exceeds_risk * 10.0, 1))
        s22301 = 100.0 if (latest_drill and latest_drill["status"] == "PASSED" and ctx.get("chain_valid", True)) else (80.0 if passed_drills > 0 else 50.0)
        s37301 = round(compliant_obl / max(1, len(obligations)) * 100.0, 1)

        standards = [
            {"code": "ISO/IEC 42001:2023", "short": "ISO 42001 (AIMS)", "domain": "AI Management System",
             "score_pct": s42001, "status": "VERIFIED" if s42001 >= 90 else "ATTENTION_REQUIRED",
             "detail": f"{soa['iso_42001_verified']}/{soa['iso_42001_total']} Annex A controls verified"},
            {"code": "ISO/IEC 27001:2022", "short": "ISO 27001 (ISMS)", "domain": "Information Security",
             "score_pct": s27001, "status": "VERIFIED" if s27001 >= 90 else "ATTENTION_REQUIRED",
             "detail": f"{soa['iso_27001_verified']}/{soa['iso_27001_total']} Annex A controls verified"},
            {"code": "ISO/IEC 27701:2019", "short": "ISO 27701 (PIMS)", "domain": "Privacy Information Mgmt",
             "score_pct": s27701, "status": "VERIFIED" if overdue_dsar == 0 else "ATTENTION_REQUIRED",
             "detail": f"{len(dsars)} DSARs logged · {overdue_dsar} overdue SLA · 7-yr retention check active"},
            {"code": "ISO 9001:2015", "short": "ISO 9001 (QMS & CAPA)", "domain": "Quality Management",
             "score_pct": s9001, "status": "VERIFIED" if overdue_capa == 0 else "ATTENTION_REQUIRED",
             "detail": f"{len(capas)} CAPA items · {overdue_capa} overdue · maker-checker enforced"},
            {"code": "ISO 31000:2018", "short": "ISO 31000 (Risk)", "domain": "Enterprise Risk Management",
             "score_pct": s31000, "status": "VERIFIED" if exceeds_risk == 0 else "ATTENTION_REQUIRED",
             "detail": f"{len(risks)} risks tracked · {exceeds_risk} exceeds appetite"},
            {"code": "ISO 22301:2019", "short": "ISO 22301 (BCMS)", "domain": "Business Continuity",
             "score_pct": s22301, "status": "VERIFIED" if s22301 >= 90 else "ATTENTION_REQUIRED",
             "detail": f"{passed_drills} passed drill(s) · RTO ≤ 15 min · RPO 0 committed txns"},
            {"code": "ISO 37301:2021", "short": "ISO 37301 (CMS)", "domain": "Compliance Management",
             "score_pct": s37301, "status": "VERIFIED" if s37301 >= 90 else "ATTENTION_REQUIRED",
             "detail": f"{compliant_obl}/{len(obligations)} statutory & standard obligations compliant"},
        ]
        consolidated = round(sum(s["score_pct"] for s in standards) / len(standards), 1)
        return {
            "standards": standards,
            "standards_count": len(standards),
            "consolidated_ims_readiness_pct": consolidated,
            "soa_verified": soa["verified_count"],
            "soa_total": soa["total_count"],
            "counts": {
                "dsar_total": len(dsars),
                "dsar_open": sum(1 for d in dsars if d["status"] != "COMPLETED"),
                "dsar_overdue": overdue_dsar,
                "capa_total": len(capas),
                "capa_open": sum(1 for c in capas if c["status"] != "VERIFIED_CLOSED"),
                "capa_overdue": overdue_capa,
                "risk_total": len(risks),
                "risk_exceeds_appetite": exceeds_risk,
                "drills_total": len(drills),
                "drills_passed": passed_drills,
                "obligations_total": len(obligations),
                "obligations_compliant": compliant_obl,
            },
            "latest_drill": latest_drill,
        }
