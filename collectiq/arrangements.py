"""Payment arrangements (promise-to-pay) and the automated follow-up engine.

Lifecycle:
    PROPOSED -> ACTIVE_PTP -> INSTALMENT_DUE -> PAID_ON_TIME | BROKEN_PTP -> CURED | ESCALATE_REVIEW

Each instalment gets payday-aligned follow-up milestones:
    REMINDER        T-2 days before the debit / payday   (customer contact)
    DUE_CHECK       T+0 evening: did the money arrive?   (system check, no contact)
    GRACE_OUTREACH  T+2 days, only if the instalment was missed  (customer contact)
A missed instalment re-scores the account immediately. A second broken promise
moves the arrangement to ESCALATE_REVIEW, which is where an Acknowledgment of
Debt or an external handover can be drafted (both behind human approval gates).

Every customer contact respects POPIA consent per channel, the weekly contact
cap and permitted contact hours. A contact that isn't allowed is skipped with
the reason, never sent.
"""
from __future__ import annotations

import hashlib
import math
import threading
from datetime import date, datetime, time, timedelta

from . import guardrails, policy as compliance

_LOCK = threading.RLock()

STATES = ["PROPOSED", "ACTIVE_PTP", "INSTALMENT_DUE", "PAID_ON_TIME", "BROKEN_PTP", "CURED", "ESCALATE_REVIEW"]
FREQUENCIES = {"once": None, "weekly": 7, "fortnightly": 14, "monthly": None}
BROKEN_ESCALATION_THRESHOLD = 2


class ArrangementError(ValueError):
    pass


def _r(x):
    return f"R{x:,.2f}".replace(",", " ")


