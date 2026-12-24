"""
Telegram akkauntingizdagi barcha suhbatlarni (shaxsiy, guruh, ixtiyoriy kanallar)
eski tarixi bilan arxivga (arxiv.db + media/) yuklaydi, so'ng yangi xabarlarni
(tahrir va o'chirishlar bilan) real vaqtda saqlab boradi.

Saqlangan hamma narsa bot.py ning brauzerdagi ko'rinishida (http://localhost:8080) chiqadi.

Birinchi ishga tushirishda telefon raqam va Telegram yuboradigan kod so'raladi.
"""
import asyncio
import logging
import os
import sqlite3
import sys
from pathlib import Path

from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import Channel, MessageMediaWebPage, User

# ----------------------------- SOZLAMALAR -----------------------------
API_ID = int(os.getenv("API_ID", "0"))          # my.telegram.org dan
API_HASH = os.getenv("API_HASH", "")            # my.telegram.org dan
INCLUDE_PRIVATE = os.getenv("INCLUDE_PRIVATE", "1") == "1"    # shaxsiy chatlar
INCLUDE_GROUPS = os.getenv("INCLUDE_GROUPS", "1") == "1"      # guruhlar
INCLUDE_CHANNELS = os.getenv("INCLUDE_CHANNELS", "0") == "1"  # kanallar (katta bo'lishi mumkin)
HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "1000"))       # har chatdan oxirgi N ta (0 = hammasi)
MAX_MEDIA_MB = int(os.getenv("MAX_MEDIA_MB", "15"))           # bundan katta fayllar yuklanmaydi
# ----------------------------------------------------------------------

BASE = Path(__file__).parent
DATA_DIR = Path(os.getenv("DATA_DIR") or BASE)
MEDIA_DIR = DATA_DIR / "media"
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "arxiv.db"
SESSION_STRING = os.getenv("SESSION_STRING", "").strip()  # serverda fayl o'rniga
ON_SERVER = "PORT" in os.environ
SKIP_IDS = set()  # arxivlanmaydigan chatlar (botning o'zi)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sync")

db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS chats(
        chat_id INTEGER PRIMARY KEY, name TEXT, username TEXT,
        last_ts INTEGER DEFAULT 0, unread INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, message_id INTEGER,
        sender_name TEXT, is_out INTEGER DEFAULT 0, type TEXT, text TEXT, orig_text TEXT,
        file_id TEXT, file_path TEXT, ts INTEGER, edited INTEGER DEFAULT 0,
        deleted INTEGER DEFAULT 0, UNIQUE(chat_id, message_id)
    );
    CREATE INDEX IF NOT EXISTS idx_msg_chat_ts ON messages(chat_id, ts DESC, id DESC);
    """
)
db.commit()


def kind(entity) -> str:
    if isinstance(entity, User):
        return "private"
    if isinstance(entity, Channel):
        return "channel" if entity.broadcast else "group"
    return "group"


def allowed(entity) -> bool:
    k = kind(entity)
    if utils.get_peer_id(entity) in SKIP_IDS:
        return False
    return (k == "private" and INCLUDE_PRIVATE) or (k == "group" and INCLUDE_GROUPS) or (
        k == "channel" and INCLUDE_CHANNELS
    )


def chat_title(entity) -> str:
    if isinstance(entity, User) and entity.is_self:
        return "⭐ Saqlangan xabarlar"
    return utils.get_display_name(entity) or str(utils.get_peer_id(entity))


def classify(m):
    """(tur, matn, kengaytma) qaytaradi. Kengaytma None bo'lsa fayl yuklanmaydi."""
    media = m.media
    if media is None or isinstance(media, MessageMediaWebPage):
        return "text", m.message or "", None
    # Bir martalik / vaqtli (o'z-o'zidan yo'qoladigan) media: saqlanmaydi
    if getattr(media, "ttl_seconds", None):
        return "other", "🔒 bir martalik/vaqtli media (saqlanmaydi)", None
    cap = m.message or ""
    if m.photo:
        return "photo", cap, "jpg"
    if m.sticker:
        mime = (m.file.mime_type or "") if m.file else ""
        ext = "tgs" if "tgsticker" in mime else "webm" if "webm" in mime else "webp"
        return "sticker", (m.file.emoji if m.file and m.file.emoji else ""), ext
    if m.voice:
        return "voice", cap, "ogg"
    if m.video_note:
        return "video_note", "", "mp4"
    if m.gif:
        return "animation", cap, "mp4"
    if m.video:
        return "video", cap, "mp4"
    if m.audio:
        ext = (m.file.ext if m.file else "") or ".mp3"
        return "audio", cap, "".join(c for c in ext if c.isascii() and c.isalnum())[:10] or "mp3"
    if m.document:
        ext = (m.file.ext or ".bin").lstrip(".") if m.file else "bin"
        ext = "".join(c for c in ext if c.isascii() and c.isalnum())[:10] or "bin"
        name = (m.file.name if m.file else None) or "fayl"
        return "document", (cap or name), ext
    return "other", f"{cap} [qo'llab-quvvatlanmaydigan: {type(media).__name__}]".strip(), None


async def fetch_media(m, chat_id: int, ext: str):
    size = (m.file.size if m.file and m.file.size else 0)
    if size > MAX_MEDIA_MB * 1024 * 1024:
        return None
    path = MEDIA_DIR / f"{chat_id}_{m.id}.{ext}"
    if path.exists():
        return str(path)
    part = path.with_name(path.name + ".part")
    for _ in range(3):
        try:
            res = await m.download_media(file=str(part))
            if not res:
                return None
            os.replace(res, path)
            return str(path)
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds + 1)
        except Exception as e:
            log.warning("Yuklab bo'lmadi %s: %s", path.name, e)
            break
    part.unlink(missing_ok=True)
    return None


