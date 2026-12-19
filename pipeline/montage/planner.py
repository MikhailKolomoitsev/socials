"""GPT-4o складає план монтажу: дивиться на кадри кліпів і читає інструкцію."""

from pipeline import cancel
import base64
import json
import logging
import os
import subprocess

from config import OPENAI_API_KEY, TMP_DIR

logger = logging.getLogger(__name__)

DEFAULT_INSTRUCTION = (
    "Автомонтаж без інструкції: зроби динамічний ролик 25–45 секунд з усіх кліпів, "
    "у логічному порядку (від загального до деталей, від початку до кінця). Звук кліпів "
    "вимкни — озвучку я запишу окремо. Мова підписів — українська. Підписів небагато: "
    "лише ключові моменти. Додай стильний титульний екран на початку й коротку фінальну "
    "картку із закликом."
)

SYSTEM = """\
Ти монтажер коротких вертикальних відео (1080×1920) для Instagram/TikTok/Shorts.
Тобі дають: нумеровані кліпи (назва, тривалість, орієнтація, 2 кадри) та
інструкцію автора (може бути порожня — тоді авто-режим). Склади ПЛАН монтажу.

Поверни ТІЛЬКИ валідний JSON (без markdown):
{
 "language": "uk" або "ru",          // мова всіх підписів (з інструкції; за замовчуванням uk)
 "keep_audio": false,                 // true ЛИШЕ якщо автор просить залишити звук/мову з кліпів
 "keep_original": false,              // true, якщо автор просить ЗБЕРЕГТИ оригінальне відео (його тривалість і звук) і лише додати підписи/анімації/переходи
 "subtitles": false,                  // true, якщо автор просить субтитри (текст сказаного з відео)
 "illustrations": true,               // анімовані картинки-вставки на ключові думки мовлення; false лише якщо автор просить без них
 "zoom": true,                        // короткий наїзд камери (~0.5 с) у моменти яскравих субтитрів; false лише якщо автор просить без зуму
 "scenes": [ ... ]
}

Типи сцен (поле "type"):
- "clip":  {"type":"clip","clip":N,"start":сек,"duration":сек,"plate":{"kicker":"02 · ДІАГНОСТИКА","text":"Де перевантаження"}|null,"transition":"zoom|flash|slide|circle|fade|wipe"}
- "split": {"type":"split","top":{"clip":N,"start":0,"label":"ДЕНЬ"},"bottom":{"clip":M,"start":0,"label":"НІЧ"},"duration":сек,"transition":"..."} — два кліпи один над одним для порівняння
- "title": {"type":"title","text":"ЗАГОЛОВОК","sub":"діагностика · меридіани · частоти","duration":3.2} — титульний екран з чакрами, лише на самому початку
- "waves": {"type":"waves","kicker":"03 · ЧАСТОТИ","text":"Підбір індивідуальних частот","duration":2.6,"transition":"..."} — неонові хвилі + лічильник Гц; для тем про частоти/енергію/вібрації
- "note":  {"type":"note","kicker":"ВАЖЛИВО","text":"Головна теза","sub":"пояснення","duration":3.2,"transition":"..."} — картка з тезою/застереженням
- "ai":    {"type":"ai","prompt":"English scene prompt for an image generator, no text, no faces","duration":2.2,"plate":null,"transition":"..."} — згенерована ілюстрація (не більше 2 на ролик, лише коли справді допомагає темі)
- "outro": {"type":"outro","text":"Хочеш спробувати? Пиши","handle":"@нік","duration":3.2,"transition":"fade"} — фінал; handle бери ЛИШЕ з інструкції, інакше порожній

РЕЖИМ keep_original (довге відео з мовою автора — не скорочуй його!):
- keep_audio=true; scenes — ТІЛЬКИ "clip", по порядку кліпів, що разом покривають кожен кліп ПОВНІСТЮ (без пропусків, start ігноруй).
- Кожна сцена 8–16 с (duration). plate — ключова теза саме цього шматка, що передає ідею з інструкції
  (до 6 слів, мовою language, приблизно в кожній другій–третій сцені, решта null). Переходи різні.
- Жодних title/outro/ai/waves/note, якщо автор їх не просив. subtitles=true, якщо просять субтитри.
- Опис змісту в інструкції («ми ведемо…», «це відео про…») — це ІДЕЯ, яку треба передати плашками-тезами,
  ілюстраціями й субтитрами, а не текст для озвучки. Плашки — короткі тези з цієї ідеї, по порядку розповіді.

Правила:
- Якщо автор називає тривалість («1,5–2 хвилини», «збережи тривалість») — слідуй їй, а обмеження 25–50 с нижче НЕ діють; clip-сцена може тривати до 20 с.
- Використай усі кліпи (або свідомо пропусти слабкі). start+duration не більше тривалості кліпу.
- Тривалість сцен clip: 1.8–4.5 с; загалом 25–50 с, якщо автор не просить інакше.
- Плашки (plate) — рідко: не більше однієї на дві сцени; kicker — «НН · РУБРИКА» (нумерація 01, 02…) або порожній; text — коротка теза до 6 слів. Автор може попросити без підписів — тоді plate скрізь null.
- Переходи чергуй (zoom, flash, slide, circle, fade, wipe), не повторюй той самий підряд.
- Дотримуйся порядку й побажань з інструкції. Підписи пиши мовою language, грамотно.
"""


