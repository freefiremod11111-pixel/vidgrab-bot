"""Telegram-бот для скачивания видео/аудио (YouTube, Instagram, TikTok, VK, X и др.) через yt-dlp.

Работает в режиме webhook: Telegram -> Cloudflare Tunnel -> этот ПК (localhost:PORT).
Запуск — через start.ps1 (он поднимает туннель и передаёт адрес в WEBHOOK_URL).

До 50 МБ видео отправляется обычным видео через Bot API.
Больше 50 МБ — файлом (документом) через MTProto/Telethon, до 2 ГБ. Для этого в .env нужны API_ID и API_HASH
(берутся на https://my.telegram.org -> API development tools).
"""
import asyncio
import glob
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
import uuid

import yt_dlp
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBHOOK_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
LISTEN = os.environ.get("LISTEN", "127.0.0.1")  # в Docker/Render — 0.0.0.0
API_ID = os.environ.get("API_ID", "").strip()
API_HASH = os.environ.get("API_HASH", "").strip()
BOTAPI_MAX = 50 * 1024 * 1024  # лимит Bot API на отправку файла
MTPROTO_MAX = 2000 * 1024 * 1024  # лимит Telegram для ботов через MTProto
COOKIES = os.path.join(BASE_DIR, "cookies.txt")  # необязательно: для Instagram/закрытого контента

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telethon").setLevel(logging.WARNING)
log = logging.getLogger("bot")

URL_RE = re.compile(r"https?://\S+")
pending: dict[str, dict] = {}  # короткий id -> {"url", "title"} (callback_data ограничен 64 байтами)
tg_client = None  # Telethon-клиент (если заданы API_ID/API_HASH)


def find_ffmpeg() -> str | None:
    local = os.path.join(BASE_DIR, "tools", "ffmpeg.exe")
    if os.path.exists(local):
        return os.path.dirname(local)
    path = shutil.which("ffmpeg")
    if path:
        return os.path.dirname(path)
    pattern = os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "**", "bin", "ffmpeg.exe"
    )
    hits = glob.glob(pattern, recursive=True)
    return os.path.dirname(hits[0]) if hits else None


FFMPEG_DIR = find_ffmpeg()


SECRET_COOKIES = "/etc/secrets/cookies.txt"  # Render: Secret File с именем cookies.txt


def cookies_path() -> str | None:
    if os.path.exists(COOKIES):
        return COOKIES
    if os.path.exists(SECRET_COOKIES):
        # Secret File доступен только для чтения, а yt-dlp дописывает cookies — работаем с копией
        dst = os.path.join(tempfile.gettempdir(), "yt_cookies.txt")
        if not os.path.exists(dst):
            shutil.copy(SECRET_COOKIES, dst)
        return dst
    return None


def base_opts() -> dict:
    opts = {"noplaylist": True, "quiet": True, "no_warnings": True, "noprogress": True}
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR
    cookies = cookies_path()
    if cookies:
        opts["cookiefile"] = cookies
    return opts


def fmt_size(n: float | None) -> str:
    if not n:
        return ""
    mb = n / 1024 / 1024
    return f"~{mb / 1024:.1f} ГБ" if mb >= 1024 else f"~{mb:.0f} МБ"


def video_format(h: int) -> str:
    return (
        f"bv*[height={h}][vcodec^=avc1]+ba[ext=m4a]/bv*[height={h}]+ba/b[height={h}]/"
        f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
    )


