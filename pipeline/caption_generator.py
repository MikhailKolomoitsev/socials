"""
Генерація підпису (caption) для Instagram Reels через GPT-4o.

Стиль: живий, наче написаний людиною — дотепний, щирий, іноді з природньою
"людською" помилкою або розмовним скороченням. Хук на першому рядку,
релевантні хештеги (мікс нішевих + широких), CTA в кінці.
"""

import logging
import re

from config import OPENAI_API_KEY

logger = logging.getLogger(__name__)

# ── Системні промпти ───────────────────────────────────────────────────────────

_INSTAGRAM_SYSTEM = """\
Ти — SMM-менеджер Instagram-блогу про гіпнотерапію та ментальне здоров'я.
Пишеш підписи живо і щиро, з емпатією, але без пафосу.

СТИЛЬ:
- Перший рядок — хук (питання, влучна думка, або щось що миттєво відгукується). Має змусити натиснути "ще".
- 3-5 рядків основного тексту: по суті, але без лекції. Можна поділитись особистим спостереженням або кумедним моментом з практики.
- CTA: збережи / поділись / напиши в коментарях що думаєш / відправ тому хто це зараз потребує.
- Пустий рядок, потім РІВНО 5 хештегів (Instagram не приймає більше): 3 нішеві за темою відео + 2 ширші тематичні. Без списку ключових слів після них.
- Мова: українська (або та, якою говорять у транскрипції).
- Довжина тексту без хештегів: 200-400 символів.
- Іноді — легка "людська" деталь: розмовна конструкція, три крапки, особисте "я", скорочення.\
"""


# ── Публічний інтерфейс ────────────────────────────────────────────────────────

def generate_caption(transcript: str) -> str:
    """
    Генерує підпис для публікації на основі транскрипції відео.

    Args:
        transcript: текст транскрипції

    Returns:
        Готовий caption-рядок із хештегами
    """
    if not OPENAI_API_KEY:
        logger.warning("OPENAI_API_KEY не задано — використовую базовий caption")
        return _fallback(transcript)

    try:
        from openai import OpenAI
        client = OpenAI(api_key=OPENAI_API_KEY)

        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": _INSTAGRAM_SYSTEM},
                {
                    "role": "user",
                    "content": (
                        f"Транскрипція відео (до 1500 символів):\n\n"
                        f"{transcript[:1500]}"
                    ),
                },
            ],
            temperature=0.92,   # трохи вище за дефолт — менше шаблонності
            max_tokens=450,
        )
        text = response.choices[0].message.content.strip()
        return limit_hashtags(text)

    except Exception as e:
        logger.warning(f"GPT-4o caption generation failed ({e}), using fallback")
        return _fallback(transcript)


# ── Внутрішні утиліти ─────────────────────────────────────────────────────────

def limit_hashtags(text: str, limit: int = 5) -> str:
    """Лишає перші limit хештегів: Instagram обмежив їх до 5 на публікацію."""
    seen = 0

    def keep(m):
        nonlocal seen
        seen += 1
        return m[0] if seen <= limit else ""
    return re.sub(r"[ \t]*#\w[\w'’]*", keep, text).strip()


def _fallback(transcript: str) -> str:
    """Базовий caption без GPT — на випадок недоступності OpenAI."""
    base = (transcript or "").strip()[:200] or "Новий відео"
    return (
        f"{base}\n\n"
        "#гіпнотерапія #підсвідомість #психологія #ментальнездоровя #самопізнання"
    )
