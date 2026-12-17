"""Compliance guardrails: deterministic rules that run *before* any AI optimisation.

The rules encode the shape of South African collections obligations (National
Credit Act, Debt Collectors Act code of conduct, POPIA). Thresholds live in
``DEFAULT_POLICY`` so Compliance can own them as configuration. They are a
starting point for review with the bank's Legal & Compliance team, not legal
advice.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache


def _easter_sunday(year: int) -> date:
    """Gregorian Easter Sunday via the anonymous Meeus/Jones/Butcher computus."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


@lru_cache(maxsize=64)
def sa_public_holidays(year: int) -> frozenset[date]:
    """South African Public Holidays Act (Act 36 of 1994) for any year.

    Includes all 12 statutory holidays (10 fixed dates + Good Friday + Family Day)
    and Section 2(1): whenever any public holiday falls on a Sunday, the following
    Monday is automatically also a public holiday.
    """
    easter = _easter_sunday(year)
    base = [
        date(year, 1, 1),   # New Year's Day
        date(year, 3, 21),  # Human Rights Day
        easter - timedelta(days=2),  # Good Friday
        easter + timedelta(days=1),  # Family Day
        date(year, 4, 27),  # Freedom Day
        date(year, 5, 1),   # Workers' Day
        date(year, 6, 16),  # Youth Day
        date(year, 8, 9),   # National Women's Day
        date(year, 9, 24),  # Heritage Day
        date(year, 12, 16),  # Day of Reconciliation
        date(year, 12, 25),  # Christmas Day
        date(year, 12, 26),  # Day of Goodwill
    ]
    holidays = set(base)
    for d in base:
        if d.weekday() == 6:  # Sunday -> following Monday is also a public holiday
            holidays.add(d + timedelta(days=1))
    return frozenset(holidays)


def is_sa_public_holiday(d: date) -> bool:
    return d in sa_public_holidays(d.year)


# Backward-compatible export covering 2026-2027 (dynamic checks use is_sa_public_holiday)
SA_PUBLIC_HOLIDAYS = set(sa_public_holidays(2026) | sa_public_holidays(2027))

DEFAULT_POLICY = {
    # capacity & cost assumptions (Rand)
    "call_capacity": 120,
    "cost": {"monitor": 0, "sms": 0.35, "whatsapp": 0.60, "email": 0.05, "call": 22.0,
             "arrangement": 30.0, "s129": 55.0, "legal": 2500.0},
    "dca_commission": 0.18,
    # conduct
    "contact_cap_7d": 3,
    "contact_hours": {"weekday": (8, 20), "saturday": (8, 20)},  # Mon-Sat 08:00-20:00; Sundays & public holidays: none
    # legal pathway
    "s129_min_dpd": 60,
    "legal_min_dpd": 90,
    "legal_min_business_days_after_s129": 10,
    "legal_max_propensity": 0.35,  # don't litigate customers likely to cure
    # prescription (Prescription Act; NCA s126B bars collecting prescribed debt)
    "prescription_days": 3 * 365,
    "prescription_days_mortgage": 30 * 365,
    "prescription_watch_days": 900,
}

HARD_STOPS = [
    ("deceased", "Deceased estate", "Deceased Estates", "Stop collections; lodge claim against the estate."),
    ("sequestration", "Sequestration / insolvency", "Insolvency", "Stop collections; claim via trustee."),
    ("debt_review", "Under debt review (NCA s86)", "Debt Review Desk",
     "No direct collection or enforcement; deal through the debt counsellor."),
    ("disputed", "Debt disputed by customer", "Dispute Resolution",
     "Suspend collections until the dispute is resolved."),
    ("legal_rep_notified", "Legal representative notified (CFDC)", "Legal Liaison",
     "Stop direct debtor contact; route all communications strictly to the appointed legal representative."),
]

VOICE = {"call", "arrangement"}
OUTBOUND = {"sms", "whatsapp", "email", "call", "arrangement"}


def business_days_between(start: date, end: date) -> int:
    days, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5 and not is_sa_public_holiday(d):
            days += 1
    return days


def in_contact_window(dt: datetime, policy: dict = DEFAULT_POLICY) -> bool:
    if is_sa_public_holiday(dt.date()) or dt.weekday() == 6:
        return False
    lo, hi = policy["contact_hours"]["saturday" if dt.weekday() == 5 else "weekday"]
    return lo <= dt.hour < hi


def next_contact_slot(dt: datetime, policy: dict = DEFAULT_POLICY) -> datetime:
    slot = dt.replace(minute=0, second=0, microsecond=0)
    if slot < dt:
        slot += timedelta(hours=1)
    for _ in range(24 * 14):
        if in_contact_window(slot, policy):
            return slot
        slot += timedelta(hours=1)
    raise RuntimeError("no contact window in the next 14 days")


