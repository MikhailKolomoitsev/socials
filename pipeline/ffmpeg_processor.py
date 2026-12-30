"""
FFmpeg обробка відео:
  1. Вкорочення пауз і прискорення на 5%
  2. Burn-in субтитрів з .srt файлу
"""

from pipeline import cancel
import array
import json
import logging
import math
import operator
import os
import re
import subprocess
import uuid
import ffmpeg
from pipeline.caption_style import dim_png
from config import TMP_DIR

logger = logging.getLogger(__name__)


def _run(stream):
    """
    Запускає ffmpeg-команду і, якщо вона впаде, піднімає помилку з реальним
    текстом stderr (а не загальним "ffmpeg error (see stderr output for detail)",
    яке ховає справжню причину при run(quiet=True)).
    """
    try:
        stream.run(quiet=True, capture_stdout=True, capture_stderr=True)
    except ffmpeg.Error as e:
        stderr = (e.stderr or b"").decode("utf-8", errors="ignore")
        # Останні рядки stderr зазвичай містять саму причину помилки
        tail = "\n".join(stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"ffmpeg помилка: {tail or 'немає stderr'}") from e


def audio_stream_index(path: str):
    """
    Номер першої звукової доріжки, яку ffmpeg уміє декодувати, або None.

    Нові iPhone пишуть дві доріжки: просторове аудіо (APAC, для ffmpeg це
    "none") і звичайну AAC. Просторова може стояти першою, а ffmpeg сам
    вибирає саме її й падає з "no decoder found for: none".
    """
    r = cancel.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                    "stream=index,codec_name", "-of", "json", path], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        streams = json.loads(r.stdout).get("streams", [])
    except json.JSONDecodeError:
        return None
    for s in streams:
        if s.get("codec_name", "unknown") not in ("unknown", "none", "apac"):
            return s["index"]
    return None


def to_standard_mp4(input_path: str) -> str:
    """
    Конвертує будь-який формат (MOV, HEVC/H.265, змінний FPS тощо) у
    стандартний H.264 + AAC mp4 з фіксованим 30fps.

    Використовує ultrafast preset — якість трохи нижча ніж fast, але в 3-4x
    швидше. Це проміжний файл для обробки, тому якість некритична —
    фінальна якість визначається кроком burn_subtitles (де crf=18).
    """
    output_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_std.mp4")
    audio = audio_stream_index(input_path)
    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-map", "0:V:0", *(["-map", f"0:{audio}"] if audio is not None else []),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-pix_fmt", "yuv420p",           # iPhone HDR — 10 біт, його не приймають соцмережі
        "-c:a", "aac", "-b:a", "128k",
        "-r", "30",
        "-movflags", "+faststart",
        output_path,
    ]
    result = cancel.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"ffmpeg помилка (to_standard_mp4): {tail}")
    return output_path


# Паузи, довші за MIN_PAUSE, вкорочуються до PAD_AFTER + PAD_BEFORE (~0.2 с): запас по
# краях, щоб не з'їдались кінці й початки слів. Після цього все прискорюється у SPEED разів.
MIN_PAUSE = 0.35
PAD_AFTER = 0.12
PAD_BEFORE = 0.08
SPEED = 1.05
FPS = 30                       # to_standard_mp4 завжди дає 30 кадрів/с
_FRAME = 0.02                  # крок вимірювання гучності, с


def remove_silence(input_path: str, speed: float = SPEED) -> str:
    """
    Вкорочує паузи в мовленні й прискорює відео разом зі звуком (тон голосу не
    змінюється). Викликати до транскрипції — тоді таймкоди субтитрів уже правильні.

    Усе робиться за один прохід ffmpeg: межі шматків вирівняні по кадрах, тому відео
    і звук не розходяться, скільки б пауз не було. Повертає шлях до нового відео.
    """
    output_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_nosilence.mp4")
    duration = _probe_duration(input_path)
    segments = _speech_segments(input_path, duration)
    kept = sum(e - s for s, e in segments)
    logger.info(f"Паузи: {duration:.1f}с → {kept:.1f}с ({len(segments)} шматків), "
                f"після прискорення ×{speed} — {kept / speed:.1f}с")
    _cut_and_speed(input_path, segments, speed, output_path)
    return output_path


