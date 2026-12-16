"""Unit + integration tests. Run: python -m unittest discover -s tests -v"""
import copy
import sys
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collectiq import assistant, data, engine, model, policy  # noqa: E402

NOW = datetime(2026, 12, 14, 10, 0)  # a Monday
POL = engine.merge_policy(None)


def base_account(**over):
    a = data.generate_accounts(1, seed=99)[0]
    a.update(product="PL", secured=False, segment="Collections", dpd=45, arrears=6000, balance=80000,
             last_payment_days=50, contacts_7d=0, s129_sent=False, s129_days_ago=None, digital_engaged=True,
             contact_rate=0.6, affordability=0.2,
             flags={"debt_review": False, "deceased": False, "sequestration": False, "disputed": False, "hardship": False},
             consent={"sms": True, "whatsapp": True, "email": True})
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            a[k] = {**a[k], **v}
        else:
            a[k] = v
    return a


class ModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hist = data.generate_accounts(3000, seed=1)
        cls.train, cls.test = hist[:2200], hist[2200:]
        cls.m = model.PropensityModel().fit(cls.train)

    def test_discrimination(self):
        s = [self.m.predict(a) for a in self.test]
        self.assertGreater(model.auc(s, [a["_paid_30d"] for a in self.test]), 0.78)

    def test_calibration_is_monotonic_enough(self):
        s = [self.m.predict(a) for a in self.test]
        cal = model.calibration(s, [a["_paid_30d"] for a in self.test], bins=5)
        self.assertLess(cal[0]["actual"], cal[-1]["actual"])
        for c in cal:
            self.assertLess(abs(c["predicted"] - c["actual"]), 0.15)

    def test_directional_sanity(self):
        good = base_account(dpd=5, payments_6m=6, broken_ptp=0)
        bad = base_account(dpd=170, payments_6m=0, broken_ptp=5, last_payment_days=200)
        self.assertGreater(self.m.predict(good), self.m.predict(bad))

    def test_reason_codes(self):
        r = self.m.explain(self.test[0], top=3)
        self.assertEqual(len(r), 3)
        self.assertTrue(all(r[i]["impact"] ** 2 >= r[i + 1]["impact"] ** 2 for i in range(2)))

    def test_psi_detects_drift(self):
        s = [self.m.predict(a) for a in self.test]
        drifted = [self.m.predict(a) for a in data.generate_accounts(800, seed=5, drift=1.0)]
        same = [self.m.predict(a) for a in data.generate_accounts(800, seed=6)]
        self.assertGreater(model.psi(s, drifted), model.psi(s, same))

    def test_auc_known_values(self):
        self.assertEqual(model.auc([0.1, 0.2, 0.3, 0.4], [False, False, True, True]), 1.0)
        self.assertEqual(model.auc([0.4, 0.3, 0.2, 0.1], [False, False, True, True]), 0.0)


