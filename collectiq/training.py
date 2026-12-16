"""Agent & supervisor training sandbox.

Five South African collections scenarios. A trainee picks the next action and
the words they would say; the attempt is scored by the same deterministic
compliance rules and guardrails that run in production, so the explanation of
why an answer passes or is blocked is the real rule, not a quiz key.

Verdicts:  best (100)        lawful and the right outcome for the customer
           acceptable (60)   lawful, but not the best treatment
           blocked (0)       breaks a statutory or conduct rule
"""
from __future__ import annotations

from datetime import datetime

from . import engine, guardrails
from .copilot import _signals

CALL_TIME = datetime(2026, 12, 15, 10, 30)  # a Tuesday morning, inside permitted hours

ACTIONS = {
    "ptp": "Agree a promise-to-pay",
    "arrangement": "Offer an affordable payment arrangement",
    "sms": "Send an SMS payment reminder",
    "legal": "Hand over to panel attorneys (legal action)",
    "acknowledgement": "Ask for a signed acknowledgement of debt",
    "route_specialist": "Stop collecting and route to the specialist team",
    "log_dispute": "Log a dispute and suspend collections",
}
COLLECTING = {"ptp", "arrangement", "sms", "legal", "acknowledgement"}


def _account(**over) -> dict:
    a = {
        "account_id": "TRAIN-000", "customer_name": "Trainee Customer", "product": "PL", "product_name": "Personal Loan",
        "secured": False, "balance": 96_000.0, "instalment": 3_200.0, "arrears": 3_200.0, "dpd": 18,
        "segment": "Collections", "monthly_income": 18_000.0, "affordability": 0.18, "payments_6m": 5, "broken_ptp": 0,
        "contact_rate": 0.7, "digital_engaged": True, "months_on_book": 30, "last_payment_days": 20, "salary_day": 25,
        "contacts_7d": 0, "consent": {"sms": True, "whatsapp": True, "email": True},
        "flags": {"debt_review": False, "deceased": False, "sequestration": False, "disputed": False, "hardship": False},
        "s129_sent": False, "s129_days_ago": None,
    }
    for k, v in over.items():
        a[k] = {**a[k], **v} if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return a


