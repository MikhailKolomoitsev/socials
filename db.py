import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# DB_PATH задається через env (Railway Volume mount path, напр. /data/socials.db),
# щоб база не зникала при кожному редеплої. Без env — локальний файл поруч з кодом.
DB_PATH = os.getenv("DB_PATH", "socials.db")


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_filename TEXT,
                s3_url TEXT NOT NULL,
                cover_s3_url TEXT,
                transcript TEXT,
                created_at TEXT DEFAULT (datetime('now')),

                -- TikTok
                tiktok_video_id TEXT,
                tiktok_published_at TEXT,
                tiktok_caption TEXT,

                -- Instagram
                instagram_media_id TEXT,
                instagram_published_at TEXT,
                instagram_caption TEXT,

                -- Аналітика
                views_at_check INTEGER DEFAULT 0,
                best_of_day INTEGER DEFAULT 0,

                -- Telegram: де в чаті лежить оригінальне відео (щоб пізніше
                -- надіслати нагадування-відповідь з переходом до контенту)
                chat_id INTEGER,
                message_id INTEGER
            );

            CREATE TABLE IF NOT EXISTS carousels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                image_urls TEXT NOT NULL,      -- JSON-масив публічних S3 URL, у порядку слайдів
                caption TEXT,
                created_at TEXT DEFAULT (datetime('now')),

                instagram_media_id TEXT,
                instagram_published_at TEXT
            );

            CREATE TABLE IF NOT EXISTS tiktok_tokens (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                open_id TEXT NOT NULL,
                access_token TEXT NOT NULL,
                refresh_token TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS instagram_tokens (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                ig_user_id TEXT NOT NULL,
                access_token TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS youtube_tokens (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                access_token TEXT NOT NULL,
                refresh_token TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS publish_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id INTEGER,              -- NULL для платформи 'instagram_carousel'
                carousel_id INTEGER,           -- NULL для 'tiktok' / 'instagram'
                platform TEXT NOT NULL,        -- 'tiktok' / 'instagram' / 'instagram_carousel'
                scheduled_at TEXT NOT NULL,    -- ISO datetime
                status TEXT DEFAULT 'pending', -- pending / done / failed
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (video_id) REFERENCES videos(id),
                FOREIGN KEY (carousel_id) REFERENCES carousels(id)
            );

            CREATE TABLE IF NOT EXISTS instagram_dm_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                igsid TEXT NOT NULL,
                status TEXT NOT NULL,   -- 'sent' / 'failed'
                error TEXT,
                sent_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS reminder_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,            -- напр. 'ig_choose_reel'
                sent_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS failed_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_filename TEXT,
                source_type TEXT NOT NULL,     -- 'telegram' / 'drive' / 'url'
                source_ref TEXT NOT NULL,      -- file_id (telegram/drive) або URL
                error TEXT,
                chat_id INTEGER,
                message_id INTEGER,
                failed_at TEXT DEFAULT (datetime('now')),
                resolved INTEGER DEFAULT 0     -- 1 після успішного повторного запуску
            );

            CREATE TABLE IF NOT EXISTS skipped_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_filename TEXT NOT NULL,
                reason TEXT,                   -- напр. 'no_audio'
                skipped_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS drive_files (
                file_id TEXT PRIMARY KEY,      -- Google Drive file ID
                name TEXT,
                first_seen_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS montage_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                folder_id TEXT,
                folder_url TEXT,
                instruction TEXT,
                plan_json TEXT,
                status TEXT NOT NULL DEFAULT 'waiting',  -- waiting|rendering|done|editing|closed
                voiceover TEXT,  -- JSON: file_id вирізаного шматка, тривалість, фрази
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS cover_style_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                generation_count INTEGER NOT NULL DEFAULT 0
            );
        """)
        _migrate(conn)


def _migrate(conn):
    """
    Guarded ALTER TABLE для колонок, доданих ПІСЛЯ першого деплою.
    CREATE TABLE IF NOT EXISTS вище не чіпає вже існуючі таблиці — тому нові
    колонки на старих БД (Railway volume, що переживає редеплої) додаємо тут,
    перевіряючи PRAGMA table_info, щоб не впасти на "duplicate column".
    """
    def add_column_if_missing(table: str, column: str, ddl: str):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

    # Реальні перегляди TikTok, зіставлені з опублікованим вручну відео
    # (див. publishers/tiktok.py:list_recent_public_videos + main.py:cmd_publish_ig)
    add_column_if_missing("videos", "tiktok_public_video_id", "tiktok_public_video_id TEXT")
    add_column_if_missing("videos", "tiktok_public_views", "tiktok_public_views INTEGER")
    add_column_if_missing("videos", "tiktok_public_share_url", "tiktok_public_share_url TEXT")

    # Лайки/коменти публічного TikTok-відео — для рекомендацій "це залетіло,
    # постав в Instagram" (див. main.py:cmd_stats).
    add_column_if_missing("videos", "tiktok_public_likes", "tiktok_public_likes INTEGER")
    add_column_if_missing("videos", "instagram_hidden", "instagram_hidden INTEGER DEFAULT 0")
    add_column_if_missing("videos", "tiktok_public_comments", "tiktok_public_comments INTEGER")

    # instagram_carousel підтримка в черзі публікацій
    add_column_if_missing("publish_queue", "carousel_id", "carousel_id INTEGER")
    add_column_if_missing("montage_sessions", "voiceover", "voiceover TEXT")

    # Лише для старих записів: колись для Instagram рендерили окреме відео.
    # Тепер відео одне (s3_url), а тут NULL.
    add_column_if_missing("videos", "s3_url_instagram", "s3_url_instagram TEXT")

    # Коли відеофайли (s3_url / s3_url_instagram) видалені зі сховища після
    # публікації в Reels (pipeline/media_cleanup.py). Запис і обкладинка лишаються.
    add_column_if_missing("videos", "files_deleted_at", "files_deleted_at TEXT")

    # chat_id/message_id оригінального відео в Telegram — щоб нагадування
    # "опублікуй це відео" (queue_runner, після TikTok-завантаження) і
    # /ig_pending могли надіслати reply на оригінальне повідомлення (тап на
    # цитату = перехід до контенту в чаті).
    add_column_if_missing("videos", "chat_id", "chat_id INTEGER")
    add_column_if_missing("videos", "message_id", "message_id INTEGER")

    # YouTube Shorts — публікується повністю автоматично одразу після
    # обробки (publishers/youtube.py), на відміну від TikTok/Instagram
    # жодної кнопки немає, тож тут лише факт і час публікації.
    add_column_if_missing("videos", "youtube_video_id", "youtube_video_id TEXT")
    add_column_if_missing("videos", "youtube_published_at", "youtube_published_at TEXT")
    # Слот публікації в YouTube (UTC, 'YYYY-MM-DD HH:MM:SS') — і для миттєвих,
    # і для відкладених: за найпізнішим слотом рахується наступний
    # (reserve_youtube_slot), щоб публікації йшли з інтервалом.
    add_column_if_missing("videos", "youtube_scheduled_at", "youtube_scheduled_at TEXT")

    # publish_queue.video_id був NOT NULL у старій схемі — записи для
    # instagram_carousel мають video_id=NULL (замість цього carousel_id).
    # SQLite не підтримує ALTER COLUMN DROP NOT NULL, тож на старій БД
    # (Railway volume, що переживає редеплої) перебудовуємо таблицю один раз.
    pq_info = list(conn.execute("PRAGMA table_info(publish_queue)"))
    video_id_col = next((r for r in pq_info if r[1] == "video_id"), None)
    if video_id_col and video_id_col[3] == 1:  # notnull-прапорець
        conn.executescript("""
            CREATE TABLE publish_queue_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id INTEGER,
                carousel_id INTEGER,
                platform TEXT NOT NULL,
                scheduled_at TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (video_id) REFERENCES videos(id),
                FOREIGN KEY (carousel_id) REFERENCES carousels(id)
            );
            INSERT INTO publish_queue_new (id, video_id, carousel_id, platform, scheduled_at, status, created_at)
                SELECT id, video_id, carousel_id, platform, scheduled_at, status, created_at FROM publish_queue;
            DROP TABLE publish_queue;
            ALTER TABLE publish_queue_new RENAME TO publish_queue;
        """)

    # TikTok більше не публікується за автоматичним розкладом (лише кнопкою
    # "Відправити в TikTok" вручну) — будь-які старі pending-записи в черзі
    # (заплановані попередньою версією логіки, ще до цієї зміни) скасовуємо,
    # інакше queue_runner міг би відправити їх без відома власника, щойно
    # настане їхній час. Ідемпотентно: після першого прогону рядків для
    # UPDATE вже немає, ніяких нових 'tiktok'-записів у чергу не додається.
    conn.execute("""
        UPDATE publish_queue SET status='failed'
        WHERE platform = 'tiktok' AND status = 'pending'
    """)


# ── TikTok OAuth tokens ──────────────────────────────────────────────────────

def save_tiktok_tokens(open_id: str, access_token: str, refresh_token: str, expires_in: int):
    """Зберігає (перезаписує) токени TikTok, отримані через OAuth. Один рядок — один оператор."""
    expires_at = (datetime.now() + timedelta(seconds=expires_in)).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO tiktok_tokens (id, open_id, access_token, refresh_token, expires_at, updated_at)
            VALUES (1, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(id) DO UPDATE SET
                open_id=excluded.open_id,
                access_token=excluded.access_token,
                refresh_token=excluded.refresh_token,
                expires_at=excluded.expires_at,
                updated_at=datetime('now')
            """,
            (open_id, access_token, refresh_token, expires_at),
        )


