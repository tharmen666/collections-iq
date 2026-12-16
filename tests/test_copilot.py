"""GenAI copilot tests. The Claude path is tested with a fake client: no network, no cost."""
import json
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collectiq import copilot, engine, guardrails  # noqa: E402
from collectiq.llm import ClaudeProvider, OfflineProvider, get_provider  # noqa: E402
from test_collectiq import NOW, POL, base_account  # noqa: E402

TODAY = date(2026, 12, 14)  # Monday


def decision_for(a, p=0.4):
    return engine.decide(a, p, [], NOW, POL)


class FakeMessages:
    def __init__(self, payload=None, stop_reason="end_turn", raise_exc=None):
        self.payload, self.stop_reason, self.raise_exc, self.calls = payload, stop_reason, raise_exc, []

    def create(self, **kw):
        self.calls.append(kw)
        if self.raise_exc:
            raise self.raise_exc
        text = json.dumps(self.payload) if self.payload is not None else ""
        return SimpleNamespace(stop_reason=self.stop_reason, content=[SimpleNamespace(type="text", text=text)])


def fake_provider(**kw):
    msgs = FakeMessages(**kw)
    client = SimpleNamespace(messages=msgs, beta=SimpleNamespace(messages=msgs))
    return ClaudeProvider(client=client, model="claude-opus-5-5", foundry=False), msgs


class GuardrailTests(unittest.TestCase):
    def setUp(self):
        self.a = base_account()
        self.d = decision_for(self.a)

    def test_redaction(self):
        t = guardrails.redact("My ID is 8501015800088, card 4111 1111 1111 1111, cell 082 555 1234, mail a.b@x.co.za")
        for secret in ("8501015800088", "4111", "082 555 1234", "a.b@x.co.za"):
            self.assertNotIn(secret, t)

    def test_threats_and_offers_blocked(self):
        self.assertFalse(guardrails.check("Pay now or we will blacklist you", self.a, self.d)["passed"])
        self.assertFalse(guardrails.check("We can write off half of it", self.a, self.d)["passed"])

    def test_legal_mention_blocked_when_not_permitted(self):
        self.assertFalse(guardrails.check("Otherwise this goes to legal action", self.a, self.d)["passed"])

    def test_message_needs_opt_out_and_real_amounts(self):
        ok = f"Hi, your payment of R{self.a['arrears']:,.2f} is overdue. Reply STOP to opt out."
        self.assertTrue(guardrails.check(ok, self.a, self.d, kind="message")["passed"])
        self.assertFalse(guardrails.check("Your payment is overdue.", self.a, self.d, kind="message")["passed"])
        self.assertFalse(guardrails.check("Pay R1 234.00 now. Reply STOP", self.a, self.d, kind="message")["passed"])

    def test_clean_reply_passes(self):
        self.assertTrue(guardrails.check("Thanks, could you manage that by payday?", self.a, self.d)["passed"])


class OfflineCopilotTests(unittest.TestCase):
    def setUp(self):
        self.a = base_account(salary_day=25)
        self.d = decision_for(self.a)

    def s(self, text):
        return copilot.suggest(self.a, self.d, [], text, OfflineProvider(), TODAY)

    def test_intents(self):
        cases = {
            "I'm under debt review since March": "debt_review",
            "My husband passed away last month": "deceased",
            "This is not my account, I never opened it": "dispute",
            "I lost my job and I'm struggling": "hardship",
            "Stop calling me, I'll complain to the ombud": "complaint",
            "Sorry, wrong number": "third_party",
            "I can pay R500 on Friday": "partial_pay",
            "I'll pay it all on payday": "will_pay",
            "I'm driving, call me back": "callback",
        }
        for text, intent in cases.items():
            self.assertEqual(self.s(text)["intent"], intent, text)

    def test_promise_extraction(self):
        r = self.s("I can pay R500 on Friday")
        self.assertEqual(r["ptp_amount"], 500)
        self.assertEqual(r["ptp_date"], "2026-12-18")
        self.assertEqual(r["outcome_code"], "PTP")
        r = self.s("I'll pay it all on payday")
        self.assertEqual(r["ptp_date"], "2026-12-25")

    def test_offline_replies_pass_guardrails(self):
        for text in ["I lost my job", "not my debt", "I'm under debt review", "ok", "I can pay R100 tomorrow"]:
            self.assertTrue(self.s(text)["guardrail"]["passed"], text)

    def test_specialist_account_never_collects(self):
        a = base_account(flags={"debt_review": True})
        r = copilot.suggest(a, decision_for(a), [], "I can pay R500 now", OfflineProvider(), TODAY)
        self.assertIn("transfer you to our Debt Review Desk", r["suggested_reply"])
        self.assertNotRegex(r["suggested_reply"], r"(?i)\bpay")
        self.assertTrue(any(v.startswith("NCA s86") for v in r["guardrail"]["violations"]))

    def test_wrap_up(self):
        tx = [{"role": "agent", "text": "Hi"}, {"role": "customer", "text": "I lost my job but I can pay R300 on the 28th"}]
        w = copilot.wrap_up(self.a, self.d, tx, "Customer was calm", OfflineProvider(), TODAY)
        self.assertEqual(w["outcome_code"], "PTP")
        self.assertEqual(w["ptp_amount"], 300)
        self.assertIn("hardship", w["vulnerability"])
        w = copilot.wrap_up(self.a, self.d, [{"role": "customer", "text": "I was retrenched, I have no income"}], "",
                            OfflineProvider(), TODAY)
        self.assertEqual(w["outcome_code"], "HARDSHIP")
        self.assertEqual(copilot.wrap_up(self.a, self.d, [], "", OfflineProvider(), TODAY)["outcome_code"], "NO_CONTACT")

    def test_brief_and_message(self):
        b = copilot.brief(self.a, self.d, OfflineProvider())
        self.assertTrue(b["talking_points"])
        m = copilot.message(self.a, self.d, OfflineProvider())
        if m["message"]:
            self.assertTrue(m["guardrail"]["passed"])


