import os
import secrets
from dotenv import load_dotenv

load_dotenv()                              # .env — продакшн/базові значення
load_dotenv(".env.local", override=True)   # .env.local — локальні оверайди (не комітяться)

# Telegram
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_ALLOWED_USER_ID = int(os.getenv("TELEGRAM_ALLOWED_USER_ID", "0"))

# Транскрипція / GPT-4o
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
ASSEMBLYAI_API_KEY = os.getenv("ASSEMBLYAI_API_KEY")

# Розпізнавання мови на сервері (pipeline/tinyasr.py); 0 — одразу Whisper API
TINYASR_ENABLED = os.getenv("TINYASR_ENABLED", "1") != "0"

# Генерація картинок: OpenAI (OPENAI_API_KEY), запасний варіант — fal.ai FLUX
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gpt-image-2.5-flare")
IMAGE_QUALITY = os.getenv("IMAGE_QUALITY", "medium")
FAL_KEY = os.getenv("FAL_KEY")

# Google Drive інтеграція
GOOGLE_SA_JSON = os.getenv("GOOGLE_SA_JSON")          # JSON service account (компактний рядок)
GOOGLE_DRIVE_FOLDER_ID = os.getenv("GOOGLE_DRIVE_FOLDER_ID")  # ID папки для відео

# S3 (або Cloudflare R2 — S3-сумісне; тоді задай S3_ENDPOINT_URL)
S3_BUCKET = os.getenv("S3_BUCKET")
S3_REGION = os.getenv("S3_REGION", "eu-central-1")
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY")
S3_PUBLIC_BASE_URL = os.getenv("S3_PUBLIC_BASE_URL")
# Для Cloudflare R2: https://<account_id>.r2.cloudflarestorage.com
# Для звичайного AWS S3 лишити порожнім.
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL")

# TikTok
TIKTOK_ACCESS_TOKEN = os.getenv("TIKTOK_ACCESS_TOKEN")  # fallback, якщо OAuth ще не пройдено
TIKTOK_OPEN_ID = os.getenv("TIKTOK_OPEN_ID")             # fallback

# TikTok Login Kit (OAuth) — для отримання access_token самостійно, без ручного копіювання
TIKTOK_CLIENT_KEY = os.getenv("TIKTOK_CLIENT_KEY")
TIKTOK_CLIENT_SECRET = os.getenv("TIKTOK_CLIENT_SECRET")
TIKTOK_REDIRECT_URI = os.getenv("TIKTOK_REDIRECT_URI")  # напр. https://<railway-domain>/auth/tiktok/callback

# Секрет, що захищає /auth/tiktok/login від сторонніх — тільки оператор знає це значення
ADMIN_SECRET = os.getenv("ADMIN_SECRET")

# Ключ для підпису Flask-сесії (потрібен для state у OAuth-флоу). Без env — випадковий:
# відомий усім дефолт дозволив би підробити state і підключити чужий акаунт.
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)

# Instagram (старий статичний токен — fallback, поки OAuth не пройдено)
INSTAGRAM_ACCESS_TOKEN = os.getenv("INSTAGRAM_ACCESS_TOKEN")
INSTAGRAM_BUSINESS_ACCOUNT_ID = os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID")

# Instagram API with Instagram Login (Business Login) — OAuth, аналог TikTok Login Kit.
# Instagram App ID / App Secret беруться з Meta App Dashboard:
# App Dashboard > Instagram > API setup with Instagram login > 3. Set up Instagram
# business login > Business login settings.
INSTAGRAM_CLIENT_ID = os.getenv("INSTAGRAM_CLIENT_ID")
INSTAGRAM_CLIENT_SECRET = os.getenv("INSTAGRAM_CLIENT_SECRET")
INSTAGRAM_REDIRECT_URI = os.getenv("INSTAGRAM_REDIRECT_URI")  # напр. https://<railway-domain>/auth/instagram/callback

