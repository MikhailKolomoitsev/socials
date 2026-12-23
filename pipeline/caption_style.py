"""
Єдиний стиль тексту на відео — та сама мова, що й на обкладинці
(cover_generator._compose_cover): Montserrat ExtraBold, біле з теплим відтінком,
м'ятно-жовтий градієнт, риска, м'яка розмита тінь і затемнення індиго знизу.
Жодних коробок, обводок та емодзі.

Користуються: субтитри (transcriber), хук-підписи (hook_animation),
плашки монтажу (montage/art) і затемнення кадру (ffmpeg_processor, montage/render).
"""

import os
import uuid

from PIL import Image, ImageDraw, ImageFilter

from config import TMP_DIR
from pipeline.cover_generator import INK, _draw_spaced, _load_font, _wrap

W, H = 1080, 1920
MINT = (160, 240, 190)
YELLOW = (240, 220, 140)
WHITE = (250, 252, 247)

LEFT = 70                 # ліве поле — як у заголовка обкладинки
RIGHT = 150               # праворуч у Reels/TikTok іконки
CAPTION_Y = 1440          # верх підпису: одразу під субтитрами, над інтерфейсом платформ


def mix(t: float) -> tuple:
    """Колір градієнта м'ятний → жовтий, t = 0..1."""
    return tuple(round(a + (b - a) * t) for a, b in zip(MINT, YELLOW))


def ass_color(rgb: tuple) -> str:
    r, g, b = rgb
    return f"&H{b:02X}{g:02X}{r:02X}&"


def wrap_balanced(text: str, font, max_w: int) -> list:
    """Перенос без самотнього слова в останньому рядку: рядки приблизно рівні."""
    lines = _wrap(text, font, max_w)
    if len(lines) < 2:
        return lines
    n, w = len(lines), max_w
    while w > max_w * 0.5:
        w -= 20
        tighter = _wrap(text, font, w)
        if len(tighter) > n or any(font.getlength(ln) > max_w for ln in tighter):
            break
        lines = tighter
    return lines


def caption_image(text: str, kicker: str = "", size: int = 42, max_lines: int = 3,
                  width: int = W, left: int = LEFT, right: int = RIGHT) -> Image.Image:
    """Підпис як на обкладинці: (рубрика) + риска + фраза. Прозорий RGBA на всю ширину."""
    font, kfont = _load_font(size), _load_font(26)
    lines = wrap_balanced(text, font, width - left - right)
    while len(lines) > max_lines and size > 30:      # довга фраза — менший кегль, а не обрізаний текст
        size -= 4
        font = _load_font(size)
        lines = wrap_balanced(text, font, width - left - right)
    line_h = int(size * 1.2)
    kicker = (kicker or "").upper()
    y = 24
    rule_y = y + (46 if kicker else 0)
    text_y = rule_y + 22
    h = text_y + line_h * len(lines) + 40

    layer = Image.new("RGBA", (width, h), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (width, h), (0, 0, 0, 0))
    d, sd = ImageDraw.Draw(layer), ImageDraw.Draw(shadow)
    if kicker:
        _draw_spaced(sd, (left, y + 3), kicker, kfont, (0, 0, 0, 200), 3)
        _draw_spaced(d, (left, y), kicker, kfont, MINT + (255,), 3)
    for x in range(78):
        d.line([(left + x, rule_y), (left + x, rule_y + 5)], fill=mix(x / 77) + (255,))
    for i, line in enumerate(lines):
        ly = text_y + i * line_h
        sd.text((left, ly + 4), line, font=font, fill=(0, 0, 0, 220))
        d.text((left, ly), line, font=font, fill=WHITE + (255,))
    shadow = shadow.filter(ImageFilter.GaussianBlur(8))
    return Image.alpha_composite(shadow, layer)


def dim_png() -> str:
    """PNG 1080×1920 із м'яким затемненням знизу (як на обкладинці, але легшим).
    Малюється один раз і лежить у TMP_DIR."""
    path = os.path.join(TMP_DIR, "caption_dim_v1.png")
    if not os.path.exists(path):
        os.makedirs(TMP_DIR, exist_ok=True)
        top, full = 960, 1500
        img = Image.new("RGBA", (W, H), INK + (0,))
        d = ImageDraw.Draw(img)
        for y in range(top, H):
            t = min(1.0, (y - top) / (full - top))
            d.line([(0, y), (W, y)], fill=INK + (int(165 * t * t * (3 - 2 * t)),))
        tmp = f"{path}.{uuid.uuid4().hex}.png"
        img.save(tmp)
        os.replace(tmp, path)
    return path
