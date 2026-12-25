"""
Публікація YouTube Shorts через YouTube Data API v3.
Документація: https://developers.google.com/youtube/v3/guides/uploading_a_video

На відміну від TikTok (inbox-чернетки без App Review) і Instagram (ручна
кнопка), YouTube дозволяє СПРАВЖНЮ автопублікацію для особистого каналу
власника — без App Review. Тому весь виклик тут одноразовий і повністю
автоматичний (main.py:_process_video_file/_process_drive_file, одразу
після обробки), без жодної кнопки в Telegram.

YouTube Data API НЕ вміє "pull from URL" (на відміну від TikTok/Instagram) —
відео завантажується resumable upload'ом напряму з локального файлу, тому
publish_short() викликається ДО видалення тимчасових файлів (finally-блок
пайплайну), з local-шляхом, а не з S3 URL.

Потрібен scope: https://www.googleapis.com/auth/youtube (ширший за
youtube.upload — інакше thumbnails().set() для кастомної обкладинки Shorts
падає з insufficientPermissions).
"""

import logging
import os
import tempfile
import uuid
from datetime import datetime, timedelta

import requests

from pipeline import cancel

import db
from config import YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET

logger = logging.getLogger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
WEBSITE_URL = "https://kolomoitsev.com/"


def get_valid_access_token() -> str:
    """
    Повертає актуальний access_token, оновлюючи через refresh_token, якщо
    протермінований (Google access_token живе лише ~1 годину).
    """
    tokens = db.get_youtube_tokens()
    if not tokens:
        raise RuntimeError(
            "Немає YouTube токена: пройди /auth/youtube/login."
        )

    expires_at = datetime.fromisoformat(tokens["expires_at"])
    if datetime.now() < expires_at - timedelta(minutes=2):
        return tokens["access_token"]

    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": YOUTUBE_CLIENT_ID,
            "client_secret": YOUTUBE_CLIENT_SECRET,
            "refresh_token": tokens["refresh_token"],
            "grant_type": "refresh_token",
        },
        timeout=15,
    )
    data = resp.json()
    if "access_token" not in data:
        raise RuntimeError(
            f"Не вдалось оновити YouTube токен (можливо, доступ відкликано — "
            f"потрібно пройти /auth/youtube/login заново): {data}"
        )

    db.save_youtube_tokens(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),  # Google часто НЕ повертає новий — save_youtube_tokens лишає старий
        expires_in=data.get("expires_in", 3600),
    )
    return data["access_token"]


# Ліміт опису YouTube — 5000 БАЙТІВ (кирилиця — 2 байти на літеру) і без «<» «>»;
# інакше invalidDescription. Лишаємо запас на посилання й #Shorts.
MAX_DESCRIPTION_BYTES = 4800
CHUNK = 8 * 1024 * 1024         # шматками — щоб завантаження можна було скасувати


def _clean(text: str, keep_lines: bool = False) -> str:
    text = (text or "").replace("<", "").replace(">", "")
    return text.strip() if keep_lines else " ".join(text.split())


def _clip_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    return text if len(raw) <= limit else raw[:limit].decode("utf-8", "ignore").rstrip() + "…"


def _resolve_thumbnail_path(cover_source: str) -> tuple[str, bool]:
    """
    cover_source — або локальний шлях (обкладинка ще не видалена, для
    автопублікації), або S3 URL (ручна публікація з "📺 Неопубліковані
    Shorts" — локальний файл уже прибраний). Повертає (шлях, чи тимчасовий).
    """
    if cover_source.startswith("http://") or cover_source.startswith("https://"):
        resp = requests.get(cover_source, timeout=30)
        resp.raise_for_status()
        tmp_path = os.path.join(tempfile.gettempdir(), f"yt_thumb_{uuid.uuid4().hex}.jpg")
        with open(tmp_path, "wb") as f:
            f.write(resp.content)
        return tmp_path, True
    return cover_source, False


def set_thumbnail(youtube, video_id: str, cover_source: str) -> None:
    """Встановлює ту саму обкладинку, що йде в TikTok/Instagram, як thumbnail
    Short'а. Не критична — виклик обгорнутий у try/except на боці publish_short,
    щоб провал (напр. канал не верифікований — youtubeSignupRequired) не валив
    саму публікацію відео."""
    from googleapiclient.http import MediaFileUpload

    thumb_path, is_temp = _resolve_thumbnail_path(cover_source)
    try:
        youtube.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(thumb_path)).execute()
    finally:
        if is_temp:
            os.remove(thumb_path)


def publish_short(
    local_video_path: str, title: str, description: str = "", cover_source: str = None,
    publish_at: datetime = None,
) -> str:
    """
    Заливає локальний файл як YouTube Short (публічно, одразу).

    YouTube автоматично класифікує вертикальне відео <=3 хв як Short —
    достатньо правильного aspect ratio (уже 9:16 з пайплайну) і/або хештегу
    #Shorts в description. title обрізається до 100 символів (ліміт YouTube).

    До description ЗАВЖДИ дописується посилання на сайт (WEBSITE_URL) —
    для обох шляхів публікації (автоматичного й ручного з "📺 Неопубліковані
    Shorts"), бо додається тут, в одному спільному місці для обох викликів.

    cover_source (опційно) — та сама обкладинка, що й для TikTok/Instagram
    (локальний шлях або S3 URL); встановлюється через thumbnails().set()
    після завантаження відео. Потребує каналу, верифікованого номером
    телефону в YouTube Studio, інакше Google поверне youtubeSignupRequired —
    саме відео при цьому все одно публікується.

    publish_at (опційно, aware-datetime UTC) — відкладена публікація: відео
    вантажиться одразу як private з status.publishAt, і YouTube саме робить
    його публічним у цей час (черга з інтервалом, main.py/db.reserve_youtube_slot).
    Без publish_at — public одразу.

    Returns:
        YouTube video ID (https://youtube.com/shorts/<id>)
    """
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    from google.oauth2.credentials import Credentials

    creds = Credentials(token=get_valid_access_token())
    youtube = build("youtube", "v3", credentials=creds)

    description = _clip_bytes(_clean(description, keep_lines=True), MAX_DESCRIPTION_BYTES)
    if WEBSITE_URL not in description:
        description = f"{description}\n\n🔗 {WEBSITE_URL}".strip()
    if "#shorts" not in description.lower():
        description = f"{description}\n\n#Shorts".strip()

    body = {
        "snippet": {
            "title": (_clean(title) or "Short")[:100],
            "description": description,
            "categoryId": "22",  # People & Blogs
        },
        "status": {
            "privacyStatus": "private" if publish_at else "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    if publish_at:
        body["status"]["publishAt"] = publish_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    media = MediaFileUpload(local_video_path, mimetype="video/mp4", resumable=True, chunksize=CHUNK)

    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        if request.resumable_progress + CHUNK >= media.size():
            cancel.seal()       # після останнього шматка відео вже на YouTube — скасувати пізно
        else:
            cancel.check()
        status, response = request.next_chunk()
        if status:
            logger.info(f"YouTube upload: {int(status.progress() * 100)}%")

    video_id = response["id"]

    if cover_source:
        try:
            set_thumbnail(youtube, video_id, cover_source)
        except Exception as e:
            logger.warning(f"Не вдалось встановити обкладинку для Short {video_id}: {e}")

    return video_id
