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
import random
import uuid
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
    "tiktok": {
        "font_name": "Montserrat ExtraBold",
        "font_size": 52,
        "margin_v": 500,
        "outline": 3,
        "shadow": 2,
        "default_color": "&H00FFFFFF&",   # білий, alpha=00 (непрозорий)
        # Базові кольори тексту чергуються групами по кілька слів (білий →
        # м'який жовтий → м'який блакитний), ASS BGR.
        "base_palette": ["&HFFFFFF&", "&HA8E9FF&", "&HFFF3BF&"],
        # Ключове слово ("головна думка" чанка): зелений + трохи більший шрифт.
        "key_color": "&H58D034&",
        "key_scale": 115,                 # % від базового розміру
    },
    "instagram": {
        "font_name": "Montserrat ExtraBold",
        "font_size": 54,
        "margin_v": 560,                  # трохи вище за TikTok
        "outline": 3,
        "shadow": 2,
        "default_color": "&H00FFFFFF&",
        "base_palette": ["&HFFFFFF&", "&HE8D1FF&", "&HFFE4D6&"],  # білий → рожевий → блакитно-лавандовий
        "key_color": "&H5CE37C&",         # трохи інший зелений, ніж у TikTok (антидублікат)
        "key_scale": 118,
    },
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


def build_ass_for_style(word_tuples: list, segments: list, style_name: str, theme: str = None) -> str:
    """Рендерить ASS-субтитри з уже готової транскрипції у стилі style_name
    (див. SUBTITLE_STYLES). Не звертається до жодного зовнішнього API."""
    style = SUBTITLE_STYLES[style_name]
    words = [w for w in word_tuples if w[0]]
    if words:
        return _word_tuples_to_ass(words, style, theme)
    return _segments_to_ass(segments, style)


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

def _segments_to_ass(segments: list, style: dict) -> str:
    """Fallback: сегменти → ASS (коли word-level недоступний)."""
    chunks = []
    cycle = _ColorCycle(style["base_palette"])
    for seg in segments:
        start = _field(seg, "start", 0) or 0
        end = _field(seg, "end", 0) or 0
        text = (_field(seg, "text", "") or "").strip()
        if text:
            parts = text.split()
            chunks.append((_render_chunk_text(parts, style, cycle.next(len(parts))), start, end))
    return _chunks_to_ass(chunks, style)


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


def _word_tuples_to_ass(words: list, style: dict, theme: str = None) -> str:
    """
    Групує слова в чанки ЗМІННОГО розміру (1-3 слова) — динамічний ритм.
    ASS (замість SRT) дає повний контроль над шрифтом, розміром і позицією —
    subtitles filter в ffmpeg застосовує force_style непередбачувано для SRT.
    theme — візуальна тема субтитрів (SUB_THEMES); None/"classic" — як раніше.
    """
    if not words:
        return ""
    theme = theme if theme in SUB_THEMES else "classic"
    style = {**style, **SUB_THEMES[theme]["style"]}
    chunks_raw = _dynamic_chunks(words)
    cycle = _ColorCycle(style["base_palette"])
    accent = random.choice(_ACCENTS)
    chunks = []
    for idx, ch in enumerate(chunks_raw):
        color = cycle.next(len(ch))
        chunks += _render_themed_chunk(theme, ch, style, color, accent, idx)
    return _chunks_to_ass(chunks, style)


def _dynamic_chunks(words: list, solo_probability: float = 0.4) -> list:
    """
    Розбиває список (word, start, end) на чанки змінного розміру 1-3 слова —
    замість фіксованих чанків по 3, які виглядають монотонно.

    Логіка: змістове слово (довге, не службове — те саме правило, що й для
    кольорового виділення в _pick_highlight_word) з імовірністю
    solo_probability показується САМЕ, одним словом — "панч"-ефект. Інакше
    слова групуються по 2-3 разом, як типовий TikTok-стиль субтитрів.
    """
    chunks = []
    i, n = 0, len(words)
    while i < n:
        word_text = _strip_punct(words[i][0])
        is_content_word = len(word_text) >= 5 and word_text.lower() not in _UK_STOPWORDS

        if is_content_word and random.random() < solo_probability:
            size = 1
        else:
            size = random.choice([2, 3])

        size = min(size, n - i)
        chunks.append(words[i:i + size])
        i += size
    return chunks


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


# Ключові слова виділяються КОЖНЕ по-різному: свій шрифт, масштаб і колір —
# щоб головні фрази «жили», а не були одним шрифтом на все відео.
# (шрифт, масштаб %, чи допустимі в тексті з малих літер)
_EMPH_FONTS = [
    (None, 135, True),                 # базовий шрифт теми, лише більший
    ("Russo One", 122, True),
    ("Pacifico", 128, True),
    ("Rubik Mono One", 80, True),
]
_emph_last = {"i": -1}


