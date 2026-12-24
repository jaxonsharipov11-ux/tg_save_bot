# Telegram arxiv boti (Render, bepul tarif)

## Muhim
Token, parol va SESSION_STRING faqat Render -> Environment ga yoziladi.
session.txt va arxiv.db ni GitHub'ga yuklamang. Repo private bo'lsin.

## Environment
| Nomi | Qiymati |
|---|---|
| BOT_TOKEN | @BotFather bergan yangi token |
| OWNER_ID | Telegram ID raqamingiz |
| API_ID, API_HASH | my.telegram.org dan |
| SESSION_STRING | `python make_session.py` natijasi |
| WEB_USER | admin |
| WEB_PASSWORD | o'zingiz o'ylagan kuchli parol |
| HISTORY_LIMIT | 200 |

DATA_DIR qo'shmang.

Build: `pip install -r requirements.txt`
Start: `python bot.py`

## Cheklovlar
- Bepul tarifda arxiv restart yoki deployda o'chadi.
- Xizmat uxlab qolmasligi uchun `/health` manzilini 5-10 daqiqada tekshirtiring.
- Bitta token va SESSION_STRING ni bir vaqtda ikki joyda ishlatmang.