def get_tiktok_tokens() -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM tiktok_tokens WHERE id=1").fetchone()
    return dict(row) if row else None


# ── Instagram OAuth tokens (Business Login for Instagram) ───────────────────

def save_instagram_tokens(ig_user_id: str, access_token: str, expires_in: int):
    """Зберігає (перезаписує) long-lived токен Instagram. Один рядок — один оператор."""
    expires_at = (datetime.now() + timedelta(seconds=expires_in)).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO instagram_tokens (id, ig_user_id, access_token, expires_at, updated_at)
            VALUES (1, ?, ?, ?, datetime('now'))
            ON CONFLICT(id) DO UPDATE SET
                ig_user_id=excluded.ig_user_id,
                access_token=excluded.access_token,
                expires_at=excluded.expires_at,
                updated_at=datetime('now')
            """,
            (ig_user_id, access_token, expires_at),
        )


def get_instagram_tokens() -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM instagram_tokens WHERE id=1").fetchone()
    return dict(row) if row else None


# ── YouTube OAuth tokens ──────────────────────────────────────────────────────

def save_youtube_tokens(access_token: str, refresh_token: str, expires_in: int):
    """Зберігає (перезаписує) токени YouTube. refresh_token приходить лише
    ПЕРШОГО разу (Google видає його тільки при access_type=offline+prompt=consent,
    webapp/server.py:youtube_login) — тому якщо Google не повернув новий при
    оновленні access_token (publishers/youtube.py:get_valid_access_token),
    зберігаємо старий, а не NULL (ON CONFLICT SET лишає значення без COALESCE
    інакше перезаписав би на NULL)."""
    expires_at = (datetime.now() + timedelta(seconds=expires_in)).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO youtube_tokens (id, access_token, refresh_token, expires_at, updated_at)
            VALUES (1, ?, ?, ?, datetime('now'))
            ON CONFLICT(id) DO UPDATE SET
                access_token=excluded.access_token,
                refresh_token=COALESCE(NULLIF(excluded.refresh_token, ''), youtube_tokens.refresh_token),
                expires_at=excluded.expires_at,
                updated_at=datetime('now')
            """,
            (access_token, refresh_token or "", expires_at),
        )


