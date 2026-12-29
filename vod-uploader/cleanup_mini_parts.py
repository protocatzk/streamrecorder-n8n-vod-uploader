"""Find repeated trailing Streamrecorder clips in Telegram channels and forums."""
import argparse
from datetime import datetime
from zoneinfo import ZoneInfo
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time


class Progress:
    def __init__(self):
        self.stage = ""
        self.changed = time.monotonic()
        self.printed = self.changed

    def update(self, stage, *, announce=True):
        self.stage = stage
        self.changed = time.monotonic()
        if announce:
            self.report()

    def report(self):
        self.printed = time.monotonic()
        elapsed = int(self.printed - self.changed)
        suffix = f" – seit {elapsed} s kein neuer Fortschritt" if elapsed >= 10 else ""
        print(f"[{time.strftime('%H:%M:%S')}] {self.stage}{suffix}", flush=True)

    async def monitor(self):
        while True:
            await asyncio.sleep(1)
            if time.monotonic() - self.printed >= 10:
                self.report()


progress = Progress()


def identify(message):
    text = message.raw_text or ""
    part = re.search(r"Neues Stream-Recording\s*\(Teil (\d+)/(\d+)\)", text)
    recording = re.search(r"(?m)^🆔\s*ID:\s*(\d+)\s*$", text)
    streamer = re.search(r"(?m)^👤\s*Streamer:\s*([^\n]+)", text)
    if not (part and recording and streamer and message.video):
        return None
    return recording[1], streamer[1].strip(), int(part[2]), int(part[1])


async def duplicates(client, messages):
    # Only complete, unambiguous series in chronological order.
    ordered = sorted(messages, key=lambda m: m.id)
    labels = [identify(m) for m in ordered]
    if not labels or not all(labels):
        return []
    key = labels[0][:3]
    if len(ordered) != key[2] or any(label != (*key, i) for i, label in enumerate(labels, 1)):
        return []
    tail = []
    for msg in reversed(ordered):
        if not (0 < (msg.file.duration or 0) <= 10 and 0 < (msg.file.size or 0) <= 8 * 1024**2):
            break
        tail.append(msg)
    if len(tail) < 3 or len(tail) == len(ordered):
        return []
    if (ordered[-len(tail)-1].file.duration or 0) < 60:
        return []
    seen = set()
    remove = []
    for index, msg in enumerate(reversed(tail), 1):
        progress.update(f"Aufnahme {key[0]}: lade Clip {index}/{len(tail)} zum Vergleich",
                        announce=index == 1 or index % 10 == 0)
        data = await client.download_media(msg, file=bytes)
        if not data or len(data) != msg.file.size:
            raise RuntimeError(f"Unvollständiger Download von Nachricht {msg.id}")
        digest = hashlib.sha256(data).digest()
        if digest in seen:
            remove.append(msg.id)
        seen.add(digest)
    return remove


def update_index(db, chat, removed):
    with db:
        for row_id, raw in db.execute(
            "SELECT id, message_ids_json FROM vod_index WHERE forum_chat_id=?", (str(chat),)
        ).fetchall():
            ids = json.loads(raw)
            kept = [mid for mid in ids if mid not in removed]
            if kept != ids:
                db.execute("UPDATE vod_index SET message_ids_json=? WHERE id=? AND message_ids_json=?",
                           (json.dumps(kept), row_id, raw))


async def collect_plans(client, entities, args):
    plans = []
    if args.since:
        progress.update(f"Nur Telegram-Nachrichten ab {args.since:%d.%m.%Y %H:%M %Z} (Europe/Berlin)")
    for cid, entity in entities.items():
        groups = {}
        count = 0
        progress.update(f"Chat {cid}: lese Verlauf …")
        async for msg in client.iter_messages(entity, limit=args.limit):
            # Telethon liefert den Verlauf standardmäßig vom neuesten Eintrag abwärts.
            if args.since and msg.date < args.since:
                break
            count += 1
            label = identify(msg)
            if label and label[2] >= 4 and (not args.recording or label[0] == args.recording):
                groups.setdefault(label[:3], []).append(msg)
            if count == 1 or count % 100 == 0:
                progress.update(f"Chat {cid}: {count} Nachrichten gelesen, {len(groups)} Serien gefunden",
                                announce=count == 1 or count % 1000 == 0)
        progress.update(f"Chat {cid}: {count} Nachrichten gelesen, prüfe {len(groups)} Serien")
        for key, messages in groups.items():
            ids = await duplicates(client, messages)
            if ids:
                print(f"Chat {cid}, Aufnahme {key[0]}, {key[1]}, {key[2]} Teile, "
                      f"bytegleiche Kopien ({len(ids)}): {ids}", flush=True)
                plans.append((cid, ids))
    return plans


