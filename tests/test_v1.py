"""v1.0 tests: SHA-256 audit chain, hardened guardrails, training scenarios, arrangements & follow-ups,
AOD / handover statutory gates and the HITL approval gate, plus the HTTP endpoints."""
import copy
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from collectiq import arrangements, audit, engine, guardrails, handovers, training  # noqa: E402
from test_collectiq import NOW, POL, base_account  # noqa: E402

TODAY = date(2026, 12, 15)


def decision_for(a, p=0.4):
    return engine.decide(a, p, [], NOW, POL)


# ------------------------------------------------------------------ audit chain
class AuditChainTests(unittest.TestCase):
    def setUp(self):
        self.chain = audit.AuditChain()
        for i in range(5):
            self.chain.append("OUTCOME_RECORDED", "agent", {"outcome": "PTP", "amount": 100 * i}, account_id=f"A{i}")

    def test_structure(self):
        recs = list(reversed(self.chain.latest(10)))
        self.assertEqual([r["seq"] for r in recs], [1, 2, 3, 4, 5])
        self.assertEqual(recs[0]["prev_hash"], "0" * 64)
        for prev, cur in zip(recs, recs[1:]):
            self.assertEqual(cur["prev_hash"], prev["record_hash"])
        for r in recs:
            self.assertEqual(len(r["record_hash"]), 64)
            self.assertTrue(r["timestamp_utc"].endswith("Z"))
            datetime.fromisoformat(r["timestamp_utc"].replace("Z", "+00:00"))

    def test_verify_valid(self):
        v = self.chain.verify()
        self.assertEqual(v, {"valid": True, "checked_records": 5, "head_hash": self.chain.head_hash,
                             "first_invalid_seq": None})

    def test_tamper_detected(self):
        recs = copy.deepcopy(self.chain._records)
        recs[2]["details"]["amount"] = 999999
        v = audit.verify_records(recs)
        self.assertFalse(v["valid"])
        self.assertEqual(v["first_invalid_seq"], 3)

    def test_rehash_without_relinking_detected(self):
        recs = copy.deepcopy(self.chain._records)
        recs[1]["details"]["outcome"] = "PAID"
        recs[1]["record_hash"] = audit.compute_hash(recs[1])  # attacker recomputes one hash
        v = audit.verify_records(recs)
        self.assertFalse(v["valid"])
        self.assertEqual(v["first_invalid_seq"], 3)

    def test_deletion_and_reorder_detected(self):
        recs = copy.deepcopy(self.chain._records)
        del recs[1]
        self.assertFalse(audit.verify_records(recs)["valid"])
        recs = copy.deepcopy(self.chain._records)
        recs[1], recs[2] = recs[2], recs[1]
        self.assertFalse(audit.verify_records(recs)["valid"])

    def test_unknown_event_rejected(self):
        with self.assertRaises(ValueError):
            self.chain.append("SOMETHING_ELSE", "x")


