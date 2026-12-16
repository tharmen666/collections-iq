"""Acknowledgment of Debt (AOD) packs and external handovers, behind human-in-the-loop hard gates.

Nothing in this module issues an AOD or releases an account to an external
party on its own. Drafting runs the statutory gate and produces a pack in a
PENDING_HITL_* state; only a named supervisor's APPROVE (checked again against
the gate at that moment, and by someone other than the drafter) moves it on.
Every draft and decision is written to the SHA-256 audit chain by the caller.

Statutory gate (South Africa):
  NCA s126B   prescribed debt: no AOD (it would revive the debt) and no handover
  NCA s86     under debt review: deal only through the debt counsellor
  NCA s129    attorney track only after the notice and 10 business days, above a minimum balance
  Also: deceased, sequestration and disputed accounts stay with specialist teams.

The interest and fee breakdown is illustrative (synthetic data) and the AOD
wording is a draft for the bank's legal team to approve, not legal advice.
"""
from __future__ import annotations

import hashlib
import math
import threading
from datetime import date, timedelta

from . import policy as compliance

_LOCK = threading.RLock()

# Panels are configuration. Panel and firm names are generic placeholders for the demo;
# each deployment configures its own panels.
PANELS = {
    "INSURER_PANEL_COLLECTOR": {"label": "Credit Insurer Panel", "insurer": "Credit insurer (configured per deployment)",
                                "firms": ["Insurer Panel Collector A", "Insurer Panel Collector B"], "commission": 0.12},
    "EXTERNAL_DCA": {"label": "External DCA Panel", "insurer": None,
                     "firms": ["External DCA A", "External DCA B"], "commission": 0.18},
    "PANEL_ATTORNEY": {"label": "Panel Attorneys", "insurer": None,
                       "firms": ["Panel Attorney A"], "commission": None},
}
GATE_CONFIG = {
    "broken_ptp_threshold": 2,
    "attorney_min_balance": 10_000.0,
    "aod_min_balance": 50_000.0,
    "aod_min_term_months": 12,
    "max_aod_term_months": 60,
    "affordability_limit": 0.35,
    "monthly_service_fee": 69.0,  # NCA maximum monthly service fee (illustrative)
}


class GateBlocked(Exception):
    def __init__(self, checks):
        self.checks = checks
        super().__init__("; ".join(c["detail"] for c in checks if c["status"] == "fail"))


class MakerCheckerError(ValueError):
    """Raised when the approver matches the drafter (maker-checker violation)."""
    pass


def _r(x):
    return f"R{x:,.2f}".replace(",", " ")


def _check(rule, ok, detail, warn=False):
    return {"rule": rule, "status": "pass" if ok else ("warn" if warn else "fail"), "detail": detail}


def _base_gate(account: dict, today: date, pol: dict) -> list[dict]:
    flags = account["flags"]
    limit = pol["prescription_days_mortgage"] if account["product"] == "HL" else pol["prescription_days"]
    lpd = account["last_payment_days"]
    if account.get("prescription_interrupted_date"):
        try:
            interrupted = date.fromisoformat(str(account["prescription_interrupted_date"])[:10])
            lpd = min(lpd, max(0, (today - interrupted).days))
        except ValueError:
            pass
    prescribed = lpd >= limit
    checks = [
        _check("NCA s126B prescription", not prescribed,
               f"No payment or acknowledgement for {lpd} days: the debt may have prescribed. "
               "An AOD would unlawfully revive it, and it may not be collected or handed over."
               if prescribed else f"Not prescribed ({lpd} days since last payment/interruption, limit {limit})."),
        _check("NCA s86 debt review", not flags.get("debt_review"),
               "Under debt review: deal only through the debt counsellor." if flags.get("debt_review")
               else "Not under debt review."),
    ]
    for flag, label in (("deceased", "Deceased estate"), ("sequestration", "Sequestration"), ("disputed", "Disputed debt")):
        if flags.get(flag):
            checks.append(_check(label, False, f"{label}: stays with the specialist team."))
    return checks


