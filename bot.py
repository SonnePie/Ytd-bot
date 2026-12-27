import asyncio
import base64
import binascii
import glob
import logging
import os
import re
import uuid

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, FSInputFile
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError(
        "Не задано BOT_TOKEN. Створи файл .env на основі .env.example")

# Адрес локального Bot API Server (поднимается отдельно, см. README).
# Пусто / не задано — работаем через api.telegram.org.
LOCAL_API_BASE_URL = os.getenv("LOCAL_API_BASE_URL", "").strip()
USE_LOCAL_API = bool(LOCAL_API_BASE_URL)

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# YouTube блокирует запросы с IP дата-центров ("Sign in to confirm you're not a
# bot"). Основной обход — PO token (proof-of-origin): его выдаёт отдельный
# сервис bgutil-ytdlp-pot-provider, аккаунт и cookies при этом не нужны.
# Адрес вида http://pot-provider.railway.internal:4416
POT_PROVIDER_URL = os.getenv("POT_PROVIDER_URL", "").strip()

# YTDLP_VERBOSE=1 включает подробный лог yt-dlp — видно, дошёл ли запрос
# до PO token provider и что он ответил
YTDLP_VERBOSE = False

# Резервный путь — cookies залогиненного аккаунта. Файл даёт полный доступ к
# аккаунту, поэтому используй одноразовый профиль, а не основной.
# COOKIES_FILE — путь к файлу в формате Netscape.
# YOUTUBE_COOKIES_B64 — тот же файл в base64, для хостинга без доступа к ФС.
COOKIES_FILE = os.getenv("COOKIES_FILE", "cookies.txt").strip()
COOKIES_B64 = os.getenv("YOUTUBE_COOKIES_B64", "").strip()

# На локальном Bot API Server лимит на отправку файлов — 2 ГБ вместо 50 МБ
MAX_FILESIZE_MB = 2000 if USE_LOCAL_API else 50

