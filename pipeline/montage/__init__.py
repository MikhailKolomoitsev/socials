"""
Режим «Монтаж»: кілька клієнтських кліпів + голосова інструкція → вертикальний
ролик 1080×1920 зі стилем (переходи, плашки, прогрес-бар, зерно, вставки).

  planner.py — GPT-4o дивиться на кадри кліпів і читає інструкцію → JSON-план сцен
  render.py  — ffmpeg-рушій: сцени → проміжні кліпи → xfade-переходи → фінал
  art.py     — Pillow-малювання: плашки, титульні/хвильові/фінальні вставки
"""

import logging
import os
from concurrent.futures import ThreadPoolExecutor

from pipeline.montage import planner, render

logger = logging.getLogger(__name__)


def _fit_to_voice(scenes: list, by_idx: dict, target: float) -> None:
    """Підганяє тривалості сцен під озвучку: розтягує/стискає, а якщо кліпів
    бракує — додає ще проходи по них перед фінальною карткою."""
    def length():
        return sum(s["duration"] for s in scenes) - sum(
            render.TRANSITIONS.get(s.get("transition"), render.TRANSITIONS[render.DEFAULT_TRANSITION])[1]
            for s in scenes[1:])

    def limit(s):
        if s["type"] == "clip":
            return min(7.0, by_idx[s["clip"]]["info"]["duration"] - s["start"])
        return 5.0 if s["type"] != "split" else s["duration"]

    for _ in range(4):
        k = target / max(length(), 0.1)
        for s in scenes:
            s["duration"] = round(max(min(1.4, s["duration"]), min(s["duration"] * k, limit(s))), 2)
    clips = list(by_idx.values())
    tail = 1 if scenes[-1]["type"] == "outro" else 0
    n = 0
    while length() < target - 0.5 and n < 30:
        c = clips[n % len(clips)]
        dur = min(3.5, c["info"]["duration"])
        start = max(0.0, c["info"]["duration"] - dur) if (n // len(clips)) % 2 == 0 else 0.0
        scenes.insert(len(scenes) - tail, {"type": "clip", "clip": c["idx"], "start": round(start, 2),
                                           "duration": round(dur, 2), "plate": None,
                                           "transition": ("fade", "zoom", "slide")[n % 3]})
        n += 1


def build_montage(clip_paths: list, instruction: str, out_path: str, prev_plan: dict = None,
                  progress=lambda text: None, voice: dict = None) -> tuple:
    """
    clip_paths: локальні файли кліпів (порядок = нумерація 1..N у плані).
    Повертає (out_path, plan, тривалість). Проміжні файли видаляються.
    """
    clips = []
    for i, p in enumerate(clip_paths, 1):
        try:
            info = render.probe(p)
        except Exception as e:
            logger.warning(f"Кліп {p} пропущено: {e}")
            continue
        if info["duration"] < 0.8:
            continue
        clips.append({"idx": i, "name": os.path.basename(p).split("_", 1)[-1], "path": p, "info": info})
    if not clips:
        raise RuntimeError("У папці немає придатних відеокліпів")

    progress("🧠 Складаю план монтажу...")
    plan = planner.plan_montage(clips, instruction, prev_plan, voice)
    by_idx = {c["idx"]: c for c in clips}
    keep = plan["keep_audio"]
    scenes = plan["scenes"]
    if voice:
        _fit_to_voice(scenes, by_idx, voice["duration"] + 0.5)
    if plan.get("subtitles"):
        for s in scenes:
            s["dim"] = True               # м'яке затемнення під субтитрами
    logger.info("Montage plan: " + ", ".join(s["type"] for s in scenes))

    # AI-ілюстрації генеруємо паралельно, поки ffmpeg рендерить решту
    ai_images = {}
    ai_jobs = [i for i, s in enumerate(scenes) if s["type"] == "ai"]
    pool = ThreadPoolExecutor(max_workers=2)
    if ai_jobs:
        from pipeline.cover_generator import _generate_image
        ai_images = {i: pool.submit(_generate_image, scenes[i]["prompt"]) for i in ai_jobs}

    segments, transitions, temps = [], [], []
    try:
        for n, s in enumerate(scenes):
            progress(f"🎞 Рендерю сцену {n + 1}/{len(scenes)}...")
            try:
                if s["type"] == "clip":
                    seg = render.render_clip_scene(s, by_idx[s["clip"]], keep)
                elif s["type"] == "split":
                    seg = render.render_split_scene(s, by_idx, keep)
                elif s["type"] == "ai":
                    seg = render.render_ai_scene(s, ai_images[n].result(timeout=180))
                else:
                    seg = render.render_generated_scene(s, keep)
            except Exception as e:
                logger.warning(f"Сцену {n + 1} ({s['type']}) пропущено: {e}")
                continue
            segments.append(seg)
            transitions.append(s.get("transition", "fade"))
            temps.append(seg)
        if not segments:
            raise RuntimeError("Жодну сцену не вдалось відрендерити")
        progress("🎬 Збираю фінал із переходами...")
        total = render.assemble(segments, transitions, keep, out_path, voice["path"] if voice else None)
        illustrate = plan.get("illustrations", True)
        zoom = plan.get("zoom", True)
        if (keep or voice) and (plan.get("subtitles") or illustrate or zoom):
            progress("💬 Розпізнаю мову, роблю ілюстрації й субтитри...")
            try:
                render.enhance_speech(out_path, bool(plan.get("subtitles")), illustrate, zoom)
            except Exception as e:
                logger.warning(f"Субтитри/ілюстрації не вдалось накласти: {e}")
        return out_path, plan, total
    finally:
        pool.shutdown(wait=False)
        for t in temps:
            if os.path.exists(t):
                os.remove(t)