def get_youtube_tokens() -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM youtube_tokens WHERE id=1").fetchone()
    return dict(row) if row else None


# ── Videos ────────────────────────────────────────────────────────────────────

def create_video(
    original_filename: str,
    s3_url: str,
    cover_s3_url: str,
    transcript: str,
    s3_url_instagram: str = None,
    chat_id: int = None,
    message_id: int = None,
) -> int:
    """s3_url — відео для всіх платформ.
    chat_id/message_id — де в Telegram лежить оригінальне відео (щоб
    нагадування й /ig_pending могли послатись на нього як reply)."""
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO videos (original_filename, s3_url, cover_s3_url, transcript, s3_url_instagram, chat_id, message_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (original_filename, s3_url, cover_s3_url, transcript, s3_url_instagram, chat_id, message_id),
        )
        return cur.lastrowid


def set_tiktok_caption_draft(video_id: int, caption: str):
    """Зберігає попередньо згенерований підпис одразу після обробки відео,
    щоб queue_runner міг його використати без повторної генерації."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE videos SET tiktok_caption=? WHERE id=? AND tiktok_caption IS NULL",
            (caption, video_id),
        )


def set_instagram_caption_draft(video_id: int, caption: str):
    """Окремий підпис для Reels, згенерований одразу після обробки відео."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE videos SET instagram_caption=? WHERE id=? AND instagram_caption IS NULL",
            (caption, video_id),
        )


def set_tiktok_published(video_id: int, tiktok_video_id: str, caption: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE videos SET tiktok_video_id=?, tiktok_published_at=datetime('now'), tiktok_caption=? WHERE id=?",
            (tiktok_video_id, caption, video_id),
        )


def set_instagram_published(video_id: int, media_id: str, caption: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE videos SET instagram_media_id=?, instagram_published_at=datetime('now'), instagram_caption=? WHERE id=?",
            (media_id, caption, video_id),
        )


def set_youtube_published(video_id: int, youtube_video_id: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE videos SET youtube_video_id=?, youtube_published_at=datetime('now') WHERE id=?",
            (youtube_video_id, video_id),
        )


YOUTUBE_SLOT_FMT = "%Y-%m-%d %H:%M:%S"
# Якщо вільний слот не далі за це від "зараз" — публікуємо одразу (завантаження
# відео саме триває хвилини, відкладати на кілька хвилин немає сенсу).
YOUTUBE_IMMEDIATE_TOLERANCE_MINUTES = 5


