"""
Транскрипція аудіо → .ass субтитри, у кількох стилях (по одному на платформу).
Підтримує OpenAI Whisper API та AssemblyAI (вибирається через config).

Навіщо кілька стилів: TikTok і Instagram (і, ймовірно, YouTube Shorts у
майбутньому) детектять контент, що вже опубліковано десь-інде
("crossposting"/дублікат), і штучно ріжуть охоплення такому відео. Тому для
кожної платформи рендеримо ОКРЕМЕ фінальне відео — той самий кліп, але з
трохи іншим кольором/розміром/позицією субтитрів, тобто помітно різними
пікселями саме там, де платформа найімовірніше рахує perceptual hash.

Транскрипцію (виклик Whisper/AssemblyAI) робимо ОДИН раз (transcribe_words),
а сам ASS для кожного стилю рендеримо окремо (build_ass_for_style) — без
повторних викликів платного API.
"""

import os
import uuid
from functools import lru_cache

from pipeline.caption_style import LEFT, MINT, RIGHT, WHITE, ass_color, mix
from pipeline.cover_generator import _load_font, _wrap
from config import TMP_DIR, OPENAI_API_KEY, ASSEMBLYAI_API_KEY
from pipeline.ffmpeg_processor import extract_audio


# ── Стилі субтитрів під платформу ────────────────────────────────────────────
#
# Щоб додати ще одну платформу (напр. "youtube_shorts") — достатньо додати
# новий ключ сюди з власним набором параметрів. main.py і queue_runner.py
# більше нічого міняти не треба: main.py рендерить/вивантажує по одному
# відео на кожен ключ SUBTITLE_STYLES, і зберігає URL у db.videos у
# колонку s3_url_<platform> (крім "tiktok" — той лишається в s3_url для
# зворотної сумісності зі старими рядками БД).
SUBTITLE_STYLES = {
    "tiktok": {"font_name": "Montserrat ExtraBold", "font_size": 98, "margin_v": 510},
    "instagram": {"font_name": "Montserrat ExtraBold", "font_size": 100, "margin_v": 520},
}


def transcribe_words(video_path: str) -> tuple[list, list, str]:
    """
    Транскрибує відео і повертає (word_tuples, segments, plain_text) — БЕЗ
    побудови ASS, щоб той самий результат транскрипції можна було
    відрендерити в кілька стилів через build_ass_for_style(), не викликаючи
    Whisper/AssemblyAI повторно (платний API).

    word_tuples: список (word, start, end); порожній список, якщо API не
                 повернув word-level таймстемпи.
    segments: сирі сегменти (fallback для build_ass_for_style, якщо
              word_tuples порожній).
    """
    if OPENAI_API_KEY:
        return _transcribe_whisper_words(video_path)
    elif ASSEMBLYAI_API_KEY:
        return _transcribe_assemblyai_words(video_path)
    else:
        raise ValueError("Не задано OPENAI_API_KEY або ASSEMBLYAI_API_KEY у .env")


def build_ass_for_style(word_tuples: list, segments: list, style_name: str) -> str:
    """Рендерить ASS-субтитри з уже готової транскрипції у стилі style_name
    (див. SUBTITLE_STYLES). Не звертається до жодного зовнішнього API."""
    style = SUBTITLE_STYLES[style_name]
    words = [w for w in word_tuples if w[0]] or _segments_to_words(segments)
    return _word_tuples_to_ass(words, style)


def transcribe_to_srt(video_path: str, style_name: str = "tiktok") -> tuple[str, str]:
    """Зворотна сумісність: один виклик = транскрипція + ASS ОДНИМ стилем.
    Використовуй transcribe_words() + build_ass_for_style() там, де потрібно
    кілька стилів з однієї транскрипції (так робить main.py)."""
    word_tuples, segments, plain_text = transcribe_words(video_path)
    ass_content = build_ass_for_style(word_tuples, segments, style_name)
    srt_path = save_ass(ass_content)
    return srt_path, plain_text


# ── OpenAI Whisper ─────────────────────────────────────────────────────────────

