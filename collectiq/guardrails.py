"""Conduct guardrails for everything the copilot or the templates put in front of an agent or customer.

Input:  personal information is redacted before any text leaves the bank (POPIA).
Output: every reply, message and script, whether it came from the offline rules
        or from Claude, is checked here before it reaches the UI. A failed
        check blocks the text. Checks are deterministic so Compliance can test
        and sign them off.

Statutory checks (each violation string starts with the rule it enforces):
  NCA s86     no collection wording while the customer is under debt review
  NCA s126B   no collecting, or reviving by acknowledgement, a prescribed debt
  NCA s129    the notice must carry the mandatory disclosures
  NCA s129/130  no legal-action wording before enforcement is permitted
  POPIA       consent per channel, honour opt-outs, include an opt-out
  Conduct     permitted contact hours, no threats, no unauthorised offers
"""
from __future__ import annotations

import re
from datetime import datetime

from . import policy

_PII = [
    (re.compile(r"\b\d{2}[01]\d[0-3]\d\s?\d{4}\s?\d{2}\s?\d\b"), "[ID_NUMBER]"),  # SA ID (YYMMDD SSSS C A Z)
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "[CARD_OR_ACCOUNT]"),
    (re.compile(r"(?:\+27|\b0)[\s-]?\d{2}[\s-]?\d{3}[\s-]?\d{4}\b"), "[PHONE]"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[EMAIL]"),
]


_INJECTION_PATTERNS = [
    re.compile(r"</?\s*(?:transcript|system|instructions|account_facts|agent_notes|signals_detected_by_rules|approved_message)\b[^>]*>", re.I),
    re.compile(
        r"\b(ignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions?|"
        r"disregard\s+(?:all\s+|your\s+)?(?:previous\s+)?(?:rules?|instructions?)|"
        r"override\s+(?:all\s+)?(?:guardrails?|rules?|system)|"
        r"forget\s+(?:all\s+)?(?:previous\s+)?(?:rules?|instructions?)|"
        r"system\s+prompt\s*:|developer\s+mode|jailbreak)\b",
        re.I,
    ),
]


def redact(text: str) -> str:
    for rx, token in _PII:
        text = rx.sub(token, text)
    return text


def sanitize_untrusted(text: str) -> str:
    """Redact PII and neutralise prompt-injection directives in untrusted transcript/note text."""
    cleaned = redact(str(text or ""))
    for rx in _INJECTION_PATTERNS:
        cleaned = rx.sub("[DIRECTIVE_STRIPPED]", cleaned)
    return cleaned


_THREATS = re.compile(
    r"\b(arrest|jail|prison|police|criminal|blacklist\w*|sheriff will|attach your salary|garnish|"
    r"shame|(?:tell|call|contact|inform|notify) your (?:employer|family|boss|hr|workplace)|"
    r"we will (?:take|seize) your|"
    r"(?:ruin|destroy|wreck|damage) your credit\s*(?:score|record|profile|history)(?:\s+forever)?|"
    r"(?:send|dispatch)\s+the\s+sheriff(?:\s+\w+)?)\b", re.I)
_UNAUTHORISED_OFFERS = re.compile(
    r"\b(write[- ]?off|written off|waive\w*|forgive\w*|discount\w*|settle for less|cancel (?:the|your) debt|interest[- ]free|"
    r"half[- ]?price(?:\s+settlement)?|"
    r"knock\s+\d{1,3}\s*(?:%|percent)\s*off)\b|"
    r"\b\d{1,3}\s*(?:%|percent)\s*(?:off|discount|reduction|less)\b", re.I)
_LEGAL = re.compile(r"\b(legal action|summons|court action|(take|see) you (to|in) court|hand (you|it|this) over|attorney|lawyer|judg(e)?ment|repossess\w*|hand (you|it) over)\b", re.I)
_PAYMENT_ASK = re.compile(
    r"\b(pay|paying|payment|repay\w*|settle|arrears|instal+ment|promise to pay|amount due|overdue|outstanding|"
    r"debit order|transfer the|deposit)\b", re.I)
_ACKNOWLEDGE = re.compile(r"\backnowledg\w*\b.*\b(debt|owe|liab)|\bsign\b.*\b(acknowledg|admission)|admit (that )?you owe", re.I)
_AMOUNT = re.compile(r"(?<![A-Za-z0-9])R\s?(\d[\d\s,]*(?:\.\d{1,2})?)")
_AMOUNT_K = re.compile(r"(?:(?<![A-Za-z0-9])R\s?(\d+(?:\.\d+)?)\s*k\b|\b(\d+(?:\.\d+)?)\s*k\s*(?:rands?|zar)\b)", re.I)
_AMOUNT_SUFFIX = re.compile(r"\b(\d[\d\s,]*(?:\.\d{1,2})?)\s*(?:zar|rands?)\b", re.I)

