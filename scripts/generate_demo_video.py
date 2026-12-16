"""Master orchestrator for the 2:30 CollectIQ demo & training video.

    python scripts/generate_demo_video.py                 -> docs/collectiq_demo_training.mp4
    python scripts/generate_demo_video.py --renderer 2d   (skip Blender)
    python scripts/generate_demo_video.py --seconds 5 --size 640x360 --out demo.mp4   (quick test)

Pipeline
  1. Build the platform and collect real figures (portfolio, model, compliance, training verdicts,
     an arrangement that escalates, an AOD approved at the HITL gate and its SHA-256 receipt).
  2. Narration: each line is spoken with the Windows speech engine (System.Speech) when available,
     placed on the 150-second timeline and mixed into one WAV.
  3. Lip-sync: per video frame, a viseme (from the narration text) and mouth openness (from the
     loudness of the voice track) are written to docs/build/visemes.json.
  4. Render: Blender headless (scripts/blender_render_demo.py: 3D studio, screen, presenter with
     shape-key lip-sync, multi-angle cameras) when Blender is found via shutil.which("blender") or
     a standard install folder; otherwise the 2D multi-angle renderer in this file (wide,
     over-the-shoulder perspective, close-up and presenter shots, with the same visemes).
  5. Encode 1920x1080, 30 fps, H.264 + AAC narration with ffmpeg (PATH or imageio-ffmpeg) and
     verify the duration.

Needs Pillow; ffmpeg via PATH or `pip install imageio-ffmpeg`. Blender and the speech engine are optional.
"""
from __future__ import annotations

import math
import os  # noqa: F401
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

W, H, FPS, SECONDS = 1920, 1080, 30, 150
OUT = ROOT / "docs" / "collectiq_demo_training.mp4"

# palette
BG = (245, 246, 244)
INK = (23, 32, 28)
MUTED = (93, 106, 100)
LINE = (226, 230, 227)
BRAND = (15, 92, 74)
BRAND2 = (29, 138, 111)
SOFT = (231, 242, 238)
DARK = (16, 35, 29)
AMBER = (183, 121, 31)
AMBER_SOFT = (253, 243, 225)
RED = (180, 52, 47)
RED_SOFT = (251, 233, 231)
GREY = (154, 165, 160)
WHITE = (255, 255, 255)
GOLD = (245, 184, 61)

