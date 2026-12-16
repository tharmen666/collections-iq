"""Bidirectional SAP S/4HANA (FI-CA / FSCM) and generic JSON connectors (stdlib only).

Translates SAP Contract Accounts Receivable & Payable (FI-CA), SAP FSCM Collections
Management, and generic external collections payloads into CollectIQ's canonical
account schema, and formats SAP-ready writeback responses with statutory statuses,
reason codes, lawful contact slots, and SHA-256 audit hashes.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from .. import data, guardrails, ingest

SUPPORTED_SOURCES = ("sap_fica", "sap_fscm", "generic")

_PRODUCT_MAP = {
    "PL": "PL",
    "PERSONAL_LOAN": "PL",
    "PERSONAL LOAN": "PL",
    "UNSECURED_LOAN": "PL",
    "CC": "CC",
    "CREDIT_CARD": "CC",
    "CREDIT CARD": "CC",
    "REVOLVING": "CC",
    "VAF": "VAF",
    "VEHICLE_FINANCE": "VAF",
    "VEHICLE & ASSET FINANCE": "VAF",
    "ASSET_FINANCE": "VAF",
    "HL": "HL",
    "HOME_LOAN": "HL",
    "HOME LOAN": "HL",
    "MORTGAGE": "HL",
}

_LOCK_TO_FLAG = {
    "DR": "debt_review",
    "DEBT_REVIEW": "debt_review",
    "DEBTREVIEW": "debt_review",
    "S86": "debt_review",
    "NCA86": "debt_review",
    "DE": "deceased",
    "DECEASED": "deceased",
    "ESTATE": "deceased",
    "IN": "sequestration",
    "INSOLVENCY": "sequestration",
    "SEQUESTRATION": "sequestration",
    "SQ": "sequestration",
    "DI": "disputed",
    "DISPUTE": "disputed",
    "DISPUTED": "disputed",
    "HD": "hardship",
    "HARDSHIP": "hardship",
}

_SAST = timezone(timedelta(hours=2))
_BAD_ID = re.compile(r"[^A-Za-z0-9._-]")


class ConnectorError(ValueError):
    """Raised when an inbound ERP/plugin payload fails validation."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        msg = self.errors[0] if len(self.errors) == 1 else f"{len(self.errors)} connector error(s): {self.errors[0]}"
        super().__init__(msg)


def _clean_id(val: str) -> str:
    return _BAD_ID.sub("_", str(val or "").strip())


def _parse_iso_date(raw, field: str, idx: int, errors: list[str]) -> date | None:
    if raw is None or str(raw).strip() == "":
        return None
    txt = str(raw).strip()[:10]
    try:
        return date.fromisoformat(txt)
    except ValueError:
        errors.append(f"Item {idx}: {field} must be ISO date YYYY-MM-DD, got {raw!r}")
        return None


def _as_bool(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "y", "x"):
        return True
    if s in ("false", "0", "no", "n", ""):
        return False
    return default


