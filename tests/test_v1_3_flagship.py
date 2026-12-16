"""CollectIQ v1.3 Flagship Verification Suite:
Dual-Desk Architecture (Retail NCA vs. Trade Credit), Lightweight Human-Led
Underwriting SOP & Senior Escalation Gate, Closed-Loop Mitigation/Settlement ->
Reserve Adjustment -> Limit Reinstatement, Claims FX Recon, Liaison Routing,
Retail Dialer & Anti-Roll Tracing, White-Label & Stdlib-Only Guards.
"""
from __future__ import annotations

import ast
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import server  # noqa: E402
from collectiq import tradecredit, underwriting, webhooks  # noqa: E402
from test_release import BANNED  # noqa: E402


def _http_call(
    base: str,
    path: str,
    body: dict | None = None,
    headers: dict | None = None,
) -> tuple[int, dict, object]:
    hdrs = dict(headers or {})
    data_bytes = None
    if body is not None:
        data_bytes = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base + path, data=data_bytes, headers=hdrs, method="POST" if data_bytes is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
            parsed = json.loads(raw.decode("utf-8")) if "json" in ctype else raw.decode("utf-8", errors="replace")
            return r.status, dict(r.headers), parsed
    except urllib.error.HTTPError as e:
        raw = e.read()
        e.close()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = raw.decode("utf-8", errors="replace")
        return e.code, dict(e.headers), parsed


def _start_server(db_path: Path, n_history: int = 800, n_portfolio: int = 120):
    pf = server.Platform(n_history=n_history, n_portfolio=n_portfolio, db_path=db_path)

    class IsolatedHandler(server.Handler):
        pass

    IsolatedHandler.pf = pf
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), IsolatedHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    return pf, httpd, base


def _stop_server(pf, httpd):
    httpd.shutdown()
    httpd.server_close()
    pf.close()


def _login(base: str, username: str, password: str) -> dict:
    code, _, data = _http_call(base, "/api/auth/login", {"username": username, "password": password})
    assert code == 200, f"Login failed for {username}: {code} {data}"
    return data


def _assert_white_label(tc: unittest.TestCase, text: str, label: str = ""):
    low = text.lower()
    for pat in BANNED:
        tc.assertIsNone(re.search(pat, low), f"Banned brand pattern {pat!r} found in {label}")


class DualDeskSeparationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dual_desk.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_queue_separates_retail_nca_and_trade_credit_with_backward_compat_all(self):
        c1, _, retail = _http_call(self.base, "/api/queue?desk=RETAIL_NCA&limit=500")
        c2, _, trade = _http_call(self.base, "/api/queue?desk=TRADE_CREDIT&limit=500")
        c3, _, all_default = _http_call(self.base, "/api/queue?limit=500")
        c4, _, all_explicit = _http_call(self.base, "/api/queue?desk=ALL&limit=500")

        self.assertEqual((c1, c2, c3, c4), (200, 200, 200, 200))
        self.assertEqual(len(retail), 120)
        self.assertTrue(all(r["desk"] == "RETAIL_NCA" for r in retail))
        self.assertTrue(all(not r["account_id"].startswith("TC-") for r in retail))

        self.assertGreaterEqual(len(trade), 8)
        self.assertTrue(all(r["desk"] == "TRADE_CREDIT" for r in trade))
        self.assertTrue(all(r["account_id"].startswith("TC-") for r in trade))

        # Default (no desk param) and desk=ALL include both desks
        self.assertEqual(len(all_default), len(retail) + len(trade))
        self.assertEqual(len(all_explicit), len(all_default))
        self.assertEqual({r["desk"] for r in all_default}, {"RETAIL_NCA", "TRADE_CREDIT"})

        # Commercial rules apply on Trade Credit desk; subtle NCA Threshold Flag fires ONLY on sole prop / small juristic
        sole = next(r for r in trade if r["account_id"] == "TC-1008")
        large = next(r for r in trade if r["account_id"] == "TC-1001")
        self.assertTrue(sole["nca_threshold_flag"])
        self.assertFalse(large["nca_threshold_flag"])

        # Summary maintains exact Retail KPI count while adding Combined/Dual-Desk breakdown
        c5, _, summ = _http_call(self.base, "/api/summary")
        self.assertEqual(c5, 200)
        self.assertEqual(summ["kpis"]["accounts"], 120)
        self.assertEqual(summ["desks"]["RETAIL_NCA"]["accounts"], 120)
        self.assertEqual(summ["desks"]["TRADE_CREDIT"]["active_buyers"], len(trade))
        self.assertEqual(summ["desks"]["COMBINED"]["total_accounts"], 120 + len(trade))


class UnderwritingSopAndEscalationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "underwriting.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        self.agent = _login(self.base, "agent.thabo", "agent123")
        self.approver1 = _login(self.base, "supervisor.lerato", "approver123")
        self.approver2 = _login(self.base, "manager.kagiso", "manager123")
        self.auditor = _login(self.base, "compliance.sipho", "auditor123")
        self.ah = {"Authorization": f"Bearer {self.agent['token']}"}
        self.ap1h = {"Authorization": f"Bearer {self.approver1['token']}"}
        self.ap2h = {"Authorization": f"Bearer {self.approver2['token']}"}
        self.audh = {"Authorization": f"Bearer {self.auditor['token']}"}

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_seeded_cases_and_automatic_escalation_rules(self):
        code, _, data = _http_call(self.base, "/api/underwriting/cases", headers=self.ah)
        self.assertEqual(code, 200)
        self.assertEqual(len(data["cases"]), 4)
        self.assertEqual(len(data["sop_definitions"]), 6)

        # 1. Requested limit >= R500,000 triggers escalation even with all 6 SOP items verified
        all_ok = {item["key"]: "VERIFIED" for item in underwriting.SOP_ITEMS}
        c1, _, r1 = _http_call(
            self.base,
            "/api/underwriting/cases",
            {
                "buyer_name": "Vaal Industrial Valves (Pty) Ltd",
                "account_id": "TC-2001",
                "entity_type": "JURISTIC_PERSON",
                "annual_turnover_zar": 35_000_000,
                "requested_limit_zar": 550_000,
                "credit_terms_days": 60,
                "insured_pct": 85,
                "sop_checklist": all_ok,
            },
            headers=self.ah,
        )
        self.assertEqual(c1, 200, r1)
        self.assertTrue(r1["case"]["escalation_required"])
        self.assertEqual(r1["case"]["status"], "ESCALATED_SENIOR_UW")
        self.assertEqual(r1["case"]["sop_completion_pct"], 100.0)
        self.assertTrue(any("500 000" in x for x in r1["case"]["escalation_reasons"]))

        # 2. Incomplete core financial / business plan SOP triggers escalation even under R500k
        partial = dict(all_ok)
        partial["business_plan_and_cashflow"] = "INCOMPLETE"
        c2, _, r2 = _http_call(
            self.base,
            "/api/underwriting/cases",
            {
                "buyer_name": "Free State Grain Milling (Pty) Ltd",
                "account_id": "TC-2002",
                "entity_type": "JURISTIC_PERSON",
                "annual_turnover_zar": 9_500_000,
                "requested_limit_zar": 250_000,
                "credit_terms_days": 30,
                "insured_pct": 85,
                "sop_checklist": partial,
            },
            headers=self.ah,
        )
        self.assertEqual(c2, 200, r2)
        self.assertTrue(r2["case"]["escalation_required"])
        self.assertEqual(r2["case"]["status"], "ESCALATED_SENIOR_UW")
        self.assertTrue(any("Business plan" in x for x in r2["case"]["escalation_reasons"]))

        # Completing that core check clears escalation on < R500k juristic buyer
        c2b, _, r2b = _http_call(
            self.base,
            f"/api/underwriting/cases/{r2['case']['case_id']}/sop",
            {"sop_checklist": {"business_plan_and_cashflow": "VERIFIED"}, "underwriter_notes": "Cash-flow verified"},
            headers=self.ah,
        )
        self.assertEqual(c2b, 200, r2b)
        self.assertFalse(r2b["case"]["escalation_required"])
        self.assertEqual(r2b["case"]["status"], "INTAKE_REVIEW")

        # 3. Sole proprietor / < R1M turnover flags NCA s4(1) boundary & escalation
        c3, _, r3 = _http_call(
            self.base,
            "/api/underwriting/cases",
            {
                "buyer_name": "Mpho Hardware Traders (Sole Prop)",
                "account_id": "TC-2003",
                "entity_type": "SOLE_PROPRIETOR",
                "annual_turnover_zar": 750_000,
                "requested_limit_zar": 120_000,
                "credit_terms_days": 30,
                "insured_pct": 85,
                "sop_checklist": all_ok,
            },
            headers=self.ah,
        )
        self.assertEqual(c3, 200, r3)
        self.assertTrue(r3["case"]["escalation_required"])
        self.assertTrue(r3["case"]["nca_boundary_flag"])
        self.assertTrue(any("NCA s4(1)" in x for x in r3["case"]["escalation_reasons"]))

    def test_maker_checker_and_role_enforcement_on_escalated_underwriting_case(self):
        # AUDITOR is read-only (403 on create / sop / decision)
        c_aud, _, _ = _http_call(
            self.base,
            "/api/underwriting/cases/UW-TC-002/sop",
            {"sop_checklist": {"business_plan_and_cashflow": "VERIFIED"}},
            headers=self.audh,
        )
        self.assertEqual(c_aud, 403)

        # AGENT cannot approve escalated case (403)
        c_ag, _, _ = _http_call(
            self.base,
            "/api/underwriting/cases/UW-TC-002/decision",
            {"decision": "APPROVE", "approved_limit_zar": 750_000, "notes": "Attempting agent approval"},
            headers=self.ah,
        )
        self.assertEqual(c_ag, 403)

        # Approver 1 updates SOP / escalates case -> becomes reviewer -> CANNOT self-approve (403)
        c_sop, _, _ = _http_call(
            self.base,
            "/api/underwriting/cases/UW-TC-002/sop",
            {"sop_checklist": {"business_plan_and_cashflow": "VERIFIED"}, "underwriter_notes": "Reviewed by Lerato"},
            headers=self.ap1h,
        )
        self.assertEqual(c_sop, 200)

        c_self, _, r_self = _http_call(
            self.base,
            "/api/underwriting/cases/UW-TC-002/decision",
            {"decision": "APPROVE", "approved_limit_zar": 750_000, "notes": "Self-approval attempt"},
            headers=self.ap1h,
        )
        self.assertEqual(c_self, 403)
        self.assertIn("Maker-checker", r_self["error"])

        # Distinct Senior Underwriter (Approver 2) succeeds with SHA-256 receipt
        c_ok, _, r_ok = _http_call(
            self.base,
            "/api/underwriting/cases/UW-TC-002/decision",
            {"decision": "APPROVE", "approved_limit_zar": 750_000, "notes": "Senior UW approved after AFS & cashflow sign-off"},
            headers=self.ap2h,
        )
        self.assertEqual(c_ok, 200, r_ok)
        self.assertEqual(r_ok["case"]["status"], "APPROVED_ACTIVE")
        self.assertEqual(r_ok["case"]["approved_limit_zar"], 750_000.0)
        self.assertEqual(r_ok["case"]["escalated_approved_by"], "manager.kagiso")
        self.assertTrue(r_ok["receipt"]["record_hash"])