class ComplianceTests(unittest.TestCase):
    def decide(self, a, p=0.2, pol=POL):
        return engine.decide(a, p, [], NOW, pol)

    def test_hard_stops_leave_collections(self):
        for flag, team in [("debt_review", "Debt Review Desk"), ("deceased", "Deceased Estates"),
                           ("sequestration", "Insolvency"), ("disputed", "Dispute Resolution")]:
            d = self.decide(base_account(flags={flag: True}))
            self.assertEqual(d["treatment"], "specialist", flag)
            self.assertEqual(d["team"], team)

    def test_no_legal_without_s129(self):
        d = self.decide(base_account(dpd=150, arrears=30000), p=0.05)
        legal = next(c for c in d["candidates"] if c["treatment"] == "legal")
        self.assertFalse(legal["eligible"])
        self.assertNotEqual(d["treatment"], "legal")

    def test_no_legal_inside_business_day_window(self):
        # sent 7 calendar days ago, crossing a weekend and the 16 Dec holiday is irrelevant here: < 10 business days
        d = self.decide(base_account(dpd=150, s129_sent=True, s129_days_ago=7), p=0.05)
        self.assertFalse(next(c for c in d["candidates"] if c["treatment"] == "legal")["eligible"])

    def test_legal_allowed_after_window_for_low_propensity(self):
        d = self.decide(base_account(dpd=150, s129_sent=True, s129_days_ago=30, balance=300000), p=0.05)
        self.assertTrue(next(c for c in d["candidates"] if c["treatment"] == "legal")["eligible"])

    def test_ai_holds_back_legal_for_likely_curers(self):
        d = self.decide(base_account(dpd=150, s129_sent=True, s129_days_ago=30, balance=300000), p=0.8)
        legal = next(c for c in d["candidates"] if c["treatment"] == "legal")
        self.assertFalse(legal["eligible"])
        self.assertIn("likely to cure", legal["blocked_reason"])

    def test_hardship_blocks_enforcement(self):
        d = self.decide(base_account(dpd=150, s129_sent=True, s129_days_ago=30, flags={"hardship": True}), p=0.05)
        self.assertNotIn(d["treatment"], ("legal", "s129"))

    def test_consent_respected(self):
        d = self.decide(base_account(consent={"sms": False, "whatsapp": False, "email": False}, contact_rate=0.02), p=0.5)
        self.assertNotIn(d["treatment"], ("sms", "whatsapp", "email"))

    def test_contact_cap_pauses_outbound(self):
        d = self.decide(base_account(contacts_7d=3))
        self.assertNotIn(d["treatment"], policy.OUTBOUND)

    def test_prescribed_unsecured_debt_stopped(self):
        d = self.decide(base_account(segment="Recoveries", dpd=1200, last_payment_days=1200))
        self.assertEqual(d["treatment"], "specialist")

    def test_mortgage_not_prescribed_at_three_years(self):
        d = self.decide(base_account(product="HL", secured=True, segment="Recoveries", dpd=1200, last_payment_days=1200,
                                     balance=900000, arrears=60000))
        self.assertNotEqual(d["treatment"], "specialist")

    def test_contact_window(self):
        self.assertFalse(policy.in_contact_window(datetime(2026, 12, 13, 10)))  # Sunday
        self.assertFalse(policy.in_contact_window(datetime(2026, 12, 16, 10)))  # Day of Reconciliation
        self.assertFalse(policy.in_contact_window(datetime(2026, 12, 14, 21)))  # weekday evening
        self.assertFalse(policy.in_contact_window(datetime(2026, 12, 19, 20, 30)))  # Saturday evening
        self.assertTrue(policy.in_contact_window(datetime(2026, 12, 19, 14)))       # Saturday afternoon (Mon-Sat 08-20)
        self.assertTrue(policy.in_contact_window(datetime(2026, 12, 19, 9)))
        self.assertEqual(policy.next_contact_slot(datetime(2026, 12, 15, 20, 30)), datetime(2026, 12, 17, 8))

    def test_scheduled_slots_are_lawful(self):
        accts = data.generate_accounts(300, seed=4)
        for a in accts:
            d = engine.decide(a, 0.5, [], datetime(2026, 12, 12, 19, 45), POL)
            if d["scheduled_for"]:
                self.assertTrue(policy.in_contact_window(datetime.fromisoformat(d["scheduled_for"])))

    def test_business_days(self):
        self.assertEqual(policy.business_days_between(date(2026, 12, 11), date(2026, 12, 18)), 4)  # skips w/e + 16 Dec


class PortfolioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hist = data.generate_accounts(2000, seed=1)
        m = model.PropensityModel().fit(hist)
        cls.accts = data.generate_accounts(600, seed=3)
        cls.scores = {a["account_id"]: m.predict(a) for a in cls.accts}
        cls.expl = {a["account_id"]: m.explain(a) for a in cls.accts}

    def test_capacity_respected(self):
        pol = engine.merge_policy({"call_capacity": 25})
        ds = engine.run_strategy(self.accts, self.scores, self.expl, NOW, pol)
        self.assertLessEqual(sum(d["treatment"] in policy.VOICE for d in ds), 25)

    def test_challenger_not_worse_than_champion(self):
        r = engine.simulate(self.accts, self.scores, self.expl, NOW, POL)
        self.assertGreaterEqual(r["challenger"]["net"], r["champion"]["net"])

    def test_every_decision_is_explained(self):
        ds = engine.run_strategy(self.accts, self.scores, self.expl, NOW, POL)
        for d in ds:
            self.assertTrue(d["checks"])
            if d["treatment"] != "specialist":
                self.assertTrue(d["candidates"])

    def test_assistant_messages_include_opt_out(self):
        ds = engine.run_strategy(self.accts, self.scores, self.expl, NOW, POL)
        by = {a["account_id"]: a for a in self.accts}
        for d in ds:
            out = assistant.draft(by[d["account_id"]], d)
            if out["message"]:
                self.assertIn("STOP", out["message"])
                self.assertNotIn("legal action", out["message"].lower())

    def test_policy_override_is_isolated(self):
        before = copy.deepcopy(policy.DEFAULT_POLICY)
        engine.merge_policy({"call_capacity": 1, "cost": {"call": 99}})
        self.assertEqual(before, policy.DEFAULT_POLICY)


if __name__ == "__main__":
    unittest.main()