def _transcribe_whisper_words(video_path: str) -> tuple[list, list, str]:
    import logging
    logger = logging.getLogger(__name__)
    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)

    # Витягуємо лише аудіо (mp3 16kHz ~5MB) замість повного відео (50-200MB).
    # Whisper API має ліміт 25MB — відео легко його перевищує, аудіо — ніколи.
    audio_path = extract_audio(video_path)
    try:
        # Спочатку пробуємо з явною мовою uk (щоб не плутало з російською)
        with open(audio_path, "rb") as f:
            response = client.audio.transcriptions.create(
                model="whisper-1",
                file=f,
                language="uk",
                response_format="verbose_json",
                timestamp_granularities=["word", "segment"],
            )

        # Якщо Whisper повернув порожній результат з language=uk —
        # повторюємо без мовного фільтру (auto-detect). Краще будь-які
        # субтитри, ніж взагалі без них.
        if not (response.text or "").strip():
            logger.warning("Whisper з language=uk повернув порожній текст — повторюю без мовного фільтру")
            with open(audio_path, "rb") as f:
                response = client.audio.transcriptions.create(
                    model="whisper-1",
                    file=f,
                    response_format="verbose_json",
                    timestamp_granularities=["word", "segment"],
                )
    finally:
        try:
            os.remove(audio_path)
        except Exception:
            pass

    plain_text = response.text or ""
    words = getattr(response, "words", None) or []
    segments = getattr(response, "segments", None) or []

    # ВАЖЛИВО: модель Transcription у openai==1.35.0 описує тільки поле
    # "text" — words/segments приходять як "extra"-поля (model_config
    # extra="allow") і потрапляють сюди як звичайні dict, А НЕ як
    # pydantic-об'єкти. getattr(dict, "word", default) завжди повертає
    # default, бо в dict немає атрибутів — тільки ключі. Тому читаємо
    # через _field(), який працює і з dict, і з об'єктом.
    word_tuples = [
        (
            (_field(w, "word", "") or "").strip(),
            _field(w, "start", 0) or 0,
            _field(w, "end", 0) or 0,
        )
        for w in words
    ]
    return word_tuples, segments, plain_text


# ── AssemblyAI ─────────────────────────────────────────────────────────────────

def _transcribe_assemblyai_words(video_path: str) -> tuple[list, list, str]:
    import assemblyai as aai

    aai.settings.api_key = ASSEMBLYAI_API_KEY
    transcriber = aai.Transcriber()

    transcript = transcriber.transcribe(video_path)

    if transcript.status == aai.TranscriptStatus.error:
        raise RuntimeError(f"AssemblyAI error: {transcript.error}")

    words = transcript.words or []
    word_tuples = [(w.text, w.start / 1000, w.end / 1000) for w in words]
    return word_tuples, [], (transcript.text or "")


# ── Утиліти ───────────────────────────────────────────────────────────────────

def _segments_to_words(segments: list) -> list:
    """Fallback без пословних таймкодів: ділить час сегмента між словами
    пропорційно їхній довжині."""
    out = []
    for seg in segments or []:
        start = _field(seg, "start", 0) or 0
        end = _field(seg, "end", 0) or 0
        words = (_field(seg, "text", "") or "").split()
        total = sum(len(w) + 1 for w in words)
        t = start
        for w in words:
            d = (end - start) * (len(w) + 1) / total
            out.append((w, t, t + d))
            t += d
    return out


