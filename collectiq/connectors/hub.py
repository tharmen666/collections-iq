"""Universal 8-Connector Enterprise Hub (Python stdlib only, strictly white-label).

Preserves existing SAP S/4HANA FI-CA and FSCM adapters in ``collectiq.connectors.sap``
and unifies eight enterprise adapter classes behind a single dry-run & sync contract:
  1. sap_fica                     SAP S/4HANA Contract AR/AP (verified existing)
  2. sap_fscm                     SAP S/4HANA Collections & Dispute Management (verified existing)
  3. collections_core_adapter     Retail & DCA collections core systems
  4. legal_matter_adapter         Panel attorney litigation & practice management
  5. credit_insurance_core_adapter Trade credit underwriting, policy & claims ERPs
  6. dialer_telephony_adapter     Predictive / progressive / preview dialers
  7. payment_mandate_adapter      Authenticated debit mandates & instant EFT rails
  8. bureau_trace_adapter         Credit bureaus, telco reachability & CIPC registry APIs
"""
from __future__ import annotations

import copy
import hashlib
import json
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .. import data, engine, governance, guardrails, ingest, policy as compliance, sox
from . import sap

ADAPTER_ORDER = (
    "sap_fica",
    "sap_fscm",
    "collections_core_adapter",
    "legal_matter_adapter",
    "credit_insurance_core_adapter",
    "dialer_telephony_adapter",
    "payment_mandate_adapter",
    "bureau_trace_adapter",
)