def _speech_segments(path: str, duration: float) -> list:
    """Шматки (start, end), які лишаємо, вирівняні по кадрах."""
    pauses = _find_pauses(_loudness(path))
    keep = _invert_intervals(pauses, duration)
    if sum(e - s for s, e in keep) < duration * 0.4:
        # Лишилось би менше 40% — схоже, це не мовлення (тренування, музика з ударами).
        # Ріжемо обережно: лише справжню тишу.
        keep = _invert_intervals(_detect_silence(path, -35.0, 0.5), duration)
    out = []
    for start, end in keep:
        start, end = round(start * FPS) / FPS, round(end * FPS) / FPS
        if end > start:
            out.append((start, end))
    return out or [(0.0, duration)]


def _loudness(path: str) -> list:
    """Гучність (RMS, дБ) кожних 20 мс звуку."""
    rate = 16000
    result = cancel.run(
        ["ffmpeg", "-v", "error", "-i", path, "-vn", "-af", "aresample=async=1:first_pts=0,highpass=f=100",
         "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
        capture_output=True,
    )
    if result.returncode != 0:
        tail = "\n".join(result.stderr.decode("utf-8", "ignore").strip().splitlines()[-10:])
        raise RuntimeError(f"ffmpeg помилка (гучність): {tail}")
    samples = array.array("h", result.stdout[:len(result.stdout) // 2 * 2])
    n = int(rate * _FRAME)
    levels = []
    for i in range(0, len(samples), n):
        chunk = samples[i:i + n]
        power = sum(map(operator.mul, chunk, chunk)) / len(chunk) / 32768 ** 2
        levels.append(10 * math.log10(power) if power > 1e-9 else -90.0)
    return levels


def _find_pauses(levels: list) -> list:
    """
    Паузи (start, end) — що саме вирізати, вже із запасом по краях.

    Поріг підлаштовується під запис: фіксовані -35 дБ не бачили пауз, коли в кадрі
    шумить вулиця чи кімната, і могли різати тихий голос.
    """
    if not levels:
        return []
    ranked = sorted(levels)
    noise, speech = ranked[len(ranked) // 10], ranked[int(len(ranked) * 0.95)]
    threshold = max(speech - 24, min(noise + 6, speech - 14))

    pauses, start = [], None
    total = len(levels)
    for i in range(total + 1):
        quiet = i < total and levels[i] < threshold
        if quiet and start is None:
            start = i
        elif not quiet and start is not None:
            if (i - start) * _FRAME >= MIN_PAUSE:
                a = 0.0 if start == 0 else start * _FRAME + PAD_AFTER
                b = float("inf") if i == total else i * _FRAME - PAD_BEFORE
                pauses.append((a, b))
            start = None
    return pauses


def _sum_expr(terms: list) -> str:
    """a+b+c+… збалансованим деревом: довгий ланцюжок (100+ пауз) ffmpeg не розбирає."""
    if len(terms) == 1:
        return terms[0]
    mid = len(terms) // 2
    return f"({_sum_expr(terms[:mid])}+{_sum_expr(terms[mid:])})"


def _cut_and_speed(input_path: str, segments: list, speed: float, output_path: str) -> None:
    half = 0.5 / FPS           # межа посередині між кадрами — без похибок округлення
    pick = _sum_expr([f"between(t,{s - half:.4f},{e - half:.4f})" for s, e in segments])
    graph = [f"[0:v]fps={FPS},select='{pick}',setpts=N/{FPS * speed}/TB,fps={FPS}[v]",
             "[0:a]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,"
             f"asplit={len(segments)}" + "".join(f"[s{i}]" for i in range(len(segments)))]
    for i, (s, e) in enumerate(segments):
        # 5 мс згасання на стиках, щоб не клацало; apad — якщо звук коротший за відео
        length = e - s
        graph.append(f"[s{i}]atrim={s:.4f}:{e:.4f},asetpts=PTS-STARTPTS,apad=whole_dur={length:.4f},"
                     f"afade=t=in:d=0.005,afade=t=out:st={max(0.0, length - 0.005):.4f}:d=0.005[p{i}]")
    graph.append("".join(f"[p{i}]" for i in range(len(segments)))
                 + f"concat=n={len(segments)}:v=0:a=1,atempo={speed}[a]")

    # граф у файлі: з сотнями пауз він задовгий для командного рядка
    script = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_cut.txt")
    try:
        with open(script, "w") as f:
            f.write(";\n".join(graph))
        result = cancel.run(
            ["ffmpeg", "-y", "-i", input_path, "-filter_complex_script", script,
             "-map", "[v]", "-map", "[a]",
             "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", output_path],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-15:])
            raise RuntimeError(f"ffmpeg помилка (паузи й темп): {tail}")
    finally:
        if os.path.exists(script):
            os.remove(script)


def _probe_duration(path: str) -> float:
    result = cancel.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe помилка: {result.stderr.strip()}")
    return float(json.loads(result.stdout)["format"]["duration"])


def get_duration(path: str) -> float:
    """Публічна обгортка над _probe_duration — щоб main.py міг перевірити
    тривалість фінального відео (для авто-розбиття задовгих відео на
    частини) без прямого звернення до приватної функції модуля."""
    return _probe_duration(path)


def split_video(input_path: str, num_parts: int = 2) -> list:
    """
    Ріже відео на `num_parts` рівних (за тривалістю) частин.

    Використовується, коли фінальне відео задовге для одного TikTok/YouTube
    Shorts посту (main.py: поріг ~1.5 хв) — власник отримує кожну частину
    окремим постом з власними кнопками публікації.

    Кожна частина — САМОСТІЙНИЙ
    вихідний файл, тому склейка не потрібна, лише trim+re-encode (-ss/-to з перекодуванням,
    бо -c copy може різати не на keyframe і псувати частину).
    """
    duration = _probe_duration(input_path)
    part_duration = duration / num_parts

    output_paths = []
    for i in range(num_parts):
        start = i * part_duration
        end = duration if i == num_parts - 1 else (i + 1) * part_duration
        output_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_part{i + 1}.mp4")

        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{start:.3f}",
            "-to", f"{end:.3f}",
            "-i", input_path,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "128k",
            "-avoid_negative_ts", "make_zero",
            "-movflags", "+faststart",
            output_path,
        ]
        result = cancel.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-15:])
            raise RuntimeError(f"ffmpeg помилка (split частина {i + 1}): {tail}")
        output_paths.append(output_path)

    return output_paths


