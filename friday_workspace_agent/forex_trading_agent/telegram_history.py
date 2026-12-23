"""Explicit, one-shot personal Telegram history import for offline replay."""
import argparse
import asyncio
from datetime import timezone
from getpass import getpass
import json
from pathlib import Path
import re
import sys
import warnings
from getpass import GetPassWarning


def private_channel(entity):
    return (getattr(entity, "broadcast", False) is True
            and not getattr(entity, "username", None)
            and not any(u.active for u in (getattr(entity, "usernames", None) or []))
            and not getattr(entity, "left", False))


def stamp(dt):
    if dt.utcoffset() is None:
        raise ValueError("Missing timezone")
    return dt.astimezone(timezone.utc).isoformat()


def record(m, chat):
    if m.chat_id != chat or not m.post or not m.message or m.action:
        return None
    return dict(chat_id=chat, message_id=m.id, sender_id=m.sender_id or chat,
                authorized=True, forwarded=bool(m.fwd_from),
                timestamp=stamp(m.date), edited_at=stamp(m.edit_date) if m.edit_date else None,
                reply_to_message_id=m.reply_to_msg_id, text=m.message)


async def collect(client, dialog, limit):
    if not private_channel(dialog.entity):
        raise ValueError("Invalid channel")
    rows = []
    async for m in client.iter_messages(dialog.entity, limit=limit):
        row = record(m, dialog.id)
        if row:
            rows.append(row)
    return rows[::-1]


def choose_channel(channels, configured="", ask=input):
    if configured:
        for dialog in channels:
            if str(dialog.id) == configured:
                return dialog
        raise SystemExit("Configured FOREX_TELEGRAM_CHANNEL_ID is not a joined private channel. Include the minus sign.")
    for n, d in enumerate(channels, 1):
        print(n, repr(d.name), d.id)
    while True:
        choice = ask("Select list number (0 cancels): ").strip()
        if choice == "0":
            return None
        if not choice.isdecimal() or not 1 <= int(choice) <= len(channels):
            print("Enter the list number, not the channel ID.")
            continue
        dialog = channels[int(choice)-1]
        if ask(f"Use {dialog.name!r} ({dialog.id})? Type YES to confirm: ").strip().lower() in ("yes", "y"):
            return dialog
        print("Not confirmed. Choose again or enter 0 to cancel.")


async def fetch(limit, persist=None, config=None):
    from telethon import TelegramClient
    from telethon.sessions import MemorySession

    if not sys.stdin.isatty():
        raise ValueError("Interactive terminal required")
    warnings.simplefilter("error", GetPassWarning)
    config = config or {}
    key = config.get("FOREX_TELEGRAM_API_ID") or getpass("API ID: ").strip()
    secret = config.get("FOREX_TELEGRAM_API_HASH") or getpass("API hash: ").strip()
    phone = config.get("FOREX_TELEGRAM_PHONE") or getpass("Phone (+country code): ").strip()
    if not (re.fullmatch(r"[1-9][0-9]*", key) and re.fullmatch(r"[a-fA-F0-9]{32}", secret)
            and re.fullmatch(r"\+[1-9][0-9]{6,14}", phone)):
        raise SystemExit("Check API ID (digits), API hash (32 hex characters) and phone (+94...).")
    client = TelegramClient(MemorySession(), int(key), secret, receive_updates=False)
    saved = False
    try:
        await client.start(phone=phone, code_callback=lambda: getpass("Telegram code: "),
                           password=lambda: getpass("Telegram 2FA: "), max_attempts=1)
        me = await client.get_me()
        if not me or me.bot or me.phone != phone[1:]:
            raise ValueError("Account mismatch")
        channels = [d async for d in client.iter_dialogs() if private_channel(d.entity)]
        if not channels:
            raise SystemExit("No private broadcast channels found. Check your Telegram account.")
        dialog = choose_channel(channels, config.get("FOREX_TELEGRAM_CHANNEL_ID"))
        if dialog is None:
            return
        if persist:
            persist(client, key, secret, me.id, dialog.id, phone=phone)
            saved = True
            return
        rows = await collect(client, dialog, limit)
        if not rows:
            print("No text posts found.")
            return
        folder = Path(__file__).resolve().parent / "replay-private"
        folder.mkdir(exist_ok=True)
        with (folder / "telegram.json").open("x", encoding="utf-8") as out:
            json.dump(rows, out, ensure_ascii=False)
        print(len(rows), "posts saved to replay-private/telegram.json")
    finally:
        try:
            if not saved and client.is_connected() and not await client.log_out():
                print("Check active sessions under Telegram Settings > Devices.")
        finally:
            await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--limit", type=int, default=500)
    args = parser.parse_args()
    if not args.fetch:
        parser.print_help()
    elif not 1 <= args.limit <= 10000:
        parser.error("Choose 1–10000 messages")
    elif (Path(__file__).resolve().parent / "replay-private/telegram.json").exists():
        parser.error("Archive the existing telegram.json first")
    else:
        try:
            asyncio.run(fetch(args.limit))
        except (Exception, KeyboardInterrupt) as exc:
            sys.exit(f"Import stopped ({type(exc).__name__}). Check Telegram Settings > Devices.")
