"""
Озвучка з голосового: у тому самому повідомленні автор і пояснює монтаж, і
начитує текст («...а тепер озвуч оцим: ...»). Whisper дає слова з таймкодами,
GPT показує, які з них — озвучка, ffmpeg вирізає саме цей шматок.
"""

from pipeline import cancel
import json
import subprocess

from config import OPENAI_API_KEY

SPLIT_PROMPT = """\
Автор надиктував голосове повідомлення для монтажу відео. Тобі дають слова з
номерами. Раніше надіслані інструкції (контекст): «{prior}».

У повідомленні може бути:
1) ІНСТРУКЦІЯ монтажеру — усе, що автор каже про відео: як монтувати, про що ролик,
   яку ідею/тезу показати, що намалювати чи підписати, який стиль. Опис змісту
   («ми ведемо недільний формат…», «це відео про…») — ТЕЖ інструкція: це ідея, яку
   монтажер має передати анімаціями, написами й субтитрами, а не текст для озвучки.
2) ТЕКСТ ОЗВУЧКИ — лише якщо автор ЯВНО каже, що цей шматок має ЗВУЧАТИ у відео:
   «озвуч цим», «а тепер озвучка», «аудіодорожка моя буде отака», «це голос за кадром»,
   «підстав під монтаж цей текст», «виріж цей шматок і накладі як звук».

Поверни JSON:
{{"voiceover": [[від, до]],   // номери першого й останнього слова шматка озвучки; [] якщо немає ЯВНОГО маркера
  "instruction": "...",       // уся решта слів автора ДОСЛІВНО (нічого не скорочуй і не пересказуй, включно з описом ідеї); "" лише якщо інструкції справді немає
  "remove_voiceover": false}} // true лише якщо автор просить прибрати раніше додану озвучку

Правила:
- Сумніваєшся — це НЕ озвучка: voiceover = [].
- Службові фрази («а тепер озвуч оцим») в озвучку не входять, а в instruction не потрібні.
- Якщо раніше автор сказав, що наступне повідомлення — озвучка, озвучка — усе повідомлення.
- Не вигадуй і не змінюй слова: instruction — це слова автора, що лишились.
- Якщо автор сам виправився чи повторив фразу, для озвучки бери останній чистий дубль.
"""


def transcribe(path: str) -> tuple:
    """Повертає (текст, [{"w","start","end"}])."""
    from openai import OpenAI
    with open(path, "rb") as f:
        r = OpenAI(api_key=OPENAI_API_KEY).audio.transcriptions.create(
            model="whisper-1", file=f, response_format="verbose_json", timestamp_granularities=["word"])
    words = []
    for w in r.words or []:
        get = w.get if isinstance(w, dict) else lambda k, w=w: getattr(w, k)
        words.append({"w": get("word"), "start": float(get("start")), "end": float(get("end"))})
    return (r.text or "").strip(), words


def split(words: list, prior: str = "") -> dict:
    """{"ranges": [(i, j)], "instruction": str, "remove": bool}"""
    from openai import OpenAI
    listing = " ".join(f"[{i}]{w['w']}" for i, w in enumerate(words))
    resp = OpenAI(api_key=OPENAI_API_KEY).chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "system", "content": SPLIT_PROMPT.format(prior=prior or "немає")},
                  {"role": "user", "content": listing}],
        temperature=0,
        response_format={"type": "json_object"},
    )
    data = json.loads(resp.choices[0].message.content)
    ranges = []
    for pair in data.get("voiceover") or []:
        try:
            i, j = int(pair[0]), int(pair[1])
        except (ValueError, TypeError, IndexError):
            continue
        i, j = max(0, i), min(len(words) - 1, j)
        if j >= i:
            ranges.append((i, j))
    ranges = sorted(ranges)
    if ranges:
        used = {k for i, j in ranges for k in range(max(0, i - 3), min(len(words), j + 1))}
        rest = " ".join(w["w"].strip() for k, w in enumerate(words) if k not in used)
        instruction = str(data.get("instruction") or "").strip() or rest
    else:                                  # без озвучки — усе повідомлення є інструкцією, слово в слово
        instruction = " ".join(w["w"].strip() for w in words)
    return {"ranges": ranges, "instruction": instruction, "remove": bool(data.get("remove_voiceover"))}


def cut(src: str, words: list, ranges: list, out_path: str) -> tuple:
    """
    Вирізає шматки озвучки у out_path (mp3). Повертає (тривалість,
    фрази з таймкодами вже вирізаного аудіо — для планувальника).
    """
    parts, phrases, offset = [], [], 0.0
    for n, (i, j) in enumerate(ranges):
        # невеликий запас по краях, але не залазимо на сусідні слова
        lo = words[i - 1]["end"] if i else 0.0
        a = max(min(lo, words[i]["start"]), words[i]["start"] - 0.15)
        b = words[j]["end"] + 0.35
        if j + 1 < len(words):
            b = min(b, max(words[j]["end"], words[j + 1]["start"]))
        parts.append(f"[0:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS[p{n}]")
        for k in range(i, j + 1, 7):
            chunk = words[k:min(k + 7, j + 1)]
            phrases.append({"start": round(offset + chunk[0]["start"] - a, 1),
                            "text": " ".join(w["w"].strip() for w in chunk)})
        offset += b - a
    labels = "".join(f"[p{n}]" for n in range(len(ranges)))
    parts.append(f"{labels}concat=n={len(ranges)}:v=0:a=1,loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000[a]")
    cancel.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-filter_complex", ";".join(parts),
                    "-map", "[a]", "-c:a", "libmp3lame", "-b:a", "128k", out_path], check=True, capture_output=True)
    return offset, phrases
