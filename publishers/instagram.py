"""
Публікація Reels в Instagram через Instagram API with Instagram Login
(Business Login) — graph.instagram.com.
Документація: https://developers.facebook.com/docs/instagram-platform/content-publishing

Потрібні permissions: instagram_business_basic, instagram_business_content_publish
(старі instagram_basic/instagram_content_publish — deprecated 27.01.2025).

Цей флоу НЕ потребує прив'язки Facebook Page: IG_USER_ID береться напряму
з токена, отриманого через /auth/instagram/login (webapp/server.py), а не
зі статичної INSTAGRAM_BUSINESS_ACCOUNT_ID.
"""

import logging
import re
import time
from datetime import datetime, timedelta

import requests

from pipeline import cancel


import db
from config import (
    INSTAGRAM_ACCESS_TOKEN,
    INSTAGRAM_BUSINESS_ACCOUNT_ID,
)

logger = logging.getLogger(__name__)

GRAPH_URL = "https://graph.instagram.com/v23.0"
TOKEN_REFRESH_BEFORE_EXPIRY = timedelta(days=10)


def _redact(text: str) -> str:
    return re.sub(r"(access_token|client_secret)=[^&\s'\")]+", r"\1=***", text)


def call_api(method: str, url: str, **kwargs) -> dict:
    """Запит до Graph API. Токен іде в URL, тому стандартні помилки requests показали б
    його в чаті й логах — ховаємо його, а натомість показуємо причину від Meta."""
    try:
        resp = requests.request(method, url, **kwargs)
    except requests.exceptions.RequestException as e:
        raise type(e)(_redact(str(e))) from None
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or "error" in data:
        err = data.get("error")
        if isinstance(err, dict):
            reason = err.get("error_user_msg") or err.get("message") or str(err)
        else:
            reason = str(err or resp.text[:300])
        raise RuntimeError(f"Instagram API {resp.status_code}: {_redact(reason)}")
    return data


def _get_valid_token_and_user_id(strict: bool = False):
    """
    Повертає (access_token, ig_user_id).

    Пріоритет:
      1. Токен, отриманий через Business Login (OAuth) і збережений у БД —
         автоматично оновлюється через graph.instagram.com/refresh_access_token,
         якщо протермінований.
      2. INSTAGRAM_ACCESS_TOKEN/INSTAGRAM_BUSINESS_ACCOUNT_ID з .env — fallback
         для ручного тестування, поки OAuth не пройдено.
    """
    tokens = db.get_instagram_tokens()
    if not tokens:
        if not INSTAGRAM_ACCESS_TOKEN or not INSTAGRAM_BUSINESS_ACCOUNT_ID:
            raise RuntimeError(
                "Немає Instagram токена: пройди /auth/instagram/login або "
                "задай INSTAGRAM_ACCESS_TOKEN/INSTAGRAM_BUSINESS_ACCOUNT_ID."
            )
        return INSTAGRAM_ACCESS_TOKEN, INSTAGRAM_BUSINESS_ACCOUNT_ID

    expires_at = datetime.fromisoformat(tokens["expires_at"])
    if datetime.now() < expires_at - TOKEN_REFRESH_BEFORE_EXPIRY:
        return tokens["access_token"], tokens["ig_user_id"]

    # Оновлюємо ЗАЗДАЛЕГІДЬ: Instagram дозволяє refresh лише поки токен ще
    # валідний — після закінчення (60 днів) refresh повертає code 190 і
    # лишається тільки пройти /auth/instagram/login заново.
    try:
        data = call_api(
            "GET", "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": tokens["access_token"]},
            timeout=15,
        )
    except Exception as e:
        if datetime.now() < expires_at and not strict:      # старий токен ще живий — збій оновлення не зриває публікацію
            logger.warning(f"Instagram токен поки не оновився, працюю зі старим: {e}")
            return tokens["access_token"], tokens["ig_user_id"]
        raise RuntimeError(
            f"Не вдалось оновити Instagram токен (протух, потрібно пройти "
            f"/auth/instagram/login заново): {e}"
        ) from None

    db.save_instagram_tokens(
        ig_user_id=tokens["ig_user_id"],
        access_token=data["access_token"],
        expires_in=data.get("expires_in", 5184000),
    )
    return data["access_token"], tokens["ig_user_id"]