async def save(m, entity, live: bool = False) -> bool:
    if m.action is not None:  # xizmat xabarlari (guruhga qo'shildi va h.k.)
        return False
    chat_id = utils.get_peer_id(entity)
    if db.execute("SELECT 1 FROM messages WHERE chat_id=? AND message_id=?", (chat_id, m.id)).fetchone():
        return False
    mtype, text, ext = classify(m)
    path = await fetch_media(m, chat_id, ext) if ext else None
    name = chat_title(entity)
    if m.out:
        sender = "Siz"
    else:
        try:
            s = await m.get_sender()
            sender = utils.get_display_name(s) if s else name
        except Exception:
            sender = name
    ts = int(m.date.timestamp())

    cur = db.execute(
        """INSERT OR IGNORE INTO messages
           (chat_id,message_id,sender_name,is_out,type,text,file_id,file_path,ts)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (chat_id, m.id, sender, int(bool(m.out)), mtype, text, None, path, ts),
    )
    inserted = cur.rowcount == 1
    db.execute(
        """INSERT INTO chats(chat_id,name,username,last_ts,unread) VALUES(?,?,?,?,?)
           ON CONFLICT(chat_id) DO UPDATE SET name=excluded.name,
             username=COALESCE(excluded.username, username),
             last_ts=MAX(last_ts, excluded.last_ts),
             unread=unread + ?""",
        (chat_id, name, getattr(entity, "username", None), ts,
         1 if (live and inserted and not m.out) else 0,
         1 if (live and inserted and not m.out) else 0),
    )
    db.commit()
    return inserted


async def backfill(client: TelegramClient):
    total_chats = total_msgs = 0
    async for d in client.iter_dialogs():
        ent = d.entity
        if not allowed(ent):
            continue
        name = chat_title(ent)
        n = 0
        try:
            async for m in client.iter_messages(ent, limit=(HISTORY_LIMIT or None)):
                await save(m, ent)
                n += 1
                if n % 200 == 0:
                    log.info("  %s: %d ta xabar...", name, n)
        except Exception as e:
            log.warning("%s o'tkazib yuborildi: %s", name, e)
        total_chats += 1
        total_msgs += n
        log.info("✔ %s: %d ta xabar", name, n)
        await asyncio.sleep(1)  # Telegram cheklovlariga tushmaslik uchun
    log.info("Tayyor: %d suhbat, %d xabar ko'rib chiqildi.", total_chats, total_msgs)
    return total_chats, total_msgs


# --------------------------- REAL VAQT (yangi xabarlar) ---------------------------
async def on_new(event):
    try:
        ent = await event.get_chat()
        if ent is not None and allowed(ent):
            await save(event.message, ent, live=True)
    except Exception as e:
        log.warning("Yangi xabar xatosi: %s", e)


async def on_edit(event):
    try:
        ent = await event.get_chat()
        if ent is None or not allowed(ent):
            return
        chat_id = utils.get_peer_id(ent)
        row = db.execute(
            "SELECT * FROM messages WHERE chat_id=? AND message_id=?", (chat_id, event.message.id)
        ).fetchone()
        if not row:
            await save(event.message, ent, live=True)
            return
        _, text, _ = classify(event.message)
        if text != row["text"]:
            db.execute(
                "UPDATE messages SET text=?, edited=1, orig_text=COALESCE(orig_text, ?) WHERE id=?",
                (text, row["text"], row["id"]),
            )
            db.commit()
    except Exception as e:
        log.warning("Tahrir xatosi: %s", e)


async def on_delete(event):
    ids = list(event.deleted_ids or [])
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    if event.chat_id is not None:
        db.execute(
            f"UPDATE messages SET deleted=1 WHERE chat_id=? AND message_id IN ({marks})",
            (event.chat_id, *ids),
        )
    else:
        # shaxsiy chat va oddiy guruhlarda xabar ID'lari akkaunt bo'yicha umumiy (kanallar emas)
        db.execute(
            f"UPDATE messages SET deleted=1 WHERE chat_id > -1000000000000 AND message_id IN ({marks})",
            ids,
        )
    db.commit()


async def connect() -> TelegramClient:
    """Akkauntga kiradi (birinchi marta telefon raqam va kod so'raydi)."""
    if not API_ID or not API_HASH:
        sys.exit("API_ID va API_HASH ni kiriting (README_SYNC.txt ga qarang).")
    if ON_SERVER and not SESSION_STRING:
        raise RuntimeError("SESSION_STRING yo'q (make_session.py bilan yarating).")
    session = StringSession(SESSION_STRING) if SESSION_STRING else str(DATA_DIR / "arxiv_session")
    client = TelegramClient(session, API_ID, API_HASH)
    client.flood_sleep_threshold = 120
    client.add_event_handler(on_new, events.NewMessage())
    client.add_event_handler(on_edit, events.MessageEdited())
    client.add_event_handler(on_delete, events.MessageDeleted())
    if ON_SERVER:  # serverda telefon/kod so'rab bo'lmaydi
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            raise RuntimeError("SESSION_STRING eskirgan yoki noto'g'ri.")
    else:
        await client.start()
    me = await client.get_me()
    log.info("Kirildi: %s", utils.get_display_name(me))
    return client


async def main():
    client = await connect()
    await backfill(client)
    if "--once" in sys.argv:
        return
    log.info("Endi yangi xabarlar real vaqtda saqlanadi. To'xtatish: Ctrl+C")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