def reserve_youtube_slot(video_id: int, interval_minutes: int):
    """
    Атомарно резервує час публікації в YouTube для відео. Слот = найпізніший
    уже зарезервований + interval_minutes, але не раніше "зараз". Якщо черги
    нема (слот у межах кількох хвилин від зараз) — повертає None: публікуй
    одразу (public). Інакше — datetime (UTC, aware) для publishAt.

    BEGIN IMMEDIATE — щоб два відео, що обробляються одночасно, не отримали
    той самий слот.
    """
    now = datetime.now(timezone.utc).replace(microsecond=0)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT MAX(youtube_scheduled_at) AS last FROM videos WHERE id != ?", (video_id,)
        ).fetchone()
        slot = now
        if row["last"]:
            last = datetime.strptime(row["last"], YOUTUBE_SLOT_FMT).replace(tzinfo=timezone.utc)
            slot = max(now, last + timedelta(minutes=interval_minutes))

        immediate = slot <= now + timedelta(minutes=YOUTUBE_IMMEDIATE_TOLERANCE_MINUTES)
        stored = now if immediate else slot
        conn.execute(
            "UPDATE videos SET youtube_scheduled_at=? WHERE id=?",
            (stored.strftime(YOUTUBE_SLOT_FMT), video_id),
        )
        conn.commit()
    finally:
        conn.close()
    return None if immediate else slot


def clear_youtube_slot(video_id: int):
    """Знімає резервацію слота, якщо завантаження в YouTube не вдалось —
    інакше невдале відео блокувало б слот у черзі."""
    with get_conn() as conn:
        conn.execute("UPDATE videos SET youtube_scheduled_at=NULL WHERE id=?", (video_id,))


def update_cover(video_id: int, cover_s3_url: str):
    """Перезаписує обкладинку відео (main.py:handle_regen_cover_callback,
    кнопки "🌟/🌑/🎨" під обкладинкою) — наступні публікації/дублювання
    (напр. TikTok resend) підхоплять уже НОВУ обкладинку."""
    with get_conn() as conn:
        conn.execute("UPDATE videos SET cover_s3_url=? WHERE id=?", (cover_s3_url, video_id))


def update_views(video_id: int, views: int):
    with get_conn() as conn:
        conn.execute("UPDATE videos SET views_at_check=? WHERE id=?", (views, video_id))


