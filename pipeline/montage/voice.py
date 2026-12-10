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
1) інструкція монтажеру (як монтувати);
2) текст озвучки — те, що має звучати у відео. Його позначають фразами на
   кшталт «а тепер озвуч цим», «виріж цей шматок і підстав під монтаж», «далі
   текст для відео», «це голос за кадром».

Поверни JSON:
{{"voiceover": [[від, до]],   // номери першого й останнього слова кожного шматка озвучки; [] якщо озвучки немає
  "instruction": "...",       // лише інструкція монтажеру, словами автора; "" якщо її немає
  "remove_voiceover": false}} // true лише якщо автор просить прибрати раніше додану озвучку

Правила:
- Службові фрази («а тепер озвуч оцим», «кінець озвучки») в озвучку НЕ входять.
- Якщо раніше автор сказав, що наступне повідомлення — озвучка, або все
  повідомлення є готовим текстом для глядача, озвучка — все повідомлення.
- Звичайна інструкція («зроби динамічно, додай чакри») — це НЕ озвучка.
- Якщо автор сам виправився чи повторив фразу, бери останній чистий дубль.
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
    return {"ranges": sorted(ranges), "instruction": str(data.get("instruction") or "").strip(),
            "remove": bool(data.get("remove_voiceover"))}


def cut(src: str, words: list, ranges: list, out_path: str) -> tuple:
    """
    Вирізає шматки озвучки у out_path (ogg/opus). Повертає (тривалість,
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
                    "-map", "[a]", "-c:a", "libopus", "-b:a", "64k", out_path], check=True, capture_output=True)
    return offset, phrases
