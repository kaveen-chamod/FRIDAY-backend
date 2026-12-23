"""Read-only Telegram updates with polling recovery. No broker imports."""
import argparse
import os
import time
import asyncio
import base64
from contextlib import contextmanager
import ctypes as c
import json
from datetime import datetime, timezone
from pathlib import Path
import sys

if __package__:
    from . import message_store
    from .telegram_history import private_channel, record, fetch
else:
    import message_store
    from telegram_history import private_channel, record, fetch

ROOT = Path(__file__).resolve().parent
ENV = ROOT.parents[1] / ".env"
HISTORY = ROOT / "replay-private" / "channel.sqlite3"
PREFIX = "FOREX_TELEGRAM_SESSION_DPAPI"


def settings(path=ENV):
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.partition("=")
            name = name.strip()
            if sep and name.startswith("FOREX_TELEGRAM_"):
                if name in values:
                    raise ValueError("Duplicate Forex setting")
                values[name] = value.strip().strip("'\"")
    return values


class Blob(c.Structure):
    _fields_ = [("size", c.c_uint32), ("data", c.c_void_p)]


def protect(data, decrypt=False):
    buf = c.create_string_buffer(data)
    src, dst = Blob(len(data), c.addressof(buf)), Blob()
    dll = c.windll.crypt32
    fn = dll.CryptUnprotectData if decrypt else dll.CryptProtectData
    if not fn(c.byref(src), None, None, None, None, 1, c.byref(dst)):
        raise ValueError("Windows account or protected data mismatch")
    try:
        return c.string_at(dst.data, dst.size)
    finally:
        c.windll.kernel32.LocalFree(c.c_void_p(dst.data))


def save_session(client, key, secret, uid, channel, path=ENV, *, phone=None):
    from telethon.sessions import StringSession
    token = StringSession.save(client.session)
    if not token:
        raise ValueError("Missing login")
    payload = json.dumps([int(key), secret, uid, channel, token, phone]).encode()
    line = PREFIX + "=" + base64.b64encode(protect(payload)).decode()
    if PREFIX in settings(path):
        raise FileExistsError("Existing session setting")
    with path.open("ab") as f:
        f.write(("\r\n" + line + "\r\n").encode("ascii"))


def read_session(path=ENV):
    line = settings(path)[PREFIX]
    return json.loads(protect(base64.b64decode(line, validate=True), True))[:5]


def archive(path, chat):
    rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    if any(r["chat_id"] != chat for r in rows):
        raise PermissionError("Archive belongs to another channel")
    return rows


def merge(path, chat, batch):
    if path.suffix == ".sqlite3":
        return message_store.append(path, chat, batch)
    # No await between read and replace. A live post can arrive during a history request.
    rows = archive(path, chat)
    def identity(r):
        return tuple(r.get(k) for k in ("message_id", "timestamp", "edited_at", "text",
                                        "reply_to_message_id", "forwarded", "sender_id"))
    seen = {identity(r) for r in rows}
    count = 0
    for item in batch:
        if item["chat_id"] != chat:
            raise PermissionError("Unexpected channel")
        key = identity(item)
        if key not in seen:
            rows.append(item)
            seen.add(key)
            count += 1
    if count:
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    return count


class Capture:
    def __init__(self, chat, path=HISTORY):
        self.chat, self.path = chat, path
        self.ready = False
        self.pending = []
        self.failed = asyncio.Event()

    def verified(self):
        merge(self.path, self.chat, self.pending)
        self.pending.clear()
        self.ready = True

    async def receive(self, event, edited=False):
        if event.chat_id != self.chat:
            return
        try:
            item = record(event.message, self.chat)
            if not item:
                return
            if edited and not item["edited_at"]:
                # Never pass an edit with no Telegram timestamp off as an original.
                raise ValueError("Missing Telegram edit timestamp")
            item.update(capture="live_edit" if edited else "live_post",
                        received_utc=datetime.now(timezone.utc).isoformat())
            self.pending.append(item)
            if self.ready:
                batch = tuple(self.pending)
                count = await asyncio.to_thread(merge, self.path, self.chat, batch)
                del self.pending[:len(batch)]
                if count:
                    print("Saved live revision" if item["edited_at"] else "Saved live post", flush=True)
        except Exception as exc:
            print("Capture error:", type(exc).__name__, flush=True)
            self.failed.set()

    async def revision(self, event):
        await self.receive(event, True)

    def attach(self, client):
        from telethon import events
        client.add_event_handler(self.receive, events.NewMessage(chats=self.chat))
        client.add_event_handler(self.revision, events.MessageEdited(chats=self.chat))


