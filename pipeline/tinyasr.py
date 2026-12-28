"""
Розпізнавання мови TinyASR (https://github.com/dkaraush/tinyasr) — на самому сервері,
без API. Українська, російська й англійська; мову визначає tinylid.

  assets/tinyasr/tinyasr-linux-x86_64 — бінарник (код і збірка: tools/tinyasr-cli, GPL-3.0)
  assets/tinyasr/models/              — моделі, ~45 МБ; не в git, тягнуться під час збірки
                                        (nixpacks.toml) або при першому розпізнаванні

Бінарник працює окремим процесом: якщо він впаде, бот живий, а transcriber бере Whisper.
Під час збірки модуль запускають напряму, тож pipeline/config тут угорі не імпортуємо.
"""

import gzip
import hashlib
import json
import os
import tempfile
import threading

import requests

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets", "tinyasr")
BIN = os.getenv("TINYASR_BIN") or os.path.join(_ROOT, "tinyasr-linux-x86_64")
MODELS = os.path.join(_ROOT, "models")
_URL = "https://raw.githubusercontent.com/dkaraush/tinyasr/39021c5372df3d311c9968583c60331e03ab097b/models/"
_SHA256 = {                         # контрольні суми .gz
    "en-ru-uk.tzf": "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53",
    "silero_vad.onnx": "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
    "tinylid.bin": "3c5a84e8ef21c8245f07a9fe1f3ea2c0bf1366b2a2db7ecc26668d491ecf8e79",
}
THREADS = 4
LEAD = 0.5                          # с тиші перед записом: без неї губиться слово на самому початку
_lock = threading.Lock()


def ensure_models() -> None:
    os.makedirs(MODELS, exist_ok=True)
    with _lock:
        for name, sha in _SHA256.items():
            path = os.path.join(MODELS, name)
            if os.path.exists(path):
                continue
            r = requests.get(_URL + name + ".gz", timeout=60)
            r.raise_for_status()
            data = r.content
            if hashlib.sha256(data).hexdigest() != sha:
                raise RuntimeError(f"TinyASR: пошкоджений файл {name}")
            with open(path + ".part", "wb") as f:
                f.write(gzip.decompress(data))
            os.replace(path + ".part", path)


def transcribe(path: str) -> tuple[list, str]:
    """Аудіо чи відео → ([(слово, початок, кінець)], мова). RuntimeError — якщо мовлення
    не чути або мова не з тих, що знає модель."""
    from pipeline import cancel
    ensure_models()
    with tempfile.TemporaryDirectory() as tmp:
        pcm = os.path.join(tmp, "audio.pcm")
        ff = cancel.run(["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                         "-af", f"adelay={int(LEAD * 1000)}:all=1", "-f", "f32le", pcm], capture_output=True)
        if ff.returncode != 0:
            raise RuntimeError(f"ffmpeg: {ff.stderr.decode(errors='replace')[-300:]}")
        with open(pcm, "rb") as f:
            r = cancel.run([BIN, MODELS, str(THREADS)], stdin=f, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"tinyasr: код {r.returncode} {r.stderr.decode(errors='replace')[-300:]}")
    data = json.loads(r.stdout)
    if data["other"] != data["lang"] and data["other_p"] >= 0.8:
        raise RuntimeError(f"мова «{data['other']}» не підтримується")
    words = [(w["text"].strip(), max(0.0, round(w["start"] - LEAD, 3)), max(0.0, round(w["end"] - LEAD, 3)))
             for w in data["words"] if w["text"].strip()]
    if not words:
        raise RuntimeError("мовлення не знайдено")
    last = words[-1]
    if last[0].endswith("..."):     # так модель позначає обірваний кінець запису
        words[-1] = (last[0][:-3] + ".", *last[1:])
    return words, data["lang"]


if __name__ == "__main__":          # nixpacks.toml: завантажити моделі під час збірки
    try:
        ensure_models()
        print("TinyASR: моделі на місці")
    except Exception as e:          # не валимо збірку: спробуємо ще раз під час роботи
        print(f"TinyASR: моделі не завантажено ({e})")
