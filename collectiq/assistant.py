"""Agent assist: compliant customer messages and call guides built from the decision.

Template-based and deterministic, so every word sent to a customer can be
approved by Compliance. The GenAI copilot (copilot.py) can personalise the
wording, but its output is checked by guardrails.py and falls back to these
templates when it fails.
"""
from __future__ import annotations


def _r(x: float) -> str:
    return f"R{x:,.2f}".replace(",", " ")


def draft(account: dict, decision: dict) -> dict:
    first = account["customer_name"].split()[0]
    t = decision["treatment"]
    arrears, product = _r(account["arrears"]), account["product_name"]
    hardship = account["flags"]["hardship"] or account["affordability"] > 0.4
    out = {"channel": None, "message": None, "call_guide": [], "do_not": [
        "Threaten legal action that is not permitted or intended",
        "Discuss the debt with anyone other than the verified customer",
        "Contact outside permitted hours or after the customer asks to stop",
    ]}

    if t == "specialist":
        out["call_guide"] = [f"Do not collect. {decision['notes'][0]}",
                             f"Transfer the case to {decision['team']} with the full history."]
        return out
    if t == "monitor":
        out["call_guide"] = ["No contact today: the model expects this account to self-cure.",
                             "The account comes back into the queue automatically if no payment lands by the next cycle."]
        return out

    if t in ("sms", "whatsapp", "email"):
        out["channel"] = t
        msg = (f"Hi {first}, your {product} payment of {arrears} is overdue. "
               "Pay securely in the app or via the link, or choose a date that suits you. ")
        if hardship:
            msg += "If money is tight, tap 'Get help' to set up a plan you can afford. "
        msg += "Reply STOP to opt out of these reminders."
        out["message"] = msg

    if t in ("call", "arrangement"):
        out["channel"] = "voice"
        out["call_guide"] = [
            "Introduce yourself and the bank, and say the call is recorded.",
            "Verify identity (ID number + one security question) before discussing the account.",
            f"State the facts: {product}, {arrears} in arrears, {account['dpd']} days past due.",
        ]
        if t == "arrangement":
            plan = account["arrears"] / 3
            out["call_guide"] += [
                "Ask an open question about their current situation; listen for hardship signs.",
                f"Offer an arrangement: 3 x {_r(plan)} on top of the instalment, aligned to payday (day {account['salary_day']}).",
                "If they cannot afford it, explain debt counselling and refer to Customer Assist.",
            ]
        else:
            out["call_guide"] += [
                "Ask for full payment of arrears; if not possible, get a specific promise-to-pay date and amount.",
                f"Suggest payday (day {account['salary_day']}) as the PTP date.",
            ]
        out["call_guide"] += ["Confirm the agreement and send a written confirmation by their consented channel.",
                              "Log the outcome (PTP / RPC / no contact / dispute / hardship)."]

    if t == "s129":
        out["channel"] = "registered post / email"
        out["call_guide"] = ["Generate the s129 notice from the approved legal template.",
                             "Deliver by registered post to the chosen domicilium address and keep proof of delivery.",
                             "The notice must set out the customer's right to approach a debt counsellor, "
                             "alternative dispute resolution, consumer court or ombud."]
    if t == "legal":
        out["call_guide"] = ["Confirm s129 delivery proof and the elapsed business days.",
                             "Assemble the pack: agreement, statement, s129 proof, contact history.",
                             "Hand over to the panel attorney via the legal-matter interface."]
    if t == "dca":
        out["call_guide"] = ["Check the agency is registered with the Council for Debt Collectors.",
                             "Send the placement file with consent flags and contact restrictions attached.",
                             "Agency fees are capped and may not be added to the customer's debt beyond the legal limits."]
    return out