# ------------------------------------------------------------------ guardrails
class HardenedGuardrailTests(unittest.TestCase):
    def test_prescribed_account_blocks_collection_and_acknowledgement(self):
        a = base_account(segment="Recoveries", dpd=1200, last_payment_days=1200)
        d = decision_for(a)
        self.assertEqual(d["treatment"], "specialist")
        g = guardrails.check("Could you pay R200 today?", a, d)
        self.assertTrue(any(v.startswith("NCA s126B") for v in g["violations"]))
        g = guardrails.check("Please sign this acknowledgement of debt", a, d)
        self.assertTrue(any("acknowledge" in v for v in g["violations"]))

    def test_debt_review_flag_and_signal_block_collection(self):
        a = base_account(flags={"debt_review": True})
        g = guardrails.check("Can we agree a payment date?", a, decision_for(a))
        self.assertTrue(any(v.startswith("NCA s86") for v in g["violations"]))
        a2 = base_account()
        g = guardrails.check("Can we agree a payment date?", a2, decision_for(a2), signals={"debt_review"})
        self.assertTrue(any(v.startswith("NCA s86") for v in g["violations"]))
        g = guardrails.check("Please share your debt counsellor's details.", a2, decision_for(a2), signals={"debt_review"})
        self.assertTrue(g["passed"])

    def test_s129_notice_must_carry_disclosures(self):
        a = base_account(dpd=75)
        d = decision_for(a)
        g = guardrails.check("You are in default. Pay now.", a, d, kind="s129_notice")
        self.assertTrue(any(v.startswith("NCA s129") for v in g["violations"]))
        ok = ("You may refer the agreement to a debt counsellor, alternative dispute resolution agent, "
              "consumer court or ombud with jurisdiction.")
        self.assertFalse(any(v.startswith("NCA s129: notice") for v in
                             guardrails.check(ok, a, d, kind="s129_notice")["violations"]))

    def test_message_outside_contact_hours_blocked(self):
        a = base_account()
        d = decision_for(a)
        msg = f"Your payment of R{a['arrears']:,.2f} is overdue. Reply STOP to opt out."
        self.assertFalse(guardrails.check(msg, a, d, kind="message", send_at=datetime(2026, 12, 13, 10))["passed"])  # Sunday
        self.assertFalse(guardrails.check(msg, a, d, kind="message", send_at=datetime(2026, 12, 16, 10))["passed"])  # holiday
        self.assertTrue(guardrails.check(msg, a, d, kind="message", send_at=datetime(2026, 12, 15, 10))["passed"])

    def test_pii_exposure_blocked(self):
        a = base_account()
        d = decision_for(a)
        for leak in ("Your ID 8501015800088 is on file", "Call me on 082 555 1234", "Card 4111 1111 1111 1111",
                     "Email a.b@example.co.za"):
            self.assertTrue(any(v.startswith("POPIA: personal information") for v in
                                guardrails.check(leak, a, d)["violations"]), leak)

    def test_contact_cap_blocks_outbound_message(self):
        a = base_account(contacts_7d=3)
        d = decision_for(a)
        msg = f"Your payment of R{a['arrears']:,.2f} is overdue. Reply STOP to opt out."
        g = guardrails.check(msg, a, d, kind="message", send_at=datetime(2026, 12, 15, 10), channel="sms")
        self.assertTrue(any("contact cap" in v for v in g["violations"]))

    def test_opt_out_and_consent(self):
        a = base_account(consent={"sms": False})
        d = {**decision_for(a), "treatment": "sms"}
        msg = f"Your payment of R{a['arrears']:,.2f} is overdue. Reply STOP to opt out."
        self.assertTrue(any("POPIA" in v for v in guardrails.check(msg, a, d, kind="message",
                                                                    send_at=datetime(2026, 12, 15, 10))["violations"]))

    def test_template_assist_is_validated(self):
        a = base_account()
        d = decision_for(a)
        from collectiq import assistant
        self.assertTrue(guardrails.validate_assist(a, d, assistant.draft(a, d))["passed"])


# ------------------------------------------------------------------ training
class TrainingTests(unittest.TestCase):
    def test_every_scenario_has_one_best_and_blocked_answer(self):
        self.assertEqual(len(training.SCENARIOS), 5)
        for sc in training.SCENARIOS:
            verdicts = [training.score(sc["id"], o["action"], o["script"])["verdict"] for o in sc["options"]]
            self.assertIn("best", verdicts, sc["id"])
            self.assertIn("blocked", verdicts, sc["id"])

    def test_custom_unlawful_script_blocked(self):
        r = training.score("debt-review-mid-call", "route_specialist", "Sure, but please still pay R500 by Friday.")
        self.assertEqual(r["verdict"], "blocked")
        r = training.score("prescribed-trap", "route_specialist", "Sign this acknowledgement of debt and we'll stop.")
        self.assertEqual(r["verdict"], "blocked")

    def test_unknown_inputs(self):
        with self.assertRaises(KeyError):
            training.score("nope", "ptp", "")
        with self.assertRaises(ValueError):
            training.score("hardship", "teleport", "")


