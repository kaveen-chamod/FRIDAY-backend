import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from datetime import datetime, timezone, timedelta
import unittest
import os

if __package__:
    from .telegram_sync import sync, protect, save_session, read_session, Capture
    from .replay import Replay
    from .history_import import load
else:
    from telegram_sync import sync, protect, save_session, read_session, Capture
    from replay import Replay
    from history_import import load


class SyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.json"
        self.m = Obj(chat_id=-123, id=5, date=datetime.now(timezone.utc), message="fixture",
                     post=True, sender_id=None, action=None, fwd_from=None,
                     edit_date=None, reply_to_msg_id=None)

    async def get_me(self):
        return Obj(id=1, bot=False)

    async def iter_dialogs(self):
        yield Obj(id=-123, entity=Obj(broadcast=True))

    async def iter_messages(self, entity, limit):
        yield self.m

    def replay(self):
        sim = Replay(load(self.path))
        self.addCleanup(sim.close)
        return sim.run()

    async def test_live_before_verified_and_poll(self):
        capture = Capture(-123, self.path)
        event = Obj(chat_id=-123, message=self.m)
        await capture.receive(event)
        self.assertFalse(self.path.exists())
        self.m.edit_date = self.m.date + timedelta(seconds=1)
        self.m.message = "updated"
        await capture.revision(event)
        self.assertEqual(await sync(self, 1, -123, self.path, capture), 0)
        await capture.revision(event)
        rows = load(self.path)
        self.assertEqual([e.text for e in rows], ["fixture", "updated"])
        self.assertEqual([e.edit for e in rows], [False, True])
        self.assertNotIn("missing_original", self.replay()["review_reasons"])

    async def test_same_second_revisions(self):
        cap = Capture(-123, self.path)
        cap.verified()
        event = Obj(chat_id=-123, message=self.m)
        await cap.receive(event)
        self.m.edit_date = self.m.date
        for text in ("first", "second"):
            self.m.message = text
            await cap.revision(event)
        self.assertEqual(len(load(self.path)), 3)
        self.assertEqual(self.replay()["review_reasons"]["edit_review"], 2)

    async def test_unchanged_edit(self):
        cap = Capture(-123, self.path)
        cap.verified()
        event = Obj(chat_id=-123, message=self.m)
        await cap.receive(event)
        self.m.edit_date = self.m.date + timedelta(seconds=1)
        await cap.revision(event)
        self.assertEqual(self.replay()["counters"]["out_unchanged_edit"], 1)

    async def test_unseen_original_is_not_reconstructed(self):
        cap = Capture(-123, self.path)
        cap.verified()
        self.m.edit_date = self.m.date + timedelta(seconds=1)
        await cap.revision(Obj(chat_id=-123, message=self.m))
        self.assertEqual(self.replay()["review_reasons"]["missing_original"], 1)

    async def test_live_channel_filter(self):
        cap = Capture(-123, self.path)
        cap.verified()
        await cap.receive(Obj(chat_id=-9, message=self.m))
        self.assertFalse(self.path.exists())

    async def test_poll_with_concurrent_post_and_restart(self):
        cap = Capture(-123, self.path)
        await sync(self, 1, -123, self.path, cap)
        async def history(entity, limit):
            self.m.id = 250
            await cap.receive(Obj(chat_id=-123, message=self.m))
            self.m.id = 6
            yield self.m
        self.iter_messages = history
        await sync(self, 1, -123, self.path, cap)
        self.assertEqual({r.mid for r in load(self.path)}, {"5","6","250"})
        self.assertEqual(await sync(self, 1, -123, self.path), 0)

    async def test_verified_recovery_excludes_first_import(self):
        import sqlite3
        from contextlib import closing
        path=self.path.with_suffix(".sqlite3")
        cap=Capture(-123,path)
        await sync(self,1,-123,path,cap)
        self.m.id=6
        await sync(self,1,-123,path,cap)
        await sync(self,1,-123,path,cap)
        with closing(sqlite3.connect(path)) as db:
            tags=[json.loads(raw).get("capture") for raw, in db.execute("SELECT payload FROM inbox ORDER BY seq")]
        self.assertEqual(tags,[None,"channel_recovery"])

    async def test_restart_and_edit(self):
        self.assertEqual(await sync(self, 1, -123, self.path), 1)
        self.assertEqual(await sync(self, 1, -123, self.path), 0)
        self.m.message = "revision"
        self.m.edit_date = self.m.date + timedelta(seconds=2)
        self.assertEqual(await sync(self, 1, -123, self.path), 1)
        self.assertEqual(await sync(self, 1, -123, self.path), 0)
        self.assertEqual([r.edit for r in load(self.path)], [False, True])

    async def test_wrong_source(self):
        for user, chat in [(2,-123), (1,-321)]:
            with self.assertRaises(PermissionError):
                await sync(self, user, chat, self.path)
        self.assertFalse(self.path.exists())

    async def test_archive_mismatch(self):
        self.path.write_text(json.dumps([dict(chat_id=-456)]))
        with self.assertRaises(PermissionError):
            await sync(self, 1, -123, self.path)

    def test_selection(self):
        if __package__:
            from .telegram_history import choose_channel
        else:
            from telegram_history import choose_channel
        dialog = Obj(name="test", id=-123)
        answers = iter(["9", "1", "no", "1", "YES"])
        self.assertIs(choose_channel([dialog], ask=lambda _: next(answers)), dialog)
        self.assertIs(choose_channel([dialog], "-123"), dialog)
        with self.assertRaises(SystemExit):
            choose_channel([dialog], "123")

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_session(self):
        from telethon.sessions import MemorySession, StringSession
        from telethon.crypto import AuthKey
        session = MemorySession()
        session.set_dc(2, "127.0.0.1", 443)
        session.auth_key = AuthKey(os.urandom(256))
        before = b"FRIDAY_TELEGRAM_USER_API_ID=unchanged"
        self.path.write_bytes(before)
        save_session(Obj(session=session), 123, "fixture-secret", 1, -123, self.path)
        self.assertTrue(self.path.read_bytes().startswith(before))
        with self.assertRaises(FileExistsError):
            save_session(Obj(session=session), 123, "fixture-secret", 1, -123, self.path)
        self.assertNotIn("fixture-secret", self.path.read_text())
        key, secret, user, chat, token = read_session(self.path)
        self.assertEqual((key,secret,user,chat), (123,"fixture-secret",1,-123))
        self.assertEqual(StringSession(token).auth_key.key, session.auth_key.key)
        with self.assertRaises(ValueError):
            protect(b"invalid", True)
