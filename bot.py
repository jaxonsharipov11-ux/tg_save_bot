"""
Telegram Business arxiv boti.

- Sizga kelgan (va o'zingiz yozgan) barcha xabarlarni bazaga saqlaydi
- Rasm, video, ovoz, dumaloq video, fayl, stiker va boshqalarni yuklab oladi
- /start -> suhbatlar ro'yxati, birortasini bossangiz o'sha odam bilan
  nusxalangan xabarlar va rasmlar chiqadi
- Tahrirlangan va o'chirilgan xabarlar belgilab qo'yiladi
"""
import asyncio
import base64
import hmac
import html as _html
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    FSInputFile,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ----------------------------- SOZLAMALAR -----------------------------
TOKEN = os.getenv("BOT_TOKEN", "").strip()
_owner = os.getenv("OWNER_ID", "").strip()
OWNER_ID = int(_owner) if _owner.isdigit() else 0  # sizning Telegram ID'ingiz
NOTIFY = os.getenv("NOTIFY", "1") == "1"  # yangi xabar kelganda bildirishnoma
TZ = timezone(timedelta(hours=5))  # Toshkent vaqti
# Render PORT beradi: serverda 0.0.0.0, kompyuterda faqat 127.0.0.1
ON_SERVER = "PORT" in os.environ
WEB_PORT = int(os.getenv("PORT") or os.getenv("WEB_PORT") or "8080")
WEB_HOST = "0.0.0.0" if ON_SERVER else "127.0.0.1"
WEB_USER = os.getenv("WEB_USER", "admin").strip()
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "").strip()
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL") or f"http://localhost:{WEB_PORT}"
CHATS_PER_PAGE = 8
MSGS_PER_PAGE = 8

BASE = Path(__file__).parent
DATA_DIR = Path(os.getenv("DATA_DIR") or BASE)  # Render'da doimiy disk
try:
    (DATA_DIR / "media").mkdir(parents=True, exist_ok=True)
except OSError:  # disk ulanmagan (bepul tarif): kod papkasiga yozamiz
    logging.warning("DATA_DIR=%s ga yozib bo'lmadi, %s ishlatiladi", DATA_DIR, BASE)
    DATA_DIR = BASE
    os.environ["DATA_DIR"] = str(BASE)  # sync_all.py ham shu papkani ishlatsin
MEDIA_DIR = DATA_DIR / "media"
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "arxiv.db"
# ----------------------------------------------------------------------

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("arxiv")

if not TOKEN or not OWNER_ID:
    raise SystemExit("Render -> Environment ga BOT_TOKEN va OWNER_ID (faqat raqam) kiriting.")

bot = Bot(TOKEN)
dp = Dispatcher()

# Faqat egasi botni boshqara oladi
dp.message.filter(F.from_user.id == OWNER_ID)
dp.callback_query.filter(F.from_user.id == OWNER_ID)