def get_valid_token_and_user_id(strict: bool = False):
    """strict=True — невдале оновлення токена є помилкою, навіть якщо старий ще живий
    (для щоденної перевірки, щоб попередити заздалегідь).

    Публічна обгортка над _get_valid_token_and_user_id() — для повторного
    використання тієї самої логіки токенів (DB + auto-refresh) з інших
    модулів (напр. publishers/instagram_dm.py), без дублювання коду."""
    return _get_valid_token_and_user_id(strict)


def test_connection(image_url: str = "https://picsum.photos/1080/1920") -> dict:
    """
    Перевіряє, чи ПРАЦЮВАТИМЕ публікація в Instagram — БЕЗ реальної
    публікації. Створює media container (крок 1 з publish_reel/publish_carousel)
    і чекає, поки Instagram його обробить, але НІКОЛИ не викликає
    media_publish — тобто нічого публічно не постить і не з'являється в
    стрічці/на профілі. Контейнер, що не опубліковано, сам "згорає" за
    ~24 години на боці Instagram.

    Підтверджує: токен валідний, дозволи (instagram_business_content_publish)
    видані, ig_user_id коректний, і Graph API може отримати доступ до наданого
    URL. Саме ці чотири речі й ламаються найчастіше — сама публікація (останній
    крок, media_publish) технічно ідентична й майже ніколи не падає окремо.

    Args:
        image_url: публічний URL тестового зображення (за замовчуванням —
                    випадкове фото з picsum.photos, щоб не залежати від S3)

    Returns:
        {"ok": True, "ig_user_id": ..., "container_id": ...}
    Raises:
        RuntimeError з точним текстом помилки від Meta, якщо щось не так.
    """
    access_token, ig_user_id = _get_valid_token_and_user_id()

    data = call_api(
        "POST",
        f"{GRAPH_URL}/{ig_user_id}/media",
        params={"image_url": image_url, "access_token": access_token},
        timeout=30,
    )
    if "id" not in data:
        raise RuntimeError(f"Instagram test container error: {data}")

    container_id = data["id"]
    _wait_for_container(container_id, access_token)

    return {"ok": True, "ig_user_id": ig_user_id, "container_id": container_id}


def publish_reel(video_url: str, caption: str, cover_url: str = None) -> str:
    """
    Публікує Reels в Instagram (двоетапний процес: create → publish).

    Args:
        video_url: публічний URL відео (S3)
        caption: підпис
        cover_url: обкладинка (S3 URL, 1080×1920)

    Returns:
        Instagram media ID
    """
    access_token, ig_user_id = _get_valid_token_and_user_id()
    container_id = _create_container(ig_user_id, access_token, video_url, caption, cover_url)
    _wait_for_container(container_id, access_token)
    cancel.seal()           # останній момент, коли ще можна не публікувати
    return _publish_container(ig_user_id, access_token, container_id)


def publish_carousel(image_urls: list, caption: str) -> str:
    """
    Публікує карусель (сторітейл) в Instagram: N окремих IMAGE-контейнерів
    ("carousel items"), потім один CAROUSEL-контейнер, що їх обʼєднує.

    Документація: https://developers.facebook.com/docs/instagram-platform/content-publishing#carousel-posts

    Args:
        image_urls: публічні URL слайдів (S3), у порядку показу. 2-10 штук.
        caption: підпис під каруселлю

    Returns:
        Instagram media ID
    """
    if not (2 <= len(image_urls) <= 10):
        raise ValueError(f"Instagram карусель приймає 2-10 зображень, отримано {len(image_urls)}")

    access_token, ig_user_id = _get_valid_token_and_user_id()

    child_ids = []
    for url in image_urls:
        child_id = _create_carousel_item(ig_user_id, access_token, url)
        child_ids.append(child_id)

    for child_id in child_ids:
        _wait_for_container(child_id, access_token)

    container_id = _create_carousel_container(ig_user_id, access_token, child_ids, caption)
    _wait_for_container(container_id, access_token)
    cancel.seal()           # останній момент, коли ще можна не публікувати
    return _publish_container(ig_user_id, access_token, container_id)