# YouTube Data API v3 (OAuth) — на відміну від TikTok/Instagram, тут повна
# автопублікація Shorts одразу після обробки відео (публічно, без App Review —
# особистий канал), без жодної кнопки. Client ID/Secret з Google Cloud Console
# (APIs & Services > Credentials > OAuth client ID, тип "Web application").
YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID")
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET")
YOUTUBE_REDIRECT_URI = os.getenv("YOUTUBE_REDIRECT_URI")  # напр. https://<railway-domain>/auth/youtube/callback
# Мінімальний інтервал між публікаціями YouTube Shorts: якщо відео завантажено
# багато одразу, кожне наступне ставиться в чергу (нативна відкладена
# публікація YouTube через publishAt) з цим кроком, а не вилітає пачкою.
YOUTUBE_PUBLISH_INTERVAL_MINUTES = int(os.getenv("YOUTUBE_PUBLISH_INTERVAL_MINUTES", "60"))

# Логіка публікацій
#
# TikTok більше НЕ публікується автоматично за розкладом — власник сам тисне
# кнопку "Відправити в TikTok" на конкретне відео, коли захоче (main.py:
# handle_publish_tiktok_callback). TIKTOK_DAILY_LIMIT тепер лише ціль для
# щоденного нагадування ("опубліковано X/N сьогодні"), не жорсткий ліміт.
TIKTOK_DAILY_LIMIT = int(os.getenv("TIKTOK_DAILY_LIMIT", "3"))
# TIKTOK_PUBLISH_TIMES тепер використовується лише як список годин-підказок
# для ручного планування Instagram-каруселі (_build_carousel_schedule_keyboard),
# не для TikTok.
TIKTOK_PUBLISH_TIMES = os.getenv("TIKTOK_PUBLISH_TIMES", "09:00,13:00,18:00").split(",")
VIEWS_THRESHOLD = int(os.getenv("VIEWS_THRESHOLD", "500"))
INSTAGRAM_PUBLISH_HOUR = int(os.getenv("INSTAGRAM_PUBLISH_HOUR", "10"))

# INSTAGRAM_REELS_HOUR: більше не використовується — Instagram Reels
# публікується лише вручну (тап "Запостити в Instagram" з нагадування,
# /ig_pending або /publish_ig), автоматичного планування на "оптимальний
# час" більше немає. Лишено визначеним на випадок старого .env з цим
# значенням — прибрати можна безпечно.
INSTAGRAM_REELS_HOUR = int(os.getenv("INSTAGRAM_REELS_HOUR", "19"))

# Скільки днів тримати відео (і файли на S3) перед тим, як вони стають
# кандидатами на видалення командою /cleanup_old — саме видалення завжди
# вимагає ручного підтвердження кнопкою, ніякого автоматичного прибирання.
CLEANUP_MIN_AGE_DAYS = int(os.getenv("CLEANUP_MIN_AGE_DAYS", "30"))

# Локальні папки
TMP_DIR = "/tmp/socials"
os.makedirs(TMP_DIR, exist_ok=True)

# Анімований схема-хук у перші секунди відео (pipeline/hook_animation.py).
# HOOK_ANIMATION_ENABLED=0 у Railway Variables вимикає без редеплою коду.
HOOK_ANIMATION_ENABLED = os.getenv("HOOK_ANIMATION_ENABLED", "1") != "0"

# Анімовані AI-вставки на ключові ідеї в перших секундах (pipeline/broll.py;
# ~1-2 картинки на відео). BROLL_ENABLED=0 вимикає без редеплою коду.
BROLL_ENABLED = os.getenv("BROLL_ENABLED", "1") != "0"

# Випадковий мінімальний колорит відео: тепліше/холодніше/без змін
# (pipeline/color_grade.py). COLOR_GRADE_ENABLED=0 вимикає без редеплою коду.
COLOR_GRADE_ENABLED = os.getenv("COLOR_GRADE_ENABLED", "1") != "0"

# Динамічні ефекти на кадр (punch-in, шейк, спалах, глітч, whip) у ключових
# моментах (pipeline/motion_fx.py). MOTION_FX_ENABLED=0 вимикає без редеплою.
MOTION_FX_ENABLED = os.getenv("MOTION_FX_ENABLED", "1") != "0"

