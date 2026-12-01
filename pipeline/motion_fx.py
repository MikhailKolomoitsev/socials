"""
Динамічні ефекти на кадр у "гарячих" моментах відео: punch-in (різке
наближення), шейк, білий спалах, RGB-глітч, whip-змазування.

GPT-4o читає транскрипт із таймкодами й обирає 3-6 емоційних/ключових фраз та
тип ефекту для кожної. Ефекти рахуються ОДНИМ ffmpeg-фільтром лише на кадр
відео (до вставок, хуків і субтитрів — текст лишається нерухомим). Будь-яка
помилка → None, відео обробляється без ефектів.
"""

import json
import logging
import re

from config import OPENAI_API_KEY, MOTION_FX_ENABLED
from pipeline.broll import _locate

logger = logging.getLogger(__name__)

MAX_FX = 6
MIN_GAP = 6.0          # мінімум між ефектами
START_MARGIN = 2.0     # перші секунди без ефектів
END_MARGIN = 1.5
AVOID_PAD = 1.2        # відступ від появи хуків / вставок

TYPES = {"punch": 0.45, "shake": 0.2, "flash": 0.12, "glitch": 0.1, "whip": 0.13}
DURATION = {"punch": 0.45, "shake": 0.5, "flash": 0.16, "glitch": 0.25, "whip": 0.35}

_SYSTEM = """\
Ти відеомонтажер коротких вертикальних відео (психологія, стосунки, ріст).
Вибери 3-6 моментів, де динамічний ефект утримає увагу: сильна теза, емоційний
злам, несподіваний поворот, кульмінація, вдала цитата, перехід до нової думки.
НЕ перші 2 секунди й не фінальні 2 секунди; ефекти розкидай по всьому відео,
між ними щонайменше 6 секунд.

Типи: punch (різке наближення — для сильної тези; найчастіший), shake
(дрижання — емоція, напруга), flash (білий спалах — стик думок), glitch
(RGB-збій — рідко, тривожний/різкий момент), whip (змазування — перехід до
нової думки). Чергуй типи, не став один і той самий підряд.

Поверни ТІЛЬКИ валідний JSON (без markdown):
{"fx": [{"phrase": "...", "type": "punch"}]}
phrase — 1-4 слова ТОЧНО як у транскрипті; ефект стартує на початку цієї фрази.
"""


def _timed_text(word_tuples: list) -> str:
    lines, bucket, b0 = [], [], None
    for word, start, _e in word_tuples:
        if b0 is None:
            b0 = start
        bucket.append(word)
        if start - b0 >= 3.0:
            lines.append((b0, " ".join(bucket)))
            bucket, b0 = [], None
    if bucket:
        lines.append((b0, " ".join(bucket)))
    return "\n".join(f"[{int(t) // 60}:{int(t) % 60:02d}] {x}" for t, x in lines)


def _plan(word_tuples: list, duration: float, avoid: list) -> list:
    if not OPENAI_API_KEY or not word_tuples:
        return []
    from openai import OpenAI
    client = OpenAI(api_key=OPENAI_API_KEY)
    resp = client.chat.completions.create(
        model="gpt-4o",
        messages=[
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": f"Транскрипція з таймкодами:\n\n{_timed_text(word_tuples)}"},
        ],
        temperature=0.7,
        response_format={"type": "json_object"},
    )
    items = json.loads(resp.choices[0].message.content).get("fx", [])
    cand = []
    for it in items:
        typ = str(it.get("type", "")).lower()
        if typ not in TYPES:
            continue
        t = _locate(str(it.get("phrase", "")), word_tuples)
        if t is not None:
            cand.append({"t": t, "type": typ})
    cand.sort(key=lambda x: x["t"])
    chosen = []
    for c in cand:
        d = DURATION[c["type"]]
        if c["t"] < START_MARGIN or c["t"] + d > duration - END_MARGIN:
            continue
        if chosen and c["t"] - chosen[-1]["t"] < MIN_GAP:
            continue
        if any(a - AVOID_PAD < c["t"] + d and c["t"] < b + AVOID_PAD for a, b in avoid):
            continue
        chosen.append(c)
    return chosen[:MAX_FX]


def _vf(fx: list, w: int, h: int) -> str:
    """Список ефектів → один ffmpeg-фільтр (рядок для ланцюжка -vf)."""
    zoom, dx, dy, post = [], [], [], []
    for e in fx:
        t0, d = e["t"], DURATION[e["type"]]
        t1 = t0 + d
        u = f"(t-{t0:.3f})/{d}"
        win = f"between(t,{t0:.3f},{t1:.3f})"
        env = f"sin(PI*{u})"
        if e["type"] == "punch":
            zoom.append(f"{win}*0.11*{env}")
        elif e["type"] == "shake":
            zoom.append(f"{win}*0.06")
            dx.append(f"{win}*{env}*16*sin(2*PI*16*t)")
            dy.append(f"{win}*{env}*12*sin(2*PI*21*t+1)")
        elif e["type"] == "whip":
            zoom.append(f"{win}*0.08")
            dx.append(f"{win}*{env}*34*sin(PI*{u}*2)")
            post.append(f"gblur=sigma=14:steps=1:enable='{win}'")
        elif e["type"] == "flash":
            post.append(f"drawbox=x=0:y=0:w=iw:h=ih:color=white@0.55:t=fill:enable='{win}'")
        elif e["type"] == "glitch":
            post.append(f"rgbashift=rh=-10:bh=10:gv=4:enable='{win}'")
    chain = []
    if zoom:
        z = "1+" + "+".join(zoom)
        sx = "+".join(dx) or "0"
        sy = "+".join(dy) or "0"
        chain.append(f"scale=w='{w}*({z})':h='{h}*({z})':eval=frame")
        chain.append(f"crop={w}:{h}:x='(iw-{w})/2+({sx})':y='(ih-{h})/2+({sy})'")
    chain += post
    return ",".join(chain)


def build_motion_fx(word_tuples: list, duration: float, size: tuple = (1080, 1920),
                    hook_overlay: list = None, broll: list = None):
    """Повертає ffmpeg-фільтр ефектів (str) або None."""
    if not MOTION_FX_ENABLED:
        return None
    try:
        avoid = [(b["start"], b["start"] + b["duration"]) for b in broll or []]
        avoid += [(o["start"], o["start"] + 1.0) for o in hook_overlay or []]
        fx = _plan(word_tuples, duration, avoid)
        if not fx:
            return None
        logger.info("Motion FX: " + ", ".join(f"{e['type']}@{e['t']:.1f}s" for e in fx))
        return _vf(fx, *size)
    except Exception as e:
        logger.warning(f"Motion FX пропущено: {e}")
        return None
