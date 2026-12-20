"""
All-Type Saver — Telegram bot (Flask + yt-dlp, webhook rejimi)

Ishlash tartibi:
  1. Telegram webhook orqali Flask'ga update yuboradi.
  2. Foydalanuvchi havola yuborsa -> Audio/Video inline tugmalari chiqadi.
  3. Tugma bosilsa -> yuklash alohida oqimda (Thread) boshlanadi,
     webhook esa darhol 200 OK qaytaradi.
  4. Fayl yuboriladi va vaqtinchalik papka `finally` da o'chiriladi.

Muhit o'zgaruvchilari:
  BOT_TOKEN       (majburiy)  BotFather'dan olingan token
  WEBHOOK_SECRET  (ixtiyoriy) setWebhook'dagi secret_token bilan bir xil bo'lsin
  YT_COOKIES      (ixtiyoriy) cookies.txt yo'li (masalan /etc/secrets/cookies.txt)
"""

import asyncio
import glob
import html
import logging
import os
import re
import shutil
import threading
import uuid

import requests
import yt_dlp
from flask import Flask, jsonify, request
from shazamio import Shazam

# --------------------------------------------------------------------------- #
# Sozlamalar
# --------------------------------------------------------------------------- #
BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN muhit o'zgaruvchisi o'rnatilmagan!")

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET")
YT_COOKIES = os.environ.get("YT_COOKIES")

API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"
DOWNLOAD_ROOT = "/tmp/yt_downloads"
TG_FILE_LIMIT = 50 * 1024 * 1024        # Telegram Bot API: 50 MB
HARD_DOWNLOAD_LIMIT = 500 * 1024 * 1024  # serverni himoya qilish uchun
SONG_MAX_DURATION = 15 * 60              # original qo'shiq qidirish: max 15 daqiqa
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

# Bir vaqtda ko'pi bilan 2 ta yuklash (Render'ning kichik rejalarida RAM/CPU uchun)
download_slots = threading.BoundedSemaphore(2)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("all-type-saver")

app = Flask(__name__)

WELCOME_TEXT = (
    "👋 <b>Assalomu alaykum! All-Type Saver botiga xush kelibsiz!</b>\n\n"
    "Men sizga turli saytlardan <b>audio</b> va <b>video</b> yuklab beraman:\n"
    "▫️ YouTube\n"
    "▫️ Instagram\n"
    "▫️ TikTok\n"
    "▫️ Facebook, Twitter/X, Pinterest va yana ko'plab saytlar\n\n"
    "📌 <b>Qanday ishlatiladi?</b>\n"
    "1. Menga havola (link) yuboring\n"
    "2. <b>🎵 Audio (MP3)</b> yoki <b>🎬 Video (MP4)</b> tugmasini tanlang\n"
    "    (yoki <b>🔎 Original qo'shiqni topish</b> — videodagi musiqa nomini aniqlayman)\n"
    "3. Bir oz kuting — fayl tayyor bo'ladi! ✅\n\n"
    "⚠️ Telegram cheklovi sababli <b>50 MB</b> dan katta fayllarni yubora olmayman.\n\n"
    "Boshlash uchun havolani yuboring 👇"
)


# --------------------------------------------------------------------------- #
# Telegram API yordamchilari
# --------------------------------------------------------------------------- #
def tg(method, **payload):
    """Telegram Bot API'ga JSON so'rov. Xatolikda None qaytaradi (yiqilmaydi)."""
    try:
        r = requests.post(f"{API_URL}/{method}", json=payload, timeout=20)
        if not r.ok:
            log.warning("Telegram %s xato: %s", method, r.text[:300])
            return None
        return r.json().get("result")
    except requests.RequestException as exc:
        log.warning("Telegram %s tarmoq xatosi: %s", method, exc)
        return None


def send_text(chat_id, text, **extra):
    return tg("sendMessage", chat_id=chat_id, text=text,
              parse_mode="HTML", disable_web_page_preview=True, **extra)


def edit_text(chat_id, message_id, text):
    return tg("editMessageText", chat_id=chat_id, message_id=message_id,
              text=text, parse_mode="HTML")


def send_file(chat_id, kind, path, title):
    """Faylni multipart orqali yuboradi. kind: 'audio' | 'video'."""
    method, field = ("sendAudio", "audio") if kind == "audio" else ("sendVideo", "video")
    data = {"chat_id": chat_id, "caption": "✅ @alltypesaver_bot orqali yuklandi"}
    if kind == "audio":
        data["title"] = title[:64]
    else:
        data["supports_streaming"] = "true"

    with open(path, "rb") as fh:
        r = requests.post(
            f"{API_URL}/{method}",
            data=data,
            files={field: (os.path.basename(path), fh)},
            timeout=(10, 600),  # (ulanish, yuklash)
        )
    if not r.ok:
        raise RuntimeError(f"{method} xatosi: {r.text[:300]}")