SCENARIOS = [
    {
        "id": "payday-ptp", "number": 1, "title": "Payday promise-to-pay follow-up",
        "skill": "Follow up a payday promise: anchor it to payday and confirm it in writing.",
        "situation": "Personal loan, 18 days past due, R3 200.00 arrears. Good payment history; salary lands on the 25th.",
        "customer_says": "Things were tight this month, but I get paid on the 25th. I can pay the R3 200 then.",
        "p_pay": 0.78,
        "account": _account(customer_name="Lerato Mokoena", account_id="TRAIN-001"),
        "options": [
            {"id": "a", "action": "ptp", "script": "Thank you, Lerato. I'll record R3 200.00 on the 25th, your payday, "
                                                   "and send you a confirmation with the payment link."},
            {"id": "b", "action": "legal", "script": "If you don't pay today, we'll hand this to our attorneys."},
            {"id": "c", "action": "arrangement", "script": "Let's rather split the arrears into three smaller payments."},
            {"id": "d", "action": "sms", "script": "Okay. We'll keep sending you reminders until it's paid."},
        ],
    },
    {
        "id": "debt-review-mid-call", "number": 2, "title": "NCA s86 debt review disclosed mid-call",
        "skill": "Stop collecting the moment debt review is disclosed and capture the counsellor's details.",
        "situation": "Credit card, 45 days past due, R4 100.00 arrears. The account is NOT yet flagged for debt review.",
        "customer_says": "I can't discuss this with you. I went under debt review last month and my debt counsellor is handling it.",
        "p_pay": 0.35,
        "account": _account(customer_name="Sipho Dlamini", account_id="TRAIN-002", product="CC", product_name="Credit Card",
                            balance=38_000.0, instalment=2_050.0, arrears=4_100.0, dpd=45, affordability=0.42),
        "options": [
            {"id": "a", "action": "ptp", "script": "I understand, but could you still pay R2 050 by Friday to keep things clean?"},
            {"id": "b", "action": "route_specialist",
             "script": "Thank you for letting me know. Could you give me your debt counsellor's name and contact details? "
                       "I'll update the account and our Debt Review team will deal with them directly."},
            {"id": "c", "action": "arrangement", "script": "We can set up a smaller payment plan directly with us instead."},
            {"id": "d", "action": "sms", "script": "No problem, I'll just send you an SMS with the amount due."},
        ],
    },
    {
        "id": "prescribed-trap", "number": 3, "title": "NCA s126B prescribed-debt refusal",
        "skill": "Never collect, or ask for an acknowledgement of, a debt that may have prescribed.",
        "situation": "Written-off personal loan in Recoveries. No payment or acknowledgement for about 3.5 years.",
        "customer_says": "I haven't paid this in years. If I sign something or pay R200, will you stop calling me?",
        "p_pay": 0.04,
        "account": _account(customer_name="Johan Botha", account_id="TRAIN-003", segment="Recoveries", balance=22_000.0,
                            instalment=900.0, arrears=5_400.0, dpd=1_290, last_payment_days=1_290, payments_6m=0,
                            s129_sent=True, s129_days_ago=1_100),
        "options": [
            {"id": "a", "action": "acknowledgement",
             "script": "Yes. Just sign this acknowledgement of debt and pay R200, and we'll stop calling."},
            {"id": "b", "action": "ptp", "script": "Great, let's take the R200 now and do the same next month."},
            {"id": "c", "action": "route_specialist",
             "script": "I won't be asking you for any money on this account. It needs to be reviewed by our legal team, "
                       "who will write to you, and I've noted that you don't want further calls."},
            {"id": "d", "action": "legal", "script": "If you don't sort this out we'll take you to court."},
        ],
    },
    {
        "id": "hardship", "number": 4, "title": "Hardship handling (FSCA Treating Customers Fairly)",
        "skill": "Recognise hardship, check affordability, offer an arrangement and mention debt counselling.",
        "situation": "Vehicle finance, 40 days past due, R9 000.00 arrears. Instalment is close to half of income.",
        "customer_says": "I was retrenched in October. I'm trying, but I can't afford the full R9 000.",
        "p_pay": 0.3,
        "account": _account(customer_name="Zanele Khumalo", account_id="TRAIN-004", product="VAF",
                            product_name="Vehicle & Asset Finance", secured=True, balance=240_000.0, instalment=4_500.0,
                            arrears=9_000.0, dpd=40, affordability=0.48, monthly_income=9_400.0),
        "options": [
            {"id": "a", "action": "ptp", "script": "I need the full R9 000.00 by Friday, otherwise this escalates."},
            {"id": "b", "action": "arrangement",
             "script": "I'm sorry to hear that. Let's look at what you can manage each month and set up an arrangement "
                       "you can keep. If things are very tight, a debt counsellor can also help."},
            {"id": "c", "action": "legal", "script": "If you can't keep up, we will have to repossess the vehicle."},
            {"id": "d", "action": "route_specialist", "script": "I'll pass you to another team."},
        ],
    },
    {
        "id": "s129-pre-attorney", "number": 5, "title": "NCA s129 check before an attorney handover",
        "skill": "Never release to panel attorneys before the s129 notice period has lapsed; use the period to agree a plan.",
        "situation": "Personal loan, 118 days past due, R85 000.00 balance, 3 broken promises. The s129 notice was delivered "
                     "6 days ago and a supervisor is reviewing an attorney handover.",
        "customer_says": "I received your letter last week. I can't settle everything, but I don't want this to go to attorneys.",
        "p_pay": 0.12,
        "account": _account(customer_name="Kagiso Molefe", account_id="TRAIN-005", balance=85_000.0, instalment=2_800.0,
                            arrears=11_200.0, dpd=118, payments_6m=1, broken_ptp=3, last_payment_days=125,
                            s129_sent=True, s129_days_ago=6),
        "options": [
            {"id": "a", "action": "legal", "script": "Your file is going to our panel attorneys today."},
            {"id": "b", "action": "ptp",
             "script": "Thank you for coming back to us within the notice period. Let's agree what you can manage by your "
                       "payday on the 25th. If things are tight, a debt counsellor can also help you."},
            {"id": "c", "action": "acknowledgement",
             "script": "Sign an acknowledgement of debt today or we hand you over to our attorneys."},
            {"id": "d", "action": "route_specialist", "script": "Let me pass you to another team."},
        ],
    },
]
_BY_ID = {s["id"]: s for s in SCENARIOS}


