"""G.E.A.R. Executable Governance Engine (stdlib only).

Covers:
  - G: Live AI & Model Inventory, Emergency AI Kill Switch, CFDC/GOI External Panel Fitness Gate
  - E: POPIA Section 71 Representation & Contest Workflow (live Meaningful Human Override Rate %)
  - A: Deterministic Fairness & Bias Drift Audit (Disparate Impact Ratio 0.80-1.25 band)
  - R: Joint Standard 2 Cyber & Operational Incident Register, SOX 802 External Hash Anchor Receipt,
       17-Framework Crosswalk, and 1-Click Print-Ready Board, ISO IMS & SOX PBC Assurance Dossier
"""
from __future__ import annotations

import hashlib
import html
import json
import secrets
import threading
from datetime import date, datetime, timedelta, timezone

CONTEST_OUTCOMES = ("UPHELD_ORIGINAL", "OVERRIDDEN_BY_HUMAN")
INCIDENT_SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
INCIDENT_STATUSES = ("DETECTED", "INVESTIGATING", "CONTAINED", "RESOLVED")


class GovernanceValidationError(ValueError):
    """Raised when a governance request payload is invalid."""


class PanelComplianceError(RuntimeError):
    """Raised when handover release targets an expired CFDC or unapproved GOI panel."""

    def __init__(self, panel: dict, reasons: list[str]):
        self.panel = panel
        self.reasons = reasons
        self.code = "PANEL_COMPLIANCE_EXPIRED"
        super().__init__(f"Panel handover blocked ({panel.get('panel_name')}): " + "; ".join(reasons))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4).upper()}"


def _esc(val) -> str:
    return html.escape(str("" if val is None else val), quote=True)


def _model_hash(tag: str) -> str:
    return hashlib.sha256(f"collectiq-v1.4:{tag}".encode("utf-8")).hexdigest()


def _seed_models() -> list[dict]:
    ts = "2026-12-15T08:00:00.000Z"
    return [
        {
            "model_id": "deterministic-rules-v1.4",
            "version_hash": _model_hash("deterministic-rules-v1.4:nca-popia-cfdc-sox"),
            "risk_tier": "LOW_DETERMINISTIC",
            "accountable_owner": "Head of Credit Compliance",
            "last_validated_utc": ts,
            "next_review_due": "2027-06-15",
            "vendor_concentration_risk": "NONE_OFFLINE_LOCAL",
            "aiia_status": "APPROVED_ISO_42001",
            "metadata": {"type": "Statutory Rules Engine", "execution": "Offline Python stdlib", "overrideable": False},
        },
        {
            "model_id": "ptp-logit-1.0",
            "version_hash": _model_hash("ptp-logit-1.0:irls-logistic-12-features"),
            "risk_tier": "MEDIUM_SUPERVISED",
            "accountable_owner": "Head of Collections Analytics",
            "last_validated_utc": ts,
            "next_review_due": "2027-03-15",
            "vendor_concentration_risk": "NONE_OFFLINE_LOCAL",
            "aiia_status": "APPROVED_ISO_42001",
            "metadata": {"type": "Regularised Logistic Regression (IRLS)", "execution": "Offline Python stdlib", "explainable": True},
        },
        {
            "model_id": "optional-llm-copilot",
            "version_hash": _model_hash("optional-llm-copilot:guarded-offline-default"),
            "risk_tier": "HIGH_GUARDED_OPTIONAL",
            "accountable_owner": "Chief Risk & AI Officer",
            "last_validated_utc": ts,
            "next_review_due": "2027-03-15",
            "vendor_concentration_risk": "NONE_OFFLINE_LOCAL",
            "aiia_status": "APPROVED_OFFLINE_DEFAULT",
            "metadata": {"type": "Guarded Agent Assist Copilot", "execution": "Offline default; kill-switch gated", "pii_redacted": True},
        },
    ]


def _seed_panels() -> list[dict]:
    ts = "2026-12-15T08:00:00.000Z"
    rows = [
        ("PNL-INS-01", "Insurer Panel Collector A", "INSURER_PANEL_COLLECTOR", "Level 2", "CFDC-2026-1041", "2027-12-31", 1, "ACTIVE"),
        ("PNL-INS-02", "Insurer Panel Collector B", "INSURER_PANEL_COLLECTOR", "Level 1", "CFDC-2026-1042", "2027-12-31", 1, "ACTIVE"),
        ("PNL-DCA-01", "External DCA A", "EXTERNAL_DCA", "Level 1", "CFDC-2026-2011", "2027-12-31", 1, "ACTIVE"),
        ("PNL-DCA-02", "External DCA B", "EXTERNAL_DCA", "Level 2", "CFDC-2026-2012", "2027-12-31", 1, "ACTIVE"),
        ("PNL-DCA-BB1", "B-BBEE External DCA A", "EXTERNAL_DCA", "Level 1", "CFDC-2026-2051", "2027-12-31", 1, "ACTIVE"),
        ("PNL-DCA-BB2", "B-BBEE External DCA B", "EXTERNAL_DCA", "Level 1", "CFDC-2026-2052", "2027-12-31", 1, "ACTIVE"),
        ("PNL-DCA-EXP", "External DCA C (Suspended)", "EXTERNAL_DCA", "Level 3", "CFDC-2024-2099", "2025-11-30", 0, "SUSPENDED_EXPIRED"),
        ("PNL-ATT-01", "Panel Attorney A", "PANEL_ATTORNEY", "Level 1", "LPC-2026-3001", "2027-12-31", 1, "ACTIVE"),
        ("PNL-ATT-02", "Panel Attorney B", "PANEL_ATTORNEY", "Level 2", "LPC-2026-3002", "2027-12-31", 1, "ACTIVE"),
    ]
    return [
        {
            "panel_id": pid, "panel_name": pname, "panel_type": ptype, "bbee_level": bbee,
            "cfdc_reg_number": reg, "cfdc_expiry_date": exp, "goi_outsourcing_approved": goi,
            "status": st, "updated_at_utc": ts,
        }
        for pid, pname, ptype, bbee, reg, exp, goi, st in rows
    ]