def mark_best_of_day(video_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE videos SET best_of_day=1 WHERE id=?", (video_id,))


def get_yesterdays_tiktoks():
    """Повертає відео, опубліковані в TikTok вчора, без Instagram публікації.

    Застаріле: використовувалось автоматичним cron_checker.py, який читав
    перегляди через get_video_views(). Більше не надійне, бо TikTok-відео
    тепер публікується вручну власником (inbox-флоу), а не одразу й публічно.
    """
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE date(tiktok_published_at) = date('now', '-1 day')
              AND tiktok_video_id IS NOT NULL
              AND instagram_media_id IS NULL
        """).fetchall()
    return [dict(r) for r in rows]


def get_recent_tiktoks_for_instagram(limit: int = 10, offset: int = 0):
    """Останні відео, закинуті в TikTok (inbox) і ще не опубліковані в Instagram.

    Використовується Telegram-командою "опублікувати в Instagram": власник сам
    дивиться, яке відео "вибухнуло" в TikTok, і вибирає його зі списку тут.

    Сортування: відео з відомими реальними переглядами (зіставленими через
    match_tiktok_public_video, див. main.py:cmd_publish_ig) — першими, від
    найбільшої кількості переглядів; відео без зіставлення (ще в чернетках
    або ще не знайдено серед публічних) — після, за часом.
    """
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE tiktok_video_id IS NOT NULL
              AND instagram_media_id IS NULL
              AND files_deleted_at IS NULL
            ORDER BY (tiktok_public_views IS NULL) ASC, tiktok_public_views DESC, tiktok_published_at DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_unpublished_instagram_videos(limit: int = 15, offset: int = 0):
    """ВСІ оброблені відео, ще не опубліковані в Instagram — незалежно від
    того, чи їх уже відправлено в TikTok (список "Неопубліковані Reels").
    Спершу відомі перегляди TikTok, далі — за часом (відправка в TikTok,
    а якщо її не було — створення)."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE instagram_media_id IS NULL AND COALESCE(instagram_hidden, 0) = 0
              AND files_deleted_at IS NULL
            ORDER BY (tiktok_public_views IS NULL) ASC, tiktok_public_views DESC,
                     COALESCE(tiktok_published_at, created_at) DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def hide_instagram_video(video_id: int) -> None:
    """Ховає відео зі списку "Неопубліковані Reels" і з нагадувань (не видаляє
    відео й не чіпає інші списки)."""
    with get_conn() as conn:
        conn.execute("UPDATE videos SET instagram_hidden=1 WHERE id=?", (video_id,))


def count_pending_instagram_reels() -> int:
    """Скільки оброблених відео ще НЕ опубліковано в Instagram — для щоденного
    нагадування (main.py:_daily_reels_reminder_job)."""
    with get_conn() as conn:
        row = conn.execute("""
            SELECT COUNT(*) as cnt FROM videos
            WHERE instagram_media_id IS NULL AND COALESCE(instagram_hidden, 0) = 0
              AND files_deleted_at IS NULL
        """).fetchone()
    return row["cnt"]


def match_tiktok_public_video(
    video_id: int, public_video_id: str, views: int, share_url: str,
    likes: int = None, comments: int = None,
):
    """Зберігає результат зіставлення чернетки з публічним TikTok-відео
    (найближчим за часом публікації) разом з реальними переглядами (і,
    якщо відомі, лайками/коментарями) — викликається з cmd_publish_ig/
    cmd_stats перед показом списку кандидатів."""
    with get_conn() as conn:
        conn.execute(
            """UPDATE videos
               SET tiktok_public_video_id=?, tiktok_public_views=?, tiktok_public_share_url=?,
                   tiktok_public_likes=?, tiktok_public_comments=?
               WHERE id=?""",
            (public_video_id, views, share_url, likes, comments, video_id),
        )


def get_matched_tiktok_ids() -> set:
    """Публічні TikTok-відео, вже зіставлені з якимось записом (з усієї бази)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT tiktok_public_video_id AS v FROM videos WHERE tiktok_public_video_id IS NOT NULL"
        ).fetchall()
    return {r["v"] for r in rows}


def get_video_by_id(video_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM videos WHERE id=?", (video_id,)).fetchone()
    return dict(row) if row else None


def get_video_by_url(url: str) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM videos WHERE s3_url=? ORDER BY id LIMIT 1", (url,)).fetchone()
    return dict(row) if row else None


def mark_files_deleted(video_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE videos SET files_deleted_at=datetime('now') WHERE id=?", (video_id,))


def get_videos_in_queues() -> list:
    """Відео, що ще можуть стояти в чергах (файли не позначені видаленими й
    не опубліковані в Reels) — для звірки з бакетом (/sync_bucket)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM videos WHERE files_deleted_at IS NULL AND instagram_media_id IS NULL"
        ).fetchall()
    return [dict(r) for r in rows]


def get_published_videos_with_files() -> list:
    """Відео, вже опубліковані в Reels, чиї відеофайли ще лежать у сховищі
    (для /cleanup_published)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM videos WHERE instagram_media_id IS NOT NULL "
            "AND files_deleted_at IS NULL ORDER BY created_at ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_videos_older_than(days: int) -> list:
    """Відео, оброблені понад `days` днів тому — для /cleanup_old (main.py).
    Повертає всі поля (потрібні s3_url/s3_url_instagram/cover_s3_url, щоб
    видалити відповідні файли зі сховища ПЕРЕД видаленням самого запису)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM videos WHERE datetime(created_at) <= datetime('now', ? || ' days') "
            "ORDER BY created_at ASC",
            (f"-{days}",),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_video(video_id: int):
    """Незворотно видаляє запис відео з БД. Викликати ЛИШЕ після того, як
    відповідні файли вже прибрані зі сховища (main.py:/cleanup_old) —
    інакше файли на S3 лишаться сиротами назавжди (посилання на них
    ніде більше немає)."""
    with get_conn() as conn:
        conn.execute("DELETE FROM videos WHERE id=?", (video_id,))


# ── Queue ─────────────────────────────────────────────────────────────────────

def enqueue_carousel(carousel_id: int, scheduled_at: datetime):
    """Ставить готову карусель (уже завантажену в S3, див. create_carousel)
    у чергу — platform завжди 'instagram_carousel', video_id лишається NULL."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO publish_queue (carousel_id, platform, scheduled_at) VALUES (?, 'instagram_carousel', ?)",
            (carousel_id, scheduled_at.isoformat()),
        )


def get_scheduled_queue() -> list:
    """Усі ще не опубліковані записи черги, зокрема з майбутнім часом — для /queue
    (get_pending_queue повертає лише ті, чий час уже настав)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM publish_queue WHERE status='pending' ORDER BY datetime(scheduled_at)"
        ).fetchall()
    return [dict(r) for r in rows]


def is_carousel_queued(carousel_id: int) -> bool:
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM publish_queue WHERE carousel_id=? AND status='pending'", (carousel_id,)
        ).fetchone() is not None