class HubConnectorError(ValueError):
    """Raised when a connector hub request or payload fails validation."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4).upper()}"


def _sha256_obj(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    return float(val)


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    return int(round(float(val)))


def _safe_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes", "y", "x")


def _mask_name(name: str, account_id: str, mask_pii: bool) -> str:
    if not mask_pii:
        return guardrails.redact(str(name or account_id))[:120]
    return ingest.pseudonymise_name(str(name or account_id), account_id)


def sample_payloads(today: date | None = None) -> dict[str, dict]:
    """Return deterministic white-label sample payloads for all 8 enterprise adapters."""
    t = today or date.today()
    sap_samples = sap.get_sample_sap_payloads(today=t)
    return {
        "sap_fica": sap_samples["sap_fica"],
        "sap_fscm": sap_samples["sap_fscm"],
        "collections_core_adapter": {
            "mask_pii": True,
            "records": [
                {
                    "account_ref": "CORE-7001",
                    "debtor_name": "Bongani Zulu",
                    "product": "PL",
                    "balance": 54200.0,
                    "arrears": 4800.0,
                    "instalment": 2400.0,
                    "dpd": 49,
                    "last_payment_days": 52,
                    "monthly_income": 18200.0,
                    "salary_day": 25,
                    "broken_promises": 1,
                    "payments_6m": 4,
                    "contact_rate": 0.64,
                    "digital_engaged": True,
                    "payment_plan_active": False,
                    "occupancy_pct": 82.5,
                    "legal_rep_notified": False,
                    "consent": {"sms": True, "whatsapp": True, "email": True},
                },
                {
                    "account_ref": "CORE-7002",
                    "debtor_name": "Chantel Petersen",
                    "product": "CC",
                    "balance": 31800.0,
                    "arrears": 6360.0,
                    "instalment": 1590.0,
                    "dpd": 94,
                    "last_payment_days": 98,
                    "monthly_income": 14600.0,
                    "salary_day": 26,
                    "broken_promises": 2,
                    "payments_6m": 2,
                    "contact_rate": 0.41,
                    "digital_engaged": False,
                    "payment_plan_active": False,
                    "occupancy_pct": 80.1,
                    "legal_rep_notified": True,
                    "consent": {"sms": True, "whatsapp": False, "email": True},
                },
            ],
        },
        "legal_matter_adapter": {
            "direction": "BIDIRECTIONAL",
            "records": [
                {
                    "account_id": "TC-1003",
                    "matter_number": "MAT-2026-88412",
                    "panel_id": "PNL-ATT-01",
                    "assigned_firm": "Panel Attorney A",
                    "action": "OUTBOUND_LIAISON_PACK",
                    "stage": "SUMMONS_DRAFTED",
                    "summons_issued": False,
                    "judgment_granted": False,
                    "note": "R500k+ Attorney Liaison pack transmitted with SHA-256 verification.",
                },
                {
                    "account_id": "TC-1005",
                    "matter_number": "MAT-2026-88455",
                    "panel_id": "PNL-ATT-02",
                    "assigned_firm": "Panel Attorney B",
                    "action": "INBOUND_STATUS_UPDATE",
                    "stage": "SUMMONS_ISSUED",
                    "summons_issued": True,
                    "judgment_granted": False,
                    "note": "Combined summons issued; awaiting dies induciae window.",
                },
            ],
        },
        "credit_insurance_core_adapter": {
            "records": [
                {
                    "account_id": "TC-1006",
                    "buyer_name": "Gauteng Precision Tooling (Pty) Ltd",
                    "policy_ref": "POL-TC-2026-106",
                    "entity_type": "JURISTIC_PERSON",
                    "annual_turnover_zar": 11_400_000.0,
                    "credit_limit_zar": 350_000.0,
                    "insured_pct": 85.0,
                    "reserve_zar": 182_750.0,
                    "event_action": "RESERVE_UPDATE",
                    "note": "Insurer ERP reserve endorsement synchronized.",
                },
                {
                    "account_id": "TC-1099",
                    "buyer_name": "Limpopo Solar Components (Pty) Ltd",
                    "policy_ref": "POL-TC-2026-199",
                    "entity_type": "JURISTIC_PERSON",
                    "annual_turnover_zar": 16_800_000.0,
                    "credit_limit_zar": 420_000.0,
                    "insured_pct": 85.0,
                    "reserve_zar": 0.0,
                    "event_action": "LIMIT_ISSUED",
                    "note": "New insured buyer limit synced from Credit Insurance Core ERP.",
                },
            ],
        },
        "dialer_telephony_adapter": {
            "mode": "PROGRESSIVE",
            "scheduled_at": datetime(t.year, t.month, t.day, 10, 0).isoformat(),
            "occupancy_pct": 83.4,
            "records": [
                {"account_id": "CORE-7001", "campaign": "EARLY_SOFT_CALL", "phone_masked": "+27 82 *** 4410"},
                {"account_id": "CORE-7002", "campaign": "LATE_OUTBOUND", "phone_masked": "+27 83 *** 9921"},
                {"account_id": "ACC150000", "campaign": "EARLY_SOFT_CALL", "phone_masked": "+27 84 *** 1188"},
            ],
        },
        "payment_mandate_adapter": {
            "records": [
                {
                    "account_id": "TC-1003",
                    "payment_ref": "PAY-EFT-2026-5501",
                    "rail": "INSTANT_EFT",
                    "direction": "INBOUND_SETTLED",
                    "status": "SETTLED",
                    "amount_zar": 125_000.0,
                    "settlement_date": t.isoformat(),
                    "release_reserve": False,
                    "note": "Part-settlement EFT cleared against pre-claim reserve.",
                },
                {
                    "account_id": "ACC150001",
                    "payment_ref": "MND-2026-9902",
                    "rail": "AUTHENTICATED_DEBIT_MANDATE",
                    "direction": "OUTBOUND_MANDATE",
                    "status": "MANDATE_REGISTERED",
                    "amount_zar": 1500.0,
                    "settlement_date": (t + timedelta(days=5)).isoformat(),
                    "note": "Authenticated debit mandate linked to active PTP.",
                },
            ],
        },
        "bureau_trace_adapter": {
            "records": [
                {
                    "account_id": "ACC150002",
                    "trace_type": "PRE_90D_ANTI_ROLL",
                    "reachability_score": 0.78,
                    "verified_channel": "SMS_MOBILE",
                    "cipc_status": None,
                    "popia_basis": "s11(1)(b) contract performance",
                },
                {
                    "account_id": "TC-1001",
                    "trace_type": "CIPC_UNDERWRITING_CHECK",
                    "reachability_score": 0.94,
                    "verified_channel": "BUSINESS_EMAIL",
                    "cipc_status": "IN_BUSINESS",
                    "popia_basis": "B2B juristic verification",
                },
            ],
        },
    }


ADAPTER_CATALOG: list[dict] = [
    {
        "adapter_id": "sap_fica",
        "name": "SAP FI-CA",
        "category": "ERP / Contract AR-AP",
        "direction": "Bidirectional",
        "status": "VERIFIED_EXISTING",
        "badge": "Verified SAP",
        "accent": "emerald",
        "protocol": "OData / REST JSON",
        "description": "SAP S/4HANA Contract Accounts Receivable & Payable: open items, collection locks (DR/DE/IN/DI/HD), and priority writeback.",
        "schema_fields": ["BusinessPartner", "ContractAccount", "OpenItems[]", "CollectionLockReason", "S129SentDate", "ConsentFlags"],
        "outbound_events": ["PLUGIN_SYNC", "HITL_APPROVED", "CONDUCT_SIGNAL"],
    },
    {
        "adapter_id": "sap_fscm",
        "name": "SAP FSCM",
        "category": "ERP / Collections & Dispute",
        "direction": "Bidirectional",
        "status": "VERIFIED_EXISTING",
        "badge": "Verified SAP",
        "accent": "teal",
        "protocol": "OData / REST JSON",
        "description": "SAP S/4HANA Collections & Dispute Management: worklists, promises, dispute cases, and signed OData webhooks.",
        "schema_fields": ["BusinessPartner", "CollectionSegment", "OverdueAmount", "DaysOverdue", "DisputeCaseExists", "BrokenPromisesCount"],
        "outbound_events": ["PLUGIN_SYNC", "DISPUTE_DETECTED", "PTP_CREATED"],
    },
    {
        "adapter_id": "collections_core_adapter",
        "name": "Collections Core",
        "category": "Retail & DCA Core Ledger",
        "direction": "Bidirectional",
        "status": "ACTIVE",
        "badge": "v1.4 Adapter",
        "accent": "cobalt",
        "protocol": "REST JSON / Batch",
        "description": "Retail & external DCA collections core systems: debtor ledgers, payment plans, promises, occupancy & CFDC legal-rep flags.",
        "schema_fields": ["account_ref", "debtor_name", "balance", "arrears", "dpd", "payment_plan_active", "broken_promises", "legal_rep_notified"],
        "outbound_events": ["CONNECTOR_HUB_SYNC", "PTP_CREATED"],
    },
    {
        "adapter_id": "legal_matter_adapter",
        "name": "Legal Matter / Attorney",
        "category": "Litigation & Practice Mgmt",
        "direction": "Bidirectional",
        "status": "ACTIVE",
        "badge": "v1.4 Adapter",
        "accent": "violet",
        "protocol": "REST JSON / Pack Bundle",
        "description": "Panel attorney litigation systems: outbound R500k+ Attorney Liaison packs with SHA-256 receipts; inbound matter numbers, summons & judgments.",
        "schema_fields": ["account_id", "matter_number", "panel_id", "assigned_firm", "action", "stage", "summons_issued", "judgment_granted"],
        "outbound_events": ["CONNECTOR_HUB_SYNC", "HITL_APPROVED"],
    },
    {
        "adapter_id": "credit_insurance_core_adapter",
        "name": "Credit Insurance Core",
        "category": "Underwriting & Claims ERP",
        "direction": "Bidirectional",
        "status": "ACTIVE",
        "badge": "v1.4 Adapter",
        "accent": "indigo",
        "protocol": "REST JSON / Signed Webhooks",
        "description": "Trade credit underwriting, policy & claims ERPs: inbound buyer limits, policies & claims; outbound limit-alert, reserve & reinstatement webhooks.",
        "schema_fields": ["account_id", "buyer_name", "policy_ref", "credit_limit_zar", "insured_pct", "reserve_zar", "event_action"],
        "outbound_events": ["UNDERWRITING_LIMIT_ALERT", "RESERVE_ADJUSTED", "UW_LIMIT_REINSTATED"],
    },
    {
        "adapter_id": "dialer_telephony_adapter",
        "name": "Predictive Dialer",
        "category": "Telephony & Voice Pacing",
        "direction": "Bidirectional",
        "status": "UNIFIED",
        "badge": "Unified",
        "accent": "amber",
        "protocol": "REST JSON / Screen-Pop",
        "description": "Predictive, progressive & preview dialers: pre-dial statutory scrub, DIALER_SUPPRESS_DNC, screen-pops & occupancy pacing.",
        "schema_fields": ["mode", "scheduled_at", "occupancy_pct", "records[].account_id", "records[].campaign"],
        "outbound_events": ["CONNECTOR_HUB_SYNC"],
    },
    {
        "adapter_id": "payment_mandate_adapter",
        "name": "Payment / Mandate Rail",
        "category": "Debit Mandates & Instant EFT",
        "direction": "Bidirectional",
        "status": "ACTIVE",
        "badge": "v1.4 Adapter",
        "accent": "rose",
        "protocol": "ISO-Style REST / Callback",
        "description": "Authenticated debit mandates & instant EFT rails: outbound PTP/AOD mandates; inbound settled payments updating balances, targets, SOX diffs & reserves.",
        "schema_fields": ["account_id", "payment_ref", "rail", "direction", "status", "amount_zar", "settlement_date"],
        "outbound_events": ["RESERVE_ADJUSTED", "MITIGATION_SETTLED", "CONNECTOR_HUB_SYNC"],
    },
    {
        "adapter_id": "bureau_trace_adapter",
        "name": "Bureau & CIPC Trace",
        "category": "Bureau, Telco & Registry",
        "direction": "Bidirectional",
        "status": "UNIFIED",
        "badge": "Unified",
        "accent": "cyan",
        "protocol": "REST JSON (POPIA Logged)",
        "description": "Credit bureaus, telco reachability & CIPC company registry APIs: pre-90d anti-roll trace waterfall & underwriting checks under POPIA/ISO 27701 logging.",
        "schema_fields": ["account_id", "trace_type", "reachability_score", "verified_channel", "cipc_status", "popia_basis"],
        "outbound_events": ["CONNECTOR_HUB_SYNC"],
    },
]
ADAPTER_BY_ID = {a["adapter_id"]: a for a in ADAPTER_CATALOG}


def _map_collections_core_record(rec: dict, mask_pii: bool) -> dict:
    acc_id = str(rec.get("account_ref") or rec.get("account_id") or "").strip()
    if not acc_id:
        raise HubConnectorError("collections_core_adapter record missing account_ref / account_id")
    prod = str(rec.get("product") or "PL").strip().upper()
    if prod not in data.PRODUCTS:
        prod = "PL"
    balance = max(0.0, _safe_float(rec.get("balance"), 0.0))
    arrears = max(0.0, min(balance or 1e9, _safe_float(rec.get("arrears"), 0.0)))
    inst = max(100.0, _safe_float(rec.get("instalment"), max(arrears / 2.0, 500.0)))
    income = max(1500.0, _safe_float(rec.get("monthly_income"), inst * 4.0))
    dpd = max(0, _safe_int(rec.get("dpd"), 30))
    consent_raw = rec.get("consent") if isinstance(rec.get("consent"), dict) else {}
    flags = {
        "debt_review": _safe_bool(rec.get("debt_review"), False),
        "deceased": _safe_bool(rec.get("deceased"), False),
        "sequestration": _safe_bool(rec.get("sequestration"), False),
        "disputed": _safe_bool(rec.get("disputed"), False),
        "hardship": _safe_bool(rec.get("hardship"), False),
        "legal_rep_notified": _safe_bool(rec.get("legal_rep_notified"), False),
    }
    return {
        "account_id": acc_id,
        "customer_name": _mask_name(str(rec.get("debtor_name") or rec.get("customer_name") or acc_id), acc_id, mask_pii),
        "product": prod,
        "product_name": data.PRODUCTS[prod],
        "secured": prod in data.SECURED,
        "balance": round(balance, 2),
        "instalment": round(inst, 2),
        "arrears": round(arrears, 2),
        "dpd": dpd,
        "segment": "Recoveries" if dpd > 180 else "Collections",
        "monthly_income": round(income, 2),
        "affordability": round(min(0.95, inst / income), 3),
        "payments_6m": max(0, min(6, _safe_int(rec.get("payments_6m"), 3))),
        "broken_ptp": max(0, _safe_int(rec.get("broken_promises", rec.get("broken_ptp")), 0)),
        "contact_rate": round(max(0.01, min(0.99, _safe_float(rec.get("contact_rate"), 0.5))), 3),
        "digital_engaged": _safe_bool(rec.get("digital_engaged"), True),
        "months_on_book": max(1, _safe_int(rec.get("months_on_book"), 24)),
        "last_payment_days": max(0, _safe_int(rec.get("last_payment_days"), dpd + 5)),
        "salary_day": max(1, min(28, _safe_int(rec.get("salary_day"), 25))),
        "contacts_7d": max(0, _safe_int(rec.get("contacts_7d"), 0)),
        "consent": {
            "sms": _safe_bool(consent_raw.get("sms"), True),
            "whatsapp": _safe_bool(consent_raw.get("whatsapp"), True),
            "email": _safe_bool(consent_raw.get("email"), True),
        },
        "flags": flags,
        "legal_rep_notified": flags["legal_rep_notified"],
        "s129_sent": _safe_bool(rec.get("s129_sent"), False),
        "s129_days_ago": rec.get("s129_days_ago"),
        "external_meta": {
            "source": "collections_core_adapter",
            "business_partner": acc_id,
            "contract_account": acc_id,
            "payment_plan_active": _safe_bool(rec.get("payment_plan_active"), False),
            "occupancy_pct": _safe_float(rec.get("occupancy_pct"), 80.0),
        },
    }


def _resolve_payload(adapter_id: str, payload: dict | None) -> dict:
    if adapter_id not in ADAPTER_BY_ID:
        raise HubConnectorError(f"Unknown adapter_id {adapter_id!r}; expected one of {list(ADAPTER_ORDER)}")
    if not payload or payload.get("use_sample") or (
        "accounts" not in payload and "records" not in payload and adapter_id in ("sap_fica", "sap_fscm")
    ):
        if not payload or payload.get("use_sample"):
            return sample_payloads()[adapter_id]
    return payload


def _log_sync(pf, adapter_id: str, mode: str, count: int, status: str, payload_sha: str, audit_hash: str, actor: str, summary_obj: dict) -> None:
    pf.storage.execute_write(
        """
        INSERT INTO connector_sync_logs
            (sync_id, adapter_id, mode, record_count, status, payload_sha256, audit_hash, actor, summary_json, timestamp_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (_new_id("SYNC"), adapter_id, mode, int(count), status, payload_sha, audit_hash, actor, json.dumps(summary_obj, default=str)[:4000], _utc_now()),
    )