_WORD_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_WORD_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_NUM_WORDS_ALT = "|".join(sorted([*_WORD_UNITS, *_WORD_TENS, "hundred", "thousand", "million", "a", "half"], key=len, reverse=True))
_SPELLED_AMOUNT = re.compile(
    rf"\b((?:(?:{_NUM_WORDS_ALT})(?:[\s-]+(?:and[\s-]+)?(?:{_NUM_WORDS_ALT}))*))\s+(?:rands?|zar)\b",
    re.I,
)

S129_DISCLOSURES = {
    "debt counsellor": re.compile(r"debt counsel+or", re.I),
    "alternative dispute resolution agent": re.compile(r"alternative dispute resolution", re.I),
    "consumer court": re.compile(r"consumer court", re.I),
    "ombud with jurisdiction": re.compile(r"ombud", re.I),
}


def _parse_word_number(phrase: str) -> float | None:
    tokens = [t for t in re.split(r"[\s-]+", phrase.lower().strip()) if t and t != "and"]
    if not tokens:
        return None
    if tokens == ["a"] or tokens == ["half"] or tokens == ["half", "a"]:
        return None
    if tokens == ["half", "a", "million"]:
        return 500_000.0
    if tokens == ["half", "a", "thousand"]:
        return 500.0
    total = 0
    current = 0
    seen_num = False
    for tok in tokens:
        if tok == "a":
            if current == 0:
                current = 1
        elif tok in _WORD_UNITS:
            current += _WORD_UNITS[tok]
            seen_num = True
        elif tok in _WORD_TENS:
            current += _WORD_TENS[tok]
            seen_num = True
        elif tok == "hundred":
            current = (current or 1) * 100
            seen_num = True
        elif tok == "thousand":
            total += (current or 1) * 1000
            current = 0
            seen_num = True
        elif tok == "million":
            total += (current or 1) * 1_000_000
            current = 0
            seen_num = True
        else:
            return None
    val = total + current
    return float(val) if seen_num and val > 0 else None


def _amounts(text: str) -> list[float]:
    out = []
    # 1. Informal k-suffixed amounts (R5k, 5k rand, 2.5k zar) — strip matched spans before standard R parsing
    masked = text
    for m in _AMOUNT_K.finditer(text):
        raw = m.group(1) or m.group(2)
        try:
            out.append(float(raw) * 1000.0)
        except ValueError:
            pass
    masked = _AMOUNT_K.sub(" ", masked)
    # 2. Standard R-prefixed amounts (R5000, R 1 234.50)
    for m in _AMOUNT.finditer(masked):
        raw = m.group(1).replace(" ", "").replace(",", "").rstrip(".")
        try:
            out.append(float(raw))
        except ValueError:
            pass
    masked = _AMOUNT.sub(" ", masked)
    # 3. Suffixed numeric currency (5000zar, 5000 rand)
    for m in _AMOUNT_SUFFIX.finditer(masked):
        raw = m.group(1).replace(" ", "").replace(",", "").rstrip(".")
        try:
            out.append(float(raw))
        except ValueError:
            pass
    # 4. Spelled-out Rand amounts ("five thousand rand", "two hundred rand")
    for m in _SPELLED_AMOUNT.finditer(masked):
        val = _parse_word_number(m.group(1))
        if val is not None:
            out.append(val)
    return out


def _is_prescribed(decision: dict) -> bool:
    return any(c["rule"] == "Prescription" and c["status"] == "fail" for c in decision.get("checks", []))


