# Telegram arxiv boti

## Avval xavfsizlik
Eski README.txt ichida haqiqiy token va API_HASH bor edi.
- @BotFather -> /revoke bilan yangi token oling.
- README.txt ni GitHub'ga yuklamang. Oldin yuklagan bo'lsangiz, tarixda qoladi: repo'ni o'chirib qayta yarating.
- arxiv.db va *.session fayllarini hech kimga bermang.

## Render'ga qo'yish
1. Kompyuterda: `pip install -r requirements.txt`, keyin `python make_session.py` -> SESSION_STRING ni nusxalang.
2. Shu papkadagi fayllarni **private** GitHub repo'ga yuklang.
3. Render -> New -> Blueprint -> repo'ni tanlang.
4. So'ralgan qiymatlarni kiriting: BOT_TOKEN, OWNER_ID, API_ID, API_HASH, SESSION_STRING.
5. Kompyuterdagi botni to'xtating (bitta token ikki joyda ishlamaydi).
6. Veb-arxiv: xizmat manzili (https://....onrender.com), login `admin`,
   parol: Render -> Environment -> WEB_PASSWORD.

Narx: Starter instance (taxminan $7/oy) + disk ($0.25/GB/oy, 5 GB). Bepul tarifda
disk yo'q va xizmat uxlaydi, ya'ni arxiv o'chib ketadi.

## Kompyuterda ishga tushirish (PowerShell)
    $env:BOT_TOKEN="..."; $env:OWNER_ID="..."; $env:API_ID="..."; $env:API_HASH="..."
    .\venv\Scripts\python.exe bot.py
