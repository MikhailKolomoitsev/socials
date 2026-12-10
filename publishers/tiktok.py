"""
Публікація відео в TikTok через Content Posting API v2.
Документація: https://developers.tiktok.com/doc/content-posting-api-get-started-upload-content

Без App Review (без аудиту) TikTok дозволяє лише "draft upload" —
відео потрапляє у вхідні (inbox) акаунта, і власник має сам відкрити
сповіщення і натиснути "Опублікувати" в самому TikTok. Це навмисний
вибір (без публічного, погодженого додатку): жодного автопостингу
від імені TikTok, тільки доставка в чернетки.

Потрібен лише scope: video.upload
"""

import logging
import time
from datetime import datetime

import requests

from pipeline import cancel

import db
from config import (
    TIKTOK_ACCESS_TOKEN,
    TIKTOK_CLIENT_KEY,
    TIKTOK_CLIENT_SECRET,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://open.tiktokapis.com/v2"


def get_valid_access_token() -> str:
    """
    Повертає актуальний access_token.

    Пріоритет:
      1. Токен, отриманий через Login Kit (OAuth) і збережений у БД —
         автоматично оновлюється через refresh_token, якщо протермінований.
      2. TIKTOK_ACCESS_TOKEN з .env — fallback для ручного тестування,
         поки OAuth не пройдено.
    """
    tokens = db.get_tiktok_tokens()
    if not tokens:
        if not TIKTOK_ACCESS_TOKEN:
            raise RuntimeError(
                "Немає TikTok токена: пройди /auth/tiktok/login або задай TIKTOK_ACCESS_TOKEN."
            )
        return TIKTOK_ACCESS_TOKEN

    expires_at = datetime.fromisoformat(tokens["expires_at"])
    if datetime.now() < expires_at:
        return tokens["access_token"]

    # Токен протермінований — оновлюємо через refresh_token.
    resp = requests.post(
        "https://open.tiktokapis.com/v2/oauth/token/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": TIKTOK_CLIENT_KEY,
            "client_secret": TIKTOK_CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if "access_token" not in data:
        raise RuntimeError(f"Не вдалось оновити TikTok токен: {data}")

    db.save_tiktok_tokens(
        open_id=data.get("open_id", tokens["open_id"]),
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token", tokens["refresh_token"]),
        expires_in=data.get("expires_in", 86400),
    )
    return data["access_token"]


def publish_video(video_url: str, caption: str, cover_image_url: str = None) -> str:
    """
    Закидає відео в TikTok "чернетки" (inbox draft upload) через URL.

    Це НЕ автопостинг: TikTok надішле власнику акаунта сповіщення,
    і він має сам відкрити TikTok і натиснути "Опублікувати". Це
    свідомий вибір, щоб не проходити повний App Review (Direct Post
    API вимагає аудиту і не призначений для особистих/непублічних
    застосунків).

    Args:
        video_url: публічний URL відео (S3)
        caption: підпис до відео (тут не використовується TikTok'ом —
                 inbox-флоу не приймає title/опис, власник дописує
                 підпис сам у застосунку перед публікацією)
        cover_image_url: не використовується inbox-флоу (залишено
                 для сумісності викликів)

    Returns:
        publish_id (ідентифікатор завдання на завантаження в TikTok)
    """
    headers = {
        "Authorization": f"Bearer {get_valid_access_token()}",
        "Content-Type": "application/json; charset=UTF-8",
    }

    body = {
        "source_info": {
            "source": "PULL_FROM_URL",
            "video_url": video_url,
        },
    }

    resp = requests.post(
        f"{BASE_URL}/post/publish/inbox/video/init/",
        headers=headers,
        json=body,
        timeout=30,
    )
    if resp.status_code != 200:
        # raise_for_status() ховає тіло відповіді TikTok (де саме і написано
        # справжню причину, напр. url_ownership_unverified / scope_not_authorized /
        # spam_risk_too_many_pending_share) — піднімаємо тіло явно, щоб бачити
        # його в Railway-логах замість голого "403 Forbidden".
        raise RuntimeError(f"TikTok publish HTTP {resp.status_code}: {resp.text}")
    data = resp.json()

    if data.get("error", {}).get("code") != "ok":
        raise RuntimeError(f"TikTok publish error: {data}")

    publish_id = data["data"]["publish_id"]
    return _wait_for_publish(publish_id, headers)


def get_video_views(video_id: str) -> int:
    """
    Читає кількість переглядів відео через Research API.

    Args:
        video_id: TikTok video ID

    Returns:
        Кількість переглядів
    """
    headers = {
        "Authorization": f"Bearer {get_valid_access_token()}",
        "Content-Type": "application/json",
    }

    resp = requests.post(
        f"{BASE_URL}/video/query/",
        headers=headers,
        json={
            "filters": {"video_ids": [video_id]},
            "fields": "id,view_count,like_count,share_count",
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()

    videos = data.get("data", {}).get("videos", [])
    if not videos:
        return 0

    return videos[0].get("view_count", 0)


def list_recent_public_videos(max_count: int = 20) -> list:
    """
    Читає список ПУБЛІЧНИХ відео акаунта (вже опубліковані власником вручну
    з чернеток) разом з реальними переглядами — через Display API
    (POST /v2/video/list/, потрібен scope video.list).

    На відміну від get_video_views() (Research API, вимагає знати video_id
    заздалегідь), цей ендпоінт сам віддає список останніх відео акаунта —
    саме те, що треба, щоб дізнатись "що вже опубліковано і скільки набрало".

    Returns:
        Список словників, найновіші перші:
        [{"id", "create_time" (datetime), "view_count", "like_count",
          "share_count", "cover_image_url", "share_url"}, ...]
    """
    headers = {
        "Authorization": f"Bearer {get_valid_access_token()}",
        "Content-Type": "application/json",
    }

    resp = requests.post(
        f"{BASE_URL}/video/list/",
        headers=headers,
        params={
            "fields": "id,create_time,cover_image_url,share_url,view_count,like_count,comment_count,share_count"
        },
        json={"max_count": min(max_count, 20)},
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"TikTok video.list HTTP {resp.status_code}: {resp.text}")
    data = resp.json()

    if data.get("error", {}).get("code") not in ("ok", None):
        raise RuntimeError(f"TikTok video.list error: {data}")

    videos = data.get("data", {}).get("videos", [])
    for v in videos:
        v["create_time"] = datetime.fromtimestamp(v["create_time"])
    return videos


def _wait_for_publish(publish_id: str, headers: dict, max_retries: int = 40, poll_interval: int = 10) -> str:
    """
    Чекає поки TikTok обробить відео і завантажить його у "чернетки".

    Для inbox-флоу (без App Review) PUBLISH_COMPLETE означає лише, що
    відео успішно дійшло до вхідних TikTok-акаунта — НЕ що його вже
    опубліковано. "publicaly_available_post_id" тут відсутній, бо
    публікацію довершує сам власник вручну в застосунку TikTok.

    max_retries=40 × poll_interval=10с ≈ 6.7 хв бюджету очікування.
    Попередній ліміт (10×10с=100с) був закороткий: 14.08.2026 queue #24
    отримав RuntimeError("TikTok publish timed out") і впав у 'failed' —
    БЕЗ db.set_tiktok_published і без нагадування в Telegram — хоча відео
    реально ДІЙШЛО до чернеток TikTok (власник бачив його в застосунку).
    TikTok просто не встиг повернути PUBLISH_COMPLETE за 100с опитування.

    Якщо й після max_retries статус так і не став остаточним — НЕ піднімаємо
    виняток: init-запит (post/publish/inbox/video/init/) уже підтвердив, що
    TikTok прийняв відео, тож найімовірніше воно просто обробляється довше
    за наш бюджет очікування. Повертаємо publish_id як є, щоб queue_runner
    все одно позначив відео опублікованим і надіслав нагадування — реальним
    провалом вважаємо лише явну відповідь TikTok FAILED/CANCELLED.
    """
    status = None
    for attempt in range(max_retries):
        resp = requests.post(
            f"{BASE_URL}/post/publish/status/fetch/",
            headers=headers,
            json={"publish_id": publish_id},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        status = data.get("data", {}).get("status")

        if status == "PUBLISH_COMPLETE":
            post_ids = data["data"].get("publicaly_available_post_id")
            return post_ids[0] if post_ids else publish_id
        elif status in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"TikTok publish failed: {data}")

        cancel.sleep(poll_interval)

    logger.warning(
        f"TikTok publish_id={publish_id}: статус не підтвердився за "
        f"{max_retries * poll_interval}с опитування (останній статус: {status!r}). "
        "Init-запит підтвердив прийняття відео TikTok'ом — вважаємо це "
        "ймовірним успіхом (не FAILED/CANCELLED) і повертаємо publish_id."
    )
    return publish_id
