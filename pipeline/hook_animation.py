"""
Анімовані хук-картки поверх відео: одна коротка фраза (без підписів-ярликів).

Три хуки на відео:
  1. на самому початку — головна думка відео;
  2. приблизно на 10-й секунді — наступна важлива теза;
  3. наприкінці відео — висновок.
На картці лише сама думка, без слів "головна думка"/"важливо"/"висновок".
Кожен показується HOOK_DURATION секунд. Якщо відео коротке, зайві хуки
пропускаються (щоб картки не накладались одна на одну).

Як працює:
  1. GPT читає транскрипт із таймкодами й повертає для кожного хука фразу до 7 слів — ТІЛЬКИ те, що
     спікер справді каже, мовою транскрипції.
  2. Pillow малює покадрово лише область картки (не весь кадр 1080×1920) у PNG
     з прозорістю.
  3. ffmpeg_processor.burn_subtitles накладає кожну послідовність у свій
     момент (-itsoffset) в тому ж проході, що й субтитри.

Будь-яка помилка НЕ валить пайплайн: build_hook_overlay повертає None, і відео
обробляється як раніше, без хуків.
"""

import json
import logging
import os
import shutil
import uuid

from PIL import Image, ImageDraw

from config import TMP_DIR, OPENAI_API_KEY
from pipeline.broll import _locate
from pipeline.cover_generator import _load_font, _wrap

logger = logging.getLogger(__name__)

HOOK_FPS = 30
HOOK_DURATION = 4.0           # секунд на один хук
MIDDLE_HOOK_AT = 10.0         # другий хук — приблизно на 10-й секунді
END_MARGIN = 0.5              # кінцевий хук закінчується за стільки секунд до кінця
MIN_GAP = 1.0                 # мінімальна пауза між двома хуками

CARD_W = 940
CARD_X = (1080 - CARD_W) // 2
CARD_Y = 1450                 # нижня частина кадру, під субтитрами (вони закінчуються ~y=1360-1420)
PAD = 36
TEXT_SIZE = 58

CARD_BG = (6, 12, 34, 225)
WHITE = (255, 255, 255)

FADE = 0.15                   # м'яка поява/зникнення, с

# ── Планування (GPT) ──────────────────────────────────────────────────────────

_PLAN_SYSTEM = f"""\
Ти робиш короткі анімовані "хуки" для вертикального відео (психологія,
гіпнотерапія, особистісний ріст). Кожен хук — коротка фраза.

Поверни ТІЛЬКИ валідний JSON (без markdown):
{{"hooks": [{{"text": "...", "phrase": "..."}}, {{"text": "...", "phrase": "..."}}, {{"text": "...", "phrase": "..."}}]}}

Рівно 3 хуки, по порядку. Картка з'являється В ТОЙ МОМЕНТ, коли спікер це
каже, тож текст має збігатися з тим, що звучить саме тоді. Транскрипція
розбита на три ЧАСТИНИ — кожен хук бери СУВОРО з відповідної частини:
1. ЧАСТИНА 1 (початок) — головна думка, яку там озвучує спікер.
2. ЧАСТИНА 2 (середина) — важлива окрема теза звідти.
3. ЧАСТИНА 3 (кінець) — висновок звідти.

Правила:
- Мова — та сама, що в транскрипції.
- text: максимум 7 слів (до 45 символів), без крапки в кінці, стисло й
  зачіпко. Використовуй слова самого спікера (скорочуй, не перефразовуй
  своїми словами). НІЧОГО не вигадуй — лише те, що сказав спікер у цьому
  місці.
- phrase: 3-6 слів ПІДРЯД, дослівно скопійованих із транскрипції з того місця,
  де спікер каже цю думку (потрібно, щоб знайти точний момент).
"""