async def sync(client, uid, chat, path=HISTORY, capture=None):
    me = await client.get_me()
    if not me or me.bot or me.id != uid:
        raise PermissionError("Session expired or wrong user")
    async for dialog in client.iter_dialogs():
        if dialog.id == chat and private_channel(dialog.entity):
            break
    else:
        raise PermissionError("Channel unavailable")
    if path.suffix == ".sqlite3":
        high = await asyncio.to_thread(message_store.initialize, path, chat)
    else:
        rows = archive(path, chat)
        high = max((r["message_id"] for r in rows if not r.get("capture")), default=0)
        cursor = path.with_suffix(".cursor")
        if cursor.exists() and rows:
            previous = json.loads(cursor.read_text())
            if previous["chat"] == chat:
                high = max(high, previous["high"])
    if capture and not capture.ready:
        capture.verified()
    top = high
    pending = []
    async for m in client.iter_messages(dialog.entity, limit=None if high else 500):
        top = max(top, m.id)
        if high and m.id <= high - 100:
            break
        item = record(m, chat)
        if item is None:
            continue
        # Never promote first import, overlap scans or manual history into signals.
        if capture and high and m.id > high and path.suffix == ".sqlite3":
            item.update(capture="channel_recovery", received_utc=datetime.now(timezone.utc).isoformat())
        pending.append(item)
    if path.suffix == ".sqlite3":
        return await asyncio.to_thread(message_store.append, path, chat, reversed(pending), top)
    count = merge(path, chat, reversed(pending))
    if top > high and path.exists():
        temp = cursor.with_suffix(".cursor.tmp")
        temp.write_text(json.dumps(dict(chat=chat, high=top)))
        temp.replace(cursor)
    return count


class ArchiveBusy(RuntimeError):
    pass


@contextmanager
def single_writer(path=HISTORY):
    import msvcrt
    path.parent.mkdir(exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise ArchiveBusy("Archive locked. Check for another running monitor.") from None
        yield  # closing the file releases the Windows lock


async def run(watch):
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.errors import FloodWaitError
    key, secret, uid, chat, token = read_session()
    client = TelegramClient(StringSession(token), key, secret, receive_updates=watch,
                            sequential_updates=True)
    capture = Capture(chat) if watch else None
    if capture:
        capture.attach(client)
    announced = False
    try:
        while True:
            try:
                if not client.is_connected():
                    await client.connect()
                count = await sync(client, uid, chat, capture=capture)
                if watch:
                    marker=HISTORY.with_name("telegram.ready")
                    temp=marker.with_suffix(".tmp")
                    temp.write_text(f"{os.getpid()} {time.monotonic()}")
                    temp.replace(marker)
                if count or not announced:
                    print("New posts or edits:", count, flush=True)
                if not watch:
                    return
                if not announced:
                    print("Live capture active. Recovery check in 30s.", flush=True)
                    announced = True
                    if os.getenv("FOREX_OWNER_NOTIFICATIONS_ENABLED","true").lower() == "true":
                        if __package__:
                            from .link_forex_group import auto_link
                        else:
                            from link_forex_group import auto_link
                        await auto_link(client, uid, chat)
                try:
                    await asyncio.wait_for(capture.failed.wait(), timeout=30)
                except asyncio.TimeoutError:
                    continue
                raise RuntimeError("Capture failed")
            except (OSError, FloodWaitError) as exc:
                if not watch:
                    raise
                print("Sync paused:", type(exc).__name__, flush=True)
                HISTORY.with_name("telegram.ready").unlink(missing_ok=True)
                capture.ready = False
                announced = False
                await client.disconnect()
                await asyncio.sleep(max(60, getattr(exc, "seconds", 0)))
    finally:
        if watch:
            HISTORY.with_name("telegram.ready").unlink(missing_ok=True)
        await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["setup", "once", "watch", "auto", "status"])
    mode = parser.parse_args().mode
    try:
        if not ENV.is_file():
            sys.exit("JarvisAI/.env missing.")
        cfg = settings()
        if mode == "status":
            if PREFIX in cfg:
                read_session()
                print("Saved login readable. Telegram connectivity not checked.")
            else:
                print("No saved Forex login. Run TelegramMonitor.cmd.")
            sys.exit(0)
        if mode == "setup" and PREFIX in cfg:
            sys.exit("Saved login exists. Use watch.")
        if PREFIX not in cfg:
            if mode not in ("setup", "auto"):
                sys.exit("Run setup first.")
            asyncio.run(fetch(500, persist=save_session, config=cfg))
            if PREFIX not in settings():
                sys.exit("Setup cancelled by user. No session saved.")
            print("Session saved. Checking automatic login.")
        with single_writer():
            asyncio.run(run(mode in ("watch", "auto")))
    except ArchiveBusy as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        sys.exit("Stopped by user.")
    except Exception as exc:
        sys.exit(f"Sync stopped ({type(exc).__name__}). Check network, channel and Telegram Devices.")
