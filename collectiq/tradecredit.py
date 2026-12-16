"""Trade Credit (B2B & Credit Insurance) lifecycle + Dual-Desk operational workflows (stdlib only).

Keeps commercial B2B credit-insurance rules cleanly separated from consumer NCA
collections while sharing the same SQLite WAL persistence, RBAC, and SHA-256
tamper-evident audit chain.

Lifecycle stages:
  1. Underwriting SOP & Escalation
  2. Pre-Claim Mitigation & Claims Recon (Courtesy Call, LOD + T+2, Import/Export FX Recon)
  3. Salvages, Reserves & Liaison Handovers (R500k+ Attorney Liaison Desk vs < R500k B-BBEE External DCA Liaison Desk)
  4. Reserve Adjustment & Credit Limit Reinstatement (+ Targets, Daily Accuracy Sign-Off & Coaching)
"""
from __future__ import annotations

import copy
import threading
from datetime import datetime, timezone

DESKS = ("ALL", "RETAIL_NCA", "TRADE_CREDIT")
ATTORNEY_LIAISON_THRESHOLD_ZAR = 500_000.0
NCA_TURNOVER_LIMIT_ZAR = 1_000_000.0
NCA_BALANCE_LIMIT_ZAR = 250_000.0

MITIGATION_STAGES = (
    "UNDERWRITING_REVIEW",
    "COURTESY_CALL",
    "LOD_T2_CADENCE",
    "MITIGATION_PRE_CLAIM",
    "CLAIMS_RECON",
    "SALVAGE_RECOVERY",
    "RESERVE_ADJUSTED_SETTLED",
)

LIAISON_PANELS = {
    "ATTORNEY_LIAISON_500K": {
        "label": "Attorney Liaison Desk (R500k+)",
        "panel_type": "PANEL_ATTORNEY",
        "firms": ["Panel Attorney A", "Panel Attorney B"],
        "min_balance": ATTORNEY_LIAISON_THRESHOLD_ZAR,
    },
    "BBBEE_DCA_LIAISON": {
        "label": "B-BBEE External DCA Liaison Desk (< R500k)",
        "panel_type": "EXTERNAL_DCA",
        "firms": ["B-BBEE External DCA A", "B-BBEE External DCA B"],
        "min_balance": 0.0,
    },
}

