"""Pillow-малювання для режиму «Монтаж»: плашки-підписи та кодові вставки
(титул з чакрами, неонові хвилі з лічильником Гц, картка «Важливо», фінал)."""

from pipeline import cancel
import math
import os
import random
import subprocess
import uuid

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from config import TMP_DIR
from pipeline.caption_style import caption_image

W, H, FPS = 1080, 1920, 30
FONT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "assets", "fonts", "font.ttf")

# Кольори семи чакр: від кореневої до тім'яної
CHAKRA = [(230, 57, 70), (244, 140, 40), (252, 211, 60), (60, 208, 88),
          (62, 170, 255), (92, 80, 230), (160, 90, 230)]


def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT_PATH, size)


def _wrap(draw, text: str, f, max_w: int) -> list:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = f"{cur} {w}".strip()
        if draw.textlength(t, font=f) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def make_plate(kicker: str, text: str) -> str:
    """Плашка-підпис (RGBA PNG на всю ширину кадру) у стилі обкладинки: рубрика,
    риска, фраза — без коробки. Повертає шлях до PNG."""
    path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_plate.png")
    caption_image(text, kicker).save(path)
    return path


# ── Кодові вставки ───────────────────────────────────────────────────────────

def _stars(seed: int = 7) -> Image.Image:
    rnd = random.Random(seed)
    img = Image.new("RGB", (W, H))
    top, bot = (14, 8, 34), (30, 12, 56)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
    for _ in range(140):
        x, y, r = rnd.randrange(W), rnd.randrange(H), rnd.choice([1, 1, 2])
        a = rnd.randint(110, 255)
        d.ellipse((x - r, y - r, x + r, y + r), fill=(a, a, min(255, a + 20)))
    return img


def _glow(base: Image.Image, layer: Image.Image, radius: int = 14) -> Image.Image:
    g = layer.filter(ImageFilter.GaussianBlur(radius))
    base = Image.alpha_composite(base.convert("RGBA"), g)
    return Image.alpha_composite(base, layer)


def _center_text(d, text, f, y, fill, max_w=940, line_h=None):
    lines = _wrap(d, text, f, max_w)
    line_h = line_h or int(f.size * 1.25)
    for i, l in enumerate(lines):
        w = d.textlength(l, font=f)
        d.text(((W - w) / 2, y + i * line_h), l, font=f, fill=fill)
    return y + len(lines) * line_h


def _center_text_left(d, text, f, y, fill, x=70, max_w=940):
    for i, l in enumerate(_wrap(d, text, f, max_w)):
        d.text((x, y + i * int(f.size * 1.25)), l, font=f, fill=fill)


def _ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1 - (1 - x) ** 3


def _title_frame(bg, text, sub, t, dur):
    img = bg.convert("RGBA")
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    cx, base_y, gap = W // 2, 1380, 150
    d.line([(cx, 520), (cx, base_y)], fill=(255, 255, 255, 40), width=3)
    for i, col in enumerate(CHAKRA[:4]):            # 4 нижні чакри загоряються знизу вгору
        on = _ease((t - 0.25 - i * 0.28) / 0.35)
        y = base_y - i * gap
        r = int(22 + 8 * on)
        if on > 0:
            d.ellipse((cx - r, y - r, cx + r, y + r), fill=col + (int(255 * on),))
            d.ellipse((cx - r - 16, y - r - 16, cx + r + 16, y + r + 16), outline=col + (int(120 * on),), width=3)
    img = _glow(img, layer, 16)
    a = _ease((t - 0.1) / 0.5)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    _center_text(od, text.upper(), font(78), 250 - int(30 * (1 - a)), (255, 255, 255, int(255 * a)))
    if sub:
        _center_text(od, sub, font(36), 1560, (200, 195, 230, int(200 * _ease((t - 0.9) / 0.5))))
    return Image.alpha_composite(img, ov).convert("RGB")