CHAPTERS = [
    (0, "Portfolio overview, payday alignment & uplift"),
    (22, "Statutory compliance gates first"),
    (48, "Work queue, copilot & conduct alerts"),
    (75, "PTP follow-ups & HITL approval gates"),
    (102, "Champion vs challenger strategy lab"),
    (118, "Agent training scenarios"),
    (132, "Model health & SHA-256 audit chain"),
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
    return ease((t - start) / dur)


def mix(c1, c2, a):
    a = clamp(a)
    return tuple(int(c1[i] + (c2[i] - c1[i]) * a) for i in range(3))


def fade(col, a, bg=WHITE):
    return mix(bg, col, a)


def rmoney(v):
    if abs(v) >= 1e6:
        return f"R{v / 1e6:,.2f}m"
    return f"R{v:,.0f}".replace(",", " ")


def text(d, xy, s, size=32, weight="regular", fill=INK, anchor="la"):
    d.text(xy, s, font=font(size, weight), fill=fill, anchor=anchor)


def wrap(s, size, weight, width):
    f = font(size, weight)
    words, lines, cur = s.split(), [], ""
    for w_ in words:
        trial = (cur + " " + w_).strip()
        if f.getlength(trial) <= width:
            cur = trial
        else:
            lines.append(cur)
            cur = w_
    if cur:
        lines.append(cur)
    return lines


def para(d, xy, s, size, weight="regular", fill=INK, width=800, leading=1.35):
    x, y = xy
    for line in wrap(s, size, weight, width):
        d.text((x, y), line, font=font(size, weight), fill=fill)
        y += int(size * leading)
    return y


def card(d, box, fill=WHITE, outline=LINE, radius=18, width=2):
    d.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def pill(d, xy, label, fg, bg, size=24, weight="semibold", pad=14, anchor_right=False):
    f = font(size, weight)
    w_ = f.getlength(label) + pad * 2
    h_ = size + 14
    x, y = xy
    if anchor_right:
        x -= w_
    d.rounded_rectangle((x, y, x + w_, y + h_), radius=h_ // 2, fill=bg)
    d.text((x + pad, y + h_ / 2), label, font=f, fill=fg, anchor="lm")
    return x + w_


def bar(d, box, frac, color, track=(237, 240, 238), radius=8):
    x0, y0, x1, y1 = box
    d.rounded_rectangle(box, radius=radius, fill=track)
    if frac > 0.002:
        d.rounded_rectangle((x0, y0, x0 + max(2 * radius, (x1 - x0) * clamp(frac)), y1), radius=radius, fill=color)


def counter(v, p):
    return v * p


# ------------------------------------------------------------------ data
def gather():
    import server
    from collectiq import arrangements, handovers, training

    print("Building the platform (model training, scoring, strategy)...")
    pf = server.Platform()
    summ = server.summary(pf)
    # a real escalation: arrangement -> two missed instalments -> AOD -> supervisor approval
    acc = next(d for d in sorted(pf.decisions.values(), key=lambda d: -d["priority"])
               if not d["hard_stop"] and d["treatment"] in ("call", "arrangement"))
    a = pf.by_id[acc["account_id"]]
    arr = arrangements.create(a, acc, round(a["arrears"] / 3, 2), 3, "monthly", True, None, True, date.today())
    pf.arrangements[a["account_id"]] = arr
    pf.audit.append("PTP_CREATED", "agent.demo", {"amount": arr["amount"]}, account_id=a["account_id"])
    steps = []
    for _ in range(8):
        m = arrangements.next_milestone(arr)
        if not m or arr["state"] == "ESCALATE_REVIEW":
            break
        res = arrangements.run_next(arr, a, pf.scores[a["account_id"]], pf.model.predict,
                                    "missed" if m["type"] == "DUE_CHECK" else None)
        pf.audit.append("FOLLOWUP_EXECUTED", "followup-engine", {"milestone": m["type"], "state": res["state"]},
                        account_id=a["account_id"])
        steps.append((m["type"], m["due_at"], res["state"]))
    aod = handovers.draft_aod(a, arr, date.today())
    pf.audit.append("AOD_DRAFTED", "agent.demo", {"reference": aod["reference"]}, account_id=a["account_id"])
    handovers.decide(aod, a, "T. Mokoena (Credit Manager)", "APPROVE", "Affordability confirmed", date.today())
    receipt = pf.audit.append("AOD_HITL_DECISION", "T. Mokoena (Credit Manager)",
                              {"reference": aod["reference"], "decision": "APPROVE"}, account_id=a["account_id"])
    try:
        handovers.draft_handover(a, "PANEL_ATTORNEY", arr, date.today())
        attorney = "Released"
    except handovers.GateBlocked as e:
        attorney = next(c["detail"] for c in e.checks if c["status"] == "fail")
    train = []
    for sc in training.SCENARIOS:
        best = next(o for o in sc["options"] if training.score(sc["id"], o["action"], o["script"])["verdict"] == "best")
        bad = next(o for o in sc["options"] if training.score(sc["id"], o["action"], o["script"])["verdict"] == "blocked")
        bad_r = training.score(sc["id"], bad["action"], bad["script"])
        train.append({"title": sc["title"], "best": training.ACTIONS[best["action"]],
                      "blocked": training.ACTIONS[bad["action"]],
                      "rule": next(c["rule"] for c in bad_r["checks"] if c["status"] == "fail")})
    chain = pf.audit.latest(4)
    verify = pf.audit.verify()
    return {"s": summ, "acc": a, "arr": arr, "steps": steps, "aod": aod, "receipt": receipt, "attorney": attorney,
            "train": train, "chain": list(reversed(chain)), "verify": verify}


# ------------------------------------------------------------------ chrome
def chrome(d, t):
    ci = max(i for i, (s, _) in enumerate(CHAPTERS) if t >= s)
    d.rectangle((0, 0, W, 96), fill=DARK)
    text(d, (64, 48), "CollectIQ", 40, "bold", WHITE, "lm")
    text(d, (290, 50), "Collections & Recoveries Intelligence", 24, "regular", (143, 176, 164), "lm")
    text(d, (W - 64, 48), f"{ci + 1}/{len(CHAPTERS)}  ·  {CHAPTERS[ci][1]}", 26, "semibold", (207, 224, 217), "rm")
    # progress with chapter segments
    y = H - 34
    d.rectangle((0, H - 60, W, H), fill=DARK)
    for i, (s, _) in enumerate(CHAPTERS):
        e = CHAPTERS[i + 1][0] if i + 1 < len(CHAPTERS) else SECONDS
        x0 = 64 + (W - 300) * s / SECONDS + 3
        x1 = 64 + (W - 300) * e / SECONDS - 3
        d.rounded_rectangle((x0, y - 5, x1, y + 5), radius=5, fill=(40, 66, 57))
        fill_to = x0 + (x1 - x0) * clamp((t - s) / (e - s))
        if fill_to > x0 + 1:
            d.rounded_rectangle((x0, y - 5, fill_to, y + 5), radius=5, fill=BRAND2 if t < e else (79, 160, 132))
    text(d, (W - 64, y), f"{int(t // 60)}:{int(t % 60):02d} / 2:30", 24, "semibold", (207, 224, 217), "rm")
    return ci


def caption(d, t, lines):
    """lines: list of (start, text)."""
    cur = None
    for s, txt in lines:
        if t >= s:
            cur = (s, txt)
    if not cur:
        return
    a = prog(t, cur[0], 0.5)
    f = font(30, "regular")
    width = min(1500, f.getlength(cur[1]) + 80)
    x0 = (W - width) / 2
    y0 = H - 150
    d.rounded_rectangle((x0, y0, x0 + width, y0 + 64), radius=16, fill=mix(BG, DARK, a))
    d.text((W / 2, y0 + 32), cur[1], font=f, fill=mix(DARK, WHITE, a), anchor="mm")


def heading(d, t, start, title, sub=None):
    a = prog(t, start, 0.7)
    dy = int((1 - a) * 30)
    size = 58
    while size > 36 and font(size, "bold").getlength(title) > W - 240:
        size -= 2
    text(d, (120, 150 + dy + (58 - size) // 2), title, size, "bold", mix(BG, INK, a))
    if sub:
        text(d, (122, 228 + dy), sub, 30, "regular", mix(BG, MUTED, a))


# ------------------------------------------------------------------ scenes
def scene_problem(d, t, D):
    s = D["s"]["kpis"]
    heading(d, t, 0.2, "Bucket rules leave money and goodwill on the table",
            "Everyone 1–30 days gets an SMS; 31–60 a call; 90+ goes to legal.")
    items = [("Accounts in arrears", f"{int(counter(s['accounts'], prog(t, 1.5, 2.5))):,}".replace(",", " ")),
             ("Arrears outstanding", rmoney(counter(s["arrears"], prog(t, 1.8, 2.5)))),
             ("Expected net collections", rmoney(counter(s["expected_net"], prog(t, 2.1, 2.5)))),
             ("Uplift vs bucket rules", "+" + rmoney(counter(s["uplift_net"], prog(t, 2.4, 2.5))))]
    for i, (label, val) in enumerate(items):
        a = prog(t, 1.2 + i * 0.3, 0.8)
        x = 120 + i * 430
        y = 330 + int((1 - a) * 40)
        card(d, (x, y, x + 400, y + 190), fill=fade(WHITE, a, BG), outline=fade(LINE, a, BG))
        text(d, (x + 30, y + 34), label, 26, "regular", fade(MUTED, a, BG))
        text(d, (x + 30, y + 84), val, 56, "bold", fade(BRAND if i == 3 else INK, a, BG))
    pains = ["Agent time spent on customers who would have paid anyway",
             "Customers who could be helped sent straight to litigation",
             "Conduct rules (NCA, POPIA) live in manuals, not in the system",
             "No audit evidence a regulator can trust"]
    for i, p in enumerate(pains):
        a = prog(t, 6 + i * 1.2, 0.8)
        y = 590 + i * 70
        d.ellipse((128, y + 12, 148, y + 32), fill=fade(RED, a, BG))
        text(d, (170, y + 22), p, 34, "regular", fade(INK, a, BG), "lm")
    a = prog(t, 12, 1)
    card(d, (1180, 590, 1800, 880), fill=fade(SOFT, a, BG), outline=fade(BRAND2, a, BG), width=3)
    para(d, (1220, 625), "CollectIQ asks a different question:", 30, "semibold", fade(BRAND, a, BG), 540)
    para(d, (1220, 680), "Which lawful action adds the most expected value for this customer today, within our capacity?",
         34, "bold", fade(INK, a, BG), 540)


def scene_regulation(d, t, D):
    lt = t
    heading(d, lt, 0.1, "Compliance runs before the model, and can't be overridden",
            "Deterministic rules, owned by Compliance as configuration")
    rules = [("NCA s86", "Debt review", "No collection; route to Debt Review Desk", "BLOCK"),
             ("NCA s126B", "Prescribed debt", "3 years (30 for bonds): stop, never revive", "BLOCK"),
             ("NCA s129", "Notice sequencing", "Legal only after notice + 10 business days", "GATE"),
             ("Conduct", "Contact hours & caps", "Mon–Sat 08–20, no Sundays/holidays, weekly cap", "GATE"),
             ("POPIA", "Channel consent", "Consent per channel; every message opt-out", "GATE"),
             ("TCF", "Vulnerable customers", "Hardship blocks enforcement; Customer Assist", "ROUTE")]
    for i, (tag, title, desc, kind) in enumerate(rules):
        a = prog(lt, 1 + i * 0.9, 0.8)
        col, row = i % 3, i // 3
        x = 120 + col * 570
        y = 320 + row * 270 + int((1 - a) * 30)
        card(d, (x, y, x + 540, y + 240), fill=fade(WHITE, a, BG), outline=fade(LINE, a, BG))
        pill(d, (x + 28, y + 26), tag, fade(BRAND, a, BG), fade(SOFT, a, BG), 24)
        colr, softr = {"BLOCK": (RED, RED_SOFT), "GATE": (AMBER, AMBER_SOFT), "ROUTE": (BRAND, SOFT)}[kind]
        b = prog(lt, 2.5 + i * 0.9, 0.5)
        if b > 0:
            pill(d, (x + 512, y + 26), kind, fade(colr, b, WHITE), fade(softr, b, WHITE), 22, anchor_right=True)
        text(d, (x + 28, y + 100), title, 38, "bold", fade(INK, a, BG))
        para(d, (x + 28, y + 160), desc, 26, "regular", fade(MUTED, a, BG), 480)
    n = D["s"]["kpis"]["specialist"]
    a = prog(lt, 9, 1)
    text(d, (120, 855), f"{int(counter(n, prog(lt, 9, 3)))} accounts routed to specialist teams before any action is scheduled",
         34, "semibold", fade(BRAND, a, BG))


def scene_model(d, t, D):
    lt = t
    m = D["s"]["model"]
    heading(d, lt, 0.1, "Propensity to pay, then the best lawful action",
            "Logistic model with reason codes · expected value per treatment · capacity optimiser")
    card(d, (120, 320, 900, 900))
    text(d, (160, 360), "Average P(pay in 30 days) by bucket", 30, "semibold")
    buckets = D["s"]["buckets"]
    for i, (b, v) in enumerate(buckets.items()):
        y = 430 + i * 72
        text(d, (160, y + 18), b, 26, "regular", MUTED, "lm")
        bar(d, (360, y, 820, y + 36), v["avg_p"] * prog(lt, 1 + i * 0.25, 1.2), BRAND2)
        text(d, (860, y + 18), f"{v['avg_p'] * prog(lt, 1 + i * 0.25, 1.2):.0%}", 26, "semibold", INK, "rm")
    text(d, (160, 870), f"Hold-out AUC {m['auc']}  ·  Gini {m['gini']}", 28, "semibold", BRAND, "lm")
    # payday calendar
    a = prog(lt, 5, 0.8)
    card(d, (960, 320, 1800, 620), fill=fade(WHITE, a, BG), outline=fade(LINE, a, BG))
    text(d, (1000, 360), "Payday-aligned scheduling", 30, "semibold", fade(INK, a, BG))
    for i in range(14):
        day = 18 + i
        x = 1000 + i * 55
        hot = day == 25
        p = prog(lt, 6 + i * 0.12, 0.4)
        fillc = BRAND2 if hot else (237, 240, 238)
        d.rounded_rectangle((x, 430, x + 46, 500), radius=8, fill=fade(fillc, p * a, WHITE))
        text(d, (x + 23, 465), str(day if day <= 31 else day - 31), 22, "semibold", fade(WHITE if hot else MUTED, p * a, WHITE), "mm")
    para(d, (1000, 525), "Nudges land the morning salary arrives, inside permitted contact hours.", 26, "regular",
         fade(MUTED, a, WHITE), 760)
    # treatment mix
    b_ = prog(lt, 9, 0.8)
    card(d, (960, 650, 1800, 900), fill=fade(WHITE, b_, BG), outline=fade(LINE, b_, BG))
    text(d, (1000, 690), "Next best action mix (AI strategy)", 30, "semibold", fade(INK, b_, BG))
    mix_ = sorted(D["s"]["strategy"]["challenger"]["mix"].items(), key=lambda kv: -kv[1])[:5]
    mx = max(v for _, v in mix_)
    names = {"whatsapp": "WhatsApp", "sms": "SMS", "monitor": "Monitor (self-cure)", "call": "Agent call",
             "specialist": "Specialist", "legal": "Legal", "dca": "Agency", "email": "Email", "s129": "s129 notice"}
    for i, (k, v) in enumerate(mix_):
        y = 740 + i * 30
        text(d, (1000, y + 10), names.get(k, k), 20, "regular", fade(MUTED, b_, WHITE), "lm")
        bar(d, (1230, y + 2, 1700, y + 20), v / mx * prog(lt, 10 + i * 0.2, 1), BRAND2, radius=6)
        text(d, (1760, y + 10), str(v), 20, "semibold", fade(INK, b_, WHITE), "rm")


def chat_bubble(d, x, y, w, s, who, a, colr):
    lines = wrap(s, 28, "regular", w - 50)
    h = 40 + len(lines) * 38
    d.rounded_rectangle((x, y, x + w, y + h), radius=18, fill=fade(colr, a, WHITE))
    text(d, (x + 24, y + 14), who, 20, "semibold", fade(MUTED, a, WHITE))
    for i, ln in enumerate(lines):
        text(d, (x + 24, y + 44 + i * 36), ln, 28, "regular", fade(INK, a, WHITE))
    return y + h + 18


def scene_copilot(d, t, D):
    lt = t
    heading(d, lt, 0.1, "A guarded GenAI copilot for every call",
            "Rules detect conduct signals; an optional LLM or offline rules suggest; guardrails check everything")
    card(d, (120, 310, 1060, 930))
    text(d, (160, 345), "Live call assist", 30, "semibold")
    y = 400
    a = prog(lt, 1, 0.6)
    y = chat_bubble(d, 160, y, 760, "I lost my job last month and I'm struggling.", "CUSTOMER", a, (238, 240, 239))
    a2 = prog(lt, 2.5, 0.5)
    if a2 > 0:
        d.rounded_rectangle((160, y, 1020, y + 60), radius=12, fill=fade(RED_SOFT, a2, WHITE))
        text(d, (184, y + 30), "HARDSHIP ALERT · check affordability, offer an arrangement", 24, "semibold",
             fade(RED, a2, WHITE), "lm")
        y += 78
    a3 = prog(lt, 4, 0.6)
    y = chat_bubble(d, 260, y, 760, "I'm sorry to hear that. Let's look at what you can manage and set up an arrangement you can keep.",
                    "SUGGESTED REPLY · guardrails passed", a3, SOFT)
    a4 = prog(lt, 8, 0.6)
    y = chat_bubble(d, 160, y, 760, "This isn't my account. I never opened it.", "CUSTOMER", a4, (238, 240, 239))
    a5 = prog(lt, 9.5, 0.5)
    if a5 > 0:
        d.rounded_rectangle((160, y, 1020, y + 60), radius=12, fill=fade(RED_SOFT, a5, WHITE))
        text(d, (184, y + 30), "BLOCKED · collection wording on a disputed debt", 24, "semibold", fade(RED, a5, WHITE), "lm")
    # right column
    safety = ["PII redacted before any text leaves the bank (POPIA)",
              "Customer words treated as data, never instructions",
              "Rules outrank the model on conduct signals",
              "Output checked: threats, offers, s86, s126B, s129, hours",
              "Every call written to the SHA-256 audit chain"]
    for i, s_ in enumerate(safety):
        a = prog(lt, 3 + i * 1.2, 0.6)
        yy = 320 + i * 92
        card(d, (1110, yy, 1800, yy + 76), fill=fade(WHITE, a, BG), outline=fade(LINE, a, BG))
        d.ellipse((1135, yy + 26, 1159, yy + 50), fill=fade(BRAND2, a, WHITE))
        text(d, (1180, yy + 38), s_, 25, "regular", fade(INK, a, WHITE), "lm")
    a = prog(lt, 14, 0.8)
    card(d, (1110, 800, 1800, 930), fill=fade(SOFT, a, BG), outline=fade(BRAND2, a, BG), width=3)
    text(d, (1140, 830), "Call wrap-up, one click", 28, "semibold", fade(BRAND, a, SOFT))
    text(d, (1140, 880), "Outcome · promise · vulnerability · follow-up", 25, "regular", fade(INK, a, SOFT))


def scene_hitl(d, t, D):
    lt = t
    arr, aod, rec = D["arr"], D["aod"], D["receipt"]
    heading(d, lt, 0.1, "Payday-aligned PTPs, automated follow-ups, human approval gates",
            f"{arr['instalments']} × {rmoney(arr['amount'])} arrangement · T-2 reminder · T+0 check · T+2 grace · re-score")
    # timeline
    card(d, (120, 300, 1800, 560))
    steps = D["steps"][:6]
    labels = {"REMINDER": "T-2 reminder", "DUE_CHECK": "T+0 payment check", "GRACE_OUTREACH": "T+2 grace outreach"}
    xs = [200 + i * 300 for i in range(len(steps))]
    for i, (typ, due, state) in enumerate(steps):
        a = prog(lt, 1 + i * 1.1, 0.6)
        x = xs[i]
        if i:
            d.line((xs[i - 1] + 26, 380, x - 26, 380), fill=fade(GREY, a, WHITE), width=4)
        broken = state in ("BROKEN_PTP", "ESCALATE_REVIEW") and typ == "DUE_CHECK"
        colr = RED if broken else (AMBER if state == "ESCALATE_REVIEW" else BRAND2)
        d.ellipse((x - 24, 356, x + 24, 404), fill=fade(colr, a, WHITE))
        text(d, (x, 440), labels.get(typ, typ), 22, "semibold", fade(INK, a, WHITE), "mm")
        text(d, (x, 474), due.replace("T", " ")[:16], 20, "regular", fade(MUTED, a, WHITE), "mm")
        st = "MISSED" if broken else ("ESCALATE" if state == "ESCALATE_REVIEW" else "SENT")
        f = font(20, "semibold")
        wpx = f.getlength(st) + 24
        d.rounded_rectangle((x - wpx / 2, 500, x + wpx / 2, 532), radius=16,
                            fill=fade(RED_SOFT if st != "SENT" else SOFT, a, WHITE))
        text(d, (x, 516), st, 20, "semibold", fade(RED if st != "SENT" else BRAND, a, WHITE), "mm")
    # AOD HITL card
    a = prog(lt, 8, 0.8)
    card(d, (120, 590, 1080, 930), fill=fade(WHITE, a, BG), outline=fade(LINE, a, BG))
    text(d, (160, 625), "Acknowledgment of Debt", 32, "bold", fade(INK, a, WHITE))
    approved = lt > 14.5
    pill(d, (1050, 618), "APPROVED · ISSUED" if approved else "PENDING_HITL_AOD_APPROVAL",
         fade(BRAND if approved else AMBER, a, WHITE), fade(SOFT if approved else AMBER_SOFT, a, WHITE), 20, anchor_right=True)
    tm = aod["terms"]
    for i, (k, v) in enumerate([("Principal", rmoney(tm["principal_debt"])), ("Instalment", rmoney(tm["monthly_instalment"]) + "/m"),
                                ("Term", f"{tm['term_months']} months")]):
        text(d, (160 + i * 300, 690), k, 22, "regular", fade(MUTED, a, WHITE))
        text(d, (160 + i * 300, 722), v, 34, "bold", fade(INK, a, WHITE))
    for i, c in enumerate([c for c in aod["checks"] if c["rule"] in ("NCA s126B prescription", "NCA s86 debt review", "Affordability")]):
        b = prog(lt, 9.5 + i * 0.6, 0.4)
        y = 790 + i * 40
        colr = BRAND2 if c["status"] == "pass" else AMBER
        d.ellipse((160, y + 6, 180, y + 26), fill=fade(colr, b, WHITE))
        text(d, (196, y + 16), f"{c['rule']}: {c['status'].upper()}", 24, "regular", fade(INK, b, WHITE), "lm")
    if approved:
        s_ = prog(lt, 14.5, 0.5)
        d.rounded_rectangle((640, 790, 1050, 910), radius=14, outline=fade(BRAND, s_, WHITE), width=4)
        text(d, (845, 825), "SIGNED · T. Mokoena", 26, "bold", fade(BRAND, s_, WHITE), "mm")
        text(d, (845, 870), f"seq #{rec['seq']} · {rec['record_hash'][:16]}…", 20, "regular", fade(MUTED, s_, WHITE), "mm")
    # handover gate
    a = prog(lt, 11, 0.8)
    card(d, (1120, 590, 1800, 930), fill=fade(WHITE, a, BG), outline=fade(LINE, a, BG))
    text(d, (1160, 625), "External handover gate", 32, "bold", fade(INK, a, WHITE))
    rows = [("Credit-insurer panel collector", "HITL release", AMBER, AMBER_SOFT),
            ("External debt collection agency", "HITL release", AMBER, AMBER_SOFT),
            ("Panel attorney (litigation)", "BLOCKED: NCA s129" if D["attorney"] != "Released" else "HITL release", RED, RED_SOFT)]
    for i, (n_, st, c1, c2) in enumerate(rows):
        b = prog(lt, 12 + i * 0.8, 0.5)
        y = 700 + i * 70
        text(d, (1160, y + 18), n_, 25, "regular", fade(INK, b, WHITE), "lm")
        pill(d, (1770, y), st, fade(c1, b, WHITE), fade(c2, b, WHITE), 20, anchor_right=True)


def scene_lab(d, t, D):
    lt = t
    st = D["s"]["strategy"]
    heading(d, lt, 0.1, "Champion vs challenger, on the same book and the same rules",
            "Change capacity, contact caps and legal thresholds; see the impact before you publish")
    rows = [("Expected collections", st["champion"]["collected"], st["challenger"]["collected"]),
            ("Cost to collect", st["champion"]["cost"], st["challenger"]["cost"]),
            ("Net collections", st["champion"]["net"], st["challenger"]["net"])]
    mx = max(max(r[1], r[2]) for r in rows)
    card(d, (120, 310, 1280, 930))
    for i, (label, c, a_) in enumerate(rows):
        y = 360 + i * 180
        p = prog(lt, 1 + i * 0.8, 1.6)
        text(d, (160, y), label, 30, "semibold")
        bar(d, (160, y + 50, 1000, y + 86), c / mx * p, GREY)
        bar(d, (160, y + 96, 1000, y + 132), a_ / mx * p, BRAND2)
        text(d, (1030, y + 68), rmoney(c * p), 26, "regular", MUTED, "lm")
        text(d, (1030, y + 114), rmoney(a_ * p), 26, "bold", BRAND, "lm")
    text(d, (160, 900), "■ Current bucket rules    ■ AI next best action", 24, "regular", MUTED, "lm")
    a = prog(lt, 5, 1)
    card(d, (1320, 310, 1800, 600), fill=fade(SOFT, a, BG), outline=fade(BRAND2, a, BG), width=3)
    text(d, (1360, 350), "Net uplift", 30, "semibold", fade(BRAND, a, SOFT))
    text(d, (1360, 410), "+" + rmoney(counter(st["uplift"]["net"], prog(lt, 5, 2.5))), 66, "bold", fade(BRAND, a, SOFT))
    text(d, (1360, 510), f"+{st['uplift']['net_pct']}% · cost −{rmoney(st['uplift']['cost_saving'])}", 28, "regular",
         fade(INK, a, SOFT))
    sliders = [("Agent call capacity", 0.2, 0.5), ("Contact cap / 7 days", 0.5, 0.33), ("Legal threshold", 0.35, 0.2)]
    for i, (n_, s0, s1) in enumerate(sliders):
        b = prog(lt, 7 + i * 0.6, 0.6)
        y = 650 + i * 92
        text(d, (1320, y), n_, 24, "regular", fade(INK, b, BG))
        pos = s0 + (s1 - s0) * prog(lt, 9 + i * 0.8, 2)
        d.rounded_rectangle((1320, y + 44, 1800, y + 52), radius=4, fill=fade((220, 226, 223), b, BG))
        d.ellipse((1320 + 480 * pos - 14, y + 34, 1320 + 480 * pos + 14, y + 62), fill=fade(BRAND2, b, BG))


def scene_training(d, t, D):
    lt = t
    heading(d, lt, 0.1, "Agent & supervisor training, scored by the production rules",
            "Five South African scenarios · best / acceptable / blocked, with the rule that decided it")
    for i, sc in enumerate(D["train"]):
        a = prog(lt, 1 + i * 1.6, 0.7)
        y = 300 + i * 126
        card(d, (120, y, 1800, y + 110), fill=fade(WHITE, a, BG), outline=fade(LINE, a, BG))
        text(d, (160, y + 34), f"{i + 1}. {sc['title']}", 30, "semibold", fade(INK, a, WHITE), "lm")
        b = prog(lt, 1.8 + i * 1.6, 0.5)
        x = pill(d, (160, y + 60), "BEST  " + sc["best"], fade(BRAND, b, WHITE), fade(SOFT, b, WHITE), 20)
        c = prog(lt, 2.3 + i * 1.6, 0.5)
        pill(d, (x + 16, y + 60), "BLOCKED  " + sc["blocked"] + "  ·  " + sc["rule"], fade(RED, c, WHITE),
             fade(RED_SOFT, c, WHITE), 20)


def scene_audit(d, t, D):
    lt = t
    heading(d, lt, 0.1, "Tamper-evident evidence for SARB, NCR and FSCA reviews",
            "Every publish, follow-up, approval, route and copilot call is SHA-256 hash-chained")
    chain = D["chain"]
    for i, r in enumerate(chain):
        a = prog(lt, 1 + i * 0.8, 0.6)
        x = 120 + i * 430
        card(d, (x, 320, x + 390, 600), fill=fade(WHITE, a, BG), outline=fade(BRAND2, a, BG), width=3)
        text(d, (x + 26, 350), f"#{r['seq']}  {r['event_type']}", 24, "bold", fade(INK, a, WHITE))
        text(d, (x + 26, 400), "prev", 20, "regular", fade(MUTED, a, WHITE))
        text(d, (x + 26, 428), r["prev_hash"][:26] + "…", 22, "mono", fade(MUTED, a, WHITE))
        text(d, (x + 26, 480), "record", 20, "regular", fade(MUTED, a, WHITE))
        text(d, (x + 26, 508), r["record_hash"][:26] + "…", 22, "mono", fade(BRAND, a, WHITE))
        if i:
            d.line((x - 40, 460, x, 460), fill=fade(BRAND2, a, BG), width=5)
    v = D["verify"]
    a = prog(lt, 5, 0.6)
    d.rounded_rectangle((120, 640, 900, 730), radius=45, fill=fade((223, 243, 234), a, BG))
    d.line([(178, 686), (192, 702), (220, 668)], fill=fade(BRAND, a, BG), width=7, joint="curve")
    text(d, (540, 685), f"SHA-256 Chain Verified · {v['checked_records']} records", 32, "bold", fade(BRAND, a, BG), "mm")
    m = D["s"]["model"]
    for i, (k, val) in enumerate([("AUC", m["auc"]), ("Gini", m["gini"]), ("PSI drift", m["psi"])]):
        b = prog(lt, 6.5 + i * 0.5, 0.6)
        x = 960 + i * 290
        card(d, (x, 640, x + 260, 800), fill=fade(WHITE, b, BG), outline=fade(LINE, b, BG))
        text(d, (x + 24, 668), k, 24, "regular", fade(MUTED, b, WHITE))
        text(d, (x + 24, 712), str(val), 48, "bold", fade(INK, b, WHITE))
    # closing card
    e = prog(lt, 12.5, 1)
    if e > 0:
        d.rectangle((0, 96, W, H - 60), fill=mix(BG, DARK, e * 0.96))
        text(d, (W / 2, 420), "CollectIQ", 110, "bold", mix(DARK, WHITE, e), "mm")
        text(d, (W / 2, 530), "Lawful, explainable, audited collections & recoveries", 40, "regular", mix(DARK, (143, 211, 184), e), "mm")
        text(d, (W / 2, 620), "Try the 2:30 live tour and the training scenarios at http://localhost:8765", 30, "regular",
             mix(DARK, (207, 224, 217), e), "mm")
        text(d, (W / 2, 700), "Prototype on synthetic data · thresholds need sign-off by Legal & Compliance", 24, "regular",
             mix(DARK, GREY, e), "mm")


# ====================================================================== timeline
# scene (start, end, renderer); each renderer receives local time
SCENES = [(0, 11, scene_problem), (11, 22, scene_model), (22, 48, scene_regulation), (48, 75, scene_copilot),
          (75, 102, scene_hitl), (102, 118, scene_lab), (118, 132, scene_training), (132, 150, scene_audit)]

# narration: (start second, latest end second, text). Captions and the voice track both come from here.
NARRATION = [
    (0.4, 10.6, "Bucket rules waste agent time and push customers who could be helped straight to legal."),
    (11.2, 21.6, "CollectIQ scores every account, times nudges to payday, and lifts expected net collections."),
    (22.4, 34.5, "Compliance runs first. Debt review, prescribed debt and s129 sequencing are hard gates."),
    (35.0, 47.5, "Contact hours, contact caps and POPIA consent are enforced before anything is scheduled."),
    (48.4, 61.0, "Agents get a ranked queue, reason codes, and a guarded copilot on every call."),
    (61.5, 74.5, "A hardship alert fires mid-call, and collection wording on a disputed debt is blocked."),
    (75.4, 88.0, "Payment arrangements follow up automatically: a reminder, a payment check, and grace outreach."),
    (88.5, 101.5, "Acknowledgments of debt and panel handovers wait for a named supervisor, sealed with SHA-256."),
    (102.4, 117.5, "The strategy lab compares champion and challenger on the same book, under the same rules."),
    (118.4, 131.5, "Five training scenarios are scored by the rules that run in production."),
    (132.4, 143.5, "Every decision is hash-chained, and model health is monitored for drift."),
    (144.6, 149.6, "CollectIQ. Lawful, explainable, audited collections."),
]

# camera shots for the 2D renderer and Blender: (start, kind, focus box in 1920x1080 scene coords or None)
SHOTS = [
    (0, "presenter", None), (3, "wide", None), (11, "angled", None),
    (22, "presenter", None), (25, "angled", None), (38, "wide", None),
    (48, "presenter", None), (51, "wide", None), (64, "close", (120, 300, 1080, 940)),
    (75, "presenter", None), (78, "wide", None), (88, "close", (100, 570, 1100, 950)),
    (102, "presenter", None), (105, "wide", None),
    (118, "presenter", None), (121, "angled", None),
    (132, "presenter", None), (135, "close", (100, 300, 1820, 820)), (144, "wide", None),
]


def shot_at(t):
    i = max(j for j, s in enumerate(SHOTS) if t >= s[0])
    return i, SHOTS[i]


# ====================================================================== narration audio + visemes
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
    """Speak each narration line with the Windows speech engine (System.Speech) when present.
    Returns (wav_path or None, segments[(start, duration, text)], voice_name)."""
    import json
    import wave
    from array import array

    ps = shutil.which("powershell") or shutil.which("pwsh")
    segs = [(s, e, txt) for s, e, txt in NARRATION if s < total_seconds]
    if not ps or sys.platform != "win32":
        log("Voice: no speech engine found; video gets timed viseme animation without a voice track")
        return None, [(s, min(e - s, 0.075 * len(txt)), txt) for s, e, txt in segs], None
    build.mkdir(parents=True, exist_ok=True)
    jobs = [{"text": txt, "path": str(build / f"seg_{i:02d}.wav"), "rate": 1} for i, (s, e, txt) in enumerate(segs)]
    script = build / "speak.ps1"
    script.write_text(r'''
param([string]$JobsFile)
Add-Type -AssemblyName System.Speech
$jobs = Get-Content -Raw -Path $JobsFile | ConvertFrom-Json
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(22050, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voice = ($s.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object { $_.VoiceInfo.Name } | Sort-Object { if ($_ -match 'Zira') {0} else {1} } | Select-Object -First 1)
if ($voice) { $s.SelectVoice($voice) }
foreach ($j in $jobs) { $s.Rate = [int]$j.rate; $s.SetOutputToWaveFile($j.path, $fmt); $s.Speak($j.text); $s.SetOutputToNull() }
Write-Output $voice
''', encoding="utf-8")
    durations, voice = {}, None
    pending = list(range(len(jobs)))
    for attempt in range(5):  # speed up any line that overruns its slot
        sub = [jobs[i] for i in pending]
        jf = build / "jobs.json"
        jf.write_text(json.dumps(sub), encoding="utf-8")
        r = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-JobsFile", str(jf)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            log(f"Voice: speech engine failed ({r.stderr.strip()[:200]}); continuing without a voice track")
            return None, [(s, min(e - s, 0.075 * len(txt)), txt) for s, e, txt in segs], None
        voice = (r.stdout.strip().splitlines() or [None])[-1]
        again = []
        for i in pending:
            with wave.open(jobs[i]["path"]) as w:
                durations[i] = w.getnframes() / w.getframerate()
            slot = segs[i][1] - segs[i][0]
            if durations[i] > slot and jobs[i]["rate"] < 6:
                jobs[i]["rate"] += 2
                again.append(i)
        if not again:
            break
        pending = again
    rate = 22050
    mixbuf = array("h", bytes(2 * int(total_seconds * rate)))
    out_segs = []
    for i, (s, e, txt) in enumerate(segs):
        with wave.open(jobs[i]["path"]) as w:
            data = array("h", w.readframes(w.getnframes()))
        off = int(s * rate)
        n = min(len(data), len(mixbuf) - off, int((e - s) * rate))
        mixbuf[off:off + n] = data[:n]
        out_segs.append((s, n / rate, txt))
    wav_path = build / "narration.wav"
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(mixbuf.tobytes())
    log(f"Voice: {voice or 'default'} via Windows System.Speech; {len(out_segs)} narration lines, "
        f"{sum(d for _, d, _ in out_segs):.1f}s of speech")
    return wav_path, out_segs, voice


def build_visemes(wav_path, segments, total_frames):
    """Per frame: viseme class from the narration text, mouth openness from the voice loudness."""
    import wave
    from array import array

    env = [0.0] * total_frames
    if wav_path:
        with wave.open(str(wav_path)) as w:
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
        idx = min(len(txt) - 1, int((t - s) / d * len(txt)))
        v = _letter_viseme(txt[idx])
        if wav_path:
            o = env[f]
        else:  # no audio: syllable-rate open/close pattern
            o = 0.55 + 0.45 * math.sin((t - s) * 2 * math.pi * 4.2) if v != "REST" else 0.0
        if o < 0.06:
            v = "REST"
        out.append({"v": v, "o": round(clamp(o), 3)})
    # light smoothing of openness
    for i in range(1, total_frames - 1):
        out[i]["o"] = round((out[i - 1]["o"] + 2 * out[i]["o"] + out[i + 1]["o"]) / 4, 3)
    return out


# ====================================================================== 2D presenter + virtual camera
SKIN, HAIR, BLAZER = (198, 140, 105), (40, 30, 26), BRAND


def draw_presenter(img, box, vis, t, label=True):
    """Stylised presenter with viseme lip-sync and blinking, inside box (x0, y0, x1, y1)."""
    d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = box
    w_, h_ = x1 - x0, y1 - y0
    d.rounded_rectangle(box, radius=int(min(w_, h_) * 0.06), fill=(22, 46, 38))
    for i in range(6):  # soft studio light
        r = int(min(w_, h_) * (0.55 - i * 0.07))
        cx, cy = x0 + w_ * 0.5, y0 + h_ * 0.42
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=mix((22, 46, 38), (44, 86, 72), (i + 1) / 7))
    s = min(w_ / 520, h_ / 640)
    cx = x0 + w_ / 2
    bob = math.sin(t * 1.3) * 4 * s
    hy = y0 + h_ * 0.40 + bob  # head centre
    # body
    d.rounded_rectangle((cx - 190 * s, hy + 150 * s, cx + 190 * s, y1 + 40 * s), radius=int(110 * s), fill=BLAZER)
    d.polygon([(cx - 50 * s, hy + 150 * s), (cx + 50 * s, hy + 150 * s), (cx, hy + 250 * s)], fill=(236, 240, 238))
    d.rectangle((cx - 34 * s, hy + 95 * s, cx + 34 * s, hy + 160 * s), fill=mix(SKIN, (0, 0, 0), 0.12))
    # head and hair
    d.ellipse((cx - 112 * s, hy - 140 * s, cx + 112 * s, hy + 130 * s), fill=SKIN)
    d.chord((cx - 120 * s, hy - 160 * s, cx + 120 * s, hy + 20 * s), 180, 360, fill=HAIR)
    d.ellipse((cx - 124 * s, hy - 40 * s, cx - 96 * s, hy + 24 * s), fill=mix(SKIN, (0, 0, 0), 0.1))
    d.ellipse((cx + 96 * s, hy - 40 * s, cx + 124 * s, hy + 24 * s), fill=mix(SKIN, (0, 0, 0), 0.1))
    # eyes with blink every ~3.7 s
    blink = 1.0 - (0.9 if (t % 3.7) < 0.12 else 0.0)
    for ex in (-42, 42):
        ey = hy - 8 * s
        d.ellipse((cx + (ex - 15) * s, ey - 11 * s * blink, cx + (ex + 15) * s, ey + 11 * s * blink), fill=(250, 250, 248))
        if blink > 0.5:
            d.ellipse((cx + (ex - 7) * s, ey - 7 * s, cx + (ex + 7) * s, ey + 7 * s), fill=(45, 35, 30))
        d.line((cx + (ex - 20) * s, ey - 28 * s, cx + (ex + 18) * s, ey - 31 * s), fill=HAIR, width=max(2, int(6 * s)))
    d.line((cx, hy + 5 * s, cx - 8 * s, hy + 38 * s, cx + 4 * s, hy + 40 * s), fill=mix(SKIN, (0, 0, 0), 0.25),
           width=max(1, int(3 * s)))
    # mouth from viseme + openness
    v, o = vis["v"], vis["o"]
    my = hy + 74 * s
    lip = (150, 62, 62)
    shapes = {"REST": (34, 3), "MBP": (30, 2), "AI": (30, 10 + 26 * o), "E": (42, 6 + 14 * o), "O": (18, 12 + 20 * o),
              "FV": (32, 5 + 6 * o), "ETC": (28, 6 + 16 * o)}
    mw, mh = shapes.get(v, (30, 4))
    mw, mh = mw * s, mh * s
    if v in ("REST", "MBP"):
        d.line((cx - mw, my, cx + mw, my), fill=lip, width=max(2, int((5 if v == "MBP" else 4) * s)))
    else:
        d.ellipse((cx - mw, my - mh, cx + mw, my + mh), fill=(90, 30, 34), outline=lip, width=max(2, int(4 * s)))
        if v in ("AI", "E", "ETC") and mh > 8 * s:
            d.rectangle((cx - mw * 0.6, my - mh + 2 * s, cx + mw * 0.6, my - mh + 8 * s), fill=(245, 245, 240))
        if v == "FV":
            d.line((cx - mw * 0.7, my - 2 * s, cx + mw * 0.7, my - 2 * s), fill=(245, 245, 240), width=max(2, int(5 * s)))
    if label:
        f = font(max(14, int(26 * s)), "semibold")
        d.rounded_rectangle((x0 + 18 * s, y1 - 64 * s, x0 + 18 * s + f.getlength("CollectIQ guide") + 36 * s, y1 - 18 * s),
                            radius=int(20 * s), fill=(16, 35, 29))
        d.text((x0 + 36 * s, y1 - 41 * s), "CollectIQ guide", font=f, fill=(207, 224, 217), anchor="lm")


def _perspective_coeffs(dst, src):
    """Coefficients mapping output (dst) quad to input (src) quad for Image.transform(PERSPECTIVE)."""
    a, b = [], []
    for (x, y), (u, v) in zip(dst, src):
        a.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); b.append(u)
        a.append([0, 0, 0, x, y, 1, -v * x, -v * y]); b.append(v)
    n = 8
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        for r in range(c + 1, n):
            f = m[r][c] / m[c][c]
            for k in range(c, n + 1):
                m[r][k] -= f * m[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][k] * x[k] for k in range(r + 1, n))) / m[r][r]
    return x