def get_hub_overview(pf) -> dict:
    """Return all 8 enterprise adapters with health, schemas, samples, sync counts, and recent logs."""
    samples = sample_payloads()
    with pf.lock:
        counts_rows = pf.storage.query_all(
            """
            SELECT adapter_id, mode, COUNT(*) AS cnt, MAX(timestamp_utc) AS last_ts
            FROM connector_sync_logs
            GROUP BY adapter_id, mode
            """
        )
        recent = pf.storage.query_all(
            "SELECT * FROM connector_sync_logs ORDER BY timestamp_utc DESC LIMIT 20"
        )
        sap_ext_count = len(pf.synced_external)
        wh_count = len(pf.webhooks.list_subscribers(include_secret=False))
    stats_map: dict[str, dict] = {}
    for r in counts_rows:
        st = stats_map.setdefault(r["adapter_id"], {"sync_count": 0, "dry_run_count": 0, "last_sync_utc": None})
        if r["mode"] == "SYNC":
            st["sync_count"] += int(r["cnt"])
        else:
            st["dry_run_count"] += int(r["cnt"])
        if r["last_ts"] and (not st["last_sync_utc"] or r["last_ts"] > st["last_sync_utc"]):
            st["last_sync_utc"] = r["last_ts"]

    for rec in recent:
        rec["summary"] = json.loads(rec.pop("summary_json", "{}") or "{}")

    adapters = []
    for aid in ADAPTER_ORDER:
        meta = copy.deepcopy(ADAPTER_BY_ID[aid])
        st = stats_map.get(aid, {"sync_count": 0, "dry_run_count": 0, "last_sync_utc": None})
        meta["health"] = "HEALTHY_OFFLINE_READY"
        meta["sync_count"] = st["sync_count"]
        meta["dry_run_count"] = st["dry_run_count"]
        meta["last_sync_utc"] = st["last_sync_utc"]
        meta["sample_payload"] = samples[aid]
        adapters.append(meta)

    return {
        "hub_version": "1.4",
        "adapter_count": len(adapters),
        "sap_readiness": {
            "sap_fica_ready": True,
            "sap_fscm_ready": True,
            "sap_odata_webhooks_ready": True,
            "synced_external_accounts": sap_ext_count,
            "webhook_subscribers": wh_count,
        },
        "adapters": adapters,
        "recent_logs": recent,
    }