# --------------------------------------------------------------------------- #
# yt-dlp
# --------------------------------------------------------------------------- #
def build_ydl_opts(kind, workdir):
    opts = {
        "outtmpl": os.path.join(workdir, "%(title).80s.%(ext)s"),
        "noplaylist": True,
        "windowsfilenames": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": HARD_DOWNLOAD_LIMIT,
        "socket_timeout": 30,
        "retries": 3,
    }
    if YT_COOKIES and os.path.isfile(YT_COOKIES):
        opts["cookiefile"] = YT_COOKIES

    if kind == "song":
        # Faqat qisqa kontent: uzun videolarni yuklab o'tirmaymiz
        opts["match_filter"] = yt_dlp.utils.match_filter_func(
            f"duration <= {SONG_MAX_DURATION}")

    if kind in ("audio", "song"):
        opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }],
        })
    else:
        opts.update({
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "merge_output_format": "mp4",
        })
    return opts


def find_output(workdir, kind):
    """Yuklangan yakuniy faylni topadi."""
    ext = "mp4" if kind == "video" else "mp3"
    files = glob.glob(os.path.join(workdir, f"*.{ext}"))
    if not files:  # zaxira: papkadagi istalgan fayl
        files = [f for f in glob.glob(os.path.join(workdir, "*")) if os.path.isfile(f)]
    return max(files, key=os.path.getsize) if files else None


def find_original_song(file_path):
    """
    Audio fayl bo'yicha Shazam orqali original qo'shiqni aniqlaydi.
    Topilsa {"title", "artist", "url", "cover"} lug'atini, aks holda None qaytaradi.
    shazamio asinxron, shuning uchun alohida oqimda asyncio.run() ishlatamiz.
    """
    async def _recognize():
        return await Shazam().recognize(file_path)

    result = asyncio.run(_recognize())
    track = (result or {}).get("track")
    if not track:
        return None
    return {
        "title": track.get("title") or "Noma'lum",
        "artist": track.get("subtitle") or "Noma'lum ijrochi",
        "url": track.get("url"),
        "cover": (track.get("images") or {}).get("coverart"),
    }


def send_song_result(chat_id, song):
    text = (f"🎶 <b>{html.escape(song['title'])}</b>\n"
            f"👤 {html.escape(song['artist'])}")
    if song.get("url"):
        text += f"\n\n🔗 <a href=\"{html.escape(song['url'], quote=True)}\">Shazam'da ochish</a>"
    if song.get("cover"):
        tg("sendPhoto", chat_id=chat_id, photo=song["cover"],
           caption=text, parse_mode="HTML")
    else:
        send_text(chat_id, text)


def download_and_send(chat_id, status_msg_id, url, kind, callback_id):
    # Tugmadagi "soat" belgisini o'chirish
    tg("answerCallbackQuery", callback_query_id=callback_id)

    workdir = os.path.join(DOWNLOAD_ROOT, uuid.uuid4().hex)
    try:
        os.makedirs(workdir, exist_ok=True)

        edit_text(chat_id, status_msg_id, "⏳ Navbat kutilmoqda...")
        with download_slots:
            edit_text(chat_id, status_msg_id, "⬇️ Yuklab olinmoqda, iltimos kuting...")
            with yt_dlp.YoutubeDL(build_ydl_opts(kind, workdir)) as ydl:
                info = ydl.extract_info(url, download=True)
            title = (info or {}).get("title") or "All-Type Saver"

            path = find_output(workdir, kind)
            if not path:
                edit_text(chat_id, status_msg_id,
                          "❌ Faylni yuklab bo'lmadi (u juda katta yoki qo'shiq qidirish uchun "
                          "juda uzun bo'lishi mumkin — 15 daqiqagacha bo'lsin).")
                return

            if kind == "song":
                edit_text(chat_id, status_msg_id, "🔎 Qo'shiq aniqlanmoqda...")
                song = find_original_song(path)
                if song:
                    send_song_result(chat_id, song)
                    tg("deleteMessage", chat_id=chat_id, message_id=status_msg_id)
                else:
                    edit_text(chat_id, status_msg_id,
                              "😕 Afsus, bu audiodagi qo'shiqni aniqlay olmadim.\n"
                              "Musiqa aniq eshitiladigan boshqa havolani sinab ko'ring.")
                return

            size = os.path.getsize(path)
            if size > TG_FILE_LIMIT:
                mb = size / (1024 * 1024)
                edit_text(
                    chat_id, status_msg_id,
                    f"⚠️ Fayl hajmi <b>{mb:.1f} MB</b> — Telegram botlar uchun 50 MB "
                    f"chegarasidan katta, shuning uchun yubora olmayman.\n\n"
                    + ("Qisqaroq videoni sinab ko'ring."
                       if kind == "video"
                       else "Qisqaroq audioni sinab ko'ring.")
                    + (" Yoki 🎵 Audio (MP3) variantini tanlang." if kind == "video" else "")
                )
                return

            edit_text(chat_id, status_msg_id, "📤 Telegramga yuborilmoqda...")
            send_file(chat_id, kind, path, title)

        # Muvaffaqiyatli — holat xabarini o'chiramiz
        tg("deleteMessage", chat_id=chat_id, message_id=status_msg_id)

    except yt_dlp.utils.DownloadError as exc:
        log.warning("yt-dlp xatosi (%s): %s", url, exc)
        edit_text(chat_id, status_msg_id,
                  "❌ Bu havoladan yuklab bo'lmadi.\n"
                  "Havola to'g'riligini, kontent ochiq (private emas) ekanini tekshiring.")
    except Exception:  # noqa: BLE001
        log.exception("Kutilmagan xato (%s)", url)
        edit_text(chat_id, status_msg_id,
                  "❌ Kutilmagan xatolik yuz berdi. Keyinroq qayta urinib ko'ring.")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)  # vaqtinchalik fayllarni tozalash