def _next_day_of_month(start: date, day: int) -> date:
    d = start
    for _ in range(62):
        last = (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        if d.day == min(day, last.day):
            return d
        d += timedelta(days=1)
    raise ArrangementError("could not align to payday")


def _add_month(d: date, day: int) -> date:
    first_next = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return _next_day_of_month(first_next, day)


def _channel(account: dict) -> str | None:
    for ch in ("whatsapp", "sms", "email"):
        if account["consent"].get(ch):
            return ch
    return None


def create(account: dict, decision: dict, amount: float, instalments: int = 1, frequency: str = "monthly",
           payday_aligned: bool = True, first_debit_date: str | None = None, customer_agreed: bool = True,
           today: date | None = None, created_by: str = "agent.demo", lock: threading.RLock | None = None) -> dict:
    """Create a payment arrangement and its follow-up milestones."""
    with (lock or _LOCK):
        return _create_locked(account, decision, amount, instalments, frequency, payday_aligned,
                              first_debit_date, customer_agreed, today, created_by)


def _create_locked(account: dict, decision: dict, amount: float, instalments: int, frequency: str,
                   payday_aligned: bool, first_debit_date: str | None, customer_agreed: bool,
                   today: date | None, created_by: str) -> dict:
    today = today or date.today()
    if decision.get("hard_stop"):
        hs = decision["hard_stop"]
        raise ArrangementError(f"{hs['reason']}: {hs['action']} No arrangement may be made.")
    if frequency not in FREQUENCIES:
        raise ArrangementError(f"frequency must be one of {sorted(FREQUENCIES)}")
    amount = round(float(amount), 2)
    instalments = 1 if frequency == "once" else max(1, min(int(instalments), 24))
    if amount <= 0:
        raise ArrangementError("instalment amount must be positive")
    if amount * instalments > account["balance"] + 0.01:
        raise ArrangementError("arrangement total exceeds the outstanding balance")

    if first_debit_date:
        first = date.fromisoformat(first_debit_date)
        if first <= today:
            raise ArrangementError("first debit date must be in the future")
    elif payday_aligned:
        first = _next_day_of_month(today + timedelta(days=3), account["salary_day"])
    else:
        first = today + timedelta(days=7)

    dues, d = [], first
    for n in range(instalments):
        dues.append(d)
        if frequency == "monthly":
            d = _add_month(d, account["salary_day"] if payday_aligned else first.day)
        elif FREQUENCIES[frequency]:
            d = d + timedelta(days=FREQUENCIES[frequency])

    income = account.get("monthly_income") or 0
    monthly_equiv = amount * (30 / FREQUENCIES[frequency] if FREQUENCIES.get(frequency) else 1)
    affordability = round(monthly_equiv / income, 3) if income else None

    arr = {
        "account_id": account["account_id"], "state": "ACTIVE_PTP" if customer_agreed else "PROPOSED",
        "created_on": today.isoformat(), "created_by": created_by,
        "amount": amount, "instalments": instalments, "frequency": frequency, "payday_aligned": payday_aligned,
        "total": round(amount * instalments, 2), "affordability_ratio": affordability,
        "affordability_ok": affordability is None or affordability <= 0.35,
        "schedule": [{"n": i + 1, "due_date": dd.isoformat(), "amount": amount, "status": "SCHEDULED"}
                     for i, dd in enumerate(dues)],
        "milestones": [], "broken_count": 0, "history": [],
        "rescore": None,
    }
    for inst in arr["schedule"]:
        due = date.fromisoformat(inst["due_date"])
        arr["milestones"].append({"type": "REMINDER", "n": inst["n"], "label": "T-2 payday/debit reminder",
                                  "due_at": _slot(datetime.combine(due - timedelta(days=2), time(9))), "status": "PENDING"})
        arr["milestones"].append({"type": "DUE_CHECK", "n": inst["n"], "label": "T+0 due-date payment check",
                                  "due_at": datetime.combine(due, time(18)).isoformat(timespec="minutes"), "status": "PENDING"})
    _log(arr, "CREATED", f"{instalments} x {_r(amount)} ({frequency}{', payday-aligned' if payday_aligned else ''}), "
                         f"first debit {first.isoformat()}")
    return arr


def _slot(dt: datetime) -> str:
    return compliance.next_contact_slot(dt).isoformat(timespec="minutes")


def _log(arr, event, detail):
    arr["history"].append({"event": event, "detail": detail, "state": arr["state"]})


def activate(arr: dict, lock: threading.RLock | None = None) -> dict:
    with (lock or _LOCK):
        if arr["state"] != "PROPOSED":
            raise ArrangementError(f"cannot activate an arrangement in state {arr['state']}")
        arr["state"] = "ACTIVE_PTP"
        _log(arr, "ACTIVATED", "Customer agreement confirmed")
        return arr


def next_milestone(arr: dict) -> dict | None:
    return next((m for m in arr["milestones"] if m["status"] == "PENDING"), None)


def _simulated_payment(account: dict, p_pay: float, n: int) -> bool:
    """Deterministic stand-in for the payments feed: same account + instalment -> same answer."""
    h = int(hashlib.sha256(f"{account['account_id']}:{n}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return h < min(0.95, p_pay + 0.25)  # an agreed arrangement lifts the base propensity


def _contact(arr, m, account, kind_text, pol, amount) -> tuple[str, str]:
    """Send a reminder/outreach if lawful. Returns (status, detail)."""
    ch = _channel(account)
    if ch is None:
        return "SKIPPED", "POPIA: no consent on file for SMS, WhatsApp or email; queue for an agent call instead"
    when = datetime.fromisoformat(m["due_at"])
    # rolling 7-day window: contacts already on the account count for the first week from creation,
    # plus every message this engine sent in the 7 days before this one
    created = datetime.fromisoformat(arr["created_on"])
    baseline = account["contacts_7d"] if (when - created).days < 7 else 0
    recent = sum(1 for t in arr.setdefault("contact_log", [])
                 if timedelta(0) <= when - datetime.fromisoformat(t) < timedelta(days=7))
    if baseline + recent >= pol["contact_cap_7d"]:
        return "SKIPPED", f"Contact cap reached ({baseline + recent} contacts in 7 days, cap {pol['contact_cap_7d']}); not sent"
    text = kind_text + " Reply STOP to opt out."
    g = guardrails.check(text, account, {"treatment": ch, "candidates": [], "checks": []}, kind="message",
                         send_at=when, channel=ch, known_amounts=[amount],
                         contacts_7d=baseline + recent)
    if not g["passed"]:
        return "BLOCKED", "Guardrail: " + "; ".join(g["violations"])
    arr["contact_log"].append(when.isoformat(timespec="minutes"))
    return "SENT", f"{ch.upper() if ch == 'sms' else ch.title()} at {when:%a %d %b %H:%M}: {text}"


def run_next(arr: dict, account: dict, p_pay: float, rescorer=None, outcome: str | None = None,
             pol: dict = compliance.DEFAULT_POLICY, lock: threading.RLock | None = None) -> dict:
    """Execute the next pending milestone.

    ``outcome`` forces the payment result for a DUE_CHECK ("paid" or "missed"); otherwise a
    deterministic simulation stands in for the payments feed.
    ``rescorer(account) -> float`` re-scores the account after a broken promise.
    """
    with (lock or _LOCK):
        return _run_next_locked(arr, account, p_pay, rescorer, outcome, pol)


def _run_next_locked(arr: dict, account: dict, p_pay: float, rescorer, outcome: str | None,
                     pol: dict) -> dict:
    if arr["state"] == "PROPOSED":
        raise ArrangementError("arrangement is not active yet: confirm the customer's agreement first")
    m = next_milestone(arr)
    if m is None:
        return {"milestone": None, "state": arr["state"], "detail": "No follow-ups pending"}
    inst = arr["schedule"][m["n"] - 1]
    first = account["customer_name"].split()[0]

    if m["type"] == "REMINDER":
        status, detail = _contact(arr, m, account,
                                  f"Hi {first}, a reminder that your arrangement payment of {_r(inst['amount'])} is due on "
                                  f"{date.fromisoformat(inst['due_date']):%d %b}. Thank you for keeping to the plan.", pol, inst["amount"])
        m["status"], m["result"] = ("DONE" if status == "SENT" else status), detail
        arr["state"] = "INSTALMENT_DUE"
        inst["status"] = "DUE"

    elif m["type"] == "DUE_CHECK":
        paid = (outcome == "paid") if outcome in ("paid", "missed") else _simulated_payment(account, p_pay, m["n"])
        m["status"] = "DONE"
        if paid:
            inst["status"] = "PAID"
            arr["state"] = "PAID_ON_TIME"
            m["result"] = f"Payment of {_r(inst['amount'])} received on time"
            if all(i["status"] == "PAID" for i in arr["schedule"]):
                arr["state"] = "CURED"
                m["result"] += ". All instalments paid: arrangement CURED"
        else:
            inst["status"] = "MISSED"
            arr["broken_count"] += 1
            account["broken_ptp"] += 1
            arr["state"] = "BROKEN_PTP"
            new_p = rescorer(account) if rescorer else max(0.01, p_pay * 0.6)
            arr["rescore"] = {"before": round(p_pay, 3), "after": round(new_p, 3)}
            m["result"] = (f"Instalment {inst['n']} missed: broken promise #{arr['broken_count']}. "
                           f"Account re-scored: P(pay) {p_pay:.0%} -> {new_p:.0%}")
            due = date.fromisoformat(inst["due_date"])
            idx = arr["milestones"].index(m)
            arr["milestones"].insert(idx + 1, {"type": "GRACE_OUTREACH", "n": inst["n"], "label": "T+2 broken-PTP grace outreach",
                                               "due_at": _slot(datetime.combine(due + timedelta(days=2), time(9))),
                                               "status": "PENDING"})

    elif m["type"] == "GRACE_OUTREACH":
        status, detail = _contact(arr, m, account,
                                  f"Hi {first}, we didn't receive your arrangement payment of {_r(inst['amount'])}. "
                                  "If something has changed, tap 'Get help' or call us so we can find a plan that works.", pol, inst["amount"])
        m["status"], m["result"] = ("DONE" if status == "SENT" else status), detail
        if arr["broken_count"] >= BROKEN_ESCALATION_THRESHOLD:
            arr["state"] = "ESCALATE_REVIEW"
            for later in arr["milestones"]:
                if later["status"] == "PENDING":
                    later["status"] = "CANCELLED"
            m["result"] += (f". {arr['broken_count']} broken promises: escalated for review "
                            "(Acknowledgment of Debt or external handover, both need supervisor approval)")

    _log(arr, m["type"], m.get("result", ""))
    return {"milestone": m, "state": arr["state"], "detail": m.get("result", "")}


def broken_total(account: dict, arr: dict | None) -> int:
    """Broken promises on record (the arrangement's misses are already added to the account)."""
    return account["broken_ptp"]


def months_to_settle(balance: float, monthly: float) -> int:
    return math.ceil(balance / monthly) if monthly > 0 else 0