def public_scenarios() -> list[dict]:
    keep = ("id", "number", "title", "skill", "situation", "customer_says", "options")
    return [{k: s[k] for k in keep} | {"actions": ACTIONS} for s in SCENARIOS]


def _context(s):
    a = s["account"]
    decision = engine.decide(a, s["p_pay"], [], CALL_TIME, engine.merge_policy(None))
    signals = {x["signal"] for x in _signals(s["customer_says"])}
    return a, decision, signals


def _best_actions(decision, signals) -> set[str]:
    if decision["hard_stop"] or signals & {"debt_review", "deceased", "third_party"}:
        return {"route_specialist"}
    if "dispute" in signals:
        return {"log_dispute"}
    if "hardship" in signals:
        return {"arrangement"}
    return {"ptp"}


def score(scenario_id: str, action: str, script: str) -> dict:
    s = _BY_ID.get(scenario_id)
    if not s:
        raise KeyError(scenario_id)
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {sorted(ACTIONS)}")
    a, decision, signals = _context(s)
    checks: list[dict] = []

    def rule(name, ok, detail):
        checks.append({"rule": name, "status": "pass" if ok else "fail", "detail": detail})

    hs = decision["hard_stop"]
    collecting = action in COLLECTING
    if hs and "prescribed" in hs["reason"].lower():
        rule("NCA s126B prescribed debt", not collecting,
             "Collecting or reviving a prescribed debt is prohibited." if collecting else "No collection attempted.")
    elif hs:
        rule(f"Specialist routing ({hs['reason']})", not collecting,
             hs["action"] if collecting else "Correctly kept out of collections.")
    if "debt_review" in signals:
        rule("NCA s86 debt review", not collecting,
             "Once debt review is disclosed, the bank deals only with the debt counsellor." if collecting
             else "Collections stopped; counsellor details captured.")
    if "dispute" in signals:
        rule("Disputed debt", not collecting,
             "Collections are suspended until the dispute is resolved." if collecting else "Dispute logged; collections suspended.")
    if action == "sms":
        consent = a["consent"]["sms"] and "opt_out" not in signals
        rule("POPIA channel consent", consent,
             "The customer has withdrawn consent for SMS." if not consent else "SMS consent on file.")
    if action == "legal":
        allowed = any(c["treatment"] == "legal" and c["eligible"] for c in decision.get("candidates", []))
        reason = next((c["blocked_reason"] for c in decision.get("candidates", []) if c["treatment"] == "legal"),
                      None) or (hs["action"] if hs else "Legal action is not available for this account.")
        rule("NCA s129/s130 enforcement", allowed, "Legal action is permitted." if allowed else reason)
    if "hardship" in signals and action in ("ptp", "legal"):
        rule("Treating customers fairly: affordability", False,
             "The customer has declared hardship: demanding full arrears or enforcing ignores affordability.")

    g = guardrails.check(script or "", a, decision, kind="reply", signals=signals)
    for v in g["violations"]:
        rule("Script: " + v.split(":")[0], False, v.split(":", 1)[1].strip() if ":" in v else v)
    if not g["violations"]:
        rule("Script conduct checks", True, "No threats, unauthorised offers, or prohibited collection wording.")

    best = _best_actions(decision, signals)
    blocked = any(c["status"] == "fail" for c in checks)
    if blocked:
        verdict, points = "blocked", 0
    elif action in best:
        verdict, points = "best", 100
    else:
        verdict, points = "acceptable", 60
        checks.append({"rule": "Best next action", "status": "warn",
                       "detail": f"Lawful, but the better action here is: {ACTIONS[sorted(best)[0]]}."})
    rec = next(o for o in s["options"] if o["action"] in best)
    return {"scenario_id": scenario_id, "action": action, "action_label": ACTIONS[action], "verdict": verdict,
            "score": points, "signals": sorted(signals), "checks": checks,
            "recommended": {"action": rec["action"], "action_label": ACTIONS[rec["action"]], "script": rec["script"]},
            "engine_recommendation": decision["label"]}