# --------------------------------------------------------------------------- #
# Update handlerlar
# --------------------------------------------------------------------------- #
def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or msg.get("caption") or "").strip()

    if text.startswith("/start"):
        send_text(chat_id, WELCOME_TEXT)
        return

    match = URL_RE.search(text)
    if not match:
        send_text(chat_id, "🔗 Iltimos, <b>http://</b> yoki <b>https://</b> bilan "
                           "boshlanuvchi havola yuboring.")
        return

    keyboard = {"inline_keyboard": [[
        {"text": "🎵 Audio (MP3)", "callback_data": "dl:audio"},
        {"text": "🎬 Video (MP4)", "callback_data": "dl:video"},
    ], [
        {"text": "🔎 Original qo'shiqni topish", "callback_data": "dl:song"},
    ]]}
    # Foydalanuvchi xabariga reply qilamiz — callbackda havolani shu yerdan olamiz
    # (holatni saqlash shart emas, bir nechta worker bilan ham ishlaydi).
    send_text(chat_id, "Qaysi formatda yuklab olay? 👇",
              reply_markup=keyboard,
              reply_parameters={"message_id": msg["message_id"],
                                "allow_sending_without_reply": True})


def handle_callback(cq):
    data = cq.get("data", "")
    message = cq.get("message") or {}
    chat_id = message.get("chat", {}).get("id")
    status_msg_id = message.get("message_id")

    if not data.startswith("dl:") or chat_id is None:
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        return
    kind = {"dl:audio": "audio", "dl:video": "video", "dl:song": "song"}.get(data)
    if kind is None:
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        return

    original = message.get("reply_to_message") or {}
    text = original.get("text") or original.get("caption") or ""
    match = URL_RE.search(text)
    if not match:
        tg("answerCallbackQuery", callback_query_id=cq["id"],
           text="Havola topilmadi. Uni qayta yuboring.", show_alert=True)
        return

    url = match.group(0)
    # Tugmalarni olib tashlaymiz (qayta bosishdan saqlanish) va oqim ishga tushadi
    edit_text(chat_id, status_msg_id, "⏳ Boshlanmoqda...")
    threading.Thread(
        target=download_and_send,
        args=(chat_id, status_msg_id, url, kind, cq["id"]),
        daemon=True,
    ).start()


# --------------------------------------------------------------------------- #
# Flask marshrutlar
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    return "All-Type Saver ishlayapti ✅", 200


@app.route("/healthz")
def healthz():
    return "ok", 200


@app.route(f"/webhook/{BOT_TOKEN}", methods=["POST"])
def webhook():
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return jsonify(ok=False), 403

    update = request.get_json(silent=True) or {}
    try:
        if "message" in update:
            handle_message(update["message"])
        elif "callback_query" in update:
            handle_callback(update["callback_query"])
    except Exception:  # noqa: BLE001
        log.exception("Update'ni qayta ishlashda xato")

    # Har doim 200 — aks holda Telegram bir xil update'ni qayta-qayta yuboradi
    return jsonify(ok=True), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
