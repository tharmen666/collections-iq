"""Master orchestrator for the 2:30 CollectIQ v1.4.2 executive demo & training video.

    python scripts/generate_demo_video.py --renderer 2d --captures-dir path/to/captures
    python scripts/generate_demo_video.py --renderer 2d   (standalone 3D Midnight Obsidian Pillow render)
    python scripts/generate_demo_video.py --seconds 1 --renderer 2d --no-voice --size 320x180 --out t.mp4

Pipeline
  1. Load live platform telemetry (portfolio, Desk 1 Retail NCA, Desk 2 Trade Credit, G.E.A.R.
     Governance, 7-ISO IMS, SOX 302/404/802, 8-Connector Hub, SHA-256 chain & Merkle root).
  2. Narration: synthesize each line via Windows SAPI COM (win32com) when available (no shell
     script execution required), auto-pacing to each slot and mixing into 22.05 kHz mono WAV.
  3. Lip-sync: write per-frame viseme & loudness envelopes to <build-dir>/visemes.json.
  4. Render: 1920x1080 30 fps 3D Midnight Obsidian visuals across 7 executive beats — either
     compositing crisp live browser captures (--captures-dir) with smooth Ken Burns motion,
     neon accent bezels, and executive intro/outro cards, or rendering standalone Pillow scenes.
  5. Encode H.264 + AAC with `-movflags +faststart` and bitrate cap so output stays <= 30 MB.
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import time
import wave
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

W, H, FPS, SECONDS = 1920, 1080, 30, 150
OUT = ROOT / "docs" / "collectiq_demo_training.mp4"

# 3D Midnight Obsidian palette (matches web/index.html v1.4.2)
BG = (7, 12, 24)
BG2 = (11, 18, 36)
SIDEBAR = (15, 23, 42)
PANEL = (19, 29, 53)
PANEL2 = (23, 36, 66)
INK = (248, 250, 252)
MUTED = (203, 213, 225)
DIM = (148, 163, 184)
LINE = (46, 62, 92)
DARK = (9, 14, 28)
EMERALD = (16, 185, 129)
CYAN = (6, 182, 212)
SKY = (56, 189, 248)
COBALT = (37, 99, 235)
VIOLET = (124, 58, 237)
FUCHSIA = (192, 38, 211)
AMBER = (245, 158, 11)
GOLD = (251, 191, 36)
CRIMSON = (239, 68, 68)
WHITE = (255, 255, 255)
TRACK = (12, 20, 38)

# 7 Executive Beats (exact 2:30 / 150s cadence)
CHAPTERS = [
    (0, "Sovereign offline-first overview"),
    (18, "Desk 1 · Retail NCA & anti-roll"),
    (42, "Desk 2 · Trade Credit & UW SOP"),
    (72, "G.E.A.R. · 7-ISO IMS & SOX 302/404/802"),
    (106, "Targets, commission & coaching"),
    (125, "Universal 8-Connector Hub & plugin"),
    (140, "SHA-256 & Merkle anchor close"),
]

CHAPTER_ACCENTS = [
    (EMERALD, CYAN),     # 1 Overview
    (COBALT, SKY),       # 2 Desk 1 Retail NCA
    (VIOLET, FUCHSIA),   # 3 Desk 2 Trade Credit
    (AMBER, GOLD),       # 4 G.E.A.R. Governance
    (EMERALD, SKY),      # 5 Targets & Coaching
    (CYAN, COBALT),      # 6 8-Connector Hub
    (EMERALD, GOLD),     # 7 SHA-256 & Merkle close
]

# Narration (start_s, latest_end_s, text) — strictly white-label (zero real company/vendor names)
NARRATION = [
    (0.4, 9.0, "Welcome to CollectIQ. A sovereign, offline-first intelligence platform for collections and trade credit, backed by live SHA-256 verification and deterministic rules."),
    (9.3, 17.6, "Across fifteen hundred delinquent accounts, expected net recovery climbs over thirty-three percent versus static bucket rules, with every metric above the fold."),
    (18.2, 29.8, "Desk One serves Retail and Consumer portfolios. Statutory hard stops execute before scoring: NCA section 86 debt review, section 126B prescription, and CFDC legal representative blocks."),
    (30.2, 41.6, "Every Predictive, Progressive, or Preview dialer attempt passes a Pre-Dial Statutory Scrub, while Pre-90-Day Anti-Roll Tracing enriches low-contactability accounts before default roll."),
    (42.2, 52.8, "Desk Two separates commercial Trade Credit buyers from consumer noise, pairing a human-led Underwriting SOP with automatic escalation above five hundred thousand rand."),
    (53.2, 62.5, "Pre-claim mitigation tracks letter-of-demand cadences alongside an Import and Export FX Claims Recon calculator covering currency rates, freight, customs duties, and insured cover."),
    (62.9, 71.6, "Salvages route automatically to the Attorney or B-BBEE External DCA Liaison Desk, updating reserves and firing signed credit limit reinstatement webhooks."),
    (72.2, 81.8, "Next, the G.E.A.R. Executable Governance Command Centre unifies seventeen live regulatory and assurance frameworks on a single cryptographic dashboard."),
    (82.2, 91.8, "All seven ISO management standards — 42001, 27001, 27701, 9001, 31000, 22301, and 37301 — run live with one-click offline continuity drills."),
    (92.2, 100.0, "The SOX 302, 404, and 802 workbench enforces Segregation of Duties, before-and-after rand diffs, and sealed accounting period locks."),
    (100.3, 105.7, "Track POPIA section 71 overrides, toggle the AI Kill Switch, and export one-click dossiers."),
    (106.2, 115.8, "Daily, weekly, and monthly targets combine occupancy and promise-to-pay attainment with compliance-gated commission accelerators that block payout on breaches."),
    (116.2, 124.6, "The Senior Agent Coaching Hub pairs quality scores with SHA-256-sealed daily accuracy sign-offs across both operating desks."),
    (125.2, 139.5, "The Universal 8-Connector Hub preserves verified SAP FI-CA and FSCM adapters plus six enterprise integrations with live dry-runs, alongside the embeddable SAP Fiori and CRM plugin sidebar."),
    (140.2, 149.4, "Every decision seals into a verified SHA-256 chain with seven-year external Merkle anchor receipts. CollectIQ: sovereign, lawful, explainable, and audited."),
]

# Capture timeline: (start_s, end_s, filename_or_tuple, zoom_from, zoom_to, pan_y_from, pan_y_to, badge_text)
CAPTURE_CLIPS = [
    (0.0, 10.5, "01_overview.png", 1.00, 1.035, 0.35, 0.48, "SOVEREIGN OFFLINE-FIRST · 4-COLUMN 3D KPIs"),
    (10.5, 18.0, "02_overview_bars.png", 1.01, 1.045, 0.45, 0.55, "AI NEXT BEST ACTION VS. BUCKET RULES"),
    (18.0, 25.0, "03_compliance.png", 1.00, 1.035, 0.42, 0.50, "DESK 1 · NCA s86 / s126B HARD STOPS"),
    (25.0, 30.2, "03b_guardrails.png", 1.00, 1.03, 0.48, 0.54, "CFDC LEGAL REP & CONDUCT GUARDRAILS"),
    (30.2, 36.5, "04_dialer_antiroll.png", 1.00, 1.035, 0.42, 0.50, "PRE-DIAL STATUTORY SCRUB & PACING"),
    (36.5, 42.0, "04b_antiroll_tbl.png", 1.01, 1.04, 0.45, 0.55, "PRE-90-DAY ANTI-ROLL TRACING (60–89 DPD)"),
    (42.0, 49.0, "05_tc_uw.png", 1.00, 1.035, 0.38, 0.50, "DESK 2 · UNDERWRITING SOP & R500k+ ESCALATION"),
    (49.0, 53.2, "05b_tc_uw_sop.png", 1.00, 1.035, 0.45, 0.55, "6-POINT HUMAN SOP & MAKER-CHECKER"),
    (53.2, 62.9, "06_tc_mit_fx.png", 1.00, 1.035, 0.46, 0.56, "IMPORT / EXPORT FX CLAIMS RECON"),
    (62.9, 72.0, "07_tc_liaison.png", 1.00, 1.035, 0.44, 0.54, "ATTORNEY VS. B-BBEE DCA LIAISON & WEBHOOKS"),
    (72.0, 77.5, "08_gov_crosswalk.png", 1.00, 1.03, 0.36, 0.46, "G.E.A.R. COMMAND · 100% MATURITY · KILL SWITCH"),
    (77.5, 82.2, "08b_gov_frameworks.png", 1.00, 1.04, 0.42, 0.56, "17-FRAMEWORK LIVE CROSSWALK"),
    (82.2, 92.2, "09_gov_iso.png", 1.00, 1.035, 0.42, 0.54, "7-STANDARD ISO IMS · ISO 22301 OFFLINE DRILL"),
    (92.2, 100.3, "10_gov_sox.png", 1.00, 1.035, 0.42, 0.54, "SOX 302 / 404 / 802 · SoD & SEALED PERIODS"),
    (100.3, 106.0, "11_gov_ai.png", 1.00, 1.035, 0.44, 0.56, "POPIA s71 OVERRIDES · FAIRNESS · 1-CLICK DOSSIER"),
    (106.0, 116.2, "12_retail_targets.png", 1.00, 1.035, 0.42, 0.52, "TARGETS · COMPLIANCE-GATED COMMISSION · COACHING"),
    (116.2, 125.0, "13_tc_targets.png", 1.00, 1.035, 0.42, 0.52, "TRADE CREDIT TARGETS & DAILY SIGN-OFF"),
    (125.0, 132.5, "14_connectors_hub.png", 1.00, 1.035, 0.42, 0.54, "UNIVERSAL 8-CONNECTOR ENTERPRISE HUB"),
    (132.5, 140.0, ("15_connectors_dryrun.png", "16_plugin_sidebar.png"), 1.00, 1.02, 0.50, 0.50, "LIVE SAP FI-CA DRY-RUN & /PLUGIN FIORI SIDEBAR"),
    (140.0, 150.0, "17_audit_verified.png", 1.00, 1.03, 0.36, 0.44, "SHA-256 HASH CHAIN & EXTERNAL MERKLE ANCHOR"),
]

# Legacy-compatible shots list for standalone 2D/Blender path
SHOTS = [
    (0, "wide", None),
    (18, "wide", None),
    (42, "wide", None),
    (72, "wide", None),
    (106, "wide", None),
    (125, "wide", None),
    (140, "wide", None),
]

# ------------------------------------------------------------------ fonts
_FONT_CACHE: dict = {}
_FONT_FILES = {
    "regular": ["C:/Windows/Fonts/segoeui.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"],
    "bold": ["C:/Windows/Fonts/segoeuib.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
    "semibold": ["C:/Windows/Fonts/seguisb.ttf", "C:/Windows/Fonts/segoeuib.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
    "mono": ["C:/Windows/Fonts/consola.ttf", "/System/Library/Fonts/Menlo.ttc",
             "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"],
}


def font(size: int, weight: str = "regular"):
    key = (size, weight)
    if key not in _FONT_CACHE:
        f = None
        for path in _FONT_FILES[weight]:
            if Path(path).exists():
                f = ImageFont.truetype(path, size)
                break
        _FONT_CACHE[key] = f or ImageFont.load_default(size)
    return _FONT_CACHE[key]


# ------------------------------------------------------------------ helpers
def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def ease(x):
    x = clamp(x)
    return 1 - (1 - x) ** 3


def prog(t, start, dur):
    return ease((t - start) / max(dur, 1e-4))


def mix(c1, c2, a):
    a = clamp(a)
    return tuple(int(c1[i] + (c2[i] - c1[i]) * a) for i in range(3))


def rmoney(v):
    if abs(v) >= 1e6:
        return f"R {v / 1e6:,.2f}m"
    return f"R {v:,.0f}".replace(",", " ")


def wrap(s, size, weight, width):
    f = font(size, weight)
    words, lines, cur = s.split(), [], ""
    for w_ in words:
        trial = (cur + " " + w_).strip()
        if f.getlength(trial) <= width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w_
    if cur:
        lines.append(cur)
    return lines


def pill(d, xy, label, fg, bg, size=20, weight="bold", pad_x=14, pad_y=6, outline=None, anchor_right=False):
    f = font(size, weight)
    w_ = f.getlength(label) + pad_x * 2
    h_ = size + pad_y * 2
    x, y = xy
    if anchor_right:
        x -= w_
    d.rounded_rectangle((x, y, x + w_, y + h_), radius=h_ // 2, fill=bg, outline=outline, width=2 if outline else 0)
    d.text((x + pad_x, y + h_ / 2), label, font=f, fill=fg, anchor="lm")
    return x + w_


def card3d(d, box, accent=EMERALD, fill=PANEL, radius=18):
    x0, y0, x1, y1 = box
    d.rounded_rectangle((x0, y0 + 6, x1, y1 + 8), radius=radius, fill=(2, 5, 12))
    d.rounded_rectangle(box, radius=radius, fill=fill, outline=LINE, width=2)
    d.rounded_rectangle((x0 + 2, y0 + 2, x1 - 2, y0 + 8), radius=4, fill=accent)


def bar3d(d, box, frac, color, track=TRACK, radius=7):
    x0, y0, x1, y1 = box
    d.rounded_rectangle(box, radius=radius, fill=track, outline=(30, 44, 70), width=1)
    if frac > 0.005:
        d.rounded_rectangle((x0, y0, x0 + max(2 * radius, (x1 - x0) * clamp(frac)), y1), radius=radius, fill=color)


def chapter_idx(t):
    return max(i for i, (s, _) in enumerate(CHAPTERS) if t >= s)


# ------------------------------------------------------------------ data
def gather(captures_dir: Path | None = None):
    if captures_dir:
        meta_p = captures_dir / "live_meta.json"
        if meta_p.is_file():
            m = json.loads(meta_p.read_text(encoding="utf-8"))
            return {"meta": m, "s": None}

    import server
    from collectiq.connectors import hub as connector_hub

    print("Building the platform (model training, scoring, strategy)...", flush=True)
    pf = server.Platform(n_history=1200, n_portfolio=300)
    summ = server.summary(pf)
    ctx = pf.governance_runtime_ctx()
    dossier = pf.governance.build_dossier_data(pf.iso, pf.sox, ctx, connector_count=len(connector_hub.ADAPTER_ORDER))
    ver = pf.audit.verify()
    k = summ["kpis"]
    meta = {
        "accounts": k["accounts"],
        "arrears": k["arrears"],
        "expected_net": k["expected_net"],
        "uplift_net": k["uplift_net"],
        "uplift_pct": k["uplift_pct"],
        "specialist": k["specialist"],
        "maturity_pct": dossier["gear_maturity_score_pct"],
        "iso_pct": dossier["iso_ims_summary"]["consolidated_ims_readiness_pct"],
        "soa_verified": dossier["iso_ims_summary"]["soa_verified"],
        "soa_total": dossier["iso_ims_summary"]["soa_total"],
        "sox_passed": dossier["sox_summary"]["controls_passed"],
        "sox_total": dossier["sox_summary"]["controls_total"],
        "frameworks_count": dossier["frameworks_count"],
        "head_hash": ver["head_hash"],
        "checked_records": ver["checked_records"],
        "merkle_root": dossier["anchor_receipt"]["merkle_root"],
    }
    return {"meta": meta, "s": summ}


# ------------------------------------------------------------------ studio backdrop & chrome
_CACHE: dict = {}


def studio_backdrop():
    if "backdrop" not in _CACHE:
        # Fast vertical gradient obsidian backdrop with subtle corner radial glows
        small = Image.new("RGB", (160, 90), BG)
        px = small.load()
        for y in range(90):
            fy = y / 89.0
            for x in range(160):
                fx = x / 159.0
                r = 7 + 4 * fy
                g = 12 + 5 * fy
                b = 24 + 10 * fy
                # top-left cobalt glow
                d1 = ((fx - 0.14) ** 2 + (fy + 0.05) ** 2)
                g1 = math.exp(-d1 * 7.5)
                r += 24 * g1; g += 70 * g1; b += 170 * g1
                # top-right violet glow
                d2 = ((fx - 0.88) ** 2 + (fy - 0.02) ** 2)
                g2 = math.exp(-d2 * 8.0)
                r += 95 * g2; g += 40 * g2; b += 170 * g2
                # bottom-center cyan glow
                d3 = ((fx - 0.50) ** 2 + (fy - 1.05) ** 2)
                g3 = math.exp(-d3 * 7.0)
                r += 8 * g3; g += 90 * g3; b += 120 * g3
                px[x, y] = (int(min(255, r)), int(min(255, g)), int(min(255, b)))
        _CACHE["backdrop"] = small.resize((W, H), Image.BICUBIC)
    return _CACHE["backdrop"].copy()


def _caption_card(seg_idx, txt):
    key = ("cap", seg_idx)
    if key not in _CACHE:
        f = font(28, "semibold")
        lines = wrap(txt, 28, "semibold", 1560)
        cw = int(max(f.getlength(ln) for ln in lines) + 72)
        ch = 24 + 38 * len(lines)
        over = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        d = ImageDraw.Draw(over)
        d.rounded_rectangle((0, 0, cw - 1, ch - 1), radius=16, fill=(7, 12, 24, 232), outline=(56, 189, 248, 165), width=2)
        for i, ln in enumerate(lines):
            d.text((cw / 2, 12 + 19 + i * 38), ln, font=f, fill=(248, 250, 252, 255), anchor="mm")
        _CACHE[key] = over
    return _CACHE[key]


def overlay_chrome(img, t, badge_text=None):
    d = ImageDraw.Draw(img)
    ci = chapter_idx(t)
    acc1, acc2 = CHAPTER_ACCENTS[ci]

    # Top bar (56 px)
    d.rectangle((0, 0, W, 56), fill=DARK)
    d.line((0, 56, W, 56), fill=acc1, width=2)
    d.text((34, 28), "CollectIQ", font=font(28, "bold"), fill=WHITE, anchor="lm")
    pill(d, (176, 14), "v1.4.2", (110, 231, 183), (12, 62, 52), size=14, pad_x=10, pad_y=4, outline=(52, 211, 153))
    d.text((266, 29), "Sovereign Collections, Trade Credit & G.E.A.R. Governance", font=font(17, "regular"), fill=DIM, anchor="lm")
    if badge_text:
        pill(d, (W - 34, 13), badge_text, WHITE, mix(DARK, acc1, 0.55), size=14, pad_x=14, pad_y=5, outline=acc2, anchor_right=True)
    else:
        d.text((W - 34, 28), f"{ci + 1}/{len(CHAPTERS)}  ·  {CHAPTERS[ci][1]}", font=font(19, "semibold"), fill=MUTED, anchor="rm")

    # Bottom chapter timeline (42 px)
    y_top = H - 42
    d.rectangle((0, y_top, W, H), fill=DARK)
    d.line((0, y_top, W, y_top), fill=LINE, width=1)
    cy = y_top + 21
    bar_x0, bar_w = 34, W - 210
    for i, (s, _) in enumerate(CHAPTERS):
        e = CHAPTERS[i + 1][0] if i + 1 < len(CHAPTERS) else SECONDS
        x0 = bar_x0 + bar_w * s / SECONDS + 3
        x1 = bar_x0 + bar_w * e / SECONDS - 3
        d.rounded_rectangle((x0, cy - 5, x1, cy + 5), radius=5, fill=(24, 34, 58))
        c1, c2 = CHAPTER_ACCENTS[i]
        fill_to = x0 + (x1 - x0) * clamp((t - s) / max(e - s, 1e-4))
        if fill_to > x0 + 2:
            d.rounded_rectangle((x0, cy - 5, fill_to, cy + 5), radius=5, fill=c2 if t >= e else c1)
    d.text((W - 34, cy), f"{int(t // 60)}:{int(t % 60):02d} / 2:30", font=font(18, "semibold"), fill=MUTED, anchor="rm")

    # Lower-third narration caption
    for idx, (s, e, txt) in enumerate(NARRATION):
        if s <= t < e:
            a = clamp((t - s) / 0.30) * clamp((e - t) / 0.30)
            if a > 0.02:
                card_rgba = _caption_card(idx, txt)
                if a < 0.99:
                    alpha = card_rgba.getchannel("A").point(lambda v: int(v * a))
                    card_rgba = card_rgba.copy()
                    card_rgba.putalpha(alpha)
                cx = (W - card_rgba.width) // 2
                py = y_top - card_rgba.height - 16
                img.paste(card_rgba, (cx, py), card_rgba)
            break
    return img


# ------------------------------------------------------------------ capture compositor
FRAME_BOX = (72, 68, W - 72, H - 54)  # 1776 x 958 (~16:8.6) crisp full-screen stage


def _load_capture(captures_dir: Path, name: str):
    key = ("img", str(captures_dir), name)
    if key not in _CACHE:
        # Keep only the most recent 4 captures in RAM to stay lightweight
        img_keys = [k for k in _CACHE if isinstance(k, tuple) and k[0] == "img"]
        while len(img_keys) >= 4:
            old = img_keys.pop(0)
            _CACHE.pop(old, None)
        p = captures_dir / name
        with Image.open(p) as raw:
            _CACHE[key] = raw.convert("RGB")
    return _CACHE[key]


def _render_clip(captures_dir: Path, clip, t):
    s0, s1, spec, z0, z1, py0, py1, _ = clip
    u = clamp((t - s0) / max(s1 - s0, 1e-4))
    # Smooth ease in-out for Ken Burns
    ue = u * u * (3 - 2 * u)
    fx0, fy0, fx1, fy1 = FRAME_BOX
    fw, fh = fx1 - fx0, fy1 - fy0

    if isinstance(spec, tuple):
        # Side-by-side: live dry-run on left + /plugin Fiori sidebar on right
        left = _load_capture(captures_dir, spec[0])
        right = _load_capture(captures_dir, spec[1])
        stage = studio_backdrop().crop(FRAME_BOX)
        gap = 22
        rw = int(fh * right.width / right.height)
        lw = fw - rw - gap
        # Aspect-preserving crop of left capture (focusing right of sidebar so JSON output stays un-squashed)
        l_target_ch = left.height
        l_target_cw = min(left.width, int(l_target_ch * lw / fh))
        l_x0 = min(int(268 * left.width / 1280), max(0, left.width - l_target_cw))
        l_res = left.resize((lw, fh), Image.BILINEAR, box=(l_x0, 0, l_x0 + l_target_cw, l_target_ch))
        r_res = right.resize((rw, fh), Image.BILINEAR)
        stage.paste(l_res, (0, 0))
        stage.paste(r_res, (lw + gap, 0))
        sd = ImageDraw.Draw(stage)
        sd.rectangle((0, 0, lw - 1, fh - 1), outline=SKY, width=3)
        sd.rectangle((lw + gap, 0, fw - 1, fh - 1), outline=EMERALD, width=3)
        return stage

    src = _load_capture(captures_dir, spec)
    sw, sh = src.size
    z = z0 + (z1 - z0) * ue
    cw = sw / z
    ch = cw * fh / fw
    if ch > sh:
        ch = sh / z
        cw = ch * fw / fh
    cx = sw * 0.5
    cy = sh * (py0 + (py1 - py0) * ue)
    bx0 = clamp(cx - cw / 2, 0, sw - cw)
    by0 = clamp(cy - ch / 2, 0, sh - ch)
    return src.resize((fw, fh), Image.BILINEAR, box=(bx0, by0, bx0 + cw, by0 + ch))


def _make_intro_card(meta):
    key = "intro_card"
    if key not in _CACHE:
        base = studio_backdrop()
        d = ImageDraw.Draw(base)
        lbl = "COLLECTIQ v1.4.2  ·  EXECUTIVE DEMO"
        pw = int(font(18, "bold").getlength(lbl)) + 44
        pill(d, (W // 2 - pw // 2, 290), lbl, (110, 231, 183),
             (10, 56, 48), size=18, pad_x=22, pad_y=8, outline=EMERALD)
        d.text((W // 2, 415), "CollectIQ", font=font(118, "bold"), fill=INK, anchor="mm")
        d.text((W // 2, 515), "Sovereign Collections, Trade Credit & G.E.A.R. Governance",
               font=font(38, "semibold"), fill=(125, 211, 252), anchor="mm")
        sub = f"100% Offline-First  ·  {meta['frameworks_count']} Frameworks  ·  7-ISO IMS {meta['iso_pct']:.0f}%  ·  SOX 404 {meta['sox_passed']}/{meta['sox_total']}  ·  8 Connectors"
        d.text((W // 2, 590), sub, font=font(24, "regular"), fill=MUTED, anchor="mm")
        # 4 pill highlights
        pills = [("SHA-256 Verified", EMERALD), ("Offline Rules First", CYAN), ("Dual-Desk: NCA + B2B", FUCHSIA), ("SAP FI-CA / FSCM Ready", GOLD)]
        total_pw = sum(int(font(17, "bold").getlength(p)) + 36 for p, _ in pills) + 18 * 3
        px = (W - total_pw) // 2
        for ptxt, pcol in pills:
            px = int(pill(d, (px, 650), ptxt, WHITE, mix(DARK, pcol, 0.42), size=17, pad_x=18, pad_y=7, outline=pcol)) + 18
        _CACHE[key] = base
    return _CACHE[key]


def _make_outro_card(meta):
    key = "outro_card"
    if key not in _CACHE:
        base = studio_backdrop()
        d = ImageDraw.Draw(base)
        d.text((W // 2, 245), "CollectIQ", font=font(110, "bold"), fill=INK, anchor="mm")
        d.text((W // 2, 340), "Sovereign  ·  Lawful  ·  Explainable  ·  Cryptographically Audited",
               font=font(36, "semibold"), fill=(52, 211, 153), anchor="mm")
        tiles = [
            ("G.E.A.R. MATURITY", f"{meta['maturity_pct']:.1f}%", f"{meta['frameworks_count']} frameworks verified", EMERALD),
            ("7-ISO IMS", f"{meta['iso_pct']:.1f}%", f"{meta['soa_verified']}/{meta['soa_total']} SoA controls", SKY),
            ("SOX 302/404/802", f"{meta['sox_passed']} / {meta['sox_total']}", "0 open deficiencies", FUCHSIA),
            ("SHA-256 & MERKLE", f"{meta['checked_records']} recs", "7-year WORM anchor", GOLD),
        ]
        tw, th, gap = 360, 158, 28
        sx = (W - (4 * tw + 3 * gap)) // 2
        for i, (lbl, val, desc, acc) in enumerate(tiles):
            x0 = sx + i * (tw + gap)
            y0 = 420
            card3d(d, (x0, y0, x0 + tw, y0 + th), accent=acc)
            d.text((x0 + 24, y0 + 30), lbl, font=font(15, "bold"), fill=DIM)
            d.text((x0 + 24, y0 + 62), val, font=font(44, "bold"), fill=INK)
            d.text((x0 + 24, y0 + 120), desc, font=font(17, "regular"), fill=MUTED)
        hh = (meta.get("head_hash") or "")[:32]
        mr = (meta.get("merkle_root") or "")[:32]
        d.text((W // 2, 640), f"Head Hash: {hh}…    |    Merkle Root: {mr}…",
               font=font(21, "mono"), fill=(125, 211, 252), anchor="mm")
        d.text((W // 2, 702), "Strictly white-label · Synthetic prototype data · Ready for clean-core SAP & air-gapped deployment",
               font=font(20, "regular"), fill=DIM, anchor="mm")
        _CACHE[key] = base
    return _CACHE[key]


def _intro_overlay(img, t, meta):
    """Cached 0.0-3.2s executive title card blending smoothly into live UI."""
    if t >= 3.2:
        return img
    a = 1.0 - clamp((t - 2.3) / 0.9)
    if a <= 0.01:
        return img
    return Image.blend(img, _make_intro_card(meta), a)


def _outro_overlay(img, t, meta):
    """Cached 144.8-150.0s cryptographic proof close card."""
    if t < 144.8:
        return img
    a = ease((t - 144.8) / 0.9)
    return Image.blend(img, _make_outro_card(meta), a)


def render_capture_frame(t, D, captures_dir: Path):
    idx = 0
    for i, c in enumerate(CAPTURE_CLIPS):
        if t >= c[0]:
            idx = i
    clip = CAPTURE_CLIPS[idx]
    stage = _render_clip(captures_dir, clip, t)
    # 0.45s crossfade from previous clip
    if idx > 0 and t - clip[0] < 0.45:
        prev = CAPTURE_CLIPS[idx - 1]
        p_stage = _render_clip(captures_dir, prev, prev[1] - 0.01)
        stage = Image.blend(p_stage, stage, clamp((t - clip[0]) / 0.45))

    img = studio_backdrop()
    fx0, fy0, fx1, fy1 = FRAME_BOX
    acc1, acc2 = CHAPTER_ACCENTS[chapter_idx(t)]
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((fx0 - 8, fy0 - 8, fx1 + 8, fy1 + 8), radius=14, fill=(3, 7, 16))
    img.paste(stage, (fx0, fy0))
    d.rounded_rectangle((fx0 - 2, fy0 - 2, fx1 + 2, fy1 + 2), radius=8, outline=acc1, width=3)

    img = _intro_overlay(img, t, D["meta"])
    img = _outro_overlay(img, t, D["meta"])
    return overlay_chrome(img, t, badge_text=f"{chapter_idx(t) + 1}/{len(CHAPTERS)}  ·  {clip[7]}")


# ------------------------------------------------------------------ standalone 3D Midnight Obsidian Pillow fallback
def render_scene(t, D):
    """Fast standalone 3D Midnight Obsidian 2D scene (used by unit tests & when --captures-dir is omitted)."""
    img = studio_backdrop()
    d = ImageDraw.Draw(img)
    m = D["meta"]
    ci = chapter_idx(t)
    acc1, acc2 = CHAPTER_ACCENTS[ci]
    lt = t - CHAPTERS[ci][0]

    # Top title
    titles = [
        ("Sovereign Offline-First Overview", "SHA-256 Verified · Offline Rules · 4-Column 3D KPIs"),
        ("Desk 1 · Retail / Consumer (NCA)", "NCA s86 / s126B / CFDC Hard Stops · Pre-Dial Scrub · Pre-90d Anti-Roll"),
        ("Desk 2 · Trade Credit (B2B & Insurer)", "Human-Led Underwriting SOP · FX Claims Recon · Liaison Desks"),
        ("G.E.A.R. Executable Governance", "7-ISO IMS · SOX 302/404/802 · 17 Frameworks · AI Kill Switch"),
        ("Targets, Commission & Coaching Hub", "Daily/Weekly/Monthly Targets · Occupancy · Compliance-Gated Commission"),
        ("Universal 8-Connector Enterprise Hub", "SAP FI-CA / FSCM + 6 Adapters · Live Dry-Runs · /plugin Sidebar"),
        ("SHA-256 & External Merkle Anchor", "Tamper-Evident Hash Chain · 7-Year WORM Archival Receipts"),
    ]
    d.text((100, 120), titles[ci][0], font=font(54, "bold"), fill=INK)
    d.text((102, 188), titles[ci][1], font=font(26, "regular"), fill=MUTED)
    pill(d, (102, 238), "SHA-256 Verified", (110, 231, 183), (12, 62, 52), size=18, outline=EMERALD)
    pill(d, (330, 238), "Offline Rules", (103, 232, 249), (12, 52, 74), size=18, outline=CYAN)

    # 4-column 3D KPI strip
    kpis = [
        ("ACCOUNTS IN ARREARS", f"{m['accounts']:,}".replace(",", " "), f"{m['specialist']} specialist routed", COBALT),
        ("EXPECTED NET (30D)", rmoney(m["expected_net"]), f"Arrears {rmoney(m['arrears'])}", EMERALD),
        ("UPLIFT VS BUCKETS", f"+{rmoney(m['uplift_net'])}", f"+{m['uplift_pct']}% net", AMBER),
        ("G.E.A.R. MATURITY", f"{m['maturity_pct']:.1f}%", f"{m['frameworks_count']} frameworks · 7-ISO", FUCHSIA),
    ]
    p = prog(lt, 0.2, 1.0)
    for i, (lbl, val, sub, acc) in enumerate(kpis):
        x0 = 100 + i * 435
        card3d(d, (x0, 315, x0 + 405, 485), accent=acc)
        d.text((x0 + 26, 345), lbl, font=font(17, "bold"), fill=DIM)
        d.text((x0 + 26, 382), val, font=font(46, "bold"), fill=acc if i in (2, 3) else INK)
        d.text((x0 + 26, 444), sub, font=font(19, "regular"), fill=MUTED)

    # Lower 3D panel with animated multi-color bars
    card3d(d, (100, 525, W - 100, 915), accent=acc1)
    d.text((140, 560), f"Beat {ci + 1} · {CHAPTERS[ci][1]}", font=font(30, "bold"), fill=INK)
    rows = [
        ("Digital & Automated Nudges", 0.92, CYAN),
        ("Early Collections & Pre-90d Trace", 0.64, COBALT),
        ("7-Standard ISO IMS Readiness", m["iso_pct"] / 100.0, EMERALD),
        ("SOX 302 / 404 / 802 Controls Passed", m["sox_passed"] / max(1, m["sox_total"]), FUCHSIA),
        ("Universal 8-Connector Adapters Ready", 1.0, AMBER),
    ]
    for i, (lbl, frac, col) in enumerate(rows):
        yy = 630 + i * 52
        d.text((140, yy + 10), lbl, font=font(23, "semibold"), fill=MUTED, anchor="lm")
        bar3d(d, (660, yy, W - 260, yy + 22), frac * p, col, radius=10)
        d.text((W - 140, yy + 10), f"{frac * 100:.0f}%", font=font(23, "bold"), fill=INK, anchor="rm")
    return img


SCENES = [(s, CHAPTERS[i + 1][0] if i + 1 < len(CHAPTERS) else SECONDS, None) for i, (s, _) in enumerate(CHAPTERS)]


def render_frame(t, D, visemes=None, captures_dir: Path | None = None):
    if captures_dir:
        return render_capture_frame(t, D, captures_dir)
    img = render_scene(t, D)
    img = _outro_overlay(img, t, D["meta"])
    return overlay_chrome(img, t)


# ------------------------------------------------------------------ narration audio + visemes (Windows SAPI COM)
VISEMES = ["REST", "MBP", "AI", "E", "O", "FV", "ETC"]


def _letter_viseme(ch):
    ch = ch.lower()
    if ch in "ai":
        return "AI"
    if ch in "ey":
        return "E"
    if ch in "ouwq":
        return "O"
    if ch in "mbp":
        return "MBP"
    if ch in "fv":
        return "FV"
    if ch.isalpha():
        return "ETC"
    return "REST"


def synthesize_narration(build: Path, total_seconds: float, log):
    """Speak each narration line via Windows SAPI COM (win32com) without launching external shell scripts."""
    segs = [(s, e, txt) for s, e, txt in NARRATION if s < total_seconds]
    if sys.platform != "win32":
        log("Voice: Windows SAPI unavailable; video gets timed viseme animation without voice")
        return None, [(s, min(e - s, 0.075 * len(txt)), txt) for s, e, txt in segs], None
    try:
        import win32com.client  # type: ignore
    except ImportError:
        log("Voice: win32com not installed; continuing without a voice track")
        return None, [(s, min(e - s, 0.075 * len(txt)), txt) for s, e, txt in segs], None

    build.mkdir(parents=True, exist_ok=True)
    voice_name = "default"
    rate_hz = 22050
    try:
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        voices = speaker.GetVoices()
        chosen = None
        for i in range(voices.Count):
            v = voices.Item(i)
            desc = v.GetDescription()
            if "Zira" in desc:
                chosen = v
                break
        if chosen is None and voices.Count > 0:
            chosen = voices.Item(0)
        if chosen is not None:
            speaker.Voice = chosen
            voice_name = chosen.GetDescription()

        # SAFT22kHz16BitMono = 22
        seg_paths = []
        for i, (s, e, txt) in enumerate(segs):
            slot = max(0.5, e - s - 0.12)
            out_wav = build / f"seg_{i:02d}.wav"
            speak_rate = 1
            for _ in range(5):
                stream = win32com.client.Dispatch("SAPI.SpFileStream")
                fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
                fmt.Type = 22  # 22050 Hz, 16-bit, mono PCM
                stream.Format = fmt
                stream.Open(str(out_wav), 3, False)  # SSFMCreateForWrite = 3
                speaker.AudioOutputStream = stream
                speaker.Rate = speak_rate
                speaker.Speak(txt)
                stream.Close()
                with wave.open(str(out_wav), "rb") as w:
                    dur = w.getnframes() / w.getframerate()
                if dur <= slot or speak_rate >= 5:
                    break
                speak_rate += 1
            seg_paths.append(out_wav)
    except Exception as exc:
        log(f"Voice: SAPI synthesis failed ({exc}); continuing without a voice track")
        return None, [(s, min(e - s, 0.075 * len(txt)), txt) for s, e, txt in segs], None

    mixbuf = array("h", bytes(2 * int(total_seconds * rate_hz)))
    out_segs = []
    for (s, e, txt), wav_p in zip(segs, seg_paths):
        with wave.open(str(wav_p), "rb") as w:
            data = array("h", w.readframes(w.getnframes()))
        off = int(s * rate_hz)
        n = min(len(data), len(mixbuf) - off, int((e - s) * rate_hz))
        fade_n = min(330, n // 10)
        for k in range(fade_n):
            data[k] = int(data[k] * (k / max(1, fade_n)))
            data[n - 1 - k] = int(data[n - 1 - k] * (k / max(1, fade_n)))
        mixbuf[off:off + n] = data[:n]
        out_segs.append((s, n / rate_hz, txt))

    wav_path = build / "narration.wav"
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate_hz)
        w.writeframes(mixbuf.tobytes())
    log(f"Voice: {voice_name} via Windows SAPI COM; {len(out_segs)} lines, {sum(d for _, d, _ in out_segs):.1f}s spoken")
    return wav_path, out_segs, voice_name


def build_visemes(wav_path, segments, total_frames):
    env = [0.0] * total_frames
    if wav_path:
        with wave.open(str(wav_path), "rb") as w:
            rate = w.getframerate()
            data = array("h", w.readframes(w.getnframes()))
        hop = rate // FPS
        for f in range(total_frames):
            chunk = data[f * hop:(f + 1) * hop]
            if chunk:
                env[f] = math.sqrt(sum(x * x for x in chunk[::4]) / max(1, len(chunk[::4])))
        peak = sorted(env)[int(len(env) * 0.98)] or 1
        env = [clamp(e / peak) for e in env]
    out = []
    for f in range(total_frames):
        t = f / FPS
        seg = next(((s, d, txt) for s, d, txt in segments if s <= t < s + d), None)
        if not seg:
            out.append({"v": "REST", "o": 0.0})
            continue
        s, d, txt = seg
        idx = min(len(txt) - 1, int((t - s) / max(d, 1e-4) * len(txt)))
        v = _letter_viseme(txt[idx])
        o = env[f] if wav_path else (0.55 + 0.45 * math.sin((t - s) * 2 * math.pi * 4.2) if v != "REST" else 0.0)
        if o < 0.06:
            v = "REST"
        out.append({"v": v, "o": round(clamp(o), 3)})
    for i in range(1, total_frames - 1):
        out[i]["o"] = round((out[i - 1]["o"] + 2 * out[i]["o"] + out[i + 1]["o"]) / 4, 3)
    return out


# ------------------------------------------------------------------ tools
def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe, "ffmpeg on PATH"
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe(), "imageio-ffmpeg bundled binary (ffmpeg not on PATH)"
    except ImportError:
        return None, "not found"


def find_blender():
    exe = shutil.which("blender")
    if exe:
        return exe, "blender on PATH"
    import os
    cands = []
    if os.environ.get("BLENDER_PATH"):
        cands.append(Path(os.environ["BLENDER_PATH"]))
    for root in (Path("C:/Program Files/Blender Foundation"), Path("/Applications")):
        if root.exists():
            cands += sorted(root.glob("Blender*/blender.exe"), reverse=True) + sorted(root.glob("Blender*.app/Contents/MacOS/Blender"), reverse=True)
    for c in cands:
        if c.exists():
            return str(c), f"not on PATH; found at {c}"
    return None, "not found"


def probe_duration(path: Path, exe: str) -> float:
    out = subprocess.run([exe, "-i", str(path)], capture_output=True, text=True).stderr
    for line in out.splitlines():
        if "Duration:" in line:
            hh, mm, ss = line.split("Duration:")[1].split(",")[0].strip().split(":")
            return int(hh) * 3600 + int(mm) * 60 + float(ss)
    return 0.0


def probe_streams(path: Path, exe: str) -> str:
    out = subprocess.run([exe, "-i", str(path)], capture_output=True, text=True).stderr
    return "; ".join(ln.strip() for ln in out.splitlines() if "Stream #" in ln)


def check_faststart(path: Path) -> bool:
    """Return True if the MP4 moov atom appears before mdat (required for progressive/streaming playback)."""
    data = path.read_bytes()
    pos, n = 0, len(data)
    moov_pos = mdat_pos = None
    while pos + 8 <= n:
        size = int.from_bytes(data[pos:pos + 4], "big")
        atom = data[pos + 4:pos + 8]
        if size == 1 and pos + 16 <= n:
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
        elif size == 0:
            size = n - pos
        if size < 8:
            break
        if atom == b"moov" and moov_pos is None:
            moov_pos = pos
        elif atom == b"mdat" and mdat_pos is None:
            mdat_pos = pos
        pos += size
    return moov_pos is not None and mdat_pos is not None and moov_pos < mdat_pos


def _render_slides_mode(ffmpeg, D, captures_dir: Path | None, build: Path, total_seconds: float,
                        ow: int, oh: int, crf: int, maxrate: str, preset: str, wav: Path | None,
                        out: Path, log):
    """Low-RAM, razor-sharp 1920x1080 keyframe+crossfade renderer via ffmpeg concat demuxer."""
    slides_dir = build / "slides"
    if slides_dir.exists():
        for p in slides_dir.glob("*.png"):
            p.unlink()
    slides_dir.mkdir(parents=True, exist_ok=True)

    # Collect exact cut points: clips, narration starts/ends, intro/outro fades, and 1.0s clock ticks
    cuts = {0.0, round(total_seconds, 3)}
    for s0, s1, *_ in CAPTURE_CLIPS:
        if 0 < s0 < total_seconds:
            cuts.add(round(s0, 3))
            # 4 smooth crossfade steps across 0.36s after every clip cut
            for k in (1, 2, 3, 4):
                tk = round(s0 + k * 0.09, 3)
                if tk < total_seconds:
                    cuts.add(tk)
    for s, e, _ in NARRATION:
        if 0 < s < total_seconds:
            cuts.add(round(s + 0.05, 3))
        if 0 < e < total_seconds:
            cuts.add(round(e, 3))
    for k in range(5):
        for tk in (2.3 + k * 0.22, 144.8 + k * 0.22):
            if 0 < tk < total_seconds:
                cuts.add(round(tk, 3))
    for sec in range(1, int(total_seconds)):
        cuts.add(float(sec))

    times = sorted(cuts)
    # Merge intervals shorter than 0.06s to avoid tiny duplicate frames
    filtered = [times[0]]
    for t in times[1:]:
        if t - filtered[-1] >= 0.06 or t == times[-1]:
            filtered.append(t)
    times = filtered

    log(f"Slides mode: rendering {len(times) - 1} crisp {ow}x{oh} LANCZOS frames (with 0.36s crossfades + 1s clock ticks)")
    t0 = time.time()
    manifest_lines = []
    # Cache raw frame at clip-change boundaries for ultra-fast crossfade & 1s clock redraws
    last_base_key = None
    last_base_img = None
    last_badge = None

    def static_clip_frame(t_val):
        idx = 0
        for i, c in enumerate(CAPTURE_CLIPS):
            if t_val >= c[0]:
                idx = i
        clip = CAPTURE_CLIPS[idx]
        s0, s1, spec, z0, z1, py0, py1, badge = clip
        # Fixed razor-sharp LANCZOS framing (slight zoom to midpoint, no pixel shimmer)
        fx0, fy0, fx1, fy1 = FRAME_BOX
        fw, fh = fx1 - fx0, fy1 - fy0
        bkey = ("base", idx, captures_dir is not None)
        if bkey not in _CACHE:
            bkeys = [k for k in _CACHE if isinstance(k, tuple) and k[0] == "base"]
            while len(bkeys) >= 2:
                _CACHE.pop(bkeys.pop(0), None)
            if captures_dir:
                if isinstance(spec, tuple):
                    left = _load_capture(captures_dir, spec[0])
                    right = _load_capture(captures_dir, spec[1])
                    stage = studio_backdrop().crop(FRAME_BOX)
                    gap = 22
                    rw = int(fh * right.width / right.height)
                    lw = fw - rw - gap
                    l_ch = left.height
                    l_cw = min(left.width, int(l_ch * lw / fh))
                    l_x0 = min(int(268 * left.width / 1280), max(0, left.width - l_cw))
                    stage.paste(left.resize((lw, fh), Image.LANCZOS, box=(l_x0, 0, l_x0 + l_cw, l_ch)), (0, 0))
                    stage.paste(right.resize((rw, fh), Image.LANCZOS), (lw + gap, 0))
                    sd = ImageDraw.Draw(stage)
                    sd.rectangle((0, 0, lw - 1, fh - 1), outline=SKY, width=3)
                    sd.rectangle((lw + gap, 0, fw - 1, fh - 1), outline=EMERALD, width=3)
                else:
                    src = _load_capture(captures_dir, spec)
                    sw, sh = src.size
                    # Fit cleanly keeping full crisp UI width and top visibility (aspect-preserving)
                    cw = sw
                    ch = min(sh, cw * fh / fw)
                    cy = sh * ((py0 + py1) * 0.5)
                    by0 = clamp(cy - ch / 2, 0, sh - ch)
                    stage = src.resize((fw, fh), Image.LANCZOS, box=(0, by0, cw, by0 + ch))
                canvas = studio_backdrop()
                acc1, _ = CHAPTER_ACCENTS[chapter_idx(s0)]
                cd = ImageDraw.Draw(canvas)
                cd.rounded_rectangle((fx0 - 8, fy0 - 8, fx1 + 8, fy1 + 8), radius=14, fill=(3, 7, 16))
                canvas.paste(stage, (fx0, fy0))
                cd.rounded_rectangle((fx0 - 2, fy0 - 2, fx1 + 2, fy1 + 2), radius=8, outline=acc1, width=3)
                _CACHE[bkey] = (canvas, f"{chapter_idx(s0) + 1}/{len(CHAPTERS)}  ·  {badge}")
            else:
                _CACHE[bkey] = (render_scene(s0 + 1.2, D), None)
        return idx, _CACHE[bkey]

    # Force full-opacity caption during static slides (smooth fades happen on clip/caption boundaries)
    for i in range(len(times) - 1):
        ts, te = times[i], times[i + 1]
        dur = te - ts
        idx, (base_img, badge) = static_clip_frame(ts)
        s0 = CAPTURE_CLIPS[idx][0]
        if idx > 0 and ts - s0 < 0.36:
            _, (prev_img, _) = static_clip_frame(s0 - 0.01)
            frame = Image.blend(prev_img, base_img, clamp((ts - s0) / 0.36))
        else:
            frame = base_img.copy()
        frame = _intro_overlay(frame, ts, D["meta"])
        frame = _outro_overlay(frame, ts, D["meta"])
        # Pass mid-segment time slightly past caption start so caption renders at full crisp opacity
        frame = overlay_chrome(frame, ts + min(0.35, dur * 0.5), badge_text=badge)
        if (ow, oh) != (W, H):
            resized = frame.resize((ow, oh), Image.LANCZOS)
            frame.close()
            frame = resized
        fpath = slides_dir / f"s_{i:04d}.png"
        frame.save(fpath, compress_level=1)
        frame.close()
        manifest_lines.append(f"file '{fpath.name}'")
        manifest_lines.append(f"duration {dur:.4f}")
        if i % 60 == 0:
            print(f"  slide {i}/{len(times) - 1} ({ts:5.1f}s, {time.time() - t0:4.1f}s elapsed)", flush=True)
    # concat demuxer requires repeating the final file
    manifest_lines.append(f"file '{(slides_dir / f's_{len(times) - 2:04d}.png').name}'")
    manifest = slides_dir / "slides.txt"
    manifest.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    vid_tmp = build / "video_only.mp4" if wav else out
    enc_cmd = [
        ffmpeg, "-y", "-loglevel", "error", "-threads", "2",
        "-f", "concat", "-safe", "0", "-i", str(manifest),
        "-an", "-c:v", "libx264", "-preset", preset, "-tune", "stillimage",
        "-crf", str(crf), "-maxrate", maxrate, "-bufsize", "2800k",
        "-x264-params", "rc-lookahead=10:ref=2",
        "-r", str(FPS), "-vsync", "cfr", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", "-t", f"{total_seconds:.3f}", str(vid_tmp),
    ]
    print(f"Encoding H.264 stream ({ow}x{oh}, {FPS} fps, stillimage)...", flush=True)
    if subprocess.run(enc_cmd).returncode != 0:
        sys.exit("ffmpeg concat encode failed")

    if wav:
        mux_cmd = [
            ffmpeg, "-y", "-loglevel", "error",
            "-i", str(vid_tmp), "-i", str(wav),
            "-map", "0:v", "-map", "1:a",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", "-shortest",
            "-t", f"{total_seconds:.3f}", str(out),
        ]
        if subprocess.run(mux_cmd).returncode != 0:
            sys.exit("ffmpeg audio mux failed")


# ------------------------------------------------------------------ main
def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--seconds", type=float, default=SECONDS)
    ap.add_argument("--renderer", choices=["auto", "blender", "2d"], default="2d")
    ap.add_argument("--mode", choices=["auto", "slides", "pipe"], default="auto",
                    help="slides: low-RAM crisp LANCZOS keyframes+crossfades; pipe: frame-by-frame rawvideo")
    ap.add_argument("--no-voice", action="store_true", help="skip synthesized narration track")
    ap.add_argument("--size", default=f"{W}x{H}", help="output size, e.g. 1920x1080")
    ap.add_argument("--build-dir", default=str(ROOT / "docs" / "build"))
    ap.add_argument("--captures-dir", default=None, help="directory of live browser UI PNG captures + live_meta.json")
    ap.add_argument("--crf", type=int, default=22, help="x264 CRF quality (lower = sharper, larger)")
    ap.add_argument("--maxrate", default="1400k", help="x264 max bitrate to enforce <= 30 MB cap")
    ap.add_argument("--preset", default="veryfast", help="x264 preset (veryfast keeps RAM low and speed high)")
    ap.add_argument("--render-fps", type=int, default=FPS, help="capture render frame rate (output stays 30 fps)")
    ap.add_argument("--reuse-audio", action="store_true", help="reuse existing <build-dir>/narration.wav when present")
    args = ap.parse_args(argv)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    build = Path(args.build_dir)
    build.mkdir(parents=True, exist_ok=True)
    captures_dir = Path(args.captures_dir) if args.captures_dir else None
    report = []
    log = lambda msg: (print(msg, flush=True), report.append(msg))  # noqa: E731

    ffmpeg, ff_note = find_ffmpeg()
    blender, bl_note = find_blender()
    log(f"Tools: ffmpeg {ff_note}; blender {bl_note}")
    if not ffmpeg:
        sys.exit("No video encoder: install ffmpeg or imageio-ffmpeg.")

    D = gather(captures_dir)
    total_frames = int(round(args.seconds * FPS))
    existing_wav = build / "narration.wav"
    if args.no_voice:
        wav, segs, voice = None, [(s, min(e - s, 0.075 * len(x)), x) for s, e, x in NARRATION if s < args.seconds], None
    elif args.reuse_audio and existing_wav.is_file() and existing_wav.stat().st_size > 1024:
        wav = existing_wav
        segs = [(s, min(e - s, 0.075 * len(x)), x) for s, e, x in NARRATION if s < args.seconds]
        voice = "reused"
        log(f"Voice: reused {existing_wav} ({existing_wav.stat().st_size / 1e6:.2f} MB)")
    else:
        wav, segs, voice = synthesize_narration(build, args.seconds, log)
    visemes = build_visemes(wav, segs, total_frames)
    (build / "visemes.json").write_text(json.dumps({"fps": FPS, "frames": visemes}), encoding="utf-8")
    ow, oh = (int(x) for x in args.size.lower().split("x"))
    rfps = max(1, min(FPS, int(args.render_fps)))
    rframes = int(round(args.seconds * rfps))

    start = time.time()
    use_slides = (args.mode == "slides") or (args.mode == "auto" and captures_dir is not None and args.seconds >= 10)
    if use_slides:
        _render_slides_mode(ffmpeg, D, captures_dir, build, args.seconds, ow, oh,
                            args.crf, args.maxrate, args.preset, wav, out, log)
    else:
        # Two-stage encode: (1) video-only rawvideo pipe (avoids dual-input rawvideo mux buffering/OOM),
        # (2) fast stream-copy mux with AAC narration and +faststart moov atom at front of file.
        vid_tmp = build / "video_only.mp4" if wav else out
        enc_cmd = [
            ffmpeg, "-y", "-loglevel", "error", "-threads", "2",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{ow}x{oh}", "-r", str(rfps),
            "-i", "-", "-an",
            "-c:v", "libx264", "-preset", args.preset, "-tune", "stillimage",
            "-crf", str(args.crf), "-maxrate", args.maxrate, "-bufsize", "2800k",
            "-x264-params", "rc-lookahead=10:ref=2",
            "-r", str(FPS), "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-t", f"{args.seconds:.3f}", str(vid_tmp),
        ]
        mode = "live UI capture compositor" if captures_dir else "standalone 3D Midnight Obsidian 2D renderer"
        log(f"Renderer: {mode} ({ow}x{oh}, render {rfps} fps -> {FPS} fps, {rframes} rendered frames)")

        proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE)
        for i in range(rframes):
            t = i / rfps
            img = render_frame(t, D, visemes, captures_dir=captures_dir)
            out_img = img if (ow, oh) == (W, H) else img.resize((ow, oh), Image.BILINEAR)
            proc.stdin.write(out_img.tobytes())
            if out_img is not img:
                out_img.close()
            img.close()
            if i % (rfps * 15) == 0:
                print(f"  {t:5.0f}s rendered ({time.time() - start:5.1f}s elapsed)", flush=True)
        proc.stdin.close()
        if proc.wait() != 0:
            sys.exit("ffmpeg video encode failed")

        if wav:
            mux_cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                "-i", str(vid_tmp), "-i", str(wav),
                "-map", "0:v", "-map", "1:a",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", "-shortest",
                "-t", f"{args.seconds:.3f}", str(out),
            ]
            if subprocess.run(mux_cmd).returncode != 0:
                sys.exit("ffmpeg audio mux failed")

    dur = probe_duration(out, ffmpeg)
    size_mb = out.stat().st_size / (1024 * 1024)
    fs_ok = check_faststart(out)
    log(f"Wrote {out} ({size_mb:.2f} MiB / {out.stat().st_size / 1e6:.2f} MB, {dur:.2f}s, faststart={fs_ok}) in {time.time() - start:.0f}s")
    log(f"Streams: {probe_streams(out, ffmpeg)}")
    (build / "render_report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
    return out, dur


if __name__ == "__main__":
    main()