async def run(args):
    from telethon import TelegramClient, types
    from telethon.sessions import StringSession
    dedicated = Path(os.getenv("BOT_SESSION_FILE") or "/app/session_data/vod_bot_session").with_name(
        "mini_cleanup_user.session"
    )
    if args.login:
        os.umask(0o077)
        dedicated.parent.mkdir(parents=True, exist_ok=True)
        client = TelegramClient(str(dedicated), int(os.environ["TELEGRAM_API_ID"]),
                                os.environ["TELEGRAM_API_HASH"])
        try:
            await client.start(phone=lambda: input("Telegram-Telefonnummer mit Ländervorwahl: ").strip())
            if (await client.get_me()).bot:
                raise SystemExit("Bitte ein Benutzerkonto verwenden.")
            print("Benutzersession gespeichert. Vorschau mit --all starten.")
        finally:
            await client.disconnect()
        return
    token = "" if dedicated.is_file() else os.getenv("TELEGRAM_USER_SESSION_STRING", "").strip()
    if not token:
        # Read a snapshot so the running uploader keeps its own session database.
        filename = os.getenv("TELEGRAM_USER_SESSION_FILE", "").strip()
        if dedicated.is_file():
            filename = str(dedicated)
        if not filename:
            raise SystemExit("Einmal anmelden: docker compose exec vod_uploader python cleanup_mini_parts.py --login")
        from telethon.sessions import SQLiteSession
        path = Path(filename if filename.endswith(".session") else filename + ".session")
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = str(Path(tmp, "user.session"))
            source = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            dest = sqlite3.connect(snapshot)
            try:
                source.backup(dest)
            finally:
                source.close()
                dest.close()
            session = SQLiteSession(snapshot)
            try:
                token = StringSession.save(session)
            finally:
                session.close()
    chats = {int(os.environ[name]) for name in (
        "STREAMRECORDER_CHAT_ID", "TELEGRAM_CHAT_ID", "TELEGRAM_FORUM_CHAT_ID"
    ) if os.getenv(name, "").strip()}
    if not chats or any(cid >= -1000000000000 for cid in chats):
        raise SystemExit("Bitte numerische Telegram-Channel-IDs (-100…) konfigurieren.")
    client = TelegramClient(StringSession(token), int(os.environ["TELEGRAM_API_ID"]),
                            os.environ["TELEGRAM_API_HASH"])
    progress.update("Verbinde mit Telegram …")
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit("Telegram-Session nicht autorisiert.")
        progress.update("Suche konfigurierte Chats …")
        entities = {}
        async for dialog in client.iter_dialogs():
            if dialog.id in chats:
                entities[dialog.id] = dialog.entity
                progress.update(f"{len(entities)}/{len(chats)} Chats gefunden")
                if len(entities) == len(chats):
                    break
        if any(not isinstance(entities.get(cid), types.Channel) for cid in chats):
            raise SystemExit("Nicht alle Channels/Foren sind in der Benutzer-Session verfügbar.")
        plans = await collect_plans(client, entities, args)
        progress.update(f"Suche beendet. {sum(len(ids) for _, ids in plans)} Kopien gefunden.")
        if not plans:
            print("Keine sicher erkannten Kopien im geprüften Bereich.")
            return
        if not args.apply:
            print("Vorschau beendet. Keine Nachrichten gelöscht.")
            return
        path = Path(os.getenv("STATE_DB_FILE") or "/app/state/state.db")
        if os.getenv("STATE_BACKEND") == "json" or not path.is_file():
            raise SystemExit("Löschen erfordert den aktiven SQLite-Index.")
        db = sqlite3.connect(path)
        try:
            db.execute("SELECT id, forum_chat_id, message_ids_json FROM vod_index LIMIT 0")
            for cid, ids in plans:
                for start in range(0, len(ids), 100):
                    batch = ids[start:start+100]
                    progress.update(f"Chat {cid}: lösche {len(batch)} Kopien …")
                    await client.delete_messages(entities[cid], batch)
                    remaining = await client.get_messages(entities[cid], ids=batch)
                    deleted = set(batch) - {m.id for m in remaining if m}
                    update_index(db, cid, deleted)
                    progress.update(f"Chat {cid}: {len(deleted)} Löschungen bestätigt.")
                    if len(deleted) != len(batch):
                        raise RuntimeError("Nicht alle Löschungen bestätigt.")
        finally:
            db.close()
    finally:
        await client.disconnect()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--login", action="store_true", help="Separate Benutzersession für die Bereinigung anlegen")
    scope.add_argument("--recording", type=int, help="Nur diese Recording-ID prüfen")
    scope.add_argument("--all", action="store_true", help="Alle Aufnahmen im gesamten Verlauf prüfen")
    parser.add_argument("--today", action="store_true", help="Nur Nachrichten ab heute 00:00 Uhr (Europe/Berlin)")
    parser.add_argument("--limit", type=int, help="Nur die neuesten N Nachrichten pro Chat prüfen")
    parser.add_argument("--apply", action="store_true", help="Erkannte Kopien unwiderruflich löschen")
    args = parser.parse_args(argv)
    if args.login and args.today:
        parser.error("--today ist bei der Anmeldung nicht verfügbar")
    args.since = (datetime.now(ZoneInfo("Europe/Berlin")).replace(
        hour=0, minute=0, second=0, microsecond=0, fold=0
    ) if args.today else None)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit muss positiv sein")
    if args.apply and not (args.all or args.recording):
        parser.error("--apply erfordert --all oder --recording ID")
    if args.recording is not None:
        if args.recording <= 0:
            parser.error("Recording-ID muss positiv sein")
        args.recording = str(args.recording)
    if not args.all and not args.today and args.limit is None:
        args.limit = 5000
    return args


async def main(args):
    mode = "Anmeldung" if args.login else "Löschlauf" if args.apply else "Vorschau"
    progress.update(f"{mode} gestartet. Lade Telegram-Session …")
    if args.login:
        return await run(args)
    monitor = asyncio.create_task(progress.monitor())
    try:
        await run(args)
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