def dry_run_adapter(pf, adapter_id: str, payload: dict | None, actor: str = "system") -> dict:
    """Zero-mutation schema & compliance validation preview for any of the 8 adapters."""
    body = _resolve_payload(adapter_id, payload)
    payload_sha = _sha256_obj(body)
    now = datetime.now()
    today = now.date()
    mask_pii = bool(body.get("mask_pii", True))
    preview: list[dict] = []
    warnings: list[str] = []
    blocked = 0

    if adapter_id in ("sap_fica", "sap_fscm"):
        raw_accs = body.get("accounts")
        try:
            mapped = sap.map_inbound_batch(adapter_id, raw_accs, mask_pii=mask_pii)
        except sap.ConnectorError as exc:
            raise HubConnectorError(str(exc)) from exc
        for acc in mapped:
            verdict = compliance.evaluate(acc, today, pf.policy)
            if verdict["hard_stop"]:
                blocked += 1
            preview.append({
                "account_id": acc["account_id"],
                "customer_name": acc["customer_name"],
                "balance": acc["balance"],
                "arrears": acc["arrears"],
                "dpd": acc["dpd"],
                "statutory_status": "HARD_STOP" if verdict["hard_stop"] else ("CONSTRAINED" if verdict["blocked"] else "CLEAR"),
                "hard_stop": verdict["hard_stop"],
            })

    elif adapter_id == "collections_core_adapter":
        recs = body.get("records")
        if not isinstance(recs, list) or not recs:
            raise HubConnectorError("collections_core_adapter requires a non-empty 'records' array")
        for r in recs:
            acc = _map_collections_core_record(r, mask_pii)
            verdict = compliance.evaluate(acc, today, pf.policy)
            if verdict["hard_stop"]:
                blocked += 1
            preview.append({
                "account_id": acc["account_id"],
                "customer_name": acc["customer_name"],
                "balance": acc["balance"],
                "arrears": acc["arrears"],
                "dpd": acc["dpd"],
                "statutory_status": "HARD_STOP" if verdict["hard_stop"] else "CLEAR",
                "hard_stop": verdict["hard_stop"],
            })

    elif adapter_id == "legal_matter_adapter":
        recs = body.get("records")
        if not isinstance(recs, list) or not recs:
            raise HubConnectorError("legal_matter_adapter requires a non-empty 'records' array")
        for r in recs:
            acc_id = str(r.get("account_id") or "").strip()
            if not acc_id:
                raise HubConnectorError("legal_matter_adapter record missing account_id")
            panel_ok = True
            panel_err = None
            try:
                pf.governance.check_panel_fitness(
                    panel_id=r.get("panel_id"),
                    panel_name=r.get("assigned_firm"),
                    today=today,
                )
            except governance.PanelComplianceError as exc:
                panel_ok = False
                panel_err = str(exc)
                blocked += 1
            preview.append({
                "account_id": acc_id,
                "matter_number": str(r.get("matter_number") or "PENDING"),
                "action": str(r.get("action") or "INBOUND_STATUS_UPDATE"),
                "stage": str(r.get("stage") or "OPEN"),
                "panel_compliant": panel_ok,
                "panel_error": panel_err,
            })

    elif adapter_id == "credit_insurance_core_adapter":
        recs = body.get("records")
        if not isinstance(recs, list) or not recs:
            raise HubConnectorError("credit_insurance_core_adapter requires a non-empty 'records' array")
        for r in recs:
            acc_id = str(r.get("account_id") or "").strip()
            if not acc_id:
                raise HubConnectorError("credit_insurance_core_adapter record missing account_id")
            existing = pf.tradecredit.get_account(acc_id)
            prev_res = float(existing.get("reserve_zar") or 0.0) if existing else 0.0
            new_res = _safe_float(r.get("reserve_zar"), prev_res)
            preview.append({
                "account_id": acc_id,
                "buyer_name": str(r.get("buyer_name") or (existing or {}).get("customer_name") or acc_id),
                "event_action": str(r.get("event_action") or "RESERVE_UPDATE"),
                "credit_limit_zar": _safe_float(r.get("credit_limit_zar"), (existing or {}).get("credit_limit_zar", 0.0)),
                "previous_reserve_zar": prev_res,
                "new_reserve_zar": new_res,
                "reserve_delta_zar": round(new_res - prev_res, 2),
                "exists": existing is not None,
            })

    elif adapter_id == "dialer_telephony_adapter":
        recs = body.get("records")
        if not isinstance(recs, list) or not recs:
            raise HubConnectorError("dialer_telephony_adapter requires a non-empty 'records' array")
        sched_raw = body.get("scheduled_at")
        try:
            sched_dt = datetime.fromisoformat(str(sched_raw)) if sched_raw else now
        except ValueError:
            sched_dt = now
        in_win = compliance.in_contact_window(sched_dt, pf.policy)
        for r in recs:
            acc_id = str(r.get("account_id") or "").strip()
            acc, dec = pf._lookup_account(acc_id)
            if not acc:
                blocked += 1
                preview.append({"account_id": acc_id, "dialer_action": "DIALER_SUPPRESS_DNC", "reason": "Account not found"})
                continue
            verdict = compliance.evaluate(acc, sched_dt.date(), pf.policy) if acc.get("desk") != "TRADE_CREDIT" else {"hard_stop": None, "blocked": {}}
            if verdict["hard_stop"]:
                blocked += 1
                preview.append({"account_id": acc_id, "dialer_action": "DIALER_SUPPRESS_DNC", "reason": verdict["hard_stop"]["reason"]})
            elif "call" in verdict["blocked"]:
                blocked += 1
                preview.append({"account_id": acc_id, "dialer_action": "DIALER_SUPPRESS_DNC", "reason": verdict["blocked"]["call"]})
            elif not in_win:
                blocked += 1
                preview.append({"account_id": acc_id, "dialer_action": "DIALER_SUPPRESS_DNC", "reason": "Outside statutory contact window (Mon-Sat 08:00-20:00, excl. SA public holidays)"})
            else:
                preview.append({"account_id": acc_id, "dialer_action": "DIALER_READY", "campaign": r.get("campaign"), "p_pay": (dec or {}).get("p_pay")})

    elif adapter_id == "payment_mandate_adapter":
        recs = body.get("records")
        if not isinstance(recs, list) or not recs:
            raise HubConnectorError("payment_mandate_adapter requires a non-empty 'records' array")
        for r in recs:
            acc_id = str(r.get("account_id") or "").strip()
            amt = _safe_float(r.get("amount_zar"), 0.0)
            if not acc_id or amt <= 0:
                raise HubConnectorError("payment_mandate_adapter record requires account_id and positive amount_zar")
            pk = sox.extract_period_key(r) or sox.extract_period_key(body) or sox.current_period_key()
            sealed = pf.sox.is_period_sealed(pk)
            if sealed:
                blocked += 1
                warnings.append(f"Period {pk} is SEALED under SOX-CLOSE-01 for {acc_id}")
            preview.append({
                "account_id": acc_id,
                "payment_ref": str(r.get("payment_ref") or _new_id("PAY")),
                "status": str(r.get("status") or "SETTLED").upper(),
                "amount_zar": round(amt, 2),
                "accounting_period": pk,
                "period_sealed": sealed,
            })

    elif adapter_id == "bureau_trace_adapter":
        recs = body.get("records")
        if not isinstance(recs, list) or not recs:
            raise HubConnectorError("bureau_trace_adapter requires a non-empty 'records' array")
        for r in recs:
            acc_id = str(r.get("account_id") or "").strip()
            if not acc_id:
                raise HubConnectorError("bureau_trace_adapter record missing account_id")
            preview.append({
                "account_id": acc_id,
                "trace_type": str(r.get("trace_type") or "PRE_90D_ANTI_ROLL"),
                "reachability_score": round(_safe_float(r.get("reachability_score"), 0.5), 2),
                "cipc_status": r.get("cipc_status"),
                "popia_logged": True,
            })

    return {
        "ok": True,
        "adapter_id": adapter_id,
        "mode": "DRY_RUN",
        "mutated": False,
        "valid_count": len(preview),
        "blocked_count": blocked,
        "warnings": warnings,
        "payload_sha256": payload_sha,
        "preview_records": preview,
        "actor": actor,
        "timestamp_utc": _utc_now(),
    }