# ------------------------------- BAZA ---------------------------------
db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS chats(
        chat_id INTEGER PRIMARY KEY,
        name TEXT,
        username TEXT,
        last_ts INTEGER DEFAULT 0,
        unread INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        message_id INTEGER,
        sender_name TEXT,
        is_out INTEGER DEFAULT 0,
        type TEXT,
        text TEXT,
        orig_text TEXT,
        file_id TEXT,
        file_path TEXT,
        ts INTEGER,
        edited INTEGER DEFAULT 0,
        deleted INTEGER DEFAULT 0,
        UNIQUE(chat_id, message_id)
    );
    CREATE INDEX IF NOT EXISTS idx_msg_chat_ts ON messages(chat_id, ts DESC, id DESC);
    """
)
db.commit()


# ----------------------------- YORDAMCHI ------------------------------
def trim(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def extract(m: Message):
    """(tur, matn, file_id, kengaytma) qaytaradi."""
    if m.text:
        return "text", m.text, None, None
    cap = m.caption or ""
    if m.photo:
        return "photo", cap, m.photo[-1].file_id, "jpg"
    if m.video:
        return "video", cap, m.video.file_id, "mp4"
    if m.animation:
        return "animation", cap, m.animation.file_id, "mp4"
    if m.voice:
        return "voice", cap, m.voice.file_id, "ogg"
    if m.video_note:
        return "video_note", "", m.video_note.file_id, "mp4"
    if m.audio:
        ext = (m.audio.file_name or "a.mp3").rsplit(".", 1)[-1]
        return "audio", cap, m.audio.file_id, ext
    if m.document:
        name = m.document.file_name or "file.bin"
        ext = name.rsplit(".", 1)[-1] if "." in name else "bin"
        return "document", (cap or name), m.document.file_id, ext
    if m.sticker:
        ext = "tgs" if m.sticker.is_animated else "webm" if m.sticker.is_video else "webp"
        return "sticker", m.sticker.emoji or "", m.sticker.file_id, ext
    return "other", "[qo'llab-quvvatlanmaydigan xabar turi]", None, None


def safe_ext(ext: str) -> str:
    """Fayl nomidan kelgan kengaytmani tozalaydi (yo'l belgilarisiz)."""
    return re.sub(r"[^A-Za-z0-9]", "", ext or "")[:10] or "bin"


async def save_media(file_id, chat_id, message_id, ext, suffix=""):
    if not file_id:
        return None
    path = MEDIA_DIR / f"{chat_id}_{message_id}{suffix}.{safe_ext(ext)}"
    try:
        await bot.download(file_id, destination=path)
        return str(path)
    except Exception as e:  # katta fayl (20MB+) va hokazo
        log.warning("Yuklab bo'lmadi %s: %s", path.name, e)
        return None


def upsert_chat(chat_id, name, username, ts, incoming):
    db.execute(
        """INSERT INTO chats(chat_id,name,username,last_ts,unread)
           VALUES(?,?,?,?,?)
           ON CONFLICT(chat_id) DO UPDATE SET
             name=excluded.name, username=excluded.username,
             last_ts=MAX(last_ts, excluded.last_ts),
             unread=unread + ?""",
        (chat_id, name, username, ts, 1 if incoming else 0, 1 if incoming else 0),
    )


def head(r) -> str:
    t = datetime.fromtimestamp(r["ts"], TZ).strftime("%d.%m.%Y %H:%M")
    who = "➡️ Siz" if r["is_out"] else f"⬅️ {r['sender_name']}"
    flags = ""
    if r["edited"]:
        flags += "  ✏️ tahrirlangan"
    if r["deleted"]:
        flags += "  🗑 o'chirilgan"
    return f"{who} · {t}{flags}"


SEND_MAP = {
    "photo": ("send_photo", "photo", True),
    "video": ("send_video", "video", True),
    "animation": ("send_animation", "animation", True),
    "voice": ("send_voice", "voice", True),
    "audio": ("send_audio", "audio", True),
    "document": ("send_document", "document", True),
    "sticker": ("send_sticker", "sticker", False),
    "video_note": ("send_video_note", "video_note", False),
}


async def call_retry(coro_factory):
    for _ in range(3):
        try:
            return await coro_factory()
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
    return await coro_factory()


async def send_record(to_chat: int, r):
    """Saqlangan bitta xabarni egasiga ko'rsatadi."""
    h = head(r)
    body = r["text"] or ""
    if r["edited"] and r["orig_text"]:
        body += f"\n\n📝 Avval: {r['orig_text']}"
    t = r["type"]

    if t in ("text", "other") or t not in SEND_MAP:
        await call_retry(lambda: bot.send_message(to_chat, trim(f"{h}\n\n{body}", 4096)))
        return

    method, arg, has_caption = SEND_MAP[t]
    extra = {}
    if has_caption:
        extra["caption"] = trim(f"{h}\n\n{body}".strip(), 1024)
    else:
        await call_retry(lambda: bot.send_message(to_chat, h))

    candidates = []
    if r["file_id"]:
        candidates.append(r["file_id"])
    if r["file_path"] and os.path.exists(r["file_path"]):
        candidates.append(FSInputFile(r["file_path"]))
    # avval mahalliy nusxa (o'chirilgan bo'lsa ham ishlaydi), keyin file_id
    candidates.sort(key=lambda x: 0 if isinstance(x, FSInputFile) and r["deleted"] else 1)

    for media in candidates:
        try:
            await call_retry(lambda: getattr(bot, method)(to_chat, **{arg: media}, **extra))
            return
        except TelegramBadRequest as e:
            log.warning("Yuborishda xato (%s): %s", t, e)
    await bot.send_message(to_chat, h + "\n⚠️ Faylni ko'rsatib bo'lmadi (juda katta yoki mavjud emas).")


# ---------------------- BUSINESS: XABARLARNI YIG'ISH ----------------------
@dp.business_connection()
async def on_connection(bc: BusinessConnection):
    log.info("Business ulanish: user=%s enabled=%s", bc.user.id, bc.is_enabled)
    if bc.user.id == OWNER_ID:
        txt = "✅ Akkauntingiz ulandi. Endi xabarlar arxivlanadi." if bc.is_enabled else "⚠️ Ulanish o'chirildi."
        try:
            await bot.send_message(OWNER_ID, txt)
        except Exception:
            pass


@dp.business_message()
async def on_biz_message(m: Message):
    out = bool(m.from_user and m.from_user.id == OWNER_ID)
    t, text, fid, ext = extract(m)
    path = await save_media(fid, m.chat.id, m.message_id, ext)
    ts = int(m.date.timestamp())
    chat_name = m.chat.full_name or m.chat.title or str(m.chat.id)
    sender = (m.from_user.full_name if m.from_user else chat_name)

    cur = db.execute(
        """INSERT OR IGNORE INTO messages
           (chat_id,message_id,sender_name,is_out,type,text,file_id,file_path,ts)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (m.chat.id, m.message_id, sender, int(out), t, text, fid, path, ts),
    )
    inserted = cur.rowcount == 1
    if not inserted:  # tarix sinxroni oldin saqlagan: yetishmaganini to'ldiramiz
        db.execute(
            """UPDATE messages SET file_id=COALESCE(file_id, ?), file_path=COALESCE(file_path, ?)
               WHERE chat_id=? AND message_id=?""",
            (fid, path, m.chat.id, m.message_id),
        )
    upsert_chat(m.chat.id, chat_name, m.chat.username, ts, incoming=inserted and not out)
    db.commit()

    if NOTIFY and not out:
        preview = {
            "photo": "🖼 Rasm", "video": "🎬 Video", "voice": "🎤 Ovozli xabar",
            "video_note": "⭕ Dumaloq video", "audio": "🎵 Audio",
            "document": "📎 Fayl", "sticker": "💟 Stiker", "animation": "🎞 GIF",
        }.get(t, "")
        body = trim((preview + " " + text).strip(), 150)
        kb = InlineKeyboardBuilder()
        kb.button(text="📂 Ochish", callback_data=f"c:{m.chat.id}:0:0")
        try:
            await bot.send_message(
                OWNER_ID, f"📩 {chat_name}\n{body}",
                reply_markup=kb.as_markup(), disable_notification=True,
            )
        except Exception as e:
            log.warning("Bildirishnoma xatosi: %s", e)


@dp.edited_business_message()
async def on_biz_edit(m: Message):
    row = db.execute(
        "SELECT * FROM messages WHERE chat_id=? AND message_id=?", (m.chat.id, m.message_id)
    ).fetchone()
    t, text, fid, ext = extract(m)
    if not row:
        await on_biz_message(m)
        return
    path = row["file_path"]
    new_file = bool(fid and row["file_id"] and fid != row["file_id"])
    if text == row["text"] and t == row["type"] and not new_file:
        return
    if new_file:
        path = await save_media(fid, m.chat.id, m.message_id, ext, f"_v{int(time.time())}") or path
    db.execute(
        """UPDATE messages SET text=?, type=?, file_id=?, file_path=?, edited=1,
           orig_text=COALESCE(orig_text, ?) WHERE id=?""",
        (text, t, fid, path, row["text"], row["id"]),
    )
    db.commit()


@dp.deleted_business_messages()
async def on_biz_delete(ev: BusinessMessagesDeleted):
    marks = ",".join("?" * len(ev.message_ids))
    db.execute(
        f"UPDATE messages SET deleted=1 WHERE chat_id=? AND message_id IN ({marks})",
        (ev.chat.id, *ev.message_ids),
    )
    db.commit()
    if not NOTIFY:
        return
    rows = db.execute(
        f"SELECT * FROM messages WHERE chat_id=? AND is_out=0 AND message_id IN ({marks})",
        (ev.chat.id, *ev.message_ids),
    ).fetchall()
    for r in rows[:10]:
        await send_record(OWNER_ID, r)


# ------------------------------ INTERFEYS ------------------------------
def chats_keyboard(rows, page: int, total_pages: int):
    kb = InlineKeyboardBuilder()
    for c in rows:
        cnt = db.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (c["chat_id"],)).fetchone()[0]
        mark = f"🔴{c['unread']} " if c["unread"] else ""
        kb.button(text=trim(f"{mark}{c['name']} · {cnt}", 48), callback_data=f"c:{c['chat_id']}:0:0")
    kb.adjust(1)
    if total_pages > 1:
        nav = InlineKeyboardBuilder()
        if page > 0:
            nav.button(text="◀️", callback_data=f"l:{page - 1}")
        nav.button(text=f"{page + 1}/{total_pages}", callback_data="noop")
        if page < total_pages - 1:
            nav.button(text="▶️", callback_data=f"l:{page + 1}")
        kb.attach(nav)
    return kb.as_markup()


def list_view(page: int):
    total = db.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
    pages = max(1, -(-total // CHATS_PER_PAGE))
    page = max(0, min(page, pages - 1))
    rows = db.execute(
        "SELECT * FROM chats ORDER BY last_ts DESC LIMIT ? OFFSET ?",
        (CHATS_PER_PAGE, page * CHATS_PER_PAGE),
    ).fetchall()
    if not total:
        return "Hozircha arxiv bo'sh. Xabarlar kela boshlagach shu yerda chiqadi.", None
    unread = db.execute("SELECT COALESCE(SUM(unread),0) FROM chats").fetchone()[0]
    text = (f"👥 Suhbatlar: {total}\n🔴 O'qilmagan: {unread}\n\n"
            f"🌐 Chat ko'rinishi (chap/o'ng): brauzerda {PUBLIC_URL} ni oching\n\nBirini tanlang:")
    return text, chats_keyboard(rows, page, pages)


@dp.message(CommandStart())
async def cmd_start(m: Message):
    text, kb = list_view(0)
    await m.answer(text, reply_markup=kb)


@dp.message(Command("find"))
async def cmd_find(m: Message):
    q = (m.text or "").partition(" ")[2].strip()
    if not q:
        await m.answer("Ishlatilishi: /find ism yoki so'z")
        return
    like = f"%{q}%"
    rows = db.execute(
        """SELECT * FROM chats WHERE name LIKE ? OR username LIKE ?
           OR chat_id IN (SELECT chat_id FROM messages WHERE text LIKE ?)
           ORDER BY last_ts DESC LIMIT 20""",
        (like, like, like),
    ).fetchall()
    if not rows:
        await m.answer("Hech narsa topilmadi.")
        return
    await m.answer(f"🔎 «{q}» bo'yicha topildi: {len(rows)}", reply_markup=chats_keyboard(rows, 0, 1))


@dp.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@dp.callback_query(F.data.startswith("l:"))
async def cb_list(cb: CallbackQuery):
    page = int(cb.data.split(":")[1])
    text, kb = list_view(page)
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await cb.message.answer(text, reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data.startswith("c:"))
async def cb_chat(cb: CallbackQuery):
    _, cid, off, only_media = cb.data.split(":")
    cid, off, only_media = int(cid), int(off), int(only_media)
    chat = db.execute("SELECT * FROM chats WHERE chat_id=?", (cid,)).fetchone()
    if not chat:
        await cb.answer("Suhbat topilmadi", show_alert=True)
        return
    await cb.answer()

    where = "chat_id=?" + (" AND type NOT IN ('text','other')" if only_media else "")
    total = db.execute(f"SELECT COUNT(*) FROM messages WHERE {where}", (cid,)).fetchone()[0]
    rows = db.execute(
        f"SELECT * FROM messages WHERE {where} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
        (cid, MSGS_PER_PAGE, off),
    ).fetchall()[::-1]  # eskidan yangiga

    db.execute("UPDATE chats SET unread=0 WHERE chat_id=?", (cid,))
    db.commit()

    try:
        await cb.message.delete()
    except Exception:
        pass

    uname = f" (@{chat['username']})" if chat["username"] else ""
    mode = "🖼 faqat media" if only_media else "💬 hammasi"
    if rows:
        title = f"💬 {chat['name']}{uname}\n{mode} · jami {total} · ko'rsatilmoqda {off + 1}–{off + len(rows)}"
    else:
        title = f"💬 {chat['name']}{uname}\n{mode} · xabar yo'q"
    await bot.send_message(cb.from_user.id, title)

    for r in rows:
        await send_record(cb.from_user.id, r)
        await asyncio.sleep(0.05)

    kb = InlineKeyboardBuilder()
    nav = InlineKeyboardBuilder()
    if off + MSGS_PER_PAGE < total:
        nav.button(text="⬆️ Eskiroq", callback_data=f"c:{cid}:{off + MSGS_PER_PAGE}:{only_media}")
    if off > 0:
        nav.button(text="⬇️ Yangiroq", callback_data=f"c:{cid}:{max(0, off - MSGS_PER_PAGE)}:{only_media}")
    kb.attach(nav)
    kb.button(
        text="💬 Hammasi" if only_media else "🖼 Faqat media",
        callback_data=f"c:{cid}:0:{0 if only_media else 1}",
    )
    kb.button(text="🔄 Yangilash", callback_data=f"c:{cid}:0:{only_media}")
    kb.button(text="📋 Suhbatlar ro'yxati", callback_data="l:0")
    kb.adjust(2, 2, 1)
    await bot.send_message(cb.from_user.id, "⬇️ Boshqaruv", reply_markup=kb.as_markup())



# ------------------------- BRAUZERDA CHAT KO'RINISHI -------------------------
CSS = """
*{box-sizing:border-box}body{margin:0;font-family:system-ui,Segoe UI,Arial,sans-serif;background:#0e1621;color:#e8eef5}
a{color:#6ab3f3;text-decoration:none}
.top{position:sticky;top:0;background:#17212b;padding:12px 16px;display:flex;gap:12px;align-items:center;z-index:5;border-bottom:1px solid #0b121a}
.top h1{font-size:17px;margin:0;flex:1}.top input{background:#0e1621;border:1px solid #2b3a4a;color:#e8eef5;padding:8px 12px;border-radius:18px;outline:none}
.list{max-width:720px;margin:0 auto}
.row{display:flex;gap:12px;padding:12px 16px;border-bottom:1px solid #17212b;align-items:center;color:inherit}
.row:hover{background:#17212b}.av{width:46px;height:46px;border-radius:50%;background:#2b5278;display:flex;align-items:center;justify-content:center;font-weight:600;flex:none}
.mid{flex:1;min-width:0}.nm{font-weight:600}.pv{color:#8a9aab;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:14px}
.meta{text-align:right;font-size:12px;color:#8a9aab}.bd{background:#2b8ae0;color:#fff;border-radius:10px;padding:1px 7px;margin-top:4px;display:inline-block}
.chat{max-width:760px;margin:0 auto;padding:14px 12px 40px;display:flex;flex-direction:column;gap:6px}
.msg{max-width:78%;padding:7px 10px;border-radius:14px;word-wrap:break-word;overflow-wrap:anywhere;font-size:15px;line-height:1.4}
.in{align-self:flex-start;background:#182533;border-bottom-left-radius:4px}
.out{align-self:flex-end;background:#2b5278;border-bottom-right-radius:4px}
.t{font-size:11px;color:#9db0c3;text-align:right;margin-top:3px}
.msg img,.msg video{max-width:100%;max-height:420px;border-radius:10px;display:block;margin-bottom:4px}
.msg audio{width:260px;max-width:100%}
.flag{color:#f0b429;font-size:11px}.del{outline:1px dashed #e05a5a}
.orig{color:#9db0c3;font-size:12px;margin-top:4px;border-left:2px solid #f0b429;padding-left:6px}
.day{align-self:center;background:#182533;color:#9db0c3;font-size:12px;padding:3px 12px;border-radius:12px;margin:8px 0}
.more{align-self:center}.empty{text-align:center;color:#8a9aab;padding:40px}
"""


def _page(title: str, body: str, extra_top: str = "") -> web.Response:
    doc = (f"<!doctype html><html lang='uz'><head><meta charset='utf-8'>"
           f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>{_html.escape(title)}</title><style>{CSS}</style></head><body>"
           f"{extra_top}{body}</body></html>")
    return web.Response(text=doc, content_type="text/html")


def _esc(s) -> str:
    return _html.escape(s or "").replace("\n", "<br>")


async def web_index(req: web.Request):
    q = req.query.get("q", "").strip()
    if q:
        like = f"%{q}%"
        rows = db.execute(
            """SELECT * FROM chats WHERE name LIKE ? OR username LIKE ?
               OR chat_id IN (SELECT chat_id FROM messages WHERE text LIKE ?)
               ORDER BY last_ts DESC""", (like, like, like)).fetchall()
    else:
        rows = db.execute("SELECT * FROM chats ORDER BY last_ts DESC").fetchall()
    top = ("<div class='top'><h1>💬 Suhbatlar</h1>"
           f"<form><input name='q' placeholder='Qidirish...' value='{_html.escape(q)}'></form></div>")
    if not rows:
        return _page("Suhbatlar", "<div class='empty'>Hozircha suhbat yo'q.</div>", top)
    items = []
    for c in rows:
        last = db.execute(
            "SELECT * FROM messages WHERE chat_id=? ORDER BY ts DESC, id DESC LIMIT 1", (c["chat_id"],)
        ).fetchone()
        cnt = db.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (c["chat_id"],)).fetchone()[0]
        icon = {"photo": "🖼 ", "video": "🎬 ", "voice": "🎤 ", "video_note": "⭕ ", "audio": "🎵 ",
                "document": "📎 ", "sticker": "💟 ", "animation": "🎞 "}.get(last["type"] if last else "", "")
        pv = (icon + (last["text"] or "")) if last else ""
        when = datetime.fromtimestamp(c["last_ts"], TZ).strftime("%d.%m %H:%M") if c["last_ts"] else ""
        badge = f"<div class='bd'>{c['unread']}</div>" if c["unread"] else ""
        ini = _html.escape((c["name"] or "?")[:1].upper())
        items.append(
            f"<a class='row' href='/chat/{c['chat_id']}'><div class='av'>{ini}</div>"
            f"<div class='mid'><div class='nm'>{_html.escape(c['name'] or '')}</div>"
            f"<div class='pv'>{_html.escape(pv[:80])}</div></div>"
            f"<div class='meta'>{when}<br>{cnt} ta{badge}</div></a>")
    return _page("Suhbatlar", f"<div class='list'>{''.join(items)}</div>", top)


def _bubble(r) -> str:
    url = f"/media/{r['id']}" if r["file_path"] and os.path.exists(r["file_path"]) else None
    t, inner = r["type"], ""
    if t in ("photo",) and url:
        inner += f"<a href='{url}' target='_blank'><img loading='lazy' src='{url}'></a>"
    elif t in ("video", "animation") and url:
        inner += f"<video controls preload='metadata' src='{url}'></video>"
    elif t == "video_note" and url:
        inner += f"<video controls preload='metadata' style='border-radius:50%;width:240px;height:240px;object-fit:cover' src='{url}'></video>"
    elif t in ("voice", "audio") and url:
        inner += f"<audio controls preload='none' src='{url}'></audio>"
    elif t == "sticker" and url:
        if url and r["file_path"].endswith(".webp"):
            inner += f"<img style='max-width:180px' src='{url}'>"
        elif r["file_path"].endswith(".webm"):
            inner += f"<video autoplay loop muted style='max-width:180px' src='{url}'></video>"
        else:
            inner += "💟 animatsion stiker"
    elif t == "document" and url:
        inner += f"<a href='{url}' download>📎 {_esc(r['text'] or 'fayl')}</a>"
    elif t not in ("text", "other"):
        inner += "<i>[fayl saqlanmagan: juda katta yoki yuklab bo'lmadi]</i><br>"
    if t not in ("document", "sticker") and r["text"]:
        inner += _esc(r["text"])
    elif t == "other":
        inner += _esc(r["text"])
    if r["edited"] and r["orig_text"]:
        inner += f"<div class='orig'>Avval: {_esc(r['orig_text'])}</div>"
    flags = ""
    if r["edited"]:
        flags += "<span class='flag'>✏️ tahrirlangan </span>"
    if r["deleted"]:
        flags += "<span class='flag'>🗑 o'chirilgan </span>"
    tm = datetime.fromtimestamp(r["ts"], TZ).strftime("%H:%M")
    cls = "out" if r["is_out"] else "in"
    if r["deleted"]:
        cls += " del"
    return f"<div class='msg {cls}'>{inner}<div class='t'>{flags}{tm}</div></div>"


async def web_chat(req: web.Request):
    cid = int(req.match_info["cid"])
    try:
        n = max(50, min(int(req.query.get("n", "300")), 5000))
    except ValueError:
        n = 300
    chat = db.execute("SELECT * FROM chats WHERE chat_id=?", (cid,)).fetchone()
    if not chat:
        raise web.HTTPNotFound(text="Suhbat topilmadi")
    total = db.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (cid,)).fetchone()[0]
    rows = db.execute(
        """SELECT * FROM (SELECT * FROM messages WHERE chat_id=? ORDER BY ts DESC, id DESC LIMIT ?)
           ORDER BY ts, id""", (cid, n)).fetchall()
    db.execute("UPDATE chats SET unread=0 WHERE chat_id=?", (cid,))
    db.commit()

    parts, last_day = [], None
    if total > n:
        parts.append(f"<a class='more' href='/chat/{cid}?n={n + 300}'>⬆️ Eskiroq xabarlarni yuklash ({total - n} ta qoldi)</a>")
    for r in rows:
        day = datetime.fromtimestamp(r["ts"], TZ).strftime("%d.%m.%Y")
        if day != last_day:
            parts.append(f"<div class='day'>{day}</div>")
            last_day = day
        parts.append(_bubble(r))
    if not rows:
        parts.append("<div class='empty'>Xabar yo'q</div>")
    uname = f" · @{_html.escape(chat['username'])}" if chat["username"] else ""
    top = (f"<div class='top'><a href='/'>← Ro'yxat</a><h1>{_html.escape(chat['name'] or '')}{uname}"
           f" <small style='color:#8a9aab;font-weight:400'>({total} ta xabar)</small></h1>"
           f"<a href='/chat/{cid}'>🔄</a></div>")
    script = "<script>window.scrollTo(0,document.body.scrollHeight)</script>"
    return _page(chat["name"] or "Chat", f"<div class='chat'>{''.join(parts)}</div>{script}", top)


async def web_media(req: web.Request):
    r = db.execute("SELECT file_path FROM messages WHERE id=?", (int(req.match_info["mid"]),)).fetchone()
    if not r or not r["file_path"] or not os.path.exists(r["file_path"]):
        raise web.HTTPNotFound()
    path = Path(r["file_path"])
    headers = {"X-Content-Type-Options": "nosniff"}
    inline = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".webm", ".ogg", ".oga", ".mp3", ".m4a", ".wav"}
    if path.suffix.lower() not in inline:
        headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
        headers["Content-Type"] = "application/octet-stream"
    return web.FileResponse(path, headers=headers)


async def web_health(req: web.Request):
    return web.Response(text="ok")


@web.middleware
async def auth(req: web.Request, handler):
    if req.path == "/health":
        return await handler(req)
    if not WEB_PASSWORD:
        if ON_SERVER:  # parolsiz arxiv internetga ochilmaydi
            raise web.HTTPForbidden(text="WEB_PASSWORD o'rnatilmagan")
        return await handler(req)
    expected = "Basic " + base64.b64encode(f"{WEB_USER}:{WEB_PASSWORD}".encode()).decode()
    if not hmac.compare_digest(req.headers.get("Authorization", "").encode(), expected.encode()):
        raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="arxiv", charset="UTF-8"'})
    return await handler(req)


async def start_web():
    app = web.Application(middlewares=[auth])
    app.add_routes([web.get("/", web_index), web.get("/chat/{cid:-?\\d+}", web_chat),
                    web.get("/media/{mid:\\d+}", web_media), web.get("/health", web_health)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
        log.info("Chat ko'rinishi: %s", PUBLIC_URL)
    except OSError as e:
        if ON_SERVER:
            raise
        log.warning("Veb-ko'rinish ishga tushmadi (port band?): %s", e)


async def report(text: str):
    """Xato yoki holatni egasiga Telegram orqali yozadi."""
    try:
        await bot.send_message(OWNER_ID, trim(text, 1000))
    except Exception as e:
        log.warning("Egasiga yozib bo'lmadi: %s", e)


# ----------------------- TARIX SINXRONI (sync_all.py) -----------------------
async def start_sync():
    """API_ID/API_HASH berilgan bo'lsa tarixni yuklaydi. Xato botni to'xtatmaydi."""
    if not (os.getenv("API_ID") and os.getenv("API_HASH")):
        log.info("API_ID/API_HASH yo'q: tarix sinxroni o'chiq.")
        return None
    try:
        import sync_all

        # botning o'zi bilan suhbat arxivlanmasin (aks holda bildirishnomalar qayta saqlanadi)
        sync_all.SKIP_IDS.add(int(TOKEN.split(":")[0]))
        client = await sync_all.connect()
    except (Exception, SystemExit) as e:
        log.error("Tarix sinxroni ishga tushmadi: %s", e)
        await report(f"⚠️ Tarix sinxroni ishga tushmadi: {type(e).__name__}: {e}")
        return None

    async def run():
        try:
            chats, msgs = await sync_all.backfill(client)
            await bot.send_message(OWNER_ID, f"✅ Tarix yuklandi: {chats} suhbat, {msgs} xabar.")
        except Exception as e:
            log.exception("Tarixni yuklashda xato")
            await report(f"⚠️ Tarixni yuklashda xato: {type(e).__name__}: {e}")

    return client, asyncio.create_task(run())


async def main():
    await start_web()
    await bot.set_my_commands(
        [BotCommand(command="start", description="Suhbatlar ro'yxati"),
         BotCommand(command="find", description="Qidirish: /find ism yoki so'z")]
    )
    sync = await start_sync()
    await dp.start_polling(
        bot,
        allowed_updates=[
            "message", "callback_query", "business_connection",
            "business_message", "edited_business_message", "deleted_business_messages",
        ],
    )
    if sync:
        sync[1].cancel()
        await sync[0].disconnect()


if __name__ == "__main__":
    asyncio.run(main())