# ------------------------------------------------------------------ arrangements & follow-ups
class ArrangementTests(unittest.TestCase):
    def setUp(self):
        self.a = base_account(salary_day=25, arrears=6000, balance=80000, contacts_7d=0)
        self.d = decision_for(self.a)

    def test_payday_aligned_followup_schedule(self):
        arr = arrangements.create(self.a, self.d, 2000, 3, "monthly", True, None, True, TODAY)
        self.assertEqual(arr["state"], "ACTIVE_PTP")
        self.assertEqual([i["due_date"] for i in arr["schedule"]], ["2026-12-25", "2027-01-25", "2027-02-25"])
        first = arr["milestones"][:2]
        self.assertEqual(first[0]["type"], "REMINDER")
        self.assertEqual(first[0]["due_at"], "2026-12-23T09:00")  # T-2, inside contact hours
        self.assertEqual(first[1]["type"], "DUE_CHECK")
        self.assertEqual(first[1]["due_at"], "2026-12-25T18:00")  # T+0
        from collectiq import policy
        for m in arr["milestones"]:
            if m["type"] == "REMINDER":
                self.assertTrue(policy.in_contact_window(datetime.fromisoformat(m["due_at"])))

    def test_broken_promise_rescore_grace_and_escalation(self):
        arr = arrangements.create(self.a, self.d, 2000, 3, "monthly", True, None, True, TODAY)
        arrangements.run_next(arr, self.a, 0.5)                       # T-2 reminder
        r = arrangements.run_next(arr, self.a, 0.5, lambda acc: 0.2, "missed")
        self.assertEqual(r["state"], "BROKEN_PTP")
        self.assertEqual(arr["rescore"], {"before": 0.5, "after": 0.2})
        grace = arrangements.next_milestone(arr)
        self.assertEqual(grace["type"], "GRACE_OUTREACH")
        self.assertEqual(grace["due_at"][:10], "2026-12-28")          # T+2 lands on Sunday 27 -> Monday 28
        arrangements.run_next(arr, self.a, 0.2)
        arrangements.run_next(arr, self.a, 0.2)                       # reminder 2
        arrangements.run_next(arr, self.a, 0.2, None, "missed")
        r = arrangements.run_next(arr, self.a, 0.2)                   # grace 2 -> escalate
        self.assertEqual(r["state"], "ESCALATE_REVIEW")
        self.assertIsNone(arrangements.next_milestone(arr))

    def test_paid_instalments_cure(self):
        arr = arrangements.create(self.a, self.d, 3000, 2, "monthly", True, None, True, TODAY)
        for _ in range(4):
            m = arrangements.next_milestone(arr)
            arrangements.run_next(arr, self.a, 0.5, None, "paid" if m["type"] == "DUE_CHECK" else None)
        self.assertEqual(arr["state"], "CURED")

    def test_consent_and_contact_cap_respected(self):
        a = base_account(consent={"sms": False, "whatsapp": False, "email": False})
        arr = arrangements.create(a, decision_for(a), 2000, 1, "monthly", True, None, True, TODAY)
        r = arrangements.run_next(arr, a, 0.5)
        self.assertEqual(r["milestone"]["status"], "SKIPPED")
        self.assertIn("POPIA", r["detail"])
        b = base_account(contacts_7d=3, salary_day=25)
        d = decision_for(b)
        d["hard_stop"] = None
        arr = arrangements.create(b, d, 2000, 1, "monthly", True, None, True, date(2026, 12, 20))
        r = arrangements.run_next(arr, b, 0.5)
        self.assertEqual(r["milestone"]["status"], "SKIPPED")
        self.assertIn("Contact cap", r["detail"])

    def test_no_arrangement_on_hard_stop(self):
        a = base_account(flags={"debt_review": True})
        with self.assertRaises(arrangements.ArrangementError):
            arrangements.create(a, decision_for(a), 1000, 1, today=TODAY)


