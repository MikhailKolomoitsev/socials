"""
Єдине місце, де бот звертається до текстової моделі OpenAI (плани вставок, хуків,
обкладинок, монтажу; підписи). Модель — config.TEXT_MODEL.
"""

import logging

from config import OPENAI_API_KEY, TEXT_EFFORT, TEXT_MODEL

logger = logging.getLogger(__name__)

# Запасна модель, якщо TEXT_MODEL не відповіла (OpenAI вимикає gpt-4o 14.01.2027)
FALLBACK_MODEL = "gpt-6-luna"
# «Роздуми» моделі теж рахуються в ліміт відповіді, тому він із запасом
MAX_TOKENS = 6000


def ask(name: str, system: str, user, as_json: bool = True) -> str:
    """Відповідь моделі текстом. user — рядок або список частин (текст + кадри)."""
    from openai import OpenAI, APIStatusError
    client = OpenAI(api_key=OPENAI_API_KEY)
    kwargs = {"response_format": {"type": "json_object"}} if as_json else {}
    for model in dict.fromkeys((TEXT_MODEL, FALLBACK_MODEL)):
        last = model == FALLBACK_MODEL
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                # extra_body: встановлена версія SDK ще не знає цих параметрів
                extra_body={"max_completion_tokens": MAX_TOKENS, "reasoning_effort": TEXT_EFFORT},
                **kwargs,
            )
            text = (resp.choices[0].message.content or "").strip()
            u = resp.usage
            if u:
                logger.info(f"GPT [{name}] {model}: вхід {u.prompt_tokens}, вихід {u.completion_tokens} токенів")
            if text:
                return text
            error = RuntimeError(f"{model}: порожня відповідь ({resp.choices[0].finish_reason})")
        except APIStatusError as e:
            # 401 (ключ) і 429 (баланс/ліміт) — спільні для всіх моделей, друга не допоможе
            if last or e.status_code in (401, 429):
                raise
            error = e
        if last:
            raise error
        logger.warning(f"GPT [{name}] {model} не відповіла ({error}), пробую {FALLBACK_MODEL}")