def _s129(account: dict, today: date, pol: dict) -> dict:
    s129_delivered = account.get("s129_delivered_date")
    if not s129_delivered and not account.get("s129_sent"):
        return _check("NCA s129 notice", False, "No s129 notice delivered: enforcement not permitted.")
    if s129_delivered:
        sent = date.fromisoformat(str(s129_delivered)[:10])
    else:
        sent = today - timedelta(days=account["s129_days_ago"])
    bd = compliance.business_days_between(sent, today)
    need = pol["legal_min_business_days_after_s129"]
    return _check("NCA s129 notice", bd >= need,
                  f"Delivered {sent.isoformat()}; {bd} business days elapsed (minimum {need})."
                  if bd >= need else f"Delivered {sent.isoformat()}; only {bd} of {need} business days have elapsed.")


def _ref(prefix: str, *parts) -> str:
    return prefix + "-" + hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:10].upper()


# ----------------------------------------------------------------------- AOD

def draft_aod(account: dict, arrangement: dict | None, today: date, drafted_by: str = "agent.demo",
              monthly_instalment: float | None = None, pol: dict = compliance.DEFAULT_POLICY,
              lock: threading.RLock | None = None) -> dict:
    with (lock or _LOCK):
        return _draft_aod_locked(account, arrangement, today, drafted_by, monthly_instalment, pol)


def _draft_aod_locked(account: dict, arrangement: dict | None, today: date, drafted_by: str,
                      monthly_instalment: float | None, pol: dict) -> dict:
    cfg = GATE_CONFIG
    checks = _base_gate(account, today, pol)
    if any(c["status"] == "fail" for c in checks):
        raise GateBlocked(checks)

    monthly = round(float(monthly_instalment or (arrangement or {}).get("amount") or account["instalment"]), 2)
    if monthly <= 0:
        raise ValueError("monthly instalment must be positive")
    floor = math.ceil(account["balance"] / cfg["max_aod_term_months"] * 100) / 100
    raised = monthly < floor
    monthly = max(monthly, floor)  # the schedule must settle the debt within the maximum term
    term = math.ceil(round(account["balance"] / monthly, 6))
    triggers = []
    if account["broken_ptp"] >= cfg["broken_ptp_threshold"]:
        triggers.append(f"{account['broken_ptp']} broken promises-to-pay")
    if account["balance"] >= cfg["aod_min_balance"]:
        triggers.append(f"high balance ({_r(account['balance'])})")
    if term >= cfg["aod_min_term_months"]:
        triggers.append(f"long-term restructure ({term} months)")
    checks.append(_check("AOD warranted", bool(triggers),
                         ("Triggers: " + ", ".join(triggers)) if triggers else
                         "No trigger (repeated broken PTPs, high balance or long-term restructure): use a normal arrangement."))
    ratio = monthly / account["monthly_income"] if account.get("monthly_income") else 1
    checks.append(_check("Affordability", ratio <= cfg["affordability_limit"],
                         f"Instalment is {ratio:.0%} of monthly income (limit {cfg['affordability_limit']:.0%}).", warn=True))
    if raised:
        checks.append(_check("Term limit", True, f"Instalment raised to {_r(monthly)} so the debt settles within "
                                                 f"{cfg['max_aod_term_months']} months.", warn=True))
        checks[-1]["status"] = "warn"
    if any(c["status"] == "fail" for c in checks):
        raise GateBlocked(checks)

    # illustrative breakdown of the balance (synthetic data)
    cycles = min(6, max(1, math.ceil(account["dpd"] / 30)))
    fees = round(min(cycles * cfg["monthly_service_fee"], account["balance"] * 0.05), 2)
    interest = round(min(account["arrears"] * 0.08, account["balance"] * 0.1), 2)
    capital = round(account["balance"] - fees - interest, 2)
    in_duplum_ok = (fees + interest) <= capital  # NCA s103(5): default charges may not exceed the unpaid balance
    checks.append(_check("NCA s103(5) in duplum", in_duplum_ok,
                         f"Default interest and fees {_r(fees + interest)} do not exceed the capital {_r(capital)}."
                         if in_duplum_ok else "Default charges exceed the capital: in duplum breached."))
    if not in_duplum_ok:
        raise GateBlocked(checks)

    first = today + timedelta(days=7)
    schedule, d, left = [], first, account["balance"]
    for n in range(1, term + 1):
        amt = round(min(monthly, left), 2)
        schedule.append({"n": n, "due_date": d.isoformat(), "amount": amt})
        left = round(left - amt, 2)
        d = (d.replace(day=1) + timedelta(days=32)).replace(day=min(account["salary_day"], 28))
    return {
        "type": "AOD", "account_id": account["account_id"], "status": "PENDING_HITL_AOD_APPROVAL",
        "reference": _ref("AOD", account["account_id"], today.isoformat(), monthly),
        "drafted_by": drafted_by, "drafted_on": today.isoformat(),
        "customer": account["customer_name"], "product": account["product_name"],
        "terms": {
            "principal_debt": account["balance"],
            "breakdown": {"capital": capital, "interest_lawful_nca": interest, "fees_lawful_nca": fees,
                          "note": "Illustrative split of the synthetic balance"},
            "monthly_instalment": monthly, "term_months": term, "first_payment": first.isoformat(),
            "schedule_preview": schedule[:6], "final_payment": schedule[-1],
            "default_clause": "If any instalment is not paid in full within 7 days of its due date, the full outstanding "
                              "balance may become due (acceleration), subject to the National Credit Act, including "
                              "the s129 notice before any legal enforcement.",
            "consumer_rights": "You may approach a debt counsellor, alternative dispute resolution agent, consumer court "
                               "or ombud with jurisdiction. Signing this acknowledgment does not waive any right under the NCA.",
            "prescription_note": "This acknowledgment interrupts prescription (Prescription Act s14) and is only offered "
                                 "on debt that has not prescribed (NCA s126B).",
        },
        "checks": checks, "decision": None,
    }


