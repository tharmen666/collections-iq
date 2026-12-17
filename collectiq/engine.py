"""Next-Best-Action decision engine + champion/challenger simulator.

Pipeline per account:
  1. compliance.evaluate()      -> hard stops and blocked treatments (never overridden)
  2. propensity model           -> P(pay within 30 days) + reason codes
  3. response model             -> expected value of every eligible treatment
  4. portfolio optimiser        -> allocate scarce agent capacity by marginal value
  5. scheduler                  -> lawful contact slot, aligned to payday where useful

The response model's lift and recovery assumptions are illustrative. In
production they are learned from champion/challenger outcome data.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta

from . import policy as compliance

TREATMENTS = {
    "monitor": {"label": "Monitor: self-cure expected", "team": "Automated"},
    "sms": {"label": "SMS reminder + pay link", "team": "Digital"},
    "whatsapp": {"label": "WhatsApp self-service journey", "team": "Digital"},
    "email": {"label": "Email statement + pay link", "team": "Digital"},
    "call": {"label": "Outbound agent call", "team": "Early Collections"},
    "arrangement": {"label": "Proactive payment arrangement", "team": "Customer Assist"},
    "s129": {"label": "Issue NCA s129 notice", "team": "Legal Prep"},
    "legal": {"label": "Hand over for legal action", "team": "Legal"},
    "dca": {"label": "Place with external agency (DCA)", "team": "Recoveries"},
}

BUCKETS = ["1-30", "31-60", "61-90", "91-120", "121-180", "Recoveries"]


def bucket(dpd: int) -> str:
    if dpd > 180:
        return "Recoveries"
    for b, hi in zip(BUCKETS, (30, 60, 90, 120, 180)):
        if dpd <= hi:
            return b
    return "Recoveries"


def _lift(t: str, a: dict) -> float:
    stressed = a["flags"]["hardship"] or a["affordability"] > 0.4
    return {
        "sms": 0.03 + (0.03 if a["digital_engaged"] else 0),
        "whatsapp": 0.10 if a["digital_engaged"] else 0.02,
        "email": 0.02,
        "call": 0.22 * a["contact_rate"],
        "arrangement": (0.30 if stressed else 0.08) * max(a["contact_rate"], 0.3),
        "s129": 0.07,
    }.get(t, 0.0)


def outcome(t: str, a: dict, p: float, pol: dict) -> dict:
    """Expected probability, amount and cost for treatment ``t``."""
    cost = pol["cost"].get(t, 0.0)
    if t == "legal":
        recover = a["balance"] * (0.65 if a["secured"] else 0.35) * 0.85  # discounted over ~12 months
        p_t = 0.3 + 0.4 * p
        attrition = p * a["balance"] * 0.05  # lost relationship value of a customer who would have cured
        return {"p": p_t, "amount": recover, "cost": cost + attrition}
    if t == "dca":
        p_t = 0.2 + 0.5 * p
        amount = a["balance"] * 0.3
        return {"p": p_t, "amount": amount, "cost": pol["dca_commission"] * p_t * amount}
    amount = a["arrears"] * (0.75 if t == "arrangement" else 1.0)
    return {"p": p + _lift(t, a) * (1 - p), "amount": amount, "cost": cost}


def _value(o: dict) -> float:
    return o["p"] * o["amount"] - o["cost"]


def _candidates(a: dict, p: float, verdict: dict, pol: dict) -> list[dict]:
    allowed = ["monitor", "sms", "whatsapp", "email", "call", "arrangement"]
    if a["segment"] == "Recoveries":
        allowed = ["monitor", "sms", "whatsapp", "email", "call", "arrangement", "legal", "dca"]
    elif a["dpd"] >= pol["s129_min_dpd"]:
        allowed += ["s129", "legal"]
    out = []
    for t in allowed:
        o = outcome(t, a, p, pol)
        reason = verdict["blocked"].get(t)
        if t == "legal" and not reason and p > pol["legal_max_propensity"]:
            reason = f"Propensity {p:.0%} > {pol['legal_max_propensity']:.0%}: likely to cure, litigation not justified"
        out.append({"treatment": t, "label": TREATMENTS[t]["label"], "p": round(o["p"], 3),
                    "expected_amount": round(o["amount"], 2), "cost": round(o["cost"], 2),
                    "value": round(_value(o), 2), "eligible": reason is None, "blocked_reason": reason})
    # s129 is a prerequisite for enforcement: credit it with part of the legal option value
    s129 = next((c for c in out if c["treatment"] == "s129" and c["eligible"]), None)
    if s129 and p <= pol["legal_max_propensity"]:
        legal_value = _value(outcome("legal", a, p, pol))
        s129["value"] = round(s129["value"] + 0.25 * max(0.0, legal_value), 2)
    out.sort(key=lambda c: (c["eligible"], c["value"]), reverse=True)
    return out


def _schedule(t: str, a: dict, now: datetime, pol: dict) -> datetime | None:
    if t in ("monitor", "s129", "legal", "dca"):
        return None
    slot = compliance.next_contact_slot(now, pol)
    if t in ("sms", "whatsapp", "email"):
        # payday-aligned nudge: if salary lands in the next 5 days, send that morning
        for d in range(0, 6):
            day = (now + timedelta(days=d)).date()
            if day.day == a["salary_day"]:
                target = datetime(day.year, day.month, day.day, 9)
                if target > now:
                    return compliance.next_contact_slot(target, pol)
    return slot


def decide(a: dict, p: float, reasons: list[dict], now: datetime, pol: dict) -> dict:
    verdict = compliance.evaluate(a, now.date(), pol)
    base = {
        "account_id": a["account_id"], "customer_name": a["customer_name"], "product": a["product"],
        "balance": a["balance"], "arrears": a["arrears"], "dpd": a["dpd"], "bucket": bucket(a["dpd"]),
        "segment": a["segment"], "p_pay": round(p, 3), "reasons": reasons,
        "checks": verdict["checks"], "hard_stop": verdict["hard_stop"],
    }
    if verdict["hard_stop"]:
        hs = verdict["hard_stop"]
        return {**base, "treatment": "specialist", "label": f"Route to {hs['team']}", "team": hs["team"],
                "value": 0.0, "uplift": 0.0, "candidates": [], "priority": 0.0, "scheduled_for": None,
                "notes": [hs["action"]]}

    if pol.get("ai_kill_switch"):
        t = champion_treatment(a, verdict)
        if t in ("legal", "dca") or t in verdict["blocked"]:
            t = "monitor"
        return {**base, "treatment": t, "label": f"{TREATMENTS[t]['label']} (Rules-Only)",
                "team": TREATMENTS[t]["team"], "value": 0.0, "uplift": 0.0,
                "candidates": [], "priority": round(float(a["arrears"]), 2),
                "scheduled_for": _iso(_schedule(t, a, now, pol)),
                "notes": ["Emergency AI Kill Switch active: pure statutory rules + manual review only (propensity overrides disabled)."]}

    cands = _candidates(a, p, verdict, pol)
    best = cands[0]
    monitor = next(c for c in cands if c["treatment"] == "monitor")
    notes = []
    urgency = 1.0
    if a["dpd"] <= 180 and a["dpd"] % 30 >= 24:
        urgency = 1.3
        notes.append(f"Rolls to next bucket in {30 - a['dpd'] % 30} days")
    if any(c["status"] == "warn" and c["rule"] == "Prescription" for c in verdict["checks"]):
        urgency = max(urgency, 1.5)
        notes.append("Prescription risk: obtain acknowledgement of debt")
    uplift = best["value"] - monitor["value"]
    return {**base, "treatment": best["treatment"], "label": best["label"],
            "team": TREATMENTS[best["treatment"]]["team"], "value": best["value"], "uplift": round(uplift, 2),
            "candidates": cands, "priority": round(max(uplift, 0) * urgency, 2),
            "scheduled_for": _iso(_schedule(best["treatment"], a, now, pol)), "notes": notes}


def _iso(dt):
    return dt.isoformat(timespec="minutes") if dt else None


def allocate_capacity(decisions: list[dict], accounts: dict, now: datetime, pol: dict) -> list[dict]:
    """Give the scarce agent capacity to the accounts where a call beats the best
    non-voice option by the largest margin; everyone else falls back."""
    if pol.get("ai_kill_switch"):
        return decisions
    voice = [d for d in decisions if d["treatment"] in compliance.VOICE]

    def margin(d):
        alt = next((c for c in d["candidates"] if c["eligible"] and c["treatment"] not in compliance.VOICE), None)
        return d["value"] - (alt["value"] if alt else 0.0), alt

    voice.sort(key=lambda d: margin(d)[0], reverse=True)
    for d in voice[pol["call_capacity"]:]:
        _, alt = margin(d)
        if alt is None:
            continue
        monitor = next(c for c in d["candidates"] if c["treatment"] == "monitor")
        d.update(treatment=alt["treatment"], label=alt["label"], team=TREATMENTS[alt["treatment"]]["team"],
                 value=alt["value"], uplift=round(alt["value"] - monitor["value"], 2),
                 scheduled_for=_iso(_schedule(alt["treatment"], accounts[d["account_id"]], now, pol)))
        d["priority"] = round(max(d["uplift"], 0), 2)
        d["notes"] = d["notes"] + ["Agent capacity reached: re-routed to best digital/no-cost treatment"]
    return decisions


def run_strategy(accounts: list[dict], scores: dict, explanations: dict, now: datetime, pol: dict) -> list[dict]:
    decisions = [decide(a, scores[a["account_id"]], explanations[a["account_id"]], now, pol) for a in accounts]
    return allocate_capacity(decisions, {a["account_id"]: a for a in accounts}, now, pol)


# ------------------------------------------------------------ champion (BAU)

def champion_treatment(a: dict, verdict: dict) -> str:
    """Typical rules-based, bucket-driven strategy (what most banks run today)."""
    dpd = a["dpd"]
    if a["segment"] == "Recoveries":
        return "dca"
    if dpd <= 30:
        return "sms" if "sms" not in verdict["blocked"] else "call"
    if dpd <= 60:
        return "call"
    if dpd <= 90 or "legal" in verdict["blocked"]:
        return "s129" if "s129" not in verdict["blocked"] else "call"
    return "legal"


def simulate(accounts: list[dict], scores: dict, explanations: dict, now: datetime, pol: dict) -> dict:
    """Expected 30-day outcome of champion vs AI challenger on the same book.
    Both strategies are bound by the same compliance rules and agent capacity."""
    challenger = run_strategy(accounts, scores, explanations, now, pol)

    champ_rows = []
    for a in accounts:
        v = compliance.evaluate(a, now.date(), pol)
        if v["hard_stop"]:
            champ_rows.append((a, "specialist"))
            continue
        t = champion_treatment(a, v)
        if t in v["blocked"]:
            t = "monitor"  # BAU also respects consent / contact caps
        champ_rows.append((a, t))
    # BAU fills agent capacity by highest balance first
    calls = sorted([r for r in champ_rows if r[1] in compliance.VOICE], key=lambda r: -r[0]["balance"])
    over = {id(r[0]) for r in calls[pol["call_capacity"]:]}
    champ_rows = [(a, "monitor" if id(a) in over else t) for a, t in champ_rows]

    def summarise(rows):
        tot = {"collected": 0.0, "cost": 0.0, "cures": 0.0, "legal_actions": 0, "calls": 0, "mix": {}}
        for a, t in rows:
            tot["mix"][t] = tot["mix"].get(t, 0) + 1
            if t == "specialist":
                continue
            o = outcome(t, a, scores[a["account_id"]], pol)
            tot["collected"] += o["p"] * o["amount"]
            tot["cost"] += o["cost"]
            tot["cures"] += o["p"]
            tot["legal_actions"] += t == "legal"
            tot["calls"] += t in compliance.VOICE
        tot["net"] = tot["collected"] - tot["cost"]
        return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in tot.items()}

    acc = {a["account_id"]: a for a in accounts}
    champ = summarise(champ_rows)
    chall = summarise([(acc[d["account_id"]], d["treatment"]) for d in challenger])
    return {
        "champion": champ, "challenger": chall,
        "uplift": {
            "net": round(chall["net"] - champ["net"], 2),
            "net_pct": round((chall["net"] - champ["net"]) / max(abs(champ["net"]), 1) * 100, 1),
            "cost_saving": round(champ["cost"] - chall["cost"], 2),
            "extra_cures": round(chall["cures"] - champ["cures"], 1),
        },
        "decisions": challenger,
    }


def merge_policy(overrides: dict | None) -> dict:
    pol = copy.deepcopy(compliance.DEFAULT_POLICY)
    for k, v in (overrides or {}).items():
        if k == "cost" and isinstance(v, dict):
            pol["cost"].update({ck: float(cv) for ck, cv in v.items() if ck in pol["cost"]})
        elif k in pol and not isinstance(pol[k], dict):
            pol[k] = type(pol[k])(v)
        elif k == "ai_kill_switch":
            pol["ai_kill_switch"] = bool(v)
    return pol