def probe(url: str) -> dict:
    """Получает список доступных качеств: {"title", "qualities": [(height, approx_bytes)], "audio": bytes}.
    Размер считается по тем же форматам, которые yt-dlp выберет при скачивании."""
    with yt_dlp.YoutubeDL(base_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
        if info.get("_type") == "playlist" and info.get("entries"):
            info = next(e for e in info["entries"] if e)
        formats = info.get("formats") or [info]
        dur = info.get("duration") or 0

        def size(f):
            s = f.get("filesize") or f.get("filesize_approx")
            if not s and f.get("tbr") and dur:
                s = f["tbr"] * 1000 / 8 * dur
            return s or 0

        def pick(spec):
            try:
                sel = ydl.build_format_selector(spec)
                f = next(iter(sel({"formats": formats, "has_merged_format": False, "incomplete_formats": False})))
            except Exception:
                return 0
            return sum(size(p) for p in (f.get("requested_formats") or [f]))

        heights = sorted({f["height"] for f in formats if f.get("height") and f.get("vcodec") != "none"}, reverse=True)
        qualities = [(h, pick(video_format(h))) for h in heights]
        audio = pick("bestaudio/best")
    return {"title": info.get("title") or "", "qualities": qualities, "audio": audio}


def download(url: str, mode: str, height: int, progress) -> tuple[str, dict]:
    outdir = tempfile.mkdtemp(prefix="tgdl_")
    opts = base_opts()
    opts["outtmpl"] = os.path.join(outdir, "%(title).80B.%(ext)s")
    opts["restrictfilenames"] = True
    opts["progress_hooks"] = [progress]
    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    elif height:
        opts["format"] = video_format(height)
        opts["merge_output_format"] = "mp4"
    else:
        opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
        opts["merge_output_format"] = "mp4"
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = [os.path.join(outdir, f) for f in os.listdir(outdir) if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise RuntimeError("файл не скачался")
    return max(files, key=os.path.getsize), info or {}


class Status:
    """Редактирует сообщение со статусом не чаще раза в 3 секунды."""

    def __init__(self, query):
        self.q = query
        self.last = 0.0
        self.text = ""

    async def set(self, text: str, force: bool = False) -> None:
        if text == self.text or (not force and time.monotonic() - self.last < 3):
            return
        self.text, self.last = text, time.monotonic()
        try:
            await self.q.edit_message_text(text)
        except BadRequest:
            pass


def bar(done: float, total: float) -> str:
    p = min(done / total, 1) if total else 0
    return f"{'▓' * int(p * 10)}{'░' * (10 - int(p * 10))} {p * 100:.0f}%"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    big = "до 2 ГБ (больше 50 МБ — файлом)" if tg_client else "до 50 МБ"
    await update.message.reply_text(
        "Привет! Пришли ссылку на видео (YouTube, Instagram, TikTok, VK, X, Reddit и др.) — "
        f"выбери качество, и я пришлю видео или MP3.\n\nРазмер: {big}."
    )


async def on_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    m = URL_RE.search(update.message.text or "")
    if not m:
        await update.message.reply_text("Пришли ссылку на видео 🙂")
        return
    url = m.group(0)
    msg = await update.message.reply_text("🔍 Смотрю, какие есть качества…")
    try:
        meta = await asyncio.to_thread(probe, url)
    except Exception as e:
        log.warning("probe error: %s", e)
        err = str(e).lower()
        need_login = any(w in err for w in ("sign in", "log in", "logged-in", "login", "cookies"))
        hint = "\n\n🔒 Сайт требует вход — боту нужны cookies (файл cookies.txt)." if need_login else ""
        await msg.edit_text(f"❌ Не получилось открыть ссылку:\n{str(e).replace('ERROR: ', '')[:300]}{hint}")
        return

    key = uuid.uuid4().hex[:10]
    pending[key] = {"url": url, "title": meta["title"]}
    limit = MTPROTO_MAX if tg_client else BOTAPI_MAX
    buttons = []
    for h, s in meta["qualities"]:
        if s and s > limit * 1.1:
            continue  # точно не влезет
        mark = " 📄" if s and s > BOTAPI_MAX else ""
        buttons.append(InlineKeyboardButton(f"{h}p {fmt_size(s)}{mark}".strip(), callback_data=f"v:{key}:{h}"))
    if not buttons:
        buttons.append(InlineKeyboardButton("🎬 Видео", callback_data=f"v:{key}:0"))
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(f"🎵 MP3 {fmt_size(meta['audio'])}".strip(), callback_data=f"a:{key}:0")])
    note = "\n📄 — больше 50 МБ, придёт файлом." if tg_client and any("📄" in b.text for b in buttons) else ""
    await msg.edit_text(f"🎬 {meta['title'][:200]}\n\nВыбери качество:{note}", reply_markup=InlineKeyboardMarkup(rows))