def _create_carousel_item(ig_user_id, access_token: str, image_url: str) -> str:
    """Крок 1 (на кожен слайд): окремий IMAGE-контейнер з is_carousel_item=true."""
    data = call_api(
        "POST",
        f"{GRAPH_URL}/{ig_user_id}/media",
        params={
            "image_url": image_url,
            "is_carousel_item": "true",
            "access_token": access_token,
        },
        timeout=30,
    )
    if "id" not in data:
        raise RuntimeError(f"Instagram carousel item error: {data}")
    return data["id"]


def _create_carousel_container(ig_user_id, access_token: str, child_ids: list, caption: str) -> str:
    """Крок 2: батьківський CAROUSEL-контейнер, що обʼєднує всі слайди."""
    data = call_api(
        "POST",
        f"{GRAPH_URL}/{ig_user_id}/media",
        params={
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
            "caption": caption,
            "access_token": access_token,
        },
        timeout=30,
    )
    if "id" not in data:
        raise RuntimeError(f"Instagram carousel container error: {data}")
    return data["id"]


def _create_container(ig_user_id, access_token: str, video_url: str, caption: str, cover_url: str = None) -> str:
    """Крок 1: Створюємо media container."""
    params = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": "true",
        "access_token": access_token,
    }

    if cover_url:
        params["cover_url"] = cover_url

    data = call_api(
        "POST",
        f"{GRAPH_URL}/{ig_user_id}/media",
        params=params,
        timeout=30,
    )

    if "id" not in data:
        raise RuntimeError(f"Instagram container error: {data}")

    return data["id"]


def _wait_for_container(container_id: str, access_token: str, max_retries: int = 40):
    """Чекає поки Instagram обробить відео.

    Можливі status_code: IN_PROGRESS, FINISHED, ERROR, EXPIRED (24 год без публікації).
    """
    network_errors = 0
    for attempt in range(max_retries):
        try:
            data = call_api(
                "GET",
                f"{GRAPH_URL}/{container_id}",
                params={
                    "fields": "status_code,status",
                    "access_token": access_token,
                },
                timeout=30,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            # Разовий збій мережі/SSL-handshake до graph.instagram.com не має
            # валити публікацію: контейнер уже створено й обробляється на боці Meta.
            network_errors += 1
            if network_errors >= 4:
                raise
            cancel.sleep(15)
            continue
        network_errors = 0
        status = data.get("status_code")
        logger.info(f"Instagram container {container_id}: {status} (спроба {attempt + 1}/{max_retries})")

        if status == "FINISHED":
            return
        elif status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram processing failed: {data}")

        cancel.sleep(15)

    raise TimeoutError("Instagram container processing timed out")


def adapt_caption_for_instagram(tiktok_caption: str) -> str:
    """Запасний варіант, коли окремого підпису для Instagram немає й нема з чого
    його згенерувати (відео без мовлення)."""
    from pipeline.caption_generator import limit_hashtags
    caption = (tiktok_caption or "").replace("#fyp", "#reels").replace("#foryou", "#explore")
    return limit_hashtags(caption)


def _publish_container(ig_user_id, access_token: str, container_id: str) -> str:
    """Крок 2: Публікуємо готовий container."""
    data = call_api(
        "POST",
        f"{GRAPH_URL}/{ig_user_id}/media_publish",
        params={
            "creation_id": container_id,
            "access_token": access_token,
        },
        timeout=90,
    )

    if "id" not in data:
        raise RuntimeError(f"Instagram publish error: {data}")

    return data["id"]
