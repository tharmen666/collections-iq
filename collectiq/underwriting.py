"""Lightweight human-led Trade Credit Underwriting SOP & Escalation Gate (stdlib only).

Sits at the front of the Trade Credit lifecycle:
  Underwriting SOP -> Pre-Claim Mitigation & Claims -> Salvages & Liaison -> Limit Review / Reinstatement

Persists cases in SQLite WAL via Storage under a shared RLock, enforces
automatic Senior Underwriter escalation triggers (>= R500k authority,
core financial/bureau exceptions, or NCA s4(1) boundary checks), and
enforces Maker-Checker separation on escalated decisions.
"""
from __future__ import annotations

import copy
import secrets
import threading
from datetime import datetime, timezone

ENTITY_TYPES = ("JURISTIC_PERSON", "SOLE_PROPRIETOR")
CREDIT_TERMS = (30, 60, 90)
SOP_STATUSES = ("VERIFIED", "INCOMPLETE", "EXCEPTION")
UW_STATUSES = (
    "INTAKE_REVIEW",
    "ESCALATED_SENIOR_UW",
    "APPROVED_ACTIVE",
    "CONDITIONAL_APPROVED",
    "LIMIT_SUSPENDED",
    "REINSTATEMENT_REVIEW",
    "DECLINED",
)
UW_DECISIONS = (
    "APPROVE",
    "CONDITIONAL",
    "ESCALATE",
    "SUSPEND_LIMIT",
    "REINSTATE_LIMIT",
    "DECLINE",
)

SENIOR_AUTHORITY_LIMIT_ZAR = 500_000.0
NCA_TURNOVER_THRESHOLD_ZAR = 1_000_000.0

SOP_ITEMS: list[dict] = [
    {
        "key": "signed_credit_application",
        "label": "Signed commercial credit application & terms verified",
        "core": False,
    },
    {
        "key": "entity_and_nca_exemption",
        "label": "Company registration / entity status & NCA s4(1) commercial exemption checked",
        "core": False,
    },
    {
        "key": "financial_statements_reviewed",
        "label": "Latest Annual Financial Statements (AFS) / management accounts reviewed by human underwriter",
        "core": True,
    },
    {
        "key": "business_plan_and_cashflow",
        "label": "Business plan, trading history & cash-flow capacity assessed",
        "core": True,
    },
    {
        "key": "trade_and_bank_references",
        "label": "Bank code & trade references verified",
        "core": False,
    },
    {
        "key": "bureau_adverse_check",
        "label": "Credit bureau, judgments & business-rescue check cleared",
        "core": True,
    },
]
SOP_BY_KEY = {item["key"]: item for item in SOP_ITEMS}
CORE_SOP_KEYS = {item["key"] for item in SOP_ITEMS if item["core"]}


class UnderwritingError(ValueError):
    """Validation or workflow state error in underwriting."""


class UnderwritingAuthError(PermissionError):
    """Raised when the caller's role is not permitted for the underwriting decision."""


