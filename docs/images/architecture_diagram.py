"""Render the Otto Voice architecture diagram as a PNG.

Mirrors docs/architecture.md §1: vertical pipeline, agent/AI services on
the right, cast + HA lanes, numbered turn steps, dashed conversation loop.
Drawn at 2x and downscaled for antialiasing.

Usage:  pip install pillow && python3 docs/images/architecture_diagram.py
Output: docs/images/architecture.png (written next to this script).
"""
import pathlib
from PIL import Image, ImageDraw, ImageFont

S = 2  # supersample factor
W, H = 1440, 1440

FONT_DIR = "/usr/share/fonts/truetype/dejavu/"
f_title = ImageFont.truetype(FONT_DIR + "DejaVuSans-Bold.ttf", 26 * S)
f_box = ImageFont.truetype(FONT_DIR + "DejaVuSans-Bold.ttf", 16 * S)
f_sub = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 12 * S)
f_lbl = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 12 * S)
f_cont = ImageFont.truetype(FONT_DIR + "DejaVuSans-Bold.ttf", 15 * S)
f_leg = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 13 * S)

img = Image.new("RGB", (W * S, H * S), "#f8fafc")
d = ImageDraw.Draw(img)

INK = "#2b3442"
ARROW = "#3c4658"
CONV = "#b3491f"


def rrect(x, y, w, h, fill, outline, width=2, radius=10):
    d.rounded_rectangle([x * S, y * S, (x + w) * S, (y + h) * S],
                        radius=radius * S, fill=fill, outline=outline, width=width * S)


def text_c(cx, y, s, font, fill=INK):
    tw = d.textlength(s, font=font)
    d.text((cx * S - tw / 2, y * S), s, font=font, fill=fill)


def text_l(x, y, s, font, fill=INK):
    d.text((x * S, y * S), s, font=font, fill=fill)


def box(x, y, w, h, title, subs, fill, outline):
    rrect(x, y, w, h, fill, outline)
    cy = y + 10
    text_c(x + w / 2, cy, title, f_box)
    cy += 24
    for s in subs:
        text_c(x + w / 2, cy, s, f_sub, fill="#4a5568")
        cy += 17


def head(p, q, color):
    """Arrowhead at q, coming from direction p->q."""
    import math
    ang = math.atan2(q[1] - p[1], q[0] - p[0])
    L, Wd = 11, 6
    x, y = q
    pts = [(x, y),
           (x - L * math.cos(ang) + Wd * math.sin(ang), y - L * math.sin(ang) - Wd * math.cos(ang)),
           (x - L * math.cos(ang) - Wd * math.sin(ang), y - L * math.sin(ang) + Wd * math.cos(ang))]
    d.polygon([(px * S, py * S) for px, py in pts], fill=color)


def poly(points, color=ARROW, width=2, dashed=False, head_end=True, head_start=False):
    if dashed:
        for a, b in zip(points, points[1:]):
            _dash_line(a, b, color, width)
    else:
        d.line([(px * S, py * S) for px, py in points], fill=color, width=width * S)
    if head_end:
        head(points[-2], points[-1], color)
    if head_start:
        head(points[1], points[0], color)