def _waves_frame(bg, kicker, text, t, dur):
    img = bg.convert("RGBA")
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    cy = 760
    for i, col in enumerate(CHAKRA):
        amp = 46 + 8 * math.sin(t * 2 + i)
        pts = []
        for x in range(0, W + 8, 8):
            y = cy + (i - 3) * 78 + amp * math.sin(x / 95.0 + t * 3.2 + i * 0.7)
            pts.append((x, y))
        d.line(pts, fill=col + (255,), width=6, joint="curve")
    sx = int((t / dur) * (W - 160)) + 80
    d.line([(sx, 380), (sx, 1140)], fill=(255, 255, 255, 140), width=3)
    img = _glow(img, layer, 12)
    od = ImageDraw.Draw(img)
    hz = 40 + 60 * _ease(t / dur) + 3.1 * math.sin(t * 9)
    od.text((W // 2 - od.textlength(f"{hz:05.1f} Hz", font=font(96)) / 2, 180), f"{hz:05.1f} Hz",
            font=font(96), fill=(255, 255, 255, 255))
    a = _ease((t - 0.3) / 0.4)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ovd = ImageDraw.Draw(ov)
    ovd.text((70, 1330), (kicker or "").upper(), font=font(30), fill=CHAKRA[5] + (int(255 * a),))
    _center_text_left(ovd, text, font(64), 1380, (255, 255, 255, int(255 * a)), x=70)
    return Image.alpha_composite(img, ov).convert("RGB")


def _note_frame(bg, kicker, text, sub, t, dur):
    img = bg.convert("RGBA")
    a = _ease(t / 0.45)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    top = 640 + int(40 * (1 - a))
    d.rounded_rectangle((70, top, W - 70, top + 620), 36, fill=(24, 20, 34, int(235 * a)))
    d.rounded_rectangle((70, top, W - 70, top + 8), 4, fill=CHAKRA[3] + (int(255 * a),))
    d.text((120, top + 50), (kicker or "ВАЖЛИВО").upper(), font=font(34), fill=CHAKRA[2] + (int(255 * a),))
    y = top + 120
    for l in _wrap(d, text, font(70), W - 240):
        d.text((120, y), l, font=font(70), fill=(255, 255, 255, int(255 * a)))
        y += 86
    if sub:
        sa = _ease((t - 0.5) / 0.5)
        for l in _wrap(d, sub, font(40), W - 240):
            d.text((120, y + 24), l, font=font(40), fill=(205, 200, 225, int(255 * sa)))
            y += 52
    return Image.alpha_composite(img, ov).convert("RGB")


def _outro_frame(bg, text, handle, t, dur):
    img = bg.convert("RGBA")
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    n = len(CHAKRA)
    for i, col in enumerate(CHAKRA):
        on = _ease((t - 0.1 - i * 0.12) / 0.3)
        x = int(W / 2 + (i - (n - 1) / 2) * 92)
        r = int(12 + 6 * on)
        d.ellipse((x - r, 900 - r, x + r, 900 + r), fill=col + (int(255 * on),))
    img = _glow(img, layer, 12)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    a = _ease((t - 0.6) / 0.5)
    y = _center_text(od, text, font(66), 1010, (255, 255, 255, int(255 * a)))
    if handle:
        _center_text(od, handle, font(58), y + 20, (190, 160, 255, int(255 * _ease((t - 1.0) / 0.5))))
    return Image.alpha_composite(img, ov).convert("RGB")


def render_generated(kind: str, spec: dict, dur: float, out_path: str) -> None:
    """Малює кадри вставки й стрімить їх у ffmpeg (rawvideo через stdin)."""
    bg = _stars(seed=sum(map(ord, kind)) % 100)
    n = int(dur * FPS)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "16", "-pix_fmt", "yuv420p", out_path]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i in range(n):
            try:
                cancel.check()
            except cancel.Cancelled:
                p.kill()
                p.wait()
                if os.path.exists(out_path):
                    os.remove(out_path)
                raise
            t = i / FPS
            if kind == "title":
                fr = _title_frame(bg, spec.get("text", ""), spec.get("sub", ""), t, dur)
            elif kind == "waves":
                fr = _waves_frame(bg, spec.get("kicker", ""), spec.get("text", ""), t, dur)
            elif kind == "note":
                fr = _note_frame(bg, spec.get("kicker", ""), spec.get("text", ""), spec.get("sub", ""), t, dur)
            else:
                fr = _outro_frame(bg, spec.get("text", ""), spec.get("handle", ""), t, dur)
            p.stdin.write(fr.tobytes())
        p.stdin.close()
        err = p.stderr.read().decode()
        if p.wait() != 0:
            raise RuntimeError(f"ffmpeg ({kind}): {err[-400:]}")
    finally:
        if p.poll() is None:
            p.kill()