def evaluate(account: dict, today: date, policy: dict = DEFAULT_POLICY) -> dict:
    """Return the compliance verdict for an account.

    ``hard_stop`` set  -> the account leaves the collections strategy entirely.
    ``blocked``        -> treatments that may not be used, with the reason.
    ``checks``         -> the full, auditable checklist shown to agents and auditors.
    """
    checks, blocked, hard_stop = [], {}, None
    flags = account["flags"]

    for flag, label, team, action in HARD_STOPS:
        is_set = bool(flags.get(flag) or (flag == "legal_rep_notified" and account.get("legal_rep_notified")))
        if is_set:
            checks.append({"rule": label, "status": "fail", "detail": action})
            hard_stop = hard_stop or {"reason": label, "team": team, "action": action}
            if flag == "legal_rep_notified":
                for t in OUTBOUND:
                    blocked.setdefault(t, "Direct debtor contact blocked (Debt Collectors Act / CFDC Code): route strictly to debtor's legal representative")
        else:
            checks.append({"rule": label, "status": "pass", "detail": "Not applicable"})

    # POPIA Section 71 contest hold: pause automated escalation while human review is open
    if flags.get("popia_s71_contest") or account.get("popia_s71_paused"):
        for t in ("s129", "legal", "dca"):
            blocked.setdefault(t, "Automated escalation paused: open POPIA Section 71 human-review contest")
        checks.append({"rule": "POPIA s71 contest hold", "status": "warn",
                       "detail": "Open POPIA s71 representation/contest: automated escalation paused pending human reviewer decision."})

    # Prescription (NCA s126B; respects prescription_interrupted_date if supplied)
    limit = policy["prescription_days_mortgage"] if account["product"] == "HL" else policy["prescription_days"]
    lpd = account["last_payment_days"]
    if account.get("prescription_interrupted_date"):
        try:
            interrupted = date.fromisoformat(str(account["prescription_interrupted_date"])[:10])
            lpd = min(lpd, max(0, (today - interrupted).days))
        except ValueError:
            pass
    if lpd >= limit:
        checks.append({"rule": "Prescription", "status": "fail",
                       "detail": f"No payment/acknowledgement for {lpd} days: treat as prescribed. "
                                 "Collection prohibited (NCA s126B); refer to Legal for confirmation and write-off."})
        hard_stop = hard_stop or {"reason": "Possibly prescribed debt", "team": "Legal Review",
                                  "action": "Confirm prescription status; no collection activity."}
    elif account["product"] != "HL" and lpd >= policy["prescription_watch_days"]:
        checks.append({"rule": "Prescription", "status": "warn",
                       "detail": f"{limit - lpd} days until possible prescription. Prioritise contact and a written acknowledgement of debt."})
    else:
        checks.append({"rule": "Prescription", "status": "pass", "detail": "Well within prescription period"})

    # Vulnerability / hardship
    if flags.get("hardship"):
        for t in ("legal", "s129"):
            blocked[t] = "Customer in declared financial hardship: Customer Assist pathway first"
        checks.append({"rule": "Vulnerable customer", "status": "warn",
                       "detail": "Hardship declared: offer arrangement / debt-counselling information; no enforcement."})
    else:
        checks.append({"rule": "Vulnerable customer", "status": "pass", "detail": "No hardship flag"})

    # Consent (POPIA) per digital channel
    for ch in ("sms", "whatsapp", "email"):
        if not account["consent"].get(ch):
            blocked[ch] = f"No {ch.upper() if ch == 'sms' else ch.title()} consent on file (POPIA)"
    missing = [c for c in ("sms", "whatsapp", "email") if not account["consent"].get(c)]
    checks.append({"rule": "Channel consent", "status": "warn" if missing else "pass",
                   "detail": ("No consent for: " + ", ".join(missing)) if missing else "All digital channels consented"})

    # Contact frequency
    if account["contacts_7d"] >= policy["contact_cap_7d"]:
        for t in OUTBOUND:
            blocked.setdefault(t, f"Contact cap reached ({account['contacts_7d']} contacts in 7 days)")
        checks.append({"rule": "Contact frequency", "status": "fail",
                       "detail": f"{account['contacts_7d']} contacts in 7 days (cap {policy['contact_cap_7d']}). Outbound contact paused."})
    else:
        checks.append({"rule": "Contact frequency", "status": "pass",
                       "detail": f"{account['contacts_7d']} of {policy['contact_cap_7d']} contacts used this week"})

    # NCA s129 -> legal sequencing (uses explicit s129_delivered_date when present)
    s129_delivered = account.get("s129_delivered_date")
    if s129_delivered or account.get("s129_sent"):
        if s129_delivered:
            sent = date.fromisoformat(str(s129_delivered)[:10])
        else:
            sent = today - timedelta(days=account["s129_days_ago"])
        bd = business_days_between(sent, today)
        blocked["s129"] = "s129 notice already issued"
        if bd < policy["legal_min_business_days_after_s129"]:
            blocked["legal"] = f"Only {bd} business days since s129 notice (minimum {policy['legal_min_business_days_after_s129']})"
            checks.append({"rule": "NCA s129 notice", "status": "warn", "detail": blocked["legal"]})
        else:
            checks.append({"rule": "NCA s129 notice", "status": "pass",
                           "detail": f"Issued {sent.isoformat()} ({bd} business days ago); enforcement permitted"})
    else:
        if account["dpd"] < policy["s129_min_dpd"]:
            blocked["s129"] = f"Below {policy['s129_min_dpd']} DPD threshold"
        blocked["legal"] = "No s129 notice issued: legal action not permitted"
        checks.append({"rule": "NCA s129 notice", "status": "na" if account["dpd"] < policy["legal_min_dpd"] else "warn",
                       "detail": "Not issued"})

    if account["dpd"] < policy["legal_min_dpd"]:
        blocked.setdefault("legal", f"Below {policy['legal_min_dpd']} DPD threshold")

    return {"hard_stop": hard_stop, "blocked": blocked, "checks": checks}