class ClosedLoopLifecycleAndPersistenceTests(unittest.TestCase):
    def test_mitigation_suspend_settle_reinstatement_webhook_and_sqlite_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "closed_loop.db"
            pf1, httpd1, base1 = _start_server(db_path)
            try:
                ag = _login(base1, "agent.thabo", "agent123")
                ap1 = _login(base1, "supervisor.lerato", "approver123")
                ap2 = _login(base1, "manager.kagiso", "manager123")
                ah = {"Authorization": f"Bearer {ag['token']}"}
                ap1h = {"Authorization": f"Bearer {ap1['token']}"}
                ap2h = {"Authorization": f"Bearer {ap2['token']}"}

                # Register dry-run SAP OData webhook subscriber for Trade Credit lifecycle events
                secret = "whsec_trade_credit_v13"
                cw, _, sub_resp = _http_call(
                    base1,
                    "/api/plugin/webhooks",
                    {
                        "name": "Policyholder & Insurer OData Hub",
                        "target_url": "https://insurer-gateway.local/odata/tradecredit",
                        "events": ["UNDERWRITING_LIMIT_ALERT", "UW_LIMIT_SUSPENDED", "RESERVE_ADJUSTED", "MITIGATION_SETTLED", "UW_LIMIT_REINSTATED"],
                        "format": "sap_odata",
                        "secret": secret,
                        "dry_run": True,
                    },
                    headers=ap1h,
                )
                self.assertEqual(cw, 200, sub_resp)

                # Step 1: Move active buyer TC-1001 (UW-TC-001 APPROVED_ACTIVE) into MITIGATION_PRE_CLAIM -> suspends limit!
                cm, _, mr = _http_call(
                    base1,
                    "/api/account/TC-1001/mitigation/stage",
                    {"stage": "MITIGATION_PRE_CLAIM", "broken_promise": True, "notes": "Broken commercial PTP + LOD T+2 expired"},
                    headers=ah,
                )
                self.assertEqual(cm, 200, mr)
                self.assertEqual(len(mr["suspended_cases"]), 1)
                self.assertEqual(mr["suspended_cases"][0]["case_id"], "UW-TC-001")
                self.assertEqual(mr["suspended_cases"][0]["status"], "LIMIT_SUSPENDED")

                # Step 2: Settle mitigation/salvage on TC-1003 (linked to suspended UW-TC-003) -> adjusts reserve & moves UW-TC-003 to REINSTATEMENT_REVIEW
                cs, _, sr = _http_call(
                    base1,
                    "/api/account/TC-1003/mitigation/settle",
                    {"settlement_amount_zar": 585_000, "release_reserve": True, "notes": "Full commercial EFT received"},
                    headers=ah,
                )
                self.assertEqual(cs, 200, sr)
                self.assertEqual(sr["new_reserve_zar"], 0.0)
                self.assertGreater(sr["reserve_released_zar"], 0.0)
                self.assertEqual(len(sr["reinstatement_cases"]), 1)
                self.assertEqual(sr["reinstatement_cases"][0]["case_id"], "UW-TC-003")
                self.assertEqual(sr["reinstatement_cases"][0]["status"], "REINSTATEMENT_REVIEW")

                # Step 3: Senior Underwriter approves REINSTATE_LIMIT on UW-TC-003 -> APPROVED_ACTIVE + signed webhook + SHA-256 audit
                cr, _, rr = _http_call(
                    base1,
                    "/api/underwriting/cases/UW-TC-003/decision",
                    {"decision": "REINSTATE_LIMIT", "approved_limit_zar": 620_000, "notes": "Full salvage cleared; reinstate limit & notify policyholder"},
                    headers=ap2h,
                )
                self.assertEqual(cr, 200, rr)
                self.assertEqual(rr["case"]["status"], "APPROVED_ACTIVE")
                self.assertEqual(rr["audit_event"], "UW_LIMIT_REINSTATED")

                # Verify signed webhooks captured & HMAC valid
                cd, _, dels = _http_call(base1, "/api/plugin/webhooks/deliveries?limit=20", headers=ap2h)
                self.assertEqual(cd, 200)
                ev_types = {d["event_type"] for d in dels}
                self.assertTrue({"UNDERWRITING_LIMIT_ALERT", "RESERVE_ADJUSTED", "UW_LIMIT_REINSTATED"}.issubset(ev_types))
                reinst_dlv = next(d for d in dels if d["event_type"] == "UW_LIMIT_REINSTATED")
                self.assertTrue(webhooks.verify_signature(secret, reinst_dlv["payload_json"].encode("utf-8"), reinst_dlv["signature"]))
                self.assertEqual(reinst_dlv["payload"]["d"]["SHA256AuditReceipt"], rr["receipt"]["record_hash"])

                _, _, v1 = _http_call(base1, "/api/audit/verify")
                self.assertTrue(v1["valid"])
                head1, count1 = v1["head_hash"], v1["checked_records"]
            finally:
                _stop_server(pf1, httpd1)

            # Step 4: Destroy & restart Platform against same SQLite DB -> verify persistence & identical chain head!
            pf2, httpd2, base2 = _start_server(db_path)
            try:
                _, _, uw2 = _http_call(base2, "/api/underwriting/cases")
                by_id = {c["case_id"]: c for c in uw2["cases"]}
                self.assertEqual(by_id["UW-TC-001"]["status"], "LIMIT_SUSPENDED")
                self.assertEqual(by_id["UW-TC-003"]["status"], "APPROVED_ACTIVE")
                self.assertEqual(by_id["UW-TC-003"]["approved_limit_zar"], 620_000.0)

                _, _, v2 = _http_call(base2, "/api/audit/verify")
                self.assertTrue(v2["valid"])
                self.assertEqual(v2["head_hash"], head1)
                self.assertEqual(v2["checked_records"], count1)
            finally:
                _stop_server(pf2, httpd2)