def _detect_silence(path: str, threshold_db: float, min_duration: float) -> list:
    """Повертає список (start, end) тихих інтервалів через ffmpeg silencedetect."""
    cmd = [
        "ffmpeg", "-i", path,
        "-af", f"silencedetect=noise={threshold_db}dB:d={min_duration}",
        "-f", "null", "-",
    ]
    result = cancel.run(cmd, capture_output=True, text=True)
    stderr = result.stderr

    return _parse_silence(stderr)


def _parse_silence(stderr: str) -> list:
    """Пари start/end по порядку. silence_start на початку файлу буває від'ємним
    (-0.02), а тиша в самому кінці — без silence_end: раніше через це пари зсувались
    і шматки відео дублювались."""
    out, start = [], None
    for kind, val in re.findall(r"silence_(start|end):\s*(-?[\d.]+)", stderr):
        if kind == "start":
            start = max(0.0, float(val))
        elif start is not None:
            out.append((start, float(val)))
            start = None
    if start is not None:
        out.append((start, float("inf")))
    return out


def _invert_intervals(silence: list, duration: float) -> list:
    """Перетворює список тихих інтервалів на список 'живих' (keep) інтервалів."""
    keep = []
    cursor = 0.0
    for start, end in silence:
        if start > cursor:
            keep.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < duration:
        keep.append((cursor, duration))
    # Прибираємо надто короткі шматки (артефакти детекції)
    return [(s, e) for s, e in keep if e - s > 0.05]


def normalize_vertical(input_path: str, width: int = 1080, height: int = 1920) -> str:
    """
    Приводить будь-яке відео (горизонтальне, квадратне, "майже вертикальне")
    до строгого 9:16 (1080×1920) для TikTok.

    На відміну від простого crop (який обрізає й може зрізати важливу
    частину кадру, напр. голову), тут кадр вписується ПОВНІСТЮ — порожні
    смуги зверху/збоку заповнюються розмитим збільшеним фоном з того ж
    відео (як у TikTok/Reels/Stories), а не чорними полями.

    Якщо відео вже рівно 1080×1920 — нічого не робимо й повертаємо
    оригінальний шлях (без зайвого перекодування).
    """
    cw, ch = _probe_resolution(input_path)
    if cw == width and ch == height:
        return input_path

    output_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_vertical.mp4")

    filter_complex = (
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},boxblur=20:5[bg];"
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2[outv]"
    )

    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "0:a?",
        "-vcodec", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-acodec", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        output_path,
    ]
    result = cancel.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"ffmpeg помилка (normalize_vertical): {tail}")

    return output_path


