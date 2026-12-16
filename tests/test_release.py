"""Release checks: branding, footer, LLM-output guardrails, s129 training scenario, MP4 generator and serving."""
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import server  # noqa: E402
from collectiq import copilot, engine, training  # noqa: E402
from collectiq.llm import ClaudeProvider  # noqa: E402
from test_collectiq import NOW, POL, base_account  # noqa: E402

BANNED = [r"cgic", r"credit guarantee", r"nedbank", r"absa", r"standard bank", r"\bfnb\b", r"first national bank",
          r"capitec", r"investec", r"tymebank", r"african bank", r"discovery bank", r"old mutual", r"sanlam",
          r"coface", r"allianz", r"atradius", r"euler hermes", r"lombard", r"woolworths", r"edgars", r"truworths",
          r"mr price", r"\btfg\b", r"shoprite", r"pep stores", r"jet stores"]
SHOWCASE_FILES = ["web/index.html", "collectiq/training.py", "collectiq/handovers.py", "collectiq/data.py",
                  "collectiq/arrangements.py", "scripts/generate_demo_video.py", "scripts/blender_render_demo.py"]


class BrandingTests(unittest.TestCase):
    def test_no_company_names_in_ui_tour_training_video_or_fixtures(self):
        for rel in SHOWCASE_FILES + [str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("*.py") if p.name != "test_release.py"]:
            text = (ROOT / rel).read_text(encoding="utf-8").lower()
            for pat in BANNED:
                self.assertIsNone(re.search(pat, text), f"{pat!r} found in {rel}")

    def test_ui_has_no_vendor_names(self):
        html = (ROOT / "web/index.html").read_text(encoding="utf-8")
        visible = re.sub(r"<script.*?</script>", "", html, flags=re.S)
        for word in ("Claude", "Anthropic", "Microsoft", "Azure"):
            self.assertNotIn(word, visible)
        self.assertNotIn("'Claude'", html)

    def test_sidebar_footer_only_name_and_gear(self):
        html = (ROOT / "web/index.html").read_text(encoding="utf-8")
        foot = re.search(r'<div class="foot">(.*?)</div>', html, re.S).group(1)
        visible = re.sub(r"<[^>]+>", " ", foot).split()
        self.assertEqual(visible, ["Desigan", "Tharmen", "⚙"])

    def test_generic_panels(self):
        from collectiq import handovers
        self.assertEqual(sorted(handovers.PANELS), ["EXTERNAL_DCA", "INSURER_PANEL_COLLECTOR", "PANEL_ATTORNEY"])
        self.assertEqual({v["label"] for v in handovers.PANELS.values()},
                         {"Credit Insurer Panel", "External DCA Panel", "Panel Attorneys"})


class FakeMessages:
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(self.payload))])


def llm(payload):
    m = FakeMessages(payload)
    return ClaudeProvider(client=SimpleNamespace(messages=m, beta=SimpleNamespace(messages=m)), model="m", foundry=False)


class LLMGuardrailTests(unittest.TestCase):
    def setUp(self):
        self.a = base_account()
        self.d = engine.decide(self.a, 0.4, [], NOW, POL)

    def reply(self, text, intent="debt_review"):
        return {"intent": intent, "suggested_reply": text, "next_step": "x", "outcome_code": "NONE",
                "ptp_amount": None, "ptp_date": None}

    def test_llm_payment_ask_after_debt_review_disclosure_blocked(self):
        r = copilot.suggest(self.a, self.d, [], "I'm under debt review now",
                            llm(self.reply("Understood, but can you still pay R500 on Friday?")))
        self.assertIn("blocked", r["source"])
        self.assertTrue(any(v.startswith("NCA s86") for v in r["model_violations"]))
        self.assertNotIn("R500", r["suggested_reply"])

    def test_llm_pii_leak_blocked(self):
        r = copilot.suggest(self.a, self.d, [], "ok",
                            llm(self.reply("Thanks. I see your ID number 8501015800088 on file.", intent="other")))
        self.assertTrue(any(v.startswith("POPIA") for v in r.get("model_violations", [])))
        self.assertNotIn("8501015800088", r["suggested_reply"])

    def test_llm_message_outside_rules_falls_back(self):
        a = base_account(contacts_7d=0)
        d = engine.decide(a, 0.4, [], NOW, POL)
        m = copilot.message(a, d, llm({"message": "Pay now or we blacklist you. Reply STOP"}))
        if m["message"]:
            self.assertNotIn("blacklist", m["message"])


class TrainingRelease(unittest.TestCase):
    def test_five_required_scenarios(self):
        titles = [s["title"] for s in training.SCENARIOS]
        self.assertEqual(len(titles), 5)
        for kw in ("Payday", "s86", "s126B", "FSCA", "s129"):
            self.assertTrue(any(kw in t for t in titles), kw)

    def test_s129_scenario_blocks_attorney_release(self):
        r = training.score("s129-pre-attorney", "legal", "Your file is going to our panel attorneys today.")
        self.assertEqual(r["verdict"], "blocked")
        self.assertTrue(any("s129" in c["rule"] and c["status"] == "fail" for c in r["checks"]))


class VideoTests(unittest.TestCase):
    def test_generator_runs(self):
        import generate_demo_video as g
        with tempfile.TemporaryDirectory() as tmp:
            out, dur = g.main(["--seconds", "1", "--renderer", "2d", "--no-voice", "--size", "320x180",
                               "--out", str(Path(tmp) / "t.mp4"), "--build-dir", str(Path(tmp) / "build")])
            self.assertTrue(out.exists() and out.stat().st_size > 0)
            self.assertAlmostEqual(dur, 1.0, delta=0.15)
            vis = json.loads((Path(tmp) / "build" / "visemes.json").read_text())
            self.assertEqual(len(vis["frames"]), 30)

    def test_shipped_mp4_is_150_seconds(self):
        import generate_demo_video as g
        mp4 = ROOT / "docs" / "collectiq_demo_training.mp4"
        self.assertTrue(mp4.exists() and mp4.stat().st_size > 1_000_000)
        ff, _ = g.find_ffmpeg()
        self.assertAlmostEqual(g.probe_duration(mp4, ff), 150.0, delta=0.5)

    def test_mp4_served_with_range_support(self):
        server.Handler.pf = server.Platform(n_history=1200, n_portfolio=200)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}/docs/collectiq_demo_training.mp4"
        try:
            with urllib.request.urlopen(urllib.request.Request(base, method="GET")) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["Content-Type"], "video/mp4")
                size = int(r.headers["Content-Length"])
                r.read(64)
            req = urllib.request.Request(base, headers={"Range": "bytes=0-99"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(len(r.read()), 100)
                self.assertEqual(r.headers["Content-Range"], f"bytes 0-99/{size}")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