async def send_big(chat_id: int, path: str, caption: str, status: Status) -> None:
    from telethon import utils
    from telethon.tl.types import InputPeerChannel, InputPeerChat, InputPeerUser, PeerChannel, PeerChat

    try:
        peer = await tg_client.get_input_entity(chat_id)
    except ValueError:
        real_id, kind = utils.resolve_id(chat_id)
        peer = {PeerChat: lambda: InputPeerChat(real_id), PeerChannel: lambda: InputPeerChannel(real_id, 0)}.get(
            kind, lambda: InputPeerUser(real_id, 0))()

    async def progress(sent, total):
        await status.set(f"📤 Отправляю файлом…\n{bar(sent, total)}")

    await tg_client.send_file(peer, path, caption=caption, force_document=True, progress_callback=progress)


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    kind, key, height = q.data.split(":")
    item = pending.pop(key, None)
    if not item:
        await q.edit_message_text("Ссылка устарела, пришли её ещё раз.")
        return
    url, height = item["url"], int(height)
    mode = "audio" if kind == "a" else "video"
    chat_id = q.message.chat_id
    status = Status(q)
    await status.set("⏳ Скачиваю…", force=True)

    loop = asyncio.get_running_loop()

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            text = f"⏳ Скачиваю…\n{bar(d.get('downloaded_bytes', 0), total)}" if total else "⏳ Скачиваю…"
            asyncio.run_coroutine_threadsafe(status.set(text), loop)
        elif d.get("status") == "finished":
            asyncio.run_coroutine_threadsafe(status.set("⚙️ Обрабатываю…", force=True), loop)

    path = None
    try:
        await context.bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
        path, info = await asyncio.to_thread(download, url, mode, height, hook)
        size = os.path.getsize(path)
        title = (info.get("title") or item["title"])[:200]

        if size > BOTAPI_MAX:
            if not tg_client:
                await status.set(
                    f"😔 Файл весит {fmt_size(size)}, а без API_ID/API_HASH бот может отправить только до 50 МБ. "
                    "Выбери качество пониже.", force=True)
                return
            if size > MTPROTO_MAX:
                await status.set(f"😔 Файл весит {fmt_size(size)} — это больше 2 ГБ, Telegram не примет. "
                                 "Выбери качество пониже.", force=True)
                return
            await status.set("📤 Отправляю файлом…", force=True)
            await send_big(chat_id, path, title, status)
        else:
            await status.set("📤 Отправляю…", force=True)
            with open(path, "rb") as f:
                if mode == "audio":
                    await context.bot.send_audio(chat_id, f, title=title, performer=info.get("uploader"),
                                                 read_timeout=300, write_timeout=300)
                else:
                    await context.bot.send_video(chat_id, f, caption=title, supports_streaming=True,
                                                 width=info.get("width"), height=info.get("height"),
                                                 duration=int(info["duration"]) if info.get("duration") else None,
                                                 read_timeout=300, write_timeout=300)
        await q.delete_message()
    except yt_dlp.utils.DownloadError as e:
        log.warning("download error: %s", e)
        await status.set(f"❌ Не получилось скачать:\n{str(e).replace('ERROR: ', '')[:300]}", force=True)
    except Exception as e:
        log.exception("failed")
        await status.set(f"❌ Ошибка: {e}", force=True)
    finally:
        if path:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)


async def post_init(app: Application) -> None:
    global tg_client
    if not (API_ID and API_HASH):
        log.info("API_ID/API_HASH не заданы — файлы больше 50 МБ отправляться не будут")
        return
    from telethon import TelegramClient

    tg_client = TelegramClient(os.path.join(BASE_DIR, "mtproto"), int(API_ID), API_HASH)
    await tg_client.start(bot_token=BOT_TOKEN)
    log.info("MTProto подключён — файлы до 2 ГБ")


async def post_shutdown(app: Application) -> None:
    if tg_client:
        await tg_client.disconnect()


def main() -> None:
    log.info("ffmpeg: %s", FFMPEG_DIR or "НЕ НАЙДЕН (склейка видео и MP3 не будут работать)")
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .read_timeout(60)
        .write_timeout(300)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r"^[va]:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_link))

    if WEBHOOK_URL:
        log.info("Webhook: %s/telegram", WEBHOOK_URL)
        app.run_webhook(
            listen=LISTEN,
            port=PORT,
            url_path="telegram",
            webhook_url=f"{WEBHOOK_URL}/telegram",
            secret_token=secrets.token_urlsafe(32),
            drop_pending_updates=True,
        )
    else:
        log.info("WEBHOOK_URL не задан — работаю через long polling")
        app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
