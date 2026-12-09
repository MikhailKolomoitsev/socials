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


def build_montage(clip_paths: list, instruction: str, out_path: str, prev_plan: dict = None,
                  progress=lambda text: None) -> tuple:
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
    plan = planner.plan_montage(clips, instruction, prev_plan)
    by_idx = {c["idx"]: c for c in clips}
    keep = plan["keep_audio"]
    scenes = plan["scenes"]
    logger.info("Montage plan: " + ", ".join(s["type"] for s in scenes))

    # AI-ілюстрації генеруємо паралельно, поки ffmpeg рендерить решту
    ai_images = {}
    ai_jobs = [i for i, s in enumerate(scenes) if s["type"] == "ai"]
    pool = ThreadPoolExecutor(max_workers=2)
    if ai_jobs:
        from pipeline.cover_generator import _fal_generate
        ai_images = {i: pool.submit(_fal_generate, scenes[i]["prompt"]) for i in ai_jobs}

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
        total = render.assemble(segments, transitions, keep, out_path)
        return out_path, plan, total
    finally:
        pool.shutdown(wait=False)
        for t in temps:
            if os.path.exists(t):
                os.remove(t)