# ------------------------------------------------------------------ handover

def draft_handover(account: dict, panel_type: str, arrangement: dict | None, today: date,
                   drafted_by: str = "agent.demo", pol: dict = compliance.DEFAULT_POLICY,
                   lock: threading.RLock | None = None) -> dict:
    with (lock or _LOCK):
        return _draft_handover_locked(account, panel_type, arrangement, today, drafted_by, pol)


def _draft_handover_locked(account: dict, panel_type: str, arrangement: dict | None, today: date,
                           drafted_by: str, pol: dict) -> dict:
    if panel_type not in PANELS:
        raise ValueError(f"panel_type must be one of {sorted(PANELS)}")
    cfg = GATE_CONFIG
    checks = _base_gate(account, today, pol)
    broken = account["broken_ptp"]
    checks.append(_check("Broken-PTP threshold", broken >= cfg["broken_ptp_threshold"],
                         f"{broken} broken promises on record (threshold {cfg['broken_ptp_threshold']})."))
    if panel_type == "PANEL_ATTORNEY":
        checks.append(_s129(account, today, pol))
        checks.append(_check("Minimum balance for litigation", account["balance"] >= cfg["attorney_min_balance"],
                             f"Balance {_r(account['balance'])} (minimum {_r(cfg['attorney_min_balance'])})."))
        checks.append(_check("Vulnerable customer", not account["flags"].get("hardship"),
                             "Declared hardship: no litigation; Customer Assist first." if account["flags"].get("hardship")
                             else "No hardship flag."))
    else:
        s129 = _s129(account, today, pol)
        s129["status"] = "pass" if s129["status"] == "pass" else "warn"
        s129["detail"] += " (Not required for soft collections; required before any enforcement.)"
        checks.append(s129)
    if any(c["status"] == "fail" for c in checks):
        raise GateBlocked(checks)

    panel = PANELS[panel_type]
    firm = panel["firms"][int(hashlib.sha256(account["account_id"].encode()).hexdigest(), 16) % len(panel["firms"])]
    history = []
    if arrangement:
        history = [{"event": h["event"], "detail": h["detail"]} for h in arrangement["history"]]
    pack = {
        "type": "HANDOVER", "account_id": account["account_id"], "status": "PENDING_HITL_HANDOVER_APPROVAL",
        "panel_type": panel_type, "panel_label": panel["label"], "assigned_firm": firm,
        "reference": _ref("HO", account["account_id"], panel_type, today.isoformat()),
        "drafted_by": drafted_by, "drafted_on": today.isoformat(), "customer": account["customer_name"],
        "pack": {
            "statement_of_account": {"product": account["product_name"], "balance": account["balance"],
                                     "arrears": account["arrears"], "instalment": account["instalment"],
                                     "days_past_due": account["dpd"], "last_payment_days_ago": account["last_payment_days"]},
            "ptp_and_followup_history": history or [{"event": "NONE", "detail": "No arrangement on record in CollectIQ"}],
            "broken_ptp_count": broken,
            "s129_status": next(c for c in checks if c["rule"] == "NCA s129 notice"),
            "clearances": {c["rule"]: c["status"] for c in checks},
            "popia_basis": "Processing necessary to pursue the bank's legitimate interest and perform the credit agreement "
                           "(POPIA s11(1)(b) and (f)); the panel acts as an operator under a written s21 agreement. "
                           "Only the minimum data needed for collection is shared; consent flags and contact restrictions travel with the file.",
            "commission_rate": panel["commission"],
            "credit_insurer": None if not panel["insurer"] else {
                "insurer": panel["insurer"],
                "policy_reference": _ref("DEMO-POL", account["account_id"]),
                "claim_reference": _ref("DEMO-CLM", account["account_id"], today.isoformat()),
                "note": "Synthetic references for demonstration",
            },
        },
        "checks": checks, "decision": None,
    }
    return pack