def _as_float(val, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    return float(val)


def _as_int(val, default: int = 0) -> int:
    if val is None or val == "":
        return default
    return int(round(float(val)))


def _norm_product(raw) -> str:
    key = str(raw or "PL").strip().upper()
    return _PRODUCT_MAP.get(key, "PL")


def _extract_consent(raw_flags, default_digital: bool = True) -> dict[str, bool]:
    if not isinstance(raw_flags, dict):
        return {"sms": True, "whatsapp": default_digital, "email": True}
    low = {str(k).strip().lower(): _as_bool(v) for k, v in raw_flags.items()}
    return {
        "sms": low.get("sms", True),
        "whatsapp": low.get("whatsapp", default_digital),
        "email": low.get("email", True),
    }


def _collect_locks(*values) -> set[str]:
    locks: set[str] = set()
    for val in values:
        if not val:
            continue
        items = val if isinstance(val, (list, tuple, set)) else [val]
        for item in items:
            code = str(item or "").strip().upper()
            if code:
                locks.add(code)
    return locks


def _apply_locks_to_flags(locks: set[str], flags: dict[str, bool]) -> None:
    for code in locks:
        mapped = _LOCK_TO_FLAG.get(code)
        if mapped:
            flags[mapped] = True


def _format_customer_name(raw_name: str, acc_id: str, mask_pii: bool) -> str:
    clean = str(raw_name or "").strip() or f"Customer {acc_id}"
    return ingest.pseudonymise_name(clean, acc_id) if mask_pii else guardrails.redact(clean)


def _map_sap_fica_item(rec: dict, idx: int, today: date, mask_pii: bool, errors: list[str]) -> dict | None:
    if not isinstance(rec, dict):
        errors.append(f"Item {idx}: expected JSON object")
        return None
    bp = str(rec.get("BusinessPartner") or "").strip()
    ca = str(rec.get("ContractAccount") or "").strip()
    if not bp and not ca:
        errors.append(f"Item {idx}: sap_fica requires BusinessPartner or ContractAccount")
        return None
    acc_id = _clean_id(rec.get("AccountId") or ca or f"FICA-{bp}")

    open_items = rec.get("OpenItems")
    if open_items is None:
        open_items = []
    if not isinstance(open_items, list):
        errors.append(f"Item {idx}: OpenItems must be a list")
        return None

    locks = _collect_locks(rec.get("CollectionLockReason"), rec.get("CollectionLocks"))
    total_open = 0.0
    max_dunning = 0
    earliest_due: date | None = None
    latest_paid: date | None = None
    inst_candidates: list[float] = []

    for j, oi in enumerate(open_items, start=1):
        if not isinstance(oi, dict):
            errors.append(f"Item {idx}.OpenItems[{j}]: expected object")
            continue
        amt = _as_float(oi.get("AmountInTransactionCurrency"), 0.0)
        if amt > 0:
            total_open += amt
        if oi.get("InstallmentAmount") is not None:
            inst_candidates.append(_as_float(oi.get("InstallmentAmount"), 0.0))
        max_dunning = max(max_dunning, _as_int(oi.get("DunningLevel"), 0))
        locks |= _collect_locks(oi.get("CollectionLockReason"))
        nd = _parse_iso_date(oi.get("NetDueDate"), f"OpenItems[{j}].NetDueDate", idx, errors)
        if nd and (earliest_due is None or nd < earliest_due):
            earliest_due = nd
        lp = _parse_iso_date(oi.get("LastPaymentDate"), f"OpenItems[{j}].LastPaymentDate", idx, errors)
        if lp and (latest_paid is None or lp > latest_paid):
            latest_paid = lp

    header_lp = _parse_iso_date(rec.get("LastPaymentDate"), "LastPaymentDate", idx, errors)
    if header_lp and (latest_paid is None or header_lp > latest_paid):
        latest_paid = header_lp
    s129_date = _parse_iso_date(rec.get("S129SentDate"), "S129SentDate", idx, errors)
    interrupted_date = _parse_iso_date(rec.get("PrescriptionInterruptedDate"), "PrescriptionInterruptedDate", idx, errors)

    product = _norm_product(rec.get("ProductCategory"))
    arrears = round(_as_float(rec.get("ArrearsAmount"), total_open), 2)
    balance = round(_as_float(rec.get("TotalBalance"), max(total_open * 3.0, arrears, 1000.0)), 2)
    if balance < arrears:
        balance = arrears
    if balance <= 0:
        errors.append(f"Item {idx}: balance must be > 0")
        return None

    instalment = round(
        _as_float(rec.get("InstallmentAmount"), inst_candidates[0] if inst_candidates else max(round(balance / 36.0, 2), 250.0)),
        2,
    )
    if instalment <= 0:
        instalment = max(round(balance / 36.0, 2), 250.0)

    if rec.get("DaysOverdue") is not None:
        dpd = max(0, _as_int(rec.get("DaysOverdue"), 0))
    elif earliest_due is not None:
        dpd = max(0, (today - earliest_due).days)
    else:
        dpd = max(1, max_dunning * 30)

    if rec.get("LastPaymentDays") is not None:
        last_payment_days = max(0, _as_int(rec.get("LastPaymentDays"), dpd))
    elif latest_paid is not None:
        last_payment_days = max(0, (today - latest_paid).days)
    else:
        last_payment_days = dpd + 10

    income = round(max(1000.0, _as_float(rec.get("MonthlyIncome"), instalment * 4.5)), 2)
    salary_day = max(1, min(31, _as_int(rec.get("SalaryDay"), 25)))
    digital = _as_bool(rec.get("DigitalEngaged"), True)
    contact_rate = round(max(0.0, min(1.0, _as_float(rec.get("ContactRate"), 0.55))), 3)
    payments_6m = max(0, min(6, _as_int(rec.get("Payments6m"), max(0, 6 - dpd // 30))))
    broken_ptp = max(0, _as_int(rec.get("BrokenPromisesCount"), 0))
    contacts_7d = max(0, _as_int(rec.get("Contacts7d"), 0))
    months_on_book = max(1, _as_int(rec.get("MonthsOnBook"), 24))

    flags = {
        "debt_review": _as_bool(rec.get("DebtReviewActive"), False),
        "deceased": _as_bool(rec.get("DeceasedFlag"), False),
        "sequestration": _as_bool(rec.get("SequestrationFlag"), False),
        "disputed": _as_bool(rec.get("DisputeActive"), False),
        "hardship": _as_bool(rec.get("HardshipFlag"), False),
    }
    _apply_locks_to_flags(locks, flags)

    s129_sent = s129_date is not None or _as_bool(rec.get("S129Sent"), False)
    s129_days_ago = max(0, (today - s129_date).days) if s129_date is not None else (
        _as_int(rec.get("S129DaysAgo"), 0) if s129_sent else None
    )

    acc = {
        "account_id": acc_id,
        "customer_name": _format_customer_name(rec.get("CustomerName") or f"BP {bp or ca}", acc_id, mask_pii),
        "product": product,
        "product_name": data.PRODUCTS[product],
        "secured": product in data.SECURED,
        "balance": balance,
        "instalment": instalment,
        "arrears": arrears,
        "dpd": dpd,
        "segment": "Recoveries" if dpd > 180 else "Collections",
        "monthly_income": income,
        "affordability": round(min(max(instalment / income, 0.01), 0.99), 3),
        "payments_6m": payments_6m,
        "broken_ptp": broken_ptp,
        "contact_rate": contact_rate,
        "digital_engaged": digital,
        "months_on_book": months_on_book,
        "last_payment_days": last_payment_days,
        "salary_day": salary_day,
        "contacts_7d": contacts_7d,
        "consent": _extract_consent(rec.get("ConsentFlags"), digital),
        "flags": flags,
        "s129_sent": s129_sent,
        "s129_days_ago": s129_days_ago,
        "external_meta": {
            "source": "sap_fica",
            "business_partner": bp or acc_id,
            "contract_account": ca or acc_id,
            "dunning_level": max_dunning,
            "collection_locks": sorted(locks),
        },
    }
    if s129_date is not None:
        acc["s129_delivered_date"] = s129_date.isoformat()
    if interrupted_date is not None:
        acc["prescription_interrupted_date"] = interrupted_date.isoformat()
    return acc


def _map_sap_fscm_item(rec: dict, idx: int, today: date, mask_pii: bool, errors: list[str]) -> dict | None:
    if not isinstance(rec, dict):
        errors.append(f"Item {idx}: expected JSON object")
        return None
    bp = str(rec.get("BusinessPartner") or "").strip()
    if not bp:
        errors.append(f"Item {idx}: sap_fscm requires BusinessPartner")
        return None
    ca = str(rec.get("ContractAccount") or f"FSCM-{bp}").strip()
    acc_id = _clean_id(rec.get("AccountId") or ca)

    overdue = round(_as_float(rec.get("OverdueAmount"), 0.0), 2)
    balance = round(_as_float(rec.get("Balance") or rec.get("TotalBalance"), max(overdue * 3.0, overdue, 1000.0)), 2)
    if balance < overdue:
        balance = overdue
    if balance <= 0:
        errors.append(f"Item {idx}: balance/OverdueAmount must be > 0")
        return None

    dpd = max(0, _as_int(rec.get("DaysOverdue"), 0))
    instalment = round(_as_float(rec.get("InstallmentAmount"), max(round(balance / 36.0, 2), 250.0)), 2)
    if instalment <= 0:
        instalment = max(round(balance / 36.0, 2), 250.0)

    lp_date = _parse_iso_date(rec.get("LastPaymentDate"), "LastPaymentDate", idx, errors)
    s129_date = _parse_iso_date(rec.get("S129SentDate"), "S129SentDate", idx, errors)
    interrupted_date = _parse_iso_date(rec.get("PrescriptionInterruptedDate"), "PrescriptionInterruptedDate", idx, errors)

    if rec.get("LastPaymentDays") is not None:
        last_payment_days = max(0, _as_int(rec.get("LastPaymentDays"), dpd))
    elif lp_date is not None:
        last_payment_days = max(0, (today - lp_date).days)
    else:
        last_payment_days = dpd + 5

    product = _norm_product(rec.get("ProductCategory"))
    income = round(max(1000.0, _as_float(rec.get("MonthlyIncome"), instalment * 4.5)), 2)
    salary_day = max(1, min(31, _as_int(rec.get("SalaryDay"), 25)))
    digital = _as_bool(rec.get("DigitalEngaged"), True)
    contact_rate = round(max(0.0, min(1.0, _as_float(rec.get("ContactRate"), 0.5))), 3)
    payments_6m = max(0, min(6, _as_int(rec.get("Payments6m"), max(0, 6 - dpd // 30))))
    broken_ptp = max(0, _as_int(rec.get("BrokenPromisesCount"), 0))
    contacts_7d = max(0, _as_int(rec.get("Contacts7d"), 0))
    months_on_book = max(1, _as_int(rec.get("MonthsOnBook"), 24))

    locks = _collect_locks(rec.get("CollectionLockReason"), rec.get("CollectionLocks"))
    flags = {
        "debt_review": _as_bool(rec.get("DebtReviewActive"), False),
        "deceased": _as_bool(rec.get("DeceasedFlag"), False),
        "sequestration": _as_bool(rec.get("SequestrationFlag"), False),
        "disputed": _as_bool(rec.get("DisputeCaseExists"), False) or _as_bool(rec.get("DisputedFlag"), False),
        "hardship": _as_bool(rec.get("HardshipFlag"), False),
    }
    _apply_locks_to_flags(locks, flags)

    s129_sent = s129_date is not None or _as_bool(rec.get("S129Sent"), False)
    s129_days_ago = max(0, (today - s129_date).days) if s129_date is not None else (
        _as_int(rec.get("S129DaysAgo"), 0) if s129_sent else None
    )

    acc = {
        "account_id": acc_id,
        "customer_name": _format_customer_name(rec.get("CustomerName") or f"BP {bp}", acc_id, mask_pii),
        "product": product,
        "product_name": data.PRODUCTS[product],
        "secured": product in data.SECURED,
        "balance": balance,
        "instalment": instalment,
        "arrears": overdue,
        "dpd": dpd,
        "segment": "Recoveries" if dpd > 180 else "Collections",
        "monthly_income": income,
        "affordability": round(min(max(instalment / income, 0.01), 0.99), 3),
        "payments_6m": payments_6m,
        "broken_ptp": broken_ptp,
        "contact_rate": contact_rate,
        "digital_engaged": digital,
        "months_on_book": months_on_book,
        "last_payment_days": last_payment_days,
        "salary_day": salary_day,
        "contacts_7d": contacts_7d,
        "consent": _extract_consent(rec.get("ConsentFlags"), digital),
        "flags": flags,
        "s129_sent": s129_sent,
        "s129_days_ago": s129_days_ago,
        "external_meta": {
            "source": "sap_fscm",
            "business_partner": bp,
            "contract_account": ca,
            "collection_segment": str(rec.get("CollectionSegment") or "RETAIL_ZA"),
            "credit_segment": str(rec.get("CreditSegment") or "ZA01"),
            "collection_locks": sorted(locks),
        },
    }
    if s129_date is not None:
        acc["s129_delivered_date"] = s129_date.isoformat()
    if interrupted_date is not None:
        acc["prescription_interrupted_date"] = interrupted_date.isoformat()
    return acc


def _map_generic_item(rec: dict, idx: int, today: date, mask_pii: bool, errors: list[str]) -> dict | None:
    if not isinstance(rec, dict):
        errors.append(f"Item {idx}: expected JSON object")
        return None
    acc_id = _clean_id(rec.get("account_id") or "")
    if not acc_id:
        errors.append(f"Item {idx}: generic source requires account_id")
        return None
    balance = round(_as_float(rec.get("balance"), 0.0), 2)
    instalment = round(_as_float(rec.get("instalment"), 0.0), 2)
    if balance <= 0 or instalment <= 0:
        errors.append(f"Item {idx}: balance and instalment must be > 0")
        return None
    arrears = round(_as_float(rec.get("arrears"), instalment), 2)
    dpd = max(0, _as_int(rec.get("dpd"), 0))
    product = _norm_product(rec.get("product"))
    income = round(max(1000.0, _as_float(rec.get("monthly_income"), instalment * 4.5)), 2)
    digital = _as_bool(rec.get("digital_engaged"), True)
    consent = _extract_consent(
        rec.get("consent") if isinstance(rec.get("consent"), dict) else {
            "sms": rec.get("sms_consent", True),
            "whatsapp": rec.get("whatsapp_consent", digital),
            "email": rec.get("email_consent", True),
        },
        digital,
    )
    raw_flags = rec.get("flags") if isinstance(rec.get("flags"), dict) else {}
    flags = {
        "debt_review": _as_bool(raw_flags.get("debt_review", rec.get("debt_review")), False),
        "deceased": _as_bool(raw_flags.get("deceased", rec.get("deceased")), False),
        "sequestration": _as_bool(raw_flags.get("sequestration", rec.get("sequestration")), False),
        "disputed": _as_bool(raw_flags.get("disputed", rec.get("disputed")), False),
        "hardship": _as_bool(raw_flags.get("hardship", rec.get("hardship")), False),
    }
    s129_date = _parse_iso_date(rec.get("s129_delivered_date"), "s129_delivered_date", idx, errors)
    interrupted_date = _parse_iso_date(rec.get("prescription_interrupted_date"), "prescription_interrupted_date", idx, errors)
    s129_sent = s129_date is not None or _as_bool(rec.get("s129_sent"), False)
    s129_days_ago = max(0, (today - s129_date).days) if s129_date is not None else (
        _as_int(rec.get("s129_days_ago"), 0) if s129_sent else None
    )
    acc = {
        "account_id": acc_id,
        "customer_name": _format_customer_name(rec.get("customer_name") or acc_id, acc_id, mask_pii),
        "product": product,
        "product_name": data.PRODUCTS[product],
        "secured": product in data.SECURED,
        "balance": balance,
        "instalment": instalment,
        "arrears": min(arrears, balance),
        "dpd": dpd,
        "segment": "Recoveries" if dpd > 180 else "Collections",
        "monthly_income": income,
        "affordability": round(min(max(instalment / income, 0.01), 0.99), 3),
        "payments_6m": max(0, min(6, _as_int(rec.get("payments_6m"), 2))),
        "broken_ptp": max(0, _as_int(rec.get("broken_ptp"), 0)),
        "contact_rate": round(max(0.0, min(1.0, _as_float(rec.get("contact_rate"), 0.5))), 3),
        "digital_engaged": digital,
        "months_on_book": max(1, _as_int(rec.get("months_on_book"), 24)),
        "last_payment_days": max(0, _as_int(rec.get("last_payment_days"), dpd)),
        "salary_day": max(1, min(31, _as_int(rec.get("salary_day"), 25))),
        "contacts_7d": max(0, _as_int(rec.get("contacts_7d"), 0)),
        "consent": consent,
        "flags": flags,
        "s129_sent": s129_sent,
        "s129_days_ago": s129_days_ago,
        "external_meta": {
            "source": "generic",
            "business_partner": str(rec.get("business_partner") or acc_id),
            "contract_account": str(rec.get("contract_account") or acc_id),
        },
    }
    if s129_date is not None:
        acc["s129_delivered_date"] = s129_date.isoformat()
    if interrupted_date is not None:
        acc["prescription_interrupted_date"] = interrupted_date.isoformat()
    return acc


def map_inbound_batch(source: str, records: list[dict], mask_pii: bool = True, today: date | None = None) -> list[dict]:
    """Map an inbound ERP/collections batch into canonical CollectIQ accounts."""
    src = str(source or "").strip().lower()
    if src not in SUPPORTED_SOURCES:
        raise ConnectorError([f"source must be one of {list(SUPPORTED_SOURCES)}, got {source!r}"])
    if not isinstance(records, list) or not records:
        raise ConnectorError(["accounts must be a non-empty list"])

    ref_date = today or date.today()
    mapper = {"sap_fica": _map_sap_fica_item, "sap_fscm": _map_sap_fscm_item, "generic": _map_generic_item}[src]
    accounts: list[dict] = []
    seen: set[str] = set()
    errors: list[str] = []

    for idx, rec in enumerate(records, start=1):
        acc = mapper(rec, idx, ref_date, mask_pii, errors)
        if acc is not None:
            if acc["account_id"] in seen:
                errors.append(f"Item {idx}: duplicate account_id {acc['account_id']!r}")
                continue
            seen.add(acc["account_id"])
            accounts.append(acc)

    if errors:
        raise ConnectorError(errors[:50])
    return accounts


def _slot_to_utc(scheduled_for: str | None) -> str | None:
    if not scheduled_for:
        return None
    try:
        dt = datetime.fromisoformat(scheduled_for)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_SAST)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except ValueError:
        return None


def format_sap_writeback(account: dict, decision: dict, model_version: str, audit_record_hash: str) -> dict:
    """Format an SAP-ready writeback object for a scored & compliance-gated account."""
    ext = account.get("external_meta") or {}
    blocks = []
    if decision.get("hard_stop"):
        blocks.append(f"HARD_STOP: {decision['hard_stop']['reason']} -> {decision['hard_stop']['team']}")
    for chk in decision.get("checks", []):
        if chk.get("status") in ("fail", "warn"):
            blocks.append(f"{chk['rule']}: {chk['detail']}")

    statutory_status = "HARD_STOP" if decision.get("hard_stop") else ("RESTRICTED" if blocks else "CLEAR")
    return {
        "BusinessPartner": ext.get("business_partner") or account["account_id"],
        "ContractAccount": ext.get("contract_account") or account["account_id"],
        "AccountId": account["account_id"],
        "PriorityScore": decision["priority"],
        "PropensityToPay": decision["p_pay"],
        "TopReasonCodes": [
            {
                "Code": r["feature"],
                "Label": r["label"],
                "Impact": r["impact"],
                "Direction": r["direction"],
            }
            for r in decision.get("reasons", [])[:4]
        ],
        "RecommendedAction": decision["treatment"],
        "RecommendedActionLabel": decision["label"],
        "AssignedTeam": decision["team"],
        "StatutoryStatus": statutory_status,
        "StatutoryBlocks": blocks,
        "NextLawfulContactUTC": _slot_to_utc(decision.get("scheduled_for")),
        "ModelVersion": model_version,
        "AuditRecordHash": audit_record_hash,
    }


def get_sample_sap_payloads(today: date | None = None) -> dict:
    """Return realistic synthetic South African sap_fica and sap_fscm sample batches."""
    t = today or date.today()
    return {
        "sap_fica": {
            "source": "sap_fica",
            "mask_pii": True,
            "accounts": [
                {
                    "BusinessPartner": "BP10004501",
                    "ContractAccount": "CA20008801",
                    "CustomerName": "Thabo Mokoena",
                    "ProductCategory": "PL",
                    "TotalBalance": 72500.00,
                    "MonthlyIncome": 19500.00,
                    "SalaryDay": 25,
                    "Payments6m": 4,
                    "BrokenPromisesCount": 0,
                    "ContactRate": 0.72,
                    "DigitalEngaged": True,
                    "Contacts7d": 0,
                    "ConsentFlags": {"sms": True, "whatsapp": True, "email": True},
                    "OpenItems": [
                        {
                            "AmountInTransactionCurrency": 2400.00,
                            "NetDueDate": (t - timedelta(days=34)).isoformat(),
                            "DunningLevel": 2,
                            "LastPaymentDate": (t - timedelta(days=36)).isoformat(),
                            "InstallmentAmount": 2400.00,
                        },
                        {
                            "AmountInTransactionCurrency": 2400.00,
                            "NetDueDate": (t - timedelta(days=4)).isoformat(),
                            "DunningLevel": 1,
                            "InstallmentAmount": 2400.00,
                        },
                    ],
                },
                {
                    "BusinessPartner": "BP10004502",
                    "ContractAccount": "CA20008802",
                    "CustomerName": "Naledi Khumalo",
                    "ProductCategory": "CC",
                    "TotalBalance": 28400.00,
                    "MonthlyIncome": 11200.00,
                    "SalaryDay": 25,
                    "HardshipFlag": True,
                    "BrokenPromisesCount": 1,
                    "ContactRate": 0.58,
                    "DigitalEngaged": True,
                    "ConsentFlags": {"sms": True, "whatsapp": True, "email": True},
                    "OpenItems": [
                        {
                            "AmountInTransactionCurrency": 3900.00,
                            "NetDueDate": (t - timedelta(days=68)).isoformat(),
                            "DunningLevel": 3,
                            "LastPaymentDate": (t - timedelta(days=72)).isoformat(),
                            "InstallmentAmount": 1300.00,
                        }
                    ],
                },
                {
                    "BusinessPartner": "BP10004503",
                    "ContractAccount": "CA20008803",
                    "CustomerName": "Sipho Dlamini",
                    "ProductCategory": "VAF",
                    "TotalBalance": 196000.00,
                    "MonthlyIncome": 24000.00,
                    "SalaryDay": 28,
                    "BrokenPromisesCount": 2,
                    "ConsentFlags": {"sms": True, "whatsapp": False, "email": True},
                    "OpenItems": [
                        {
                            "AmountInTransactionCurrency": 12600.00,
                            "NetDueDate": (t - timedelta(days=88)).isoformat(),
                            "DunningLevel": 3,
                            "LastPaymentDate": (t - timedelta(days=92)).isoformat(),
                            "CollectionLockReason": "DR",
                            "InstallmentAmount": 4200.00,
                        }
                    ],
                },
                {
                    "BusinessPartner": "BP10004504",
                    "ContractAccount": "CA20008804",
                    "CustomerName": "Ayesha Pillay",
                    "ProductCategory": "PL",
                    "TotalBalance": 84000.00,
                    "MonthlyIncome": 21000.00,
                    "SalaryDay": 25,
                    "BrokenPromisesCount": 3,
                    "Payments6m": 1,
                    "ContactRate": 0.28,
                    "DigitalEngaged": False,
                    "S129SentDate": (t - timedelta(days=32)).isoformat(),
                    "ConsentFlags": {"sms": True, "whatsapp": False, "email": True},
                    "OpenItems": [
                        {
                            "AmountInTransactionCurrency": 11600.00,
                            "NetDueDate": (t - timedelta(days=118)).isoformat(),
                            "DunningLevel": 4,
                            "LastPaymentDate": (t - timedelta(days=125)).isoformat(),
                            "InstallmentAmount": 2900.00,
                        }
                    ],
                },
            ],
        },
        "sap_fscm": {
            "source": "sap_fscm",
            "mask_pii": True,
            "accounts": [
                {
                    "BusinessPartner": "BP20009101",
                    "ContractAccount": "FSCM-9101",
                    "CustomerName": "Johan Botha",
                    "CollectionSegment": "RETAIL_EARLY",
                    "CreditSegment": "ZA_UNSECURED",
                    "ProductCategory": "PL",
                    "Balance": 61000.00,
                    "OverdueAmount": 4200.00,
                    "DaysOverdue": 42,
                    "InstallmentAmount": 2100.00,
                    "BrokenPromisesCount": 0,
                    "DisputeCaseExists": False,
                    "LastPaymentDays": 45,
                    "ContactRate": 0.68,
                    "DigitalEngaged": True,
                    "MonthlyIncome": 17500.00,
                    "SalaryDay": 25,
                    "ConsentFlags": {"sms": True, "whatsapp": True, "email": True},
                },
                {
                    "BusinessPartner": "BP20009102",
                    "ContractAccount": "FSCM-9102",
                    "CustomerName": "Zanele Nkosi",
                    "CollectionSegment": "RETAIL_DISPUTE",
                    "CreditSegment": "ZA_CARDS",
                    "ProductCategory": "CC",
                    "Balance": 33500.00,
                    "OverdueAmount": 5400.00,
                    "DaysOverdue": 58,
                    "InstallmentAmount": 1800.00,
                    "BrokenPromisesCount": 1,
                    "DisputeCaseExists": True,
                    "LastPaymentDays": 60,
                    "ContactRate": 0.44,
                    "DigitalEngaged": True,
                    "MonthlyIncome": 15000.00,
                    "SalaryDay": 26,
                    "ConsentFlags": {"sms": True, "whatsapp": True, "email": False},
                },
                {
                    "BusinessPartner": "BP20009103",
                    "ContractAccount": "FSCM-9103",
                    "CustomerName": "Kagiso Molefe",
                    "CollectionSegment": "RETAIL_LATE",
                    "CreditSegment": "ZA_UNSECURED",
                    "ProductCategory": "PL",
                    "Balance": 92000.00,
                    "OverdueAmount": 15500.00,
                    "DaysOverdue": 124,
                    "InstallmentAmount": 3100.00,
                    "BrokenPromisesCount": 3,
                    "DisputeCaseExists": False,
                    "LastPaymentDays": 130,
                    "ContactRate": 0.22,
                    "DigitalEngaged": False,
                    "MonthlyIncome": 19000.00,
                    "SalaryDay": 25,
                    "S129SentDate": (t - timedelta(days=30)).isoformat(),
                    "ConsentFlags": {"sms": True, "whatsapp": False, "email": True},
                },
            ],
        },
    }