def _dash_line(a, b, color, width, dash=8, gap=6):
    import math
    dist = math.hypot(b[0] - a[0], b[1] - a[1])
    n = max(1, int(dist // (dash + gap)))
    ux, uy = (b[0] - a[0]) / dist, (b[1] - a[1]) / dist
    t = 0.0
    while t < dist:
        t2 = min(t + dash, dist)
        d.line([( (a[0]+ux*t) * S, (a[1]+uy*t) * S), ((a[0]+ux*t2) * S, (a[1]+uy*t2) * S)],
               fill=color, width=width * S)
        t = t2 + gap


# ---------------- title ----------------
text_c(W / 2, 22, "Otto Voice — system architecture", f_title)

# ---------------- containers ----------------
# server container
rrect(110, 200, 430, 1020, "#e9f1fd", "#5b8def", width=2, radius=14)
text_l(126, 210, "Otto Voice server", f_cont, fill="#1f4c9c")
text_l(126, 230, "single Docker container, host network", f_sub, fill="#4a5568")

# agent/AI services container
rrect(990, 505, 390, 350, "#fdf0f0", "#d9777f", width=2, radius=14)
text_l(1006, 513, "Agent & AI services (HTTPS)", f_cont, fill="#9c2f3a")

# ---------------- pipeline boxes ----------------
PX, PW = 180, 300
box(PX, 80, PW, 80, "Voice Satellite",
    ["ESPHome Voice PE — mic + LED ring"], "#fdf3d7", "#d8a52f")

box(PX, 262, PW, 60, "Ingest",
    ["WS :8765 — hello, single-satellite gate"], "#ffffff", "#3b6fd4")

box(PX, 366, PW, 78, "RingBuffer + WakeWord",
    ["8 s rolling prebuffer · openWakeWord"], "#ffffff", "#3b6fd4")

box(PX, 488, PW, 62, "CaptureSession",
    ["silence / timeout end-pointing"], "#ffffff", "#3b6fd4")

box(PX, 592, PW, 138, "Orchestrator",
    ["state-machine driver", "voice-event builder", "conversation mode"],
    "#d6e6fb", "#2c5cc0")

box(PX, 780, PW, 64, "MediaServer",
    ["one-shot MP3 host — HTTP :8767"], "#ffffff", "#3b6fd4")

box(PX, 888, PW, 62, "Playback",
    ["pychromecast"], "#ffffff", "#3b6fd4")

box(PX, 1012, PW, 62, "Control API",
    ["REST + WS — :8766"], "#ffffff", "#3b6fd4")

box(PX, 1112, PW, 78, "Control Web Console",
    ["webadmin — logs + every parameter", "HTML + REST /api/* — :8768"],
    "#eafaf1", "#2f9e6e")

# ---------------- right-lane boxes ----------------
RX, RW = 1020, 330
box(RX, 545, RW, 64, "Gemini multimodal",
    ["audio understanding"], "#ffffff", "#c9606a")

box(RX, 648, RW, 80, "Agent Gateway",
    ["OpenClaw / Hermes", "selected by gateway_provider"], "#ffffff", "#c9606a")

box(RX, 762, RW, 76, "TTS backend",
    ["ElevenLabs / Gemini / Piper", "(Piper runs locally)"], "#ffffff", "#c9606a")

box(RX, 884, RW, 70, "Cast device",
    ["Chromecast / Google Nest"], "#e9f9ee", "#3f9e63")

box(RX, 1006, RW, 74, "Home Assistant",
    ["custom_components/otto_voice"], "#f3ecfc", "#8458c8")

box(RX, 1118, RW, 70, "Operator browser",
    ["logs + runtime parameters"], "#eafaf1", "#2f9e6e")

# ---------------- pipeline arrows ----------------
CXm = PX + PW / 2  # 330
poly([(CXm, 160), (CXm, 262)])
text_l(CXm + 12, 172, "(1) WS audio — PCM16-LE · 16 kHz · mono", f_lbl)

poly([(CXm, 322), (CXm, 366)])
text_l(CXm + 12, 333, "every accepted frame", f_lbl)

poly([(CXm, 444), (CXm, 488)])
text_l(CXm + 12, 455, "(2) wake hit → prebuffer + live frames", f_lbl)

poly([(CXm, 550), (CXm, 592)])
text_l(CXm + 12, 560, "(3) sealed audio clip", f_lbl)

poly([(CXm, 730), (CXm, 780)])
text_l(CXm + 12, 743, "(7) publish(MP3) → one-shot URL", f_lbl)

poly([(CXm, 844), (CXm, 888)])
text_l(CXm + 12, 849, "(8) play(device, url, volume)", f_lbl)

# ---------------- orchestrator <-> services (bidirectional elbows) ----------------
RE = PX + PW  # 480 right edge of pipeline

poly([(RE, 614), (660, 614), (660, 577), (RX, 577)], head_start=True)
text_l(RE + 14, 596, "(4) audio clip → understanding JSON", f_lbl)

poly([(RE, 660), (700, 660), (700, 688), (RX, 688)], head_start=True)
text_l(RE + 14, 642, "(5) voice event → reply text", f_lbl)

poly([(RE, 706), (740, 706), (740, 800), (RX, 800)], head_start=True)
text_l(RE + 14, 711, "(6) reply text → MP3 bytes", f_lbl)

# ---------------- cast loop ----------------
# playback -> cast (play_media)
poly([(RE, 919), (RX, 919)])
text_l(RE + 14, 899, "(10) play_media(url, content_type)", f_lbl)

# cast -> mediaserver (HTTP GET) — corridor below the red container
poly([(1040, 884), (1040, 868), (450, 868), (450, 844)])
text_l(540, 850, "(9) HTTP GET /media/<id>.mp3", f_lbl)

# ---------------- HA <-> Control API ----------------
poly([(RE, 1043), (RX, 1043)], head_start=True)
text_l(RE + 14, 1023, "REST /bootstrap /reload /control/* — WS /events", f_lbl)

# ---------------- Operator browser <-> Control Web Console ----------------
poly([(RE, 1151), (RX, 1151)], head_start=True)
text_l(RE + 14, 1131, "HTML + REST /api/* — WS /api/ws (logs + state)", f_lbl)

# ---------------- conversation-mode loop (dashed) ----------------
poly([(PX, 700), (146, 700), (146, 519), (PX, 519)], color=CONV, dashed=True)
text_l(126, 668, "(C)", f_lbl, fill=CONV)

# ---------------- legend ----------------
text_l(110, 1270, "(1)–(10): one voice turn end to end.", f_leg, fill="#4a5568")
text_l(110, 1292,
       "(C) conversation mode (dashed): when the gateway reply contains [VOICE_CONTINUE], the microphone",
       f_leg, fill="#4a5568")
text_l(110, 1312,
       "re-opens after cooldown without a new wake word (COOLDOWN → CAPTURING, bounded by max_consecutive_turns).",
       f_leg, fill="#4a5568")
text_l(110, 1346,
       "Control API (HA, :8766) and Control Web Console (operator, :8768) are control planes only — neither touches audio.",
       f_leg, fill="#4a5568")
text_l(110, 1368,
       "All boxes except the red container sit on the trusted LAN; agent & AI calls leave over HTTPS.",
       f_leg, fill="#4a5568")

img = img.resize((W, H), Image.LANCZOS)
out = pathlib.Path(__file__).resolve().parent / "architecture.png"
img.save(out, optimize=True)
print(f"saved {out}", img.size)