class TradeCreditReconLiaisonRetailOpsAndGuardsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ops.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        self.agent = _login(self.base, "agent.thabo", "agent123")
        self.ah = {"Authorization": f"Bearer {self.agent['token']}"}

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_fx_claims_recon_liaison_routing_retail_ops_and_daily_signoff(self):
        # 1. Import/Export FX & charges claims recon
        c1, _, fx = _http_call(
            self.base,
            "/api/tradecredit/claims-recon",
            {
                "account_id": "TC-1005",
                "trade_type": "EXPORT",
                "currency": "USD",
                "invoice_fx_amount": 50_000,
                "fx_rate": 18.50,
                "freight_charges_zar": 25_000,
                "duties_zar": 10_000,
                "credit_notes_zar": 15_000,
                "payments_received_zar": 35_000,
                "insured_pct": 85,
                "deductible_pct": 0,
            },
            headers=self.ah,
        )
        self.assertEqual(c1, 200, fx)
        # Gross = 925,000; insurable = 925,000 + 25,000 - 15,000 - 35,000 = 900,000; 85% = 765,000
        self.assertEqual(fx["recon"]["gross_invoice_zar"], 925_000.0)
        self.assertEqual(fx["recon"]["net_insurable_exposure_zar"], 900_000.0)
        self.assertEqual(fx["recon"]["claimable_indemnity_zar"], 765_000.0)

        # 2. Liaison routing: R500k+ -> Attorney Liaison Desk; < R500k -> B-BBEE External DCA Liaison Desk
        c2, _, l_hi = _http_call(
            self.base,
            "/api/tradecredit/liaison/handover",
            {"account_id": "TC-1005", "assigned_firm": "Panel Attorney A", "notes": "High-value export recovery"},
            headers=self.ah,
        )
        self.assertEqual(c2, 200, l_hi)
        self.assertEqual(l_hi["liaison"]["desk_code"], "ATTORNEY_LIAISON_500K")

        c3, _, l_lo = _http_call(
            self.base,
            "/api/tradecredit/liaison/handover",
            {"account_id": "TC-1006", "assigned_firm": "B-BBEE External DCA A", "notes": "Sub-500k commercial recovery"},
            headers=self.ah,
        )
        self.assertEqual(c3, 200, l_lo)
        self.assertEqual(l_lo["liaison"]["desk_code"], "BBBEE_DCA_LIAISON")

        # 3. Retail Dialer & Pre-90-Day Anti-Roll Tracing + Daily Sign-Off
        c4, _, ops = _http_call(self.base, "/api/retail/ops", headers=self.ah)
        self.assertEqual(c4, 200)
        self.assertIn(ops["dialer"]["mode"], ("PROGRESSIVE", "PREDICTIVE", "PREVIEW"))

        c5, _, d_upd = _http_call(
            self.base,
            "/api/retail/ops/action",
            {"action": "set_dialer_mode", "mode": "PREDICTIVE"},
            headers=self.ah,
        )
        self.assertEqual(c5, 200)
        self.assertEqual(d_upd["ops"]["dialer"]["mode"], "PREDICTIVE")

        c6, _, so = _http_call(
            self.base,
            "/api/desk/verification/signoff",
            {"desk": "TRADE_CREDIT", "consultant": "N. Pillay", "accuracy_pct": 99.2, "coaching_note": "FX recon verified"},
            headers=self.ah,
        )
        self.assertEqual(c6, 200)
        self.assertEqual(so["signoff"]["desk"], "TRADE_CREDIT")

        _, _, ver = _http_call(self.base, "/api/audit/verify")
        self.assertTrue(ver["valid"])

    def test_white_label_footer_and_stdlib_only_guards(self):
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        _assert_white_label(self, html, "web/index.html")
        self.assertIn("Desk 1 · Retail / Consumer (NCA)", html)
        self.assertIn("Desk 2 · Trade Credit (B2B &amp; Insurer)", html)
        self.assertIn("Underwriting SOP &amp; Senior Escalation Gate", html)
        foot = re.search(r'<div class="foot">(.*?)</div>', html, re.S).group(1)
        self.assertEqual(re.sub(r"<[^>]+>", " ", foot).split(), ["Desigan", "Tharmen", "⚙"])

        # White-label check on all new v1.3 Python modules
        for rel in ("collectiq/underwriting.py", "collectiq/tradecredit.py"):
            _assert_white_label(self, (ROOT / rel).read_text(encoding="utf-8"), rel)

        # Stdlib-only AST check on new modules
        stdlib = set(sys.stdlib_module_names)
        for rel in ("collectiq/underwriting.py", "collectiq/tradecredit.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, stdlib | {"collectiq"}, f"Non-stdlib import {top!r} in {rel}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    self.assertIn(top, stdlib | {"collectiq"}, f"Non-stdlib import {top!r} in {rel}")


if __name__ == "__main__":
    unittest.main()