def _frames_b64(path: str, duration: float) -> list:
    out = []
    for frac in (0.25, 0.65):
        jpg = os.path.join(TMP_DIR, f"{os.urandom(6).hex()}_f.jpg")
        cancel.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{max(0.0, duration * frac):.2f}",
                        "-i", path, "-frames:v", "1", "-vf", "scale=360:-2", jpg], capture_output=True)
        if os.path.exists(jpg):
            with open(jpg, "rb") as f:
                out.append(base64.b64encode(f.read()).decode())
            os.remove(jpg)
    return out


def plan_montage(clips: list, instruction: str, prev_plan: dict = None, voice: dict = None) -> dict:
    """clips: [{"idx","name","path","info"}]. Повертає нормалізований план."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY не задано")
    from openai import OpenAI
    client = OpenAI(api_key=OPENAI_API_KEY)

    desc = []
    for c in clips:
        i = c["info"]
        orient = "вертикальний" if i["height"] > i["width"] else "горизонтальний"
        desc.append(f"Кліп {c['idx']}: «{c['name']}», {i['duration']:.1f} с, {orient}"
                    f"{', є звук' if i['has_audio'] else ''}")
    text = "Кліпи:\n" + "\n".join(desc) + f"\n\nІнструкція автора:\n{(instruction or '').strip() or DEFAULT_INSTRUCTION}"
    if prev_plan:
        text += ("\n\nПОПЕРЕДНІЙ ПЛАН (автор просить його ПРАВИТИ згідно з інструкцією вище; "
                 "решту лиши як є):\n" + json.dumps(prev_plan, ensure_ascii=False))
    if voice:
        timed = "\n".join(f"{p['start']:.1f} с: {p['text']}" for p in voice["phrases"])
        text += (f"\n\nЄ ОЗВУЧКА автора ({voice['duration']:.1f} с), вона буде звуком ролика:\n{timed}\n"
                 f"Сума тривалостей сцен має бути приблизно {voice['duration'] + 1.5:.0f} с. Порядок і сцени "
                 "підбирай під те, що саме звучить у цей момент. Підписів дуже мало (не дублюй озвучку). "
                 "language — мова озвучки.")
    content = [{"type": "text", "text": text}]
    for c in clips:
        for b in _frames_b64(c["path"], c["info"]["duration"]):
            content.append({"type": "text", "text": f"Кадр кліпу {c['idx']}:"})
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}", "detail": "low"}})

    resp = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}],
        temperature=0.6,
        response_format={"type": "json_object"},
    )
    plan = json.loads(resp.choices[0].message.content)
    return normalize(plan, clips)


def normalize(plan: dict, clips: list) -> dict:
    """Перевіряє/виправляє план: існуючі кліпи, межі, тривалості, ліміти."""
    if plan.get("keep_original"):
        return _normalize_full(plan, clips)
    by_idx = {c["idx"]: c for c in clips}
    scenes, ai_count = [], 0

    def plate_of(s):
        p = s.get("plate")
        return p if isinstance(p, dict) and p.get("text") else None

    for s in plan.get("scenes", []):
        t = s.get("type")
        try:
            if t == "clip":
                c = by_idx.get(s.get("clip"))
                if not c:
                    continue
                avail = c["info"]["duration"]
                dur = max(1.4, min(float(s.get("duration", 3)), 20.0, avail))
                start = max(0.0, min(float(s.get("start", 0)), max(0.0, avail - dur)))
                scenes.append({"type": "clip", "clip": c["idx"], "start": round(start, 2), "duration": round(dur, 2),
                               "plate": plate_of(s), "transition": s.get("transition", "fade")})
            elif t == "split":
                halves = {}
                for k in ("top", "bottom"):
                    h = s.get(k) or {}
                    if h.get("clip") not in by_idx:
                        raise ValueError("split: невідомий кліп")
                    halves[k] = {"clip": h["clip"], "start": max(0.0, float(h.get("start", 0))), "label": h.get("label", "")}
                dur = min(float(s.get("duration", 3)), 5.0,
                          *[by_idx[halves[k]["clip"]]["info"]["duration"] - halves[k]["start"] for k in halves])
                if dur < 1.2:
                    continue
                scenes.append({"type": "split", **halves, "duration": round(dur, 2), "transition": s.get("transition", "slide")})
            elif t in ("title", "waves", "note", "outro"):
                d = {"title": 3.2, "waves": 2.6, "note": 3.2, "outro": 3.2}[t]
                scenes.append({"type": t, "text": str(s.get("text", ""))[:90], "sub": str(s.get("sub", ""))[:110],
                               "kicker": str(s.get("kicker", ""))[:40], "handle": str(s.get("handle", ""))[:40],
                               "duration": max(1.8, min(float(s.get("duration", d)), 5.0)),
                               "transition": s.get("transition", "fade")})
            elif t == "ai":
                if ai_count >= 2 or not s.get("prompt"):
                    continue
                ai_count += 1
                scenes.append({"type": "ai", "prompt": str(s["prompt"])[:500],
                               "duration": max(1.6, min(float(s.get("duration", 2.2)), 3.5)),
                               "plate": plate_of(s), "transition": s.get("transition", "zoom")})
        except (ValueError, TypeError) as e:
            logger.warning(f"Сцену плану відкинуто: {e}")
    if not scenes:                         # запасний план: усі кліпи підряд
        for c in clips:
            scenes.append({"type": "clip", "clip": c["idx"], "start": 0.0,
                           "duration": round(min(3.5, c["info"]["duration"]), 2), "plate": None, "transition": "fade"})
    return {"language": plan.get("language", "uk"), "keep_audio": bool(plan.get("keep_audio", False)),
            "subtitles": bool(plan.get("subtitles", False)),
            "illustrations": plan.get("illustrations", True) is not False,
            "zoom": plan.get("zoom", True) is not False, "scenes": scenes}


def _normalize_full(plan: dict, clips: list) -> dict:
    """Режим «зберегти оригінал»: сцени покривають кліпи повністю й без пропусків.
    Кожна наступна сцена починається на тривалість переходу РАНІШЕ, тож у місці
    переходу в обох сценах той самий шматок відео/звуку, і після xfade/acrossfade
    таймлайн лишається безперервним, без втрат слів."""
    from pipeline.montage.render import TRANSITIONS
    order = ["zoom", "flash", "slide", "circle", "wipe", "fade"]
    hints = {}
    for s in plan.get("scenes", []):
        if s.get("type") == "clip":
            hints.setdefault(s.get("clip"), []).append(s)
    scenes, n_tr = [], 0
    for c in clips:
        length = c["info"]["duration"]
        h = hints.get(c["idx"], [])
        n = len(h) if h and length / len(h) <= 20 else max(1, round(length / 12))
        n = min(n, max(1, int(length // 5)))
        for j in range(n):
            src = h[j] if j < len(h) else {}
            tr = src.get("transition") if src.get("transition") in TRANSITIONS else order[n_tr % len(order)]
            n_tr += 1
            ov = TRANSITIONS[tr][1] if (j > 0) else 0.0
            a, b = length * j / n, length * (j + 1) / n
            start = max(0.0, a - ov)
            plate = src.get("plate") if isinstance(src.get("plate"), dict) and src["plate"].get("text") else None
            scenes.append({"type": "clip", "clip": c["idx"], "start": round(start, 2),
                           "duration": round(b - start, 2), "plate": plate, "transition": tr,
                           "plate_at": round(ov + 0.6, 2), "plate_len": 4.0})
    return {"language": plan.get("language", "uk"), "keep_audio": True, "keep_original": True,
            "subtitles": bool(plan.get("subtitles", False)),
            "illustrations": plan.get("illustrations", True) is not False,
            "zoom": plan.get("zoom", True) is not False, "scenes": scenes}