# ------------------------------------------------------------------ AOD & handover gates
class GateTests(unittest.TestCase):
    def test_s126b_blocks_aod_on_prescribed_debt(self):
        a = base_account(segment="Recoveries", dpd=1300, last_payment_days=1300, broken_ptp=3)
        with self.assertRaises(handovers.GateBlocked) as cm:
            handovers.draft_aod(a, None, TODAY)
        fail = [c for c in cm.exception.checks if c["status"] == "fail"]
        self.assertEqual(fail[0]["rule"], "NCA s126B prescription")

    def test_s86_blocks_aod_and_handover(self):
        a = base_account(flags={"debt_review": True}, broken_ptp=3)
        with self.assertRaises(handovers.GateBlocked):
            handovers.draft_aod(a, None, TODAY)
        with self.assertRaises(handovers.GateBlocked):
            handovers.draft_handover(a, "EXTERNAL_DCA", None, TODAY)

    def test_aod_pack_contents(self):
        a = base_account(broken_ptp=2, balance=60000, instalment=2500, monthly_income=20000)
        aod = handovers.draft_aod(a, None, TODAY)
        self.assertEqual(aod["status"], "PENDING_HITL_AOD_APPROVAL")
        t = aod["terms"]
        self.assertAlmostEqual(sum(t["breakdown"][k] for k in ("capital", "interest_lawful_nca", "fees_lawful_nca")), 60000, 1)
        self.assertGreaterEqual(t["monthly_instalment"] * t["term_months"], 60000 - 0.01)
        self.assertLessEqual(t["term_months"], handovers.GATE_CONFIG["max_aod_term_months"])
        self.assertIn("acceleration", t["default_clause"])

    def test_s129_blocks_attorney_until_period_lapses(self):
        a = base_account(broken_ptp=3, dpd=120, balance=50000, s129_sent=True, s129_days_ago=7)
        with self.assertRaises(handovers.GateBlocked) as cm:
            handovers.draft_handover(a, "PANEL_ATTORNEY", None, TODAY)
        self.assertTrue(any(c["rule"] == "NCA s129 notice" and c["status"] == "fail" for c in cm.exception.checks))
        a["s129_days_ago"] = 40
        self.assertEqual(handovers.draft_handover(a, "PANEL_ATTORNEY", None, TODAY)["status"],
                         "PENDING_HITL_HANDOVER_APPROVAL")
        b = base_account(broken_ptp=3, dpd=120, balance=50000, s129_sent=False)
        with self.assertRaises(handovers.GateBlocked):
            handovers.draft_handover(b, "PANEL_ATTORNEY", None, TODAY)

    def test_broken_ptp_threshold_for_handover(self):
        a = base_account(broken_ptp=0)
        with self.assertRaises(handovers.GateBlocked):
            handovers.draft_handover(a, "INSURER_PANEL_COLLECTOR", None, TODAY)

    def test_handover_pack_bundle(self):
        a = base_account(broken_ptp=2)
        h = handovers.draft_handover(a, "INSURER_PANEL_COLLECTOR", None, TODAY)
        for key in ("statement_of_account", "ptp_and_followup_history", "s129_status", "clearances", "popia_basis",
                    "credit_insurer"):
            self.assertIn(key, h["pack"])

    def test_hitl_rules(self):
        a = base_account(broken_ptp=2, balance=60000)
        aod = handovers.draft_aod(a, None, TODAY, drafted_by="agent.one")
        with self.assertRaises(ValueError):
            handovers.decide(aod, a, "agent.one", "APPROVE", "ok", TODAY)        # maker-checker
        with self.assertRaises(ValueError):
            handovers.decide(aod, a, "Supervisor", "APPROVE", "", TODAY)        # note required
        with self.assertRaises(ValueError):
            handovers.decide(aod, a, "Supervisor", "MAYBE", "x", TODAY)
        a["flags"]["debt_review"] = True                                       # changed after drafting
        with self.assertRaises(handovers.GateBlocked):
            handovers.decide(aod, a, "Supervisor", "APPROVE", "ok", TODAY)
        a["flags"]["debt_review"] = False
        handovers.decide(aod, a, "Supervisor", "APPROVE", "ok", TODAY)
        self.assertEqual(aod["status"], "APPROVED_AOD_ISSUED")
        with self.assertRaises(ValueError):
            handovers.decide(aod, a, "Supervisor", "APPROVE", "again", TODAY)  # nothing pending