DEFAULT_FX_RATES = {
    "ZAR": 1.0,
    "USD": 18.50,
    "EUR": 19.95,
    "GBP": 23.40,
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _r(x: float) -> str:
    return f"R{x:,.2f}".replace(",", " ")


def _bucket(dpd: int) -> str:
    if dpd <= 0:
        return "Current"
    if dpd <= 30:
        return "1-30"
    if dpd <= 60:
        return "31-60"
    if dpd <= 90:
        return "61-90"
    if dpd <= 120:
        return "91-120"
    if dpd <= 180:
        return "121-180"
    return "Recoveries"


def compute_nca_threshold_flag(account: dict) -> tuple[bool, str]:
    """Flag potential NCA incidental credit boundary ONLY for sole proprietors or small juristic buyers."""
    entity_type = str(account.get("entity_type") or "JURISTIC_PERSON").upper()
    turnover = float(account.get("annual_turnover_zar") or 0.0)
    balance = float(account.get("balance") or 0.0)
    if entity_type == "SOLE_PROPRIETOR":
        return (
            True,
            "NCA Threshold Flag: Sole proprietor buyer — verify NCA s4(1) / incidental credit applicability before commercial enforcement.",
        )
    if turnover < NCA_TURNOVER_LIMIT_ZAR and balance < NCA_BALANCE_LIMIT_ZAR:
        return (
            True,
            f"NCA Threshold Flag: Small juristic entity (turnover {_r(turnover)} < R1m & balance {_r(balance)} < R250k) — verify NCA s4(1) applicability.",
        )
    return (
        False,
        "Commercial B2B juristic entity (NCA s4(1) exempt): governed by Policy Terms, Commercial LOD + T+2 & Salvage SOP.",
    )


def liaison_desk_for_balance(balance: float) -> dict:
    """Route >= R500k to Attorney Liaison Desk, < R500k to B-BBEE External DCA Liaison Desk."""
    if float(balance) >= ATTORNEY_LIAISON_THRESHOLD_ZAR:
        return {"code": "ATTORNEY_LIAISON_500K", **LIAISON_PANELS["ATTORNEY_LIAISON_500K"]}
    return {"code": "BBBEE_DCA_LIAISON", **LIAISON_PANELS["BBBEE_DCA_LIAISON"]}


def calculate_claims_recon(params: dict) -> dict:
    """Import / Export / Domestic FX & Charges Claims Reconciliation Calculator."""
    trade_type = str(params.get("trade_type") or "DOMESTIC").strip().upper()
    if trade_type not in ("IMPORT", "EXPORT", "DOMESTIC"):
        raise ValueError("trade_type must be IMPORT, EXPORT, or DOMESTIC")
    currency = str(params.get("currency") or "ZAR").strip().upper()
    if currency not in DEFAULT_FX_RATES:
        raise ValueError(f"currency must be one of {sorted(DEFAULT_FX_RATES)}")
    invoice_fx = float(params.get("invoice_fx_amount") or 0.0)
    fx_rate = float(params.get("fx_rate") or DEFAULT_FX_RATES[currency])
    freight_zar = float(params.get("freight_charges_zar") or 0.0)
    duties_zar = float(params.get("duties_zar") or 0.0)
    credit_notes_zar = float(params.get("credit_notes_zar") or 0.0)
    payments_zar = float(params.get("payments_received_zar") or 0.0)
    insured_pct = float(params.get("insured_pct") or 85.0)
    deductible_pct = float(params.get("deductible_pct") or 0.0)

    if invoice_fx < 0 or fx_rate <= 0:
        raise ValueError("invoice_fx_amount must be >= 0 and fx_rate must be > 0")
    if not (0.0 < insured_pct <= 100.0):
        raise ValueError("insured_pct must be between 1 and 100")

    gross_invoice_zar = round(invoice_fx * fx_rate, 2)
    # Standard commercial trade credit recon: freight/duties tracked separately; non-insurable duties excluded unless policy endorsed
    non_insurable_charges = round(duties_zar if trade_type == "IMPORT" else 0.0, 2)
    allowable_freight = round(freight_zar, 2)
    net_commercial_debt = round(max(0.0, gross_invoice_zar + allowable_freight + duties_zar - credit_notes_zar - payments_zar), 2)
    net_insurable_exposure = round(max(0.0, gross_invoice_zar + allowable_freight - credit_notes_zar - payments_zar), 2)
    deductible_zar = round(net_insurable_exposure * (deductible_pct / 100.0), 2)
    claimable_indemnity = round(max(0.0, (net_insurable_exposure - deductible_zar) * (insured_pct / 100.0)), 2)
    policyholder_retention = round(max(0.0, net_commercial_debt - claimable_indemnity), 2)

    return {
        "trade_type": trade_type,
        "currency": currency,
        "invoice_fx_amount": round(invoice_fx, 2),
        "fx_rate": round(fx_rate, 4),
        "gross_invoice_zar": gross_invoice_zar,
        "freight_charges_zar": allowable_freight,
        "duties_zar": round(duties_zar, 2),
        "non_insurable_charges_zar": non_insurable_charges,
        "credit_notes_zar": round(credit_notes_zar, 2),
        "payments_received_zar": round(payments_zar, 2),
        "net_commercial_debt_zar": net_commercial_debt,
        "net_insurable_exposure_zar": net_insurable_exposure,
        "insured_pct": round(insured_pct, 2),
        "deductible_pct": round(deductible_pct, 2),
        "deductible_zar": deductible_zar,
        "claimable_indemnity_zar": claimable_indemnity,
        "policyholder_retention_zar": policyholder_retention,
        "recommended_reserve_zar": claimable_indemnity,
        "calculated_at_utc": _utc_now(),
    }


def seed_trade_accounts() -> list[dict]:
    """Return 8 realistic synthetic white-label South African B2B Trade Credit buyer files."""
    now = "2026-12-15T09:00:00.000Z"
    base_consent = {"sms": True, "whatsapp": True, "email": True}
    base_flags = {"debt_review": False, "deceased": False, "sequestration": False, "disputed": False, "hardship": False}
    rows = [
        {
            "account_id": "TC-1001",
            "desk": "TRADE_CREDIT",
            "customer_name": "Highveld Steel Fabrication (Pty) Ltd",
            "product": "TC",
            "product_name": "Domestic Trade Credit Cover",
            "secured": False,
            "balance": 245_000.0,
            "instalment": 61_250.0,
            "arrears": 118_000.0,
            "dpd": 34,
            "segment": "Trade Credit",
            "monthly_income": 4_040_000.0,
            "affordability": 0.12,
            "payments_6m": 5,
            "broken_ptp": 0,
            "contact_rate": 0.84,
            "digital_engaged": True,
            "months_on_book": 38,
            "last_payment_days": 34,
            "salary_day": 25,
            "contacts_7d": 1,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "JURISTIC_PERSON",
            "annual_turnover_zar": 48_500_000.0,
            "credit_limit_zar": 380_000.0,
            "insured_pct": 85.0,
            "policy_ref": "POL-TC-2026-101",
            "underwriting_case_id": "UW-TC-001",
            "lifecycle_stage": "COURTESY_CALL",
            "mitigation_status": "Courtesy call due — invoice batch INV-8841 overdue 34d",
            "lod_sent": False,
            "lod_cadence": "Pre-LOD Courtesy Call",
            "trade_type": "DOMESTIC",
            "currency": "ZAR",
            "fx_rate": 1.0,
            "invoice_fx_amount": 245_000.0,
            "freight_charges_zar": 0.0,
            "duties_zar": 0.0,
            "reserve_zar": 0.0,
            "salvage_recovered_zar": 0.0,
            "liaison_tracker": None,
            "claims_recon": None,
            "updated_at_utc": now,
        },
        {
            "account_id": "TC-1002",
            "desk": "TRADE_CREDIT",
            "customer_name": "Mpumalanga Mining Supplies (Pty) Ltd",
            "product": "TC",
            "product_name": "Commercial Credit Insurance",
            "secured": False,
            "balance": 610_000.0,
            "instalment": 152_500.0,
            "arrears": 280_000.0,
            "dpd": 42,
            "segment": "Trade Credit",
            "monthly_income": 1_833_000.0,
            "affordability": 0.21,
            "payments_6m": 4,
            "broken_ptp": 1,
            "contact_rate": 0.72,
            "digital_engaged": True,
            "months_on_book": 26,
            "last_payment_days": 42,
            "salary_day": 25,
            "contacts_7d": 1,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "JURISTIC_PERSON",
            "annual_turnover_zar": 22_000_000.0,
            "credit_limit_zar": 750_000.0,
            "insured_pct": 85.0,
            "policy_ref": "POL-TC-2026-102",
            "underwriting_case_id": "UW-TC-002",
            "lifecycle_stage": "UNDERWRITING_REVIEW",
            "mitigation_status": "Limit increase to R750k escalated to Senior Underwriter",
            "lod_sent": False,
            "lod_cadence": "Underwriting Hold",
            "trade_type": "DOMESTIC",
            "currency": "ZAR",
            "fx_rate": 1.0,
            "invoice_fx_amount": 610_000.0,
            "freight_charges_zar": 0.0,
            "duties_zar": 0.0,
            "reserve_zar": 0.0,
            "salvage_recovered_zar": 0.0,
            "liaison_tracker": None,
            "claims_recon": None,
            "updated_at_utc": now,
        },
        {
            "account_id": "TC-1003",
            "desk": "TRADE_CREDIT",
            "customer_name": "Coastal Packaging & Polymers (Pty) Ltd",
            "product": "TC",
            "product_name": "Domestic Trade Credit Cover",
            "secured": False,
            "balance": 585_000.0,
            "instalment": 146_250.0,
            "arrears": 585_000.0,
            "dpd": 78,
            "segment": "Trade Credit",
            "monthly_income": 1_180_000.0,
            "affordability": 0.38,
            "payments_6m": 2,
            "broken_ptp": 2,
            "contact_rate": 0.44,
            "digital_engaged": True,
            "months_on_book": 44,
            "last_payment_days": 78,
            "salary_day": 25,
            "contacts_7d": 2,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "JURISTIC_PERSON",
            "annual_turnover_zar": 14_200_000.0,
            "credit_limit_zar": 620_000.0,
            "insured_pct": 85.0,
            "policy_ref": "POL-TC-2026-103",
            "underwriting_case_id": "UW-TC-003",
            "lifecycle_stage": "MITIGATION_PRE_CLAIM",
            "mitigation_status": "LOD + T+2 elapsed without remittance; limit suspended & reserve raised",
            "lod_sent": True,
            "lod_cadence": "LOD Sent + T+2 Overdue (Pre-Claim Escalation)",
            "trade_type": "DOMESTIC",
            "currency": "ZAR",
            "fx_rate": 1.0,
            "invoice_fx_amount": 585_000.0,
            "freight_charges_zar": 0.0,
            "duties_zar": 0.0,
            "reserve_zar": 497_250.0,
            "salvage_recovered_zar": 0.0,
            "liaison_tracker": {
                "desk_code": "ATTORNEY_LIAISON_500K",
                "desk_label": "Attorney Liaison Desk (R500k+)",
                "assigned_firm": "Panel Attorney A",
                "status": "PRE_LITIGATION_DEMAND",
                "placed_at_utc": "2026-12-14T14:25:00.000Z",
                "last_update": "Commercial Letter of Demand served; awaiting 7-day commercial cure or summons instruction.",
            },
            "claims_recon": None,
            "updated_at_utc": now,
        },
        {
            "account_id": "TC-1004",
            "desk": "TRADE_CREDIT",
            "customer_name": "Karoo Agro-Logistics (Pty) Ltd",
            "product": "TC",
            "product_name": "Domestic Trade Credit Cover",
            "secured": False,
            "balance": 340_000.0,
            "instalment": 85_000.0,
            "arrears": 0.0,
            "dpd": 0,
            "segment": "Trade Credit",
            "monthly_income": 1_650_000.0,
            "affordability": 0.14,
            "payments_6m": 6,
            "broken_ptp": 1,
            "contact_rate": 0.91,
            "digital_engaged": True,
            "months_on_book": 51,
            "last_payment_days": 2,
            "salary_day": 25,
            "contacts_7d": 1,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "JURISTIC_PERSON",
            "annual_turnover_zar": 19_800_000.0,
            "credit_limit_zar": 420_000.0,
            "insured_pct": 90.0,
            "policy_ref": "POL-TC-2026-104",
            "underwriting_case_id": "UW-TC-004",
            "lifecycle_stage": "RESERVE_ADJUSTED_SETTLED",
            "mitigation_status": "Salvage settled in full (R340 000); reserve released to R0 — awaiting UW limit reinstatement",
            "lod_sent": True,
            "lod_cadence": "Settled & Cleared",
            "trade_type": "DOMESTIC",
            "currency": "ZAR",
            "fx_rate": 1.0,
            "invoice_fx_amount": 340_000.0,
            "freight_charges_zar": 0.0,
            "duties_zar": 0.0,
            "reserve_zar": 0.0,
            "salvage_recovered_zar": 340_000.0,
            "liaison_tracker": {
                "desk_code": "BBBEE_DCA_LIAISON",
                "desk_label": "B-BBEE External DCA Liaison Desk (< R500k)",
                "assigned_firm": "B-BBEE External DCA A",
                "status": "SETTLED_CLOSED",
                "placed_at_utc": "2026-11-28T09:00:00.000Z",
                "last_update": "Full commercial EFT cleared; reserve release confirmed.",
            },
            "claims_recon": None,
            "updated_at_utc": now,
        },
        {
            "account_id": "TC-1005",
            "desk": "TRADE_CREDIT",
            "customer_name": "Drakensberg Cold-Chain Exports (Pty) Ltd",
            "product": "TC-FX",
            "product_name": "Export Credit Cover (FX)",
            "secured": False,
            "balance": 890_000.0,
            "instalment": 222_500.0,
            "arrears": 520_000.0,
            "dpd": 96,
            "segment": "Trade Credit",
            "monthly_income": 5_330_000.0,
            "affordability": 0.25,
            "payments_6m": 3,
            "broken_ptp": 2,
            "contact_rate": 0.52,
            "digital_engaged": True,
            "months_on_book": 62,
            "last_payment_days": 96,
            "salary_day": 25,
            "contacts_7d": 1,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "JURISTIC_PERSON",
            "annual_turnover_zar": 64_000_000.0,
            "credit_limit_zar": 950_000.0,
            "insured_pct": 85.0,
            "policy_ref": "POL-TC-2026-105",
            "underwriting_case_id": None,
            "lifecycle_stage": "CLAIMS_RECON",
            "mitigation_status": "Export USD invoice recon pending freight & customs verification",
            "lod_sent": True,
            "lod_cadence": "Claims Recon Active (USD FX)",
            "trade_type": "EXPORT",
            "currency": "USD",
            "fx_rate": 18.50,
            "invoice_fx_amount": 48_108.11,
            "freight_charges_zar": 32_400.0,
            "duties_zar": 14_850.0,
            "reserve_zar": 756_500.0,
            "salvage_recovered_zar": 0.0,
            "liaison_tracker": {
                "desk_code": "ATTORNEY_LIAISON_500K",
                "desk_label": "Attorney Liaison Desk (R500k+)",
                "assigned_firm": "Panel Attorney B",
                "status": "CLAIMS_VERIFICATION",
                "placed_at_utc": "2026-12-08T11:10:00.000Z",
                "last_update": "Cross-border bill of lading & FX recon under verification.",
            },
            "claims_recon": None,
            "updated_at_utc": now,
        },
        {
            "account_id": "TC-1006",
            "desk": "TRADE_CREDIT",
            "customer_name": "Gauteng Precision Tooling (Pty) Ltd",
            "product": "TC",
            "product_name": "Domestic Trade Credit Cover",
            "secured": False,
            "balance": 312_000.0,
            "instalment": 78_000.0,
            "arrears": 215_000.0,
            "dpd": 67,
            "segment": "Trade Credit",
            "monthly_income": 950_000.0,
            "affordability": 0.29,
            "payments_6m": 3,
            "broken_ptp": 1,
            "contact_rate": 0.61,
            "digital_engaged": True,
            "months_on_book": 29,
            "last_payment_days": 67,
            "salary_day": 25,
            "contacts_7d": 1,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "JURISTIC_PERSON",
            "annual_turnover_zar": 11_400_000.0,
            "credit_limit_zar": 350_000.0,
            "insured_pct": 85.0,
            "policy_ref": "POL-TC-2026-106",
            "underwriting_case_id": None,
            "lifecycle_stage": "LOD_T2_CADENCE",
            "mitigation_status": "Commercial LOD dispatched; T+2 confirmation call scheduled",
            "lod_sent": True,
            "lod_cadence": "LOD Sent · T+2 Follow-Up Due",
            "trade_type": "IMPORT",
            "currency": "EUR",
            "fx_rate": 19.95,
            "invoice_fx_amount": 15_639.10,
            "freight_charges_zar": 18_200.0,
            "duties_zar": 24_600.0,
            "reserve_zar": 265_200.0,
            "salvage_recovered_zar": 0.0,
            "liaison_tracker": {
                "desk_code": "BBBEE_DCA_LIAISON",
                "desk_label": "B-BBEE External DCA Liaison Desk (< R500k)",
                "assigned_firm": "B-BBEE External DCA B",
                "status": "SOFT_MITIGATION",
                "placed_at_utc": "2026-12-13T13:00:00.000Z",
                "last_update": "T+2 payment confirmation requested from financial controller.",
            },
            "claims_recon": None,
            "updated_at_utc": now,
        },
        {
            "account_id": "TC-1007",
            "desk": "TRADE_CREDIT",
            "customer_name": "Limpopo Freight Forwarding (Pty) Ltd",
            "product": "TC",
            "product_name": "Commercial Credit Insurance",
            "secured": False,
            "balance": 740_000.0,
            "instalment": 185_000.0,
            "arrears": 555_000.0,
            "dpd": 124,
            "segment": "Trade Credit",
            "monthly_income": 2_625_000.0,
            "affordability": 0.34,
            "payments_6m": 1,
            "broken_ptp": 3,
            "contact_rate": 0.35,
            "digital_engaged": False,
            "months_on_book": 47,
            "last_payment_days": 124,
            "salary_day": 25,
            "contacts_7d": 1,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "JURISTIC_PERSON",
            "annual_turnover_zar": 31_500_000.0,
            "credit_limit_zar": 750_000.0,
            "insured_pct": 85.0,
            "policy_ref": "POL-TC-2026-107",
            "underwriting_case_id": None,
            "lifecycle_stage": "SALVAGE_RECOVERY",
            "mitigation_status": "Post-claim salvage recovery active; R185 000 partial dividend banked",
            "lod_sent": True,
            "lod_cadence": "Salvage Recovery Active",
            "trade_type": "DOMESTIC",
            "currency": "ZAR",
            "fx_rate": 1.0,
            "invoice_fx_amount": 740_000.0,
            "freight_charges_zar": 0.0,
            "duties_zar": 0.0,
            "reserve_zar": 471_750.0,
            "salvage_recovered_zar": 185_000.0,
            "liaison_tracker": {
                "desk_code": "ATTORNEY_LIAISON_500K",
                "desk_label": "Attorney Liaison Desk (R500k+)",
                "assigned_firm": "Panel Attorney A",
                "status": "SALVAGE_INSTALMENT_PLAN",
                "placed_at_utc": "2026-11-15T08:00:00.000Z",
                "last_update": "Consent-to-judgment signed; 1st salvage tranche of R185 000 received.",
            },
            "claims_recon": None,
            "updated_at_utc": now,
        },
        {
            "account_id": "TC-1008",
            "desk": "TRADE_CREDIT",
            "customer_name": "Thandi's Artisan Bakery (Sole Prop)",
            "product": "TC-SME",
            "product_name": "SME Trade Credit Cover",
            "secured": False,
            "balance": 142_000.0,
            "instalment": 28_400.0,
            "arrears": 64_000.0,
            "dpd": 49,
            "segment": "Trade Credit",
            "monthly_income": 56_666.0,
            "affordability": 0.36,
            "payments_6m": 4,
            "broken_ptp": 0,
            "contact_rate": 0.78,
            "digital_engaged": True,
            "months_on_book": 19,
            "last_payment_days": 49,
            "salary_day": 25,
            "contacts_7d": 0,
            "consent": dict(base_consent),
            "flags": dict(base_flags),
            "s129_sent": False,
            "s129_days_ago": None,
            "entity_type": "SOLE_PROPRIETOR",
            "annual_turnover_zar": 680_000.0,
            "credit_limit_zar": 180_000.0,
            "insured_pct": 85.0,
            "policy_ref": "POL-TC-2026-108",
            "underwriting_case_id": None,
            "lifecycle_stage": "COURTESY_CALL",
            "mitigation_status": "Courtesy outreach scheduled; NCA s4(1) sole-proprietor flag active",
            "lod_sent": False,
            "lod_cadence": "Pre-LOD Courtesy Call",
            "trade_type": "DOMESTIC",
            "currency": "ZAR",
            "fx_rate": 1.0,
            "invoice_fx_amount": 142_000.0,
            "freight_charges_zar": 0.0,
            "duties_zar": 0.0,
            "reserve_zar": 0.0,
            "salvage_recovered_zar": 0.0,
            "liaison_tracker": None,
            "claims_recon": None,
            "updated_at_utc": now,
        },
    ]
    return rows


def decide_trade_account(acc: dict, score: float, reasons: list[dict], uw_case: dict | None = None) -> dict:
    """Apply commercial Trade Credit rules (with subtle automatic NCA Threshold Flag when applicable)."""
    nca_flag, nca_note = compute_nca_threshold_flag(acc)
    liaison = liaison_desk_for_balance(acc["balance"])
    stage = str(acc.get("lifecycle_stage") or "COURTESY_CALL")

    stage_map = {
        "UNDERWRITING_REVIEW": ("underwriting", "Senior UW Limit Review", "Underwriting Desk"),
        "COURTESY_CALL": ("courtesy_call", "Commercial Courtesy Call", "Pre-Claim Mitigation Desk"),
        "LOD_T2_CADENCE": ("lod_t2", "LOD + T+2 Follow-Up", "Pre-Claim Mitigation Desk"),
        "MITIGATION_PRE_CLAIM": ("pre_claim", "Pre-Claim Mitigation & Limit Hold", liaison["label"]),
        "CLAIMS_RECON": ("claims_recon", "Import/Export Claims Recon", "Claims Recon Desk"),
        "SALVAGE_RECOVERY": ("salvage", "Salvage Recovery & Liaison", liaison["label"]),
        "RESERVE_ADJUSTED_SETTLED": ("reinstatement", "Reserve Released · Reinstatement Review", "Underwriting Desk"),
    }
    treatment, label, team = stage_map.get(stage, ("courtesy_call", "Commercial Courtesy Call", "Pre-Claim Mitigation Desk"))

    checks = [
        {
            "rule": "Commercial B2B Policy Governance",
            "status": "pass",
            "detail": f"Policy {acc.get('policy_ref', 'POL-TC')} · {acc.get('insured_pct', 85)}% insured cover · Limit {_r(acc.get('credit_limit_zar', 0))}.",
        },
        {
            "rule": "NCA s4(1) Threshold Check",
            "status": "warn" if nca_flag else "pass",
            "detail": nca_note,
        },
        {
            "rule": "Liaison Desk Threshold (R500k)",
            "status": "pass",
            "detail": f"Balance {_r(acc['balance'])} routes to {liaison['label']}.",
        },
    ]
    if uw_case:
        uw_st = uw_case["status"]
        checks.append({
            "rule": "Underwriting Limit Status",
            "status": "fail" if uw_st == "LIMIT_SUSPENDED" else ("warn" if uw_st in ("ESCALATED_SENIOR_UW", "REINSTATEMENT_REVIEW") else "pass"),
            "detail": f"Case {uw_case['case_id']} is {uw_st} (SOP {uw_case.get('sop_completion_pct', 0)}% verified).",
        })

    notes = [acc.get("mitigation_status") or label]
    if nca_flag:
        notes.append("NCA Threshold Flag: verify incidental credit rules")
    if acc.get("reserve_zar", 0) > 0:
        notes.append(f"Active reserve {_r(acc['reserve_zar'])}")

    uplift = round(float(acc.get("arrears") or 0.0) * max(0.18, score) * 0.45, 2)
    return {
        "account_id": acc["account_id"],
        "desk": "TRADE_CREDIT",
        "customer_name": acc["customer_name"],
        "product": acc["product"],
        "balance": acc["balance"],
        "arrears": acc["arrears"],
        "dpd": acc["dpd"],
        "bucket": _bucket(acc["dpd"]),
        "segment": "Trade Credit",
        "p_pay": round(score, 3),
        "treatment": treatment,
        "label": label,
        "team": team,
        "value": uplift,
        "uplift": uplift,
        "priority": round(uplift + (120_000.0 if stage in ("MITIGATION_PRE_CLAIM", "CLAIMS_RECON") else 0.0), 2),
        "scheduled_for": None,
        "notes": notes,
        "hard_stop": None,
        "checks": checks,
        "reasons": reasons,
        "candidates": [],
        "entity_type": acc.get("entity_type", "JURISTIC_PERSON"),
        "annual_turnover_zar": acc.get("annual_turnover_zar", 0.0),
        "credit_limit_zar": acc.get("credit_limit_zar", 0.0),
        "insured_pct": acc.get("insured_pct", 85.0),
        "lifecycle_stage": stage,
        "liaison_desk": liaison["label"],
        "liaison_desk_code": liaison["code"],
        "nca_threshold_flag": nca_flag,
        "nca_threshold_note": nca_note,
        "underwriting_case_id": acc.get("underwriting_case_id"),
        "reserve_zar": float(acc.get("reserve_zar") or 0.0),
        "salvage_recovered_zar": float(acc.get("salvage_recovered_zar") or 0.0),
        "lod_cadence": acc.get("lod_cadence") or "",
        "trade_type": acc.get("trade_type") or "DOMESTIC",
        "currency": acc.get("currency") or "ZAR",
    }


class TradeCreditManager:
    """Thread-safe SQLite-backed Trade Credit book & Dual-Desk Operations manager."""

    def __init__(self, storage, lock: threading.RLock | None = None):
        self._storage = storage
        self._lock = lock if lock is not None else threading.RLock()
        with self._lock:
            loaded = self._storage.load_trade_accounts()
            if not loaded:
                seeded = seed_trade_accounts()
                for acc in seeded:
                    self._storage.save_trade_account(acc)
                loaded = seeded
            self._accounts: dict[str, dict] = {a["account_id"]: a for a in loaded}

    def list_accounts(self) -> list[dict]:
        with self._lock:
            return [copy.deepcopy(a) for a in self._accounts.values()]

    def get_account(self, account_id: str) -> dict | None:
        with self._lock:
            a = self._accounts.get(account_id)
            return copy.deepcopy(a) if a else None

    def ensure_account(self, account_id: str, buyer_name: str, entity_type: str, turnover: float, limit_zar: float, insured_pct: float, case_id: str) -> dict:
        """Create a linked Trade Credit buyer file if an underwriting intake introduces a brand-new account_id."""
        with self._lock:
            if account_id in self._accounts:
                self._accounts[account_id]["underwriting_case_id"] = case_id
                self._accounts[account_id]["credit_limit_zar"] = float(limit_zar)
                self._accounts[account_id]["updated_at_utc"] = _utc_now()
                self._storage.save_trade_account(self._accounts[account_id])
                return copy.deepcopy(self._accounts[account_id])
            acc = {
                "account_id": account_id,
                "desk": "TRADE_CREDIT",
                "customer_name": buyer_name,
                "product": "TC-SME" if entity_type == "SOLE_PROPRIETOR" else "TC",
                "product_name": "SME Trade Credit Cover" if entity_type == "SOLE_PROPRIETOR" else "Domestic Trade Credit Cover",
                "secured": False,
                "balance": round(min(limit_zar * 0.4, 200_000.0), 2),
                "instalment": round(min(limit_zar * 0.1, 50_000.0), 2),
                "arrears": 0.0,
                "dpd": 0,
                "segment": "Trade Credit",
                "monthly_income": round(max(turnover / 12.0, 25_000.0), 2),
                "affordability": 0.18,
                "payments_6m": 6,
                "broken_ptp": 0,
                "contact_rate": 0.80,
                "digital_engaged": True,
                "months_on_book": 6,
                "last_payment_days": 5,
                "salary_day": 25,
                "contacts_7d": 0,
                "consent": {"sms": True, "whatsapp": True, "email": True},
                "flags": {"debt_review": False, "deceased": False, "sequestration": False, "disputed": False, "hardship": False},
                "s129_sent": False,
                "s129_days_ago": None,
                "entity_type": entity_type,
                "annual_turnover_zar": float(turnover),
                "credit_limit_zar": float(limit_zar),
                "insured_pct": float(insured_pct),
                "policy_ref": f"POL-{account_id}",
                "underwriting_case_id": case_id,
                "lifecycle_stage": "UNDERWRITING_REVIEW",
                "mitigation_status": f"Underwriting intake {case_id} active",
                "lod_sent": False,
                "lod_cadence": "Underwriting Intake",
                "trade_type": "DOMESTIC",
                "currency": "ZAR",
                "fx_rate": 1.0,
                "invoice_fx_amount": round(min(limit_zar * 0.4, 200_000.0), 2),
                "freight_charges_zar": 0.0,
                "duties_zar": 0.0,
                "reserve_zar": 0.0,
                "salvage_recovered_zar": 0.0,
                "liaison_tracker": None,
                "claims_recon": None,
                "updated_at_utc": _utc_now(),
            }
            self._accounts[account_id] = acc
            self._storage.save_trade_account(acc)
            return copy.deepcopy(acc)

    def update_mitigation_stage(
        self,
        account_id: str,
        stage: str,
        notes: str = "",
        actor: str = "agent.demo",
        broken_promise: bool = False,
    ) -> dict:
        st = str(stage or "").strip().upper()
        if st not in MITIGATION_STAGES:
            raise ValueError(f"stage must be one of {list(MITIGATION_STAGES)}")
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError(account_id)
            now = _utc_now()
            acc["lifecycle_stage"] = st
            if broken_promise:
                acc["broken_ptp"] = int(acc.get("broken_ptp", 0)) + 1
            if st == "LOD_T2_CADENCE":
                acc["lod_sent"] = True
                acc["lod_cadence"] = "LOD Sent · T+2 Follow-Up Active"
            elif st == "MITIGATION_PRE_CLAIM":
                acc["lod_sent"] = True
                acc["lod_cadence"] = "LOD + T+2 Non-Response (Pre-Claim Mitigation)"
                if float(acc.get("reserve_zar") or 0.0) <= 0.0:
                    acc["reserve_zar"] = round(float(acc["balance"]) * (float(acc.get("insured_pct") or 85.0) / 100.0), 2)
            elif st == "CLAIMS_RECON":
                acc["lod_cadence"] = "Formal Claims Recon Active"
                if float(acc.get("reserve_zar") or 0.0) <= 0.0:
                    acc["reserve_zar"] = round(float(acc["balance"]) * (float(acc.get("insured_pct") or 85.0) / 100.0), 2)
            elif st == "COURTESY_CALL":
                acc["lod_cadence"] = "Courtesy Call Logged"
            if notes:
                acc["mitigation_status"] = str(notes).strip()[:400]
            else:
                acc["mitigation_status"] = f"Stage updated to {st} by {actor}"
            acc["updated_at_utc"] = now
            self._storage.save_trade_account(acc)
            return copy.deepcopy(acc)

    def settle_mitigation(
        self,
        account_id: str,
        settlement_amount_zar: float | None = None,
        notes: str = "",
        release_reserve: bool = True,
        actor: str = "agent.demo",
    ) -> dict:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError(account_id)
            prev_reserve = float(acc.get("reserve_zar") or 0.0)
            settle_amt = float(settlement_amount_zar) if settlement_amount_zar is not None else float(acc.get("arrears") or acc["balance"])
            if settle_amt < 0:
                raise ValueError("settlement_amount_zar cannot be negative")
            acc["salvage_recovered_zar"] = round(float(acc.get("salvage_recovered_zar") or 0.0) + settle_amt, 2)
            acc["arrears"] = round(max(0.0, float(acc.get("arrears") or 0.0) - settle_amt), 2)
            if release_reserve or acc["arrears"] <= 0.0:
                new_reserve = 0.0
            else:
                new_reserve = round(max(0.0, prev_reserve - settle_amt * (float(acc.get("insured_pct") or 85.0) / 100.0)), 2)
            acc["reserve_zar"] = new_reserve
            acc["lifecycle_stage"] = "RESERVE_ADJUSTED_SETTLED"
            acc["lod_cadence"] = "Settled & Reserve Adjusted"
            if acc["arrears"] <= 0.0:
                acc["dpd"] = 0
                acc["last_payment_days"] = 0
            acc["mitigation_status"] = (
                str(notes).strip()[:400]
                if notes
                else f"Mitigation/salvage settled for {_r(settle_amt)}; reserve adjusted {_r(prev_reserve)} -> {_r(new_reserve)}."
            )
            if acc.get("liaison_tracker"):
                acc["liaison_tracker"]["status"] = "SETTLED_CLOSED"
                acc["liaison_tracker"]["last_update"] = acc["mitigation_status"]
            acc["updated_at_utc"] = _utc_now()
            self._storage.save_trade_account(acc)
            return {
                "account": copy.deepcopy(acc),
                "settlement_amount_zar": round(settle_amt, 2),
                "previous_reserve_zar": round(prev_reserve, 2),
                "new_reserve_zar": round(new_reserve, 2),
                "reserve_released_zar": round(max(0.0, prev_reserve - new_reserve), 2),
            }

    def save_claims_recon(self, account_id: str | None, recon: dict) -> dict | None:
        if not account_id:
            return None
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return None
            acc["claims_recon"] = copy.deepcopy(recon)
            acc["trade_type"] = recon["trade_type"]
            acc["currency"] = recon["currency"]
            acc["fx_rate"] = recon["fx_rate"]
            acc["invoice_fx_amount"] = recon["invoice_fx_amount"]
            acc["freight_charges_zar"] = recon["freight_charges_zar"]
            acc["duties_zar"] = recon["duties_zar"]
            acc["reserve_zar"] = recon["recommended_reserve_zar"]
            acc["updated_at_utc"] = _utc_now()
            self._storage.save_trade_account(acc)
            return copy.deepcopy(acc)

    def place_liaison_handover(
        self,
        account_id: str,
        assigned_firm: str | None = None,
        notes: str = "",
        actor: str = "agent.demo",
    ) -> dict:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError(account_id)
            desk = liaison_desk_for_balance(acc["balance"])
            firm = str(assigned_firm or "").strip() or desk["firms"][0]
            tracker = {
                "desk_code": desk["code"],
                "desk_label": desk["label"],
                "panel_type": desk["panel_type"],
                "assigned_firm": firm,
                "status": "PLACED_ACTIVE",
                "placed_by": actor,
                "placed_at_utc": _utc_now(),
                "last_update": str(notes or "").strip()[:300] or f"Placed on {desk['label']} with {firm}.",
            }
            acc["liaison_tracker"] = tracker
            if acc["lifecycle_stage"] in ("COURTESY_CALL", "LOD_T2_CADENCE"):
                acc["lifecycle_stage"] = "SALVAGE_RECOVERY"
            acc["updated_at_utc"] = _utc_now()
            self._storage.save_trade_account(acc)
            return {"account": copy.deepcopy(acc), "liaison": tracker}

    def build_overview(self, uw_summary: dict, signoffs: list[dict]) -> dict:
        with self._lock:
            accounts = [copy.deepcopy(a) for a in self._accounts.values()]
        attorney_desk = []
        dca_desk = []
        stage_counts = {
            "underwriting": 0,
            "mitigation_claims": 0,
            "salvages_liaison": 0,
            "reinstatement_reserves": 0,
        }
        total_exposure = 0.0
        total_arrears = 0.0
        total_reserves = 0.0
        total_salvage = 0.0
        nca_flagged_count = 0

        for a in accounts:
            nca_flag, nca_note = compute_nca_threshold_flag(a)
            if nca_flag:
                nca_flagged_count += 1
            liaison = liaison_desk_for_balance(a["balance"])
            a["nca_threshold_flag"] = nca_flag
            a["nca_threshold_note"] = nca_note
            a["liaison_desk"] = liaison["label"]
            a["liaison_desk_code"] = liaison["code"]
            total_exposure += float(a["balance"])
            total_arrears += float(a["arrears"])
            total_reserves += float(a.get("reserve_zar") or 0.0)
            total_salvage += float(a.get("salvage_recovered_zar") or 0.0)

            st = a["lifecycle_stage"]
            if st == "UNDERWRITING_REVIEW":
                stage_counts["underwriting"] += 1
            elif st in ("COURTESY_CALL", "LOD_T2_CADENCE", "MITIGATION_PRE_CLAIM", "CLAIMS_RECON"):
                stage_counts["mitigation_claims"] += 1
            elif st == "SALVAGE_RECOVERY":
                stage_counts["salvages_liaison"] += 1
            elif st == "RESERVE_ADJUSTED_SETTLED":
                stage_counts["reinstatement_reserves"] += 1

            row = {
                "account_id": a["account_id"],
                "buyer_name": a["customer_name"],
                "balance": a["balance"],
                "arrears": a["arrears"],
                "dpd": a["dpd"],
                "reserve_zar": a.get("reserve_zar", 0.0),
                "salvage_recovered_zar": a.get("salvage_recovered_zar", 0.0),
                "lifecycle_stage": st,
                "liaison_desk": liaison["label"],
                "liaison_tracker": a.get("liaison_tracker"),
                "nca_threshold_flag": nca_flag,
            }
            if liaison["code"] == "ATTORNEY_LIAISON_500K":
                attorney_desk.append(row)
            else:
                dca_desk.append(row)

        tc_signoffs = [s for s in signoffs if s.get("desk") == "TRADE_CREDIT"]
        monthly_target = 1_250_000.0
        achieved = round(total_salvage + 310_000.0, 2)
        return {
            "accounts": accounts,
            "kpis": {
                "active_buyers": len(accounts),
                "total_exposure_zar": round(total_exposure, 2),
                "total_arrears_zar": round(total_arrears, 2),
                "active_reserves_zar": round(total_reserves, 2),
                "salvage_recovered_zar": round(total_salvage, 2),
                "nca_threshold_flagged": nca_flagged_count,
                "attorney_desk_count": len(attorney_desk),
                "bbbee_dca_desk_count": len(dca_desk),
            },
            "lifecycle_counts": {
                "stage_1_underwriting": uw_summary.get("total", 0),
                "stage_2_mitigation_claims": stage_counts["mitigation_claims"],
                "stage_3_salvages_liaison": stage_counts["salvages_liaison"] + len([x for x in attorney_desk + dca_desk if x["liaison_tracker"]]),
                "stage_4_reinstatement_reserves": uw_summary.get("reinstatement_review", 0) + stage_counts["reinstatement_reserves"],
            },
            "liaison_desks": {
                "attorney_500k_plus": attorney_desk,
                "bbbee_dca_under_500k": dca_desk,
                "panels": copy.deepcopy(LIAISON_PANELS),
            },
            "targets_coaching": {
                "monthly_salvage_target_zar": monthly_target,
                "monthly_salvage_achieved_zar": achieved,
                "target_attainment_pct": round(min(150.0, achieved / monthly_target * 100.0), 1),
                "lod_sla_compliance_pct": 96.4,
                "recon_accuracy_pct": 98.8,
                "coaching_queue": [
                    {"consultant": "T. Mokoena (Trade Credit)", "focus": "Export FX freight vs duties recon accuracy", "accuracy_pct": 98.2, "coach": "Senior Agent L. Dlamini"},
                    {"consultant": "N. Pillay (Trade Credit)", "focus": "LOD + T+2 call discipline before reserve trigger", "accuracy_pct": 99.1, "coach": "Senior Agent L. Dlamini"},
                    {"consultant": "S. Khumalo (Liaison Desk)", "focus": "R500k+ Attorney Liaison handover pack completeness", "accuracy_pct": 97.6, "coach": "Senior Agent K. Molefe"},
                ],
                "daily_signoffs": tc_signoffs[-10:],
            },
        }


def build_retail_ops(accounts: list[dict], decisions: dict[str, dict], dialer_state: dict, trace_log: dict, signoffs: list[dict]) -> dict:
    """Build Desk 1 (Retail / Consumer NCA) Dialer & Occupancy, Pre-90-Day Anti-Roll Tracing & Targets/Coaching."""
    voice_eligible = [d for d in decisions.values() if d["treatment"] in ("call", "arrangement") and not d["hard_stop"]]
    mode = str(dialer_state.get("mode") or "PROGRESSIVE").upper()
    if mode not in ("PROGRESSIVE", "PREDICTIVE", "PREVIEW"):
        mode = "PROGRESSIVE"
    occupancy = {"PREVIEW": 68.5, "PROGRESSIVE": 81.4, "PREDICTIVE": 88.2}[mode]
    rpc_rate = {"PREVIEW": 34.2, "PROGRESSIVE": 31.8, "PREDICTIVE": 29.5}[mode]
    abandon_rate = {"PREVIEW": 0.4, "PROGRESSIVE": 1.1, "PREDICTIVE": 2.4}[mode]

    # Pre-90-Day Anti-Roll Tracing: accounts in 60..89 DPD with low contactability (< 0.40) and no hard stop
    anti_roll = []
    for a in accounts:
        d = decisions.get(a["account_id"])
        if not d or d["hard_stop"]:
            continue
        if 60 <= a["dpd"] <= 89 and a["contact_rate"] < 0.42:
            days_to_90 = max(1, 90 - a["dpd"])
            tr = trace_log.get(a["account_id"])
            anti_roll.append({
                "account_id": a["account_id"],
                "customer_name": a["customer_name"],
                "product": a["product"],
                "dpd": a["dpd"],
                "days_to_90_roll": days_to_90,
                "arrears": a["arrears"],
                "balance": a["balance"],
                "contact_rate": a["contact_rate"],
                "p_pay": d["p_pay"],
                "trace_status": tr["status"] if tr else "TRACE_RECOMMENDED",
                "trace_updated_utc": tr["updated_at_utc"] if tr else None,
            })
    anti_roll.sort(key=lambda r: (r["days_to_90_roll"], -r["arrears"]))

    retail_signoffs = [s for s in signoffs if s.get("desk") == "RETAIL_NCA"]
    return {
        "dialer": {
            "mode": mode,
            "voice_queue_count": len(voice_eligible),
            "agent_occupancy_pct": occupancy,
            "rpc_rate_pct": rpc_rate,
            "abandon_rate_pct": abandon_rate,
            "avg_wrap_seconds": 38,
            "compliance_window": "Mon-Sat 08:00-20:00 (Sundays & SA Public Holidays blocked)",
            "updated_by": dialer_state.get("updated_by") or "system",
            "updated_at_utc": dialer_state.get("updated_at_utc"),
        },
        "anti_roll_tracing": {
            "at_risk_count": len(anti_roll),
            "arrears_at_risk_zar": round(sum(r["arrears"] for r in anti_roll), 2),
            "traced_count": sum(1 for r in anti_roll if r["trace_status"] != "TRACE_RECOMMENDED"),
            "candidates": anti_roll[:25],
        },
        "targets_coaching": {
            "monthly_cash_target_zar": 4_800_000.0,
            "monthly_cash_collected_zar": 4_296_000.0,
            "target_attainment_pct": 89.5,
            "ptp_kept_rate_pct": 74.2,
            "commission_tier": "Tier 2 (1.45% Accelerator Active)",
            "qa_conduct_score_pct": 98.4,
            "coaching_queue": [
                {"agent": "T. Mokoena (Early NCA)", "focus": "Payday alignment & s86 disclosure handling", "qa_pct": 99.0, "coach": "Senior Agent L. Dlamini"},
                {"agent": "A. Naidoo (Customer Assist)", "focus": "Hardship affordability verification before PTP", "qa_pct": 97.8, "coach": "Senior Agent L. Dlamini"},
                {"agent": "P. Botha (Pre-Legal)", "focus": "s129 10-business-day check & s126B prescription guard", "qa_pct": 98.5, "coach": "Senior Agent K. Molefe"},
            ],
            "daily_signoffs": retail_signoffs[-10:],
        },
    }