_STUDIO = {}


def studio_bg():
    if "bg" not in _STUDIO:
        img = Image.new("RGB", (W, H), (12, 26, 21))
        d = ImageDraw.Draw(img)
        for i in range(40):
            y = int(H * 0.68 + i * 9)
            d.rectangle((0, y, W, y + 9), fill=mix((12, 26, 21), (30, 54, 46), i / 40))
        _STUDIO["bg"] = img
    return _STUDIO["bg"].copy()


def compose_shot(scene_img, kind, focus, t_in_shot, vis, t):
    """Turn a flat scene render into a camera shot."""
    if kind == "close":
        x0, y0, x1, y1 = focus
        z = ease(t_in_shot / 2.5)
        bx0, by0, bx1, by1 = (0 + (x0 - 0) * z, 0 + (y0 - 0) * z, W + (x1 - W) * z, H + (y1 - H) * z)
        bw, bh = bx1 - bx0, by1 - by0  # keep 16:9
        if bw / bh > W / H:
            nh = bw * H / W
            by0 -= (nh - bh) / 2; by1 = by0 + nh
        else:
            nw = bh * W / H
            bx0 -= (nw - bw) / 2; bx1 = bx0 + nw
        img = scene_img.resize((W, H), Image.BICUBIC, box=(bx0, by0, bx1, by1))
        draw_presenter(img, (W - 330, H - 470, W - 30, H - 80), vis, t, label=False)
        return img
    if kind == "presenter":
        img = studio_bg()
        sm = scene_img.resize((W // 2, H // 2), Image.BILINEAR)
        img.paste(sm, (W - W // 2 - 80, 150))
        d = ImageDraw.Draw(img)
        d.rectangle((W - W // 2 - 84, 146, W - 76, 150 + H // 2 + 4), outline=(79, 160, 132), width=4)
        draw_presenter(img, (90, 120, 840, H - 70), vis, t)
        return img
    img = studio_bg()
    if kind == "wide":
        dolly = 0.80 + 0.03 * ease(t_in_shot / 6)
        sw, sh = int(W * dolly), int(H * dolly)
        sm = scene_img.resize((sw, sh), Image.BILINEAR)
        x, y = 60, (H - sh) // 2 - 10
        img.paste(sm, (x, y))
        ImageDraw.Draw(img).rectangle((x - 4, y - 4, x + sw + 4, y + sh + 4), outline=(79, 160, 132), width=4)
        draw_presenter(img, (x + sw - 40, H - 520, W - 30, H - 70), vis, t, label=False)
        return img
    # angled: perspective yaw, as if viewed over the presenter's shoulder
    yaw = 0.10 + 0.04 * math.sin(t_in_shot * 0.25)
    dst = [(150, 110), (W - 380, 150 + yaw * 400), (W - 380, H - 170 - yaw * 400), (150, H - 110)]
    coeffs = _perspective_coeffs(dst, [(0, 0), (W, 0), (W, H), (0, H)])
    warped = scene_img.transform((W, H), Image.PERSPECTIVE, coeffs, Image.BILINEAR)
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).polygon(dst, fill=255)
    img.paste(warped, (0, 0), mask)
    ImageDraw.Draw(img).line(dst + [dst[0]], fill=(79, 160, 132), width=4)
    draw_presenter(img, (W - 520, H - 600, W + 40, H + 40), vis, t, label=False)
    return img


def render_scene(t, D):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    start, end, fn = max((s for s in SCENES if t >= s[0]), key=lambda s: s[0])
    fn(d, t - start, D)
    return img


def narration_caption(img, t):
    seg = next(((s, e, txt) for s, e, txt in NARRATION if s <= t < e), None)
    if not seg:
        return
    d = ImageDraw.Draw(img)
    a = prog(t, seg[0], 0.35) * (1 - prog(t, seg[1] - 0.35, 0.35))
    f = font(32, "semibold")
    lines = wrap(seg[2], 32, "semibold", 1500)
    width = max(f.getlength(ln) for ln in lines) + 80
    hgt = 26 + 44 * len(lines)
    x0, y0 = (W - width) / 2, H - 92 - hgt
    over = Image.new("RGBA", (int(width), int(hgt)), (16, 35, 29, int(225 * a)))
    img.paste(over, (int(x0), int(y0)), over)
    for i, ln in enumerate(lines):
        d.text((W / 2, y0 + 13 + 22 + i * 44), ln, font=f, fill=mix((16, 35, 29), WHITE, a), anchor="mm")


def overlay_chrome(img, t):
    chrome(ImageDraw.Draw(img), t)
    narration_caption(img, t)
    return img


def render_frame(t, D, visemes=None):
    f = min(int(t * FPS), len(visemes) - 1) if visemes else 0
    vis = visemes[f] if visemes else {"v": "REST", "o": 0}
    i, (s0, kind, focus) = shot_at(t)
    img = compose_shot(render_scene(t, D), kind, focus, t - s0, vis, t)
    # 0.35 s crossfade into each new shot
    if i > 0 and t - s0 < 0.35:
        ps0, pkind, pfocus = SHOTS[i - 1]
        prev = compose_shot(render_scene(max(0, s0 - 0.01), D), pkind, pfocus, s0 - ps0, vis, t)
        img = Image.blend(prev, img, (t - s0) / 0.35)
    return overlay_chrome(img, t)


# ====================================================================== tools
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
    return "; ".join(l.strip() for l in out.splitlines() if "Stream #" in l)


# ====================================================================== main
def main(argv=None):
    import argparse
    import json
    global W, H

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--seconds", type=float, default=SECONDS)
    ap.add_argument("--renderer", choices=["auto", "blender", "2d"], default="auto")
    ap.add_argument("--no-voice", action="store_true", help="skip the synthesized narration track")
    ap.add_argument("--size", default=f"{W}x{H}", help="output size, e.g. 1920x1080 (2D renderer scales its output)")
    ap.add_argument("--blender-frames", default=None, help="Blender only: render a frame range like 1-30 (testing)")
    ap.add_argument("--build-dir", default=str(ROOT / "docs" / "build"), help="working folder for audio, visemes, frames")
    ap.add_argument("--blender-jobs", type=int, default=3, help="parallel Blender processes over frame ranges")
    ap.add_argument("--resume", action="store_true", help="Blender: keep frames already rendered and render only the missing ones")
    ap.add_argument("--blender-samples", type=int, default=4, help="EEVEE render samples")
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    build = Path(args.build_dir)
    build.mkdir(parents=True, exist_ok=True)
    report = []
    log = lambda m: (print(m, flush=True), report.append(m))  # noqa: E731

    ffmpeg, ff_note = find_ffmpeg()
    blender, bl_note = find_blender()
    log(f"Tools: ffmpeg {ff_note}; blender {bl_note}")
    if not ffmpeg:
        sys.exit("No video encoder: install ffmpeg or `pip install imageio-ffmpeg`.")
    renderer = args.renderer
    if renderer == "auto":
        renderer = "blender" if blender else "2d"
    if renderer == "blender" and not blender:
        sys.exit("Blender requested but not found (set BLENDER_PATH).")
    log(f"Renderer: {'Blender headless (multi-angle 3D, shape-key lip-sync)' if renderer == 'blender' else '2D multi-angle renderer (virtual cameras, viseme lip-sync)'}")

    D = gather()
    total_frames = int(round(args.seconds * FPS))
    wav, segs, voice = (None, [(s, min(e - s, 0.075 * len(x)), x) for s, e, x in NARRATION], None) if args.no_voice \
        else synthesize_narration(build, args.seconds, log)
    visemes = build_visemes(wav, segs, total_frames)
    (build / "visemes.json").write_text(json.dumps({"fps": FPS, "frames": visemes}), encoding="utf-8")
    ow, oh = (int(x) for x in args.size.lower().split("x"))

    audio_in = ["-i", str(wav)] if wav else []
    audio_map = ["-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "128k"] if wav else []
    enc = ["-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
           "-t", f"{args.seconds:.3f}", str(out)]
    start = time.time()

    if renderer == "blender":
        stills = build / "stills"
        stills.mkdir(exist_ok=True)
        # one screen image per narration line (plus scene starts), rendered from the 2D scenes
        cuts = sorted({0.0} | {float(s) for s, _, _ in SCENES} | {float(s) for s, _, _ in NARRATION} | {args.seconds})
        cuts = [c for c in cuts if c <= args.seconds]
        cuts = [c for i, c in enumerate(cuts) if i == 0 or i == len(cuts) - 1 or c - cuts[i - 1] >= 2.0]
        screens = []
        for a, b in zip(cuts, cuts[1:]):
            p = stills / f"screen_{len(screens):03d}.png"
            render_scene(b - 0.05, D).save(p)  # after the scene's counters and reveals have settled
            screens.append({"start": round(a * FPS) + 1, "end": round(b * FPS), "image": str(p)})
        frames_dir = build / "blender_frames"
        frames_dir.mkdir(exist_ok=True)
        if not args.resume:
            for old in frames_dir.glob("*.png"):
                old.unlink()
        cfg = {"fps": FPS, "frames": total_frames, "width": W, "height": H, "screens": screens,
               "shots": [{"start": round(s * FPS) + 1, "kind": k, "focus": f} for s, k, f in SHOTS if s < args.seconds],
               "visemes": str(build / "visemes.json"), "output": str(frames_dir / "frame_####"),
               "samples": args.blender_samples}
        (build / "blender_scene.json").write_text(json.dumps(cfg, indent=1), encoding="utf-8")
        base = [blender, "-b", "--factory-startup", "--python-exit-code", "1", "-P",
                str(ROOT / "scripts" / "blender_render_demo.py"), "--", str(build / "blender_scene.json")]
        def missing_ranges():
            have = {int(p.stem.split("_")[1]) for p in frames_dir.glob("frame_*.png")}
            out_, cur = [], None
            for f in range(1, total_frames + 1):
                if f not in have:
                    cur = [f, f] if cur is None or f != cur[1] + 1 else [cur[0], f]
                    if not out_ or out_[-1][0] != cur[0]:
                        out_.append(cur)
                    else:
                        out_[-1] = cur
            return [f"{a}-{b}" for a, b in out_]

        if args.blender_frames:
            ranges = [args.blender_frames]
        elif args.resume:
            ranges = missing_ranges()
            log(f"Blender: resuming; {sum(1 for _ in frames_dir.glob('frame_*.png'))} frames already rendered")
        else:
            n = max(1, args.blender_jobs)
            step = math.ceil(total_frames / n)
            ranges = [f"{a}-{min(total_frames, a + step - 1)}" for a in range(1, total_frames + 1, step)]
        log(f"Blender: rendering {total_frames} frames headless in {len(ranges)} process(es): {', '.join(ranges)}")
        procs = []
        for k, rg in enumerate(ranges):
            lf = open(build / f"blender_{k}.log", "w", encoding="utf-8")
            procs.append((subprocess.Popen(base + [rg], stdout=lf, stderr=subprocess.STDOUT), lf))
        codes = []
        for p_, lf in procs:
            codes.append(p_.wait())
            lf.close()
        if any(codes) and not args.blender_frames:
            # a parallel process can crash under GPU contention: retry what is missing, one process at a time
            retry = missing_ranges()
            log(f"Blender: exit codes {codes}; retrying missing range(s) {', '.join(retry)} in a single process")
            codes = []
            for k, rg in enumerate(retry):
                with open(build / f"blender_retry_{k}.log", "w", encoding="utf-8") as lf:
                    codes.append(subprocess.run(base + [rg], stdout=lf, stderr=subprocess.STDOUT).returncode)
            if not missing_ranges():
                codes = [c if c else 0 for c in codes]
        (build / "blender.log").write_text("\n".join((build / f"blender_{k}.log").read_text(encoding="utf-8", errors="replace")
                                                     for k in range(len(ranges))), encoding="utf-8")
        produced = sorted(frames_dir.glob("frame_*.png"))
        if any(codes) or not produced or (not args.blender_frames and missing_ranges()):
            log(f"Blender failed (exit codes {codes}); see docs/build/blender.log. Falling back to the 2D renderer.")
            renderer = "2d"
        else:
            log(f"Blender: {len(produced)} frames in {time.time() - start:.0f}s; adding captions and encoding")
            cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{ow}x{oh}", "-r", str(FPS),
                   "-i", "-", *audio_in, *audio_map, *enc]
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            for i in range(total_frames):
                fpath = frames_dir / f"frame_{min(i + 1, len(produced)):04d}.png"
                if not fpath.exists():
                    fpath = produced[min(i, len(produced) - 1)]
                img = overlay_chrome(Image.open(fpath).convert("RGB").resize((W, H)), i / FPS)
                proc.stdin.write((img if (ow, oh) == (W, H) else img.resize((ow, oh), Image.LANCZOS)).tobytes())
            proc.stdin.close()
            if proc.wait() != 0:
                sys.exit("ffmpeg failed")

    if renderer == "2d":
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{ow}x{oh}", "-r", str(FPS),
               "-i", "-", *audio_in, *audio_map, *enc]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        for i in range(total_frames):
            img = render_frame(i / FPS, D, visemes)
            proc.stdin.write((img if (ow, oh) == (W, H) else img.resize((ow, oh), Image.BILINEAR)).tobytes())
            if i % (FPS * 15) == 0:
                print(f"  {i / FPS:5.0f}s rendered ({time.time() - start:5.1f}s elapsed)", flush=True)
        proc.stdin.close()
        if proc.wait() != 0:
            sys.exit("ffmpeg failed")

    dur = probe_duration(out, ffmpeg)
    log(f"Wrote {out} ({out.stat().st_size / 1e6:.1f} MB, {dur:.2f}s) in {time.time() - start:.0f}s")
    log(f"Streams: {probe_streams(out, ffmpeg)}")
    (build / "render_report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
    return out, dur


if __name__ == "__main__":
    main()