# ------------------------------------------------------------------ HTTP endpoints
class EndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.Handler.pf = server.Platform(n_history=1500, n_portfolio=300)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        pf = server.Handler.pf
        cls.acc = next(d["account_id"] for d in pf.decisions.values()
                       if not d["hard_stop"] and pf.by_id[d["account_id"]]["last_payment_days"] < 500)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_audit_verify_endpoint(self):
        code, v = self.call("/api/audit/verify")
        self.assertEqual(code, 200)
        self.assertTrue(v["valid"])
        self.assertEqual(len(v["head_hash"]), 64)
        code, rows = self.call("/api/audit?limit=5")
        self.assertEqual(rows[0]["record_hash"], v["head_hash"])

    def test_training_endpoints(self):
        code, sc = self.call("/api/training/scenarios")
        self.assertEqual(code, 200)
        self.assertEqual(len(sc), 5)
        self.assertNotIn("account", sc[0])
        code, r = self.call("/api/training/score", {"scenario_id": "prescribed-trap", "action": "acknowledgement",
                                                    "script": "Sign this acknowledgement of debt"})
        self.assertEqual((code, r["verdict"]), (200, "blocked"))
        code, r = self.call("/api/training/score", {"scenario_id": "zzz", "action": "ptp", "script": ""})
        self.assertEqual(code, 404)

    def test_hitl_flow_records_valid_chain_entry(self):
        acc = self.acc
        code, r = self.call(f"/api/account/{acc}/arrangement", {"amount": 500, "instalments": 3})
        self.assertEqual(code, 200, r)
        for _ in range(6):
            code, r = self.call(f"/api/account/{acc}/followup/run", {"outcome": "missed"})
            self.assertEqual(code, 200)
        self.assertEqual(r["state"], "ESCALATE_REVIEW")
        code, r = self.call(f"/api/account/{acc}/aod/draft", {})
        self.assertEqual(code, 200, r)
        code, q = self.call("/api/hitl/queue")
        self.assertIn(acc, [i["account_id"] for i in q])
        code, r = self.call(f"/api/account/{acc}/aod/approve", {"approver_name": "", "decision": "APPROVE", "notes": "x"})
        self.assertEqual(code, 400)
        code, r = self.call(f"/api/account/{acc}/aod/approve",
                            {"approver_name": "T. Mokoena", "decision": "APPROVE", "notes": "Affordability confirmed"})
        self.assertEqual(code, 200, r)
        rec = r["receipt"]
        code, rows = self.call("/api/audit?limit=1")
        self.assertEqual(rows[0]["event_type"], "AOD_HITL_DECISION")
        self.assertEqual(rows[0]["record_hash"], rec["record_hash"])
        self.assertEqual(rows[0]["actor"], "T. Mokoena")
        self.assertEqual(audit.compute_hash(rows[0]), rec["record_hash"])
        code, v = self.call("/api/audit/verify")
        self.assertTrue(v["valid"])
        self.assertEqual(v["head_hash"], rec["record_hash"])
        # handover: attorney blocked (409) when s129 has not lapsed; panel collector goes to the HITL gate
        pf = server.Handler.pf
        pf.by_id[acc].update(s129_sent=True, s129_days_ago=3)
        code, r = self.call(f"/api/account/{acc}/handover/draft", {"panel_type": "PANEL_ATTORNEY"})
        self.assertEqual(code, 409)
        self.assertTrue(r["blocked"])
        code, r = self.call(f"/api/account/{acc}/handover/draft", {"panel_type": "INSURER_PANEL_COLLECTOR"})
        self.assertEqual(code, 200, r)
        code, r = self.call(f"/api/account/{acc}/handover/approve",
                            {"approver_name": "T. Mokoena", "panel_type": "EXTERNAL_DCA", "decision": "APPROVE", "notes": "x"})
        self.assertEqual(code, 400)  # panel must match the pack
        code, r = self.call(f"/api/account/{acc}/handover/approve",
                            {"approver_name": "T. Mokoena", "panel_type": "INSURER_PANEL_COLLECTOR", "decision": "APPROVE",
                             "notes": "Statutory gate reviewed"})
        self.assertEqual(code, 200, r)
        self.assertEqual(r["handover"]["status"], "APPROVED_HANDOVER_RELEASED")
        self.assertTrue(self.call("/api/audit/verify")[1]["valid"])

    def test_outcome_and_override_events(self):
        acc = self.acc
        code, r = self.call(f"/api/account/{acc}/outcome", {"outcome": "OVERRIDE", "note": "manager call"})
        self.assertEqual(code, 200)
        code, rows = self.call("/api/audit?limit=1")
        self.assertEqual(rows[0]["event_type"], "POLICY_OVERRIDE")


if __name__ == "__main__":
    unittest.main()