def get_pending_queue():
    # scheduled_at зберігається через Python's datetime.isoformat() — формат
    # "2026-06-25T08:34:16.224357" (з літерою "T" і мікросекундами), тоді як
    # SQLite datetime('now') повертає "2026-06-25 08:34:25" (з пробілом, без
    # мікросекунд). Пряме текстове порівняння "<=" між ними ламається: символ
    # "T" (0x54) лексикографічно більший за пробіл (0x20), тому scheduled_at
    # завжди "більший" за datetime('now') для тієї ж дати — умова ніколи не
    # спрацьовувала, і жодне відео з черги ніколи не підхоплювалось.
    # Обгортаємо обидві сторони в datetime(...), що нормалізує формат і
    # коректно парсить ISO8601 з "T"-розділювачем.
    #
    # LEFT JOIN на обидві таблиці: tiktok/instagram-записи мають video_id
    # (carousel-поля будуть NULL), instagram_carousel-записи мають carousel_id
    # (video-поля будуть NULL) — queue_runner.py розгалужується за platform.
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT q.*,
                   v.s3_url, v.s3_url_instagram, v.cover_s3_url, v.transcript, v.tiktok_caption,
                   v.chat_id, v.message_id,
                   c.image_urls AS carousel_image_urls, c.caption AS carousel_caption
            FROM publish_queue q
            LEFT JOIN videos v ON v.id = q.video_id
            LEFT JOIN carousels c ON c.id = q.carousel_id
            WHERE q.status = 'pending'
              AND datetime(q.scheduled_at) <= datetime('now')
        """).fetchall()
    return [dict(r) for r in rows]


def get_unpublished_tiktok_videos(limit: int = 15, offset: int = 0) -> list:
    """Оброблені відео, ще НЕ відправлені в TikTok (tiktok_video_id IS NULL) —
    для кнопки "Неопубліковані тіктоки". Відправка повністю ручна (кнопка
    publish_tt:<id>, main.py:handle_publish_tiktok_callback) — жодного
    автоматичного розкладу/черги для TikTok більше немає.

    ORDER BY created_at DESC — найновіші (найімовірніше актуальні/потрібні
    просто зараз) першими, а не найстаріший бэклог з червня-липня, до якого
    інакше довелось би гортати кілька сторінок пагінації."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE tiktok_video_id IS NULL AND files_deleted_at IS NULL
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_sent_tiktok_videos(limit: int = 20, offset: int = 0) -> list:
    """Відео, вже відправлені в TikTok (tiktok_video_id IS NOT NULL) —
    для кнопки "Відправлені тіктоки", найновіші першими."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE tiktok_video_id IS NOT NULL
            ORDER BY tiktok_published_at DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_sent_instagram_videos(limit: int = 20, offset: int = 0) -> list:
    """Відео, вже опубліковані в Instagram Reels (instagram_media_id IS NOT
    NULL) — для кнопки "Опубліковані Reels" з кнопкою "Відправити повторно"
    (повторна публікація створить ДРУГИЙ пост в Instagram — не чернетка, як
    у TikTok, а реальна публікація; додано на прохання власника попри цей
    ризик дублю)."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE instagram_media_id IS NOT NULL
            ORDER BY instagram_published_at DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_unpublished_youtube_videos(limit: int = 15, offset: int = 0) -> list:
    """Відео, ще НЕ опубліковані в YouTube Shorts (youtube_video_id IS NULL),
    але ВЖЕ відправлені в TikTok (tiktok_video_id IS NOT NULL) — за проханням
    власника показувати в цьому списку лише те, що вже підтверджено як
    контент, готовий публікуватись (TikTok-чернетка вже пішла), а не будь-яке
    щойно оброблене відео. Найчастіше сюди потрапляють відео, оброблені ДО
    підключення /auth/youtube/login, або ті, де автопублікація впала
    (main.py:_auto_publish_youtube).

    ORDER BY created_at DESC — найновіші першими, як і в інших пагінованих
    списках (get_unpublished_tiktok_videos тощо)."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE youtube_video_id IS NULL
              AND tiktok_video_id IS NOT NULL
              AND files_deleted_at IS NULL
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_youtube_failed_videos(limit: int = 15, offset: int = 0) -> list:
    """Усі відео, ще НЕ опубліковані в YouTube Shorts (youtube_video_id IS
    NULL) — БЕЗ вимоги tiktok_video_id (на відміну від
    get_unpublished_youtube_videos): автопублікація в YouTube спрацьовує
    одразу після обробки для КОЖНОГО відео (main.py:_auto_publish_youtube),
    незалежно від того, чи вже натиснута кнопка "Відправити в TikTok", тому
    цей список — саме ті випадки, де auto-publish впав (invalid_grant,
    мережева помилка тощо), для окремого списку "Помилки YouTube".

    ORDER BY created_at DESC — найновіші першими."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM videos
            WHERE youtube_video_id IS NULL
              AND files_deleted_at IS NULL
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


