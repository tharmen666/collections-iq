"""CollectIQ v1.1 commercial hardening verification suite.

Covers:
  1. SQLite WAL persistence across server/platform restart
  2. 20-thread concurrency stress test against ThreadingHTTPServer
  3. Role-based auth (AGENT / APPROVER / AUDITOR) & maker-checker enforcement
  4. Hard statutory override lock on all 5 hard-stop categories
  5. Bring-your-own-book CSV upload, PII masking, reset, and HTML/CSV exports
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from collectiq import audit, ingest  # noqa: E402
from collectiq.storage import Storage  # noqa: E402
from test_release import BANNED  # noqa: E402


def _http_call(base: str, path: str, body=None, headers: dict | None = None,
               method: str | None = None, raw_body: bytes | None = None):
    hdrs = dict(headers or {})
    if raw_body is not None:
        data = raw_body
        m = method or "POST"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        m = method or "POST"
    else:
        data = None
        m = method or "GET"
    req = urllib.request.Request(base + path, data=data, headers=hdrs, method=m)
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            payload = json.loads(raw) if "application/json" in ctype else raw.decode("utf-8")
            return resp.status, dict(resp.headers), payload
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw)
        except Exception:
            payload = raw.decode("utf-8", errors="replace")
        hdr_out = dict(exc.headers)
        exc.close()
        return exc.code, hdr_out, payload


def _start_server(db_path: str | Path, n_history: int = 800, n_portfolio: int = 120):
    pf = server.Platform(n_history=n_history, n_portfolio=n_portfolio, db_path=db_path)
    server.Handler.pf = pf
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    return pf, httpd, base


def _stop_server(pf: server.Platform, httpd: ThreadingHTTPServer):
    httpd.shutdown()
    httpd.server_close()
    pf.close()


def _login(base: str, username: str, password: str) -> tuple[int, dict, dict]:
    return _http_call(base, "/api/auth/login", {"username": username, "password": password})


def _pick_clean_account(pf: server.Platform, min_balance: float = 0.0) -> str:
    for d in pf.decisions.values():
        acc = pf.by_id[d["account_id"]]
        if not d["hard_stop"] and acc["last_payment_days"] < 500 and acc["balance"] >= min_balance:
            return d["account_id"]
    raise AssertionError("No eligible clean account found")


def _assert_no_banned_names(test_case: unittest.TestCase, text: str):
    low = text.lower()
    for pat in BANNED:
        test_case.assertIsNone(re.search(pat, low), f"Banned brand regex {pat!r} matched output")


class PersistenceTests(unittest.TestCase):
    def test_sqlite_wal_and_in_memory_support(self):
        mem = Storage(":memory:")
        self.assertEqual(mem.db_path, ":memory:")
        mem.set_state("k", {"v": 1})
        self.assertEqual(mem.get_state("k"), {"v": 1})
        mem.close()

        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "sub" / "dir" / "collectiq.db"
            st = Storage(nested)
            self.assertTrue(nested.parent.is_dir())
            self.assertEqual(st.journal_mode(), "wal")
            st.close()

    def test_state_and_audit_persist_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "data" / "collectiq.db"
            pf1, httpd1, base1 = _start_server(db_path)
            try:
                acc = _pick_clean_account(pf1, min_balance=20_000)
                pf1.by_id[acc].update(s129_sent=True, s129_days_ago=30, broken_ptp=2)

                _, _, agent_login = _login(base1, "agent.thabo", "agent123")
                ah = {"Authorization": f"Bearer {agent_login['token']}"}
                _, _, sup_login = _login(base1, "supervisor.lerato", "approver123")
                sh = {"Authorization": f"Bearer {sup_login['token']}"}

                code, _, _ = _http_call(base1, f"/api/account/{acc}/arrangement", {"amount": 1000, "instalments": 3}, headers=ah)
                self.assertEqual(code, 200)
                for _ in range(6):
                    code, _, _ = _http_call(base1, f"/api/account/{acc}/followup/run", {"outcome": "missed"}, headers=ah)
                    self.assertEqual(code, 200)

                code, _, _ = _http_call(base1, f"/api/account/{acc}/aod/draft", {}, headers=ah)
                self.assertEqual(code, 200)
                code, _, aod_dec = _http_call(
                    base1,
                    f"/api/account/{acc}/aod/approve",
                    {"decision": "APPROVE", "notes": "Verified affordability"},
                    headers=sh,
                )
                self.assertEqual(code, 200, aod_dec)

                code, _, _ = _http_call(
                    base1,
                    f"/api/account/{acc}/handover/draft",
                    {"panel_type": "INSURER_PANEL_COLLECTOR"},
                    headers=ah,
                )
                self.assertEqual(code, 200)
                code, _, ho_dec = _http_call(
                    base1,
                    f"/api/account/{acc}/handover/approve",
                    {"panel_type": "INSURER_PANEL_COLLECTOR", "decision": "APPROVE", "notes": "Gate verified"},
                    headers=sh,
                )
                self.assertEqual(code, 200, ho_dec)

                code, _, _ = _http_call(
                    base1,
                    "/api/strategy/publish",
                    {"policy": {"call_capacity": 85}, "note": "Persisted policy"},
                    headers=sh,
                )
                self.assertEqual(code, 200)

                code, _, v1 = _http_call(base1, "/api/audit/verify")
                self.assertEqual(code, 200)
                self.assertTrue(v1["valid"])
                head1, count1 = v1["head_hash"], v1["checked_records"]
            finally:
                _stop_server(pf1, httpd1)

            # Re-instantiate Platform & HTTP server from the exact same SQLite DB file
            pf2, httpd2, base2 = _start_server(db_path)
            try:
                self.assertTrue(pf2.boot_audit_verification["valid"])
                self.assertEqual(pf2.boot_audit_verification["head_hash"], head1)
                self.assertEqual(pf2.boot_audit_verification["checked_records"], count1)

                code, _, v2 = _http_call(base2, "/api/audit/verify")
                self.assertEqual(code, 200)
                self.assertTrue(v2["valid"])
                self.assertEqual(v2["head_hash"], head1)
                self.assertEqual(v2["checked_records"], count1)

                code, _, wf = _http_call(base2, f"/api/account/{acc}/workflow")
                self.assertEqual(code, 200)
                self.assertIsNotNone(wf["arrangement"])
                self.assertEqual(wf["arrangement"]["state"], "ESCALATE_REVIEW")
                self.assertEqual(wf["aod"]["status"], "APPROVED_AOD_ISSUED")
                self.assertEqual(wf["aod"]["receipt"]["record_hash"], aod_dec["receipt"]["record_hash"])
                self.assertEqual(wf["handover"]["status"], "APPROVED_HANDOVER_RELEASED")
                self.assertEqual(wf["handover"]["receipt"]["record_hash"], ho_dec["receipt"]["record_hash"])

                code, _, summ = _http_call(base2, "/api/summary")
                self.assertEqual(code, 200)
                self.assertEqual(summ["policy"]["call_capacity"], 85)
            finally:
                _stop_server(pf2, httpd2)

    def test_custom_csv_book_persists_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "custom_book.db"
            tpl_csv = ingest.generate_template_csv()
            pf1, httpd1, base1 = _start_server(db_path)
            try:
                _, _, ag = _login(base1, "agent.thabo", "agent123")
                ah = {"Authorization": f"Bearer {ag['token']}"}
                code, _, up = _http_call(base1, "/api/portfolio/upload", {"csv_text": tpl_csv, "mask_pii": True}, headers=ah)
                self.assertEqual(code, 200, up)
                _, _, v1 = _http_call(base1, "/api/audit/verify")
                self.assertTrue(v1["valid"])
            finally:
                _stop_server(pf1, httpd1)

            pf2, httpd2, base2 = _start_server(db_path)
            try:
                code, _, summ = _http_call(base2, "/api/summary")
                self.assertEqual(code, 200)
                self.assertEqual(summ["portfolio"]["source"], "csv")
                self.assertEqual(summ["kpis"]["accounts"], 10)
                code, _, v2 = _http_call(base2, "/api/audit/verify")
                self.assertTrue(v2["valid"])
                self.assertEqual(v2["head_hash"], v1["head_hash"])
            finally:
                _stop_server(pf2, httpd2)


class ConcurrencyStressTests(unittest.TestCase):
    def test_20_thread_concurrent_writes_keep_audit_chain_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "stress.db"
            pf, httpd, base = _start_server(db_path, n_history=800, n_portfolio=150)
            try:
                eligible = [
                    d["account_id"]
                    for d in pf.decisions.values()
                    if not d["hard_stop"] and pf.by_id[d["account_id"]]["last_payment_days"] < 500
                ]
                self.assertGreaterEqual(len(eligible), 20)
                targets = eligible[:20]

                _, _, ag = _login(base, "agent.thabo", "agent123")
                ah = {"Authorization": f"Bearer {ag['token']}"}

                n_threads = 20
                barrier = threading.Barrier(n_threads)
                errors: list[Exception] = []
                seqs: list[int] = []
                lock = threading.Lock()

                def worker(idx: int):
                    acc = targets[idx]
                    try:
                        barrier.wait(timeout=10)
                        c1, _, r1 = _http_call(
                            base,
                            f"/api/account/{acc}/outcome",
                            {"outcome": "PTP", "amount": 450, "note": f"thread-{idx}"},
                            headers=ah,
                        )
                        c2, _, r2 = _http_call(
                            base,
                            f"/api/account/{acc}/arrangement",
                            {"amount": 450, "instalments": 2},
                            headers=ah,
                        )
                        c3, _, _ = _http_call(base, "/api/audit/verify", headers=ah)
                        if c1 != 200 or c2 != 200 or c3 != 200:
                            raise AssertionError(f"Unexpected codes {(c1, c2, c3)}: {r1} / {r2}")
                        with lock:
                            seqs.append(r1["seq"])
                            seqs.append(r2["receipt"]["seq"])
                    except Exception as exc:
                        with lock:
                            errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30)

                self.assertEqual(errors, [], f"Concurrent errors occurred: {errors}")
                self.assertEqual(len(seqs), 40)
                self.assertEqual(len(set(seqs)), 40, "Duplicate audit sequence numbers detected")

                code, _, verify_res = _http_call(base, "/api/audit/verify")
                self.assertEqual(code, 200)
                self.assertTrue(verify_res["valid"], verify_res)

                all_rows = pf.audit.latest(500)
                all_seqs = sorted(r["seq"] for r in all_rows)
                self.assertEqual(all_seqs, list(range(1, len(all_rows) + 1)))
            finally:
                _stop_server(pf, httpd)


class AuthAndMakerCheckerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "auth.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        self.acc = _pick_clean_account(self.pf, min_balance=20_000)
        self.pf.by_id[self.acc].update(s129_sent=True, s129_days_ago=30, broken_ptp=2)

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_login_token_transports_and_logout_revocation(self):
        code, _, _ = _login(self.base, "agent.thabo", "wrongpass")
        self.assertEqual(code, 401)

        code, hdrs, res = _login(self.base, "agent.thabo", "agent123")
        self.assertEqual(code, 200)
        self.assertEqual(res["role"], "AGENT")
        self.assertIn("HttpOnly", hdrs.get("Set-Cookie", ""))

        tok = res["token"]
        # 1. Bearer header
        c, _, me = _http_call(self.base, "/api/auth/me", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual((c, me["authenticated"], me["role"]), (200, True, "AGENT"))
        # 2. X-CollectIQ-Token header
        c, _, me = _http_call(self.base, "/api/auth/me", headers={"X-CollectIQ-Token": tok})
        self.assertEqual((c, me["authenticated"], me["username"]), (200, True, "agent.thabo"))
        # 3. HttpOnly Cookie transport
        c, _, me = _http_call(self.base, "/api/auth/me", headers={"Cookie": f"collectiq_session={tok}"})
        self.assertEqual((c, me["authenticated"], me["username"]), (200, True, "agent.thabo"))

        # Logout revokes token
        c, _, _ = _http_call(self.base, "/api/auth/logout", {}, headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(c, 200)
        c, _, _ = _http_call(self.base, "/api/auth/me", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(c, 401)

    def test_require_auth_env_flag_blocks_unauthenticated_requests(self):
        prev = os.environ.get("COLLECTIQ_REQUIRE_AUTH")
        os.environ["COLLECTIQ_REQUIRE_AUTH"] = "1"
        try:
            c, _, _ = _http_call(self.base, "/api/summary")
            self.assertEqual(c, 401)
            c, _, _ = _http_call(self.base, f"/api/account/{self.acc}/outcome", {"outcome": "PTP"})
            self.assertEqual(c, 401)
        finally:
            if prev is None:
                os.environ.pop("COLLECTIQ_REQUIRE_AUTH", None)
            else:
                os.environ["COLLECTIQ_REQUIRE_AUTH"] = prev

    def test_roles_and_maker_checker_enforcement(self):
        _, _, ag = _login(self.base, "agent.thabo", "agent123")
        _, _, ap1 = _login(self.base, "supervisor.lerato", "approver123")
        _, _, ap2 = _login(self.base, "manager.kagiso", "manager123")
        _, _, aud = _login(self.base, "compliance.sipho", "auditor123")
        ah = {"Authorization": f"Bearer {ag['token']}"}
        ap1h = {"Authorization": f"Bearer {ap1['token']}"}
        ap2h = {"Authorization": f"Bearer {ap2['token']}"}
        audh = {"Authorization": f"Bearer {aud['token']}"}

        # AUDITOR can read and verify, cannot mutate anything
        self.assertEqual(_http_call(self.base, "/api/summary", headers=audh)[0], 200)
        self.assertEqual(_http_call(self.base, "/api/audit/verify", headers=audh)[0], 200)
        self.assertEqual(_http_call(self.base, "/api/audit/certificate", headers=audh)[0], 200)
        for path, body in [
            (f"/api/account/{self.acc}/outcome", {"outcome": "PTP", "note": "x"}),
            (f"/api/account/{self.acc}/arrangement", {"amount": 500, "instalments": 2}),
            (f"/api/account/{self.acc}/aod/draft", {}),
            (f"/api/account/{self.acc}/handover/draft", {"panel_type": "EXTERNAL_DCA"}),
            ("/api/strategy/publish", {"policy": {"call_capacity": 90}}),
            ("/api/portfolio/upload", {"csv_text": ingest.generate_template_csv()}),
            ("/api/portfolio/reset", {}),
        ]:
            c, _, err = _http_call(self.base, path, body, headers=audh)
            self.assertEqual(c, 403, f"AUDITOR should get 403 on {path}, got {c}: {err}")

        # AGENT can draft AOD & handover, cannot approve or publish strategy
        self.assertEqual(_http_call(self.base, f"/api/account/{self.acc}/aod/draft", {}, headers=ah)[0], 200)
        self.assertEqual(
            _http_call(self.base, f"/api/account/{self.acc}/handover/draft", {"panel_type": "EXTERNAL_DCA"}, headers=ah)[0],
            200,
        )
        self.assertEqual(
            _http_call(self.base, f"/api/account/{self.acc}/aod/approve", {"decision": "APPROVE", "notes": "ok"}, headers=ah)[0],
            403,
        )
        self.assertEqual(
            _http_call(
                self.base,
                f"/api/account/{self.acc}/handover/approve",
                {"panel_type": "EXTERNAL_DCA", "decision": "APPROVE", "notes": "ok"},
                headers=ah,
            )[0],
            403,
        )
        self.assertEqual(_http_call(self.base, "/api/strategy/publish", {"policy": {"call_capacity": 90}}, headers=ah)[0], 403)

        # Maker-checker: APPROVER 1 drafts a new AOD & handover and tries to self-approve -> 403
        self.assertEqual(_http_call(self.base, f"/api/account/{self.acc}/aod/draft", {}, headers=ap1h)[0], 200)
        self.assertEqual(
            _http_call(self.base, f"/api/account/{self.acc}/handover/draft", {"panel_type": "EXTERNAL_DCA"}, headers=ap1h)[0],
            200,
        )
        c, _, err = _http_call(
            self.base,
            f"/api/account/{self.acc}/aod/approve",
            {"decision": "APPROVE", "notes": "self check"},
            headers=ap1h,
        )
        self.assertEqual(c, 403, err)
        c, _, err = _http_call(
            self.base,
            f"/api/account/{self.acc}/handover/approve",
            {"panel_type": "EXTERNAL_DCA", "decision": "APPROVE", "notes": "self check"},
            headers=ap1h,
        )
        self.assertEqual(c, 403, err)

        # Statutory gate re-run at approval time returns 409 if account enters debt review
        self.pf.by_id[self.acc]["flags"]["debt_review"] = True
        c, _, blk = _http_call(
            self.base,
            f"/api/account/{self.acc}/aod/approve",
            {"decision": "APPROVE", "notes": "ok"},
            headers=ap2h,
        )
        self.assertEqual(c, 409, blk)
        self.pf.by_id[self.acc]["flags"]["debt_review"] = False

        # Distinct APPROVER 2 succeeds and creates verifiable SHA-256 receipts
        c, _, aod_ok = _http_call(
            self.base,
            f"/api/account/{self.acc}/aod/approve",
            {"decision": "APPROVE", "notes": "Independent approval"},
            headers=ap2h,
        )
        self.assertEqual(c, 200, aod_ok)
        self.assertEqual(aod_ok["aod"]["status"], "APPROVED_AOD_ISSUED")
        c, _, ho_ok = _http_call(
            self.base,
            f"/api/account/{self.acc}/handover/approve",
            {"panel_type": "EXTERNAL_DCA", "decision": "APPROVE", "notes": "Independent release"},
            headers=ap2h,
        )
        self.assertEqual(c, 200, ho_ok)
        self.assertEqual(ho_ok["handover"]["status"], "APPROVED_HANDOVER_RELEASED")

        c, _, ver = _http_call(self.base, "/api/audit/verify")
        self.assertTrue(ver["valid"])
        self.assertEqual(ver["head_hash"], ho_ok["receipt"]["record_hash"])


class StatutoryOverrideLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "override.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        _, _, ag = _login(self.base, "agent.thabo", "agent123")
        self.ah = {"Authorization": f"Bearer {ag['token']}"}

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_override_blocked_on_all_five_statutory_hard_stops(self):
        base_acc = _pick_clean_account(self.pf)
        cases = [
            ("debt_review", {"flags": {"debt_review": True}}),
            ("deceased", {"flags": {"deceased": True}}),
            ("sequestration", {"flags": {"sequestration": True}}),
            ("disputed", {"flags": {"disputed": True}}),
            ("prescribed_s126b", {"product": "PL", "secured": False, "dpd": 1200, "last_payment_days": 1200}),
        ]
        for label, patch in cases:
            acc_obj = self.pf.by_id[base_acc]
            orig_flags = dict(acc_obj["flags"])
            orig_state = {k: acc_obj[k] for k in ("product", "secured", "dpd", "last_payment_days")}
            try:
                if "flags" in patch:
                    acc_obj["flags"].update(patch["flags"])
                else:
                    acc_obj.update(patch)
                code, _, res = _http_call(
                    self.base,
                    f"/api/account/{base_acc}/outcome",
                    {"outcome": "OVERRIDE", "note": f"Attempt override on {label}"},
                    headers=self.ah,
                )
                self.assertEqual(code, 409, f"Expected 409 for {label}, got {code}: {res}")
                self.assertTrue(res["blocked"])
            finally:
                acc_obj["flags"] = orig_flags
                acc_obj.update(orig_state)

        rows = self.pf.audit.latest(10, event_type="OVERRIDE_BLOCKED", account_id=base_acc)
        self.assertEqual(len(rows), 5)
        self.assertTrue(self.pf.audit.verify()["valid"])

    def test_override_requires_note_and_actor_and_succeeds_when_lawful(self):
        clean = _pick_clean_account(self.pf)
        c, _, _ = _http_call(self.base, f"/api/account/{clean}/outcome", {"outcome": "OVERRIDE", "note": "   "}, headers=self.ah)
        self.assertEqual(c, 400)
        # Explicit empty actor in legacy mode -> 400
        c, _, _ = _http_call(self.base, f"/api/account/{clean}/outcome", {"outcome": "OVERRIDE", "note": "valid", "actor": ""})
        self.assertEqual(c, 400)
        # Valid override on clean account -> 200
        c, _, ok = _http_call(
            self.base,
            f"/api/account/{clean}/outcome",
            {"outcome": "OVERRIDE", "note": "Manager approved skip trace"},
            headers=self.ah,
        )
        self.assertEqual(c, 200, ok)


class IngestAndExportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ingest.db"
        self.pf, self.httpd, self.base = _start_server(self.db_path)
        _, _, ag = _login(self.base, "agent.thabo", "agent123")
        _, _, ap = _login(self.base, "supervisor.lerato", "approver123")
        self.ah = {"Authorization": f"Bearer {ag['token']}"}
        self.ap_h = {"Authorization": f"Bearer {ap['token']}"}

    def tearDown(self):
        _stop_server(self.pf, self.httpd)
        self._tmp.cleanup()

    def test_template_csv_download(self):
        code, hdrs, body = _http_call(self.base, "/api/portfolio/template.csv", headers=self.ah)
        self.assertEqual(code, 200)
        self.assertIn("text/csv", hdrs["Content-Type"])
        rows = list(csv.DictReader(io.StringIO(body)))
        self.assertEqual(len(rows), 10)
        self.assertEqual(list(rows[0].keys()), ingest.REQUIRED_COLUMNS)

    def test_csv_upload_rescores_masks_pii_and_resets(self):
        raw_rows = [
            [
                "CSV101", "Thabo SecretSurname 8501015800088 0825551234 secret@example.co.za",
                "PL", "85000", "2400", "95", "9600", "95", "1", "3", "0.45", "true",
                "19000", "25", "1", "true", "true", "true", "false", "false", "false", "false", "false", "true", "30",
            ],
            [
                "CSV102", "Naledi HiddenLastName",
                "CC", "22000", "950", "45", "1900", "45", "3", "0", "0.65", "true",
                "14000", "25", "0", "true", "true", "true", "true", "false", "false", "false", "false", "false", "",
            ],
        ]
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(ingest.REQUIRED_COLUMNS)
        w.writerows(raw_rows)
        csv_text = buf.getvalue()
        expected_hash = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()

        # Upload via JSON with mask_pii=True
        code, _, up = _http_call(
            self.base,
            "/api/portfolio/upload",
            {"csv_text": csv_text, "mask_pii": True, "filename": "pilot.csv"},
            headers=self.ah,
        )
        self.assertEqual(code, 200, up)
        self.assertEqual(up["portfolio"]["row_count"], 2)
        self.assertEqual(up["portfolio"]["sha256"], expected_hash)
        self.assertTrue(up["portfolio"]["mask_pii"])
        self.assertEqual(up["summary"]["kpis"]["accounts"], 2)

        # Verify PII stripped on queue/detail
        code, _, det = _http_call(self.base, "/api/account/CSV101", headers=self.ah)
        self.assertEqual(code, 200)
        masked_name = det["account"]["customer_name"]
        for leaked in ("SecretSurname", "8501015800088", "0825551234", "secret@example.co.za"):
            self.assertNotIn(leaked, masked_name)
        self.assertTrue(masked_name.startswith("T. [CUST-"))

        # Verify PORTFOLIO_UPLOADED logged in audit
        ev = self.pf.audit.latest(1, event_type="PORTFOLIO_UPLOADED")[0]
        self.assertEqual(ev["details"]["row_count"], 2)
        self.assertEqual(ev["details"]["file_sha256"], expected_hash)
        self.assertTrue(ev["details"]["mask_pii"])

        # Raw text/csv upload also supported
        code, _, up_raw = _http_call(
            self.base,
            "/api/portfolio/upload?mask_pii=true",
            headers={**self.ah, "Content-Type": "text/csv"},
            raw_body=csv_text.encode("utf-8"),
        )
        self.assertEqual(code, 200, up_raw)

        # Reset back to seeded synthetic book
        code, _, rst = _http_call(self.base, "/api/portfolio/reset", {}, headers=self.ah)
        self.assertEqual(code, 200, rst)
        self.assertEqual(rst["summary"]["kpis"]["accounts"], 120)
        self.assertEqual(rst["portfolio"]["source"], "synthetic")
        self.assertTrue(self.pf.audit.latest(1, event_type="PORTFOLIO_RESET"))

    def test_invalid_csv_returns_400_with_row_errors(self):
        bad_cols = "account_id,customer_name\nA1,Test\n"
        c, _, r = _http_call(self.base, "/api/portfolio/upload", {"csv_text": bad_cols}, headers=self.ah)
        self.assertEqual(c, 400)
        self.assertTrue(r["errors"])

        # Bad product, negative balance, missing s129_days_ago when s129_sent=true
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(ingest.REQUIRED_COLUMNS)
        w.writerow([
            "BAD1", "Test User", "UNKNOWN", "-100", "50", "10", "20", "10", "1", "0", "0.5", "true",
            "5000", "25", "0", "true", "true", "true", "false", "false", "false", "false", "false", "true", "",
        ])
        c, _, r = _http_call(self.base, "/api/portfolio/upload", {"csv_text": buf.getvalue()}, headers=self.ah)
        self.assertEqual(c, 400)
        joined = " ".join(r["errors"])
        self.assertIn("Row 1", joined)
        self.assertIn("s129_days_ago", joined)

    def test_aod_handover_and_audit_certificate_exports(self):
        acc = _pick_clean_account(self.pf, min_balance=20_000)
        self.pf.by_id[acc].update(s129_sent=True, s129_days_ago=35, broken_ptp=2)

        self.assertEqual(_http_call(self.base, f"/api/account/{acc}/aod/draft", {}, headers=self.ah)[0], 200)
        c, _, aod_res = _http_call(
            self.base,
            f"/api/account/{acc}/aod/approve",
            {"decision": "APPROVE", "notes": "Approved for export"},
            headers=self.ap_h,
        )
        self.assertEqual(c, 200, aod_res)

        self.assertEqual(
            _http_call(self.base, f"/api/account/{acc}/handover/draft", {"panel_type": "INSURER_PANEL_COLLECTOR"}, headers=self.ah)[0],
            200,
        )
        c, _, ho_res = _http_call(
            self.base,
            f"/api/account/{acc}/handover/approve",
            {"panel_type": "INSURER_PANEL_COLLECTOR", "decision": "APPROVE", "notes": "Release approved"},
            headers=self.ap_h,
        )
        self.assertEqual(c, 200, ho_res)

        # 1. AOD HTML export
        c, hdrs, aod_html = _http_call(self.base, f"/api/account/{acc}/aod/export", headers=self.ah)
        self.assertEqual(c, 200)
        self.assertIn("text/html", hdrs["Content-Type"])
        self.assertIn(f'AOD_{acc}.html', hdrs["Content-Disposition"])
        self.assertIn("in duplum", aod_html.lower())
        self.assertIn("s126B", aod_html)
        self.assertIn("agent.thabo", aod_html)
        self.assertIn("supervisor.lerato", aod_html)
        self.assertIn(aod_res["receipt"]["record_hash"], aod_html)
        self.assertIn("draft", aod_html.lower())
        _assert_no_banned_names(self, aod_html)

        # 2. Handover HTML export
        c, hdrs, ho_html = _http_call(self.base, f"/api/account/{acc}/handover/export?format=html", headers=self.ah)
        self.assertEqual(c, 200)
        self.assertIn("text/html", hdrs["Content-Type"])
        self.assertIn(f'HANDOVER_{acc}.html', hdrs["Content-Disposition"])
        self.assertIn("Credit Insurer Panel", ho_html)
        self.assertIn("POPIA", ho_html)
        self.assertIn("s129", ho_html)
        self.assertIn(ho_res["receipt"]["record_hash"], ho_html)
        _assert_no_banned_names(self, ho_html)

        # 3. Handover CSV export
        c, hdrs, ho_csv = _http_call(self.base, f"/api/account/{acc}/handover/export?format=csv", headers=self.ah)
        self.assertEqual(c, 200)
        self.assertIn("text/csv", hdrs["Content-Type"])
        self.assertIn(f'HANDOVER_{acc}.csv', hdrs["Content-Disposition"])
        csv_rows = list(csv.DictReader(io.StringIO(ho_csv)))
        self.assertEqual(len(csv_rows), 1)
        self.assertEqual(csv_rows[0]["panel_label"], "Credit Insurer Panel")
        self.assertEqual(csv_rows[0]["audit_record_hash"], ho_res["receipt"]["record_hash"])
        _assert_no_banned_names(self, ho_csv)

        # 4. Audit Integrity Certificate
        _, _, v = _http_call(self.base, "/api/audit/verify")
        c, hdrs, cert_html = _http_call(self.base, "/api/audit/certificate", headers=self.ah)
        self.assertEqual(c, 200)
        self.assertIn("text/html", hdrs["Content-Type"])
        self.assertIn("CollectIQ_Audit_Integrity_Certificate.html", hdrs["Content-Disposition"])
        self.assertIn(v["head_hash"], cert_html)
        self.assertIn(str(v["checked_records"]), cert_html)
        self.assertIn("VALID", cert_html)
        self.assertIn(self.pf.model_health["version"], cert_html)
        _assert_no_banned_names(self, cert_html)


if __name__ == "__main__":
    unittest.main()

