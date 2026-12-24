"""Render uchun SESSION_STRING yaratadi. Natija session.txt ga saqlanadi, qayta so'ramaydi."""
import asyncio
from getpass import getpass
from pathlib import Path

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

OUT = Path(__file__).parent / "session.txt"


async def main():
    if OUT.exists():
        print(f"Sessiya allaqachon yaratilgan: {OUT}\nYangisi kerak bo'lsa, shu faylni o'chiring.")
        return
    api_id = int(input("API_ID: ").strip())
    api_hash = input("API_HASH: ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        phone = input("Telefon (+998901234567): ").replace(" ", "")
        await client.send_code_request(phone)
        print("Kod Telegram ilovasidagi 'Telegram' chatiga yuborildi.")
        for _ in range(3):
            try:
                await client.sign_in(phone, input("Kod: ").strip())
                break
            except errors.PhoneCodeInvalidError:
                print("Kod noto'g'ri. Eng oxirgi kodni kiriting.")
            except errors.SessionPasswordNeededError:
                for _ in range(3):
                    try:
                        await client.sign_in(password=getpass("2 bosqichli parol (ekranda ko'rinmaydi): "))
                        break
                    except errors.PasswordHashInvalidError:
                        print("Parol noto'g'ri.")
                break
        if not await client.is_user_authorized():
            print("Kirilmadi. Skriptni qayta ishga tushiring.")
            return
        OUT.write_text(client.session.save(), encoding="utf-8")
        print(f"\nTAYYOR. Kod shu faylda: {OUT}\nUni Render'dagi SESSION_STRING ga qo'ying.")
    except errors.FloodWaitError as e:
        print(f"Ko'p urinildi. {e.seconds} soniya kuting.")
    except Exception as e:
        print(f"XATO: {type(e).__name__}: {e}")
    finally:
        await client.disconnect()


asyncio.run(main())