# ── Carousels (сторітейли) ───────────────────────────────────────────────────

def create_carousel(image_urls: list, caption: str = "") -> int:
    """image_urls: список публічних S3 URL слайдів, у порядку показу (2-10)."""
    import json
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO carousels (image_urls, caption) VALUES (?, ?)",
            (json.dumps(image_urls), caption),
        )
        return cur.lastrowid


def get_carousel_by_id(carousel_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM carousels WHERE id=?", (carousel_id,)).fetchone()
    return dict(row) if row else None


def set_carousel_caption(carousel_id: int, caption: str):
    with get_conn() as conn:
        conn.execute("UPDATE carousels SET caption=? WHERE id=?", (caption, carousel_id))


def delete_carousel(carousel_id: int):
    """Видаляє запис каруселі (main.py:cmd_cancel_carousel — скасування ДО
    того, як обрано час публікації, тобто ще немає рядка в publish_queue,
    FK на carousels якого інакше довелось би прибирати теж)."""
    with get_conn() as conn:
        conn.execute("DELETE FROM carousels WHERE id=?", (carousel_id,))


def set_carousel_published(carousel_id: int, media_id: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE carousels SET instagram_media_id=?, instagram_published_at=datetime('now') WHERE id=?",
            (media_id, carousel_id),
        )


def mark_queue_done(queue_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE publish_queue SET status='done' WHERE id=?", (queue_id,))


def mark_queue_failed(queue_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE publish_queue SET status='failed' WHERE id=?", (queue_id,))


# ── Instagram Direct — одноразова розсилка ──────────────────────────────────

def log_dm_sent(igsid: str, status: str, error: str = None):
    """Фіксує спробу надсилання DM (sent/failed), щоб повторний запуск
    розсилки не дублював повідомлення тим, кому вже надіслано успішно."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO instagram_dm_log (igsid, status, error) VALUES (?,?,?)",
            (igsid, status, error),
        )


def get_dmed_igsids() -> set:
    """IGSID усіх, кому вже УСПІШНО надсилали розсилку (щоб не дублювати)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT igsid FROM instagram_dm_log WHERE status='sent'"
        ).fetchall()
    return {r["igsid"] for r in rows}


def is_filename_known(filename: str, uploaded_at: str = None) -> bool:
    """uploaded_at (createdTime з Drive): якщо файл завантажено ПІСЛЯ останнього запису
    з такою назвою — це інше відео з однаковою назвою, а не вже оброблене.

    Повертає True, якщо файл з такою назвою вже або оброблено (videos),
    або свідомо пропущено (skipped_videos, напр. немає звуку) — щоб Drive-
    поллер не намагався розпізнати/пропустити той самий файл знову на
    кожному наступному циклі опитування (main.py:_drive_poll_job)."""
    with get_conn() as conn:
        last = conn.execute(
            """SELECT MAX(t) AS t FROM (
                   SELECT created_at AS t FROM videos WHERE original_filename = ?
                   UNION ALL SELECT skipped_at FROM skipped_videos WHERE original_filename = ?)""",
            (filename, filename),
        ).fetchone()["t"]
    if not last:
        return False
    return not (uploaded_at and uploaded_at[:19].replace("T", " ") > last)


def mark_skipped(filename: str, reason: str):
    """Фіксує, що файл свідомо пропущений (не оброблявся) — див.
    is_filename_known вище: без цього Drive-поллер намагався б пропустити
    той самий файл щоразу заново, надсилаючи повідомлення в чат кожні
    DRIVE_POLL_INTERVAL секунд нескінченно."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO skipped_videos (original_filename, reason) VALUES (?, ?)",
            (filename, reason),
        )


def is_drive_file_seen(file_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM drive_files WHERE file_id = ? LIMIT 1",
            (file_id,),
        ).fetchone()
    return row is not None


def mark_drive_file(file_id: str, name: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO drive_files (file_id, name) VALUES (?, ?)",
            (file_id, name),
        )


def _kyiv_midnight_utc() -> str:
    """Початок сьогоднішнього дня за Києвом, в UTC (як зберігає SQLite)."""
    midnight = datetime.now(ZoneInfo("Europe/Kyiv")).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def count_tiktoks_today() -> int:
    with get_conn() as conn:
        row = conn.execute("""
            SELECT COUNT(*) as cnt FROM videos
            WHERE tiktok_published_at >= ?
        """, (_kyiv_midnight_utc(),)).fetchone()
    return row["cnt"]


def count_reels_today() -> int:
    with get_conn() as conn:
        row = conn.execute("""
            SELECT COUNT(*) as cnt FROM videos
            WHERE instagram_published_at >= ?
        """, (_kyiv_midnight_utc(),)).fetchone()
    return row["cnt"]


# ── Невдала обробка відео ────────────────────────────────────────────────────

def log_failed_video(
    original_filename: str, source_type: str, source_ref: str, error: str,
    chat_id: int = None, message_id: int = None,
) -> int:
    """Фіксує провал пайплайну обробки (main.py:_process_video_file /
    _process_drive_file, except-гілка) разом з достатньою інформацією, щоб
    повторно завантажити той самий файл (source_type/source_ref) для кнопки
    "Спробувати ще раз" (handle_retry_failed_callback)."""
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO failed_videos
               (original_filename, source_type, source_ref, error, chat_id, message_id)
               VALUES (?,?,?,?,?,?)""",
            (original_filename, source_type, source_ref, str(error)[:500], chat_id, message_id),
        )
        return cur.lastrowid


def begin_processing(original_filename: str, source_type: str, source_ref: str,
                     chat_id: int = None, message_id: int = None) -> int:
    """Запис «в обробці» (resolved=2). Якщо бот перезапуститься посеред роботи, він
    перетвориться на звичайний «невдалий» (release_interrupted) і відео не загубиться."""
    fid = log_failed_video(original_filename, source_type, source_ref,
                           "Обробку перервав перезапуск бота", chat_id, message_id)
    with get_conn() as conn:
        conn.execute("UPDATE failed_videos SET resolved=2 WHERE id=?", (fid,))
    return fid


def release_interrupted() -> list:
    """Викликати на старті: усе, що «в обробці», вже мертве → у «Невдалі відео»."""
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM failed_videos WHERE resolved=2")]
        conn.execute("UPDATE failed_videos SET resolved=0 WHERE resolved=2")
    return rows


def get_failed_videos(limit: int = 15, offset: int = 0) -> list:
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM failed_videos
            WHERE resolved = 0
            ORDER BY failed_at DESC
            LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_failed_video_by_id(failed_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM failed_videos WHERE id=?", (failed_id,)).fetchone()
    return dict(row) if row else None


def resolve_failed_video(failed_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE failed_videos SET resolved=1 WHERE id=?", (failed_id,))


# ── Обкладинки: лічильник для детермінованої ротації стилю ──────────────────

def next_cover_generation_count() -> int:
    """Атомарно інкрементує й повертає лічильник згенерованих обкладинок —
    pipeline/cover_generator.py ділить його на 3, щоб стиль (колір/настрій
    фону) міняв­ся рівно раз на 3 обкладинки, а не випадково (де той самий
    стиль міг випасти двічі поспіль). У БД, а не в пам'яті процесу — інакше
    лічильник скидався б при кожному редеплої на Railway."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO cover_style_state (id, generation_count) VALUES (1, 1)
               ON CONFLICT(id) DO UPDATE SET generation_count = generation_count + 1"""
        )
        row = conn.execute("SELECT generation_count FROM cover_style_state WHERE id=1").fetchone()
    return row["generation_count"]


# ── Режим «Монтаж» (кілька кліпів з папки Drive + голосова інструкція) ─────────

def create_montage_session(chat_id: int, folder_id: str, folder_url: str) -> int:
    with get_conn() as conn:
        conn.execute("UPDATE montage_sessions SET status='closed' WHERE chat_id=? AND status!='closed'", (chat_id,))
        cur = conn.execute(
            "INSERT INTO montage_sessions (chat_id, folder_id, folder_url) VALUES (?,?,?)",
            (chat_id, folder_id, folder_url),
        )
        return cur.lastrowid


def get_montage_session(session_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM montage_sessions WHERE id=?", (session_id,)).fetchone()
        return dict(row) if row else None


def get_active_montage_session(chat_id: int) -> Optional[dict]:
    """Остання не закрита сесія монтажу цього чату."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM montage_sessions WHERE chat_id=? AND status!='closed' ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        return dict(row) if row else None


def reset_stuck_montages() -> list:
    """Після рестарту/редеплою монтаж, що «рендерився», вже мертвий: знімаємо статус
    rendering (інакше кнопки вічно відповідають «Монтаж уже триває…»)."""
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM montage_sessions WHERE status='rendering'")]
        for r in rows:
            conn.execute("UPDATE montage_sessions SET status=? WHERE id=?",
                         ("done" if r.get("plan_json") else "waiting", r["id"]))
    return rows


def update_montage_session(session_id: int, **fields) -> None:
    allowed = {"instruction", "plan_json", "status", "voiceover"}
    cols = [k for k in fields if k in allowed]
    if not cols:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE montage_sessions SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
            [fields[c] for c in cols] + [session_id],
        )