def _timed_text(word_tuples, segments, transcript: str) -> str:
    """Транскрипт із позначками часу ([0:10] текст…) — щоб GPT знав, що звучить
    приблизно на 10-й секунді. Фолбек: сегменти, далі — звичайний текст."""
    lines = []
    if word_tuples:
        bucket, bucket_start = [], None
        for word, start, _end in word_tuples:
            if bucket_start is None:
                bucket_start = start
            bucket.append(word)
            if start - bucket_start >= 5.0:
                lines.append((bucket_start, " ".join(bucket)))
                bucket, bucket_start = [], None
        if bucket:
            lines.append((bucket_start, " ".join(bucket)))
    else:
        for seg in segments or []:
            get = (lambda k: seg.get(k)) if isinstance(seg, dict) else (lambda k: getattr(seg, k, None))
            text = (get("text") or "").strip()
            if text:
                lines.append((get("start") or 0, text))
    if not lines:
        return transcript
    return "\n".join(f"[{int(t) // 60}:{int(t) % 60:02d}] {text}" for t, text in lines)


def _sections_text(word_tuples, segments, transcript: str) -> str:
    """Транскрипт у трьох частинах (початок ≤10 с / середина / останні ~15 с), щоб
    кожен хук брався з правильного місця. Без пословних таймкодів — один блок."""
    if not word_tuples:
        return _timed_text(word_tuples, segments, transcript)
    end = word_tuples[-1][2]
    mid_lo, last_lo = 12.0, max(12.0, end - 15.0)
    parts = [
        ("ЧАСТИНА 1 (початок)", [t for t in word_tuples if t[1] < 10.0]),
        ("ЧАСТИНА 2 (середина)", [t for t in word_tuples if mid_lo <= t[1] < last_lo]),
        ("ЧАСТИНА 3 (кінець)", [t for t in word_tuples if t[1] >= last_lo]),
    ]
    out = []
    for title, ws in parts:
        if ws:
            out.append(f"=== {title} ===\n{_timed_text(ws, None, '')}")
    return "\n\n".join(out)


def _plan_hooks(timed_transcript: str, word_tuples=None):
    """Повертає список із до 3 dict {"text", "anchor"} або None.
    anchor — початок фрази, яку спікер каже в цей момент (секунди) або None."""
    if not OPENAI_API_KEY:
        return None

    from openai import OpenAI
    client = OpenAI(api_key=OPENAI_API_KEY)
    resp = client.chat.completions.create(
        model="gpt-4o",
        messages=[
            {"role": "system", "content": _PLAN_SYSTEM},
            {"role": "user", "content": f"Транскрипція з таймкодами:\n\n{timed_transcript[:5000]}"},
        ],
        temperature=0.4,
        max_tokens=300,
        response_format={"type": "json_object"},
    )
    data = json.loads(resp.choices[0].message.content)
    hooks = []
    for h in (data.get("hooks") or [])[:3]:
        text = str(h.get("text") or "").strip().rstrip(".")
        if text:
            phrase = str(h.get("phrase") or "").strip()
            anchor = _locate(phrase, word_tuples) if (phrase and word_tuples) else None
            hooks.append({"text": text, "anchor": anchor})
    return hooks or None




def _schedule(duration: float, hooks: list) -> list:
    """[(індекс_хука, початок_у_секундах)] — без накладань. Початок прив'язаний до
    моменту, коли спікер каже цю думку (anchor); якщо його не знайдено — старі
    фіксовані позиції (0 с / 10 с / кінець)."""
    last_start = duration - END_MARGIN - HOOK_DURATION
    fixed = [0.0, MIDDLE_HOOK_AT, last_start]
    slots = []
    prev_end = -MIN_GAP
    for idx, h in enumerate(hooks[:3]):
        anchor = h.get("anchor")
        if anchor is None:
            start = fixed[idx]
        else:
            start = max(0.0, anchor - ANCHOR_LEAD)
            if idx == 0 and start > 12.0:     # головна думка має бути на початку
                start = 0.0
            start = min(start, last_start)    # не вилазити за кінець
        if start < 0 or start + HOOK_DURATION > duration:
            continue
        if start < prev_end + MIN_GAP:
            continue
        slots.append((idx, start))
        prev_end = start + HOOK_DURATION
    return slots