def _pick_emph(style: dict, lowercase_ok: bool = True) -> tuple:
    """(тег шрифту або "", масштаб, колір) — різні для сусідніх ключових слів."""
    pool = [i for i, f in enumerate(_EMPH_FONTS) if lowercase_ok or f[0] != "Pacifico"]
    pool = [i for i in pool if i != _emph_last["i"]] or pool
    i = random.choice(pool)
    _emph_last["i"] = i
    fn, scale, _ = _EMPH_FONTS[i]
    color = random.choice([style["key_color"]] + _ACCENTS)
    return (f"\\fn{fn}" if fn else ""), scale, color


def _emph_reset(style: dict) -> str:
    return f"\\fn{style['font_name']}"


def _render_chunk_text(words: list, style: dict, base_color: str = None) -> str:
    """
    Формує ASS-текст чанка:
      - весь чанк фарбується базовим кольором групи (base_color — чергується
        між групами в _ColorCycle, щоб субтитри не були суцільно білими);
      - ключове слово ("головна думка" чанка) — зелене й трохи збільшене
        (\\fscx/\\fscy), після нього колір і розмір повертаються до базових.
    Колір і масштаб ключового слова беруться зі style — різні для кожної
    платформи.
    """
    if not words:
        return ""
    base = base_color or style["default_color"]
    highlight = _pick_highlight_word(words)

    parts = []
    used = False
    for w in words:
        if highlight is not None and not used and w == highlight:
            fn, scale, kcolor = _pick_emph(style)
            parts.append(
                f"{{\\c{kcolor}\\fscx{scale}\\fscy{scale}{fn}}}{w}"
                f"{{\\c{base}\\fscx100\\fscy100{_emph_reset(style)}}}"
            )
            used = True
        else:
            parts.append(w)
    return f"{{\\c{base}}}" + " ".join(parts)


class _ColorCycle:
    """Віддає базовий колір для кожного наступного чанка: колір тримається
    кілька слів (3-5), потім змінюється на наступний у палітрі."""

    def __init__(self, palette: list):
        self.palette = palette
        self.index = 0
        self.words_left = random.randint(3, 5)

    def next(self, n_words: int) -> str:
        color = self.palette[self.index % len(self.palette)]
        self.words_left -= n_words
        if self.words_left <= 0:
            self.index += 1
            self.words_left = random.randint(3, 5)
        return color


# ── Теми субтитрів ───────────────────────────────────────────────────────────
#
# Тема обирається випадково на кожне відео (pick_sub_themes) — щоб стрічка не
# виглядала одноманітно. Кожна тема: шрифт + кольори + анімація ASS-тегами
# (\\t — плавна зміна, \\kf — слова "заливаються" у такт мовленню, \\move —
# плавання, \\blur/\\bord — неонове світіння). Шрифти лежать в assets/fonts.
SUB_THEMES = {
    "classic": {"weight": 20, "style": {}},
    "pop":     {"weight": 18, "style": {}},                       # слова "вискакують"
    "karaoke": {"weight": 18, "style": {}},                       # слова підсвічуються за мовленням
    "marker":  {"weight": 14, "style": {"font_name": "Russo One", "bold": 0, "font_size": 60}},
    "float":   {"weight": 8,  "style": {"font_name": "Pacifico", "bold": 0, "font_size": 60,
                                         "outline": 3, "shadow": 1}},
    "mono":    {"weight": 12, "style": {"font_name": "Rubik Mono One", "bold": 0, "font_size": 40,
                                         "outline": 4, "shadow": 3}},
    "neon":    {"weight": 10, "style": {"font_name": "Russo One", "bold": 0, "font_size": 62,
                                         "outline": 2, "shadow": 0}},
}

# Акцентні кольори (ASS BGR): жовтий, рожевий, м'ятний, помаранчевий, блакитний
_ACCENTS = ["&H00E5FF&", "&HB469FF&", "&H9CF58A&", "&H2E9BFF&", "&HFFD24A&"]


def pick_sub_themes(platforms=("tiktok", "instagram")) -> dict:
    """Різні теми для платформ одного відео (антидублікат + різноманіття)."""
    names = list(SUB_THEMES)
    weights = [SUB_THEMES[n]["weight"] for n in names]
    chosen = {}
    for p in platforms:
        pool = [(n, w) for n, w in zip(names, weights) if n not in chosen.values()] or list(zip(names, weights))
        chosen[p] = random.choices([n for n, _ in pool], weights=[w for _, w in pool])[0]
    return chosen