def _field(obj, key: str, default=None):
    """Дістає поле з об'єкта незалежно від того, dict це чи pydantic/звичайний об'єкт."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _seconds_to_ass_time(seconds: float) -> str:
    """Конвертує секунди у формат ASS: H:MM:SS.cc"""
    cs = int((seconds % 1) * 100)   # сотих секунди (ASS використовує .cc, не .ms)
    s = int(seconds) % 60
    m = int(seconds) // 60 % 60
    h = int(seconds) // 3600
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


MAX_WORDS = 5             # слів на екрані
MAX_LINES = 2
PAUSE = 0.6               # пауза, після якої починається нова фраза, с


def _word_tuples_to_ass(words: list, style: dict) -> str:
    """Слова → фрази по 3–5 слів → ASS. Кожна фраза — два шари: розмита тінь і чистий
    текст. ASS (а не SRT) дає повний контроль над шрифтом і позицією."""
    phrases = _phrases(words)
    events = []
    for i, ph in enumerate(phrases):
        start, end = ph[0][1], ph[-1][2]
        if i + 1 < len(phrases):
            nxt = phrases[i + 1][0][1]
            # без блимання між фразами: тримаємо до наступної, якщо пауза коротка
            end = nxt if nxt - end < PAUSE else end + 0.25
        else:
            end += 0.25
        texts = [w[0] for w in ph]
        events.append((_SHADOW + " ".join(texts), start, end, 0))
        events.append((_render_phrase(texts), start, end, 1))
    return _events_to_ass(events, style)


def _phrases(words: list) -> list:
    """Ділить (word, start, end) на фрази: межі — паузи й кінець речення, далі рівні
    частини до MAX_WORDS слів / MAX_LINES рядків. Прийменник чи сполучник не
    лишається висіти в кінці фрази."""
    groups, cur = [], []
    for w in words:
        if cur and (w[1] - cur[-1][2] >= PAUSE or cur[-1][0][-1] in ".!?…"):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)

    # коротенькі уривки (1–2 слова) приєднуємо до сусіда, якщо між ними немає паузи
    merged = []
    for g in groups:
        if (merged and min(len(g), len(merged[-1])) < 3 and g[0][1] - merged[-1][-1][2] < PAUSE
                and _fits(merged[-1] + g)):
            merged[-1] = merged[-1] + g
        else:
            merged.append(g)

    out = []
    for g in merged:
        for k in range(1, len(g) + 1):
            parts = _split_even(g, k)
            if all(_fits(p) for p in parts):
                break
        out += parts
    return out


def _fits(ph: list) -> bool:
    if len(ph) == 1:
        return True
    return len(ph) <= MAX_WORDS and len(_wrap(" ".join(w[0] for w in ph), _measure_font(), 1080 - LEFT - RIGHT)) <= MAX_LINES


@lru_cache(maxsize=1)
def _measure_font():
    """Шрифт для вимірювання ширини фрази. Розмір в ASS — це висота рядка Montserrat
    (1.219 em), тому для Pillow ділимо; беремо найбільший зі стилів."""
    return _load_font(round(max(s["font_size"] for s in SUBTITLE_STYLES.values()) / 1.219))


def _split_even(g: list, k: int) -> list:
    n = len(g)
    cuts = [round(i * n / k) for i in range(k + 1)]
    for i in range(1, k):
        if cuts[i] - cuts[i - 1] > 2 and _strip_punct(g[cuts[i] - 1][0]).lower() in _HANGING:
            cuts[i] -= 1
    return [g[a:b] for a, b in zip(cuts, cuts[1:]) if b > a]


# Слова, які не мають лишатися останніми у фразі
_HANGING = {
    "і", "й", "та", "а", "але", "чи", "що", "щоб", "як", "коли", "де", "бо", "не", "ні", "у", "в", "на",
    "з", "із", "зі", "до", "від", "по", "за", "під", "над", "про", "для", "без", "при", "через", "це", "якщо",
    "и", "но", "или", "что", "чтобы", "как", "когда", "с", "со", "к", "от", "о", "об", "из", "если", "это",
}


# Короткі українські службові слова, які не виділяємо кольором (не несуть змістового навантаження)
_UK_STOPWORDS = {
    "і", "й", "та", "а", "але", "чи", "то", "б", "би", "ж", "же",
    "не", "ні", "це", "цей", "ця", "ці", "той", "те", "ти", "ви",
    "я", "ми", "він", "вона", "воно", "вони", "як", "що", "щоб", "коли",
    "де", "куди", "чому", "тому", "у", "в", "на", "з", "із", "зі", "до",
    "від", "по", "за", "під", "над", "про", "для", "без", "при", "після",
    "перед", "між", "через", "усе", "все", "весь", "вся", "тут", "там",
    "так", "дуже", "ще", "вже", "тільки", "лише", "теж", "також", "ось",
    "от", "мене", "тебе", "його", "її", "нас", "вас", "їх", "мій", "твій",
    "наш", "ваш", "свій", "буде", "був", "була", "були", "бути", "є",
}


def _strip_punct(word: str) -> str:
    return word.strip(".,!?…:;\"'()«»„“”-")


def _pick_highlight_word(words: list) -> str | None:
    """
    Обирає слово чанка для кольорового виділення — найдовше змістове
    слово (не службове, не коротке). Якщо в чанку немає такого — нічого
    не виділяємо (щоб не підсвічувати кожен прийменник).
    """
    candidates = [
        w for w in words
        if len(_strip_punct(w)) >= 4 and _strip_punct(w).lower() not in _UK_STOPWORDS
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda w: len(_strip_punct(w)))


# ── Стиль субтитрів ──────────────────────────────────────────────────────────
#
# Та сама мова, що й на обкладинці (pipeline/caption_style.py): жирний гротеск,
# біле, вирівнювання по лівому полю. У фразі ОДНЕ ключове слово, виділене лише
# кольором — м'ятно-жовтим градієнтом заголовка. Замість обводки — м'яка
# розмита тінь. Регістр — як у мовленні, поява — fade 0.15 с.
ACCENT = ass_color(MINT)      # перша літера ключового слова (за нею montage шукає моменти зуму)
_FADE = "\\fad(150,0)"
_SHADOW = "{" + _FADE + "\\1c&H000000&\\1a&H30&\\3c&H000000&\\3a&H60&\\bord5\\blur12}"


def _gradient_word(word: str) -> str:
    n = max(1, len(word) - 1)
    return "".join(f"{{\\1c{ass_color(mix(i / n))}}}{ch}" for i, ch in enumerate(word))


def _render_phrase(words: list) -> str:
    highlight = _pick_highlight_word(words) if len(words) > 1 else None
    white = ass_color(WHITE)
    parts = []
    for w in words:
        if w == highlight:
            parts.append(f"{_gradient_word(w)}{{\\1c{white}}}")
            highlight = None
        else:
            parts.append(w)
    return f"{{{_FADE}\\1c{white}}}" + " ".join(parts)


def _events_to_ass(events: list, style: dict) -> str:
    """events: список (text, start_sec, end_sec, layer). PlayRes 1080×1920 —
    відповідає нормалізованому відео."""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 0\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{style['font_name']},{style['font_size']},"
        f"&H00FFFFFF,&H00000000,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,0,0,"
        f"1,{LEFT},{RIGHT},{style['margin_v']},1\n"       # Alignment=1 (знизу зліва)
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [
        f"Dialogue: {layer},{_seconds_to_ass_time(start)},{_seconds_to_ass_time(end)},Default,,0,0,0,,{text}"
        for text, start, end, layer in events
    ]
    return header + "\n".join(lines) + "\n"


def save_ass(content: str) -> str:
    """Зберігає ASS-файл у TMP_DIR і повертає шлях до нього."""
    path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}.ass")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    return path