# ── Рендер ────────────────────────────────────────────────────────────────────





def _progress(t: float, window: tuple) -> float:
    return (t - window[0]) / (window[1] - window[0])


def _scale_alpha(img: Image.Image, factor: float) -> Image.Image:
    if factor >= 0.999:
        return img
    a = img.getchannel("A").point(lambda v: int(v * factor))
    out = img.copy()
    out.putalpha(a)
    return out




class _Hook:
    """Розкладка й статична картка одного хука — рахується один раз."""

    def __init__(self, text: str):
        text_font = _load_font(TEXT_SIZE)
        lines = _wrap(text, text_font, CARD_W - 2 * PAD)[:3]
        line_h = TEXT_SIZE + 10
        self.card_h = 2 * PAD + len(lines) * line_h

        # Фон картки — у 2× і зменшення (згладжені краї; Pillow не вміє AA для фігур)
        s = 2
        big = Image.new("RGBA", (CARD_W * s, self.card_h * s), (0, 0, 0, 0))
        ImageDraw.Draw(big).rounded_rectangle(
            [0, 0, CARD_W * s - 1, self.card_h * s - 1], radius=36 * s, fill=CARD_BG,
        )
        self.base = big.resize((CARD_W, self.card_h), Image.LANCZOS)
        d = ImageDraw.Draw(self.base)
        for i, line in enumerate(lines):
            x = (CARD_W - d.textlength(line, font=text_font)) / 2
            d.text((x, PAD + i * line_h), line, font=text_font, fill=WHITE + (255,))

    def frame(self, t: float) -> Image.Image:
        """Кадр у момент t (секунди від початку хука): м'яка поява й зникнення."""
        alpha = min(_progress(t, (0.0, FADE)), _progress(HOOK_DURATION - t, (0.0, FADE)))
        return _scale_alpha(self.base.copy(), alpha)


def render_hook(text: str, out_dir: str) -> int:
    """Рендерить PNG-послідовність f0000.png… в out_dir. Повертає кількість кадрів."""
    hook = _Hook(text)
    total = int(HOOK_DURATION * HOOK_FPS)
    for n in range(total):
        hook.frame(n / HOOK_FPS).save(os.path.join(out_dir, f"f{n:04d}.png"), compress_level=1)
    return total


# ── Публічне API ──────────────────────────────────────────────────────────────

def build_hook_overlay(transcript: str, word_tuples, segments, duration: float):
    """
    Повертає список dict для ffmpeg_processor.burn_subtitles(hook_overlay=...):
      [{"pattern": ".../f%04d.png", "fps": 30, "x": ..., "y": ..., "start": 0.0, "dir": ...}, ...]
    або None (немає транскрипції/ключа, GPT не дав плану, помилка рендера).
    Після використання викликач ОБОВ'ЯЗКОВО викликає cleanup_hook_overlay.
    """
    if not transcript or not transcript.strip():
        return None

    overlays = []
    try:
        hooks = _plan_hooks(_sections_text(word_tuples, segments, transcript), word_tuples)
        if not hooks:
            return None
        for idx, start in _schedule(duration, hooks):
            h = hooks[idx]
            logger.info(f"Hook {idx + 1} @ {start:.1f}s: «{h['text']}»")
            out_dir = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_hook{idx + 1}")
            os.makedirs(out_dir, exist_ok=True)
            overlays.append({
                "pattern": os.path.join(out_dir, "f%04d.png"),
                "fps": HOOK_FPS, "x": CARD_X, "y": CARD_Y, "start": start, "dir": out_dir,
            })
            render_hook(h["text"], out_dir)
        return overlays or None
    except Exception as e:
        logger.warning(f"Hook-анімацію пропущено ({e})", exc_info=True)
        cleanup_hook_overlay(overlays)
        return None


def cleanup_hook_overlay(overlays) -> None:
    for o in overlays or []:
        shutil.rmtree(o["dir"], ignore_errors=True)