def burn_subtitles(input_path: str, srt_path: str, hook_overlay: list = None, broll: list = None, color_grade: str = None,
                   zoom: list = None, zoom_len: float = 0.5, zoom_amount: float = 0.12,
                   dim: bool = True) -> str:
    """
    Накладає субтитри на відео у "TikTok-стилі": жирний білий текст з
    товстою чорною обводкою й тінню (читається на будь-якому фоні),
    розмір шрифту масштабується відносно роздільної здатності відео
    (фіксовані 22px були практично невидимі на 1080×1920).

    Args:
        input_path: шлях до відео (після silence removal)
        srt_path: шлях до .srt файлу
        hook_overlay: (опційно) список з pipeline/hook_animation.build_hook_overlay —
                   PNG-послідовності анімованих карток-хуків (початок, ~10 с,
                   кінець); накладаються в тому ж проході, що й субтитри
                   (без зайвого перекодування), під субтитрами.
        broll: (опційно) список з pipeline/broll.build_broll — короткі повноекранні
                   кліпи-образи на ключові слова; йдуть ПІД хуками й субтитрами,
                   з плавним появленням/зникненням.
        color_grade: (опційно) ffmpeg-фільтр колориту (pipeline/color_grade.py),
                   накладається лише на кадр відео — до вставок/хуків/субтитрів.
        font_size: розмір шрифту субтитрів; якщо None — рахується від
                   висоти відео (~ height/24, з розумними межами)
        font_color: колір тексту

    Returns:
        Шлях до фінального відео з субтитрами
    """
    output_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_final.mp4")

    # Явна перевірка перед запуском ffmpeg: якщо .srt раптом відсутній або
    # порожній (диск забитий, файл ще не "доїхав" до диска тощо) — піднімаємо
    # зрозумілу помилку замість незрозумілого libass "Unable to open ...".
    if not os.path.exists(srt_path):
        raise RuntimeError(f"SRT файл не знайдено перед burn-in субтитрів: {srt_path}")
    if os.path.getsize(srt_path) == 0:
        raise RuntimeError(f"SRT файл порожній перед burn-in субтитрів: {srt_path}")

    # Шлях до папки з шрифтами — передаємо напряму в libass через fontsdir,
    # щоб не залежати від fontconfig-кешу на Railway.
    fonts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")

    # Екрануємо шляхи для ffmpeg subtitles filter
    escaped_srt = srt_path.replace("\\", "/").replace(":", "\\:")
    escaped_fonts_dir = fonts_dir.replace("\\", "/").replace(":", "\\:")

    if hook_overlay or broll or color_grade or zoom or dim:
        # Входи: 0 — відео; далі кліпи-вставки (b-roll), далі PNG-послідовності
        # хуків (зсув у часі через -itsoffset). Ланцюжок оверлеїв: вставки →
        # хуки → субтитри (субтитри завжди зверху). eof_action=pass — після
        # кінця вставки/хука оверлей зникає.
        cmd = ["ffmpeg", "-y", "-i", input_path]
        parts, prev, idx = [], "0:v", 0
        if color_grade:
            parts.append(f"[0:v]{color_grade}[cg]")
            prev = "cg"
        if zoom:
            # «пульс» зуму: за zoom_len секунд кадр наїжджає до 1+zoom_amount і повертається
            # (синусоїда), по центру. Зум — лише на відео; вставки/хуки/субтитри йдуть поверх.
            w, h = _probe_resolution(input_path)
            pulse = "+".join(f"between(t,{t:.2f},{t + zoom_len:.2f})*sin(PI*(t-{t:.2f})/{zoom_len})" for t in zoom)
            z = f"(1+{zoom_amount}*({pulse}))"
            parts.append(
                f"[{prev}]scale=w='trunc(iw*{z}/2)*2':h='trunc(ih*{z}/2)*2':eval=frame,"
                f"crop={w}:{h},setsar=1[zm]"
            )
            prev = "zm"

        for b in broll or []:
            idx += 1
            cmd += ["-i", b["path"]]
            d, fade = b["duration"], 0.25
            parts.append(
                f"[{idx}:v]format=yuva420p,"
                f"fade=t=in:st=0:d={fade}:alpha=1,"
                f"fade=t=out:st={d - fade:.2f}:d={fade}:alpha=1,"
                f"setpts=PTS-STARTPTS+{b['start']:.3f}/TB[br{idx}]"
            )
            parts.append(f"[{prev}][br{idx}]overlay=x=0:y=0:eof_action=pass[ov{idx}]")
            prev = f"ov{idx}"

        if dim:
            # м'яке затемнення знизу під хуками й субтитрами (як на обкладинці)
            idx += 1
            cmd += ["-i", dim_png()]
            w, h = _probe_resolution(input_path)
            parts.append(f"[{idx}:v]scale={w}:{h}[dim];[{prev}][dim]overlay=0:0[ov{idx}]")
            prev = f"ov{idx}"

        for o in hook_overlay or []:
            idx += 1
            cmd += ["-itsoffset", f"{o['start']:.3f}", "-framerate", str(o["fps"]), "-i", o["pattern"]]
            parts.append(f"[{prev}][{idx}:v]overlay=x={o['x']}:y={o['y']}:eof_action=pass[ov{idx}]")
            prev = f"ov{idx}"

        parts.append(f"[{prev}]subtitles={escaped_srt}:fontsdir={escaped_fonts_dir}[outv]")
        cmd += [
            "-filter_complex", ";".join(parts),
            "-map", "[outv]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "copy",
            "-movflags", "+faststart",
            output_path,
        ]
        result = cancel.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-15:])
            raise RuntimeError(f"ffmpeg помилка (burn_subtitles + overlays): {tail}")
        return output_path

    # Стиль задано у самому ASS-файлі (генерується transcriber.py).
    # force_style не потрібен — це усуває проблему з некоректною інтерпретацією
    # MarginV у force_style (він трактується як від верху, а не від низу).
    _run(
        ffmpeg
        .input(input_path)
        .output(
            output_path,
            vf=f"subtitles={escaped_srt}:fontsdir={escaped_fonts_dir}",
            vcodec="libx264",
            acodec="copy",
            preset="veryfast",
            crf=20,
            movflags="+faststart",
        )
        .overwrite_output()
    )

    return output_path