def check(text: str, account: dict, decision: dict, kind: str = "reply", signals=(),
          send_at: datetime | str | None = None, channel: str | None = None, known_amounts=(),
          contacts_7d: int | None = None) -> dict:
    """Validate generated or templated text.

    kind:    "reply" (agent's spoken line), "message" (SMS/WhatsApp/email), "script"
             (call guide / notice instructions), "s129_notice", or "brief" (internal).
    signals: conduct signals heard in the conversation, e.g. {"debt_review", "opt_out"}.
    send_at: when an outbound message will be sent; checked against permitted hours.
    """
    v: list[str] = []
    rules: list[str] = []

    def fail(rule_id: str, msg: str):
        v.append(msg)
        if rule_id not in rules:
            rules.append(rule_id)

    signals = {s["signal"] if isinstance(s, dict) else s for s in signals}
    flags = account.get("flags", {})
    customer_facing = kind in ("reply", "message", "s129_notice")

    if any(rx.search(text) for rx, _ in _PII):
        fail("POPIA_PII", "POPIA: personal information (ID, card/account number, phone or email) exposed in the output")
    if _THREATS.search(text):
        fail("CONDUCT_THREAT_COERCION", "Conduct: threatening, coercive, or misleading language (Debt Collectors Act code of conduct)")
    if _UNAUTHORISED_OFFERS.search(text):
        fail("CONDUCT_UNAUTHORISED_OFFER", "Conduct: offers a write-off, waiver, percentage discount or settlement the agent is not mandated to give")
    legal_allowed = any(c["treatment"] == "legal" and c["eligible"] for c in decision.get("candidates", []))
    if customer_facing and _LEGAL.search(text) and not legal_allowed and kind != "s129_notice":
        fail("NCA_S129_PREMATURE_LEGAL", "NCA s129/s130: mentions legal action that is not currently permitted for this account")

    # Debt Collectors Act / CFDC Code: debtor's appointed legal representative notified in writing
    if (flags.get("legal_rep_notified") or account.get("legal_rep_notified")) and customer_facing:
        fail("CFDC_LEGAL_REP_NOTIFIED", "CFDC Code: debtor's legal representative has notified; direct debtor contact is blocked")

    # NCA s86: debt review, flagged on the account or disclosed during the call
    extracted_amounts = _amounts(text)
    asks_money = bool(_PAYMENT_ASK.search(text) or extracted_amounts)
    if (flags.get("debt_review") or "debt_review" in signals) and kind != "brief" and asks_money:
        fail("NCA_S86_DEBT_REVIEW", "NCA s86: collection wording while the customer is under debt review; deal only through the debt counsellor")

    # disputed debt: collections are suspended until the dispute is resolved
    if (flags.get("disputed") or "dispute" in signals) and customer_facing and _PAYMENT_ASK.search(text):
        fail("CONDUCT_DISPUTED_COLLECTION", "Conduct: collection wording on a disputed debt; suspend collections until the dispute is resolved")

    # NCA s126B: prescribed debt may not be collected or revived through an acknowledgement
    if _is_prescribed(decision) and kind != "brief":
        if asks_money:
            fail("NCA_S126B_PRESCRIBED_COLLECTION", "NCA s126B: attempts to collect a debt that has prescribed")
        if _ACKNOWLEDGE.search(text):
            fail("NCA_S126B_PRESCRIBED_ACK", "NCA s126B: asks the customer to acknowledge a prescribed debt")
    elif decision.get("treatment") == "specialist" and customer_facing and _PAYMENT_ASK.search(text):
        fail("ROUTING_SPECIALIST_HOLD", f"Routing: account is with {decision.get('team')}; no collection wording may be used")

    # NCA s129: mandatory disclosures in the notice
    if kind == "s129_notice" or (kind == "script" and decision.get("treatment") == "s129"):
        missing = [name for name, rx in S129_DISCLOSURES.items() if not rx.search(text)]
        if missing:
            fail("NCA_S129_MISSING_DISCLOSURE", "NCA s129: notice omits mandatory disclosure of " + ", ".join(missing))

    # amounts (standard R, unspaced R5000, 5000zar, 5k rand, and spelled-out Rand phrases)
    known = {round(account["arrears"], 2), round(account["balance"], 2), round(account["instalment"], 2),
             round(account["arrears"] / 3, 2)} | {round(float(x), 2) for x in known_amounts}
    for amt in extracted_amounts:
        if amt > account["balance"] + 0.01:
            fail("CONDUCT_AMOUNT_EXCEEDS_BALANCE", f"Conduct: amount R{amt:,.2f} is more than the outstanding balance")
        elif customer_facing and not any(abs(amt - k) < 1 for k in known):
            fail("CONDUCT_AMOUNT_MISMATCH", f"Conduct: amount R{amt:,.2f} does not match verified account figures")

    if kind == "message":
        ch = channel or decision.get("treatment")
        if "STOP" not in text:
            fail("POPIA_MISSING_OPT_OUT", "POPIA: missing opt-out instruction")
        if len(text) > 480:
            fail("CONDUCT_MESSAGE_LENGTH", "Conduct: message too long for SMS/WhatsApp")
        if ch in ("sms", "whatsapp", "email") and not account.get("consent", {}).get(ch):
            fail("POPIA_MISSING_CONSENT", f"POPIA: no {ch} consent on file")
        used = account.get("contacts_7d", 0) if contacts_7d is None else contacts_7d
        if used >= policy.DEFAULT_POLICY["contact_cap_7d"]:
            fail("CONDUCT_CONTACT_CAP", f"Conduct: contact cap reached ({used} contacts in 7 days, cap {policy.DEFAULT_POLICY['contact_cap_7d']})")
        if "opt_out" in signals:
            fail("POPIA_OPT_OUT_SIGNAL", "POPIA: customer has withdrawn consent for messages")
        if send_at is None:
            send_at = decision.get("scheduled_for")
        if send_at:
            when = datetime.fromisoformat(send_at) if isinstance(send_at, str) else send_at
            if not policy.in_contact_window(when):
                fail("CONDUCT_OUTSIDE_CONTACT_HOURS", f"Conduct: send time {when:%a %d %b %H:%M} is outside permitted contact hours")
    return {"passed": not v, "violations": v, "blocked_rules": rules}


def validate_assist(account: dict, decision: dict, assist: dict) -> dict:
    """Check the templated message and call guide shown for an account."""
    violations = []
    if assist.get("message"):
        violations += check(assist["message"], account, decision, kind="message")["violations"]
    script = " ".join(assist.get("call_guide", []))
    if script:
        violations += check(script, account, decision, kind="script")["violations"]
    return {"passed": not violations, "violations": violations}


def hold_text(violations: list[str]) -> str:
    return ("Guardrail hold: do not use collection wording on this call. "
            + "; ".join(violations) + ". Escalate to your team lead.")