YOUTUBE_URL_RE = re.compile(
    r"(https?://)?(www\.)?(youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)[\w\-]+"
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Одновременная конвертация в несколько потоков душит shared-CPU контейнер
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(1)

BOT_CHECK_MARKERS = ("confirm you", "not a bot", "sign in to")


def _materialize_cookies() -> str | None:
    """Готовит cookies-файл для yt-dlp. Возвращает путь либо None."""
    if COOKIES_B64:
        try:
            data = base64.b64decode(COOKIES_B64, validate=True)
        except (binascii.Error, ValueError):
            logger.error(
                "YOUTUBE_COOKIES_B64 не является корректным base64 — cookies проигнорированы"
            )
        else:
            try:
                with open(COOKIES_FILE, "wb") as fh:
                    fh.write(data)
            except OSError:
                logger.exception(
                    "Не удалось записать cookies в %s", COOKIES_FILE)
            else:
                logger.info(
                    "Cookies записаны из YOUTUBE_COOKIES_B64 в %s", COOKIES_FILE)
                return COOKIES_FILE

    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        logger.info("Использую cookies из %s", COOKIES_FILE)
        return COOKIES_FILE

    logger.info("Cookies не заданы — работаем без них.")
    return None


COOKIES_PATH = _materialize_cookies()


def _plugin_version() -> str | None:
    """Версия установленного плагина bgutil либо None, если его нет."""
    try:
        from yt_dlp_plugins.extractor.getpot_bgutil import __version__
    except ImportError:
        return None
    return __version__


def _check_pot_plugin() -> None:
    """Проверяет, что модуль плагина bgutil есть в образе. Реестр провайдеров
    здесь читать нельзя — он заполняется только при создании YoutubeDL."""
    try:
        import yt_dlp_plugins.extractor.getpot_bgutil_http  # noqa: F401
    except ImportError as e:
        logger.error(
            "Плагин bgutil НЕ установлен в образе (%s). PO token запрашиваться "
            "не будет, YouTube заблокирует запросы.",
            e,
        )
    else:
        logger.info("Плагин bgutil установлен, версия %s.", _plugin_version())


def _check_pot_provider() -> None:
    """Проверяет, отвечает ли PO token provider и совпадают ли версии плагина
    и сервера. Приватная сеть Railway работает по IPv6, поэтому сбой связи —
    почти всегда сетевая проблема.

    Одного HTTP 200 мало: начиная с 1.x плагин сам сверяет версии в /ping и при
    разных МАЖОРНЫХ версиях отклоняет запрос (PoTokenProviderRejectedRequest).
    Тогда сервис "жив", но PO token не выдаётся — снаружи это выглядит как
    обычный bot-check от YouTube."""
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(POT_PROVIDER_URL + "/ping", timeout=10) as resp:
            status = resp.status
            raw = resp.read(2000).decode("utf-8", "replace").strip()
    except Exception as e:
        logger.error(
            "PO token provider НЕДОСТУПЕН по %s (%s: %s). YouTube будет "
            "требовать подтверждение 'not a bot'.",
            POT_PROVIDER_URL,
            type(e).__name__,
            e,
        )
        return

    logger.info("PO token provider отвечает: HTTP %s, %s", status, raw)

    try:
        server_version = str(json.loads(raw).get("version", "") or "")
    except ValueError:
        server_version = ""

    plugin_version = _plugin_version()
    if not plugin_version or not server_version:
        logger.warning(
            "Не удалось сверить версии: плагин=%s, сервер=%s.",
            plugin_version or "?",
            server_version or "?",
        )
        return

    if server_version.split(".")[0] != plugin_version.split(".")[0]:
        logger.error(
            "ВЕРСИИ НЕ СОВПАДАЮТ: плагин %s, сервер %s. При разных мажорных "
            "версиях плагин отклоняет запрос и PO token НЕ выдаётся — YouTube "
            "ответит 'not a bot'. Обнови образ pot-provider до %s.",
            plugin_version,
            server_version,
            plugin_version,
        )
    elif server_version != plugin_version:
        logger.warning(
            "Версии плагина (%s) и сервера (%s) различаются — возможны сбои.",
            plugin_version,
            server_version,
        )
    else:
        logger.info("Версии плагина и сервера совпадают: %s", plugin_version)


if POT_PROVIDER_URL:
    logger.info("PO token provider: %s", POT_PROVIDER_URL)
    _check_pot_plugin()
    _check_pot_provider()
elif not COOKIES_PATH:
    logger.warning(
        "Ни POT_PROVIDER_URL, ни cookies не заданы. На IP дата-центра YouTube, "
        "скорее всего, ответит 'Sign in to confirm you're not a bot'."
    )

if USE_LOCAL_API:
    local_server = TelegramAPIServer.from_base(
        LOCAL_API_BASE_URL, is_local=True)
    bot = Bot(token=BOT_TOKEN, session=AiohttpSession(api=local_server))
    logger.info(
        "Локальный Bot API Server: %s (лимит %d МБ)", LOCAL_API_BASE_URL, MAX_FILESIZE_MB
    )
else:
    bot = Bot(token=BOT_TOKEN)
    logger.info(
        "api.telegram.org (лимит %d МБ). Задай LOCAL_API_BASE_URL для лимита 2 ГБ.",
        MAX_FILESIZE_MB,
    )

dp = Dispatcher()


def extract_youtube_url(text: str) -> str | None:
    match = YOUTUBE_URL_RE.search(text)
    return match.group(0) if match else None


def download_audio(url: str, out_path_no_ext: str) -> str:
    """Скачивает аудиодорожку и конвертирует в mp3. Возвращает путь к файлу."""
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": out_path_no_ext + ".%(ext)s",
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ],
        "noplaylist": True,
        "quiet": not YTDLP_VERBOSE,
        "no_warnings": not YTDLP_VERBOSE,
        "verbose": YTDLP_VERBOSE,
        "js_runtimes": ["node"], 
        "remote_components": ["ejs:github"],
    }
    if COOKIES_PATH:
        ydl_opts["cookiefile"] = COOKIES_PATH

    # player_client намеренно не задаём: yt-dlp сам подбирает клиента, и его
    # список меняется вместе с защитой YouTube. Проверка показала, что любой
    # принудительный клиент (web_safari, web, mweb, tv_simply) даёт
    # "No video formats found", а выбор по умолчанию — 24 формата.
    extractor_args = {}
    if POT_PROVIDER_URL:
        # Плагин bgutil-ytdlp-pot-provider читает base_url из extractor_args
        # и сам запрашивает PO token у сервиса перед обращением к YouTube
        extractor_args["youtubepot-bgutilhttp"] = {
            "base_url": [POT_PROVIDER_URL]}

    # PO token реально проверяется YouTube только для клиента mweb.
    # Без явного указания yt-dlp опрашивает visionos/web, куда токен
    # не подставляется, и получает LOGIN_REQUIRED / "Sign in to confirm..."
    extractor_args["youtube"] = {"player_client": ["mweb", "web", "tv"]}
    ydl_opts["extractor_args"] = extractor_args

    # Без этого yt-dlp включает только deno и помечает установленный в образе
    # node как unavailable, из-за чего JS challenge от YouTube не решается
    ydl_opts["js_runtimes"] = {"node": {}}

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        # download=False сначала: 192 kbps ≈ 24 КБ/с, поэтому по длительности
        # видно размер до того, как тратить CPU и трафик на конвертацию
        probe = ydl.extract_info(url, download=False)
        duration = probe.get("duration") or 0
        estimated_mb = duration * 24 / 1024
        if estimated_mb > MAX_FILESIZE_MB:
            raise ValueError(
                f"Відео задовге: ~{estimated_mb:.0f} МБ при ліміті {MAX_FILESIZE_MB} МБ"
            )

        info = ydl.extract_info(url, download=True)
        title = info.get("title", "audio")
    return out_path_no_ext + ".mp3", title


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Привіт! Надішли посилання на відео з YouTube — поверну аудіодоріжку в mp3."
    )