def sync_adapter(pf, adapter_id: str, payload: dict | None, actor: str = "hub.api") -> dict:
    """Execute canonical ingestion, statutory gates, SOX diffs, and SHA-256 audit logging."""
    body = _resolve_payload(adapter_id, payload)
    dry = dry_run_adapter(pf, adapter_id, body, actor=actor)
    payload_sha = dry["payload_sha256"]
    mask_pii = bool(body.get("mask_pii", True))
    now_dt = datetime.now()
    today = now_dt.date()
    writebacks: list[dict] = []
    sox_events: list[dict] = []
    webhooks_to_emit: list[tuple[str, dict, str | None]] = []

    if adapter_id in ("sap_fica", "sap_fscm"):
        sap_res = pf.sync_plugin_accounts(
            source=adapter_id,
            raw_accounts=body.get("accounts"),
            mask_pii=mask_pii,
            payload_sha256=payload_sha,
            actor=actor,
        )
        with pf.lock:
            rec = pf.audit.append(
                "CONNECTOR_HUB_SYNC",
                actor,
                {"adapter_id": adapter_id, "record_count": sap_res["synced_count"], "payload_sha256": payload_sha},
            )
            _log_sync(pf, adapter_id, "SYNC", sap_res["synced_count"], "OK", payload_sha, rec["record_hash"], actor,
                      {"synced_count": sap_res["synced_count"]})
        return {
            "ok": True,
            "adapter_id": adapter_id,
            "mode": "SYNC",
            "synced_count": sap_res["synced_count"],
            "payload_sha256": payload_sha,
            "writebacks": sap_res["sap_writeback"],
            "sox_events": [],
            "receipt": {"seq": rec["seq"], "record_hash": rec["record_hash"], "prev_hash": rec["prev_hash"], "timestamp_utc": rec["timestamp_utc"]},
        }

    with pf.lock:
        if adapter_id == "collections_core_adapter":
            recs = body["records"]
            existing_idx = {a["account_id"]: i for i, a in enumerate(pf.accounts)}
            mapped = []
            for r in recs:
                acc = _map_collections_core_record(r, mask_pii)
                aid = acc["account_id"]
                pf.synced_external[aid] = acc
                if aid in existing_idx:
                    pf.accounts[existing_idx[aid]] = acc
                else:
                    existing_idx[aid] = len(pf.accounts)
                    pf.accounts.append(acc)
                mapped.append(acc)
            pf.storage.set_state("synced_external_accounts", pf.synced_external)
            pf._recompute_scores()
            pf.as_of = now_dt
            pf.sim = engine.simulate(pf.accounts, pf.scores, pf.explanations, now_dt, pf.policy)
            pf.decisions = {d["account_id"]: d for d in pf.sim["decisions"]}
            for acc in mapped:
                dec = pf.decisions[acc["account_id"]]
                writebacks.append({
                    "account_ref": acc["account_id"],
                    "customer_name": acc["customer_name"],
                    "statutory_status": "HARD_STOP" if dec["hard_stop"] else "CLEAR",
                    "hard_stop_reason": dec["hard_stop"]["reason"] if dec["hard_stop"] else None,
                    "recommended_action": dec["treatment"],
                    "assigned_team": dec["team"],
                    "propensity_to_pay": dec["p_pay"],
                    "priority_score": dec["priority"],
                })

        elif adapter_id == "legal_matter_adapter":
            matters = pf.storage.get_state("legal_matters_log") or {}
            for r in body["records"]:
                acc_id = str(r["account_id"]).strip()
                panel = pf.governance.check_panel_fitness(
                    panel_id=r.get("panel_id"),
                    panel_name=r.get("assigned_firm"),
                    today=today,
                )
                acc, _ = pf._lookup_account(acc_id)
                matter_no = str(r.get("matter_number") or _new_id("MAT")).strip()
                action = str(r.get("action") or "INBOUND_STATUS_UPDATE").strip().upper()
                stage = str(r.get("stage") or "OPEN").strip().upper()
                entry = {
                    "account_id": acc_id,
                    "matter_number": matter_no,
                    "panel_id": panel["panel_id"] if panel else r.get("panel_id"),
                    "assigned_firm": (panel["panel_name"] if panel else r.get("assigned_firm")) or "Panel Attorney A",
                    "action": action,
                    "stage": stage,
                    "summons_issued": _safe_bool(r.get("summons_issued"), False),
                    "judgment_granted": _safe_bool(r.get("judgment_granted"), False),
                    "balance_zar": float((acc or {}).get("balance") or 0.0),
                    "liaison_tier": "ATTORNEY_LIAISON_500K" if float((acc or {}).get("balance") or 0.0) >= 500_000 else "STANDARD_LEGAL",
                    "note": str(r.get("note") or "")[:400],
                    "updated_at_utc": _utc_now(),
                }
                matters[f"{acc_id}:{matter_no}"] = entry
                if pf.tradecredit.get_account(acc_id):
                    pf.tradecredit.place_liaison_handover(
                        acc_id,
                        assigned_firm=entry["assigned_firm"],
                        notes=f"Matter {matter_no} ({stage}): {entry['note']}",
                        actor=actor,
                    )
                writebacks.append(entry)
            pf.storage.set_state("legal_matters_log", matters)
            pf._recompute_trade_decisions()

        elif adapter_id == "credit_insurance_core_adapter":
            for r in body["records"]:
                acc_id = str(r["account_id"]).strip()
                pk = pf.sox.check_period_open(r if sox.extract_period_key(r) else body, actor, "credit_insurance_core_adapter/sync", account_id=acc_id)
                existing = pf.tradecredit.get_account(acc_id)
                prev_res = float(existing.get("reserve_zar") or 0.0) if existing else 0.0
                prev_lim = float(existing.get("credit_limit_zar") or 0.0) if existing else 0.0
                buyer = str(r.get("buyer_name") or (existing or {}).get("customer_name") or acc_id)
                ent = str(r.get("entity_type") or (existing or {}).get("entity_type") or "JURISTIC_PERSON").upper()
                turn = _safe_float(r.get("annual_turnover_zar"), (existing or {}).get("annual_turnover_zar", 10_000_000.0))
                lim = _safe_float(r.get("credit_limit_zar"), prev_lim or 250_000.0)
                ins = _safe_float(r.get("insured_pct"), (existing or {}).get("insured_pct", 85.0))
                new_res = _safe_float(r.get("reserve_zar"), prev_res)
                case_id = (existing or {}).get("underwriting_case_id") or f"UW-{acc_id}"
                tc_acc = pf.tradecredit.ensure_account(acc_id, buyer, ent, turn, lim, ins, case_id)
                if new_res != prev_res:
                    tc_raw = pf.tradecredit._accounts[acc_id]  # noqa: SLF001 - guarded by pf.lock
                    tc_raw["reserve_zar"] = round(new_res, 2)
                    tc_raw["policy_ref"] = str(r.get("policy_ref") or tc_raw.get("policy_ref") or f"POL-{acc_id}")
                    tc_raw["updated_at_utc"] = _utc_now()
                    pf.storage.save_trade_account(tc_raw)
                    sox_ev = pf.sox.record_financial_event(
                        control_id="SOX-RES-01",
                        accounting_period=pk,
                        account_id=acc_id,
                        event_type="INSURER_ERP_RESERVE_SYNC",
                        before_value_zar=prev_res,
                        after_value_zar=new_res,
                        maker_id=actor,
                        reason_code=str(r.get("event_action") or "RESERVE_UPDATE"),
                    )
                    sox_events.append(sox_ev)
                    webhooks_to_emit.append(("RESERVE_ADJUSTED", {
                        "account_id": acc_id, "business_partner": acc_id, "contract_account": tc_raw["policy_ref"],
                        "action": "RESERVE_ADJUSTED", "details": {"previous_reserve_zar": prev_res, "new_reserve_zar": new_res},
                    }, acc_id))
                ev_act = str(r.get("event_action") or "LIMIT_SYNC").upper()
                if ev_act in ("LIMIT_SUSPENDED", "UNDERWRITING_LIMIT_ALERT"):
                    webhooks_to_emit.append(("UNDERWRITING_LIMIT_ALERT", {
                        "account_id": acc_id, "action": "UNDERWRITING_LIMIT_ALERT", "details": {"credit_limit_zar": lim},
                    }, acc_id))
                elif ev_act == "LIMIT_REINSTATED":
                    webhooks_to_emit.append(("UW_LIMIT_REINSTATED", {
                        "account_id": acc_id, "action": "UW_LIMIT_REINSTATED", "details": {"credit_limit_zar": lim},
                    }, acc_id))
                writebacks.append({
                    "account_id": acc_id,
                    "buyer_name": buyer,
                    "policy_ref": tc_acc.get("policy_ref"),
                    "credit_limit_zar": lim,
                    "previous_reserve_zar": prev_res,
                    "new_reserve_zar": new_res,
                    "event_action": ev_act,
                })
            pf._recompute_trade_decisions()

        elif adapter_id == "dialer_telephony_adapter":
            mode = str(body.get("mode") or pf.dialer_state.get("mode") or "PROGRESSIVE").strip().upper()
            if mode in ("PREVIEW", "PROGRESSIVE", "PREDICTIVE"):
                pf.dialer_state = {"mode": mode, "updated_by": actor, "updated_at_utc": _utc_now()}
                pf.storage.set_state("retail_dialer_state", pf.dialer_state)
            writebacks = list(dry["preview_records"])

        elif adapter_id == "payment_mandate_adapter":
            for r in body["records"]:
                acc_id = str(r["account_id"]).strip()
                amt = round(_safe_float(r["amount_zar"]), 2)
                status = str(r.get("status") or "SETTLED").strip().upper()
                pref = str(r.get("payment_ref") or _new_id("PAY")).strip()
                pk = pf.sox.check_period_open(r if sox.extract_period_key(r) else body, actor, "payment_mandate_adapter/sync", account_id=acc_id)
                if status == "SETTLED":
                    tc_acc = pf.tradecredit.get_account(acc_id)
                    if tc_acc is not None:
                        prev_res = float(tc_acc.get("reserve_zar") or 0.0)
                        prev_bal = float(tc_acc.get("balance") or 0.0)
                        prev_salv = float(tc_acc.get("salvage_recovered_zar") or 0.0)
                        tc_raw = pf.tradecredit._accounts[acc_id]  # noqa: SLF001 - guarded by pf.lock
                        new_bal = round(max(0.0, prev_bal - amt), 2)
                        tc_raw["balance"] = new_bal
                        tc_raw["arrears"] = round(max(0.0, float(tc_raw.get("arrears") or 0.0) - amt), 2)
                        tc_raw["salvage_recovered_zar"] = round(prev_salv + amt, 2)
                        if bool(r.get("release_reserve", False)) or tc_raw["arrears"] <= 0.0:
                            new_res = 0.0
                        else:
                            new_res = round(max(0.0, prev_res - amt * (float(tc_raw.get("insured_pct") or 85.0) / 100.0)), 2)
                        tc_raw["reserve_zar"] = new_res
                        tc_raw["updated_at_utc"] = _utc_now()
                        pf.storage.save_trade_account(tc_raw)
                        sox_bal = pf.sox.record_financial_event(
                            control_id="SOX-AR-01",
                            accounting_period=pk,
                            account_id=acc_id,
                            event_type="PAYMENT_SETTLED",
                            before_value_zar=prev_bal,
                            after_value_zar=new_bal,
                            maker_id=actor,
                            reason_code=pref,
                        )
                        sox_events.append(sox_bal)
                        if new_res != prev_res:
                            sox_res = pf.sox.record_financial_event(
                                control_id="SOX-RES-01",
                                accounting_period=pk,
                                account_id=acc_id,
                                event_type="PAYMENT_RESERVE_ADJUSTMENT",
                                before_value_zar=prev_res,
                                after_value_zar=new_res,
                                maker_id=actor,
                                reason_code=pref,
                            )
                            sox_events.append(sox_res)
                            webhooks_to_emit.append(("RESERVE_ADJUSTED", {
                                "account_id": acc_id, "action": "RESERVE_ADJUSTED",
                                "details": {"payment_ref": pref, "previous_reserve_zar": prev_res, "new_reserve_zar": new_res},
                            }, acc_id))
                        writebacks.append({
                            "account_id": acc_id, "payment_ref": pref, "status": "POSTED_TRADE_CREDIT",
                            "amount_zar": amt, "before_balance_zar": prev_bal, "after_balance_zar": new_bal,
                            "before_reserve_zar": prev_res, "after_reserve_zar": new_res,
                            "salvage_recovered_zar": tc_raw["salvage_recovered_zar"],
                            "sox_event_id": sox_bal["event_id"],
                        })
                    elif acc_id in pf.by_id:
                        acc = pf.by_id[acc_id]
                        prev_bal = float(acc["balance"])
                        new_bal = round(max(0.0, prev_bal - amt), 2)
                        acc["balance"] = new_bal
                        acc["arrears"] = round(max(0.0, float(acc["arrears"]) - amt), 2)
                        acc["last_payment_days"] = 0
                        muts = pf.storage.get_state("account_mutations") or {}
                        muts[acc_id] = {**muts.get(acc_id, {}), "balance": new_bal, "arrears": acc["arrears"], "last_payment_days": 0}
                        pf.storage.set_state("account_mutations", muts)
                        sox_bal = pf.sox.record_financial_event(
                            control_id="SOX-AR-01",
                            accounting_period=pk,
                            account_id=acc_id,
                            event_type="PAYMENT_SETTLED",
                            before_value_zar=prev_bal,
                            after_value_zar=new_bal,
                            maker_id=actor,
                            reason_code=pref,
                        )
                        sox_events.append(sox_bal)
                        writebacks.append({
                            "account_id": acc_id, "payment_ref": pref, "status": "POSTED_RETAIL",
                            "amount_zar": amt, "before_balance_zar": prev_bal, "after_balance_zar": new_bal,
                            "sox_event_id": sox_bal["event_id"],
                        })
                    else:
                        sox_bal = pf.sox.record_financial_event(
                            control_id="SOX-AR-01",
                            accounting_period=pk,
                            account_id=acc_id,
                            event_type="PAYMENT_SETTLED_UNALLOCATED",
                            before_value_zar=amt,
                            after_value_zar=0.0,
                            maker_id=actor,
                            reason_code=pref,
                        )
                        sox_events.append(sox_bal)
                        writebacks.append({
                            "account_id": acc_id, "payment_ref": pref, "status": "SUSPENSE_UNALLOCATED",
                            "amount_zar": amt, "sox_event_id": sox_bal["event_id"],
                        })
                    # Track cumulative settled cash delta for retail/enterprise targets
                    paid_total = float(pf.storage.get_state("hub_settled_payments_zar") or 0.0) + amt
                    pf.storage.set_state("hub_settled_payments_zar", round(paid_total, 2))
                else:
                    writebacks.append({
                        "account_id": acc_id, "payment_ref": pref, "status": status,
                        "amount_zar": amt, "rail": str(r.get("rail") or "AUTHENTICATED_DEBIT_MANDATE"),
                    })
            pf._recompute_scores()
            pf._recompute_trade_decisions()

        elif adapter_id == "bureau_trace_adapter":
            now_utc = _utc_now()
            for r in body["records"]:
                acc_id = str(r["account_id"]).strip()
                trace_entry = {
                    "status": "TRACE_ENRICHED",
                    "trace_type": str(r.get("trace_type") or "PRE_90D_ANTI_ROLL"),
                    "reachability_score": round(_safe_float(r.get("reachability_score"), 0.5), 2),
                    "verified_channel": str(r.get("verified_channel") or "SMS_MOBILE"),
                    "cipc_status": r.get("cipc_status"),
                    "popia_basis": str(r.get("popia_basis") or "s11(1)(b)"),
                    "updated_by": actor,
                    "updated_at_utc": now_utc,
                }
                pf.trace_log[acc_id] = trace_entry
                if acc_id in pf.by_id:
                    pf.by_id[acc_id]["contact_rate"] = max(pf.by_id[acc_id]["contact_rate"], trace_entry["reachability_score"])
                writebacks.append({"account_id": acc_id, **trace_entry})
            pf.storage.set_state("retail_trace_log", pf.trace_log)

        rec = pf.audit.append(
            "CONNECTOR_HUB_SYNC",
            actor,
            {
                "adapter_id": adapter_id,
                "record_count": len(writebacks),
                "sox_events_count": len(sox_events),
                "payload_sha256": payload_sha,
            },
        )
        # Stamp audit_seq onto newly created SOX events and audit_hash onto writebacks
        for ev in sox_events:
            pf.storage.execute_write(
                "UPDATE sox_financial_events SET audit_seq = ? WHERE event_id = ?",
                (rec["seq"], ev["event_id"]),
            )
            ev["audit_seq"] = rec["seq"]
        for wb in writebacks:
            wb["audit_record_hash"] = rec["record_hash"]
        _log_sync(pf, adapter_id, "SYNC", len(writebacks), "OK", payload_sha, rec["record_hash"], actor,
                  {"synced_count": len(writebacks), "sox_events": len(sox_events)})

    for ev_name, ev_data, aid in webhooks_to_emit:
        ev_data.setdefault("sha256_audit_receipt", rec["record_hash"])
        pf.emit_webhook(ev_name, ev_data, account_id=aid)

    return {
        "ok": True,
        "adapter_id": adapter_id,
        "mode": "SYNC",
        "synced_count": len(writebacks),
        "payload_sha256": payload_sha,
        "writebacks": writebacks,
        "sox_events": sox_events,
        "receipt": {"seq": rec["seq"], "record_hash": rec["record_hash"], "prev_hash": rec["prev_hash"], "timestamp_utc": rec["timestamp_utc"]},
    }
