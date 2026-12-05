#!/usr/bin/env python3
"""
Einmaliges CLI-Hilfsskript zum Erzeugen einer Telegram User-Session
(StringSession) fuer 4-GB-Uploads mit Telegram Premium.

Ausfuehrung (lokal oder im Container):
    docker compose run --rm -it vod_uploader python create_user_session.py
"""
import asyncio
import os
from dotenv import load_dotenv, find_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession


async def main() -> None:
    dotenv_file = find_dotenv(usecwd=True)
    if dotenv_file:
        load_dotenv(dotenv_file)
    else:
        load_dotenv()

    api_id_raw = os.getenv("TELEGRAM_API_ID") or input("TELEGRAM_API_ID: ").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH") or input("TELEGRAM_API_HASH: ").strip()

    if not api_id_raw or not api_hash:
        raise SystemExit("TELEGRAM_API_ID und TELEGRAM_API_HASH werden benoetigt.")

    api_id = int(api_id_raw)
    client = TelegramClient(StringSession(), api_id, api_hash)

    print("\nStarte interaktiven Telegram-User-Login (Telefonnummer + Code + ggf. 2FA)...")
    await client.start()

    me = await client.get_me()
    is_premium = bool(getattr(me, "premium", False))
    username = f"@{me.username}" if getattr(me, "username", None) else f"ID {me.id}"
    full_name = " ".join(p for p in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if p).strip()
    session_string = client.session.save()

    await client.disconnect()

    print("\n" + "=" * 70)
    print(f"Angemeldet als: {full_name or username} ({username})")
    print(f"Telegram Premium: {'JA (4-GB-Uploads verfuegbar)' if is_premium else 'NEIN (nur 2-GB-Limit!)'}")
    if not is_premium:
        print("WARNUNG: Ohne aktives Telegram Premium auf diesem Account bleiben Uploads auf 2 GB limitiert.")
    print("=" * 70)
    print("\nTrage folgende Zeile in deine .env Datei ein:\n")
    print(f"TELEGRAM_USER_SESSION_STRING={session_string}\n")


if __name__ == "__main__":
    asyncio.run(main())