def _render_themed_chunk(theme: str, words: list, style: dict, color: str, accent: str, idx: int) -> list:
    """Один чанк [(word,start,end)…] → список ASS-подій (text, start, end[, layer])."""
    texts = [w[0] for w in words]
    start, end = words[0][1], words[-1][2]
    dur_cs = max(1, int((end - start) * 100))
    dur_ms = dur_cs * 10

    if theme == "pop":
        text = _render_chunk_text(texts, style, color)
        pre = "{\\fad(50,0)\\fscx72\\fscy72\\t(0,110,\\fscx106\\fscy106)\\t(110,210,\\fscx100\\fscy100)}"
        return [(pre + text, start, end)]

    if theme == "karaoke":
        # слова заливаються кольором акценту у такт мовленню (\kf)
        parts = []
        for i, (w, s, e) in enumerate(words):
            nxt = words[i + 1][1] if i + 1 < len(words) else e
            k = max(1, int((nxt - s) * 100))
            parts.append(f"{{\\kf{k}}}{w}")
        pre = f"{{\\1c{accent}\\2c&HFFFFFF&\\fad(40,0)}}"
        return [(pre + " ".join(parts), start, end)]

    if theme == "marker":
        highlight = _pick_highlight_word(texts)
        parts, used = [], False
        for w in texts:
            if highlight is not None and not used and w == highlight:
                fn, sc, _c = _pick_emph(style)
                parts.append(f"{{\\1c&H101010&\\3c{accent}\\bord12\\shad0\\fscx{sc}\\fscy{sc}{fn}}}{w}"
                             f"{{\\1c&HFFFFFF&\\3c&H000000&\\bord{style['outline']}\\shad{style['shadow']}"
                             f"\\fscx100\\fscy100{_emph_reset(style)}}}")
                used = True
            else:
                parts.append(w)
        pre = "{\\fad(40,0)\\1c&HFFFFFF&}"
        return [(pre + " ".join(parts), start, end)]

    if theme == "float":
        # плавне "плавання" вгору/вниз упродовж чанка
        y0 = 1920 - style["margin_v"]
        d = 16 if idx % 2 == 0 else -16
        pre = (f"{{\\an2\\move(540,{y0 + d},540,{y0 - d},0,{dur_ms})\\fad(140,120)\\blur0.6}}")
        st = {**style, "key_color": accent, "key_scale": 108}
        return [(pre + _render_chunk_text(texts, st, color), start, end)]

    if theme == "mono":
        up = [w.upper() for w in texts]
        highlight = _pick_highlight_word(up)
        parts, used = [], False
        for w in up:
            if highlight is not None and not used and w == highlight:
                fn, sc, _c = _pick_emph(style, lowercase_ok=False)
                parts.append(f"{{\\1c{accent}\\u1\\fscx{sc}\\fscy{sc}{fn}}}{w}"
                             f"{{\\1c{color}\\u0\\fscx100\\fscy100{_emph_reset(style)}}}")
                used = True
            else:
                parts.append(w)
        pre = (f"{{\\1c{color}\\fad(40,0)\\fscx85\\fscy85\\t(0,120,\\fscx100\\fscy100)}}")
        return [(pre + " ".join(parts), start, end)]

    if theme == "neon":
        up = [w.upper() for w in texts]
        highlight = _pick_highlight_word(up)
        parts, used = [], False
        for w in up:
            if highlight is not None and not used and w == highlight:
                fn, sc, _c = _pick_emph(style, lowercase_ok=False)
                parts.append(f"{{\\u1\\1c{accent}\\fscx{sc}\\fscy{sc}{fn}}}{w}"
                             f"{{\\u0\\1c&HFFFFFF&\\fscx100\\fscy100{_emph_reset(style)}}}")
                used = True
            else:
                parts.append(w)
        body = " ".join(parts)
        plain = " ".join(up)
        pulse = "\\fscx92\\fscy92\\t(0,140,\\fscx104\\fscy104)\\t(140,260,\\fscx100\\fscy100)"
        glow = f"{{\\fad(50,0){pulse}\\bord7\\blur8\\3c{accent}\\1c{accent}}}"
        crisp = f"{{\\fad(50,0){pulse}\\bord2\\blur0\\3c&H2A1405&\\1c&HFFFFFF&}}"
        return [(glow + plain, start, end, 0), (crisp + body, start, end, 1)]

    # classic
    return [(_render_chunk_text(texts, style, color), start, end)]


def _chunks_to_ass(chunks: list, style: dict) -> str:
    """
    chunks: список (text, start_sec, end_sec)
    Повертає повний ASS-файл з заголовком і подіями.
    PlayResX/Y задаємо 1080×1920 — відповідає нормалізованому відео.
    Fontsize/MarginV беруться зі style — різні для кожної платформи.
    """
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
        f"&H00FFFFFF,&H00000000,&H80000000,"  # білий текст, чорна обводка, напівпрозорий shadow
        f"{style.get('bold', -1)},0,0,0,100,100,0,0,1,{style['outline']},{style['shadow']},"
        f"2,20,20,{style['margin_v']},1\n"       # Alignment=2 (знизу по центру)
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    for ch in chunks:
        text, start, end = ch[0], ch[1], ch[2]
        layer = ch[3] if len(ch) > 3 else 0
        s = _seconds_to_ass_time(start)
        e = _seconds_to_ass_time(end)
        events.append(f"Dialogue: {layer},{s},{e},Default,,0,0,0,,{text}")
    return header + "\n".join(events) + "\n"


def save_ass(content: str) -> str:
    """Зберігає ASS-файл у TMP_DIR і повертає шлях до нього."""
    path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}.ass")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    return path
