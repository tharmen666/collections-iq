"""CollectIQ v1.4 Verification Suite:
G.E.A.R. Executable Governance (7-Standard ISO IMS + SOX 302/404/802 + SA & Global AI Mandates),
1-Click 17-Framework Assurance Dossier, and Universal 8-Connector Enterprise Hub.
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
from datetime import date, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import server  # noqa: E402
from collectiq import engine, guardrails, llm, policy  # noqa: E402
from collectiq.connectors import hub  # noqa: E402
from test_release import BANNED  # noqa: E402


def _http_call(base: str, path: str, body=None, headers: dict | None = None, method: str | None = None):
    hdrs = dict(headers or {})
    if body is not None:
        data_bytes = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        m = method or "POST"
    else:
        data_bytes = None
        m = method or "GET"
    req = urllib.request.Request(base + path, data=data_bytes, headers=hdrs, method=m)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            parsed = json.loads(raw.decode("utf-8")) if "json" in ctype else raw.decode("utf-8", errors="replace")
            return resp.status, dict(resp.headers), parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        hdr_out = dict(exc.headers)
        exc.close()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = raw.decode("utf-8", errors="replace")
        return exc.code, hdr_out, parsed


def _start_server(db_path: Path, n_history: int = 600, n_portfolio: int = 100):
    pf = server.Platform(n_history=n_history, n_portfolio=n_portfolio, db_path=db_path)

    class IsolatedHandler(server.Handler):
        pass

    IsolatedHandler.pf = pf
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), IsolatedHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return pf, httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _stop_server(pf, httpd):
    httpd.shutdown()
    httpd.server_close()
    pf.close()


def _login_hdr(base: str, username: str, password: str) -> dict:
    code, _, res = _http_call(base, "/api/auth/login", {"username": username, "password": password})
    assert code == 200, f"Login failed for {username}: {code} {res}"
    return {"Authorization": f"Bearer {res['token']}"}


def _assert_white_label(tc: unittest.TestCase, text: str, label: str = ""):
    low = text.lower()
    for pat in BANNED:
        tc.assertIsNone(re.search(pat, low), f"Banned pattern {pat!r} found in {label}")


def _pick_clean_account(pf: server.Platform) -> str:
    for d in pf.decisions.values():
        acc = pf.by_id[d["account_id"]]
        if not d["hard_stop"] and acc["last_payment_days"] < 500 and acc["balance"] >= 20_000:
            return d["account_id"]
    raise AssertionError("No clean account found")


class IsoImsSevenStandardsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "iso.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        self.ag = _login_hdr(self.base, "agent.thabo", "agent123")
        self.ap1 = _login_hdr(self.base, "supervisor.lerato", "approver123")

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_iso_summary_all_seven_standards_and_soa(self):
        c, _, s = _http_call(self.base, "/api/governance/iso/summary", headers=self.ag)
        self.assertEqual(c, 200, s)
        self.assertEqual(s["standards_count"], 7)
        codes = {x["code"] for x in s["standards"]}
        self.assertEqual(codes, {
            "ISO/IEC 42001:2023", "ISO/IEC 27001:2022", "ISO/IEC 27701:2019",
            "ISO 9001:2015", "ISO 31000:2018", "ISO 22301:2019", "ISO 37301:2021",
        })
        self.assertGreaterEqual(s["consolidated_ims_readiness_pct"], 90.0)

        c2, _, soa = _http_call(self.base, "/api/governance/iso/soa", headers=self.ag)
        self.assertEqual(c2, 200)
        self.assertEqual(soa["total_count"], 20)
        self.assertEqual(soa["iso_42001_total"], 10)
        self.assertEqual(soa["iso_27001_total"], 10)

        c3, _, obl = _http_call(self.base, "/api/governance/iso/obligations", headers=self.ag)
        self.assertEqual(c3, 200)
        self.assertGreaterEqual(len(obl["obligations"]), 10)

    def test_iso_9001_capa_maker_checker_blocks_self_verification(self):
        c, _, created = _http_call(
            self.base,
            "/api/governance/iso/capa",
            {
                "source": "Internal QA",
                "title": "Enforce s129 template version check",
                "root_cause": "Missing header field",
                "corrective_action": "Validate template header",
                "preventive_action": "Add regression test",
            },
            headers=self.ap1,
        )
        self.assertEqual(c, 200, created)
        cid = created["capa"]["capa_id"]

        # Self-verification -> 403 + SOX_SOD_VIOLATION_BLOCKED
        c_self, _, err = _http_call(
            self.base,
            f"/api/governance/iso/capa/{cid}/status",
            {"status": "VERIFIED_CLOSED", "note": "Self verifying"},
            headers=self.ap1,
        )
        self.assertEqual(c_self, 403, err)
        self.assertGreaterEqual(self.pf.audit.count_events("SOX_SOD_VIOLATION_BLOCKED"), 1)

        # Distinct verifier succeeds
        ap2 = _login_hdr(self.base, "manager.kagiso", "manager123")
        c_ok, _, upd = _http_call(
            self.base,
            f"/api/governance/iso/capa/{cid}/status",
            {"status": "VERIFIED_CLOSED", "note": "Independently verified"},
            headers=ap2,
        )
        self.assertEqual(c_ok, 200, upd)
        self.assertEqual(upd["capa"]["status"], "VERIFIED_CLOSED")
        self.assertEqual(upd["capa"]["effectiveness_verified_by"], "manager.kagiso")

    def test_iso_31000_risks_27701_dsar_retention_and_22301_drill(self):
        c, _, rlist = _http_call(self.base, "/api/governance/iso/risks", headers=self.ag)
        self.assertEqual(c, 200)
        self.assertEqual(len(rlist["risks"]), 6)

        c_r, _, rupd = _http_call(
            self.base,
            "/api/governance/iso/risks",
            {
                "risk_id": "RSK-TEST",
                "domain": "AI Governance",
                "title": "Unmitigated test risk",
                "likelihood": 5,
                "impact": 4,
                "residual_likelihood": 4,
                "residual_impact": 4,
                "appetite_threshold": 9,
            },
            headers=self.ag,
        )
        self.assertEqual(c_r, 200, rupd)
        self.assertEqual(rupd["risk"]["inherent_score"], 20)
        self.assertEqual(rupd["risk"]["residual_score"], 16)
        self.assertEqual(rupd["risk"]["appetite_status"], "EXCEEDS_APPETITE")

        # ISO 27701 DSAR ERASURE_CHECK on active account triggers 7-year statutory retention override
        acc = _pick_clean_account(self.pf)
        c_d, _, ds = _http_call(
            self.base,
            "/api/governance/iso/dsar",
            {"account_id": acc, "request_type": "ERASURE_CHECK", "role_tag": "DATA_CONTROLLER"},
            headers=self.ag,
        )
        self.assertEqual(c_d, 200, ds)
        self.assertTrue(ds["dsar"]["retention_override"])
        self.assertIn("7-year", ds["dsar"]["retention_note"])

        did = ds["dsar"]["dsar_id"]
        c_dc, _, ddone = _http_call(
            self.base,
            f"/api/governance/iso/dsar/{did}/complete",
            {"note": "Processing restricted under statutory retention"},
            headers=self.ap1,
        )
        self.assertEqual(c_dc, 200, ddone)
        self.assertEqual(ddone["dsar"]["status"], "COMPLETED")

        # ISO 22301 live offline continuity drill
        c_dr, _, dr = _http_call(self.base, "/api/governance/iso/bcms/drills", {}, headers=self.ag)
        self.assertEqual(c_dr, 200, dr)
        self.assertEqual(dr["drill"]["status"], "PASSED")
        self.assertLessEqual(dr["drill"]["rto_actual_minutes"], 15.0)
        self.assertEqual(dr["drill"]["rpo_actual"], "0 committed transactions")
        self.assertGreaterEqual(self.pf.audit.count_events("ISO_BCMS_DRILL_PASSED"), 1)
        self.assertTrue(self.pf.audit.verify()["valid"])


class SoxControlEngineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "sox.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        self.ag = _login_hdr(self.base, "agent.thabo", "agent123")
        self.ap1 = _login_hdr(self.base, "supervisor.lerato", "approver123")
        self.ap2 = _login_hdr(self.base, "manager.kagiso", "manager123")
        self.aud = _login_hdr(self.base, "compliance.sipho", "auditor123")

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_auditor_read_only_and_period_close_lock_with_post_close_adjustment(self):
        for path, body in (
            ("/api/governance/kill-switch", {"engaged": True}),
            ("/api/governance/iso/bcms/drills", {}),
            ("/api/governance/sox/periods/2026-11/seal", {}),
            ("/api/governance/sox/section-302/attest", {"period_key": "2026-11"}),
            ("/api/governance/incidents", {"title": "Test", "severity": "LOW"}),
            ("/api/connectors/hub/collections_core_adapter/sync", {"use_sample": True}),
        ):
            c, _, err = _http_call(self.base, path, body, headers=self.aud)
            self.assertEqual(c, 403, f"AUDITOR should get 403 on {path}: {c} {err}")

        # Seal 2026-11 (APPROVER only; AGENT -> 403)
        self.assertEqual(_http_call(self.base, "/api/governance/sox/periods/2026-11/seal", {}, headers=self.ag)[0], 403)
        c_seal, _, sealed = _http_call(self.base, "/api/governance/sox/periods/2026-11/seal", {}, headers=self.ap1)
        self.assertEqual(c_seal, 200, sealed)
        self.assertEqual(sealed["period"]["status"], "SEALED")
        self.assertEqual(len(sealed["period"]["period_head_hash"]), 64)

        # Backdated mutation into SEALED 2026-11 -> 409 PERIOD_SEALED_SOX
        c_blk, _, blk = _http_call(
            self.base,
            "/api/governance/sox/financial-events",
            {
                "accounting_period": "2026-11",
                "account_id": "TC-1003",
                "event_type": "RESERVE_ADJUSTMENT",
                "before_value_zar": 100_000,
                "after_value_zar": 250_000,
            },
            headers=self.ap1,
        )
        self.assertEqual(c_blk, 409, blk)
        self.assertEqual(blk["code"], "PERIOD_SEALED_SOX")
        self.assertGreaterEqual(self.pf.audit.count_events("SOX_SEALED_PERIOD_MUTATION_BLOCKED"), 1)

        # Post-close adjustment with maker == checker -> 403 + SOX_SOD_VIOLATION_BLOCKED
        c_sod, _, _ = _http_call(
            self.base,
            "/api/governance/sox/periods/2026-11/post-close-adjustment",
            {
                "account_id": "TC-1003",
                "maker_id": "supervisor.lerato",
                "before_value_zar": 100_000,
                "after_value_zar": 250_000,
                "reason_code": "AUDIT_ADJ_01",
            },
            headers=self.ap1,
        )
        self.assertEqual(c_sod, 403)
        self.assertGreaterEqual(self.pf.audit.count_events("SOX_SOD_VIOLATION_BLOCKED"), 1)

        # Distinct maker/checker post-close adjustment -> 200 with before/after diff & MATERIAL tier
        c_pca, _, pca = _http_call(
            self.base,
            "/api/governance/sox/periods/2026-11/post-close-adjustment",
            {
                "account_id": "TC-1003",
                "maker_id": "agent.thabo",
                "before_value_zar": 100_000,
                "after_value_zar": 250_000,
                "reason_code": "AUDIT_ADJ_01",
            },
            headers=self.ap2,
        )
        self.assertEqual(c_pca, 200, pca)
        self.assertEqual(pca["event"]["delta_zar"], 150_000.0)
        self.assertEqual(pca["event"]["materiality_tier"], "MATERIAL_CONTROLLER_REQUIRED")
        self.assertGreaterEqual(self.pf.audit.count_events("SOX_POST_CLOSE_ADJUSTMENT_APPROVED"), 1)

    def test_itgc_changes_uar_sox302_and_anchor_export(self):
        # Change log rejects self-approval
        c_bad, _, _ = _http_call(
            self.base,
            "/api/governance/sox/changes",
            {
                "change_ticket_id": "CHG-900",
                "summary": "Raise call capacity",
                "requested_by": "supervisor.lerato",
                "approved_by": "supervisor.lerato",
                "before": {"call_capacity": 120},
                "after": {"call_capacity": 200},
            },
            headers=self.ap1,
        )
        self.assertEqual(c_bad, 403)

        c_ok, _, chg = _http_call(
            self.base,
            "/api/governance/sox/changes",
            {
                "change_ticket_id": "CHG-901",
                "summary": "Raise call capacity",
                "requested_by": "agent.thabo",
                "approved_by": "supervisor.lerato",
                "before": {"call_capacity": 120},
                "after": {"call_capacity": 200},
            },
            headers=self.ap1,
        )
        self.assertEqual(c_ok, 200, chg)

        # UAR create + self-certify blocked + distinct certify succeeds
        _, _, uar = _http_call(self.base, "/api/governance/sox/uar", {"quarter": "2026-Q4"}, headers=self.ap1)
        rid = uar["review"]["review_id"]
        self.assertEqual(_http_call(self.base, "/api/governance/sox/uar/certify", {"review_id": rid}, headers=self.ap1)[0], 403)
        c_cert, _, cert = _http_call(self.base, "/api/governance/sox/uar/certify", {"review_id": rid, "notes": "Verified"}, headers=self.ap2)
        self.assertEqual(c_cert, 200, cert)
        self.assertEqual(cert["review"]["status"], "CERTIFIED")

        # SOX 302 attestation bound to live head hash
        _, _, ver = _http_call(self.base, "/api/audit/verify", headers=self.ap1)
        c_att, _, att = _http_call(self.base, "/api/governance/sox/section-302/attest", {"period_key": "2026-12"}, headers=self.ap1)
        self.assertEqual(c_att, 200, att)
        self.assertEqual(att["attestation"]["head_hash"], ver["head_hash"])
        self.assertEqual(att["attestation"]["checked_records"], ver["checked_records"])

        # SOX 802 external anchor export
        c_anc, _, anc = _http_call(self.base, "/api/governance/anchor-export", {}, headers=self.ap1)
        self.assertEqual(c_anc, 200, anc)
        self.assertEqual(anc["retention_policy_years"], 7)
        self.assertEqual(len(anc["merkle_root"]), 64)
        self.assertEqual(len(anc["head_hash"]), 64)
        self.assertTrue(anc["chain_valid"])

        _, _, sod = _http_call(self.base, "/api/governance/sox/sod-matrix", headers=self.aud)
        self.assertGreaterEqual(sod["blocked_violation_count"], 2)
        self.assertTrue(self.pf.audit.verify()["valid"])


class GearAiStatutoryAndPersistenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "gear.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        self.ag = _login_hdr(self.base, "agent.thabo", "agent123")
        self.ap1 = _login_hdr(self.base, "supervisor.lerato", "approver123")

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_kill_switch_forces_deterministic_fallback_and_persists(self):
        called = {"count": 0}

        class SpyProvider:
            name = "external-llm"
            model = "spy-model"

            def complete_json(self, *a, **kw):
                called["count"] += 1
                return {"headline": "Should never run", "talking_points": ["x"], "watch_outs": []}

        self.pf.llm = SpyProvider()
        # AGENT cannot toggle kill switch
        self.assertEqual(_http_call(self.base, "/api/governance/kill-switch", {"engaged": True}, headers=self.ag)[0], 403)
        c, _, ks = _http_call(self.base, "/api/governance/kill-switch", {"engaged": True, "reason": "Drift alert"}, headers=self.ap1)
        self.assertEqual(c, 200, ks)
        self.assertTrue(ks["kill_switch"]["engaged"])
        self.assertGreaterEqual(self.pf.audit.count_events("AI_KILL_SWITCH_ENGAGED"), 1)

        acc = _pick_clean_account(self.pf)
        c_b, _, brief = _http_call(self.base, f"/api/account/{acc}/copilot/brief", {}, headers=self.ag)
        self.assertEqual(c_b, 200, brief)
        self.assertEqual(called["count"], 0)
        self.assertEqual(brief["source"], "offline")
        self.assertTrue(brief["kill_switch_engaged"])
        self.assertIn("Rules-Only", self.pf.decisions[acc]["label"])

        # Disengage restores normal mode
        c2, _, ks2 = _http_call(self.base, "/api/governance/kill-switch", {"engaged": False}, headers=self.ap1)
        self.assertEqual(c2, 200, ks2)
        self.assertFalse(ks2["kill_switch"]["engaged"])
        self.assertGreaterEqual(self.pf.audit.count_events("AI_KILL_SWITCH_DISENGAGED"), 1)

    def test_legal_rep_hard_stop_and_expired_panel_blocks_handover_409(self):
        acc_id = _pick_clean_account(self.pf)
        acc = dict(self.pf.by_id[acc_id])
        acc["legal_rep_notified"] = True
        verdict = policy.evaluate(acc, date.today(), self.pf.policy)
        self.assertIsNotNone(verdict["hard_stop"])
        self.assertIn("Legal representative", verdict["hard_stop"]["reason"])
        for ch in ("sms", "whatsapp", "email", "call"):
            self.assertIn(ch, verdict["blocked"])
        dec = engine.decide(acc, 0.5, [], datetime.now(), self.pf.policy)
        self.assertEqual(dec["treatment"], "specialist")
        g = guardrails.check("Please pay your arrears today", acc, dec, kind="reply")
        self.assertFalse(g["passed"])
        self.assertIn("CFDC_LEGAL_REP_NOTIFIED", g["blocked_rules"])

        # Expired DCA CFDC registration blocks retail handover approval with 409
        self.pf.by_id[acc_id].update(s129_sent=True, s129_days_ago=30, broken_ptp=3)
        c_dr, _, dr = _http_call(self.base, f"/api/account/{acc_id}/handover/draft", {"panel_type": "EXTERNAL_DCA"}, headers=self.ag)
        self.assertEqual(c_dr, 200, dr)
        c_blk, _, blk = _http_call(
            self.base,
            f"/api/account/{acc_id}/handover/approve",
            {"panel_type": "EXTERNAL_DCA", "panel_id": "PNL-DCA-EXP", "decision": "APPROVE", "notes": "Attempt expired panel"},
            headers=self.ap1,
        )
        self.assertEqual(c_blk, 409, blk)
        self.assertEqual(blk["code"], "PANEL_COMPLIANCE_EXPIRED")

        # Also blocked on Trade Credit liaison handover
        c_tc, _, tc_blk = _http_call(
            self.base,
            "/api/tradecredit/liaison/handover",
            {"account_id": "TC-1001", "panel_id": "PNL-DCA-EXP"},
            headers=self.ag,
        )
        self.assertEqual(c_tc, 409, tc_blk)
        self.assertEqual(tc_blk["code"], "PANEL_COMPLIANCE_EXPIRED")

    def test_popia_s71_contest_fairness_and_incident_persistence(self):
        acc_id = _pick_clean_account(self.pf)
        c, _, ct = _http_call(
            self.base,
            "/api/governance/popia-s71/contest",
            {"account_id": acc_id, "reason": "Customer submitted updated payslip contesting automated score"},
            headers=self.ag,
        )
        self.assertEqual(c, 200, ct)
        self.assertTrue(ct["escalation_paused"])
        cid = ct["contest"]["contest_id"]
        # Escalation paused on account
        v = policy.evaluate(self.pf.by_id[acc_id], date.today(), self.pf.policy)
        self.assertIn("legal", v["blocked"])
        self.assertIn("s129", v["blocked"])

        # Resolve as human override -> 100% Meaningful Human Override Rate
        c_r, _, res = _http_call(
            self.base,
            f"/api/governance/popia-s71/contest/{cid}/resolve",
            {"outcome": "OVERRIDDEN_BY_HUMAN", "resolution_reason": "Reduced instalment agreed after payslip review."},
            headers=self.ap1,
        )
        self.assertEqual(c_r, 200, res)
        self.assertEqual(res["meaningful_human_override_rate_pct"], 100.0)

        # Fairness audit
        c_f, _, fair = _http_call(self.base, "/api/governance/fairness", headers=self.ag)
        self.assertEqual(c_f, 200, fair)
        self.assertIn("balance_tier", fair["slices"])
        self.assertIn("synthetic_region", fair["slices"])
        self.assertIn("entity_type", fair["slices"])
        self.assertGreaterEqual(self.pf.audit.count_events("FAIRNESS_AUDIT_EXECUTED"), 1)

        # Incident register persists across SQLite reload
        c_i, _, inc = _http_call(
            self.base,
            "/api/governance/incidents",
            {"title": "Simulated webhook timeout spike", "severity": "HIGH", "category": "CYBER_OPERATIONAL"},
            headers=self.ag,
        )
        self.assertEqual(c_i, 200, inc)
        inc_id = inc["incident"]["incident_id"]

        _stop_server(self.pf, self.httpd)
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        ag2 = _login_hdr(self.base, "agent.thabo", "agent123")
        _, _, inc_list = _http_call(self.base, "/api/governance/incidents", headers=ag2)
        self.assertTrue(any(i["incident_id"] == inc_id for i in inc_list["incidents"]))
        self.assertTrue(self.pf.audit.verify()["valid"])


class UniversalConnectorHubAndDossierTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "hub.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        self.ag = _login_hdr(self.base, "agent.thabo", "agent123")
        self.api_hdr = {"X-CollectIQ-API-Key": self.pf.auth.api_key}

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_hub_lists_8_adapters_dry_run_and_sync_with_sox_diff(self):
        c, _, ov = _http_call(self.base, "/api/connectors/hub", headers=self.api_hdr)
        self.assertEqual(c, 200, ov)
        self.assertEqual(ov["adapter_count"], 8)
        ids = [a["adapter_id"] for a in ov["adapters"]]
        self.assertEqual(set(ids), set(hub.ADAPTER_ORDER))
        self.assertIn("sap_fica", ids)
        self.assertIn("sap_fscm", ids)

        # Dry-run on collections_core_adapter is strictly zero-mutation
        before_audit = len(self.pf.audit)
        c_d, _, dry = _http_call(
            self.base,
            "/api/connectors/hub/collections_core_adapter/dry-run",
            {"use_sample": True},
            headers=self.api_hdr,
        )
        self.assertEqual(c_d, 200, dry)
        self.assertFalse(dry["mutated"])
        self.assertEqual(len(self.pf.audit), before_audit)
        self.assertNotIn("CORE-7001", self.pf.by_id)

        # Sync across collections_core_adapter, legal_matter_adapter, credit_insurance_core_adapter, sap_fica
        for aid in ("collections_core_adapter", "legal_matter_adapter", "credit_insurance_core_adapter", "sap_fica"):
            cs, _, res = _http_call(
                self.base,
                f"/api/connectors/hub/{aid}/sync",
                {"use_sample": True},
                headers=self.api_hdr,
            )
            self.assertEqual(cs, 200, f"{aid}: {cs} {res}")
            self.assertGreaterEqual(res["synced_count"], 1)
            self.assertEqual(len(res["receipt"]["record_hash"]), 64)

        # CORE-7002 had legal_rep_notified=True -> HARD_STOP
        self.assertIsNotNone(self.pf.decisions["CORE-7002"]["hard_stop"])

        # payment_mandate_adapter settled payment logs SOX before/after ZAR diff & updates reserve/targets
        tc_before = self.pf.tradecredit.get_account("TC-1003")
        prev_res = tc_before["reserve_zar"]
        prev_salv = tc_before["salvage_recovered_zar"]
        cp, _, pres = _http_call(
            self.base,
            "/api/connectors/hub/payment_mandate_adapter/sync",
            {"use_sample": True},
            headers=self.ag,
        )
        self.assertEqual(cp, 200, pres)
        self.assertGreaterEqual(len(pres["sox_events"]), 2)
        tc_after = self.pf.tradecredit.get_account("TC-1003")
        self.assertGreater(tc_after["salvage_recovered_zar"], prev_salv)
        self.assertLess(tc_after["reserve_zar"], prev_res)
        self.assertTrue(self.pf.audit.verify()["valid"])

    def test_dossier_17_frameworks_white_label_footer_and_stdlib_ast(self):
        ch, hdrs, html_doc = _http_call(self.base, "/api/governance/dossier", headers=self.ag)
        self.assertEqual(ch, 200)
        self.assertIn("text/html", hdrs.get("Content-Type", ""))
        _assert_white_label(self, html_doc, "dossier HTML")

        cj, _, dj = _http_call(self.base, "/api/governance/dossier?format=json", headers=self.ag)
        self.assertEqual(cj, 200, dj)
        self.assertEqual(dj["frameworks_count"], 17)
        self.assertEqual(len(dj["anchor_receipt"]["head_hash"]), 64)
        self.assertEqual(len(dj["anchor_receipt"]["merkle_root"]), 64)
        self.assertIn(dj["anchor_receipt"]["head_hash"], html_doc)
        self.assertIn(dj["anchor_receipt"]["merkle_root"], html_doc)
        self.assertGreaterEqual(dj["gear_maturity_score_pct"], 90.0)
        _assert_white_label(self, json.dumps(dj), "dossier JSON")

        # UI white-label + exact sidebar footer lock
        ui = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        _assert_white_label(self, ui, "web/index.html")
        self.assertIn("Governance, ISO IMS &amp; SOX Command Centre", ui)
        self.assertIn("Universal 8-Connector Enterprise Hub", ui)
        foot = re.search(r'<div class="foot">(.*?)</div>', ui, re.S).group(1)
        self.assertEqual(re.sub(r"<[^>]+>", " ", foot).split(), ["Desigan", "Tharmen", "⚙"])

        # White-label check on all new v1.4 Python modules
        v14_files = [
            "collectiq/governance.py",
            "collectiq/iso_ims.py",
            "collectiq/sox.py",
            "collectiq/connectors/hub.py",
        ]
        for rel in v14_files:
            _assert_white_label(self, (ROOT / rel).read_text(encoding="utf-8"), rel)

        # Stdlib-only AST check across server.py, api/index.py, scripts/vercel_build.py, and all collectiq/
        stdlib = set(sys.stdlib_module_names)
        py_files = [
            ROOT / "server.py",
            ROOT / "api" / "index.py",
            ROOT / "scripts" / "vercel_build.py",
            *(ROOT / "collectiq").rglob("*.py"),
        ]
        for p in py_files:
            rel = str(p.relative_to(ROOT)).replace("\\", "/")
            allowed = stdlib | {"collectiq", "server"}
            if rel == "collectiq/llm.py":
                allowed = allowed | {"anthropic"}  # pre-existing optional lazy import
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, allowed, f"Non-stdlib import {top!r} in {rel}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    self.assertIn(top, allowed, f"Non-stdlib import {top!r} in {rel}")


if __name__ == "__main__":
    unittest.main()