class ClaudePathTests(unittest.TestCase):
    def setUp(self):
        self.a = base_account(customer_name="Thabo Mokoena")
        self.d = decision_for(self.a)

    def good(self, **over):
        p = {"intent": "will_pay", "suggested_reply": "Thanks Thabo, shall we say Friday?", "next_step": "Record PTP",
             "outcome_code": "PTP", "ptp_amount": 500, "ptp_date": "2026-12-18"}
        p.update(over)
        return p

    def test_uses_model_output_and_request_shape(self):
        prov, msgs = fake_provider(payload=self.good())
        r = copilot.suggest(self.a, self.d, [], "I can pay 500 on Friday. My ID is 8501015800088", prov, TODAY)
        self.assertEqual(r["source"], "claude")
        kw = msgs.calls[0]
        self.assertEqual(kw["model"], "claude-opus-5-5")
        self.assertEqual(kw["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(kw["fallbacks"], "default")
        prompt = kw["messages"][0]["content"]
        self.assertNotIn("8501015800088", prompt)   # PII redacted
        self.assertNotIn("Mokoena", prompt)         # surname never sent
        self.assertIn("<transcript>", prompt)

    def test_model_reply_with_threat_is_blocked(self):
        prov, _ = fake_provider(payload=self.good(suggested_reply="Pay or we will blacklist you"))
        r = copilot.suggest(self.a, self.d, [], "I can pay 500 on Friday", prov, TODAY)
        self.assertTrue(r["source"].startswith("offline"))
        self.assertNotIn("blacklist", r["suggested_reply"])

    def test_model_cannot_drop_conduct_signal(self):
        prov, _ = fake_provider(payload=self.good())
        r = copilot.suggest(self.a, self.d, [], "I'm under debt review but I can pay 500", prov, TODAY)
        self.assertEqual(r["intent"], "debt_review")
        self.assertIn("rule signal", r["source"])

    def test_refusal_and_errors_fall_back(self):
        prov, _ = fake_provider(payload=self.good(), stop_reason="refusal")
        self.assertEqual(copilot.suggest(self.a, self.d, [], "ok", prov, TODAY)["source"], "offline")
        prov, _ = fake_provider(raise_exc=RuntimeError("boom"))
        self.assertEqual(copilot.suggest(self.a, self.d, [], "ok", prov, TODAY)["source"], "offline")
        prov, _ = fake_provider(payload=None)
        self.assertEqual(copilot.brief(self.a, self.d, prov)["source"], "offline")

    def test_message_rewrite_guarded(self):
        prov, _ = fake_provider(payload={"message": "Hi Thabo, we can waive your fees. Reply STOP to opt out."})
        m = copilot.message(self.a, self.d, prov)
        if m["message"]:
            self.assertNotIn("waive", m["message"])

    def test_wrap_up_keeps_rule_vulnerabilities(self):
        prov, _ = fake_provider(payload={"summary": "Customer will pay.", "outcome_code": "PTP", "ptp_amount": 99999999,
                                         "ptp_date": None, "vulnerability": [], "follow_up": "none", "sentiment": "neutral"})
        w = copilot.wrap_up(self.a, self.d, [{"role": "customer", "text": "I was retrenched"}], "", prov, TODAY)
        self.assertIn("hardship", w["vulnerability"])
        self.assertIsNone(w["ptp_amount"])  # above balance -> discarded

    def test_default_provider_is_offline(self):
        import os
        os.environ.pop("COLLECTIQ_LLM", None)
        self.assertEqual(get_provider().name, "offline")


if __name__ == "__main__":
    unittest.main()
