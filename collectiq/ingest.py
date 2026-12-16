"""CSV portfolio ingestion, row-level validation, and POPIA PII masking (stdlib only)."""
from __future__ import annotations

import csv
import hashlib
import io
import re

from . import data, guardrails

REQUIRED_COLUMNS = [
    "account_id",
    "customer_name",
    "product",
    "balance",
    "instalment",
    "dpd",
    "arrears",
    "last_payment_days",
    "payments_6m",
    "broken_ptp",
    "contact_rate",
    "digital_engaged",
    "monthly_income",
    "salary_day",
    "contacts_7d",
    "sms_consent",
    "whatsapp_consent",
    "email_consent",
    "debt_review",
    "deceased",
    "sequestration",
    "disputed",
    "hardship",
    "s129_sent",
    "s129_days_ago",
]

_BOOL_TRUE = {"true", "1", "yes", "y"}
_BOOL_FALSE = {"false", "0", "no", "n"}
_BAD_ID_CHARS = re.compile(r"[\s/?#]")


class IngestError(ValueError):
    """Raised when uploaded CSV fails header, schema, or row-level validation."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        summary = self.errors[0] if len(self.errors) == 1 else f"{len(self.errors)} validation error(s): {self.errors[0]}"
        super().__init__(summary)


def pseudonymise_name(raw_name: str, account_id: str) -> str:
    """Strip SA ID/phone/email/card patterns and surname, keeping first initial + masked token."""
    redacted = guardrails.redact(str(raw_name or ""))
    # Remove redaction placeholders and digits so only name text contributes an initial
    cleaned = re.sub(r"\[[A-Z_]+\]|\d+", " ", redacted).strip()
    m = re.search(r"[A-Za-z]", cleaned)
    initial = m.group(0).upper() if m else "C"
    digest = hashlib.sha256(f"{account_id}:{raw_name}".encode("utf-8")).hexdigest()[:6].upper()
    return f"{initial}. [CUST-{digest}]"


def _parse_bool(raw: str, field: str, row_num: int, errors: list[str]) -> bool:
    val = str(raw or "").strip().lower()
    if val in _BOOL_TRUE:
        return True
    if val in _BOOL_FALSE:
        return False
    errors.append(f"Row {row_num}: {field} must be boolean (true/false/1/0/yes/no), got {raw!r}")
    return False


def _parse_float(raw: str, field: str, row_num: int, errors: list[str],
                 lo: float | None = None, hi: float | None = None, gt_zero: bool = False) -> float:
    txt = str(raw or "").strip()
    try:
        val = float(txt)
    except ValueError:
        errors.append(f"Row {row_num}: {field} must be a number, got {raw!r}")
        return 0.0
    if gt_zero and val <= 0:
        errors.append(f"Row {row_num}: {field} must be > 0, got {val}")
    if lo is not None and val < lo:
        errors.append(f"Row {row_num}: {field} must be >= {lo}, got {val}")
    if hi is not None and val > hi:
        errors.append(f"Row {row_num}: {field} must be <= {hi}, got {val}")
    return round(val, 2)


def _parse_int(raw: str, field: str, row_num: int, errors: list[str],
               lo: int | None = None, hi: int | None = None) -> int:
    txt = str(raw or "").strip()
    try:
        fval = float(txt)
        if not fval.is_integer():
            raise ValueError("non-integer")
        val = int(fval)
    except ValueError:
        errors.append(f"Row {row_num}: {field} must be an integer, got {raw!r}")
        return 0
    if lo is not None and val < lo:
        errors.append(f"Row {row_num}: {field} must be >= {lo}, got {val}")
    if hi is not None and val > hi:
        errors.append(f"Row {row_num}: {field} must be <= {hi}, got {val}")
    return val


def parse_csv_book(csv_text: str, mask_pii: bool = True) -> dict:
    """Validate and convert CSV text into CollectIQ account records."""
    raw_text = str(csv_text or "")
    stripped = raw_text.lstrip("\ufeff").strip()
    if not stripped:
        raise IngestError(["CSV content is empty"])

    reader = csv.DictReader(io.StringIO(stripped))
    if not reader.fieldnames:
        raise IngestError(["CSV header row is missing"])
    headers = [h.strip() for h in reader.fieldnames if h is not None]
    reader.fieldnames = headers
    missing_cols = [c for c in REQUIRED_COLUMNS if c not in headers]
    if missing_cols:
        raise IngestError([f"Missing required CSV column(s): {', '.join(missing_cols)}"])

    accounts: list[dict] = []
    seen_ids: set[str] = set()
    errors: list[str] = []

    for row_num, row in enumerate(reader, start=1):
        if row.get(None):
            errors.append(f"Row {row_num}: unexpected extra columns")
            continue
        row_errors: list[str] = []
        acc_id = str(row.get("account_id") or "").strip()
        if not acc_id:
            row_errors.append(f"Row {row_num}: account_id is required")
        elif _BAD_ID_CHARS.search(acc_id):
            row_errors.append(f"Row {row_num}: account_id {acc_id!r} cannot contain spaces or '/', '?', '#'")
        elif acc_id in seen_ids:
            row_errors.append(f"Row {row_num}: duplicate account_id {acc_id!r}")
        else:
            seen_ids.add(acc_id)

        raw_name = str(row.get("customer_name") or "").strip()
        if not raw_name:
            row_errors.append(f"Row {row_num}: customer_name is required")

        product = str(row.get("product") or "").strip().upper()
        if product not in data.PRODUCTS:
            row_errors.append(f"Row {row_num}: product must be one of {sorted(data.PRODUCTS)}, got {row.get('product')!r}")

        balance = _parse_float(row.get("balance"), "balance", row_num, row_errors, gt_zero=True)
        instalment = _parse_float(row.get("instalment"), "instalment", row_num, row_errors, gt_zero=True)
        dpd = _parse_int(row.get("dpd"), "dpd", row_num, row_errors, lo=0)
        arrears = _parse_float(row.get("arrears"), "arrears", row_num, row_errors, lo=0.0)
        if not row_errors and arrears > balance + 0.01:
            row_errors.append(f"Row {row_num}: arrears ({arrears}) cannot exceed balance ({balance})")
        last_payment_days = _parse_int(row.get("last_payment_days"), "last_payment_days", row_num, row_errors, lo=0)
        payments_6m = _parse_int(row.get("payments_6m"), "payments_6m", row_num, row_errors, lo=0, hi=6)
        broken_ptp = _parse_int(row.get("broken_ptp"), "broken_ptp", row_num, row_errors, lo=0)

        try:
            contact_rate = float(str(row.get("contact_rate") or "").strip())
            if not (0.0 <= contact_rate <= 1.0):
                row_errors.append(f"Row {row_num}: contact_rate must be between 0 and 1, got {contact_rate}")
            else:
                contact_rate = round(contact_rate, 3)
        except ValueError:
            row_errors.append(f"Row {row_num}: contact_rate must be a number between 0 and 1, got {row.get('contact_rate')!r}")
            contact_rate = 0.0

        digital_engaged = _parse_bool(row.get("digital_engaged"), "digital_engaged", row_num, row_errors)
        monthly_income = _parse_float(row.get("monthly_income"), "monthly_income", row_num, row_errors, gt_zero=True)
        salary_day = _parse_int(row.get("salary_day"), "salary_day", row_num, row_errors, lo=1, hi=31)
        contacts_7d = _parse_int(row.get("contacts_7d"), "contacts_7d", row_num, row_errors, lo=0)

        sms_consent = _parse_bool(row.get("sms_consent"), "sms_consent", row_num, row_errors)
        whatsapp_consent = _parse_bool(row.get("whatsapp_consent"), "whatsapp_consent", row_num, row_errors)
        email_consent = _parse_bool(row.get("email_consent"), "email_consent", row_num, row_errors)

        debt_review = _parse_bool(row.get("debt_review"), "debt_review", row_num, row_errors)
        deceased = _parse_bool(row.get("deceased"), "deceased", row_num, row_errors)
        sequestration = _parse_bool(row.get("sequestration"), "sequestration", row_num, row_errors)
        disputed = _parse_bool(row.get("disputed"), "disputed", row_num, row_errors)
        hardship = _parse_bool(row.get("hardship"), "hardship", row_num, row_errors)

        s129_sent = _parse_bool(row.get("s129_sent"), "s129_sent", row_num, row_errors)
        raw_s129_days = str(row.get("s129_days_ago") or "").strip()
        s129_days_ago: int | None
        if s129_sent:
            if not raw_s129_days:
                row_errors.append(f"Row {row_num}: s129_days_ago is required when s129_sent is true")
                s129_days_ago = None
            else:
                s129_days_ago = _parse_int(raw_s129_days, "s129_days_ago", row_num, row_errors, lo=0)
        else:
            s129_days_ago = _parse_int(raw_s129_days, "s129_days_ago", row_num, row_errors, lo=0) if raw_s129_days else None

        months_on_book = 24
        if row.get("months_on_book"):
            months_on_book = _parse_int(row.get("months_on_book"), "months_on_book", row_num, row_errors, lo=0)

        if row_errors:
            errors.extend(row_errors)
            continue

        customer_name = pseudonymise_name(raw_name, acc_id) if mask_pii else guardrails.redact(raw_name)
        affordability = round(min(max(instalment / monthly_income, 0.01), 0.99), 3)
        accounts.append(
            {
                "account_id": acc_id,
                "customer_name": customer_name,
                "product": product,
                "product_name": data.PRODUCTS[product],
                "secured": product in data.SECURED,
                "balance": balance,
                "instalment": instalment,
                "arrears": arrears,
                "dpd": dpd,
                "segment": "Recoveries" if dpd > 180 else "Collections",
                "monthly_income": monthly_income,
                "affordability": affordability,
                "payments_6m": payments_6m,
                "broken_ptp": broken_ptp,
                "contact_rate": contact_rate,
                "digital_engaged": digital_engaged,
                "months_on_book": months_on_book,
                "last_payment_days": last_payment_days,
                "salary_day": salary_day,
                "contacts_7d": contacts_7d,
                "consent": {
                    "sms": sms_consent,
                    "whatsapp": whatsapp_consent,
                    "email": email_consent,
                },
                "flags": {
                    "debt_review": debt_review,
                    "deceased": deceased,
                    "sequestration": sequestration,
                    "disputed": disputed,
                    "hardship": hardship,
                },
                "s129_sent": s129_sent,
                "s129_days_ago": s129_days_ago,
            }
        )

    if not errors and not accounts:
        raise IngestError(["CSV file contains headers but zero account rows"])
    if errors:
        raise IngestError(errors[:50])

    return {
        "accounts": accounts,
        "row_count": len(accounts),
        "sha256": hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
        "mask_pii": bool(mask_pii),
    }


def generate_template_csv() -> str:
    """Return a clean 10-row synthetic CSV template matching REQUIRED_COLUMNS."""
    rows = [
        ["BOOK90001", "Thabo Mokoena", "PL", 75000, 2100, 38, 4200, 38, 4, 0, 0.72, "true", 18500, 25, 0, "true", "true", "true", "false", "false", "false", "false", "false", "false", ""],
        ["BOOK90002", "Lerato Dlamini", "CC", 24500, 1100, 22, 1100, 22, 5, 0, 0.68, "true", 14000, 25, 1, "true", "true", "true", "false", "false", "false", "false", "false", "false", ""],
        ["BOOK90003", "Sipho Naidoo", "VAF", 142000, 3600, 95, 14400, 95, 1, 2, 0.41, "false", 22000, 28, 1, "true", "false", "true", "false", "false", "false", "false", "false", "true", 28],
        ["BOOK90004", "Ayesha Khumalo", "HL", 920000, 9800, 130, 39200, 130, 2, 3, 0.32, "true", 38000, 25, 0, "true", "true", "true", "false", "false", "false", "false", "false", "true", 45],
        ["BOOK90005", "Johan Botha", "PL", 54000, 1800, 74, 5400, 74, 2, 1, 0.50, "true", 11500, 25, 0, "true", "true", "false", "true", "false", "false", "false", "false", "false", ""],
        ["BOOK90006", "Naledi Nkosi", "PL", 32000, 1250, 62, 3750, 62, 1, 1, 0.55, "true", 9000, 20, 1, "true", "true", "true", "false", "false", "false", "false", "true", "false", ""],
        ["BOOK90007", "Pieter Pillay", "CC", 19500, 950, 1210, 19500, 1210, 0, 4, 0.15, "false", 12000, 25, 0, "false", "false", "true", "false", "false", "false", "false", "false", "true", 900],
        ["BOOK90008", "Zanele Mahlangu", "VAF", 185000, 4200, 48, 8400, 48, 3, 0, 0.60, "true", 26000, 26, 0, "true", "true", "true", "false", "false", "false", "true", "false", "false", ""],
        ["BOOK90009", "Kagiso Molefe", "PL", 64000, 1950, 110, 7800, 110, 1, 2, 0.45, "false", 16500, 15, 2, "true", "false", "true", "false", "false", "false", "false", "false", "true", 6],
        ["BOOK90010", "Precious Ndlovu", "HL", 480000, 5600, 210, 28000, 210, 0, 2, 0.25, "false", 29000, 30, 0, "true", "false", "false", "false", "true", "false", "false", "false", "true", 120],
    ]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(REQUIRED_COLUMNS)
    writer.writerows(rows)
    return buf.getvalue()

