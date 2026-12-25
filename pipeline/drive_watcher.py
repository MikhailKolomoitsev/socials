"""
Google Drive інтеграція.

Дозволяє завантажувати відео з конкретної папки Drive без ліміту Telegram 20MB.

Workflow:
  1. Користувач закидає відео у папку TikTok Videos на Google Drive
  2. Бот кожні 5 хвилин перевіряє папку на нові файли (/scan_drive або авто)
  3. Бот завантажує файл напряму через Service Account і обробляє пайплайном

Налаштування:
  GOOGLE_SA_JSON       — JSON service account (компактний рядок)
  GOOGLE_DRIVE_FOLDER_ID — ID папки Google Drive (з URL: /folders/<ID>)
"""

import io
import json
import logging
import os
import re
import uuid

from pipeline import cancel
from config import TMP_DIR, GOOGLE_SA_JSON, GOOGLE_DRIVE_FOLDER_ID

logger = logging.getLogger(__name__)

# File ID-и що ЗАРАЗ в обробці (щоб не запускати двічі паралельно).
# Очищується при рестарті — нічого страшного, бо дублікати блокуються через БД.
_currently_processing: set = set()


def _build_service(write: bool = False):
    """Створює Drive API client через service account credentials.
    write=True — повний доступ (створення папок для режиму «Монтаж»); вимагає,
    щоб батьківська папка була розшарена на service account з роллю «Редактор»."""
    if not GOOGLE_SA_JSON:
        raise RuntimeError("GOOGLE_SA_JSON не задано — додай у Railway Variables")

    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    info = json.loads(GOOGLE_SA_JSON)
    creds = service_account.Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/drive" if write else "https://www.googleapis.com/auth/drive.readonly"],
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_all_videos(folder_id: str = None) -> list[dict]:
    """
    Повертає всі відеофайли у папці Drive (без фільтрації).
    Фільтрацію "вже оброблено" робить poll-job через БД по назві файлу.

    Кожен елемент: {"id": ..., "name": ..., "size": ..., "createdTime": ...}
    """
    fid = folder_id or GOOGLE_DRIVE_FOLDER_ID
    if not fid:
        raise RuntimeError("GOOGLE_DRIVE_FOLDER_ID не задано")

    service = _build_service()

    query = (
        f"'{fid}' in parents"
        " and mimeType contains 'video/'"
        " and trashed = false"
    )
    results = service.files().list(
        q=query,
        fields="files(id,name,size,createdTime,mimeType)",
        orderBy="createdTime desc",
        pageSize=50,
    ).execute()

    return results.get("files", [])


def create_folder(name: str, parent_id: str = None) -> tuple:
    """Створює папку в Drive (за замовчуванням усередині GOOGLE_DRIVE_FOLDER_ID).
    Повертає (folder_id, посилання). Папка успадковує доступ батьківської."""
    parent = parent_id or GOOGLE_DRIVE_FOLDER_ID
    if not parent:
        raise RuntimeError("GOOGLE_DRIVE_FOLDER_ID не задано")
    service = _build_service(write=True)
    f = service.files().create(
        body={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent]},
        fields="id,webViewLink",
        supportsAllDrives=True,
    ).execute()
    return f["id"], f.get("webViewLink") or f"https://drive.google.com/drive/folders/{f['id']}"


def list_folder_videos(folder_id: str) -> list[dict]:
    """Відео в папці в порядку завантаження (старі спочатку) — з нього береться
    нумерація кліпів у плані монтажу."""
    service = _build_service()
    res = service.files().list(
        q=f"'{folder_id}' in parents and mimeType contains 'video/' and trashed = false",
        fields="files(id,name,size,createdTime,mimeType)",
        orderBy="createdTime asc, name",
        pageSize=100,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    return res.get("files", [])


def get_file_name(file_id: str) -> str:
    return _build_service().files().get(
        fileId=file_id, fields="name", supportsAllDrives=True).execute()["name"]


def download_file(file_id: str, filename: str = None) -> str:
    """
    Завантажує файл з Drive по file_id → повертає шлях до локального mp4.
    Підтримує великі файли (streaming download).
    """
    service = _build_service()

    from googleapiclient.http import MediaIoBaseDownload

    request = service.files().get_media(fileId=file_id)
    # на Drive у назві може бути «/», а на диску це вже інша папка
    safe = re.sub(r"[/\\\x00-\x1f]", "_", filename or "video.mp4")[-80:]
    local_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_{safe}")

    try:
        with open(local_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request, chunksize=8 * 1024 * 1024)
            done = False
            while not done:
                cancel.check()
                _, done = downloader.next_chunk()
    except BaseException:
        os.remove(local_path)            # недокачаний файл не лишаємо на диску
        raise

    logger.info(f"Drive: завантажено {filename or file_id} → {local_path}")
    return local_path


def is_processing(file_id: str) -> bool:
    return file_id in _currently_processing


def mark_processing(file_id: str):
    """Позначає файл як такий, що зараз в обробці (захист від паралельного запуску)."""
    _currently_processing.add(file_id)


def unmark_processing(file_id: str):
    """Знімає позначку після завершення обробки."""
    _currently_processing.discard(file_id)


def extract_file_id(url: str) -> str | None:
    """
    Витягує file ID з різних форматів Google Drive посилань:
      https://drive.google.com/file/d/FILE_ID/view
      https://drive.google.com/open?id=FILE_ID
      https://docs.google.com/...?id=FILE_ID
    """
    import re
    patterns = [
        r"/file/d/([a-zA-Z0-9_-]{25,})",
        r"[?&]id=([a-zA-Z0-9_-]{25,})",
        r"/folders/([a-zA-Z0-9_-]{25,})",
    ]
    for pattern in patterns:
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return None