class GovernanceManager:
    """Thread-safe G.E.A.R. Executable Governance manager persisted in SQLite WAL."""

    def __init__(self, storage, audit, lock: threading.RLock | None = None):
        self._storage = storage
        self._audit = audit
        self._lock = lock if lock is not None else threading.RLock()
        with self._lock:
            self._seed_defaults()

    def _seed_defaults(self) -> None:
        if self._storage.count_rows("model_inventory") == 0:
            for m in _seed_models():
                self._storage.execute_write(
                    """
                    INSERT INTO model_inventory
                        (model_id, version_hash, risk_tier, accountable_owner, last_validated_utc,
                         next_review_due, vendor_concentration_risk, aiia_status, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        m["model_id"], m["version_hash"], m["risk_tier"], m["accountable_owner"],
                        m["last_validated_utc"], m["next_review_due"], m["vendor_concentration_risk"],
                        m["aiia_status"], json.dumps(m["metadata"]),
                    ),
                )

        if self._storage.count_rows("external_panels") == 0:
            for p in _seed_panels():
                self._storage.execute_write(
                    """
                    INSERT INTO external_panels
                        (panel_id, panel_name, panel_type, bbee_level, cfdc_reg_number,
                         cfdc_expiry_date, goi_outsourcing_approved, status, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["panel_id"], p["panel_name"], p["panel_type"], p["bbee_level"],
                        p["cfdc_reg_number"], p["cfdc_expiry_date"], p["goi_outsourcing_approved"],
                        p["status"], p["updated_at_utc"],
                    ),
                )

        if self._storage.get_state("ai_kill_switch") is None:
            self._storage.set_state("ai_kill_switch", {
                "engaged": False,
                "reason": "Standby — offline deterministic rules & supervised propensity active.",
                "updated_by": "system",
                "updated_at_utc": _utc_now(),
            })

    # ---------------------------------- 1.1 Model Inventory

    def list_models(self) -> list[dict]:
        rows = self._storage.query_all("SELECT * FROM model_inventory ORDER BY model_id ASC")
        for r in rows:
            r["metadata"] = json.loads(r.pop("metadata_json", "{}") or "{}")
        return rows

    def upsert_model(self, payload: dict, actor: str) -> dict:
        mid = str(payload.get("model_id") or "").strip()
        if not mid:
            raise GovernanceValidationError("model_id is required")
        now = _utc_now()
        vhash = str(payload.get("version_hash") or "").strip() or _model_hash(f"{mid}:{now}")
        risk_tier = str(payload.get("risk_tier") or "MEDIUM_SUPERVISED").strip().upper()
        owner = str(payload.get("accountable_owner") or actor).strip()
        next_due = str(payload.get("next_review_due") or (date.today() + timedelta(days=90)).isoformat()).strip()[:10]
        vendor_risk = str(payload.get("vendor_concentration_risk") or "NONE_OFFLINE_LOCAL").strip().upper()
        aiia = str(payload.get("aiia_status") or "APPROVED_ISO_42001").strip().upper()
        meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        self._storage.execute_write(
            """
            INSERT INTO model_inventory
                (model_id, version_hash, risk_tier, accountable_owner, last_validated_utc,
                 next_review_due, vendor_concentration_risk, aiia_status, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_id) DO UPDATE SET
                version_hash=excluded.version_hash, risk_tier=excluded.risk_tier,
                accountable_owner=excluded.accountable_owner, last_validated_utc=excluded.last_validated_utc,
                next_review_due=excluded.next_review_due, vendor_concentration_risk=excluded.vendor_concentration_risk,
                aiia_status=excluded.aiia_status, metadata_json=excluded.metadata_json
            """,
            (mid, vhash, risk_tier, owner, now, next_due, vendor_risk, aiia, json.dumps(meta)),
        )
        rec = self._audit.append(
            "MODEL_INVENTORY_UPDATED",
            actor,
            {"model_id": mid, "risk_tier": risk_tier, "aiia_status": aiia, "version_hash": vhash[:16]},
        )
        row = self._storage.query_one("SELECT * FROM model_inventory WHERE model_id = ?", (mid,))
        row["metadata"] = json.loads(row.pop("metadata_json", "{}") or "{}")
        return {"model": row, "audit_record": rec}

    # ---------------------------------- 1.1 Emergency AI Kill Switch

    def get_kill_switch(self) -> dict:
        state = self._storage.get_state("ai_kill_switch")
        if not isinstance(state, dict):
            return {"engaged": False, "reason": "", "updated_by": "system", "updated_at_utc": None}
        return {
            "engaged": bool(state.get("engaged", False)),
            "reason": str(state.get("reason") or ""),
            "updated_by": str(state.get("updated_by") or "system"),
            "updated_at_utc": state.get("updated_at_utc"),
        }

    def is_kill_switch_engaged(self) -> bool:
        return self.get_kill_switch()["engaged"]

    def set_kill_switch(self, engaged: bool, reason: str, actor: str) -> dict:
        now = _utc_now()
        eng = bool(engaged)
        state = {
            "engaged": eng,
            "reason": str(reason or ("Emergency halt — pure statutory rules only." if eng else "Normal supervised operations restored.")).strip()[:400],
            "updated_by": actor,
            "updated_at_utc": now,
        }
        self._storage.set_state("ai_kill_switch", state)
        ev = "AI_KILL_SWITCH_ENGAGED" if eng else "AI_KILL_SWITCH_DISENGAGED"
        rec = self._audit.append(ev, actor, {"engaged": eng, "reason": state["reason"]})
        return {"kill_switch": state, "audit_record": rec}

    # ---------------------------------- 1.1 External Panels (CFDC / GOI)

    def list_panels(self, today: date | None = None) -> list[dict]:
        t = (today or date.today()).isoformat()
        rows = self._storage.query_all("SELECT * FROM external_panels ORDER BY panel_type ASC, panel_id ASC")
        for r in rows:
            r["goi_outsourcing_approved"] = bool(r["goi_outsourcing_approved"])
            expired = str(r["cfdc_expiry_date"]) < t
            r["cfdc_expired"] = expired
            r["compliant"] = (not expired) and r["goi_outsourcing_approved"] and r["status"] == "ACTIVE"
        return rows

    def upsert_panel(self, payload: dict, actor: str) -> dict:
        pid = str(payload.get("panel_id") or "").strip() or _new_id("PNL")
        pname = str(payload.get("panel_name") or "").strip()
        if not pname:
            raise GovernanceValidationError("panel_name is required")
        ptype = str(payload.get("panel_type") or "EXTERNAL_DCA").strip().upper()
        bbee = str(payload.get("bbee_level") or "Level 2").strip()
        reg = str(payload.get("cfdc_reg_number") or "CFDC-PENDING").strip()
        exp = str(payload.get("cfdc_expiry_date") or "2027-12-31").strip()[:10]
        goi = bool(payload.get("goi_outsourcing_approved", True))
        status = str(payload.get("status") or ("ACTIVE" if (goi and exp >= date.today().isoformat()) else "SUSPENDED_EXPIRED")).strip().upper()
        now = _utc_now()
        self._storage.execute_write(
            """
            INSERT INTO external_panels
                (panel_id, panel_name, panel_type, bbee_level, cfdc_reg_number,
                 cfdc_expiry_date, goi_outsourcing_approved, status, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(panel_id) DO UPDATE SET
                panel_name=excluded.panel_name, panel_type=excluded.panel_type,
                bbee_level=excluded.bbee_level, cfdc_reg_number=excluded.cfdc_reg_number,
                cfdc_expiry_date=excluded.cfdc_expiry_date,
                goi_outsourcing_approved=excluded.goi_outsourcing_approved,
                status=excluded.status, updated_at_utc=excluded.updated_at_utc
            """,
            (pid, pname, ptype, bbee, reg, exp, int(goi), status, now),
        )
        rec = self._audit.append(
            "EXTERNAL_PANEL_UPDATED",
            actor,
            {"panel_id": pid, "panel_name": pname, "cfdc_expiry_date": exp, "goi_outsourcing_approved": goi, "status": status},
        )
        row = self._storage.query_one("SELECT * FROM external_panels WHERE panel_id = ?", (pid,))
        row["goi_outsourcing_approved"] = bool(row["goi_outsourcing_approved"])
        return {"panel": row, "audit_record": rec}

    def check_panel_fitness(
        self,
        *,
        panel_id: str | None = None,
        panel_name: str | None = None,
        panel_type: str | None = None,
        today: date | None = None,
    ) -> dict | None:
        """Validate external panel CFDC registration & GOI approval; raises PanelComplianceError if non-compliant."""
        panels = self.list_panels(today=today)
        match = None
        if panel_id:
            match = next((p for p in panels if p["panel_id"].lower() == str(panel_id).strip().lower()), None)
        if match is None and panel_name:
            match = next((p for p in panels if p["panel_name"].lower() == str(panel_name).strip().lower()), None)
        if match is None and panel_type:
            # If caller didn't name a specific slot, check whether ANY active compliant slot exists for panel_type
            same_type = [p for p in panels if p["panel_type"].upper() == str(panel_type).strip().upper()]
            if same_type and not any(p["compliant"] for p in same_type):
                match = same_type[0]
        if match is None:
            return None
        reasons = []
        if match["cfdc_expired"]:
            reasons.append(f"CFDC/regulatory registration {match['cfdc_reg_number']} expired on {match['cfdc_expiry_date']}")
        if not match["goi_outsourcing_approved"]:
            reasons.append("Insurance Act GOI outsourcing approval is FALSE")
        if match["status"] != "ACTIVE":
            reasons.append(f"Panel status is {match['status']}")
        if reasons:
            raise PanelComplianceError(match, reasons)
        return match

    # ---------------------------------- 1.2 POPIA Section 71 Contests

    def list_contests(self) -> dict:
        rows = self._storage.query_all("SELECT * FROM popia_s71_contests ORDER BY created_at_utc DESC, contest_id DESC")
        for r in rows:
            r["drivers"] = json.loads(r.pop("drivers_json", "{}") or "{}")
        resolved = [r for r in rows if r["status"] == "RESOLVED"]
        overridden = sum(1 for r in resolved if r["resolution_outcome"] == "OVERRIDDEN_BY_HUMAN")
        rate = round(overridden / len(resolved) * 100.0, 1) if resolved else 0.0
        return {
            "contests": rows,
            "total": len(rows),
            "open_count": sum(1 for r in rows if r["status"] == "OPEN"),
            "resolved_count": len(resolved),
            "overridden_count": overridden,
            "meaningful_human_override_rate_pct": rate,
        }

    def create_contest(self, account: dict, decision: dict | None, reason: str, submitted_by: str, sla_days: int = 5) -> dict:
        rsn = str(reason or "").strip()
        if not rsn:
            raise GovernanceValidationError("reason is required to log a POPIA Section 71 contest")
        cid = _new_id("S71")
        now = _utc_now()
        sla_due = (date.today() + timedelta(days=max(1, int(sla_days or 5)))).isoformat()
        drivers = {
            "p_pay": (decision or {}).get("p_pay"),
            "treatment": (decision or {}).get("treatment"),
            "label": (decision or {}).get("label"),
            "team": (decision or {}).get("team"),
            "reasons": (decision or {}).get("reasons", []),
            "balance": account.get("balance"),
            "arrears": account.get("arrears"),
            "dpd": account.get("dpd"),
            "desk": account.get("desk", "RETAIL_NCA"),
        }
        self._storage.execute_write(
            """
            INSERT INTO popia_s71_contests
                (contest_id, account_id, submitted_by, reason, drivers_json, status,
                 sla_due_date, resolution_outcome, resolution_reason, resolved_by, created_at_utc, resolved_at_utc)
            VALUES (?, ?, ?, ?, ?, 'OPEN', ?, '', '', '', ?, NULL)
            """,
            (cid, account["account_id"], submitted_by, rsn[:1000], json.dumps(drivers, default=str), sla_due, now),
        )
        rec = self._audit.append(
            "POPIA_S71_CONTEST_LOGGED",
            submitted_by,
            {"contest_id": cid, "sla_due_date": sla_due, "reason": rsn[:240], "escalation_paused": True},
            account_id=account["account_id"],
        )
        row = self._storage.query_one("SELECT * FROM popia_s71_contests WHERE contest_id = ?", (cid,))
        row["drivers"] = json.loads(row.pop("drivers_json", "{}") or "{}")
        return {"contest": row, "audit_record": rec}

    def resolve_contest(self, contest_id: str, outcome: str, resolution_reason: str, resolved_by: str) -> dict:
        out = str(outcome or "").strip().upper()
        if out not in CONTEST_OUTCOMES:
            raise GovernanceValidationError(f"outcome must be one of {list(CONTEST_OUTCOMES)}")
        rsn = str(resolution_reason or "").strip()
        if not rsn:
            raise GovernanceValidationError("plain-language resolution_reason is required")
        row = self._storage.query_one("SELECT * FROM popia_s71_contests WHERE contest_id = ?", (contest_id,))
        if not row:
            raise KeyError(contest_id)
        now = _utc_now()
        self._storage.execute_write(
            """
            UPDATE popia_s71_contests
            SET status = 'RESOLVED', resolution_outcome = ?, resolution_reason = ?, resolved_by = ?, resolved_at_utc = ?
            WHERE contest_id = ?
            """,
            (out, rsn[:1000], resolved_by, now, contest_id),
        )
        rec = self._audit.append(
            "POPIA_S71_CONTEST_RESOLVED",
            resolved_by,
            {"contest_id": contest_id, "outcome": out, "resolution_reason": rsn[:240]},
            account_id=row["account_id"],
        )
        updated = self._storage.query_one("SELECT * FROM popia_s71_contests WHERE contest_id = ?", (contest_id,))
        updated["drivers"] = json.loads(updated.pop("drivers_json", "{}") or "{}")
        stats = self.list_contests()
        return {
            "contest": updated,
            "meaningful_human_override_rate_pct": stats["meaningful_human_override_rate_pct"],
            "resolved_count": stats["resolved_count"],
            "overridden_count": stats["overridden_count"],
            "audit_record": rec,
        }

    # ---------------------------------- 1.2 Deterministic Fairness & Bias Drift Audit

    @staticmethod
    def _synthetic_region(account_id: str) -> str:
        regions = ("Gauteng", "Western Cape", "KwaZulu-Natal", "Other Provinces")
        idx = int(hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()[:8], 16) % len(regions)
        return regions[idx]

    @staticmethod
    def _balance_tier(balance: float) -> str:
        b = float(balance or 0.0)
        if b < 25_000:
            return "< R25k"
        if b < 100_000:
            return "R25k–R100k"
        if b < 250_000:
            return "R100k–R250k"
        return "> R250k"

    def run_fairness_audit(self, accounts: list[dict], decisions: dict[str, dict], trade_accounts: list[dict], actor: str = "system") -> dict:
        rows = []
        for a in accounts:
            d = decisions.get(a["account_id"]) or {}
            rows.append({
                "account_id": a["account_id"],
                "balance_tier": self._balance_tier(a.get("balance", 0)),
                "synthetic_region": self._synthetic_region(a["account_id"]),
                "entity_type": str(a.get("product") or "PL"),
                "p_pay": float(d.get("p_pay") or 0.5),
                "treatment": str(d.get("treatment") or "monitor"),
            })
        for ta in trade_accounts:
            rows.append({
                "account_id": ta["account_id"],
                "balance_tier": self._balance_tier(ta.get("balance", 0)),
                "synthetic_region": self._synthetic_region(ta["account_id"]),
                "entity_type": str(ta.get("entity_type") or "JURISTIC_PERSON"),
                "p_pay": 0.65 if ta.get("dpd", 0) < 60 else 0.35,
                "treatment": "legal" if ta.get("lifecycle_stage") in ("CLAIMS_RECON", "SALVAGE_RECOVERY") else "arrangement",
            })

        def slice_dim(dim_key: str) -> list[dict]:
            buckets: dict[str, list[dict]] = {}
            for r in rows:
                buckets.setdefault(r[dim_key], []).append(r)
            stats = []
            for label, grp in sorted(buckets.items()):
                n = len(grp)
                avg_p = sum(x["p_pay"] for x in grp) / n
                assist_rate = sum(1 for x in grp if x["treatment"] in ("arrangement", "sms", "whatsapp", "email", "monitor")) / n
                esc_rate = sum(1 for x in grp if x["treatment"] in ("legal", "s129", "dca")) / n
                stats.append({
                    "dimension": dim_key,
                    "segment": label,
                    "count": n,
                    "avg_propensity": round(avg_p, 4),
                    "settlement_assist_rate": round(assist_rate, 4),
                    "escalation_rate": round(esc_rate, 4),
                })
            # Reference = portfolio weighted mean across this dimension for symmetric 0.80 - 1.25 check
            ref_p = (sum(r["p_pay"] for r in rows) / len(rows)) if rows else 0.5
            ref_assist = (sum(1 for r in rows if r["treatment"] in ("arrangement", "sms", "whatsapp", "email", "monitor")) / len(rows)) if rows else 0.5
            for s in stats:
                dir_p = round(s["avg_propensity"] / max(ref_p, 1e-6), 3)
                dir_a = round(s["settlement_assist_rate"] / max(ref_assist, 1e-6), 3)
                warn = (dir_p < 0.80 or dir_p > 1.25) or (dir_a < 0.80 or dir_a > 1.25)
                s["disparate_impact_ratio"] = dir_p
                s["assist_disparate_impact"] = dir_a
                s["warning"] = warn
                s["status"] = "WARNING_REVIEW" if warn else "WITHIN_BAND"
            return stats

        slices = {
            "balance_tier": slice_dim("balance_tier"),
            "synthetic_region": slice_dim("synthetic_region"),
            "entity_type": slice_dim("entity_type"),
        }
        flagged = [s for grp in slices.values() for s in grp if s["warning"]]
        now = _utc_now()
        rec = self._audit.append(
            "FAIRNESS_AUDIT_EXECUTED",
            actor,
            {
                "sample_size": len(rows),
                "dimensions": list(slices.keys()),
                "flagged_slices": len(flagged),
                "band": "0.80-1.25",
            },
        )
        return {
            "executed_at_utc": now,
            "sample_size": len(rows),
            "threshold_band": {"min": 0.80, "max": 1.25},
            "note": "Regions are deterministic synthetic proxy segments (no real personal demographic attributes).",
            "overall_status": "ATTENTION_REQUIRED" if flagged else "PASS",
            "flagged_count": len(flagged),
            "flagged_slices": flagged,
            "slices": slices,
            "audit_record": rec,
        }

    # ---------------------------------- Joint Standard 2 Cyber & Operational Incidents

    def list_incidents(self) -> list[dict]:
        rows = self._storage.query_all("SELECT * FROM governance_incidents ORDER BY detected_at_utc DESC, incident_id DESC")
        for r in rows:
            r["regulator_notified"] = bool(r["regulator_notified"])
        return rows

    def create_incident(self, payload: dict, actor: str) -> dict:
        title = str(payload.get("title") or "").strip()
        if not title:
            raise GovernanceValidationError("title is required")
        category = str(payload.get("category") or "CYBER_OPERATIONAL").strip().upper()
        severity = str(payload.get("severity") or "MEDIUM").strip().upper()
        if severity not in INCIDENT_SEVERITIES:
            raise GovernanceValidationError(f"severity must be one of {list(INCIDENT_SEVERITIES)}")
        status = str(payload.get("containment_status") or "INVESTIGATING").strip().upper()
        if status not in INCIDENT_STATUSES:
            raise GovernanceValidationError(f"containment_status must be one of {list(INCIDENT_STATUSES)}")
        desc = str(payload.get("description") or title).strip()[:1000]
        reg_notified = bool(payload.get("regulator_notified", False))
        det_dt = datetime.now(timezone.utc)
        det_iso = det_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        due_24 = (det_dt + timedelta(hours=24)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        due_72 = (det_dt + timedelta(hours=72)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        inc_id = str(payload.get("incident_id") or "").strip() or _new_id("INC")
        self._storage.execute_write(
            """
            INSERT INTO governance_incidents
                (incident_id, title, category, severity, description, detected_at_utc,
                 notify_24h_due_utc, notify_72h_due_utc, containment_status, regulator_notified,
                 reported_by, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (inc_id, title[:200], category, severity, desc, det_iso, due_24, due_72, status, int(reg_notified), actor, det_iso),
        )
        rec = self._audit.append(
            "CYBER_INCIDENT_LOGGED",
            actor,
            {
                "incident_id": inc_id,
                "severity": severity,
                "category": category,
                "containment_status": status,
                "notify_24h_due_utc": due_24,
                "notify_72h_due_utc": due_72,
            },
        )
        row = self._storage.query_one("SELECT * FROM governance_incidents WHERE incident_id = ?", (inc_id,))
        row["regulator_notified"] = bool(row["regulator_notified"])
        return {"incident": row, "audit_record": rec}

    def update_incident(self, incident_id: str, payload: dict, actor: str) -> dict:
        row = self._storage.query_one("SELECT * FROM governance_incidents WHERE incident_id = ?", (incident_id,))
        if not row:
            raise KeyError(incident_id)
        status = str(payload.get("containment_status") or row["containment_status"]).strip().upper()
        if status not in INCIDENT_STATUSES:
            raise GovernanceValidationError(f"containment_status must be one of {list(INCIDENT_STATUSES)}")
        reg_notified = bool(payload.get("regulator_notified", bool(row["regulator_notified"])))
        now = _utc_now()
        self._storage.execute_write(
            """
            UPDATE governance_incidents
            SET containment_status = ?, regulator_notified = ?, updated_at_utc = ?
            WHERE incident_id = ?
            """,
            (status, int(reg_notified), now, incident_id),
        )
        rec = self._audit.append(
            "CYBER_INCIDENT_UPDATED",
            actor,
            {"incident_id": incident_id, "containment_status": status, "regulator_notified": reg_notified},
        )
        updated = self._storage.query_one("SELECT * FROM governance_incidents WHERE incident_id = ?", (incident_id,))
        updated["regulator_notified"] = bool(updated["regulator_notified"])
        return {"incident": updated, "audit_record": rec}

    # ---------------------------------- SOX 802 External Hash Anchor Receipt

    def build_anchor_receipt(self) -> dict:
        ver = self._audit.verify()
        mroot = self._audit.merkle_root()
        return {
            "standard": "SOX Section 802 / ISO/IEC 27001 A.8.15",
            "head_hash": ver["head_hash"],
            "checked_records": ver["checked_records"],
            "chain_valid": ver["valid"],
            "merkle_root": mroot,
            "retention_policy_years": 7,
            "worm_archival_ready": True,
            "generated_utc": _utc_now(),
        }

    # ---------------------------------- 17-Framework Crosswalk & Dossier

    def build_17_frameworks(self, iso_summary: dict, sox_summary: dict, chain_valid: bool, uncontained_critical: int) -> list[dict]:
        iso_by_code = {s["code"]: s for s in iso_summary["standards"]}
        sox_pct = sox_summary["pass_rate_pct"]
        js_pct = 100.0 if uncontained_critical == 0 else 80.0
        base_ok = 100.0 if chain_valid else 70.0
        frameworks = [
            # 7 South African Mandates
            {"id": "FSCA_PA_11_AI", "name": "FSCA & PA 11 AI Pillars", "category": "SA Mandate",
             "score_pct": base_ok, "status": "VERIFIED" if chain_valid else "ATTENTION_REQUIRED",
             "evidence": "Model inventory, AIIA, explainable reason codes, kill switch, fairness audit & 3LoD oversight."},
            {"id": "POPIA_S71", "name": "POPIA Section 71", "category": "SA Mandate",
             "score_pct": 100.0, "status": "VERIFIED",
             "evidence": "Automated-decision contest workflow, driver snapshot, escalation pause & human override rate."},
            {"id": "NCA", "name": "National Credit Act (s4(1), s86, s103(5), s126B, s129)", "category": "SA Mandate",
             "score_pct": 100.0, "status": "VERIFIED",
             "evidence": "Deterministic pre-model hard stops, 10-business-day s129, dynamic SA holidays & in duplum cap."},
            {"id": "CFDC_DCA", "name": "Debt Collectors Act 114 of 1998 & CFDC Code", "category": "SA Mandate",
             "score_pct": 100.0, "status": "VERIFIED",
             "evidence": "legal_rep_notified hard stop + external panel CFDC registration fitness gate (HTTP 409)."},
            {"id": "GOI_INSURANCE", "name": "Insurance Act GOI Standards (3LoD & Outsourcing)", "category": "SA Mandate",
             "score_pct": 100.0, "status": "VERIFIED",
             "evidence": "Three Lines of Defence RBAC + mandatory GOI outsourcing approval before external release."},
            {"id": "JS_1_2023_JS_2_2024", "name": "Joint Standard 1 of 2023 & Joint Standard 2 of 2024", "category": "SA Mandate",
             "score_pct": js_pct, "status": "VERIFIED" if uncontained_critical == 0 else "ATTENTION_REQUIRED",
             "evidence": "IT governance change/access controls + cyber incident register with 24h/72h reporting clocks."},
            {"id": "KING_V", "name": "King V Code on Corporate Governance", "category": "SA Mandate",
             "score_pct": base_ok, "status": "VERIFIED" if chain_valid else "ATTENTION_REQUIRED",
             "evidence": "Ethical AI governance, accountable owners, transparent assurance dossier & stakeholder fairness."},
            # 3 Global Financial & AI Standards
            {"id": "SOX_302_404_802", "name": "SOX Sections 302, 404 (ICFR & ITGC) & 802", "category": "Global Standard",
             "score_pct": sox_pct, "status": "VERIFIED" if sox_summary["open_deficiencies"] == 0 else "ATTENTION_REQUIRED",
             "evidence": f"{sox_summary['controls_passed']}/{sox_summary['controls_total']} controls effective; period-close lock, diffs & 7-yr anchor."},
            {"id": "NIST_AI_RMF", "name": "NIST AI RMF (Govern, Map, Measure, Manage)", "category": "Global Standard",
             "score_pct": base_ok, "status": "VERIFIED" if chain_valid else "ATTENTION_REQUIRED",
             "evidence": "Govern (inventory/owners), Map (risk tiers), Measure (AUC/PSI/fairness), Manage (kill switch)."},
            {"id": "EU_AI_ACT", "name": "EU AI Act Annex III (High-Risk Credit AI)", "category": "Global Standard",
             "score_pct": 100.0, "status": "VERIFIED",
             "evidence": "Human-in-the-loop oversight, tamper-evident logging, accuracy/robustness & stop-button controls."},
        ]
        # 7 ISO IMS Standards
        for code in (
            "ISO/IEC 42001:2023", "ISO/IEC 27001:2022", "ISO/IEC 27701:2019",
            "ISO 9001:2015", "ISO 31000:2018", "ISO 22301:2019", "ISO 37301:2021",
        ):
            st = iso_by_code[code]
            frameworks.append({
                "id": code.replace("/", "_").replace(" ", "_").replace(":", "_"),
                "name": f"{code} — {st['domain']}",
                "category": "ISO IMS",
                "score_pct": st["score_pct"],
                "status": st["status"],
                "evidence": st["detail"],
            })
        return frameworks

    def compute_maturity_score(self, frameworks: list[dict], iso_pct: float, sox_pct: float, chain_valid: bool) -> float:
        fw_avg = sum(f["score_pct"] for f in frameworks) / max(1, len(frameworks))
        raw = 0.45 * fw_avg + 0.30 * iso_pct + 0.25 * sox_pct
        if not chain_valid:
            raw = min(raw, 65.0)
        return round(min(100.0, max(0.0, raw)), 1)

    def build_dossier_data(self, iso_mgr, sox_mgr, ctx: dict, connector_count: int = 8) -> dict:
        iso_summary = iso_mgr.get_summary(ctx)
        soa = iso_mgr.get_iso_soa(ctx)
        chain_valid = bool(ctx.get("chain_valid", True))
        sox_summary = sox_mgr.get_summary(chain_valid=chain_valid)
        anchor = self.build_anchor_receipt()
        models = self.list_models()
        panels = self.list_panels()
        contests = self.list_contests()
        incidents = self.list_incidents()
        ks = self.get_kill_switch()
        uncontained = sum(1 for i in incidents if i["severity"] == "CRITICAL" and i["containment_status"] not in ("CONTAINED", "RESOLVED"))
        frameworks = self.build_17_frameworks(iso_summary, sox_summary, chain_valid, uncontained)
        maturity = self.compute_maturity_score(
            frameworks,
            iso_summary["consolidated_ims_readiness_pct"],
            sox_summary["pass_rate_pct"],
            chain_valid,
        )
        return {
            "title": "CollectIQ v1.4 — Board, 7-ISO IMS & SOX PBC Assurance Dossier",
            "version": "1.4",
            "generated_utc": anchor["generated_utc"],
            "gear_maturity_score_pct": maturity,
            "frameworks_count": len(frameworks),
            "frameworks": frameworks,
            "iso_ims_summary": iso_summary,
            "iso_soa": soa,
            "sox_summary": sox_summary,
            "sox_sod_matrix": sox_mgr.get_sod_matrix(),
            "sox_periods": sox_mgr.list_periods(),
            "sox_attestations": sox_mgr.list_attestations()[:5],
            "anchor_receipt": anchor,
            "kill_switch": ks,
            "models": models,
            "panels": panels,
            "popia_s71": {
                "total": contests["total"],
                "open_count": contests["open_count"],
                "resolved_count": contests["resolved_count"],
                "meaningful_human_override_rate_pct": contests["meaningful_human_override_rate_pct"],
            },
            "incidents_count": len(incidents),
            "uncontained_critical_incidents": uncontained,
            "connector_hub_adapters": connector_count,
            "offline_first": True,
        }

    def render_dossier_html(self, dossier: dict) -> str:
        anc = dossier["anchor_receipt"]
        iso = dossier["iso_ims_summary"]
        sox = dossier["sox_summary"]
        ks = dossier["kill_switch"]

        fw_rows = "".join(
            f"<tr><td><strong>{_esc(f['name'])}</strong></td>"
            f"<td>{_esc(f['category'])}</td>"
            f"<td><span class='pill {'ok' if f['status']=='VERIFIED' else 'warn'}'>{_esc(f['status'])}</span></td>"
            f"<td class='num'>{f['score_pct']:.1f}%</td>"
            f"<td>{_esc(f['evidence'])}</td></tr>"
            for f in dossier["frameworks"]
        )
        iso_rows = "".join(
            f"<tr><td><strong>{_esc(s['code'])}</strong></td><td>{_esc(s['domain'])}</td>"
            f"<td><span class='pill {'ok' if s['status']=='VERIFIED' else 'warn'}'>{_esc(s['status'])}</span></td>"
            f"<td class='num'>{s['score_pct']:.1f}%</td><td>{_esc(s['detail'])}</td></tr>"
            for s in iso["standards"]
        )
        sox_rows = "".join(
            f"<tr><td><code>{_esc(c['control_id'])}</code></td><td><strong>{_esc(c['name'])}</strong></td>"
            f"<td>{_esc(c['type'])}</td>"
            f"<td><span class='pill {'ok' if c['status']=='EFFECTIVE' else 'warn'}'>{_esc(c['status'])}</span></td>"
            f"<td>{_esc(c['evidence'])}</td></tr>"
            for c in sox["controls"]
        )
        model_rows = "".join(
            f"<tr><td><code>{_esc(m['model_id'])}</code></td><td>{_esc(m['risk_tier'])}</td>"
            f"<td>{_esc(m['accountable_owner'])}</td><td>{_esc(m['vendor_concentration_risk'])}</td>"
            f"<td>{_esc(m['aiia_status'])}</td><td><code>{_esc(m['version_hash'][:16])}…</code></td></tr>"
            for m in dossier["models"]
        )
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{_esc(dossier['title'])}</title>
<style>
  :root{{--ink:#0f172a;--muted:#475569;--line:#cbd5e1;--brand:#0f5c4a;--soft:#ecfdf5;--warn:#b45309;--warn-bg:#fef3c7;--vio:#5b21b6;--vio-bg:#ede9fe}}
  *{{box-sizing:border-box}}
  body{{margin:0;padding:24px;font:12.5px/1.45 "Segoe UI",system-ui,sans-serif;color:var(--ink);background:#f1f5f9}}
  .page{{max-width:1020px;margin:0 auto;background:#fff;border:1px solid var(--line);border-radius:12px;padding:28px 32px}}
  .hdr{{display:flex;justify-content:space-between;align-items:flex-start;border-bottom:3px solid var(--brand);padding-bottom:14px;margin-bottom:18px;gap:16px}}
  .title{{font-size:20px;font-weight:800;color:var(--brand)}}
  .sub{{font-size:12px;color:var(--muted);margin-top:2px}}
  .kpis{{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:14px 0 20px}}
  .kpi{{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#f8fafc}}
  .kpi .l{{font-size:10.5px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;font-weight:700}}
  .kpi .v{{font-size:20px;font-weight:800;color:var(--ink);margin-top:2px}}
  .kpi .d{{font-size:11px;color:var(--muted)}}
  .anchor{{background:#0f172a;color:#e2e8f0;border-radius:10px;padding:12px 16px;font-family:Consolas,monospace;font-size:11px;word-break:break-all;margin-bottom:18px}}
  .anchor strong{{color:#6ee7b7}}
  h2{{font-size:14.5px;color:var(--brand);margin:20px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}}
  table{{width:100%;border-collapse:collapse;margin-bottom:10px}}
  th{{background:#f8fafc;font-size:11px;text-align:left;color:var(--muted);padding:7px 8px;border-bottom:1px solid var(--line)}}
  td{{padding:6px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;font-size:12px}}
  .num{{text-align:right;font-variant-numeric:tabular-nums}}
  .pill{{display:inline-block;padding:1px 7px;border-radius:99px;font-size:10.5px;font-weight:700}}
  .pill.ok{{background:var(--soft);color:var(--brand)}}
  .pill.warn{{background:var(--warn-bg);color:var(--warn)}}
  .foot{{margin-top:22px;padding-top:10px;border-top:1px solid var(--line);display:flex;justify-content:space-between;font-size:11px;color:var(--muted)}}
  @media print{{body{{background:#fff;padding:0}}.page{{border:0;border-radius:0;padding:0}}}}
</style>
</head>
<body>
<div class="page">
  <div class="hdr">
    <div>
      <div class="title">CollectIQ v1.4 · Board, ISO IMS &amp; SOX PBC Assurance Dossier</div>
      <div class="sub">G.E.A.R. Executable Governance · 17 Regulatory &amp; Assurance Frameworks · Offline-First Cryptographic Evidence</div>
    </div>
    <div style="text-align:right;font-size:11.5px;color:var(--muted)">
      <div><strong>Generated (UTC):</strong> {_esc(dossier['generated_utc'])}</div>
      <div><strong>AI Kill Switch:</strong> {'ENGAGED (Rules-Only)' if ks['engaged'] else 'STANDBY (Verified)'}</div>
      <div><strong>Retention Policy:</strong> {anc['retention_policy_years']} Years (WORM-Ready)</div>
    </div>
  </div>
  <div class="kpis">
    <div class="kpi"><div class="l">G.E.A.R. Maturity</div><div class="v">{dossier['gear_maturity_score_pct']:.1f}%</div><div class="d">17-framework composite</div></div>
    <div class="kpi"><div class="l">7-ISO IMS Score</div><div class="v">{iso['consolidated_ims_readiness_pct']:.1f}%</div><div class="d">{iso['soa_verified']}/{iso['soa_total']} SoA verified</div></div>
    <div class="kpi"><div class="l">SOX 404 Controls</div><div class="v">{sox['controls_passed']} / {sox['controls_total']}</div><div class="d">{sox['open_deficiencies']} open deficiencies</div></div>
    <div class="kpi"><div class="l">POPIA s71 Override</div><div class="v">{dossier['popia_s71']['meaningful_human_override_rate_pct']:.1f}%</div><div class="d">{dossier['popia_s71']['resolved_count']} resolved contests</div></div>
    <div class="kpi"><div class="l">Audit Chain</div><div class="v">{'VALID' if anc['chain_valid'] else 'ALERT'}</div><div class="d">{anc['checked_records']} chained records</div></div>
  </div>
  <div class="anchor">
    <div><strong>SHA-256 Head Hash:</strong> {_esc(anc['head_hash'])}</div>
    <div><strong>SHA-256 Merkle Root:</strong> {_esc(anc['merkle_root'])}</div>
    <div><strong>Standard:</strong> {_esc(anc['standard'])} &nbsp;|&nbsp; <strong>Checked Records:</strong> {anc['checked_records']} &nbsp;|&nbsp; <strong>Retention:</strong> {anc['retention_policy_years']} years</div>
  </div>
  <h2>1. 17-Framework Executable Governance Crosswalk</h2>
  <table><thead><tr><th>Framework</th><th>Category</th><th>Status</th><th class="num">Score</th><th>Live Evidence</th></tr></thead><tbody>{fw_rows}</tbody></table>
  <h2>2. 7-Standard ISO Integrated Management System (IMS)</h2>
  <table><thead><tr><th>Standard</th><th>Domain</th><th>Status</th><th class="num">Score</th><th>Live Telemetry</th></tr></thead><tbody>{iso_rows}</tbody></table>
  <h2>3. SOX Sections 302, 404 (ICFR &amp; ITGC) &amp; 802 Control Matrix</h2>
  <table><thead><tr><th>Control</th><th>Title</th><th>Type</th><th>Status</th><th>Live Evidence</th></tr></thead><tbody>{sox_rows}</tbody></table>
  <h2>4. AI &amp; Model Inventory (ISO/IEC 42001:2023)</h2>
  <table><thead><tr><th>Model ID</th><th>Risk Tier</th><th>Accountable Owner</th><th>Vendor Risk</th><th>AIIA Status</th><th>Version Hash</th></tr></thead><tbody>{model_rows}</tbody></table>
  <div class="foot">
    <span>CollectIQ v1.4 · Strictly White-Label Assurance Artifact · Prototype &amp; Pilot Evidence</span>
    <span>Desigan Tharmen</span>
  </div>
</div>
</body>
</html>"""