# ----------------------------------------------------------------- HITL gate

def decide(item: dict, account: dict, approver_name: str, decision: str, notes: str, today: date,
           panel_type: str | None = None, pol: dict = compliance.DEFAULT_POLICY,
           lock: threading.RLock | None = None) -> dict:
    """Record a supervisor decision. Raises ValueError for an invalid request and GateBlocked
    if the statutory gate fails at approval time."""
    with (lock or _LOCK):
        pending = {"AOD": "PENDING_HITL_AOD_APPROVAL", "HANDOVER": "PENDING_HITL_HANDOVER_APPROVAL"}[item["type"]]
        if item["status"] != pending:
            raise ValueError(f"nothing pending: status is {item['status']}")
        approver_name = (approver_name or "").strip()
        notes = (notes or "").strip()
        if decision not in ("APPROVE", "REJECT"):
            raise ValueError('decision must be "APPROVE" or "REJECT"')
        if len(approver_name) < 3:
            raise ValueError("approver_name is required")
        if not notes:
            raise ValueError("a reason note is required")
        if approver_name.lower() == str(item["drafted_by"]).lower():
            raise MakerCheckerError("maker-checker: the approver must be a different person from the drafter")
        if item["type"] == "HANDOVER" and panel_type != item["panel_type"]:
            raise ValueError(f"panel_type must match the drafted pack ({item['panel_type']})")

        if decision == "APPROVE":
            # re-run the gate: the account may have changed since drafting
            if item["type"] == "AOD":
                draft_aod(account, None, today, item["drafted_by"], item["terms"]["monthly_instalment"], pol, lock=lock)
                item["status"] = "APPROVED_AOD_ISSUED"
            else:
                draft_handover(account, item["panel_type"], None, today, item["drafted_by"], pol, lock=lock)
                item["status"] = "APPROVED_HANDOVER_RELEASED"
                item["export_reference"] = _ref("EXPORT", item["reference"], approver_name)
        else:
            item["status"] = "REJECTED_REVISE_TERMS" if item["type"] == "AOD" else "REJECTED_HANDOVER"
        item["decision"] = {"approver_name": approver_name, "decision": decision, "notes": notes, "date": today.isoformat()}
        return item