@dp.message(F.text)
async def handle_message(message: Message):
    url = extract_youtube_url(message.text)
    if not url:
        return

    status_msg = await message.answer("Завантажую аудіо, зачекай трохи…")

    file_id = str(uuid.uuid4())
    out_path_no_ext = os.path.join(DOWNLOAD_DIR, file_id)

    try:
        loop = asyncio.get_running_loop()
        async with DOWNLOAD_SEMAPHORE:
            mp3_path, title = await loop.run_in_executor(
                None, download_audio, url, out_path_no_ext
            )

        size_mb = os.path.getsize(mp3_path) / (1024 * 1024)
        if size_mb > MAX_FILESIZE_MB:
            await status_msg.edit_text(
                f"Файл вийшов {size_mb:.1f} МБ — це більше ліміту Telegram "
                f"({MAX_FILESIZE_MB} МБ) для ботів. Спробуй коротше відео."
            )
            return

        audio_file = FSInputFile(mp3_path, filename=f"{title}.mp3")
        await message.answer_audio(audio_file, title=title)
        await status_msg.delete()

    except Exception as e:
        logger.exception("Ошибка при обработке %s", url)
        if any(marker in str(e).lower() for marker in BOT_CHECK_MARKERS):
            # Повторяем проверку сервиса на месте: чаще всего это не сеть, а
            # разъехавшиеся версии плагина и pot-provider — в логе сразу видно,
            # какая именно, и не нужно перезапускать бота ради стартовых строк
            logger.error(
                "YouTube bot-check. POT_PROVIDER_URL=%r, плагин=%r, cookies=%r",
                POT_PROVIDER_URL or None,
                _plugin_version(),
                COOKIES_PATH,
            )
            if POT_PROVIDER_URL:
                _check_pot_provider()
            await status_msg.edit_text(
                "YouTube вимагає підтвердження, що запит не від бота — таке буває "
                "для запитів із дата-центру. Адміну варто перевірити сервіс "
                "PO token: чи він доступний і чи збігаються версії плагіна та "
                "образу pot-provider (деталі в логах)."
            )
        else:
            await status_msg.edit_text(f"Не вдалося завантажити аудіо: {e}")

    finally:
        # yt-dlp оставляет не только .mp3/.webm, но и .f140.*, .opus, .part —
        # поэтому чистим по маске, а не по списку расширений
        for path in glob.glob(out_path_no_ext + "*"):
            try:
                os.remove(path)
            except OSError:
                logger.warning("Не удалось удалить временный файл %s", path)


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