def _probe_resolution(path: str) -> tuple:
    """Повертає (width, height) відео через ffprobe."""
    result = cancel.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", path,
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe помилка (resolution): {result.stderr.strip()}")
    stream = json.loads(result.stdout)["streams"][0]
    return stream["width"], stream["height"]


def has_audio_stream(path: str) -> bool:
    """
    Перевіряє, чи є у файлі хоча б одна аудіодоріжка.

    Деякі відео (напр. короткі iPhone-кліпи, зняті без звуку, або скріни
    екрана) містять ЛИШЕ video stream. extract_audio() на такому файлі падав
    з незрозумілим "Output file does not contain any stream" — mp3-енкодеру
    нема з чого писати вихідний файл. Викликається ПЕРЕД extract_audio
    (pipeline/transcriber.py:transcribe_words), щоб такі відео тихо йшли
    далі без субтитрів (як і у випадку, коли Whisper не розпізнав мовлення),
    а не падали в "⚠️ Невдалі відео" — retry там однаково не допоміг би,
    бо звуку в самому файлі просто немає.
    """
    return audio_stream_index(path) is not None


def extract_audio(video_path: str) -> str:
    """
    Витягує аудіодоріжку з відео у форматі mp3.

    Whisper API має ліміт 25MB на файл. Відео після обробки може важити
    50-200MB, але аудіо з того ж відео — лише 3-8MB (mp3 128kbps).
    Передаємо в Whisper тільки аудіо, а не весь відеофайл.

    Returns:
        Шлях до .mp3 файлу
    """
    output_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_audio.mp3")
    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-vn",                   # без відеопотоку
        "-c:a", "libmp3lame",
        "-b:a", "128k",
        "-ar", "16000",          # 16kHz — оптимально для Whisper
        output_path,
    ]
    result = cancel.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-10:])
        raise RuntimeError(f"ffmpeg помилка (extract_audio): {tail}")
    return output_path


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def extract_frame(video_path: str, timestamp: float = 1.0) -> str:
    """Витягує кадр з відео для обкладинки."""
    output_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_frame.jpg")

    duration = _probe_duration(video_path)
    if timestamp >= duration:
        # Якщо відео коротше за обраний таймстемп — беремо середину відео.
        timestamp = max(0.0, duration / 2)

    _run(
        ffmpeg
        .input(video_path, ss=timestamp)
        .output(output_path, vframes=1, format="image2", vcodec="mjpeg")
        .overwrite_output()
    )

    return output_path


def _color_to_bgr(color_name: str) -> str:
    colors = {
        "white": "FFFFFF",
        "yellow": "00FFFF",
        "black": "000000",
    }
    return colors.get(color_name.lower(), "FFFFFF")