class UnderwritingMakerCheckerError(PermissionError):
    """Raised when an escalated case is self-approved by the same underwriter."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _r(x: float) -> str:
    return f"R{x:,.0f}".replace(",", " ")


def build_default_checklist(overrides: dict | None = None, actor: str = "", ts: str | None = None) -> dict:
    """Build the canonical 6-item SOP checklist structure."""
    now = ts or _utc_now()
    checklist: dict[str, dict] = {}
    raw = overrides or {}
    for item in SOP_ITEMS:
        k = item["key"]
        val = raw.get(k)
        if isinstance(val, dict):
            st = str(val.get("status") or "INCOMPLETE").strip().upper()
            if st not in SOP_STATUSES:
                raise UnderwritingError(f"SOP status for {k!r} must be one of {list(SOP_STATUSES)}")
            checklist[k] = {
                "status": st,
                "verified_by": str(val.get("verified_by") or (actor if st != "INCOMPLETE" else "")),
                "verified_at_utc": val.get("verified_at_utc") or (now if st != "INCOMPLETE" else None),
                "note": str(val.get("note") or "")[:300],
            }
        elif isinstance(val, bool):
            st = "VERIFIED" if val else "INCOMPLETE"
            checklist[k] = {
                "status": st,
                "verified_by": actor if val else "",
                "verified_at_utc": now if val else None,
                "note": "",
            }
        elif isinstance(val, str) and val.strip():
            st = val.strip().upper()
            if st not in SOP_STATUSES:
                raise UnderwritingError(f"SOP status for {k!r} must be one of {list(SOP_STATUSES)}")
            checklist[k] = {
                "status": st,
                "verified_by": actor if st != "INCOMPLETE" else "",
                "verified_at_utc": now if st != "INCOMPLETE" else None,
                "note": "",
            }
        else:
            checklist[k] = {
                "status": "INCOMPLETE",
                "verified_by": "",
                "verified_at_utc": None,
                "note": "",
            }
    return checklist


def evaluate_escalation(case: dict) -> dict:
    """Evaluate deterministic Senior Underwriter escalation triggers and SOP completion %."""
    checklist = case.get("sop_checklist") or {}
    verified = 0
    reasons: list[str] = []

    req_limit = float(case.get("requested_limit_zar") or 0.0)
    if req_limit >= SENIOR_AUTHORITY_LIMIT_ZAR:
        reasons.append(
            f"Requested limit {_r(req_limit)} meets/exceeds {_r(SENIOR_AUTHORITY_LIMIT_ZAR)} Senior Underwriter authority threshold"
        )

    for item in SOP_ITEMS:
        k = item["key"]
        entry = checklist.get(k) or {}
        st = str(entry.get("status") or "INCOMPLETE").upper()
        if st == "VERIFIED":
            verified += 1
        elif item["core"] and st in ("EXCEPTION", "INCOMPLETE"):
            reasons.append(f"Core SOP check '{item['label']}' is {st} — requires Senior Underwriter review")

    entity_type = str(case.get("entity_type") or "JURISTIC_PERSON").upper()
    turnover = float(case.get("annual_turnover_zar") or 0.0)
    nca_boundary = entity_type == "SOLE_PROPRIETOR" or turnover < NCA_TURNOVER_THRESHOLD_ZAR
    if nca_boundary:
        reasons.append(
            f"NCA s4(1) boundary check required ({entity_type}, annual turnover {_r(turnover)})"
        )

    return {
        "escalation_required": bool(reasons),
        "escalation_reasons": reasons,
        "sop_completion_pct": round((verified / len(SOP_ITEMS)) * 100.0, 1),
        "verified_count": verified,
        "total_sop_items": len(SOP_ITEMS),
        "nca_boundary_flag": nca_boundary,
    }


def _enrich_case(case: dict) -> dict:
    ev = evaluate_escalation(case)
    out = copy.deepcopy(case)
    out["sop_completion_pct"] = ev["sop_completion_pct"]
    out["verified_count"] = ev["verified_count"]
    out["total_sop_items"] = ev["total_sop_items"]
    out["nca_boundary_flag"] = ev["nca_boundary_flag"]
    # Preserve manual escalation flag if case was explicitly escalated
    if out.get("status") == "ESCALATED_SENIOR_UW" and not out.get("escalation_required"):
        out["escalation_required"] = True
    return out


def seed_default_cases() -> list[dict]:
    """Return 4 realistic synthetic white-label B2B Trade Credit buyer cases."""
    ts = "2026-12-10T08:30:00.000Z"
    all_verified = {item["key"]: {"status": "VERIFIED", "verified_by": "uw.analyst", "verified_at_utc": ts, "note": "Verified on file"} for item in SOP_ITEMS}

    # Case 1: Active Approved Limit (< R500k, all 6 verified)
    c1 = {
        "case_id": "UW-TC-001",
        "buyer_name": "Highveld Steel Fabrication (Pty) Ltd",
        "account_id": "TC-1001",
        "entity_type": "JURISTIC_PERSON",
        "annual_turnover_zar": 48_500_000.0,
        "requested_limit_zar": 380_000.0,
        "approved_limit_zar": 380_000.0,
        "credit_terms_days": 60,
        "insured_pct": 85.0,
        "sop_checklist": copy.deepcopy(all_verified),
        "underwriter_notes": "Audited AFS show 2.1x current ratio and clean bureau history. Approved within standard desk authority.",
        "escalation_required": False,
        "escalation_reasons": [],
        "status": "APPROVED_ACTIVE",
        "reviewed_by": "agent.thabo",
        "escalated_approved_by": "supervisor.lerato",
        "updated_at_utc": ts,
    }

    # Case 2: R750,000 limit awaiting Senior Underwriter escalation (high value + business plan review)
    c2_sop = copy.deepcopy(all_verified)
    c2_sop["business_plan_and_cashflow"] = {
        "status": "INCOMPLETE",
        "verified_by": "agent.thabo",
        "verified_at_utc": ts,
        "note": "Expansion capex cash-flow forecast requested; awaiting Senior Underwriter review.",
    }
    c2 = {
        "case_id": "UW-TC-002",
        "buyer_name": "Mpumalanga Mining Supplies (Pty) Ltd",
        "account_id": "TC-1002",
        "entity_type": "JURISTIC_PERSON",
        "annual_turnover_zar": 22_000_000.0,
        "requested_limit_zar": 750_000.0,
        "approved_limit_zar": 0.0,
        "credit_terms_days": 60,
        "insured_pct": 85.0,
        "sop_checklist": c2_sop,
        "underwriter_notes": "High-value R750k limit request exceeds standard R500k desk authority; cash-flow projection under review.",
        "escalation_required": True,
        "escalation_reasons": [],
        "status": "ESCALATED_SENIOR_UW",
        "reviewed_by": "agent.thabo",
        "escalated_approved_by": "",
        "updated_at_utc": "2026-12-12T10:15:00.000Z",
    }
    ev2 = evaluate_escalation(c2)
    c2["escalation_required"] = ev2["escalation_required"]
    c2["escalation_reasons"] = ev2["escalation_reasons"]

    # Case 3: Suspended limit linked to an active mitigation/claim file (TC-1003)
    c3 = {
        "case_id": "UW-TC-003",
        "buyer_name": "Coastal Packaging & Polymers (Pty) Ltd",
        "account_id": "TC-1003",
        "entity_type": "JURISTIC_PERSON",
        "annual_turnover_zar": 14_200_000.0,
        "requested_limit_zar": 620_000.0,
        "approved_limit_zar": 620_000.0,
        "credit_terms_days": 30,
        "insured_pct": 85.0,
        "sop_checklist": copy.deepcopy(all_verified),
        "underwriter_notes": "Credit limit suspended automatically after broken commercial promise & LOD + T+2 non-response; linked to active pre-claim mitigation file TC-1003.",
        "escalation_required": True,
        "escalation_reasons": [
            "Requested limit R620 000 meets/exceeds R500 000 Senior Underwriter authority threshold"
        ],
        "status": "LIMIT_SUSPENDED",
        "reviewed_by": "agent.thabo",
        "escalated_approved_by": "supervisor.lerato",
        "updated_at_utc": "2026-12-14T14:20:00.000Z",
    }

    # Case 4: Settled buyer awaiting human credit limit reinstatement (TC-1004)
    c4 = {
        "case_id": "UW-TC-004",
        "buyer_name": "Karoo Agro-Logistics (Pty) Ltd",
        "account_id": "TC-1004",
        "entity_type": "JURISTIC_PERSON",
        "annual_turnover_zar": 19_800_000.0,
        "requested_limit_zar": 420_000.0,
        "approved_limit_zar": 420_000.0,
        "credit_terms_days": 30,
        "insured_pct": 90.0,
        "sop_checklist": copy.deepcopy(all_verified),
        "underwriter_notes": "Full salvage settlement of R340 000 received and reserves released to R0. Ready for human Underwriter credit limit reinstatement & policyholder notice.",
        "escalation_required": False,
        "escalation_reasons": [],
        "status": "REINSTATEMENT_REVIEW",
        "reviewed_by": "agent.thabo",
        "escalated_approved_by": "",
        "updated_at_utc": "2026-12-15T11:45:00.000Z",
    }
    return [c1, c2, c3, c4]


class UnderwritingManager:
    """Thread-safe SQLite-backed Trade Credit Underwriting SOP & Escalation manager."""

    def __init__(self, storage, lock: threading.RLock | None = None):
        self._storage = storage
        self._lock = lock if lock is not None else threading.RLock()
        with self._lock:
            loaded = self._storage.load_underwriting_cases()
            if not loaded:
                seeded = seed_default_cases()
                for c in seeded:
                    self._storage.save_underwriting_case(c)
                loaded = seeded
            self._cases: dict[str, dict] = {c["case_id"]: c for c in loaded}

    def list_cases(self) -> dict:
        with self._lock:
            cases = [_enrich_case(c) for c in self._cases.values()]
        cases.sort(key=lambda x: x["case_id"])
        counts = {s: 0 for s in UW_STATUSES}
        total_approved = 0.0
        for c in cases:
            counts[c["status"]] = counts.get(c["status"], 0) + 1
            if c["status"] in ("APPROVED_ACTIVE", "CONDITIONAL_APPROVED"):
                total_approved += float(c.get("approved_limit_zar") or 0.0)
        return {
            "cases": cases,
            "summary": {
                "total": len(cases),
                "approved_active": counts["APPROVED_ACTIVE"],
                "conditional_approved": counts["CONDITIONAL_APPROVED"],
                "intake_review": counts["INTAKE_REVIEW"],
                "escalated_senior_uw": counts["ESCALATED_SENIOR_UW"],
                "limit_suspended": counts["LIMIT_SUSPENDED"],
                "reinstatement_review": counts["REINSTATEMENT_REVIEW"],
                "declined": counts["DECLINED"],
                "escalation_queue_count": sum(1 for c in cases if c["escalation_required"] and c["status"] in ("INTAKE_REVIEW", "ESCALATED_SENIOR_UW")),
                "total_approved_exposure_zar": round(total_approved, 2),
            },
            "sop_definitions": copy.deepcopy(SOP_ITEMS),
        }

    def get_case(self, case_id: str) -> dict | None:
        with self._lock:
            c = self._cases.get(case_id)
            return _enrich_case(c) if c else None

    def find_by_account(self, account_id: str) -> list[dict]:
        with self._lock:
            return [_enrich_case(c) for c in self._cases.values() if c["account_id"] == account_id]

    def create_case(self, payload: dict, actor: str = "agent.demo") -> dict:
        buyer_name = str(payload.get("buyer_name") or "").strip()
        if not buyer_name:
            raise UnderwritingError("buyer_name is required")
        account_id = str(payload.get("account_id") or "").strip() or f"TC-{secrets.token_hex(3).upper()}"
        entity_type = str(payload.get("entity_type") or "JURISTIC_PERSON").strip().upper()
        if entity_type not in ENTITY_TYPES:
            raise UnderwritingError(f"entity_type must be one of {list(ENTITY_TYPES)}")
        try:
            turnover = float(payload.get("annual_turnover_zar", 0.0))
            req_limit = float(payload.get("requested_limit_zar", 0.0))
            terms = int(payload.get("credit_terms_days", 30))
            insured_pct = float(payload.get("insured_pct", 85.0))
        except (TypeError, ValueError) as exc:
            raise UnderwritingError(f"Invalid numeric underwriting field: {exc}") from exc
        if req_limit <= 0:
            raise UnderwritingError("requested_limit_zar must be positive")
        if turnover < 0:
            raise UnderwritingError("annual_turnover_zar cannot be negative")
        if terms not in CREDIT_TERMS:
            raise UnderwritingError(f"credit_terms_days must be one of {list(CREDIT_TERMS)}")
        if not (0.0 < insured_pct <= 100.0):
            raise UnderwritingError("insured_pct must be between 1 and 100")

        now = _utc_now()
        checklist = build_default_checklist(payload.get("sop_checklist"), actor=actor, ts=now)
        with self._lock:
            case_id = str(payload.get("case_id") or "").strip()
            if not case_id:
                case_id = f"UW-TC-{len(self._cases) + 1:03d}"
                while case_id in self._cases:
                    case_id = f"UW-TC-{secrets.token_hex(3).upper()}"
            elif case_id in self._cases:
                raise UnderwritingError(f"Underwriting case {case_id!r} already exists")

            case = {
                "case_id": case_id,
                "buyer_name": buyer_name[:180],
                "account_id": account_id[:64],
                "entity_type": entity_type,
                "annual_turnover_zar": round(turnover, 2),
                "requested_limit_zar": round(req_limit, 2),
                "approved_limit_zar": 0.0,
                "credit_terms_days": terms,
                "insured_pct": round(insured_pct, 2),
                "sop_checklist": checklist,
                "underwriter_notes": str(payload.get("underwriter_notes") or "")[:1500],
                "escalation_required": False,
                "escalation_reasons": [],
                "status": "INTAKE_REVIEW",
                "reviewed_by": str(actor or "agent.demo"),
                "escalated_approved_by": "",
                "updated_at_utc": now,
            }
            ev = evaluate_escalation(case)
            case["escalation_required"] = ev["escalation_required"]
            case["escalation_reasons"] = ev["escalation_reasons"]
            if case["escalation_required"]:
                case["status"] = "ESCALATED_SENIOR_UW"

            self._cases[case_id] = case
            self._storage.save_underwriting_case(case)
            return _enrich_case(case)

    def update_sop(
        self,
        case_id: str,
        checklist_updates: dict | None,
        underwriter_notes: str | None,
        actor: str = "agent.demo",
    ) -> dict:
        with self._lock:
            case = self._cases.get(case_id)
            if not case:
                raise KeyError(case_id)
            now = _utc_now()
            cl = case["sop_checklist"]
            for k, val in (checklist_updates or {}).items():
                if k not in SOP_BY_KEY:
                    raise UnderwritingError(f"Unknown SOP checklist item {k!r}")
                if isinstance(val, dict):
                    st = str(val.get("status") or "INCOMPLETE").strip().upper()
                    note = str(val.get("note", cl[k].get("note", "")))[:300]
                elif isinstance(val, bool):
                    st = "VERIFIED" if val else "INCOMPLETE"
                    note = cl[k].get("note", "")
                else:
                    st = str(val or "INCOMPLETE").strip().upper()
                    note = cl[k].get("note", "")
                if st not in SOP_STATUSES:
                    raise UnderwritingError(f"Invalid SOP status {st!r}; expected {list(SOP_STATUSES)}")
                cl[k] = {
                    "status": st,
                    "verified_by": actor if st != "INCOMPLETE" else "",
                    "verified_at_utc": now if st != "INCOMPLETE" else None,
                    "note": note,
                }
            if underwriter_notes is not None:
                case["underwriter_notes"] = str(underwriter_notes)[:1500]
            case["reviewed_by"] = str(actor or case.get("reviewed_by") or "agent.demo")
            case["updated_at_utc"] = now

            ev = evaluate_escalation(case)
            case["escalation_required"] = ev["escalation_required"]
            case["escalation_reasons"] = ev["escalation_reasons"]
            if case["status"] in ("INTAKE_REVIEW", "ESCALATED_SENIOR_UW"):
                case["status"] = "ESCALATED_SENIOR_UW" if case["escalation_required"] else "INTAKE_REVIEW"

            self._storage.save_underwriting_case(case)
            return _enrich_case(case)

    def record_decision(
        self,
        case_id: str,
        decision: str,
        actor: str,
        actor_role: str | None = None,
        notes: str = "",
        approved_limit_zar: float | None = None,
    ) -> tuple[dict, str]:
        """Record an Underwriter / Senior Underwriter decision with Maker-Checker enforcement.

        Returns ``(enriched_case, audit_event_type)``.
        """
        dec = str(decision or "").strip().upper()
        if dec not in UW_DECISIONS:
            raise UnderwritingError(f"decision must be one of {list(UW_DECISIONS)}")

        with self._lock:
            case = self._cases.get(case_id)
            if not case:
                raise KeyError(case_id)

            ev = evaluate_escalation(case)
            is_escalated = bool(ev["escalation_required"] or case["escalation_required"] or case["status"] == "ESCALATED_SENIOR_UW")
            case["escalation_required"] = is_escalated
            case["escalation_reasons"] = ev["escalation_reasons"] or list(case.get("escalation_reasons") or [])

            if actor_role == "AUDITOR":
                raise UnderwritingAuthError("AUDITOR role is read-only and cannot record underwriting decisions")

            # Role & Maker-Checker enforcement
            if dec in ("APPROVE", "CONDITIONAL", "REINSTATE_LIMIT", "DECLINE"):
                if actor_role == "AGENT":
                    raise UnderwritingAuthError(
                        f"Role AGENT cannot perform {dec}; Senior Underwriter / APPROVER role is required"
                    )
                if is_escalated and dec in ("APPROVE", "CONDITIONAL", "REINSTATE_LIMIT"):
                    reviewer = str(case.get("reviewed_by") or "").strip().lower()
                    if reviewer and reviewer == str(actor or "").strip().lower():
                        raise UnderwritingMakerCheckerError(
                            "Maker-checker violation: Senior Underwriter approving an escalated underwriting case "
                            "must be distinct from the underwriter who reviewed or escalated it"
                        )

            now = _utc_now()
            clean_notes = str(notes or "").strip()[:1000]
            if clean_notes:
                prefix = f"[{now[:10]} {dec} by {actor}] "
                existing = case.get("underwriter_notes") or ""
                case["underwriter_notes"] = (existing + ("\n" if existing else "") + prefix + clean_notes)[-1500:]

            audit_event = "UW_DECISION_RECORDED"
            if dec == "ESCALATE":
                case["escalation_required"] = True
                reason = f"Manual escalation to Senior Underwriter by {actor}" + (f": {clean_notes}" if clean_notes else "")
                if reason not in case["escalation_reasons"]:
                    case["escalation_reasons"].append(reason)
                case["status"] = "ESCALATED_SENIOR_UW"
                case["reviewed_by"] = actor
                audit_event = "UW_ESCALATED"
            elif dec == "APPROVE":
                limit_val = float(approved_limit_zar) if approved_limit_zar is not None else float(case["requested_limit_zar"])
                if limit_val <= 0:
                    raise UnderwritingError("approved_limit_zar must be positive")
                case["approved_limit_zar"] = round(limit_val, 2)
                case["status"] = "APPROVED_ACTIVE"
                case["escalated_approved_by"] = actor
            elif dec == "CONDITIONAL":
                limit_val = float(approved_limit_zar) if approved_limit_zar is not None else round(float(case["requested_limit_zar"]) * 0.75, 2)
                if limit_val <= 0:
                    raise UnderwritingError("approved_limit_zar must be positive")
                case["approved_limit_zar"] = round(limit_val, 2)
                case["status"] = "CONDITIONAL_APPROVED"
                case["escalated_approved_by"] = actor
            elif dec == "SUSPEND_LIMIT":
                case["status"] = "LIMIT_SUSPENDED"
                audit_event = "UW_LIMIT_SUSPENDED"
            elif dec == "REINSTATE_LIMIT":
                limit_val = (
                    float(approved_limit_zar)
                    if approved_limit_zar is not None
                    else float(case["approved_limit_zar"] or case["requested_limit_zar"])
                )
                case["approved_limit_zar"] = round(limit_val, 2)
                case["status"] = "APPROVED_ACTIVE"
                case["escalated_approved_by"] = actor
                audit_event = "UW_LIMIT_REINSTATED"
            elif dec == "DECLINE":
                case["approved_limit_zar"] = 0.0
                case["status"] = "DECLINED"
                case["escalated_approved_by"] = actor

            case["updated_at_utc"] = now
            self._storage.save_underwriting_case(case)
            return _enrich_case(case), audit_event

    def suspend_for_account(self, account_id: str, reason: str, actor: str = "system") -> list[dict]:
        """Closed-loop hook: move active/conditional underwriting cases for a buyer to LIMIT_SUSPENDED."""
        updated: list[dict] = []
        now = _utc_now()
        with self._lock:
            for case in self._cases.values():
                if case["account_id"] != account_id:
                    continue
                if case["status"] in ("APPROVED_ACTIVE", "CONDITIONAL_APPROVED", "INTAKE_REVIEW", "ESCALATED_SENIOR_UW"):
                    case["status"] = "LIMIT_SUSPENDED"
                    note = f"[{now[:10]} LIMIT_ALERT by {actor}] {reason}"
                    existing = case.get("underwriter_notes") or ""
                    case["underwriter_notes"] = (existing + ("\n" if existing else "") + note)[-1500:]
                    case["updated_at_utc"] = now
                    self._storage.save_underwriting_case(case)
                    updated.append(_enrich_case(case))
        return updated

    def move_suspended_to_reinstatement(self, account_id: str, reason: str, actor: str = "system") -> list[dict]:
        """Closed-loop hook: move LIMIT_SUSPENDED cases for a settled buyer to REINSTATEMENT_REVIEW."""
        updated: list[dict] = []
        now = _utc_now()
        with self._lock:
            for case in self._cases.values():
                if case["account_id"] != account_id:
                    continue
                if case["status"] == "LIMIT_SUSPENDED":
                    case["status"] = "REINSTATEMENT_REVIEW"
                    note = f"[{now[:10]} SETTLEMENT_TRIGGER by {actor}] {reason}"
                    existing = case.get("underwriter_notes") or ""
                    case["underwriter_notes"] = (existing + ("\n" if existing else "") + note)[-1500:]
                    case["updated_at_utc"] = now
                    self._storage.save_underwriting_case(case)
                    updated.append(_enrich_case(case))
        return updated

